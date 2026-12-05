"""Serial mainline workflow, dynamic gates, and persistent no-replay checks."""
import asyncio
from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import mainline_task
from game_client import GameError
from task_control import WorkflowStopRequested


ACCOUNT = 'offline-mainline'
SUMMARY = {'roleId': '42', 'serverId': 1}
OPTIONS = {'targetCompleted': 8000}


class Store:
    def __init__(self):
        self.values = {}

    def setting(self, key, default=None):
        return deepcopy(self.values.get(key, default))

    def set_setting(self, key, value):
        self.values[key] = deepcopy(value)

    def log(self, *_):
        pass


class Runner:
    def __init__(self, store=None):
        self.store = store or Store()
        self.control_versions = {}
        self.hub = SimpleNamespace(provider=lambda value: value['sessionProvider'])
        self.items = []

    async def checkpoint(self, *_):
        pass

    def item(self, *args):
        self.items.append(args)


class Client:
    def __init__(self, runner, *, level=7999, success=True, advance=1,
                 failure=None, malformed=None, next_time=1):
        self.store = runner.store
        self.level, self.chapter, self.role_id = level, 80, 42
        self.success, self.advance, self.failure = success, advance, failure
        self.malformed, self.next_time = malformed, next_time
        self.calls = []

    def count(self, command):
        return sum(name == command for name, _ in self.calls)

    def writes(self):
        return [(name, params) for name, params in self.calls if name != 'role_getroleinfo']

    async def request(self, command, params):
        self.calls.append((command, deepcopy(params)))
        if command == 'role_getroleinfo':
            return {'role': {'roleId': self.role_id, 'serverId': 1,
                             'levelId': self.level, 'chapter': self.chapter,
                             'level': 9999, 'tower': {'id': 10000}, 'secret': 'PRIVATE-SENTINEL'}}
        attempt = self.store.setting('mainlineAttempt:' + ACCOUNT)
        assert attempt and attempt['status'] == 'in_flight', 'persist the intent before dispatch'
        assert params == {}, 'native server mainline actions accept an empty body'
        if self.failure == command:
            raise GameError('uncertain')
        if command == 'fight_calcleveltime':
            return {'currLevel': self.level, 'battleTime': 1, 'secret': 'PRIVATE-SENTINEL'}
        if command == 'fight_level':
            self.level += self.advance if self.success else 0
            body = {'success': self.success, 'currLevel': self.level,
                    'nextTime': self.next_time, 'secret': 'PRIVATE-SENTINEL'}
            if self.malformed:
                body.update(self.malformed)
            return body
        raise AssertionError(command)


class MainlineOptionsTest(unittest.TestCase):
    def test_canonical_completed_target(self):
        self.assertEqual(mainline_task.mainline_options({}, execute=False), {})
        self.assertEqual(mainline_task.mainline_options({'targetCompleted': 8000}, execute=True),
                         {'targetCompleted': 8000})
        self.assertEqual(mainline_task.mainline_options({'targetCompleted': 1_000_000},
                         execute=True), {'targetCompleted': 1_000_000})

    def test_reject_extra_fields_coercions_missing_target_and_non_dict(self):
        invalid = (None, [], {}, {'targetCompleted': True}, {'targetCompleted': '8000'},
                   {'targetCompleted': 8000.0}, {'targetCompleted': 0},
                   {'targetCompleted': 1_000_001},
                   {'targetCompleted': 1, 'maxBattles': 1},
                   {'targetCompleted': 1, 'command': 'fight_endlevel'})
        for options in invalid:
            with self.subTest(options=options), self.assertRaises(ValueError):
                mainline_task.mainline_options(options, execute=True)
        with self.assertRaises(ValueError):
            mainline_task.mainline_options({'targetCompleted': 8000}, execute=False)


class MainlineTaskTest(unittest.IsolatedAsyncioTestCase):
    async def run_task(self, runner, client, *, execute=True, options=None,
                       provider='cs', on_wait=None, job='job'):
        with patch.object(mainline_task, 'wait_mainline', AsyncMock(side_effect=on_wait)) as waiting:
            result = await mainline_task.run_mainline(runner, job, ACCOUNT, client,
                {'sessionProvider': provider, 'serverId': 1}, {}, SUMMARY,
                (OPTIONS if options is None else options) if execute else {}, execute=execute)
        return result, waiting

    async def test_read_is_fresh_role_only_and_does_not_settle_or_calculate(self):
        runner = Runner()
        client = Client(runner)
        result, waiting = await self.run_task(runner, client, execute=False)
        self.assertEqual(client.calls, [('role_getroleinfo', {})])
        self.assertEqual(result['currentLevelId'], 7999)
        self.assertEqual(result['completedLevels'], 7998)
        self.assertEqual(result['state'], 'done')
        self.assertIsNone(runner.store.setting('mainlineAttempt:' + ACCOUNT))
        waiting.assert_not_awaited()
        self.assertNotIn('PRIVATE', str(runner.store.values))

    async def test_three_providers_confirm_two_actual_levels_and_completed_target(self):
        for provider in ('cs', 'wushuang', 'dream'):
            with self.subTest(provider=provider):
                runner = Runner()
                client = Client(runner)
                result, waiting = await self.run_task(runner, client, provider=provider)
                self.assertEqual(result['state'], 'done')
                self.assertEqual(result['completedLevels'], 8000)
                self.assertEqual(result['currentLevelId'], 8001)
                self.assertEqual(result['wins'], 2)
                self.assertEqual(result['battles'], 2)
                self.assertEqual(client.count('fight_calcleveltime'), 2)
                self.assertEqual(client.count('fight_level'), 2)
                self.assertEqual(waiting.await_count, 2)
                self.assertEqual(runner.store.setting('mainlineAttempt:' + ACCOUNT)['status'], 'confirmed')
                self.assertNotIn('PRIVATE', str(runner.store.values))

    async def test_already_completed_target_never_writes(self):
        runner = Runner()
        client = Client(runner, level=8001)
        result, _ = await self.run_task(runner, client)
        self.assertEqual(result['stopReason'], 'mainline_target_reached')
        self.assertEqual(client.writes(), [])

    async def test_explicit_failure_stops_without_retry_or_fake_progress(self):
        runner = Runner()
        client = Client(runner, success=False)
        result, _ = await self.run_task(runner, client)
        self.assertEqual(result['stopReason'], 'mainline_lost')
        self.assertEqual(result['wins'], 0)
        self.assertEqual(result['completedLevels'], 7998)
        self.assertEqual(client.count('fight_level'), 1)
        self.assertEqual(runner.store.setting('mainlineAttempt:' + ACCOUNT)['status'], 'confirmed')

    async def test_unknown_no_progress_and_rollback_hold_the_write(self):
        for kwargs, reason in (({'advance': 0}, 'mainline_no_progress'),
                               ({'advance': -1}, 'mainline_rollback'),
                               ({'advance': 2}, 'mainline_progress_unconfirmed'),
                               ({'malformed': {'success': 1}}, 'mainline_result_shape'),
                               ({'malformed': {'currLevel': 9999}}, 'mainline_progress_unconfirmed')):
            with self.subTest(reason=reason):
                runner = Runner()
                client = Client(runner, **kwargs)
                result, _ = await self.run_task(runner, client)
                self.assertEqual(result['stopReason'], reason)
                self.assertEqual(result['state'], 'uncertain')
                self.assertEqual(result['wins'], 0)
                attempt = runner.store.setting('mainlineAttempt:' + ACCOUNT)
                self.assertEqual(attempt['status'], 'uncertain')
                writes_before = client.writes()
                await self.run_task(runner, client, job='new-job')
                self.assertEqual(client.writes(), writes_before)

    async def test_calculation_and_settlement_network_uncertainty_never_replay(self):
        for command in ('fight_calcleveltime', 'fight_level'):
            with self.subTest(command=command):
                runner = Runner()
                client = Client(runner, failure=command)
                result, _ = await self.run_task(runner, client)
                self.assertEqual(result['state'], 'uncertain')
                self.assertEqual(client.count(command), 1)
                attempt = runner.store.setting('mainlineAttempt:' + ACCOUNT)
                writes_before = client.writes()
                await self.run_task(runner, client, job='new-job')
                self.assertEqual(client.writes(), writes_before)
                self.assertEqual(runner.store.setting('mainlineAttempt:' + ACCOUNT), attempt)

    async def test_dynamic_progress_identity_or_controls_stop_before_settlement(self):
        for change, reason in (('target', 'mainline_target_reached'), ('progress', 'mainline_changed'),
                               ('identity', 'role_shape'), ('controls', 'controls_changed')):
            with self.subTest(change=change):
                runner = Runner()
                client = Client(runner)

                async def during_wait(*_):
                    if change == 'target':
                        client.level = 8001
                    elif change == 'progress':
                        client.level += 1
                    elif change == 'identity':
                        client.role_id = 99
                    else:
                        runner.control_versions['job'] = 2

                result, _ = await self.run_task(runner, client, on_wait=during_wait)
                self.assertEqual(result['stopReason'], reason)
                self.assertEqual(client.count('fight_calcleveltime'), 1)
                self.assertEqual(client.count('fight_level'), 0)

    async def test_push_to_10000_without_former_battle_bounds(self):
        runner = Runner()
        client = Client(runner, level=1)
        result, _ = await self.run_task(runner, client, options={'targetCompleted': 10000})
        self.assertEqual(result['state'], 'done')
        self.assertEqual(result['stopReason'], 'mainline_target_reached')
        self.assertEqual(result['completedLevels'], 10000)
        self.assertEqual(result['currentLevelId'], 10001)
        self.assertEqual(result['battles'], 10000)
        self.assertEqual(result['wins'], 10000)
        self.assertEqual(client.count('fight_level'), 10000)

    async def test_negative_server_next_time_stop(self):
        runner = Runner()
        client = Client(runner, success=False, next_time=-1)
        result, _ = await self.run_task(runner, client)
        self.assertEqual(result['stopReason'], 'mainline_timeout')
        self.assertEqual(client.count('fight_level'), 1)

    async def test_cancelled_pending_settlement_is_retained_and_held(self):
        runner = Runner()
        client = Client(runner)
        entered, release = asyncio.Event(), asyncio.Event()
        request = client.request

        async def blocking(command, params):
            body = await request(command, params)
            if command == 'fight_level':
                entered.set()
                await release.wait()
            return body

        client.request = blocking
        task = asyncio.create_task(self.run_task(runner, client))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            entry = runner.store.setting('mainlineAttempt:' + ACCOUNT)
            self.assertEqual(entry['status'], 'in_flight')
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        finally:
            if not task.done():
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        pending = runner.store.setting('mainlineAttempt:' + ACCOUNT)
        self.assertEqual(pending['id'], entry['id'])
        self.assertIn(pending['status'], ('uncertain', 'interrupted'))
        writes_before = client.writes()
        await self.run_task(runner, client, job='after-cancel')
        self.assertEqual(client.writes(), writes_before)

    async def test_restart_marks_inflight_and_read_can_observe_without_clearing_it(self):
        runner = Runner()
        client = Client(runner, failure='fight_level')
        await self.run_task(runner, client)
        pending = runner.store.setting('mainlineAttempt:' + ACCOUNT)
        runner.store.set_setting('mainlineAttempt:' + ACCOUNT, {**pending, 'status': 'in_flight'})
        mainline_task.mark_mainline_interrupted(runner.store, ACCOUNT)
        interrupted = runner.store.setting('mainlineAttempt:' + ACCOUNT)
        self.assertEqual(interrupted['status'], 'interrupted')
        writes_before = client.writes()
        result, _ = await self.run_task(runner, client, execute=False)
        self.assertEqual(result['state'], 'uncertain')
        self.assertEqual(client.writes(), writes_before)
        self.assertEqual(runner.store.setting('mainlineAttempt:' + ACCOUNT), interrupted)

    async def test_dianfeng_is_blocked_without_any_request(self):
        runner = Runner()
        client = Client(runner)
        result, _ = await self.run_task(runner, client, provider='dianfeng')
        self.assertEqual(result['stopReason'], 'unsupported')
        self.assertEqual(client.calls, [])


if __name__ == '__main__':
    unittest.main()
