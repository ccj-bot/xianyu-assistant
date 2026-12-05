import asyncio
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from game_client import GameError
from jobs import Runner
from storage import Store


ROLE = {'role': {'roleId': 42, 'name': '测试角色', 'battleTeam': {'1': 101},
    'tower': {'id': 8, 'energy': 7, 'energyRecoveryTime': 1234, 'reward': {}},
    'statistics': {}, 'statisticsTime': {}}}


class Hub:
    @staticmethod
    def client(credentials): raise AssertionError('normal client must not be used')
    @staticmethod
    def provider(credentials): return credentials.get('sessionProvider', 'cs')
    @staticmethod
    def role_params(_): return {'scene': ''}
    async def refresh(self, credentials): return dict(credentials)


class Client:
    def __init__(self, credentials): self.credentials = credentials; self.commands = []
    async def __aenter__(self): return self
    async def __aexit__(self, *_): pass
    async def request(self, command, params):
        self.commands.append((command, params))
        return ROLE if command == 'role_getroleinfo' else {'ok': True}


class Factory:
    def __init__(self): self.clients = []
    def __call__(self, credentials):
        client = Client(credentials); self.clients.append(client); return client


class BattleQueueTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(self.temp.name)
        self.factory = Factory()
        self.runner = Runner(self.store, session_hub=Hub(), battle_factory=self.factory,
                             daily_factory=self.factory, rewards_factory=self.factory,
                             assets_factory=self.factory, weekly_factory=self.factory,
                             redeem_factory=self.factory, round_rewards_factory=self.factory,
                             items_factory=self.factory)

    async def asyncTearDown(self):
        await self.runner.close()
        self.store.db.close(); self.temp.cleanup()

    def account(self, provider='cs'):
        game = {'cs': '创世', 'wushuang': '无双', 'dream': '梦想', 'dianfeng': '巅峰'}[provider]
        credentials = {'url': 'ws://offline.invalid/agent', 'roleToken': 'fixture',
                       'sessionProvider': provider, 'roleParams': {'scene': ''}}
        account = self.store.save_account('battle', game, 'test', credentials, 'fixture:' + provider)
        self.store.mark_account(account, 'verified', {'roleId': '42', 'name': '测试角色'})
        return account

    async def test_runner_reads_only_and_rejects_unsupported_or_options(self):
        account = self.account()
        job = self.runner.create('battle_read', [account])
        await asyncio.wait_for(asyncio.shield(self.runner.tasks[job]), 3)
        client = self.factory.clients[0]
        self.assertEqual([command for command, _ in client.commands], [
            'role_getroleinfo', 'tower_getinfo', 'arena_getbattlerecord',
            'arena_getarearank', 'team_getallteam', 'role_getroleinfo'])
        self.assertEqual(self.store.setting('battle:' + account)['tower']['stageId'], 8)
        self.assertFalse(any('start' in command or 'buy' in command or 'claim' in command
                             for command, _ in client.commands))
        with self.assertRaisesRegex(ValueError, '不接受额外选项'):
            self.runner.create('battle_read', [account], {'execute': True})
        for invalid in ([], False, '', 0):
            with self.subTest(options=invalid), self.assertRaises(ValueError):
                self.runner.create('battle_read', [account], invalid)

    async def test_dream_and_dianfeng_are_blocked_by_task_registration(self):
        for provider in ('dream', 'dianfeng'):
            account = self.account(provider)
            with self.subTest(provider=provider), self.assertRaisesRegex(ValueError, '尚未开放'):
                self.runner.create('battle_read', [account])


if __name__ == '__main__':
    unittest.main()
