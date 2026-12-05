"""Batch growth termination and manual handoff; no game service is contacted."""
import asyncio
from copy import deepcopy
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from bootstrap_task import bootstrap_snapshot
from feature_run import FeatureStop
from game_client import GameError
from jobs import Runner
from storage import Store


TARGET = 8_000_000_000
STEP = {'command': 'hero_lordupgradelevel', 'params': {'upgradeNum': 1}, 'label': '主公升级'}


class Hub:
    @staticmethod
    def provider(credentials):
        return credentials['sessionProvider']

    @staticmethod
    def role_params(_):
        return {}

    async def refresh(self, credentials):
        return dict(credentials)


class Scenario:
    def __init__(self, store, account, *, power=TARGET, level=8000, lord=6000):
        self.store, self.account = store, account
        self.power, self.level, self.lord = power, level, lord
        self.calls, self.entered, self.closed = [], 0, 0
        self.unknown = False

    def factory(self, _):
        owner = self

        class Client:
            async def __aenter__(self):
                owner.entered += 1
                return self

            async def __aexit__(self, *_):
                owner.closed += 1

            async def request(self, command, params):
                owner.calls.append((command, deepcopy(params)))
                if command == 'role_getroleinfo':
                    return {'role': {'roleId': 42, 'serverId': 1, 'power': owner.power,
                        'levelId': owner.level, 'lord': {'level': owner.lord}}}
                if command != STEP['command'] or params != STEP['params']:
                    raise AssertionError('No battle, purchase or Legacy command is allowed')
                entry = owner.store.setting('bootstrapAttempt:' + owner.account)
                if not entry or entry['status'] != 'in_flight':
                    raise AssertionError('The write intent must already be durable')
                if owner.unknown:
                    raise GameError('uncertain')
                owner.lord += 1
                owner.power = TARGET
                return {'ok': True}

        return Client()

    def writes(self):
        return [row for row in self.calls if row[0] != 'role_getroleinfo']


class BootstrapQueueTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(self.temp.name)
        self.account = self.store.save_verified_account('梦想测试', '梦想', 'tests',
            {'url': 'wss://offline.invalid/agent', 'roleToken': 'OFFLINE-BOOTSTRAP',
             'sessionProvider': 'dream', 'expectedRoleId': '42', 'serverId': 1},
            {'roleId': '42', 'serverId': 1, 'sessionProvider': 'dream'})
        self.scenario = Scenario(self.store, self.account)
        self.runner = self.make_runner()

    def make_runner(self):
        def forbidden(_):
            raise AssertionError('The generic client must not be selected')
        return Runner(self.store, client_factory=forbidden, session_hub=Hub(),
                      bootstrap_factory=self.scenario.factory)

    async def asyncTearDown(self):
        await self.runner.close()
        self.store.db.close()
        self.temp.cleanup()

    async def submit(self, action):
        job = self.runner.create(action, [self.account], {})
        await asyncio.wait_for(self.runner.tasks[job], 5)
        return self.store.rows('SELECT state,note FROM items WHERE job_id=?', (job,))[0], self.store.setting('bootstrap:' + self.account)

    async def test_reached_target_is_a_finished_handoff_with_no_growth_config_or_writes(self):
        with patch('bootstrap_task.verified_bootstrap_config', new_callable=AsyncMock) as config:
            item, view = await self.submit('bootstrap_prepare')
        config.assert_not_awaited()
        self.assertEqual(item['state'], 'done')
        self.assertEqual(view['stage'], 'waiting_manual_mainline')
        self.assertEqual(view['completedLevels'], 7999)
        self.assertFalse(view['readyForLegacy'])
        self.assertEqual(self.scenario.writes(), [])
        self.assertFalse(self.store.busy(self.account))
        self.assertEqual(self.scenario.entered, self.scenario.closed)

    async def test_manual_mainline_is_rechecked_and_not_inferred_from_old_status(self):
        await self.submit('bootstrap_prepare')
        self.scenario.level, self.scenario.power = 8001, 123
        item, view = await self.submit('bootstrap_read')
        self.assertEqual((item['state'], view['stage']), ('done', 'ready_for_legacy'))
        self.assertTrue(view['readyForLegacy'])
        self.assertEqual(view['completedLevels'], 8000)
        self.scenario.lord = 5999
        _, view = await self.submit('bootstrap_read')
        self.assertFalse(view['readyForLegacy'])
        self.assertNotEqual(view['stage'], 'ready_for_legacy')
        self.assertEqual(self.scenario.writes(), [])

    async def test_growth_replans_after_each_write_and_stops_exactly_when_power_reaches_target(self):
        self.scenario.power, self.scenario.lord = TARGET - 1, 5999
        with patch('bootstrap_task.verified_bootstrap_config', new=AsyncMock(return_value={})) as config, \
             patch('bootstrap_task.next_growth_step', return_value=STEP) as plan, \
             patch('bootstrap_task.verify_growth_step', side_effect=lambda s,b,a,r,c: a['lord']['level'] == b['lord']['level'] + 1):
            item, view = await self.submit('bootstrap_prepare')
        config.assert_awaited_once()
        self.assertEqual(plan.call_count, 1)
        self.assertEqual(self.scenario.writes(), [(STEP['command'], STEP['params'])])
        self.assertEqual((item['state'], view['stage'], view['actions']), ('done', 'waiting_manual_mainline', 1))
        self.assertEqual(self.store.setting('bootstrapAttempt:' + self.account)['status'], 'confirmed')

    async def test_insufficient_resources_do_not_masquerade_as_target_reached(self):
        self.scenario.power = TARGET - 1
        with patch('bootstrap_task.verified_bootstrap_config', new=AsyncMock(return_value={})), \
             patch('bootstrap_task.next_growth_step', return_value=None), \
             patch('bootstrap_task.growth_stop_reason', return_value='进阶石不足'):
            item, view = await self.submit('bootstrap_prepare')
        self.assertEqual(item['state'], 'partial')
        self.assertEqual(view['stage'], 'resources_needed')
        self.assertFalse(view['targetReached'])
        self.assertEqual(view['resourceReason'], '进阶石不足')
        self.assertEqual(self.scenario.writes(), [])

    async def test_unknown_result_survives_restart_and_read_never_replays_it(self):
        self.scenario.power, self.scenario.unknown = TARGET - 1, True
        with patch('bootstrap_task.verified_bootstrap_config', new=AsyncMock(return_value={})), \
             patch('bootstrap_task.next_growth_step', return_value=STEP):
            item, _ = await self.submit('bootstrap_prepare')
        self.assertEqual(item['state'], 'uncertain')
        await self.runner.close()
        self.runner = self.make_runner()
        self.scenario.power = TARGET
        item, view = await self.submit('bootstrap_read')
        self.assertEqual(item['state'], 'uncertain')
        self.assertEqual(view['stage'], 'waiting_manual_mainline')
        self.assertEqual(len(self.scenario.writes()), 1)
        item, _ = await self.submit('bootstrap_prepare')
        self.assertEqual(item['state'], 'uncertain')
        self.assertEqual(len(self.scenario.writes()), 1)

    async def test_foreign_provider_and_extra_options_are_rejected_before_connection(self):
        other = self.store.save_verified_account('创世测试', '创世', 'tests',
            {'url': 'wss://offline.invalid/agent', 'roleToken': 'OFFLINE-CS', 'serverId': 1},
            {'roleId': '43', 'serverId': 1})
        for action in ('bootstrap_prepare', 'bootstrap_read'):
            with self.assertRaises(ValueError):
                self.runner.create(action, [other], {})
            with self.assertRaises(ValueError):
                self.runner.create(action, [self.account], {'targetPower': TARGET - 1})
        self.assertEqual(self.scenario.entered, 0)
        self.assertEqual(self.store.rows('SELECT * FROM jobs'), [])

    async def test_public_progress_contains_no_credentials(self):
        # HTTP deletion/provider scoping is covered in test_provider_scope_api.
        # This checks that the public record contains no credential fields.
        _, view = await self.submit('bootstrap_read')
        self.assertNotIn('credentials', view)
        self.assertNotIn('roleToken', str(view))
        self.assertNotIn('OFFLINE-BOOTSTRAP', str(view))


class BootstrapSnapshotTests(unittest.TestCase):
    def test_invalid_or_missing_fields_are_not_silently_treated_as_zero(self):
        base = {'power': TARGET, 'levelId': 8001, 'lord': {'level': 6000}}
        for key, value in [('power', True), ('power', float(TARGET)), ('levelId', 0), ('lord', {})]:
            with self.subTest(key=key, value=value), self.assertRaises(FeatureStop):
                bootstrap_snapshot({**base, key: value})
