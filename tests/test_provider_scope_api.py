"""Four-provider HTTP boundaries and scheduler selection, with local fixtures.

Only the aiohttp loopback test server is opened. All game, login and task
dispatch operations are fixture methods, and GET tests forbid decryption.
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
from daily_workflow import save_policies
from jobs import Runner
import jobs
from provider_scope import ACCOUNT_MAPS, GAMES, project_state
from storage import Store
from task_catalog import task_capabilities
from test_refine_service import fixture_assets, fixture_policy


TOKEN = 'PROVIDER-SCOPE-OFFLINE-TOKEN-NEVER-PUBLISH'
PASSWORD = 'PROVIDER-SCOPE-OFFLINE-PASSWORD-NEVER-PUBLISH'


class NoGameLogin:
    def __init__(self, hub, provider):
        self.hub, self.provider = hub, provider

    async def login(self, *args, **kwargs):
        return self.hub.refuse('login:' + self.provider)

    async def discover(self, *args, **kwargs):
        return self.hub.refuse('discover:' + self.provider)

    async def list_roles(self, *args, **kwargs):
        return self.hub.refuse('roles:' + self.provider)

    async def captcha(self, *args, **kwargs):
        return self.hub.refuse('captcha:' + self.provider)


class NoGameHub:
    def __init__(self):
        self.calls = []
        for provider in GAMES:
            setattr(self, provider + '_login', NoGameLogin(self, provider))

    def refuse(self, method, *args, **kwargs):
        self.calls.append(method)
        raise AssertionError('Provider boundary must precede login or game access')

    def prepare_session(self, *args, **kwargs):
        return self.refuse('prepare_session')

    def client(self, *args, **kwargs):
        return self.refuse('client')


class ScopeRunner:
    def __init__(self, store, *, session_hub):
        self.store, self.calls = store, []

    async def scheduler(self):
        await asyncio.Event().wait()

    async def close(self):
        pass

    def create(self, action, accounts, options=None):
        self.calls.append(('create', action, deepcopy(accounts), deepcopy(options)))
        return 'offline-created-job'

    def control(self, job_id, value):
        self.calls.append(('control', job_id, value))
        self.store.execute('UPDATE jobs SET control=? WHERE id=?', (value, job_id))

    async def read_club(self, *args):
        self.calls.append(('club', *args))
        raise AssertionError('Foreign club read must be rejected before runner')


class ProviderScopeApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        workspace = ROOT.parent.parent
        (workspace / 'work').mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix='provider-scope-api-', dir=workspace / 'work')
        self.store = Store(self.temp.name)
        self.accounts = {}
        for index, (provider, game) in enumerate(GAMES.items()):
            rid = str(101 + index)
            credentials = {'url': 'ws://scope-private.invalid/agent', 'roleToken': TOKEN + provider,
                           'sessionProvider': provider, 'serverId': 1}
            account_id = self.store.save_verified_account('离线' + provider, game, provider + '-group',
                credentials, {'roleId': rid, 'serverId': 1, 'sessionProvider': provider})
            self.accounts[provider] = account_id
            for key in ('salt', 'club', 'follow', 'rewards', 'weekly', 'redemptions', 'itemUse', 'roundRewards', 'arenaRun', 'arenaGuard', 'mainline', 'bootstrap', 'cultivation'):
                self.store.set_setting(key + ':' + account_id, {'fixtureProvider': provider, 'accountId': account_id})
            if provider != 'dianfeng':
                assets, _, _ = fixture_assets(provider, rid)
                self.store.set_setting('assets:' + account_id, assets)
                self.store.set_setting('refineRules:' + account_id, {'ownRoleId': rid, 'provider': provider,
                    'serverId': 1, 'rules': {}})
                save_policies(self.store, [account_id], {'steps': ['daily']})
                self.store.set_setting('workflowRuns:' + account_id, [
                    {'id': 'history-' + provider, 'accountId': account_id, 'provider': provider,
                     'roleId': rid, 'serverId': '1', 'state': 'done',
                     'steps': [{'step': 'daily', 'status': 'done'}]}])
                self.store.set_setting('redeemCodes:' + provider, ['fixture-code-' + provider])
            else:
                self.store.set_setting('assets:' + account_id, {'provider': provider, 'role': {'roleId': rid}})
        self.cs_extra = self.store.save_verified_account(
            '第二创世号', '创世', 'cs-extra',
            {'url': 'ws://scope-private.invalid/agent', 'roleToken': TOKEN + 'extra',
             'sessionProvider': 'cs', 'serverId': 1},
            {'roleId': '201', 'serverId': 1, 'sessionProvider': 'cs'})
        for provider in GAMES:
            self.add_job('pure-' + provider, [self.accounts[provider]])
            self.store.log('pure-' + provider, self.accounts[provider], 'own-event-' + provider)
            self.store.log('pure-' + provider, None, 'job-event-' + provider)
        self.add_job('mixed', [self.accounts['cs'], self.accounts['dream']])
        self.add_job('empty', [])
        self.store.log('mixed', self.accounts['cs'], 'mixed-own-cs-event')
        self.store.log('mixed', self.accounts['dream'], 'mixed-foreign-dream-event')
        self.store.log('mixed', None, 'mixed-global-event')
        self.store.log(None, None, 'unscoped-global-event')
        self.legacy_schedule = {'enabled': True, 'time': '10:03', 'group': '全部'}
        self.store.set_setting('schedule', self.legacy_schedule)
        self.hub, self.hosts = NoGameHub(), set()
        self.app = make_app(self.temp.name, {'127.0.0.1'}, self.hosts, store=self.store,
                            session_hub=self.hub, runner_factory=ScopeRunner)
        self.runner = self.app['runner']
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.hosts.add(self.client.server.host + ':' + str(self.client.server.port))

    async def asyncTearDown(self):
        await self.client.close()
        self.temp.cleanup()

    def add_job(self, job_id, accounts):
        self.store.execute('INSERT INTO jobs(id,action,state,created_at) VALUES(?,?,?,?)',
                           (job_id, 'daily', 'running', job_id))
        for account_id in accounts:
            self.store.execute('INSERT INTO items(job_id,account_id,state) VALUES(?,?,?)',
                               (job_id, account_id, 'running'))

    def snapshot(self):
        return {table: self.store.rows('SELECT * FROM ' + table + ' ORDER BY rowid')
                for table in ('accounts', 'jobs', 'items', 'settings', 'events')}

    def ids(self, provider):
        return {self.accounts[provider]} | ({self.cs_extra} if provider == 'cs' else set())

    async def get_json(self, endpoint):
        response = await self.client.get(endpoint)
        self.assertEqual(response.status, 200, await response.text())
        return await response.json()

    async def refused(self, method, endpoint, payload=None):
        before, calls = self.snapshot(), deepcopy(self.runner.calls)
        kwargs = {'json': payload} if payload is not None else {}
        if method != 'GET' and payload is None:
            kwargs['headers'] = {'Content-Type': 'application/json'}
        response = await self.client.request(method, endpoint, **kwargs)
        self.assertEqual(response.status, 400, await response.text())
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.runner.calls, calls)
        self.assertEqual(self.hub.calls, [])
        text = await response.text()
        self.assertNotIn(TOKEN, text)
        self.assertNotIn(PASSWORD, text)

    async def test_all_four_game_pages_work_and_unknown_page_is_not_found(self):
        for provider in GAMES:
            response = await self.client.get('/game/' + provider)
            self.assertEqual(response.status, 200, await response.text())
            self.assertIn('html', response.headers.get('Content-Type', ''))
        for provider in ('unknown', 'CS', '创世'):
            response = await self.client.get('/game/' + provider)
            self.assertEqual(response.status, 404, await response.text())
        self.assertEqual(self.hub.calls, [])

    async def test_overview_keeps_all_32_active_jobs_beyond_recent_history_limit(self):
        self.store.execute("UPDATE jobs SET state='done',created_at='2026-10-01T00:00:00'")
        active=set()
        for index in range(32):
            job_id=f'active-{index:02d}';active.add(job_id)
            self.add_job(job_id,[self.accounts['cs']])
            self.store.execute("UPDATE jobs SET action='salt_follow',created_at=? WHERE id=?",(f'2026-10-25T00:00:{index:02d}',job_id))
        for index in range(40):
            job_id=f'recent-{index:02d}'
            self.add_job(job_id,[self.accounts['cs']])
            self.store.execute("UPDATE jobs SET state='done',created_at=? WHERE id=?",(f'2026-10-26T00:00:{index:02d}',job_id))
        value=await self.get_json('/api/state?view=compact')
        self.assertTrue(active <= {job['id'] for job in value['jobs']})
        self.assertEqual(sum(job['id'].startswith('recent-') for job in value['jobs']),30)
        self.assertEqual(self.hub.calls,[])

    async def test_status_read_rejects_foreign_account_before_connection(self):
        await self.refused('POST','/api/account-status?provider=cs',{'accountId':self.accounts['dream']})
        response=await self.client.post('/api/account-status',json={'accountId':self.accounts['cs']})
        self.assertEqual(response.status,400)

    async def test_scoped_state_filters_accounts_maps_jobs_events_tasks_and_capabilities_without_decryption(self):
        with patch.object(self.store, 'account', side_effect=AssertionError('GET must not decrypt')):
            for provider in GAMES:
                with self.subTest(provider=provider):
                    value = await self.get_json('/api/state?provider=' + provider)
                    ids = self.ids(provider)
                    self.assertEqual(value['pageProvider'], provider)
                    self.assertEqual({row['id'] for row in value['accounts']}, ids)
                    for key in ACCOUNT_MAPS:
                        if key in value:
                            self.assertTrue(set(value[key]) <= ids, (provider, key))
                    self.assertEqual({row['id'] for row in value['jobs']}, {'pure-' + provider})
                    self.assertTrue(all(event.get('account_id') in ids or event.get('job_id') == 'pure-' + provider
                                        for event in value['events']))
                    self.assertNotIn('mixed-global-event', {row['message'] for row in value['events']})
                    self.assertNotIn('unscoped-global-event', {row['message'] for row in value['events']})
                    self.assertEqual(value['tasks'], [
                        {**task, 'providers': [provider]} for task in task_capabilities(provider)])
                    self.assertTrue(all(task['providers'] == [provider] for task in value['tasks']))
                    self.assertEqual(set(value['capabilities']['providers']), {provider})
                    self.assertEqual(set(value['redeemCodes']), {provider})
                    raw = json.dumps(value)
                    for other in set(self.accounts) - {provider}:
                        self.assertNotIn(self.accounts[other], raw)
                    for secret in (TOKEN, PASSWORD, 'roleToken', 'originDigest', 'scope-private.invalid'):
                        self.assertNotIn(secret, raw)
        self.assertEqual(self.hub.calls, [])

    async def test_overview_keeps_all_providers_and_mixed_jobs(self):
        with patch.object(self.store, 'account', side_effect=AssertionError('GET must not decrypt')):
            value = await self.get_json('/api/state')
        self.assertEqual({row['id'] for row in value['accounts']}, set(self.accounts.values()) | {self.cs_extra})
        self.assertIn('mixed', {row['id'] for row in value['jobs']})
        self.assertEqual(set(value['capabilities']['providers']), set(GAMES))

    async def test_single_account_workbench_scopes_maps_and_shows_its_batch_progress(self):
        selected=self.accounts['cs']
        with patch.object(self.store,'account',side_effect=AssertionError('View must not decrypt')):
            value=await self.get_json('/api/state?provider=cs&view=compact&accountId='+selected)
        self.assertEqual([a['id'] for a in value['accounts']],[selected])
        self.assertEqual({a['id'] for a in value['accountDirectory']},{selected,self.cs_extra})
        self.assertTrue(all(set(row)=={'id','label','group_name'} for row in value['accountDirectory']))
        for key in ACCOUNT_MAPS:
            self.assertTrue(set(value.get(key,{}))<={selected},key)
        mixed=next(job for job in value['jobs'] if job['id']=='mixed')
        self.assertTrue(mixed['scopePartial'])
        self.assertEqual([i['account_id'] for i in mixed['items']],[selected])
        self.assertNotIn('mixed-foreign-dream-event',{e['message'] for e in value['events']})
        self.assertEqual(self.hub.calls,[])

    async def test_workbench_refuses_missing_foreign_and_repeated_account_ids(self):
        for query in ('provider=cs&accountId='+self.accounts['dream'],
                      'provider=cs&accountId=missing',
                      'provider=cs&accountId='+self.accounts['cs']+'&accountId='+self.cs_extra,
                      'accountId='+self.accounts['cs']):
            await self.refused('GET','/api/state?'+query)

    async def test_arena_progress_is_compact_scoped_and_delete_clears_its_intent(self):
        account_id = self.accounts['cs']
        attempt = {'status': 'uncertain', 'command': 'fight_startpvp'}
        self.store.set_setting('arenaAttempt:' + account_id, attempt)
        with patch.object(self.store, 'account', side_effect=AssertionError('GET must not decrypt')):
            for view in ('compact', 'full'):
                value = await self.get_json('/api/state?provider=cs&view=' + view)
                self.assertEqual(set(value['arenaRuns']), {account_id})
                self.assertEqual(value['arenaRuns'][account_id]['fixtureProvider'], 'cs')
                self.assertEqual(set(value['arenaGuards']), {account_id})
                self.assertNotIn('arenaAttempt', value)
        self.store.execute('UPDATE jobs SET state=?', ('done',))
        self.store.execute('UPDATE items SET state=?', ('done',))
        response = await self.client.delete('/api/accounts/' + account_id + '?provider=cs', json={})
        self.assertEqual(response.status, 200, await response.text())
        self.assertIsNone(self.store.setting('arenaRun:' + account_id))
        self.assertIsNone(self.store.setting('arenaAttempt:' + account_id))
        self.assertIsNone(self.store.setting('arenaGuard:' + account_id))
        self.assertIsNotNone(self.store.setting('arenaRun:' + self.accounts['wushuang']))
        self.assertEqual(self.hub.calls, [])

    async def test_arena_guard_foreign_batch_rejected_before_decryption(self):
        for action in ('save','start','stop'):
            payload={'accountIds':[self.cs_extra,self.accounts['wushuang']],'action':action}
            if action=='save':payload['policy']={'targetRank':3,'floorRank':5}
            with patch.object(self.store,'account',side_effect=AssertionError('Must reject foreign account first')):
                await self.refused('POST','/api/arena/guard?provider=cs',payload)

    async def test_arena_guard_api_save_start_stop_without_game_access(self):
        import arena_guard
        from arena_policy import BJ
        endpoint='/api/arena/guard?provider=cs'
        ids=[self.cs_extra]
        response=await self.client.post(endpoint,json={'accountIds':ids,'action':'save',
            'policy':{'targetRank':3,'floorRank':5}})
        self.assertEqual(response.status,200,await response.text())
        value=(await response.json())['arenaGuards'][self.cs_extra]
        self.assertEqual((value['targetRank'],value['floorRank'],value['enabled']),(3,5,False))
        self.assertNotIn('identity',value)
        with patch.object(arena_guard,'local_now',return_value=dt.datetime(2026,10,25,12,tzinfo=BJ)):
            response=await self.client.post(endpoint,json={'accountIds':ids,'action':'start'})
            self.assertEqual(response.status,200,await response.text())
            self.assertTrue((await response.json())['arenaGuards'][self.cs_extra]['enabled'])
        response=await self.client.post(endpoint,json={'accountIds':ids,'action':'stop'})
        self.assertEqual(response.status,200,await response.text())
        self.assertFalse((await response.json())['arenaGuards'][self.cs_extra]['enabled'])
        with patch.object(self.store,'account',side_effect=AssertionError('State must not decrypt')):
            state=await self.get_json('/api/state?provider=cs&view=compact')
        self.assertNotIn('identity',state['arenaGuards'][self.cs_extra])
        self.assertNotIn('scope-private.invalid',json.dumps(state))
        self.assertEqual(self.hub.calls,[])

    async def test_progression_maps_are_compact_scoped_and_intents_are_private(self):
        for provider, account_id in self.accounts.items():
            for key in ('mainlineAttempt:', 'bootstrapAttempt:', 'cultivationAttempt:'):
                self.store.set_setting(key + account_id, {'status': 'uncertain', 'command': 'private-intent'})
        with patch.object(self.store, 'account', side_effect=AssertionError('GET must not decrypt')):
            for provider in GAMES:
                for view in ('compact', 'full'):
                    payload = await self.get_json('/api/state?provider=' + provider + '&view=' + view)
                    for key in ('mainlineRuns', 'bootstrapRuns', 'cultivationRuns'):
                        self.assertEqual(set(payload[key]), {self.accounts[provider]})
                        self.assertEqual(payload[key][self.accounts[provider]]['fixtureProvider'], provider)
                    self.assertNotIn('private-intent', json.dumps(payload))
        self.assertEqual(self.hub.calls, [])

    async def test_compact_state_skips_inventory_and_refining_and_foreign_settings(self):
        original = self.store.setting
        reads = []

        def setting(key, *args, **kwargs):
            reads.append(key)
            if key.startswith(('assets:', 'refineRules:')):
                raise AssertionError('Compact state must not load inventory/refining')
            return original(key, *args, **kwargs)

        with patch.object(self.store, 'setting', side_effect=setting), \
             patch.object(self.store, 'account', side_effect=AssertionError('GET must not decrypt')), \
             patch('app.refine_states', side_effect=AssertionError('Compact must not build previews')), \
             patch.object(self.store, 'accounts', wraps=self.store.accounts) as account_reads:
            value = await self.get_json('/api/state?provider=cs&view=compact')
        self.assertNotIn('assets', value)
        self.assertNotIn('refineRules', value)
        self.assertEqual({a['id'] for a in value['accounts']}, self.ids('cs'))
        self.assertEqual(account_reads.call_count, 1)
        for provider, account_id in self.accounts.items():
            if provider != 'cs':
                self.assertFalse(any(account_id in key for key in reads), reads)
        self.assertEqual(self.hub.calls, [])

    async def test_state_etag_304_and_compact_full_separation(self):
        compact = await self.client.get('/api/state?provider=cs&view=compact')
        compact_tag = compact.headers['ETag']
        self.assertEqual(compact.status, 200)
        await compact.read()
        response = await self.client.get('/api/state?provider=cs&view=compact',
                                         headers={'If-None-Match': compact_tag})
        self.assertEqual(response.status, 304)
        self.assertEqual(await response.read(), b'')
        full = await self.client.get('/api/state?provider=cs', headers={'If-None-Match': compact_tag})
        self.assertEqual(full.status, 200)
        self.assertNotEqual(full.headers['ETag'], compact_tag)
        value = await full.json()
        self.assertIn('assets', value)
        self.assertIn('refineRules', value)
        self.assertTrue(set(value['assets']) <= self.ids('cs'))
        self.assertEqual(self.hub.calls, [])

    async def test_state_etag_changes_when_metadata_and_task_state_change(self):
        url = '/api/state?provider=dream&view=compact'
        first = await self.client.get(url)
        tag = first.headers['ETag']
        await first.read()
        self.store.update_account_metadata(self.accounts['dream'], 'Updated fixture', 'dream-group')
        self.store.execute('UPDATE jobs SET state=? WHERE id=?', ('done', 'pure-dream'))
        response = await self.client.get(url, headers={'If-None-Match': tag})
        self.assertEqual(response.status, 200)
        self.assertNotEqual(response.headers['ETag'], tag)
        value = await response.json()
        self.assertEqual(value['accounts'][0]['label'], 'Updated fixture')
        self.assertEqual(value['jobs'][0]['state'], 'done')
        self.assertEqual(self.hub.calls, [])

    async def test_invalid_state_view_is_rejected_without_dispatch(self):
        await self.refused('GET', '/api/state?provider=cs&view=invalid')

    async def test_mixed_foreign_and_empty_jobs_cannot_be_controlled_from_scoped_page(self):
        for job_id in ('mixed', 'pure-dream', 'empty', 'missing'):
            await self.refused('POST', '/api/jobs/' + job_id + '/control?provider=cs', {'control': 'stop'})
        response = await self.client.post('/api/jobs/pure-cs/control?provider=cs', json={'control': 'pause'})
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual(self.runner.calls, [('control', 'pure-cs', 'pause')])
        self.assertEqual(self.store.rows("SELECT control FROM jobs WHERE id='pure-dream'")[0]['control'], 'run')

    async def test_cross_provider_reads_and_account_mutations_are_rejected_before_service(self):
        foreign, own = self.accounts['dream'], self.accounts['cs']
        await self.refused('GET', '/api/club?provider=cs&accountId=' + foreign)
        await self.refused('POST', '/api/club/refresh?provider=cs', {'accountId': foreign})
        await self.refused('PATCH', '/api/accounts/' + foreign + '?provider=cs', {'label': 'bad', 'group': 'bad'})
        await self.refused('DELETE', '/api/accounts/' + foreign + '?provider=cs')
        await self.refused('POST', '/api/salt/settings?provider=cs', {'accountId': foreign, 'speed': True})
        await self.refused('POST', '/api/refine/rules?provider=cs', {'accountId': foreign, 'policy': fixture_policy()})
        await self.refused('POST', '/api/refine/rules?provider=cs&accountId=' + foreign,
                            {'accountId': own, 'policy': fixture_policy()})
        await self.refused('POST', '/api/accounts?provider=cs',
                            {'game': '梦想', 'label': 'bad', 'group': 'bad', 'roleToken': TOKEN})
        response = await self.client.patch('/api/accounts/' + own + '?provider=cs',
                                          json={'label': '本端新备注', 'group': 'cs-group'})
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual((await response.json())['account']['game'], '创世')

    async def test_own_account_delete_is_allowed_without_affecting_other_providers(self):
        other_before = self.store.rows('SELECT * FROM accounts WHERE id=?', (self.accounts['dream'],))[0]
        for prefix in ('roundRewards:', 'roundRewardHistory:', 'itemUse:', 'itemUseHistory:',
                       'mainline:', 'mainlineAttempt:', 'bootstrap:', 'bootstrapAttempt:', 'cultivation:', 'cultivationAttempt:'):
            self.store.set_setting(prefix + self.cs_extra, {'fixtureAccount': self.cs_extra})
            self.store.set_setting(prefix + self.accounts['dream'], {'fixtureAccount': self.accounts['dream']})
        response = await self.client.delete('/api/accounts/' + self.cs_extra + '?provider=cs',
                                           headers={'Content-Type': 'application/json'})
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual(self.store.rows('SELECT * FROM accounts WHERE id=?', (self.cs_extra,)), [])
        self.assertEqual(self.store.rows('SELECT * FROM accounts WHERE id=?', (self.accounts['dream'],))[0], other_before)
        for prefix in ('roundRewards:', 'roundRewardHistory:', 'itemUse:', 'itemUseHistory:',
                       'mainline:', 'mainlineAttempt:', 'bootstrap:', 'bootstrapAttempt:', 'cultivation:', 'cultivationAttempt:'):
            self.assertIsNone(self.store.setting(prefix + self.cs_extra))
            self.assertEqual(self.store.setting(prefix + self.accounts['dream']),
                             {'fixtureAccount': self.accounts['dream']})

    async def test_own_refine_policy_save_is_allowed_and_never_updates_foreign_rule(self):
        own, other = self.accounts['cs'], self.accounts['dream']
        foreign = self.store.setting('refineRules:' + other)
        response = await self.client.post('/api/refine/rules?provider=cs',
                                          json={'accountId': own, 'policy': fixture_policy()})
        self.assertEqual(response.status, 200, await response.text())
        body = await response.json()
        self.assertEqual(body['provider'], 'cs')
        self.assertEqual(body['ownRoleId'], '101')
        self.assertIn('101:1', body['rules'])
        self.assertEqual(self.store.setting('refineRules:' + other), foreign)
        self.assertEqual(self.hub.calls, [])
        self.assertEqual(self.runner.calls, [])

    async def test_jobs_tasks_and_nested_account_policy_keys_cannot_cross_provider(self):
        own, foreign = self.accounts['cs'], self.accounts['dream']
        for endpoint, action_key, account_key in (('/api/jobs', 'action', 'accounts'),
                                                   ('/api/tasks', 'kind', 'accountIds')):
            await self.refused('POST', endpoint + '?provider=cs', {action_key: 'probe', account_key: [own, foreign]})
            await self.refused('POST', endpoint + '?provider=cs', {action_key: 'round_rewards_claim', account_key: [own],
                'options': {'accountPolicies': {own: {'fixture': True}, foreign: {'fixture': True}}}})
            await self.refused('POST', endpoint + '?provider=cs', {action_key: 'probe', account_key: [own],
                'accountId': foreign})
        response = await self.client.post('/api/jobs?provider=cs',
                                          json={'action': 'probe', 'accounts': [own], 'options': {}})
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual(self.runner.calls[-1], ('create', 'probe', [own], {}))

    async def test_scoped_workflow_get_and_batch_save_do_not_include_or_modify_foreign_policy(self):
        own, foreign = self.accounts['cs'], self.accounts['dream']
        with patch.object(self.store, 'account', side_effect=AssertionError('GET must not decrypt')):
            current = await self.get_json('/api/workflows?provider=cs')
        self.assertEqual(set(current['policies']), self.ids('cs'))
        self.assertEqual(set(current['runs']), {own})
        await self.refused('POST', '/api/workflows?provider=cs',
                            {'accountIds': [own, foreign], 'policy': {'steps': ['daily_rewards']}})
        foreign_before = self.store.setting('dailyWorkflow:' + foreign)
        response = await self.client.post('/api/workflows?provider=cs',
            json={'accountIds': [own], 'policy': {'steps': ['daily_rewards']}})
        self.assertEqual(response.status, 200, await response.text())
        body = await response.json()
        self.assertTrue(set(body['policies']) <= self.ids('cs'))
        self.assertEqual(self.store.setting('dailyWorkflow:' + foreign), foreign_before)
        self.assertNotIn('originDigest', json.dumps(body))

    async def test_scoped_redemption_banks_return_only_the_chosen_provider(self):
        for provider in GAMES:
            value = await self.get_json('/api/redeem-codes?provider=' + provider)
            self.assertEqual(set(value['codes']), {provider})
        await self.refused('POST', '/api/redeem-codes?provider=cs',
                            {'provider': 'dream', 'codes': ['wrong-bank']})
        before = self.store.setting('redeemCodes:dream')
        response = await self.client.post('/api/redeem-codes?provider=cs',
                                          json={'provider': 'cs', 'codes': ['new-cs-code']})
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual((await response.json())['codes'], {'cs': ['new-cs-code']})
        self.assertEqual(self.store.setting('redeemCodes:dream'), before)

    async def test_login_endpoint_and_body_game_must_match_the_page_provider(self):
        payload = {'username': 'offline', 'password': PASSWORD, 'label': 'offline', 'group': 'offline'}
        targets = {'cs': '/api/login/chuangshi', 'wushuang': '/api/login/wushuang',
                   'dream': '/api/login/dream', 'dianfeng': '/api/login/dianfeng'}
        for page in GAMES:
            for target, endpoint in targets.items():
                if target != page:
                    await self.refused('POST', endpoint + '?provider=' + page, payload)
        await self.refused('POST', '/api/login/captcha?provider=dream', {})
        await self.refused('POST', '/api/login/dianfeng/roles?provider=cs',
                            {'username': 'offline', 'password': PASSWORD})
        await self.refused('POST', '/api/login/chuangshi?provider=cs', dict(payload, game='梦想'))

    async def test_onboarding_cannot_dispatch_a_foreign_provider(self):
        for page in GAMES:
            other = 'dream' if page != 'dream' else 'cs'
            for route in ('captcha', 'register', 'roles', 'login'):
                await self.refused('POST', '/api/onboarding/' + route + '?provider=' + page,
                    {'provider': other, 'username': 'offline', 'password': PASSWORD})

    async def test_unknown_empty_and_repeated_query_provider_are_rejected_without_dispatch(self):
        for query in ('provider=', 'provider=unknown', 'provider=CS', 'provider=cs&provider=cs',
                      'provider=cs&provider=dream', 'provider=dream&provider=cs'):
            with self.subTest(query=query):
                await self.refused('GET', '/api/state?' + query)
                await self.refused('GET', '/api/workflows?' + query)
                await self.refused('POST', '/api/jobs?' + query,
                                    {'action': 'probe', 'accounts': [self.accounts['cs']]})

    async def test_health_and_feature_projection_are_provider_scoped_without_decryption(self):
        with patch.object(self.store, 'account', side_effect=AssertionError('GET must not decrypt')):
            for provider in GAMES:
                health = await self.get_json('/api/health?provider=' + provider)
                self.assertEqual(health['accounts'], len(self.ids(provider)))
                features = await self.get_json('/api/features?provider=' + provider)
                self.assertTrue(all(set(feature['provider_status']) == {provider} for feature in features['features']))
        self.assertEqual(self.hub.calls, [])

    async def test_provider_schedule_save_overrides_only_its_key_and_group_scope(self):
        for index, provider in enumerate(GAMES):
            setting = {'enabled': provider != 'dianfeng', 'time': '08:' + str(10 + index),
                       'group': provider + '-group'}
            response = await self.client.post('/api/schedule?provider=' + provider, json=setting)
            self.assertEqual(response.status, 200, await response.text())
            self.assertEqual(self.store.setting('schedule:' + provider), setting)
            self.assertEqual(self.store.setting('schedule'), self.legacy_schedule)
            value = await self.get_json('/api/state?provider=' + provider)
            self.assertEqual(value['schedule'], setting)
        await self.refused('POST', '/api/schedule?provider=cs',
                            {'enabled': True, 'time': '08:00', 'group': 'dream-group'})
        self.assertEqual((await self.get_json('/api/state'))['schedule'], self.legacy_schedule)


class ProviderScopePureTests(unittest.TestCase):
    def test_all_registered_account_maps_are_scoped_and_projection_does_not_mutate_overview(self):
        state = {'accounts': [{'id': 'cs', 'game': '创世'}, {'id': 'dream', 'game': '梦想'}],
                 'jobs': [{'id': 'mixed', 'items': [{'account_id': 'cs'}, {'account_id': 'dream'}]}],
                 'events': [], 'tasks': [], 'capabilities': {'providers': {'cs': {}, 'dream': {}}}}
        for key in ACCOUNT_MAPS:
            state[key] = {'cs': {'fixture': 'own'}, 'dream': {'fixture': 'foreign'}}
        before = deepcopy(state)
        projected = project_state(state, 'cs')
        for key in ACCOUNT_MAPS:
            self.assertEqual(projected[key], {'cs': {'fixture': 'own'}})
        self.assertEqual(projected['jobs'], [])
        self.assertEqual(state, before)


class ProviderScheduleSelectionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp, self.hub = tempfile.TemporaryDirectory(), NoGameHub()
        self.store = Store(self.temp.name)
        # A client factory is provided explicitly; scheduler selection performs
        # no transport operation, and every factory fails if accidentally used.
        self.hub.refresh = self.hub.client
        self.runner = Runner(self.store, client_factory=self.hub.client, session_hub=self.hub)
        self.accounts = {}
        for index, (provider, game) in enumerate(GAMES.items()):
            self.accounts[provider] = self.store.save_verified_account(provider, game, 'selected',
                {'url': 'ws://offline.invalid/agent', 'sessionProvider': provider,
                 'serverId': 1, 'roleToken': TOKEN + provider},
                {'roleId': str(301 + index), 'serverId': 1, 'sessionProvider': provider})

    async def asyncTearDown(self):
        await self.runner.close()
        self.store.db.close()
        self.temp.cleanup()

    async def test_provider_override_busy_group_verification_and_workflow_priority(self):
        setting = {'enabled': True, 'time': '08:05', 'group': '全部'}
        self.assertEqual(set(self.runner._daily_schedule_ids(setting)),
                         {self.accounts[p] for p in ('cs', 'wushuang', 'dream','dianfeng')})
        self.store.set_setting('schedule:cs', {'enabled': False, 'time': '08:05', 'group': '全部'})
        self.assertEqual(set(self.runner._daily_schedule_ids(setting)),
                         {self.accounts[p] for p in ('wushuang', 'dream','dianfeng')})
        self.assertEqual(self.runner._daily_schedule_ids(setting, 'cs'), [self.accounts['cs']])
        save_policies(self.store, [self.accounts['cs']], {'steps': ['daily'],
            'schedule': {'enabled': True, 'time': '09:30'}})
        self.assertEqual(self.runner._daily_schedule_ids(setting, 'cs'), [])
        save_policies(self.store, [self.accounts['cs']], {'steps': ['daily'],
            'schedule': {'enabled': False, 'time': '09:30'}})
        self.assertEqual(self.runner._daily_schedule_ids(setting, 'cs'), [self.accounts['cs']])
        self.store.mark_account(self.accounts['dream'], 'awaiting')
        self.store.execute("INSERT INTO jobs(id,action,state,created_at) VALUES('busy','daily','running','fixture')")
        self.store.execute("INSERT INTO items(job_id,account_id,state) VALUES('busy',?,'running')", (self.accounts['wushuang'],))
        self.assertEqual(self.runner._daily_schedule_ids(setting), [self.accounts['dianfeng']])
        self.assertEqual(self.runner._daily_schedule_ids(dict(setting, group='other'), 'cs'), [])
        self.assertEqual(self.runner._daily_schedule_ids(setting, 'dianfeng'), [self.accounts['dianfeng']])
        self.assertEqual(self.hub.calls, [])

    async def test_scheduler_uses_override_date_ledgers_and_does_not_double_schedule_workflow(self):
        setting = {'enabled': True, 'time': '08:05', 'group': '全部'}
        self.store.set_setting('schedule', setting)
        self.store.set_setting('schedule:cs', setting)
        save_policies(self.store, [self.accounts['cs']], {'steps': ['daily'],
            'schedule': {'enabled': True, 'time': '08:05'}})
        instant = dt.datetime(2026, 10, 24, 8, 5, tzinfo=dt.timezone(dt.timedelta(hours=8)))

        class Clock(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)

        async def once(_):
            raise asyncio.CancelledError()

        created = []

        def create(action, account_ids, options=None, *, schedule_ticket=None):
            created.append((action, set(account_ids)))
            return 'offline-scheduled'

        with patch.object(jobs, 'dt', SimpleNamespace(datetime=Clock, timedelta=dt.timedelta, timezone=dt.timezone)), patch.object(
                jobs, 'asyncio', SimpleNamespace(sleep=once)), patch.object(self.runner, 'create', side_effect=create):
            with self.assertRaises(asyncio.CancelledError):
                await self.runner.scheduler()
            self.assertEqual(created, [('daily', {self.accounts['wushuang'], self.accounts['dream'],self.accounts['dianfeng']}),
                                       ('daily_workflow', {self.accounts['cs']})])
            with self.assertRaises(asyncio.CancelledError):
                await self.runner.scheduler()
        self.assertEqual(len(created), 2)
        self.assertEqual(self.store.setting('last_scheduled_date'), '2026-10-24')
        self.assertEqual(self.store.setting('last_scheduled_date:cs'), '2026-10-24')
        self.assertEqual(self.hub.calls, [])


if __name__ == '__main__':
    unittest.main()
