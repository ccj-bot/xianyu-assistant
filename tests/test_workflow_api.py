"""Workflow HTTP and lifecycle regressions using SQLite and loopback fixtures.

No test creates a real login or game connection. The public configuration
fixtures refuse every client factory, including accidental job dispatch.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
import datetime as dt
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from aiohttp.test_utils import TestClient, TestServer

from app import make_app
from daily_workflow import load_policy, load_runs, normalize_policy, save_policies
import jobs
from jobs import Runner
from session_hub import SessionHub
from storage import Store
import test_rewards_queue as rewards_fixture
import test_workflow_runner as workflow_fixture
import weekly_task


TOKEN = 'WORKFLOW-OFFLINE-SESSION-NEVER-RETURN'
AUTH = 'WORKFLOW-OFFLINE-AUTH-NEVER-RETURN'
PASSWORD = 'WORKFLOW-OFFLINE-PASSWORD-NEVER-RETURN'
FINGERPRINT = 'WORKFLOW-OFFLINE-FINGERPRINT-NEVER-RETURN'


class NoGameHub:
    def __init__(self):
        self.cs_login = object()
        self.calls = []

    def refuse(self, *args, **kwargs):
        self.calls.append('game-connection')
        raise AssertionError('Workflow APIs must not open game or login connections')

    provider = staticmethod(SessionHub.provider)
    role_params = SessionHub.role_params
    refresh = refuse
    prepare_session = refuse
    client = refuse
    daily_client = refuse
    rewards_client = refuse
    assets_client = refuse
    weekly_client = refuse
    redeem_client = refuse


class OfflineRunner(Runner):
    def __init__(self, store, *, session_hub):
        super().__init__(store, session_hub=session_hub,
                         client_factory=session_hub.refuse,
                         salt_factory=session_hub.refuse, club_factory=session_hub.refuse)

    async def scheduler(self):
        await asyncio.Event().wait()


class WorkflowApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        workspace = ROOT.parent.parent
        (workspace / 'work').mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix='workflow-api-', dir=workspace / 'work')
        self.store = Store(self.temp.name)
        self.accounts = {}
        for index, (provider, game) in enumerate((('cs', '创世'), ('wushuang', '无双'),
                                                 ('dream', '梦想'), ('dianfeng', '巅峰'))):
            account_id = self.store.save_verified_account(
                '离线' + game, game, '离线分组',
                {'url': 'ws://workflow-private.invalid/agent', 'roleToken': TOKEN + provider,
                 'sessionProvider': provider, 'serverId': 1, 'auth': {'fixtureAuth': AUTH}},
                {'roleId': str(100 + index), 'serverId': 1, 'sessionProvider': provider})
            self.accounts[provider] = account_id
        await self.start_app()

    async def start_app(self):
        self.hub, self.peers, self.hosts = NoGameHub(), {'127.0.0.1'}, set()
        self.app = make_app(self.temp.name, self.peers, self.hosts, store=self.store,
                            runner_factory=OfflineRunner, session_hub=self.hub)
        self.runner = self.app['runner']
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.host = self.client.server.host + ':' + str(self.client.server.port)
        self.hosts.add(self.host)

    async def asyncTearDown(self):
        try:
            await self.client.close()
        finally:
            self.temp.cleanup()

    def policy(self, steps=None):
        return {'steps': ['daily', 'daily_rewards'] if steps is None else steps,
                'schedule': {'enabled': True, 'time': '08:05'}}

    def snapshot(self):
        return {table: self.store.rows('SELECT * FROM ' + table + ' ORDER BY rowid')
                for table in ('accounts', 'jobs', 'items', 'settings', 'events')}

    async def get(self, endpoint='/api/workflows'):
        response = await self.client.get(endpoint)
        self.assertEqual(response.status, 200, await response.text())
        return await response.json()

    async def save(self, account_ids, policy=None):
        return await self.client.post('/api/workflows', json={
            'accountIds': account_ids, 'policy': self.policy() if policy is None else policy})

    async def assert_refused(self, payload):
        before = self.snapshot()
        response = await self.client.post('/api/workflows', data=json.dumps(payload),
                                          headers={'Content-Type': 'application/json'})
        self.assertEqual(response.status, 400, await response.text())
        self.assertIsInstance((await response.json())['error'], str)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.hub.calls, [])

    def assert_private(self, raw):
        for secret in (TOKEN, AUTH, PASSWORD, FINGERPRINT, 'originDigest', 'roleToken',
                       '"credentials"', '"secret"', '"fingerprint"',
                       'workflow-private.invalid', 'privateCallback', 'privateTicket'):
            self.assertNotIn(secret, raw)

    async def test_unconfigured_get_has_safe_defaults_without_decryption_or_dispatch(self):
        with patch.object(self.store, 'account', side_effect=AssertionError('Do not decrypt credentials')):
            workflows = await self.get()
            state = await self.get('/api/state')
        expected_ids = {self.accounts[provider] for provider in ('cs', 'wushuang', 'dream', 'dianfeng')}
        self.assertEqual(set(workflows), {'policies', 'runs'})
        self.assertEqual(set(workflows['policies']), expected_ids)
        self.assertEqual(workflows['runs'], {})
        for record in workflows['policies'].values():
            self.assertFalse(record['configured'])
            self.assertEqual(record['policy'], normalize_policy())
        self.assertEqual(state['dailyWorkflows'], workflows['policies'])
        self.assertEqual(state['workflowRuns'], {})
        self.assertIn('daily_workflow', state['capabilities']['providers']['dianfeng'])
        self.assert_private(json.dumps(workflows) + json.dumps(state))
        self.assertEqual(self.hub.calls, [])

    async def test_batch_save_is_scoped_independent_and_get_never_decrypts_saved_records(self):
        ids = [self.accounts['cs'], self.accounts['dream']]
        response = await self.save(ids)
        self.assertEqual(response.status, 200, await response.text())
        body = await response.json()
        for account_id in ids:
            self.assertTrue(body['policies'][account_id]['configured'])
            self.assertEqual(body['policies'][account_id]['policy']['steps'], ['daily', 'daily_rewards'])
        self.assertFalse(body['policies'][self.accounts['wushuang']]['configured'])
        response = await self.save([self.accounts['cs']], self.policy(['daily']))
        self.assertEqual(response.status, 200, await response.text())
        with patch.object(self.store, 'account', side_effect=AssertionError('GET must not decrypt')):
            refreshed = await self.get()
            state = await self.get('/api/state')
        self.assertEqual(refreshed['policies'][ids[0]]['policy']['steps'], ['daily'])
        self.assertEqual(refreshed['policies'][ids[1]]['policy']['steps'], ['daily', 'daily_rewards'])
        self.assertEqual(state['dailyWorkflows'], refreshed['policies'])
        self.assertEqual(self.store.rows('SELECT * FROM jobs'), [])
        self.assert_private(json.dumps(body) + json.dumps(refreshed) + json.dumps(state))
        self.assertEqual(self.hub.calls, [])

    async def test_post_accepts_only_exact_schema_and_valid_account_id_arrays(self):
        valid = {'accountIds': [self.accounts['cs']], 'policy': self.policy(['daily'])}
        invalid = [None, [], 'text', False, 1, {}, {'accountIds': valid['accountIds']},
                   {'policy': valid['policy']}, {'accountIds': [], 'policy': valid['policy']},
                   {'accountIds': self.accounts['cs'], 'policy': valid['policy']}]
        invalid.extend({'accountIds': [self.accounts['cs'], bad], 'policy': valid['policy']}
                       for bad in (None, True, 1, [], {}, self.accounts['cs']))
        invalid.extend(dict(valid, **{key: value}) for key, value in (
            ('provider', 'dream'), ('action', 'daily_workflow'), ('options', {}),
            ('originDigest', TOKEN), ('password', PASSWORD)))
        for payload in invalid:
            with self.subTest(payload=payload):
                await self.assert_refused(payload)

    async def test_invalid_or_consumptive_policy_cannot_change_existing_batch(self):
        ids = [self.accounts['cs'], self.accounts['dream']]
        response = await self.save(ids)
        self.assertEqual(response.status, 200, await response.text())
        invalid = [None, {}, [], {'steps': []}, {'steps': ['daily', 'daily']},
                   {'steps': ['redeem_codes']}, {'steps': ['salt_follow']}, {'steps': ['store_purchase']},
                   {'steps': ['weekly_run']},
                   {'steps': ['weekly_read', 'weekly_run'], 'weekly': {'eventTypes': [1]}},
                   {'steps': ['weekly_run'], 'weekly': {'eventTypes': [True]}},
                   {'steps': ['weekly_run'], 'weekly': {'eventTypes': [1], 'targetRounds': True}},
                   {'steps': ['weekly_run'], 'weekly': {'eventTypes': [1], 'maxActions': 1}},
                   {'steps': ['daily'], 'schedule': {'enabled': 1, 'time': '08:05'}},
                   {'steps': ['daily'], 'schedule': {'enabled': True, 'time': '8:05'}},
                   {'steps': ['daily'], 'credentials': {'roleToken': TOKEN}}]
        for policy in invalid:
            with self.subTest(policy=policy):
                await self.assert_refused({'accountIds': ids, 'policy': policy})

    async def test_missing_and_unverified_accounts_reject_entire_batch(self):
        cs = self.accounts['cs']
        response = await self.save([cs], self.policy(['daily']))
        self.assertEqual(response.status, 200, await response.text())
        self.store.mark_account(self.accounts['dream'], 'awaiting')
        for bad in ('missing', self.accounts['dream']):
            with self.subTest(bad=bad):
                await self.assert_refused({'accountIds': [cs, bad], 'policy': self.policy(['daily_rewards'])})
        before = self.snapshot()
        for endpoint, payload in (
            ('/api/jobs', {'action': 'daily_workflow', 'accounts': [self.accounts['dream']], 'options': {}}),
            ('/api/tasks', {'kind': 'daily_workflow', 'accountIds': [self.accounts['dream']], 'options': {}})):
            response = await self.client.post(endpoint, json=payload)
            self.assertEqual(response.status, 400, await response.text())
            self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.hub.calls, [])

    async def test_verified_dianfeng_can_save_daily_workflow(self):
        response=await self.save([self.accounts['dianfeng']],self.policy(['daily','daily_rewards']))
        self.assertEqual(response.status,200,await response.text())
        body=await response.json()
        self.assertEqual(body['policies'][self.accounts['dianfeng']]['provider'],'dianfeng')
        self.assertEqual(self.hub.calls,[])

    async def test_public_runs_strip_private_frozen_records_and_arbitrary_callback_fields(self):
        account_id = self.accounts['cs']
        save_policies(self.store, [account_id], self.policy(['daily']))
        internal = load_policy(self.store, account_id)
        self.store.set_setting('workflowRuns:' + account_id, [{
            'id': 'public-run', 'accountId': account_id, 'provider': 'cs', 'serverId': '1',
            'roleId': '100', 'originDigest': internal['originDigest'], 'state': 'done',
            'policy': {'session': TOKEN, 'password': PASSWORD},
            'scheduleTicket': {'id': 'public-ticket', 'accountId': account_id,
                               'slot': '2026-10-24 08:05', 'state': 'queued',
                               'policyRecord': internal, 'privateTicket': AUTH},
            'steps': [{'step': 'daily', 'status': 'done', 'note': TOKEN,
                       'privateCallback': {'password': PASSWORD, 'session': AUTH}}],
        }])
        self.store.set_setting('workflowRuns:deleted-account', [{'password': PASSWORD}])
        with patch.object(self.store, 'account', side_effect=AssertionError('GET must not decrypt')):
            workflows = await self.get()
            state = await self.get('/api/state')
        run = workflows['runs'][account_id][0]
        self.assertEqual(run['state'], 'done')
        self.assertEqual(run['scheduleTicket']['id'], 'public-ticket')
        self.assertEqual(run['steps'][0]['status'], 'done')
        self.assertEqual(state['workflowRuns'], workflows['runs'])
        self.assertNotIn('deleted-account', workflows['runs'])
        self.assert_private(json.dumps(workflows) + json.dumps(state))

    async def test_explicit_weekly_opt_in_remains_scoped_without_job_creation(self):
        policy = self.policy(['daily', 'weekly_run'])
        policy['weekly'] = {'eventTypes': [2], 'targetRounds': 3}
        response = await self.save([self.accounts['dream']], policy)
        self.assertEqual(response.status, 200, await response.text())
        record = (await response.json())['policies'][self.accounts['dream']]
        self.assertEqual(record['policy']['weekly'], {'eventTypes': [2], 'targetRounds': 3})
        self.assertEqual(self.store.rows('SELECT * FROM jobs'), [])
        self.assertEqual(self.hub.calls, [])

    async def test_saved_policies_survive_http_and_store_restart_without_scheduling(self):
        response = await self.save([self.accounts['cs']], self.policy(['daily_rewards']))
        self.assertEqual(response.status, 200, await response.text())
        expected = (await self.get())['policies']
        await self.client.close()
        self.store = Store(self.temp.name)
        await self.start_app()
        self.assertEqual((await self.get())['policies'], expected)
        self.assertEqual(self.store.rows('SELECT * FROM jobs'), [])
        self.assertEqual(self.hub.calls, [])

    async def test_delete_cleans_only_target_workflow_policy_ledger_and_run_claim_prefixes(self):
        target, other = self.accounts['cs'], self.accounts['dream']
        save_policies(self.store, [target, other], self.policy(['daily']))
        keys = {}
        for account_id in (target, other, target + '-similar'):
            for key in ('workflowRuns:' + account_id, 'workflowSchedule:' + account_id,
                        'workflowScheduleDay:' + account_id + ':2026-10-24',
                        'workflowRunClaim:' + account_id + ':run-1'):
                keys[key] = {'privateFixture': account_id}
                self.store.set_setting(key, keys[key])
        response = await self.client.delete('/api/accounts/' + target,
                                            headers={'Content-Type': 'application/json'})
        self.assertEqual(response.status, 200, await response.text())
        self.assertNotIn(target, {row['id'] for row in self.store.accounts()})
        for key, value in keys.items():
            owned = key in ('workflowRuns:' + target, 'workflowSchedule:' + target) or key.startswith(
                ('workflowScheduleDay:' + target + ':', 'workflowRunClaim:' + target + ':'))
            self.assertEqual(self.store.setting(key), None if owned else value)
        self.assertIsNone(self.store.setting('dailyWorkflow:' + target))
        self.assertIsNotNone(self.store.setting('dailyWorkflow:' + other))
        self.assertEqual(self.hub.calls, [])

    async def test_cross_origin_content_type_malformed_json_and_oversize_writes_do_not_mutate(self):
        before = self.snapshot()
        payload = {'accountIds': [self.accounts['cs']], 'policy': self.policy(['daily'])}
        for headers in ({'Origin': 'https://external.invalid'}, {'Sec-Fetch-Site': 'cross-site'},
                        {'Host': 'external.invalid'}):
            response = await self.client.post('/api/workflows', json=payload, headers=headers)
            self.assertEqual(response.status, 403, await response.text())
            self.assertEqual(self.snapshot(), before)
        for body, content_type, expected in ((json.dumps(payload), 'text/plain', 415),
                                              ('{"accountIds":', 'application/json', 400),
                                              (' ' * 48001, 'application/json', 413)):
            response = await self.client.post('/api/workflows', data=body,
                                              headers={'Content-Type': content_type})
            self.assertEqual(response.status, expected, await response.text())
            self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.hub.calls, [])


class WorkflowControlRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(self.temp.name)
        self.scenario = workflow_fixture.Scenario()
        self.runner = Runner(self.store, client_factory=workflow_fixture.Factory(self.scenario, 'normal'),
                             daily_factory=workflow_fixture.Factory(self.scenario, 'daily'),
                             rewards_factory=workflow_fixture.Factory(self.scenario, 'rewards'))
        self.pacing = patch.object(jobs, 'asyncio', rewards_fixture.FastPacing())
        self.pacing.start()
        self.account = self.store.save_verified_account(
            'workflow stop fixture', '创世', 'group',
            {'url': 'ws://offline.invalid/agent', 'roleToken': 'fixture-only',
             'sessionProvider': 'cs', 'serverId': 1, 'version': 'fixture'},
            {'roleId': '42', 'serverId': 1, 'sessionProvider': 'cs'})

    async def asyncTearDown(self):
        await self.runner.close()
        self.pacing.stop()
        self.store.db.close()
        self.temp.cleanup()

    async def test_stop_from_basic_helper_internal_checkpoint_stays_stopped(self):
        save_policies(self.store, [self.account], {'steps': ['daily', 'daily_rewards']})
        self.scenario.hang = True
        job = self.runner.create('daily_workflow', [self.account])
        await asyncio.wait_for(self.scenario.entered.wait(), 2)
        task = self.runner.tasks[job]
        self.runner.control(job, 'stop')
        self.scenario.release.set()
        await asyncio.wait_for(asyncio.shield(task), 5)
        run = load_runs(self.store, self.account)[-1]
        self.assertEqual(run['state'], 'stopped')
        self.assertEqual([row['status'] for row in run['steps']], ['stopped', 'pending'])
        self.assertEqual(self.store.rows('SELECT state FROM items WHERE job_id=?', (job,))[0]['state'], 'stopped')
        self.assertFalse(any(kind == 'rewards' for kind, _ in self.scenario.trace))
        self.assertFalse(any(command == 'system_claimhangupreward' for _, command in self.scenario.trace))
        self.assertEqual(self.scenario.connections, self.scenario.closed)

    async def test_stop_during_weekly_post_action_snapshot_stays_stopped_without_replay(self):
        save_policies(self.store, [self.account], {
            'steps': ['weekly_run', 'daily'], 'weekly': {'eventTypes': [1], 'targetRounds': 1}})
        calls = []
        scenario = self.scenario

        class WeeklyClient:
            server_time_ms = scenario.server_time_ms

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                pass

            async def request(self, command, params):
                calls.append(command)
                if command == 'role_getroleinfo':
                    return deepcopy(scenario.body)
                if command == 'hero_recruit':
                    return {}
                raise AssertionError('Unexpected fixture request')

        self.runner.weekly_factory = lambda _: WeeklyClient()
        action = {'type': 1, 'command': 'hero_recruit', 'params': {'number': 1}, 'number': 1,
                  'before': {'itemId': 1001, 'event': {'progress': 0}}, 'cooldownField': 'fixtureCD'}
        plan = {'events': [], 'blocked': [], 'skipped': [], 'actions': [action]}
        snapshots = []

        async def snapshot(runner, job_id, account_id, client, credentials, params, expected):
            snapshots.append(True)
            if len(snapshots) == 2:
                runner.control(job_id, 'stop')
                # This is the existing helper's internal Runner.checkpoint,
                # inside run_weekly's post-action broad exception boundary.
                await runner.checkpoint(job_id, account_id)
            return deepcopy(scenario.body), {}, expected, runner.control_versions.get(job_id, 0)

        async def checked_config(*_):
            return None

        with patch.object(weekly_task, 'snapshot', side_effect=snapshot), patch.object(
                weekly_task, 'candidate_config', return_value=None), patch.object(
                weekly_task, 'verify_runtime_config', side_effect=checked_config), patch.object(
                weekly_task, 'plan_weekly_events', return_value=plan):
            job = self.runner.create('daily_workflow', [self.account])
            task = self.runner.tasks[job]
            await asyncio.wait_for(asyncio.shield(task), 5)
        run = load_runs(self.store, self.account)[-1]
        self.assertEqual(run['state'], 'stopped')
        self.assertEqual([row['status'] for row in run['steps']], ['stopped', 'pending'])
        self.assertEqual(calls.count('hero_recruit'), 1)
        self.assertEqual(len(snapshots), 2)
        self.assertEqual(self.scenario.trace, [])
        self.assertEqual(self.store.setting('weekly:' + self.account)['status'], 'stopped')

    async def test_old_schedule_and_workflow_schedule_select_disjoint_accounts_and_skip_busy(self):
        scheduled = self.account
        busy = self.store.save_verified_account(
            'busy workflow', '创世', 'group',
            {'url': 'ws://offline.invalid/agent', 'roleToken': 'fixture-busy',
             'sessionProvider': 'cs', 'serverId': 1},
            {'roleId': '43', 'serverId': 1, 'sessionProvider': 'cs'})
        legacy = self.store.save_verified_account(
            'legacy schedule', '创世', 'group',
            {'url': 'ws://offline.invalid/agent', 'roleToken': 'fixture-legacy',
             'sessionProvider': 'cs', 'serverId': 1},
            {'roleId': '44', 'serverId': 1, 'sessionProvider': 'cs'})
        save_policies(self.store, [scheduled, busy], {
            'steps': ['daily'], 'schedule': {'enabled': True, 'time': '08:05'}})
        self.store.set_setting('schedule', {'enabled': True, 'time': '08:05', 'group': '全部'})
        self.store.execute("INSERT INTO jobs(id,action,state,created_at) VALUES('busy','daily','running','fixture')")
        self.store.execute("INSERT INTO items(job_id,account_id,state) VALUES('busy',?,'running')", (busy,))
        instant = dt.datetime(2026, 10, 24, 8, 5, tzinfo=dt.timezone(dt.timedelta(hours=8)))

        class Clock(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)

        async def single_iteration(_):
            raise asyncio.CancelledError()

        created = []

        def create(action, account_ids, options=None, *, schedule_ticket=None):
            created.append((action, list(account_ids), deepcopy(schedule_ticket)))
            return 'fixture-job'

        clock = SimpleNamespace(datetime=Clock, timezone=dt.timezone, timedelta=dt.timedelta)
        with patch.object(jobs, 'dt', clock), patch.object(jobs, 'asyncio', SimpleNamespace(sleep=single_iteration)), patch.object(
                self.runner, 'create', side_effect=create):
            with self.assertRaises(asyncio.CancelledError):
                await self.runner.scheduler()
        self.assertEqual([(action, ids) for action, ids, _ in created],
                         [('daily', [legacy]), ('daily_workflow', [scheduled])])
        self.assertEqual(created[1][2]['state'], 'queued')
        self.assertIn('originDigest', created[1][2]['policyRecord'])
        self.assertEqual(self.store.setting('workflowSchedule:' + busy)['state'], 'skipped_busy')
        self.assertEqual(self.scenario.trace, [])


if __name__ == '__main__':
    unittest.main()
