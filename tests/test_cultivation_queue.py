"""Queue integration for the dedicated Legacy reader/claim factory."""
from copy import deepcopy
import asyncio
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from game_client import GameError
from jobs import Runner
from storage import Store


PROVIDERS = {'cs': '创世', 'wushuang': '无双', 'dream': '梦想', 'dianfeng': '巅峰'}
NOW = 1792900000000


class Hub:
    @staticmethod
    def client(_):
        raise AssertionError('generic client used')

    @staticmethod
    def provider(credentials):
        return credentials['sessionProvider']

    @staticmethod
    def role_params(_):
        return {}

    async def refresh(self, credentials):
        return dict(credentials)


def legacy(begin=NOW - 120000, season=11, progress=500):
    return {'scheduleId': season, 'exp': 100, 'createLevelId': 2,
            'createLevelEndTime': 0, 'produceLevelId': 1,
            'produceItemCnt': progress, 'hangUpBeginTime': begin}


class Scenario:
    def __init__(self, store, account, *, uncertain=False, completed=8000):
        self.store, self.account = store, account
        self.uncertain, self.completed = uncertain, completed
        self.calls, self.quantity = [], 1000
        self.state = legacy()

    async def request(self, command, params):
        self.calls.append((command, deepcopy(params)))
        if command == 'role_getroleinfo':
            return {'role': {'roleId': 42, 'serverId': 1,
                'levelId': self.completed + 1, 'chapter': 1,
                'items': {'99123': {'itemId': 99123, 'quantity': self.quantity}}}}
        if command == 'legacy_getinfo':
            return {'roleLegacy': deepcopy(self.state)}
        if command != 'legacy_claimhangup':
            raise AssertionError(command)
        attempt = self.store.setting('cultivationAttempt:' + self.account)
        assert attempt and attempt['status'] == 'in_flight'
        if self.uncertain:
            raise GameError('uncertain')
        self.state = legacy(begin=NOW, progress=620)
        self.quantity += 120
        return {'reward': [{'type': 3, 'itemId': 99123, 'value': 120}],
                'roleLegacy': deepcopy(self.state)}


class Factory:
    def __init__(self):
        self.scenario = None
        self.entered = self.closed = 0
        self.providers = []

    def __call__(self, credentials):
        factory, scenario = self, self.scenario
        factory.providers.append(credentials['sessionProvider'])

        class Client:
            server_time_ms = NOW

            async def __aenter__(self):
                factory.entered += 1
                return self

            async def __aexit__(self, *_):
                factory.closed += 1

            async def request(self, command, params):
                return await scenario.request(command, params)

        return Client()


class CultivationQueueTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(self.temp.name)
        self.addCleanup(self.store.db.close)
        self.factory = Factory()
        self.runner = Runner(self.store, client_factory=Hub.client,
                             session_hub=Hub(), cultivation_factory=self.factory)

    async def asyncTearDown(self):
        await self.runner.close()
        self.store.db.close()
        self.temp.cleanup()

    def account(self, provider='cs'):
        return self.store.save_verified_account(
            '功法队列', PROVIDERS[provider], 'tests',
            {'url': 'wss://cultivation.example.invalid/agent', 'roleToken': 'OFFLINE',
             'version': '2.50.3-native', 'sessionProvider': provider, 'serverId': 1},
            {'roleId': '42', 'serverId': 1, 'sessionProvider': provider})

    async def run_job(self, action, account, options=None):
        job = self.runner.create(action, [account], {} if options is None else options)
        await asyncio.wait_for(asyncio.shield(self.runner.tasks[job]), 3)
        return job, self.store.rows('SELECT * FROM items WHERE job_id=?', (job,))[0]

    async def test_cs_ws_dream_dispatch_dedicated_factory_and_confirm_claim(self):
        for provider in ('cs', 'wushuang', 'dream'):
            with self.subTest(provider=provider):
                account = self.account(provider)
                scenario = self.factory.scenario = Scenario(self.store, account)
                _, item = await self.run_job('cultivation_claim', account)
                self.assertEqual(item['state'], 'done')
                self.assertEqual(scenario.calls.count(('legacy_claimhangup', {})), 1)
                self.assertEqual(self.store.setting('cultivationAttempt:' + account)['status'], 'confirmed')
                self.assertEqual(self.factory.providers[-1], provider)
        self.assertEqual(self.factory.entered, self.factory.closed)

    async def test_read_uses_role_then_legacy_and_never_claims(self):
        account = self.account()
        scenario = self.factory.scenario = Scenario(self.store, account)
        _, item = await self.run_job('cultivation_read', account)
        self.assertEqual(item['state'], 'done')
        self.assertEqual([name for name, _ in scenario.calls],
                         ['role_getroleinfo', 'role_getroleinfo', 'legacy_getinfo', 'role_getroleinfo'])
        self.assertIsNone(self.store.setting('cultivationAttempt:' + account))

    async def test_under_8000_is_locked_before_legacy(self):
        account = self.account()
        scenario = self.factory.scenario = Scenario(self.store, account, completed=7999)
        _, item = await self.run_job('cultivation_claim', account)
        self.assertEqual(item['state'], 'locked')
        self.assertEqual([name for name, _ in scenario.calls], ['role_getroleinfo', 'role_getroleinfo'])
        self.assertIsNone(self.store.setting('cultivationAttempt:' + account))

    async def test_unknown_write_survives_restart_and_is_not_replayed(self):
        account = self.account()
        scenario = self.factory.scenario = Scenario(self.store, account, uncertain=True)
        _, item = await self.run_job('cultivation_claim', account)
        self.assertEqual(item['state'], 'uncertain')
        calls = list(scenario.calls)
        attempt = self.store.setting('cultivationAttempt:' + account)
        self.assertEqual(attempt['status'], 'uncertain')
        await self.runner.close()
        self.store.db.close()
        self.store = Store(self.temp.name)
        self.addCleanup(self.store.db.close)
        scenario.store = self.store
        self.factory.scenario = scenario
        self.runner = Runner(self.store, client_factory=Hub.client,
                             session_hub=Hub(), cultivation_factory=self.factory)
        _, item = await self.run_job('cultivation_claim', account)
        self.assertEqual(item['state'], 'uncertain')
        self.assertEqual([name for name, _ in scenario.calls if name == 'legacy_claimhangup'],
                         ['legacy_claimhangup'])

    async def test_dianfeng_is_rejected_before_queue_or_client(self):
        account = self.account('dianfeng')
        with self.assertRaisesRegex(ValueError, '尚未开放'):
            self.runner.create('cultivation_claim', [account], {})
        self.assertEqual(self.store.rows('SELECT * FROM jobs'), [])
        self.assertEqual(self.factory.providers, [])


if __name__ == '__main__':
    unittest.main()
