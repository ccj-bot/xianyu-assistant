"""Arena integration through the real queue and SQLite store, without sockets."""
import asyncio
from copy import deepcopy
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import arena_task
from game_client import GameError
from jobs import Runner
from storage import Store
from test_arena_task import battle_team, beijing_ms


OPTIONS = {'targetRank': 10, 'maxBattles': 1, 'maxCandidates': 1}
RUNTIME = {'battleVersion': 2050003, 'ticketItemId': 1007,
           'sourceVersion': 'offline-current', 'source': 'offline-public'}
GAMES = {'cs': '创世', 'wushuang': '无双', 'dream': '梦想', 'dianfeng': '巅峰'}
READS = {'role_getroleinfo', 'arena_getarearank', 'role_gettargetteam', 'arena_getbattlerecord'}


def forbidden_client(_):
    raise AssertionError('arena must use its dedicated client factory')


class Hub:
    client = staticmethod(forbidden_client)

    @staticmethod
    def provider(credentials):
        return credentials['sessionProvider']

    @staticmethod
    def role_params(_):
        return {'scene': ''}

    async def refresh(self, credentials):
        return dict(credentials)


class Scenario:
    """Native-shaped responses; writes verify the real durable intent."""
    def __init__(self, store, account, *, uncertain=False, omit_expire_items=False):
        self.store, self.account = store, account
        self.uncertain = uncertain
        self.omit_expire_items = omit_expire_items
        self.calls, self.progress = [], []
        self.rank, self.tickets, self.sparrings = 100, 11, 0

    def count(self, command):
        return sum(name == command for name, _ in self.calls)

    def writes(self):
        return [(name, params) for name, params in self.calls if name not in READS]

    async def request(self, command, params):
        self.calls.append((command, deepcopy(params)))
        view = self.store.setting('arenaRun:' + self.account)
        if view:
            self.progress.append(view)
        if command == 'role_getroleinfo':
            role = {'roleId': 42, 'serverId': 1, 'name': '离线竞技场',
                'items': {'1007': {'itemId': 1007, 'quantity': self.tickets, 'ext': {}}}}
            if not self.omit_expire_items:
                role['expireItems'] = {}
            return {'role': role}
        if command == 'arena_getarearank':
            return {'myRank': {'roleId': 42, 'serverId': 1, 'rank': self.rank, 'score': 100}}
        if command == 'role_gettargetteam':
            return {'teamInfo': battle_team(int(params['targetId'])), 'serverId': 1, 'cCMonsterId': 0}
        if command == 'arena_getbattlerecord':
            return {'list': []}
        attempt = self.store.setting('arenaAttempt:' + self.account)
        assert attempt and attempt['status'] == 'in_flight', 'intent must commit before write'
        if command == 'arena_startarea':
            return {'areaArena': {'roleId': 42, 'phaseInfo': {'261019': {'phase': '261019'}}},
                    'isNewPhase': False}
        if command == 'arena_getareatarget':
            return {'roleList': [{'roleId': 43, 'info': {'name': '离线对手', 'power': 100}, 'score': 100}]}
        if command == 'fight_startpvp':
            self.sparrings += 1
            won = self.sparrings <= 6
        elif command == 'fight_startareaarena':
            if self.uncertain:
                raise GameError('uncertain')
            self.rank, self.tickets, won = 5, self.tickets - 1, True
        else:
            raise AssertionError('unexpected arena command: ' + command)
        return {'battleData': {'leftTeam': battle_team(42), 'rightTeam': battle_team(43),
                               'result': {'isWin': won, 'isTimeout': 0}}}


class Factory:
    def __init__(self):
        self.scenario = None
        self.clients = []
        self.entered = self.closed = 0

    def __call__(self, credentials):
        factory, scenario = self, self.scenario

        class Client:
            server_time_ms = beijing_ms(12)

            async def __aenter__(self):
                factory.entered += 1
                return self

            async def __aexit__(self, *_):
                factory.closed += 1

            async def request(self, command, params):
                return await scenario.request(command, params)

        client = Client()
        self.clients.append((credentials['sessionProvider'], client))
        return client


class ArenaQueueTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(self.temp.name)
        self.factory = Factory()
        self.runner = self.make_runner()
        self.runtime_patch = patch.object(arena_task, 'resolve_arena_runtime',
                                          AsyncMock(return_value=RUNTIME))
        self.pacing_patch = patch.object(arena_task, 'wait_interval', AsyncMock())
        self.runtime_patch.start()
        self.pacing_patch.start()

    async def asyncTearDown(self):
        await self.runner.close()
        self.pacing_patch.stop()
        self.runtime_patch.stop()
        self.store.db.close()
        self.temp.cleanup()

    def make_runner(self):
        return Runner(self.store, client_factory=forbidden_client,
                      session_hub=Hub(), arena_factory=self.factory)

    def account(self, provider='cs'):
        credentials = {'url': 'wss://arena.example.invalid/agent', 'roleToken': 'OFFLINE-ONLY',
                       'version': '2.50.3-native', 'sessionProvider': provider, 'serverId': 1}
        return self.store.save_verified_account(
            '离线竞技场', GAMES[provider], 'tests', credentials,
            {'roleId': '42', 'serverId': 1, 'sessionProvider': provider})

    async def run_arena(self, account):
        job = self.runner.create('arena_run', [account], OPTIONS)
        await asyncio.wait_for(asyncio.shield(self.runner.tasks[job]), 3)
        item = self.store.rows('SELECT * FROM items WHERE job_id=?', (job,))[0]
        return job, item

    async def reopen(self):
        await self.runner.close()
        self.store.db.close()
        self.store = Store(self.temp.name)
        self.factory.scenario.store = self.store
        self.runner = self.make_runner()

    async def test_cs_and_wushuang_use_dedicated_factory_and_persist_progress(self):
        for provider in ('cs', 'wushuang'):
            with self.subTest(provider=provider):
                account = self.account(provider)
                scenario = self.factory.scenario = Scenario(self.store, account)
                job, item = await self.run_arena(account)
                view = self.store.setting('arenaRun:' + account)
                self.assertEqual(item['state'], 'done')
                self.assertEqual(view['state'], 'done')
                self.assertEqual(view['currentRank'], 5)
                self.assertEqual(view['sparring']['trials'], 10)
                self.assertEqual(view['battles'], 1)
                self.assertEqual(view['provider'], provider)
                self.assertEqual(self.factory.clients[-1][0], provider)
                self.assertEqual(scenario.count('fight_startpvp'), 10)
                self.assertEqual(scenario.count('fight_startareaarena'), 1)
                self.assertTrue(any(row['phase'] == 'sparring' for row in scenario.progress))
                self.assertTrue(any(row['phase'] == 'fighting' for row in scenario.progress))
                self.assertEqual(self.store.setting('arenaAttempt:' + account)['status'], 'confirmed')
                self.assertEqual(self.store.rows('SELECT state FROM jobs WHERE id=?', (job,))[0]['state'], 'done')
        self.assertEqual(len(self.factory.clients), 2)
        self.assertEqual(self.factory.entered, self.factory.closed)

    async def test_missing_expiring_map_uses_verified_regular_stock_through_real_queue(self):
        for provider in ('cs', 'wushuang'):
            with self.subTest(provider=provider):
                account = self.account(provider)
                scenario = self.factory.scenario = Scenario(self.store, account, omit_expire_items=True)
                job, item = await self.run_arena(account)
                view = self.store.setting('arenaRun:' + account)
                self.assertEqual(item['state'], 'done')
                self.assertEqual(view['stopReason'], 'arena_target_reached')
                self.assertEqual(view['ticketsRemaining'], 10)
                self.assertIs(view['ticketsExact'], False)
                self.assertEqual(scenario.count('fight_startpvp'), 10)
                self.assertEqual(scenario.count('fight_startareaarena'), 1)

    async def test_unsupported_providers_are_rejected_before_job_or_client_creation(self):
        for provider in ('dream', 'dianfeng'):
            account = self.account(provider)
            with self.subTest(provider=provider), self.assertRaisesRegex(ValueError, '尚未开放'):
                self.runner.create('arena_run', [account], OPTIONS)
        self.assertEqual(self.store.rows('SELECT * FROM jobs'), [])
        self.assertEqual(self.store.rows('SELECT * FROM items'), [])
        self.assertEqual(self.factory.clients, [])

    async def test_invalid_options_are_rejected_before_queue_creation(self):
        account = self.account()
        invalid = (None, {}, [], False, {'targetRank': True}, {'targetRank': 0},
                   {'targetRank': 1.0}, {'targetRank': 10, 'ticketBudget': 1},
                   {'targetRank': 10, 'command': 'fight_startareaarena'},
                   {'targetRank': 10, 'maxBattles': 0},
                   {'targetRank': 10, 'maxCandidates': 101})
        for options in invalid:
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.runner.create('arena_run', [account], options)
        self.assertEqual(self.store.rows('SELECT * FROM jobs'), [])
        self.assertEqual(self.runner.tasks, {})
        self.assertEqual(self.factory.clients, [])

    async def test_unresolved_action_survives_store_reopen_and_is_not_replayed(self):
        account = self.account()
        scenario = self.factory.scenario = Scenario(self.store, account, uncertain=True)
        _, item = await self.run_arena(account)
        self.assertEqual(item['state'], 'uncertain')
        attempt = self.store.setting('arenaAttempt:' + account)
        self.assertEqual(attempt['status'], 'uncertain')
        self.assertEqual(scenario.count('fight_startpvp'), 10)
        writes_before = scenario.writes()
        await self.reopen()
        self.assertEqual(self.store.setting('arenaAttempt:' + account), attempt)
        _, item = await self.run_arena(account)
        self.assertEqual(item['state'], 'uncertain')
        self.assertEqual(scenario.writes(), writes_before)
        self.assertEqual(self.store.setting('arenaAttempt:' + account), attempt)
        self.assertEqual(self.store.setting('arenaRun:' + account)['stopReason'], 'arena_unresolved')

    async def test_runner_startup_recovers_inflight_operation_without_dispatch(self):
        account = self.account()
        scenario = self.factory.scenario = Scenario(self.store, account, uncertain=True)
        await self.run_arena(account)
        # Model a process exit after commit and before recording a receipt.
        attempt = self.store.setting('arenaAttempt:' + account)
        self.store.set_setting('arenaAttempt:' + account, {**attempt, 'status': 'in_flight'})
        writes_before = scenario.writes()
        connections_before = len(self.factory.clients)
        await self.reopen()
        self.assertEqual(len(self.factory.clients), connections_before)
        recovered = self.store.setting('arenaAttempt:' + account)
        self.assertEqual(recovered['status'], 'interrupted')
        self.assertEqual(self.store.setting('arenaRun:' + account)['state'], 'uncertain')
        await self.run_arena(account)
        self.assertEqual(scenario.writes(), writes_before)
        self.assertEqual(self.store.setting('arenaAttempt:' + account), recovered)


if __name__ == '__main__':
    unittest.main()
