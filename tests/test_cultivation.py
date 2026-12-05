"""Offline Legacy contracts: unlocked reads, bounded writes, receipt ownership."""
from copy import deepcopy
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cultivation_client import CultivationClient, DreamCultivationClient, cultivation_client
from cultivation_state import (CultivationDataError, claim_rewards, inventory, legacy_snapshot,
                               public_numbers)
from cultivation_task import cultivation_options, mark_cultivation_interrupted, run_cultivation
from dream_session import DreamClient, role_params
from game_client import GameClient, GameError


NOW = 1792900000000
ACCOUNT = 'offline-cultivation'
SUMMARY = {'roleId': '42', 'serverId': 1}


def legacy(begin=NOW - 120000, season=11, progress=500):
    return {'scheduleId': season, 'exp': 100, 'createLevelId': 2,
            'createLevelEndTime': 0, 'produceLevelId': 1,
            'produceItemCnt': progress, 'hangUpBeginTime': begin}


class Store:
    def __init__(self):
        self.values = {}
        self.history = []

    def setting(self, key, default=None):
        return deepcopy(self.values.get(key, default))

    def set_setting(self, key, value):
        self.values[key] = deepcopy(value)
        self.history.append((key, deepcopy(value)))

    def log(self, *_):
        pass


class Runner:
    def __init__(self):
        self.store = Store()
        self.hub = SimpleNamespace(provider=lambda c: c['sessionProvider'])
        self.control_versions = {}
        self.items = []
        self.checkpoints = 0

    async def checkpoint(self, *_):
        self.checkpoints += 1

    def item(self, *args):
        self.items.append(args)


class Client:
    def __init__(self, runner, *, mode='normal', completed=8000, begin=None):
        self.runner = runner
        self.mode = mode
        self.completed = completed
        self.server_time_ms = NOW
        self.calls = []
        self.written = False
        self.legacy = legacy() if begin is None else legacy(begin=begin)
        self.quantity = 1000
        self.item_id = 99123  # Deliberately differs from cached material ID 37007.

    async def request(self, command, params):
        self.calls.append((command, deepcopy(params)))
        if command == 'role_getroleinfo':
            rid = 99 if self.written and self.mode == 'identity_changed' else 42
            role = {'roleId': rid, 'serverId': 1, 'levelId': self.completed + 1,
                    'chapter': 1, 'level': 99999, 'tower': {'id': 99999},
                    'items': {str(self.item_id): {'itemId': self.item_id, 'quantity': self.quantity}}}
            if self.mode == 'missing_mainline':
                del role['levelId']
            return {'role': role, 'privateToken': 'must-not-persist'}
        if command == 'legacy_getinfo':
            if self.mode == 'read_wrong_owner':
                return {'roleId': 99, 'roleLegacy': deepcopy(self.legacy)}
            value = deepcopy(self.legacy)
            if self.mode == 'no_season':
                value['scheduleId'] = 0
            return {'roleLegacy': value, 'privateToken': 'must-not-persist'}
        if command != 'legacy_claimhangup':
            raise AssertionError('unexpected command: ' + command)
        attempt = self.runner.store.setting('cultivationAttempt:' + ACCOUNT)
        assert attempt and attempt['status'] == 'in_flight'
        if self.mode == 'rejected':
            raise GameError('rejected', 100)
        self.written = True
        if self.mode == 'network':
            raise GameError('network')
        if self.mode == 'cancel':
            import asyncio
            raise asyncio.CancelledError()
        if self.mode != 'no_progress':
            self.legacy = legacy(begin=NOW, progress=620,
                                 season=12 if self.mode == 'season_changed' else 11)
        if self.mode == 'production_level_up':
            self.legacy.update(produceLevelId=2, produceItemCnt=20)
        if self.mode != 'no_credit':
            self.quantity += 120
        reward = [{'type': 3, 'itemId': self.item_id, 'value': 120}]
        body = {'reward': reward, 'roleLegacy': deepcopy(self.legacy)}
        if self.mode == 'missing_reward':
            del body['reward']
        if self.mode == 'delta_receipt':
            del body['roleLegacy']
        if self.mode == 'wrong_receipt_owner':
            body['roleId'] = 99
        if self.mode == 'controls_changed':
            self.runner.control_versions['job'] = 1
        return body


class CultivationStateTest(unittest.TestCase):
    def test_progress_is_not_claimable_and_durations_remain_unknown(self):
        value = legacy_snapshot({'roleLegacy': legacy()}, provider='cs', role_id='42',
                                server_id=1, server_time_ms=NOW)
        self.assertEqual(value['productionProgress'], 500)
        self.assertIsNone(value['claimable'])
        self.assertEqual(value['claimableSource'], 'server_check')
        self.assertIsNone(value['maximumProduceSeconds'])
        self.assertIsNone(value['minimumCollectSeconds'])
        self.assertEqual(value['elapsedMs'], 120000)

    def test_missing_values_remain_unknown_instead_of_zero(self):
        value = legacy_snapshot({'roleLegacy': {}}, provider='dream', role_id='42', server_id=1)
        self.assertIsNone(value['activeHangUp'])
        self.assertIsNone(value['scheduleId'])
        self.assertFalse(value['canSubmitClaim'])

    def test_scope_boolean_and_future_clock_are_rejected(self):
        for body in ({'roleId': 99, 'roleLegacy': legacy()},
                     {'roleLegacy': {**legacy(), 'scheduleId': True}},
                     {'roleLegacy': {**legacy(), 'hangUpBeginTime': NOW + 1}}):
            with self.subTest(body=body), self.assertRaises(CultivationDataError):
                legacy_snapshot(body, provider='cs', role_id='42', server_id=1, server_time_ms=NOW)

    def test_duplicate_inventory_identity_and_boolean_quantity_are_rejected(self):
        for items in ({'1': {'itemId': 2, 'quantity': 1}},
                      {'1': {'quantity': True}}, {'1': {'quantity': 1}, 1: {'quantity': 1}}):
            with self.subTest(items=items), self.assertRaises(CultivationDataError):
                inventory({'role': {'items': items}})

    def test_rewards_must_be_positive_native_items(self):
        for reward in ([], None, [{'type': 3, 'itemId': 1, 'value': 0}],
                       [{'type': True, 'itemId': 1, 'value': 2}],
                       [{'type': 2, 'itemId': 1, 'value': 2}]):
            with self.subTest(reward=reward), self.assertRaises(CultivationDataError):
                claim_rewards({'reward': reward})

    def test_large_quantities_keep_json_precision(self):
        self.assertEqual(public_numbers({'quantity': 2 ** 80})['quantity'], str(2 ** 80))


class CultivationClientTest(unittest.IsolatedAsyncioTestCase):
    async def test_exact_parameters_and_unrelated_writes_cannot_reach_transport(self):
        for provider in ('cs', 'wushuang', 'dream'):
            credentials = {'sessionProvider': provider, 'roleParams': {'inviteUid': 0}}
            client = cultivation_client(credentials)
            self.assertIsInstance(client, DreamClient if provider == 'dream' else GameClient)
            with patch.object(GameClient, 'request', new_callable=AsyncMock) as transport:
                for command in ('legacy_create', 'legacy_beginhangup', 'legacy_sendgift',
                                'legacy_speedcreatelevel', 'legacy_upgradecreatelevel'):
                    with self.assertRaises(GameError):
                        await client.request(command, {})
                for params in (None, [], False, {'count': 1}):
                    with self.assertRaises(GameError):
                        await client.request('legacy_claimhangup', params)
                transport.assert_not_called()
                expected = role_params(credentials) if provider == 'dream' else credentials['roleParams']
                await client.request('role_getroleinfo', expected)
                await client.request('legacy_getinfo', {})
                await client.request('legacy_claimhangup', {})
                self.assertEqual(transport.await_count, 3)

    async def test_role_boolean_and_explicit_unsupported_provider(self):
        client = CultivationClient({'sessionProvider': 'cs', 'roleParams': {'inviteUid': 0}})
        with patch.object(GameClient, 'request', new_callable=AsyncMock) as transport:
            with self.assertRaises(GameError):
                await client.request('role_getroleinfo', {'inviteUid': False})
            transport.assert_not_called()
        for provider in (None, 'dianfeng', 'unknown'):
            with self.assertRaises(GameError):
                cultivation_client({'sessionProvider': provider})
        self.assertEqual(DreamClient.allowed_commands, {'role_getroleinfo'})


class CultivationTaskTest(unittest.IsolatedAsyncioTestCase):
    async def run_task(self, *, mode='normal', execute=True, provider='cs', completed=8000,
                       begin=None, runner=None):
        runner = runner or Runner()
        client = Client(runner, mode=mode, completed=completed, begin=begin)
        result = await run_cultivation(runner, 'job', ACCOUNT, client,
                   {'sessionProvider': provider, 'serverId': 1}, {}, SUMMARY, execute=execute)
        return result, runner, client

    async def test_three_providers_confirm_one_claim_without_old_config_or_material_id(self):
        for provider in ('cs', 'wushuang', 'dream'):
            with self.subTest(provider=provider):
                result, runner, client = await self.run_task(provider=provider)
                self.assertEqual(result['state'], 'done')
                self.assertEqual(result['claims'], 1)
                self.assertEqual(result['rewards'], [{'itemId': 99123, 'quantity': 120}])
                self.assertIsNone(result['legacy']['claimable'])
                self.assertEqual(runner.store.setting('cultivationAttempt:' + ACCOUNT)['status'], 'confirmed')
                self.assertEqual(sum(c == 'legacy_claimhangup' for c, _ in client.calls), 1)
                self.assertNotIn('must-not-persist', repr(runner.store.values))

    async def test_read_only_and_gate_before_legacy(self):
        result, _, client = await self.run_task(execute=False)
        self.assertEqual(result['state'], 'done')
        self.assertEqual([c for c, _ in client.calls],
                         ['role_getroleinfo', 'legacy_getinfo', 'role_getroleinfo'])
        for execute in (False, True):
            result, _, client = await self.run_task(execute=execute, completed=7999)
            self.assertEqual(result['state'], 'locked')
            self.assertEqual(client.calls, [('role_getroleinfo', {})])

    async def test_tower_and_role_level_never_substitute_for_mainline(self):
        result, _, client = await self.run_task(mode='missing_mainline')
        self.assertEqual(result['stopReason'], 'cultivation_mainline_unknown')
        self.assertEqual(len(client.calls), 1)

    async def test_inactive_and_unestablished_never_start_production(self):
        for kwargs, reason in (({'begin': 0}, 'cultivation_not_running'),
                               ({'mode': 'no_season'}, 'cultivation_not_established')):
            result, runner, client = await self.run_task(**kwargs)
            self.assertEqual(result['stopReason'], reason)
            self.assertNotIn('cultivationAttempt:' + ACCOUNT, runner.store.values)
            self.assertFalse(any(c not in ('role_getroleinfo', 'legacy_getinfo') for c, _ in client.calls))

    async def test_explicit_refusal_is_known_and_not_retried(self):
        result, runner, client = await self.run_task(mode='rejected')
        self.assertEqual(result['state'], 'rejected')
        self.assertEqual(result['claims'], 0)
        self.assertEqual(runner.store.setting('cultivationAttempt:' + ACCOUNT)['status'], 'rejected')
        self.assertEqual(sum(c == 'legacy_claimhangup' for c, _ in client.calls), 1)

    async def test_unknown_results_hold_and_later_attempt_never_replays(self):
        for mode in ('network', 'missing_reward', 'no_credit', 'no_progress', 'season_changed',
                     'identity_changed', 'wrong_receipt_owner', 'controls_changed'):
            with self.subTest(mode=mode):
                result, runner, _ = await self.run_task(mode=mode)
                self.assertEqual(result['state'], 'uncertain')
                self.assertEqual(runner.store.setting('cultivationAttempt:' + ACCOUNT)['status'], 'uncertain')
                again, _, client = await self.run_task(runner=runner)
                self.assertEqual(again['state'], 'uncertain')
                self.assertEqual(client.calls, [])

    async def test_delta_receipt_is_confirmed_by_full_fresh_post_read(self):
        result, _, _ = await self.run_task(mode='delta_receipt')
        self.assertEqual(result['state'], 'done')

    async def test_production_level_up_can_reset_progress_but_still_requires_credit(self):
        result, _, _ = await self.run_task(mode='production_level_up')
        self.assertEqual(result['state'], 'done')
        self.assertEqual(result['legacy']['produceLevelId'], 2)
        self.assertEqual(result['legacy']['productionProgress'], 20)

    async def test_wrong_read_owner_and_unsupported_provider_do_not_write(self):
        for kwargs in ({'mode': 'read_wrong_owner'}, {'provider': 'dianfeng'}):
            result, runner, client = await self.run_task(**kwargs)
            self.assertNotEqual(result['state'], 'done')
            self.assertNotIn('cultivationAttempt:' + ACCOUNT, runner.store.values)
            self.assertNotIn('legacy_claimhangup', [c for c, _ in client.calls])

    async def test_restart_and_cancellation_keep_write_held(self):
        runner = Runner()
        import asyncio
        with self.assertRaises(asyncio.CancelledError):
            await self.run_task(mode='cancel', runner=runner)
        self.assertEqual(runner.store.setting('cultivationAttempt:' + ACCOUNT)['status'], 'uncertain')
        runner.store.set_setting('cultivationAttempt:' + ACCOUNT, {'status': 'in_flight'})
        runner.store.set_setting('cultivation:' + ACCOUNT, {'state': 'running'})
        mark_cultivation_interrupted(runner.store, ACCOUNT)
        self.assertEqual(runner.store.setting('cultivationAttempt:' + ACCOUNT)['status'], 'interrupted')
        self.assertEqual(runner.store.setting('cultivation:' + ACCOUNT)['state'], 'uncertain')

    def test_options_exclude_implicit_spending_and_extra_operations(self):
        self.assertEqual(cultivation_options({}, execute=True), {})
        for options in (None, [], {'beginHangUp': True}, {'buy': True}, {'count': 2}):
            with self.assertRaises(ValueError):
                cultivation_options(options, execute=True)


if __name__ == '__main__':
    unittest.main()
