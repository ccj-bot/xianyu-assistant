"""Offline round-choice plans, scoped no-replay history and task controls."""
import asyncio
from copy import deepcopy
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from game_client import GameClient, GameError, role_summary
from jobs import StopRequested
from round_reward_client import COMMANDS, RoundRewardClient, _request, round_reward_client
from storage import Store
from task_control import WorkflowStopRequested
from weekly_round_rewards import (COMMAND, CONFIG_KEY, HISTORY_KEY, PUBLIC_KEY,
    plan_round_reward_claim, round_claim_options, round_read_options, round_reward_view,
    run_round_reward_claim, run_round_reward_read, verify_round_reward_claim,
    mark_round_rewards_interrupted)
import test_weekly_events as base


def role():
    body = base.role()
    body['role'].update(statistics={}, statisticsTime={})
    return body


def config(provider='dream'):
    cfg = base.config(provider)
    for name in ('recruitWeekRoundReward', 'boxWeekRoundReward'):
        cfg['tables']['ConstantConf'][name] = [
            {'type': 3, 'itemId': 3201, 'value': 150, 'weight': 1},
            {'type': 3, 'itemId': 1013, 'value': 1, 'weight': 1}]
    return cfg


def activity(provider='dream'):
    act = base.activity(provider)
    base.set_progress(act, 1, 4, 400)
    base.set_progress(act, 2, 4, 8000)
    return act


def scope(**overrides):
    result = {'provider': 'dream', 'server_time_ms': base.NOW,
              'expected_role_id': base.RID, 'expected_server_id': base.SID}
    result.update(overrides)
    return result


def view(body=None, act=None, cfg=None, **overrides):
    return round_reward_view(role() if body is None else body, activity() if act is None else act,
                              config() if cfg is None else cfg, **scope(**overrides))


def selected(event=None, counts=None):
    event = view()['events'][0] if event is None else event
    return {**{key: deepcopy(event[key]) for key in ('type', 'activityId', 'period',
             'configVersion', 'optionsDigest')}, 'selectRewardsMap': {'0': 1} if counts is None else counts}


def mark_claim(body, typ, count, stamp=base.NOW // 1000):
    key = 'week:act:cr:cnt:' + str(typ)
    body['role']['statistics'][key] = count
    body['role']['statisticsTime'][key] = stamp


class RoundRewardPlanningTests(unittest.TestCase):
    def test_all_providers_follow_real_option_indexes_and_dynamic_completed_rounds(self):
        for provider in ('cs', 'wushuang', 'dream'):
            with self.subTest(provider=provider):
                result = view(act=activity(provider), cfg=config(provider), provider=provider)
                self.assertEqual(result['blocked'], [])
                self.assertEqual(len(result['events']), 2)
                event = result['events'][0]
                self.assertEqual((event['completedRounds'], event['claimedRounds'], event['pendingChoiceRounds']), (4, 0, 4))
                self.assertEqual(event['options'][0], {'index': 0, 'type': 3, 'itemId': 3201, 'value': 150})
                plan = plan_round_reward_claim(role(), activity(provider), config(provider), selected(event, {'0': 2, '1': 1}),
                                                **scope(provider=provider))
                self.assertEqual(plan['actions'][0]['params'], {'typ': 1, 'selectRewardsMap': {'0': 2, '1': 1}})
                self.assertEqual(plan['actions'][0]['selectedRounds'], 3)

    def test_options_are_independent_of_material_inventory_and_do_not_plan_material_commands(self):
        body = role()
        body['role'].pop('items')
        body['role'].pop('expireItems')
        result = view(body=body)
        plan = plan_round_reward_claim(body, activity(), config(), selected(result['events'][0]), **scope())
        self.assertEqual([action['command'] for action in plan['actions']], [COMMAND])

    def test_no_completed_rounds_cannot_be_claimed(self):
        result = view(act=base.activity())
        self.assertTrue(all(event['pendingChoiceRounds'] == 0 for event in result['events']))
        self.assertTrue(all(not event['canClaim'] for event in result['events']))

    def test_claim_marker_counts_only_in_this_period(self):
        body = role()
        mark_claim(body, 1, 3)
        self.assertEqual(view(body=body)['events'][0]['pendingChoiceRounds'], 1)
        mark_claim(body, 1, 100, base.START // 1000 - 1)
        self.assertEqual(view(body=body)['events'][0]['pendingChoiceRounds'], 4)

    def test_missing_or_partial_marker_maps_remain_unknown(self):
        for change in ('counts_missing', 'times_missing', 'counter_only', 'timestamp_only', 'bool_count', 'overclaimed', 'future', 'missing_time'):
            body = role()
            if change == 'counts_missing':
                body['role'].pop('statistics')
            elif change == 'times_missing':
                body['role'].pop('statisticsTime')
            elif change == 'counter_only':
                body['role']['statistics']['week:act:cr:cnt:1'] = 1
            elif change == 'timestamp_only':
                body['role']['statisticsTime']['week:act:cr:cnt:1'] = base.NOW // 1000
            elif change == 'bool_count':
                mark_claim(body, 1, True)
            elif change == 'overclaimed':
                mark_claim(body, 1, 5)
            elif change == 'missing_time':
                mark_claim(body, 1, 1, 0)
            else:
                mark_claim(body, 1, 1, base.NOW // 1000 + 60)
            with self.subTest(change=change):
                result = view(body=body)
                self.assertTrue(result['blocked'])
                self.assertFalse(result['events'][0]['canClaim'])
                self.assertIsNone(result['events'][0]['pendingChoiceRounds'])

    def test_missing_options_and_unbound_versions_never_supply_default_choices(self):
        for change in ('missing', 'not_current', 'provider', 'server', 'rows', 'value_bool'):
            cfg = config()
            if change == 'missing':
                del cfg['tables']['ConstantConf']['recruitWeekRoundReward']
            elif change == 'not_current':
                cfg['current'] = False
            elif change == 'provider':
                cfg['provider'] = 'cs'
            elif change == 'server':
                cfg['serverId'] += 1
            elif change == 'rows':
                cfg['tables']['ConstantConf']['recruitWeekRoundReward'] = {}
            else:
                cfg['tables']['ConstantConf']['recruitWeekRoundReward'][0]['value'] = True
            with self.subTest(change=change):
                result = view(cfg=cfg)
                self.assertFalse(result['events'][0]['canClaim'])
                self.assertTrue(result['blocked'])

    def test_explicit_selection_schema_rejects_nested_unknown_and_coercible_types(self):
        valid = selected()
        bad = [None, {}, [], {'type': 1}, dict(valid, default=True), dict(valid, type=True),
               dict(valid, period={'start': base.START, 'end': base.END, 'extra': True}),
               dict(valid, configVersion=''), dict(valid, optionsDigest='bad')]
        bad.extend(dict(valid, selectRewardsMap=value) for value in (
            None, {}, [], {'0': 0}, {'0': True}, {'-1': 1}, {'01': 1}, {'100': 1},
            {True: 1}, {'0': '1'}, {'0': 1001}, {'0': 600, '1': 600}, {0: 1, '0': 1}))
        for raw in bad:
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                round_claim_options(raw)
        self.assertEqual(round_claim_options(dict(valid, selectRewardsMap={0: 1}))['selectRewardsMap'], {'0': 1})
        self.assertEqual(round_read_options(), {'eventTypes': [1, 2]})
        for raw in ([], {'eventTypes': [True]}, {'eventTypes': [1, 1]}, {'select': 0}):
            with self.assertRaises(ValueError):
                round_read_options(raw)

    def test_selection_must_match_live_option_period_count_and_config(self):
        valid = selected()
        cases = [dict(valid, activityId=999), dict(valid, period={'start': base.START - 1, 'end': base.END}),
                 dict(valid, configVersion='stale-v1'), dict(valid, optionsDigest='0' * 64),
                 dict(valid, selectRewardsMap={'2': 1}), dict(valid, selectRewardsMap={'0': 5})]
        for raw in cases:
            with self.subTest(raw=raw):
                result = plan_round_reward_claim(role(), activity(), config(), raw, **scope())
                self.assertEqual(result['actions'], [])
                self.assertTrue(result['blocked'])

    def test_success_changes_view_token_so_old_form_cannot_claim_again(self):
        raw = selected()
        body = role()
        mark_claim(body, 1, 1)
        result = plan_round_reward_claim(body, activity(), config(), raw, **scope())
        self.assertEqual(result['actions'], [])
        self.assertEqual(result['blocked'][0]['reason'], 'selected_options_changed')

    def test_config_reorder_or_same_version_reward_changes_invalidate_selection(self):
        raw = selected()
        cfg = config()
        cfg['tables']['ConstantConf']['recruitWeekRoundReward'].reverse()
        result = plan_round_reward_claim(role(), activity(), cfg, raw, **scope())
        self.assertEqual(result['actions'], [])

    def test_identity_period_ambiguity_and_stage_sync_fail_closed(self):
        for kind in ('role', 'server', 'period', 'ambiguous', 'stage_sync', 'ended'):
            body, act, clock = role(), activity(), base.NOW
            if kind == 'role':
                body['role']['roleId'] += 1
            elif kind == 'server':
                body['role']['serverId'] += 1
            elif kind == 'period':
                act['activity']['myTotalInfo']['1']['openTime'] += 1
            elif kind == 'ambiguous':
                act['activity']['activity'].append(deepcopy(act['activity']['activity'][0]))
            elif kind == 'stage_sync':
                act['activity']['myTotalInfo']['1']['complete'] = {}
            else:
                clock = base.END
            with self.subTest(kind=kind):
                result = view(body=body, act=act, server_time_ms=clock)
                self.assertTrue(result['blocked'])
        self.assertTrue(view(provider=[])['blocked'])

    def test_positive_response_is_not_enough_without_exact_fresh_claim_counter(self):
        action = plan_round_reward_claim(role(), activity(), config(), selected(), **scope())['actions'][0]
        body = role()
        self.assertFalse(verify_round_reward_claim(action, body, activity(), config(), **scope())['confirmed'])
        mark_claim(body, 1, 1)
        checked = verify_round_reward_claim(action, body, activity(), config(), **scope())
        self.assertTrue(checked['confirmed'])
        self.assertFalse(checked['assetVerified'])
        mark_claim(body, 1, 2)
        self.assertFalse(verify_round_reward_claim(action, body, activity(), config(), **scope())['confirmed'])

    def test_malformed_saved_actions_are_not_treated_as_success_evidence(self):
        action = plan_round_reward_claim(role(), activity(), config(), selected(), **scope())['actions'][0]
        body = role()
        mark_claim(body, 1, 1)
        invalid = [None, [], {}, dict(action, command='hero_recruit'), dict(action, selectedRounds=True),
                   dict(action, beforeClaimed=None), dict(action, optionsDigest='0' * 64),
                   dict(action, params={'typ': 1, 'selectRewardsMap': {'0': 1}, 'extra': True})]
        for saved in invalid:
            with self.subTest(saved=saved):
                checked = verify_round_reward_claim(saved, body, activity(), config(), **scope())
                self.assertFalse(checked['confirmed'])


class FixtureRunner:
    def __init__(self, store):
        self.store, self.control_versions, self.items = store, {}, []
        self.stop, self.paused = False, False
        self.waiting, self.resume = asyncio.Event(), asyncio.Event()

    async def checkpoint(self, job_id, account_id):
        if self.stop:
            raise StopRequested()
        if self.paused:
            self.waiting.set()
            await self.resume.wait()
        if self.stop:
            raise StopRequested()

    def item(self, *args):
        self.items.append(args)


class FixtureClient:
    def __init__(self, provider='dream'):
        self.provider, self.body, self.activity = provider, role(), activity(provider)
        self.server_time_ms, self.calls = base.NOW, []
        self.version, self.error = 'offline-v1', None
        self.advance, self.handler = True, None
        self.written, self.release = asyncio.Event(), asyncio.Event()

    async def request(self, command, params):
        self.calls.append((command, deepcopy(params)))
        if self.handler:
            await self.handler(command, params)
        if command == 'role_getroleinfo':
            return deepcopy(self.body)
        if command == 'activity_get':
            return deepcopy(self.activity)
        if command == 'system_getdatabundlever':
            return {'dataBundleVer': self.version}
        if command != COMMAND:
            raise AssertionError('Unexpected material or arbitrary command')
        self.written.set()
        if self.error:
            raise self.error
        if self.advance:
            typ = params['typ']
            key = 'week:act:cr:cnt:' + str(typ)
            count = self.body['role']['statistics'].get(key, 0)
            mark_claim(self.body, typ, count + sum(params['selectRewardsMap'].values()))
        return {'reward': [{'type': 3, 'itemId': 3201, 'value': 150}]}

    def writes(self):
        return [call for call in self.calls if call[0] == COMMAND]


class RoundRewardRunnerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(self.temp.name)
        self.runner, self.client = FixtureRunner(self.store), FixtureClient()
        self.credentials = {'url': 'ws://offline.invalid/agent', 'roleToken': 'private-fixture-token',
                            'sessionProvider': 'dream', 'serverId': base.SID}
        self.summary = role_summary(self.client.body, self.credentials)
        self.account = self.store.save_verified_account('round reward fixture', '梦想', 'group',
                                                        self.credentials, self.summary)
        self.store.set_setting(CONFIG_KEY + 'dream:' + str(base.SID), config())

    async def asyncTearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    async def read(self):
        return await run_round_reward_read(self.runner, 'job', self.account, self.client,
                                            self.credentials, {}, self.summary)

    async def claim(self, options=None):
        return await run_round_reward_claim(self.runner, 'job', self.account, self.client,
                                             self.credentials, {}, self.summary,
                                             selected() if options is None else options)

    async def test_read_checks_live_version_and_never_dispatches_or_selects(self):
        result = await self.read()
        self.assertEqual(result['status'], 'done')
        self.assertEqual(self.client.writes(), [])
        self.assertIn(('system_getdatabundlever', {'isAudit': False}), self.client.calls)
        self.assertEqual(result, self.store.setting(PUBLIC_KEY + self.account))

    async def test_claim_persists_in_flight_before_dispatch_and_freshly_verifies_count(self):
        async def inspect(command, params):
            if command == COMMAND:
                rows = self.store.setting(HISTORY_KEY + self.account)
                self.assertEqual(rows[-1]['status'], 'in_flight')
                self.assertEqual(rows[-1]['action']['params'], params)

        self.client.handler = inspect
        result = await self.claim()
        self.assertEqual(result['status'], 'done')
        self.assertEqual(result['results'][0]['status'], 'confirmed')
        self.assertFalse(result['results'][0]['assetVerified'])
        self.assertEqual(len(self.client.writes()), 1)
        self.assertEqual(sum(command == 'role_getroleinfo' for command, _ in self.client.calls), 2)
        self.assertEqual(sum(command == 'activity_get' for command, _ in self.client.calls), 2)
        self.assertEqual(sum(command == 'system_getdatabundlever' for command, _ in self.client.calls), 2)
        raw = json.dumps(result)
        for secret in ('private-fixture-token', 'originDigest', 'credentials', 'action', 'params'):
            self.assertNotIn(secret, raw)

    async def test_same_old_form_is_never_replayed_after_confirmation(self):
        options = selected()
        await self.claim(options)
        second = await self.claim(options)
        self.assertEqual(len(self.client.writes()), 1)
        self.assertEqual(second['status'], 'partial')

    async def test_timeout_and_restart_hold_same_period_even_for_another_selection(self):
        self.client.error = asyncio.TimeoutError()
        with self.assertRaises(GameError):
            await self.claim()
        self.assertEqual(self.store.setting(HISTORY_KEY + self.account)[0]['status'], 'uncertain')
        self.store.db.close()
        self.store = Store(self.temp.name)
        self.runner.store = self.store
        self.client.error = None
        result = await self.claim(selected(counts={'1': 1}))
        self.assertEqual(result['status'], 'partial')
        self.assertEqual(len(self.client.writes()), 1)

    async def test_positive_receipt_without_counter_movement_remains_uncertain(self):
        self.client.advance = False
        with self.assertRaises(GameError):
            await self.claim()
        self.assertEqual(self.store.setting(HISTORY_KEY + self.account)[0]['status'], 'uncertain')
        await self.claim()
        self.assertEqual(len(self.client.writes()), 1)

    async def test_explicit_rejection_is_recorded_and_same_snapshot_does_not_retry(self):
        self.client.error = GameError('rejected', 123)
        result = await self.claim()
        self.assertEqual(result['results'][0]['status'], 'rejected')
        self.client.error = None
        await self.claim()
        self.assertEqual(len(self.client.writes()), 1)

    async def test_new_view_after_success_can_explicitly_choose_remaining_round(self):
        await self.claim()
        read = await self.read()
        await self.claim(selected(read['events'][0], {'1': 1}))
        self.assertEqual(len(self.client.writes()), 2)
        self.assertEqual([row['status'] for row in self.store.setting(HISTORY_KEY + self.account)], ['confirmed', 'confirmed'])

    async def test_previous_unknown_can_only_be_resolved_by_positive_read_marker(self):
        self.client.error = asyncio.TimeoutError()
        with self.assertRaises(GameError):
            await self.claim()
        mark_claim(self.client.body, 1, 1)
        self.client.error = None
        result = await self.read()
        self.assertEqual(result['results'][0]['status'], 'confirmed')
        self.assertEqual(len(self.client.writes()), 1)

    async def test_pause_during_snapshot_discards_it_and_checks_version_again(self):
        triggered = False

        async def pause_once(command, params):
            nonlocal triggered
            if command == 'activity_get' and not triggered:
                triggered = True
                self.runner.paused = True
                self.runner.control_versions['job'] = 1

        self.client.handler = pause_once
        task = asyncio.create_task(self.claim())
        await asyncio.wait_for(self.runner.waiting.wait(), 2)
        self.assertEqual(self.client.writes(), [])
        self.client.version = 'changed-version'
        self.runner.paused = False
        self.runner.resume.set()
        result = await asyncio.wait_for(task, 2)
        self.assertEqual(result['status'], 'partial')
        self.assertEqual(self.client.writes(), [])
        self.assertGreaterEqual(sum(command == 'activity_get' for command, _ in self.client.calls), 2)

    async def test_stop_after_dispatch_marks_interrupted_and_propagates_signal(self):
        async def stop_after_write(command, params):
            if command == COMMAND:
                self.runner.stop = True

        self.client.handler = stop_after_write
        with self.assertRaises(WorkflowStopRequested):
            await self.claim()
        self.assertEqual(self.store.setting(HISTORY_KEY + self.account)[0]['status'], 'interrupted')
        self.assertEqual(self.store.setting(PUBLIC_KEY + self.account)['status'], 'stopped')
        self.assertEqual(len(self.client.writes()), 1)

    async def test_cancellation_during_request_preserves_unknown_and_never_resends(self):
        async def hang(command, params):
            if command == COMMAND:
                self.client.written.set()
                await asyncio.Event().wait()

        self.client.handler = hang
        task = asyncio.create_task(self.claim())
        await asyncio.wait_for(self.client.written.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.store.setting(HISTORY_KEY + self.account)[0]['status'], 'interrupted')
        self.client.handler = None
        await self.claim()
        self.assertEqual(len(self.client.writes()), 1)

    async def test_live_role_or_origin_swap_blocks_before_claim(self):
        self.client.body['role']['roleId'] += 1
        with self.assertRaises(GameError):
            await self.claim()
        self.assertEqual(self.client.writes(), [])

    async def test_history_cannot_be_rebound_to_another_role(self):
        await self.claim()
        history = self.store.setting(HISTORY_KEY + self.account)
        history[0]['originDigest'] = 'other-origin'
        self.store.set_setting(HISTORY_KEY + self.account, history)
        with self.assertRaises(GameError):
            await self.read()
        self.assertEqual(len(self.client.writes()), 1)

    async def test_corrupt_unknown_action_prevents_reservation_or_duplicate_dispatch(self):
        self.client.error = asyncio.TimeoutError()
        with self.assertRaises(GameError):
            await self.claim()
        history = self.store.setting(HISTORY_KEY + self.account)
        del history[0]['action']['period']
        self.store.set_setting(HISTORY_KEY + self.account, history)
        self.client.error = None
        with self.assertRaises(GameError):
            await self.claim()
        self.assertEqual(len(self.client.writes()), 1)

    async def test_read_shows_held_unknown_as_unavailable_until_resolved(self):
        self.client.error = asyncio.TimeoutError()
        with self.assertRaises(GameError):
            await self.claim()
        self.client.error = None
        result = await self.read()
        self.assertFalse(result['events'][0]['canClaim'])
        self.assertEqual(result['events'][0]['status'], 'previous_attempt_held')
        self.assertEqual(result['status'], 'partial')
        self.assertTrue(result['events'][1]['canClaim'])

    async def test_unknown_recruit_attempt_does_not_block_explicit_independent_box_choice(self):
        self.client.error = asyncio.TimeoutError()
        with self.assertRaises(GameError):
            await self.claim()
        self.client.error = None
        box = view()['events'][1]
        result = await self.claim(selected(box, {'1': 1}))
        self.assertEqual(len(self.client.writes()), 2)
        self.assertEqual(self.client.writes()[1][1]['typ'], 2)
        self.assertEqual(result['results'][1]['status'], 'confirmed')

    async def test_restart_projection_marks_in_flight_without_replay_or_credentials(self):
        async def hang(command, params):
            if command == COMMAND:
                self.client.written.set()
                await self.client.release.wait()

        self.client.handler = hang
        task = asyncio.create_task(self.claim())
        await asyncio.wait_for(self.client.written.wait(), 2)
        try:
            with patch.object(self.store, 'account', side_effect=AssertionError('No decryption on recovery')):
                self.assertTrue(mark_round_rewards_interrupted(self.store, self.account))
                self.assertFalse(mark_round_rewards_interrupted(self.store, self.account))
            self.assertEqual(self.store.setting(HISTORY_KEY + self.account)[0]['status'], 'interrupted')
            self.assertEqual(self.store.setting(PUBLIC_KEY + self.account)['status'], 'interrupted')
            self.assertEqual(len(self.client.writes()), 1)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task


class RoundRewardClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_transport_accepts_only_explicit_round_choice_and_read_commands(self):
        client = SimpleNamespace(credentials={'sessionProvider': 'cs'})
        with patch.object(GameClient, 'request', new=AsyncMock(return_value={})) as request:
            await _request(client, COMMAND, {'typ': 1, 'selectRewardsMap': {'0': 2}})
            await _request(client, 'activity_get', {})
            await _request(client, 'system_getdatabundlever', {'isAudit': False})
            self.assertEqual(request.await_count, 3)
        self.assertEqual(COMMANDS, frozenset({'role_getroleinfo', 'activity_get', 'system_getdatabundlever', COMMAND}))
        self.assertEqual(RoundRewardClient.allowed_commands, COMMANDS)

    async def test_transport_rejects_spending_arbitrary_and_malformed_choice_payloads(self):
        client = SimpleNamespace(credentials={'sessionProvider': 'cs'})
        invalid = [('hero_recruit', {}), ('item_openbox', {}), ('activity_reward', {}),
                   ('store_purchase', {}), (COMMAND, {}), (COMMAND, {'typ': 1, 'selectRewardsMap': {}}),
                   (COMMAND, {'typ': True, 'selectRewardsMap': {'0': 1}}),
                   (COMMAND, {'typ': 1, 'selectRewardsMap': {'0': True}}),
                   (COMMAND, {'typ': 1, 'selectRewardsMap': {0: 1}}),
                   (COMMAND, {'typ': 1, 'selectRewardsMap': {'01': 1}}),
                   (COMMAND, {'typ': 1, 'selectRewardsMap': {'0': 1001}}),
                   (COMMAND, {'typ': 1, 'selectRewardsMap': {'0': 1}, 'activityId': 1}),
                   ('activity_get', {'claim': True}), ('system_getdatabundlever', {'isAudit': True})]
        with patch.object(GameClient, 'request', new=AsyncMock()) as request:
            for command, params in invalid:
                with self.subTest(command=command, params=params), self.assertRaises(GameError):
                    await _request(client, command, params)
            request.assert_not_awaited()
        for provider in ('unknown', []):
            with self.subTest(provider=provider), self.assertRaises(GameError):
                round_reward_client({'sessionProvider': provider})


if __name__ == '__main__':
    unittest.main()
