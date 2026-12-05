"""Offline workflow policy, schedule tickets and no-replay orchestration tests."""
import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from daily_workflow import (ALLOWED_STEPS, BJ, WorkflowStopRequested,
                            claim_due_workflows, execute_workflow,
                            load_policy, load_runs, mark_interrupted, normalize_policy,
                            public_policy, save_policies, stop_run)
from storage import PROVIDERS, Store


def credentials(provider='dream', server=1, role='42', origin='fixture.invalid'):
    return {'sessionProvider': provider, 'serverId': server, 'roleToken': 'workflow-fixture',
            'url': f'ws://{origin}/agent'}


def summary(server=1, role='42', provider='dream'):
    return {'roleId': role, 'serverId': server, 'sessionProvider': provider, 'name': 'fixture'}


class WorkflowTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(self.tmp.name)
        self.accounts = []
        for index, role in enumerate(('42', '43')):
            account = self.store.save_verified_account(
                'workflow-' + role, '梦想', 'group', credentials(role=role), summary(role=role))
            self.accounts.append(account)

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def policy(self, *, steps=None, schedule=None, weekly=None):
        value = {'steps': steps or ['daily', 'daily_rewards']}
        if weekly is not None:
            value['weekly'] = weekly
        if schedule is not None:
            value['schedule'] = schedule
        return value

    def test_default_and_explicit_policy_shapes_are_deep_copied_and_weekly_is_opt_in(self):
        default = normalize_policy()
        self.assertEqual(default, {'steps': ['daily', 'daily_rewards'],
                                   'weekly': {'eventTypes': [1, 2], 'targetRounds': None},
                                   'schedule': {'enabled': False, 'time': '08:05'}})
        with self.assertRaises(ValueError):
            normalize_policy({'steps': ['weekly_run']})
        selected = normalize_policy(self.policy(
            steps=['daily', 'weekly_read'],
            weekly={'eventTypes': [2], 'targetRounds': 2},
            schedule={'enabled': True, 'time': '08:00'}))
        self.assertEqual(selected['weekly'], {'eventTypes': [2], 'targetRounds': 2})
        selected['steps'].clear(); selected['weekly']['eventTypes'].clear()
        self.assertEqual(normalize_policy(self.policy(steps=['daily']))['steps'], ['daily'])

    def test_unknown_keys_bad_steps_weekly_and_times_are_rejected(self):
        invalid = [
            {'steps': ['daily', 'daily']}, {'steps': []}, {'steps': ['tower']},
            {'steps': ['daily'], 'extra': 1}, {'steps': ['weekly_read']},
            {'steps': ['daily'], 'weekly': {'eventTypes': [True]}},
            {'steps': ['daily'], 'weekly': {'eventTypes': [3]}},
            {'steps': ['weekly_read', 'weekly_run'], 'weekly': {'eventTypes': [1]}},
            {'steps': ['daily'], 'weekly': {'eventTypes': [1, 1]}},
            {'steps': ['daily'], 'weekly': {'eventTypes': [1], 'targetRounds': 0}},
            {'steps': ['daily'], 'weekly': {'eventTypes': [1], 'targetRounds': True}},
            {'steps': ['daily'], 'weekly': {'eventTypes': [1], 'targetRounds': 1001}},
            {'steps': ['daily'], 'weekly': {'eventTypes': [1], 'maxActions': 1}},
            {'steps': ['daily'], 'weekly': None},
            {'steps': ['cdk']}, {'steps': ['salt_follow']},
            {'steps': ['daily'], 'schedule': {'enabled': True, 'time': '8:00'}},
            {'steps': ['daily'], 'schedule': {'enabled': 1, 'time': '08:00'}},
            {'steps': ['daily'], 'schedule': {'enabled': False, 'time': '24:00'}},
            {'steps': ['daily'], 'schedule': {'enabled': False, 'time': '08:00', 'x': 1}},
        ]
        for value in invalid:
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    normalize_policy(value)
        self.assertEqual(set(ALLOWED_STEPS), {'daily', 'daily_rewards', 'assets_read', 'items_read',
                                             'battle_read', 'weekly_read', 'weekly_run'})

    def test_battle_read_is_restricted_to_cs_and_wushuang(self):
        with self.assertRaisesRegex(ValueError, '尚未开放此清单步骤'):
            save_policies(self.store, [self.accounts[0]], self.policy(steps=['battle_read']))
        cs = self.store.save_verified_account(
            'workflow-cs', '创世', 'group', credentials(provider='cs'),
            summary(provider='cs'))
        saved = save_policies(self.store, [cs], self.policy(steps=['battle_read']))
        self.assertEqual(saved[0]['policy']['steps'], ['battle_read'])

    def test_batch_policy_save_validates_every_identity_before_any_write(self):
        valid = self.policy(steps=['daily'])
        saved = save_policies(self.store, self.accounts, valid)
        self.assertEqual([row['accountId'] for row in saved], self.accounts)
        self.assertTrue(all(row['configured'] for row in saved))
        self.assertNotIn('originDigest', saved[0])
        self.assertEqual(load_policy(self.store, self.accounts[0])['policy']['steps'], ['daily'])
        self.store.set_setting('dailyWorkflow:' + self.accounts[0], {'sentinel': True})
        with self.assertRaises(ValueError):
            save_policies(self.store, [self.accounts[0], 'missing'], valid)
        self.assertEqual(self.store.setting('dailyWorkflow:' + self.accounts[0]), {'sentinel': True})

    def test_batch_save_rejects_duplicate_identity_across_two_records(self):
        duplicate = self.store.save_account('alias', '梦想', 'group', credentials(role='42'), 'legacy-alias')
        self.store.mark_account(duplicate, 'verified', summary(role='42'))
        with self.assertRaisesRegex(ValueError, '同一角色'):
            save_policies(self.store, [self.accounts[0], duplicate], self.policy(steps=['daily']))
        self.assertIsNone(self.store.setting('dailyWorkflow:' + self.accounts[0]))

    def test_saved_policy_is_bound_to_origin_role_server_and_provider(self):
        save_policies(self.store, [self.accounts[0]], self.policy(steps=['daily']))
        account = self.store.account(self.accounts[0])
        account['summary']['roleId'] = '999'
        self.store.mark_account(self.accounts[0], 'verified', account['summary'])
        with self.assertRaisesRegex(ValueError, '身份不一致'):
            load_policy(self.store, self.accounts[0])

    def test_unconfigured_public_record_has_safe_defaults_and_no_origin_or_credentials(self):
        internal = load_policy(self.store, self.accounts[0])
        record = public_policy(internal)
        self.assertFalse(record['configured'])
        self.assertEqual(record['policy']['steps'], ['daily', 'daily_rewards'])
        self.assertIn('originDigest', internal)
        self.assertNotIn('originDigest', record)
        self.assertNotIn(internal['originDigest'], repr(record))
        self.assertNotIn('roleToken', repr(record))
        record['policy']['steps'].clear()
        self.assertEqual(internal['policy']['steps'], ['daily', 'daily_rewards'])

    async def test_execute_persists_in_flight_before_callback_and_runs_steps_serially(self):
        save_policies(self.store, [self.accounts[0]], self.policy(steps=['daily', 'daily_rewards']))
        seen = []

        async def callback(step, options):
            runs = load_runs(self.store, self.accounts[0])
            current = next(row for row in runs[0]['steps'] if row['step'] == step)
            self.assertEqual(current['status'], 'in_flight')
            self.assertEqual(runs[0]['currentIndex'], len(seen))
            self.assertEqual(current['index'], len(seen))
            seen.append((step, options))
            return {'status': 'done', 'note': step + ' ok'}

        result = await execute_workflow(self.store, self.accounts[0], run_id='run-one',
                                        execute_step=callback)
        self.assertEqual(result['state'], 'done')
        self.assertEqual([step for step, _ in seen], ['daily', 'daily_rewards'])
        self.assertEqual([row['status'] for row in result['steps']], ['done', 'done'])
        self.assertNotIn('policy', result)
        self.assertNotIn('originDigest', repr(result))

    async def test_unknown_or_interrupted_step_stops_following_steps(self):
        save_policies(self.store, [self.accounts[0]], self.policy(steps=['daily', 'daily_rewards']))
        called = []

        async def callback(step, options):
            called.append(step)
            return {'status': 'uncertain', 'note': '待核实'}

        result = await execute_workflow(self.store, self.accounts[0], run_id='unknown-run',
                                        execute_step=callback)
        self.assertEqual(result['state'], 'uncertain')
        self.assertEqual(called, ['daily'])
        self.assertEqual([row['status'] for row in result['steps']], ['uncertain', 'pending'])

    async def test_partial_and_rejected_steps_continue_independently(self):
        save_policies(self.store, [self.accounts[0]], self.policy(steps=['daily', 'daily_rewards']))
        outcomes = iter(({'status': 'rejected', 'note': '无可领取'}, {'status': 'partial', 'note': '部分完成'}))
        result = await execute_workflow(self.store, self.accounts[0], run_id='partial-run',
                                        execute_step=lambda step, options: next(outcomes))
        self.assertEqual(result['state'], 'partial')
        self.assertEqual([row['status'] for row in result['steps']], ['rejected', 'partial'])

    async def test_weekly_options_are_frozen_and_passed_only_to_weekly_steps(self):
        save_policies(self.store, [self.accounts[0]], self.policy(
            steps=['daily', 'weekly_run'], weekly={'eventTypes': [2], 'targetRounds': 2}))
        received = []

        async def callback(step, options):
            received.append((step, deepcopy(options)))
            return {'status': 'done'}

        await execute_workflow(self.store, self.accounts[0], run_id='weekly-run', execute_step=callback)
        self.assertEqual(received, [('daily', {}), ('weekly_run', {'eventTypes': [2], 'targetRounds': 2})])

    async def test_same_run_id_is_idempotent_and_does_not_call_callback_again(self):
        save_policies(self.store, [self.accounts[0]], self.policy(steps=['daily']))
        calls = []

        async def callback(step, options):
            calls.append(step); return {'status': 'done'}

        first = await execute_workflow(self.store, self.accounts[0], run_id='same', execute_step=callback)
        second = await execute_workflow(self.store, self.accounts[0], run_id='same', execute_step=callback)
        self.assertEqual(first, second)
        self.assertEqual(calls, ['daily'])

    async def test_cancellation_marks_in_flight_interrupted_and_same_run_never_replays(self):
        save_policies(self.store, [self.accounts[0]], self.policy(steps=['daily', 'daily_rewards']))
        entered = asyncio.Event()

        async def callback(step, options):
            entered.set(); await asyncio.Event().wait()

        task = asyncio.create_task(execute_workflow(self.store, self.accounts[0], run_id='cancel',
                                                    execute_step=callback))
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        result = load_runs(self.store, self.accounts[0])[0]
        self.assertEqual(result['state'], 'interrupted')
        self.assertEqual(result['steps'][0]['status'], 'interrupted')
        called = []
        second = await execute_workflow(self.store, self.accounts[0], run_id='cancel',
                                        execute_step=lambda step, options: called.append(step))
        self.assertEqual(second['state'], 'interrupted')
        self.assertEqual(called, [])

    async def test_checkpoint_runs_before_and_after_each_step(self):
        save_policies(self.store, [self.accounts[0]], self.policy(steps=['daily']))
        checkpoints = []

        async def checkpoint():
            checkpoints.append(True)

        result = await execute_workflow(self.store, self.accounts[0], run_id='checkpoint',
                                        execute_step=lambda step, options: {'status': 'done'},
                                        checkpoint=checkpoint)
        self.assertEqual(result['state'], 'done')
        self.assertGreaterEqual(len(checkpoints), 2)

    def test_batch_save_rejects_non_hashable_and_bad_account_ids_without_writes(self):
        for account_ids in ([self.accounts[0], {}], [self.accounts[0], []],
                            [self.accounts[0], 1], [self.accounts[0], None], [],
                            self.accounts[0], [self.accounts[0], self.accounts[0]]):
            with self.subTest(account_ids=account_ids):
                with self.assertRaises(ValueError):
                    save_policies(self.store, account_ids, self.policy(steps=['daily']))
        self.assertIsNone(self.store.setting('dailyWorkflow:' + self.accounts[0]))

    def test_batch_save_rolls_back_every_write_after_database_failure(self):
        save_policies(self.store, self.accounts, self.policy(steps=['daily']))
        before = [self.store.setting('dailyWorkflow:' + account_id) for account_id in self.accounts]
        self.store.execute(
            "CREATE TRIGGER fail_second_policy BEFORE UPDATE ON settings "
            "WHEN NEW.key='dailyWorkflow:" + self.accounts[1] + "' "
            "BEGIN SELECT RAISE(ABORT, 'fixture'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            save_policies(self.store, self.accounts, self.policy(steps=['daily_rewards']))
        self.assertEqual(before, [self.store.setting('dailyWorkflow:' + account_id)
                                  for account_id in self.accounts])

    async def test_every_identity_component_is_checked_when_loading_and_executing(self):
        account_id = self.accounts[0]
        save_policies(self.store, [account_id], self.policy(steps=['daily']))
        frozen = load_policy(self.store, account_id)
        original = self.store.account(account_id)
        variants = {}
        variants['role'] = deepcopy(original)
        variants['role']['summary']['roleId'] = '999'
        variants['server'] = deepcopy(original)
        variants['server']['summary']['serverId'] = 2
        variants['server']['credentials']['serverId'] = 2
        variants['origin'] = deepcopy(original)
        variants['origin']['credentials']['url'] = 'ws://another.invalid/agent'
        variants['provider'] = deepcopy(original)
        variants['provider']['game'] = '创世'
        variants['provider']['credentials']['sessionProvider'] = 'cs'
        variants['provider']['summary']['sessionProvider'] = 'cs'
        for component, changed in variants.items():
            with self.subTest(component=component), patch.object(self.store, 'account', return_value=changed):
                with self.assertRaisesRegex(ValueError, '身份不一致'):
                    load_policy(self.store, account_id)
                with self.assertRaisesRegex(ValueError, '身份不一致'):
                    await execute_workflow(self.store, account_id, run_id=component,
                                           execute_step=lambda step, options: self.fail('unexpected execution'),
                                           policy_record=frozen)
        self.assertEqual(load_runs(self.store, account_id), [])

    async def test_dianfeng_workflow_only_accepts_adapted_steps(self):
        with patch.dict(PROVIDERS, {'巅峰': 'dianfeng'}):
            account_id = self.store.save_verified_account(
                'probe-only', '巅峰', 'group', credentials(provider='dianfeng'),
                summary(provider='dianfeng'))
            self.assertFalse(load_policy(self.store,account_id)['configured'])
            with self.assertRaisesRegex(ValueError, '尚未开放'):
                save_policies(self.store, [self.accounts[0], account_id], self.policy(steps=['battle_read']))
        self.assertIsNone(self.store.setting('dailyWorkflow:' + self.accounts[0]))

    def test_only_verified_accounts_with_known_server_get_policies(self):
        account = self.store.account(self.accounts[0])
        for state, server in (('awaiting', 1), ('verified', None)):
            changed = deepcopy(account)
            changed['state'] = state
            changed['credentials']['serverId'] = server
            changed['summary']['serverId'] = server
            with self.subTest(state=state, server=server), patch.object(
                    self.store, 'account', return_value=changed):
                with self.assertRaises(ValueError):
                    load_policy(self.store, self.accounts[0])

    def test_cs_wushuang_and_dream_each_have_independent_supported_bindings(self):
        for game, provider, role in (('创世', 'cs', '101'), ('无双', 'wushuang', '102'),
                                     ('梦想', 'dream', '103')):
            account_id = self.store.save_verified_account(
                'fixture-' + provider, game, 'group', credentials(provider=provider, role=role),
                summary(provider=provider, role=role))
            public = save_policies(self.store, [account_id], self.policy(steps=['daily']))[0]
            self.assertEqual(public['provider'], provider)
            self.assertEqual(public['roleId'], role)
            self.assertEqual(public['serverId'], '1')

    def test_malformed_persisted_policy_fails_closed_instead_of_using_defaults(self):
        account_id = self.accounts[0]
        save_policies(self.store, [account_id], self.policy(steps=['daily']))
        original = self.store.setting('dailyWorkflow:' + account_id)
        malformed = []
        for bad in (None, [], {'steps': ['weekly_run']}):
            changed = deepcopy(original)
            changed['policy'] = bad
            malformed.append(changed)
        changed = deepcopy(original)
        del changed['policy']
        malformed.append(changed)
        changed = deepcopy(original)
        changed['configured'] = 'yes'
        malformed.append(changed)
        for record in malformed:
            with self.subTest(record=record):
                self.store.set_setting('dailyWorkflow:' + account_id, record)
                with self.assertRaises(ValueError):
                    load_policy(self.store, account_id)
                self.assertEqual(claim_due_workflows(
                    self.store, datetime(2026, 10, 24, 0, 5, tzinfo=timezone.utc)), [])

    async def test_frozen_policy_is_independent_of_later_save_and_callback_mutation(self):
        account_id = self.accounts[0]
        original = self.policy(steps=['daily', 'weekly_run'],
                               weekly={'eventTypes': [2], 'targetRounds': 2})
        save_policies(self.store, self.accounts, original)
        frozen = load_policy(self.store, account_id)
        save_policies(self.store, [account_id], self.policy(steps=['daily_rewards']))
        called = []

        def callback(step, options):
            called.append((step, deepcopy(options)))
            if step == 'weekly_run':
                options['eventTypes'].clear()
            return {'status': 'done'}

        result = await execute_workflow(self.store, account_id, run_id='frozen',
                                        execute_step=callback, policy_record=frozen)
        self.assertEqual(result['state'], 'done')
        self.assertEqual(called, [('daily', {}), ('weekly_run', {'eventTypes': [2], 'targetRounds': 2})])
        self.assertEqual(frozen['policy']['weekly']['eventTypes'], [2])
        self.assertEqual(load_policy(self.store, self.accounts[1])['policy']['weekly']['eventTypes'], [2])
        self.assertEqual(load_policy(self.store, account_id)['policy']['steps'], ['daily_rewards'])

    async def test_bad_or_unknown_outcomes_and_exceptions_stop_later_steps(self):
        save_policies(self.store, [self.accounts[0]], self.policy(steps=['daily', 'daily_rewards']))
        for index, outcome in enumerate((None, [], {'status': True}, {'status': 'queued'},
                                         {'status': 'interrupted'}, {'status': 'failed'},
                                         {'status': 'stopped'}, RuntimeError('secret-response'))):
            called = []

            def callback(step, options):
                called.append(step)
                if isinstance(outcome, Exception):
                    raise outcome
                return outcome

            with self.subTest(outcome=outcome):
                result = await execute_workflow(self.store, self.accounts[0],
                                                run_id='bad-' + str(index), execute_step=callback)
                expected = outcome['status'] if isinstance(outcome, dict) and outcome.get(
                    'status') in ('interrupted', 'failed', 'stopped') else 'uncertain'
                self.assertEqual(result['state'], expected)
                self.assertEqual(called, ['daily'])
                self.assertEqual(result['steps'][1]['status'], 'pending')
                self.assertNotIn('secret-response', repr(self.store.setting('workflowRuns:' + self.accounts[0])))

    async def test_callback_and_checkpoint_stop_signals_are_persisted_and_reraised(self):
        save_policies(self.store, [self.accounts[0]], self.policy(steps=['daily', 'daily_rewards']))
        for source in ('callback', 'checkpoint'):
            called = []

            def checkpoint():
                if source == 'checkpoint':
                    raise WorkflowStopRequested('secret-control')

            def callback(step, options):
                called.append(step)
                raise WorkflowStopRequested('secret-response')

            with self.subTest(source=source):
                with self.assertRaises(WorkflowStopRequested):
                    await execute_workflow(self.store, self.accounts[0], run_id='stop-' + source,
                                           execute_step=callback, checkpoint=checkpoint)
                result = load_runs(self.store, self.accounts[0])[-1]
                self.assertEqual(result['state'], 'stopped')
                self.assertEqual(called, ['daily'] if source == 'callback' else [])
                self.assertEqual(result['steps'][0]['status'], 'stopped' if source == 'callback' else 'pending')
                self.assertEqual(result['steps'][1]['status'], 'pending')
                self.assertNotIn('secret-', repr(result))
                retried = await execute_workflow(self.store, self.accounts[0], run_id='stop-' + source,
                                                 execute_step=lambda step, options: self.fail('replayed stop'))
                self.assertEqual(retried['state'], 'stopped')

    async def test_pause_between_steps_awaits_control_and_keeps_next_step_pending(self):
        account_id = self.accounts[0]
        save_policies(self.store, [account_id], self.policy(steps=['daily', 'daily_rewards']))
        reached = asyncio.Event()
        resume = asyncio.Event()
        calls = []
        pause_once = True

        async def checkpoint():
            nonlocal pause_once
            if len(calls) == 1 and pause_once:
                pause_once = False
                reached.set()
                await resume.wait()

        async def callback(step, options):
            calls.append(step)
            return {'status': 'done'}

        task = asyncio.create_task(execute_workflow(
            self.store, account_id, run_id='pause', execute_step=callback, checkpoint=checkpoint))
        try:
            await asyncio.wait_for(reached.wait(), 2)
            paused = load_runs(self.store, account_id)[0]
            self.assertEqual([row['status'] for row in paused['steps']], ['done', 'pending'])
            self.assertEqual(calls, ['daily'])
            self.assertFalse(task.done())
            resume.set()
            result = await asyncio.wait_for(task, 2)
            self.assertEqual(result['state'], 'done')
            self.assertEqual(calls, ['daily', 'daily_rewards'])
        finally:
            if not task.done():
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

    async def test_sync_checkpoint_returning_awaitable_is_awaited_without_recursion(self):
        save_policies(self.store, [self.accounts[0]], self.policy(steps=['daily']))
        calls = []

        async def checkpoint_body():
            calls.append(True)

        result = await execute_workflow(self.store, self.accounts[0], run_id='sync-control',
                                        execute_step=lambda step, options: {'status': 'done'},
                                        checkpoint=lambda: checkpoint_body())
        self.assertEqual(result['state'], 'done')
        self.assertEqual(len(calls), 2)

    async def test_identity_change_while_paused_stops_before_next_callback(self):
        account_id = self.accounts[0]
        save_policies(self.store, [account_id], self.policy(steps=['daily', 'daily_rewards']))
        calls = []

        def callback(step, options):
            calls.append(step)
            self.store.mark_account(account_id, 'awaiting')
            return {'status': 'done'}

        with self.assertRaises(ValueError):
            await execute_workflow(self.store, account_id, run_id='identity-changed', execute_step=callback)
        result = load_runs(self.store, account_id)[0]
        self.assertEqual(calls, ['daily'])
        self.assertEqual(result['state'], 'interrupted')
        self.assertEqual(result['steps'][1]['status'], 'pending')

    async def test_callback_raw_text_and_extra_secret_fields_are_not_persisted(self):
        account_id = self.accounts[0]
        save_policies(self.store, [account_id], self.policy(steps=['daily']))
        result = await execute_workflow(self.store, account_id, run_id='no-secrets', execute_step=lambda *_: {
            'status': 'done', 'note': 'secret-response', 'credentials': {'token': 'secret-token'},
            'rawResponse': {'url': 'ws://secret.invalid/?token=secret-query'}})
        persisted = self.store.setting('workflowRuns:' + account_id)
        self.assertNotIn('secret-', repr(result))
        self.assertNotIn('secret-', repr(persisted))
        self.assertNotIn('credentials', repr(persisted))

    def test_public_run_projection_filters_legacy_nested_private_fields(self):
        account_id = self.accounts[0]
        self.store.set_setting('workflowRuns:' + account_id, [{
            'id': 'legacy', 'accountId': account_id, 'state': 'done', 'originDigest': 'private-origin',
            'policy': {'roleToken': 'private-session'},
            'scheduleTicket': {'id': 'ticket', 'accountId': account_id, 'slot': '2026-10-24 08:05',
                               'state': 'queued', 'policyRecord': {'originDigest': 'private-ticket'}},
            'steps': [{'step': 'daily', 'status': 'done', 'note': 'private-note',
                       'response': {'token': 'private-response'}, 'credentials': 'private-credentials'},
                      {'step': 'daily_rewards', 'status': {'token': 'private-status'}}],
        }])
        public = load_runs(self.store, account_id)[0]
        self.assertNotIn('private-', repr(public))
        self.assertEqual(public['steps'][0]['status'], 'done')
        self.assertEqual(public['steps'][1]['status'], 'uncertain')
        self.assertEqual(public['scheduleTicket']['id'], 'ticket')
        self.assertNotIn('policyRecord', public['scheduleTicket'])

    def test_mark_interrupted_and_stop_run_only_touch_active_runs(self):
        save_policies(self.store, [self.accounts[0]], self.policy(steps=['daily']))
        store = self.store
        store.set_setting('workflowRuns:' + self.accounts[0], [
            {'id': 'active', 'accountId': self.accounts[0], 'state': 'running',
             'steps': [{'step': 'daily', 'status': 'in_flight'}]},
            {'id': 'done', 'accountId': self.accounts[0], 'state': 'done',
             'steps': [{'step': 'daily', 'status': 'done'}]},
        ])
        changed = mark_interrupted(store, self.accounts[0], 'active')
        self.assertEqual(changed[0]['state'], 'interrupted')
        self.assertEqual(load_runs(store, self.accounts[0])[1]['state'], 'done')
        store.set_setting('workflowRuns:' + self.accounts[0], [
            {'id': 'stop', 'accountId': self.accounts[0], 'state': 'running',
             'steps': [{'step': 'daily', 'status': 'in_flight'}]},
        ])
        self.assertEqual(stop_run(store, self.accounts[0], 'stop')[0]['state'], 'stopped')

    def test_schedule_uses_beijing_slot_dedupes_and_marks_busy_without_backfill(self):
        save_policies(self.store, [self.accounts[0], self.accounts[1]], self.policy(
            steps=['daily'], schedule={'enabled': True, 'time': '08:00'}))
        self.store.execute('INSERT INTO jobs(id,action,state,created_at) VALUES(?,?,?,?)',
                           ('busy-job', 'daily', 'running', 'fixture'))
        self.store.execute('INSERT INTO items(job_id,account_id,state) VALUES(?,?,?)',
                           ('busy-job', self.accounts[1], 'running'))
        utc = datetime(2026, 10, 24, 0, 0, tzinfo=timezone.utc)  # 08:00 Beijing
        tickets = claim_due_workflows(self.store, utc)
        self.assertEqual({ticket['accountId'] for ticket in tickets}, set(self.accounts))
        self.assertEqual({ticket['state'] for ticket in tickets}, {'queued', 'skipped_busy'})
        self.assertEqual(claim_due_workflows(self.store, utc), [])
        later = datetime(2026, 10, 24, 0, 1, tzinfo=timezone.utc)
        self.assertEqual(claim_due_workflows(self.store, later), [])
        self.assertEqual(self.store.setting('workflowSchedule:' + self.accounts[1])['state'], 'skipped_busy')

    def test_schedule_does_not_run_unconfigured_or_wrong_time_accounts(self):
        save_policies(self.store, [self.accounts[0]], self.policy(
            steps=['daily'], schedule={'enabled': True, 'time': '09:00'}))
        utc = datetime(2026, 10, 24, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(claim_due_workflows(self.store, utc), [])
        self.assertIsNone(self.store.setting('workflowSchedule:' + self.accounts[0]))

    def test_schedule_deduplicates_date_after_time_edit_and_clock_revisit(self):
        account_id = self.accounts[0]
        save_policies(self.store, [account_id], self.policy(
            steps=['daily'], schedule={'enabled': True, 'time': '08:00'}))
        first_time = datetime(2026, 10, 24, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(len(claim_due_workflows(self.store, first_time)), 1)
        save_policies(self.store, [account_id], self.policy(
            steps=['daily_rewards'], schedule={'enabled': True, 'time': '08:01'}))
        self.assertEqual(claim_due_workflows(self.store, first_time + timedelta(minutes=1)), [])
        self.assertEqual(len(claim_due_workflows(
            self.store, first_time + timedelta(days=1, minutes=1))), 1)
        # A later day's most-recent ticket must not erase an earlier claim.
        self.assertEqual(claim_due_workflows(self.store, first_time + timedelta(minutes=1)), [])

    def test_busy_skip_consumes_the_day_even_when_account_becomes_idle(self):
        account_id = self.accounts[0]
        save_policies(self.store, [account_id], self.policy(
            steps=['daily'], schedule={'enabled': True, 'time': '08:00'}))
        self.store.execute('INSERT INTO jobs(id,action,state,created_at) VALUES(?,?,?,?)',
                           ('busy-day', 'daily', 'running', 'fixture'))
        self.store.execute('INSERT INTO items(job_id,account_id,state) VALUES(?,?,?)',
                           ('busy-day', account_id, 'running'))
        instant = datetime(2026, 10, 24, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(claim_due_workflows(self.store, instant)[0]['state'], 'skipped_busy')
        self.store.execute("UPDATE jobs SET state='done' WHERE id='busy-day'")
        self.assertEqual(claim_due_workflows(self.store, instant), [])
        save_policies(self.store, [account_id], self.policy(
            steps=['daily'], schedule={'enabled': True, 'time': '08:01'}))
        self.assertEqual(claim_due_workflows(self.store, instant + timedelta(minutes=1)), [])
        self.assertEqual(claim_due_workflows(
            self.store, instant + timedelta(days=1, minutes=1))[0]['state'], 'queued')

    def test_schedule_fixed_utc8_handles_date_boundary_and_naive_local_time(self):
        self.assertEqual(BJ.utcoffset(None), timedelta(hours=8))
        account_id = self.accounts[0]
        save_policies(self.store, [account_id], self.policy(
            steps=['daily'], schedule={'enabled': True, 'time': '00:05'}))
        tickets = claim_due_workflows(
            self.store, datetime(2026, 10, 24, 16, 5, tzinfo=timezone.utc))
        self.assertEqual(tickets[0]['slot'], '2026-10-25 00:05')
        self.assertEqual(claim_due_workflows(self.store, datetime(2026, 10, 25, 0, 5)), [])
        self.assertEqual(claim_due_workflows(
            self.store, datetime(2026, 10, 26, 0, 5))[0]['slot'], '2026-10-26 00:05')

    def test_scheduler_ignores_unverified_accounts_and_preserves_legacy_schedule(self):
        legacy = {'enabled': True, 'time': '09:33', 'accountIds': list(self.accounts)}
        self.store.set_setting('schedule', legacy)
        save_policies(self.store, self.accounts, self.policy(
            steps=['daily'], schedule={'enabled': True, 'time': '08:05'}))
        self.store.mark_account(self.accounts[0], 'awaiting')
        tickets = claim_due_workflows(
            self.store, datetime(2026, 10, 24, 0, 5, tzinfo=timezone.utc))
        self.assertEqual([ticket['accountId'] for ticket in tickets], [self.accounts[1]])
        self.assertEqual(self.store.setting('schedule'), legacy)

    def test_schedule_claim_does_not_replay_after_store_reopen(self):
        save_policies(self.store, [self.accounts[0]], self.policy(
            steps=['daily'], schedule={'enabled': True, 'time': '08:05'}))
        instant = datetime(2026, 10, 24, 0, 5, tzinfo=timezone.utc)
        self.assertEqual(len(claim_due_workflows(self.store, instant)), 1)
        self.store.db.close()
        self.store = Store(self.tmp.name)
        self.assertEqual(claim_due_workflows(self.store, instant), [])
        self.assertEqual(claim_due_workflows(self.store, instant + timedelta(minutes=1)), [])

    def test_schedule_claim_transaction_rolls_back_all_accounts_on_database_failure(self):
        save_policies(self.store, self.accounts, self.policy(
            steps=['daily'], schedule={'enabled': True, 'time': '08:05'}))
        self.store.execute(
            "CREATE TRIGGER fail_second_schedule BEFORE INSERT ON settings "
            "WHEN NEW.key='workflowScheduleDay:" + self.accounts[1] + ":2026-10-24' "
            "BEGIN SELECT RAISE(ABORT, 'fixture'); END")
        instant = datetime(2026, 10, 24, 0, 5, tzinfo=timezone.utc)
        with self.assertRaises(sqlite3.IntegrityError):
            claim_due_workflows(self.store, instant)
        for account_id in self.accounts:
            self.assertIsNone(self.store.setting('workflowSchedule:' + account_id))
            self.assertIsNone(self.store.setting('workflowScheduleDay:' + account_id + ':2026-10-24'))
        self.store.execute('DROP TRIGGER fail_second_schedule')
        self.assertEqual(len(claim_due_workflows(self.store, instant)), 2)

    async def test_schedule_ticket_keeps_private_frozen_binding_and_executes_saved_policy(self):
        account_id = self.accounts[0]
        save_policies(self.store, [account_id], self.policy(
            steps=['daily'], schedule={'enabled': True, 'time': '08:05'}))
        ticket = claim_due_workflows(
            self.store, datetime(2026, 10, 24, 0, 5, tzinfo=timezone.utc))[0]
        self.assertIn('originDigest', ticket['policyRecord'])
        self.assertNotIn('roleToken', repr(ticket))
        save_policies(self.store, [account_id], self.policy(steps=['daily_rewards']))
        called = []

        def callback(step, options):
            called.append(step)
            return {'status': 'done'}

        result = await execute_workflow(
            self.store, account_id, run_id='scheduled', execute_step=callback,
            policy_record=ticket['policyRecord'], schedule_ticket=ticket)
        self.assertEqual(result['state'], 'done')
        self.assertEqual(called, ['daily'])
        self.assertEqual(result['scheduleTicket']['id'], ticket['id'])
        self.assertNotIn('policyRecord', result['scheduleTicket'])
        self.assertNotIn('originDigest', repr(result))

    async def test_claimed_but_evicted_run_id_cannot_replay(self):
        account_id = self.accounts[0]
        save_policies(self.store, [account_id], self.policy(steps=['daily']))
        await execute_workflow(self.store, account_id, run_id='evicted',
                               execute_step=lambda *_: {'status': 'done'})
        # Simulate the recent-history cap without performing 101 workflows.
        self.store.set_setting('workflowRuns:' + account_id, [])
        with self.assertRaisesRegex(ValueError, '已使用'):
            await execute_workflow(self.store, account_id, run_id='evicted',
                                   execute_step=lambda *_: self.fail('evicted run replayed'))

    async def test_persisted_manual_stop_during_callback_is_not_overwritten(self):
        account_id = self.accounts[0]
        save_policies(self.store, [account_id], self.policy(steps=['daily', 'daily_rewards']))
        called = []

        def callback(step, options):
            called.append(step)
            stop_run(self.store, account_id, 'external-stop')
            return {'status': 'done'}

        result = await execute_workflow(self.store, account_id, run_id='external-stop',
                                        execute_step=callback)
        self.assertEqual(result['state'], 'stopped')
        self.assertEqual(result['steps'][0]['status'], 'stopped')
        self.assertEqual(result['steps'][1]['status'], 'pending')
        self.assertEqual(called, ['daily'])


if __name__ == '__main__':
    unittest.main()
