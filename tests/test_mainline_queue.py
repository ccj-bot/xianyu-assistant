"""Runner queue integration for mainline reads, runs and no-replay recovery."""
import asyncio
from copy import deepcopy
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from game_client import GameError
from jobs import Runner
from storage import Store


GAMES = {'cs': '创世', 'wushuang': '无双', 'dream': '梦想', 'dianfeng': '巅峰'}
TARGET = {'targetCompleted': 7}


def forbidden_client(_):
    raise AssertionError('generic factory must not be selected')


class Hub:
    @staticmethod
    def provider(credentials):
        return credentials['sessionProvider']

    @staticmethod
    def role_params(_):
        return {'scene': ''}

    async def refresh(self, credentials):
        return dict(credentials)


class Scenario:
    def __init__(self, store, account, *, level=7, unknown=False, block=False):
        self.store, self.account = store, account
        self.level, self.unknown, self.block = level, unknown, block
        self.calls, self.entered = [], asyncio.Event()
        self.release = asyncio.Event()

    def count(self, command):
        return sum(name == command for name, _ in self.calls)

    def writes(self):
        return [(name, params) for name, params in self.calls if name != 'role_getroleinfo']

    async def request(self, command, params):
        self.calls.append((command, deepcopy(params)))
        if command == 'role_getroleinfo':
            return {'role': {'roleId': 42, 'serverId': 1, 'levelId': self.level,
                             'chapter': 1, 'level': 999, 'tower': {'id': 999}}}
        attempt = self.store.setting('mainlineAttempt:' + self.account)
        assert attempt and attempt['status'] == 'in_flight', 'intent must precede mainline dispatch'
        self.assert_empty(params)
        if command == 'fight_calcleveltime':
            return {'currLevel': self.level, 'battleTime': 0.01}
        if command == 'fight_level':
            self.entered.set()
            if self.unknown:
                raise GameError('uncertain')
            if self.block:
                await self.release.wait()
            self.level += 1
            return {'success': True, 'currLevel': self.level, 'nextTime': 0.01}
        raise AssertionError('unexpected command: ' + command)

    @staticmethod
    def assert_empty(params):
        if params != {}:
            raise AssertionError('mainline body must be empty')


class Factory:
    def __init__(self):
        self.scenario = None
        self.providers = []
        self.entered = self.closed = 0

    def __call__(self, credentials):
        scenario, factory = self.scenario, self

        class Client:
            async def __aenter__(self):
                factory.entered += 1
                return self

            async def __aexit__(self, *_):
                factory.closed += 1

            async def request(self, command, params):
                return await scenario.request(command, params)

        self.providers.append(credentials['sessionProvider'])
        return Client()


class MainlineQueueTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(self.temp.name)
        self.addCleanup(self.store.db.close)
        self.factory = Factory()
        self.runner = self.make_runner()

    async def asyncTearDown(self):
        await self.runner.close()
        if self.store.db:
            self.store.db.close()
            self.store.db = None

    def make_runner(self):
        return Runner(self.store, client_factory=forbidden_client, session_hub=Hub(),
            mainline_factory=self.factory)

    def account(self, provider='cs'):
        credentials = {'url': 'wss://mainline.example.invalid/agent',
                       'roleToken': 'OFFLINE-MAINLINE', 'version': '2.50.3-native',
                       'sessionProvider': provider, 'serverId': 1}
        return self.store.save_verified_account(
            '主线离线账号', GAMES[provider], 'tests', credentials,
            {'roleId': '42', 'serverId': 1, 'sessionProvider': provider})

    async def wait_job(self, job):
        await asyncio.wait_for(asyncio.shield(self.runner.tasks[job]), 5)
        return self.store.rows('SELECT * FROM items WHERE job_id=?', (job,))[0]

    async def test_read_and_run_use_mainline_factory_for_cs_ws_dream(self):
        for provider in ('cs', 'wushuang', 'dream'):
            with self.subTest(provider=provider):
                account = self.account(provider)
                scenario = self.factory.scenario = Scenario(self.store, account)
                read_job = self.runner.create('mainline_read', [account])
                read_item = await self.wait_job(read_job)
                self.assertEqual(read_item['state'], 'done')
                self.assertEqual(scenario.writes(), [])
                self.assertEqual(self.store.setting('mainline:' + account)['completedLevels'], 6)
                run_job = self.runner.create('mainline_run', [account], TARGET)
                run_item = await self.wait_job(run_job)
                view = self.store.setting('mainline:' + account)
                self.assertEqual(run_item['state'], 'done')
                self.assertEqual(view['completedLevels'], 7)
                self.assertEqual(view['battles'], 1)
                self.assertEqual(scenario.count('fight_calcleveltime'), 1)
                self.assertEqual(scenario.count('fight_level'), 1)
                self.assertEqual(self.factory.providers[-1], provider)
        self.assertEqual(self.factory.entered, self.factory.closed)

    async def test_options_and_dianfeng_are_rejected_before_job_or_client(self):
        account = self.account('cs')
        for options in ({}, {'targetCompleted': True}, {'targetCompleted': 0},
                        {'targetCompleted': 7, 'maxBattles': 1},
                        {'targetCompleted': 7, 'extra': 1}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.runner.create('mainline_run', [account], options)
        dream = self.account('dream')
        with self.assertRaises(ValueError):
            self.runner.create('mainline_read', [dream], {'unexpected': 1})
        dfg = self.account('dianfeng')
        with self.assertRaisesRegex(ValueError, '尚未开放'):
            self.runner.create('mainline_run', [dfg], TARGET)
        self.assertEqual(self.store.rows('SELECT * FROM jobs'), [])
        self.assertEqual(self.factory.providers, [])

    async def test_unknown_write_survives_restart_and_new_run_does_not_replay(self):
        account = self.account()
        scenario = self.factory.scenario = Scenario(self.store, account, unknown=True)
        job = self.runner.create('mainline_run', [account], TARGET)
        item = await self.wait_job(job)
        self.assertEqual(item['state'], 'uncertain')
        attempt = self.store.setting('mainlineAttempt:' + account)
        self.assertEqual(attempt['status'], 'uncertain')
        writes_before = scenario.writes()
        await self.runner.close()
        self.store.db.close()
        self.store = Store(self.temp.name)
        self.runner = self.make_runner()
        self.factory.scenario.store = self.store
        self.assertEqual(self.store.setting('mainlineAttempt:' + account), attempt)
        job2 = self.runner.create('mainline_run', [account], TARGET)
        item2 = await self.wait_job(job2)
        self.assertEqual(item2['state'], 'uncertain')
        self.assertEqual(scenario.writes(), writes_before)
        self.assertEqual(self.store.setting('mainlineAttempt:' + account), attempt)

    async def test_cancelled_unknown_write_keeps_queue_item_uncertain(self):
        account = self.account()
        scenario = self.factory.scenario = Scenario(self.store, account, block=True)
        job = self.runner.create('mainline_run', [account], TARGET)
        await asyncio.wait_for(scenario.entered.wait(), 2)
        attempt = self.store.setting('mainlineAttempt:' + account)
        self.assertEqual(attempt['status'], 'in_flight')
        task = self.runner.tasks[job]
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        item = self.store.rows('SELECT * FROM items WHERE job_id=?', (job,))[0]
        self.assertEqual(item['state'], 'uncertain')
        self.assertEqual(self.store.setting('mainline:' + account)['state'], 'uncertain')
        self.assertIn(self.store.setting('mainlineAttempt:' + account)['status'],
                      ('uncertain', 'interrupted'))

    async def test_stop_while_unknown_write_is_pending_keeps_queue_item_uncertain(self):
        account = self.account()
        scenario = self.factory.scenario = Scenario(self.store, account, block=True)
        job = self.runner.create('mainline_run', [account], TARGET)
        await asyncio.wait_for(scenario.entered.wait(), 2)
        self.runner.control(job, 'stop')
        scenario.release.set()
        await asyncio.wait_for(asyncio.shield(self.runner.tasks[job]), 5)
        item = self.store.rows('SELECT * FROM items WHERE job_id=?', (job,))[0]
        self.assertEqual(item['state'], 'uncertain')
        self.assertEqual(self.store.setting('mainline:' + account)['state'], 'uncertain')
        self.assertIn(self.store.setting('mainlineAttempt:' + account)['status'],
                      ('uncertain', 'interrupted'))


if __name__ == '__main__':
    unittest.main()
