"""Workflow integration boundaries for the read-only checklist steps."""
import asyncio
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import workflow_runner
from daily_workflow import load_runs, save_policies
from jobs import Runner
from storage import Store


class Hub:
    @staticmethod
    def provider(credentials):
        return credentials['sessionProvider']

    @staticmethod
    def role_params(_credentials):
        return {'scene': ''}

    async def refresh(self, credentials):
        return dict(credentials)


class ReadClient:
    server_time_ms = 1792806123000

    def __init__(self, credentials, name):
        self.credentials = credentials
        self.name = name
        self.commands = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def request(self, command, params):
        self.commands.append(command)
        if command != 'role_getroleinfo':
            return {'ok': True}
        return {'role': {'roleId': 42, 'serverId': 1, 'items': {}, 'expireItems': {},
                         'heroes': {}, 'artifactBooks': {}, 'artifactBook': {}, 'pearlMap': {},
                         'battleTeam': {}, 'statistics': {}, 'statisticsTime': {},
                         'tower': {'id': 8, 'energy': 7, 'energyRecoveryTime': 1234,
                                   'reward': {}}}}


class ReadFactory:
    def __init__(self, name):
        self.name = name
        self.clients = []

    def __call__(self, credentials):
        client = ReadClient(credentials, self.name)
        self.clients.append(client)
        return client


class WorkflowReadTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(self.temp.name)
        self.factories = {name: ReadFactory(name) for name in ('assets', 'items', 'battle')}
        self.runner = Runner(self.store, session_hub=Hub(),
                             client_factory=self.factories['assets'],
                             assets_factory=self.factories['assets'],
                             items_factory=self.factories['items'],
                             battle_factory=self.factories['battle'],
                             daily_factory=ReadFactory('daily'),
                             rewards_factory=ReadFactory('rewards'),
                             weekly_factory=ReadFactory('weekly'),
                             redeem_factory=ReadFactory('redeem'),
                             round_rewards_factory=ReadFactory('round'))
        self.credentials = {'sessionProvider': 'cs', 'serverId': 1,
                            'url': 'ws://workflow-read.invalid/agent', 'roleToken': 'fixture'}
        self.account = self.store.save_verified_account(
            'cs-read', '创世', 'test', self.credentials,
            {'roleId': '42', 'serverId': 1, 'sessionProvider': 'cs'})

    async def asyncTearDown(self):
        await self.runner.close()
        self.store.db.close()
        self.temp.cleanup()

    def policy(self, steps):
        return {'steps': steps}

    async def run_steps(self, steps):
        save_policies(self.store, [self.account], self.policy(steps))
        job = self.runner.create('daily_workflow', [self.account])
        await asyncio.wait_for(asyncio.shield(self.runner.tasks[job]), 5)
        return load_runs(self.store, self.account)[-1]

    async def test_each_read_step_uses_its_dedicated_factory_and_persists(self):
        calls = []

        async def complete_assets(runner, job, account, client, *_args):
            calls.append(client.name)
            runner.item(job, account, 'done', '装备与背包', '读取完成')

        async def complete_items(runner, job, account, client, *_args, **_kwargs):
            calls.append(client.name)
            runner.item(job, account, 'done', '道具库存', '读取完成')

        async def complete_battle(runner, job, account, client, *_args):
            calls.append(client.name)
            runner.item(job, account, 'done', '竞技场与爬塔状态', '读取完成')

        with patch.object(workflow_runner, 'read_assets', complete_assets), \
             patch.object(workflow_runner, 'run_items', complete_items), \
             patch.object(workflow_runner, 'run_battle_read', complete_battle):
            result = await self.run_steps(['assets_read', 'items_read', 'battle_read'])
        self.assertEqual(result['state'], 'done')
        self.assertEqual(calls, ['assets', 'items', 'battle'])
        self.assertEqual([step['status'] for step in result['steps']], ['done'] * 3)

    async def test_read_failure_stops_before_following_consumption_step(self):
        async def uncertain_assets(runner, job, account, *_args):
            runner.item(job, account, 'uncertain', '装备与背包', '读取结果待核实')

        with patch.object(workflow_runner, 'read_assets', uncertain_assets):
            result = await self.run_steps(['assets_read', 'daily_rewards'])
        self.assertEqual(result['state'], 'uncertain')
        self.assertEqual([step['status'] for step in result['steps']], ['uncertain', 'pending'])
        self.assertFalse(self.runner.rewards_factory.clients)

    async def test_real_read_helpers_publish_views_and_send_only_read_commands(self):
        result = await self.run_steps(['assets_read', 'items_read', 'battle_read'])
        self.assertEqual(result['state'], 'done')
        self.assertEqual(self.store.setting('assets:' + self.account)['provider'], 'cs')
        self.assertEqual(self.store.setting('itemUse:' + self.account)['status'], 'read')
        self.assertEqual(self.store.setting('battle:' + self.account)['tower']['stageId'], 8)
        self.assertEqual(self.factories['assets'].clients[0].commands,
                         ['role_getroleinfo', 'role_getroleinfo'])
        self.assertEqual(self.factories['items'].clients[0].commands,
                         ['role_getroleinfo', 'role_getroleinfo'])
        self.assertEqual(self.factories['battle'].clients[0].commands,
                         ['role_getroleinfo', 'tower_getinfo', 'arena_getbattlerecord',
                          'arena_getarearank', 'team_getallteam', 'role_getroleinfo'])

    async def test_stop_inside_read_step_persists_stop_and_blocks_consumption(self):
        async def stop_assets(runner, job, account, *_args):
            runner.control(job, 'stop')
            await runner.workflow_checkpoint(job, account)

        with patch.object(workflow_runner, 'read_assets', stop_assets):
            result = await self.run_steps(['assets_read', 'daily_rewards'])
        self.assertEqual(result['state'], 'stopped')
        self.assertEqual([step['status'] for step in result['steps']], ['stopped', 'pending'])
        self.assertFalse(self.runner.rewards_factory.clients)

    def test_mixed_cs_dream_battle_policy_is_rejected_atomically(self):
        dream_credentials = dict(self.credentials, sessionProvider='dream')
        dream = self.store.save_verified_account(
            'dream-read', '梦想', 'test', dream_credentials,
            {'roleId': '52', 'serverId': 1, 'sessionProvider': 'dream'})
        with self.assertRaisesRegex(ValueError, '尚未开放此清单步骤'):
            save_policies(self.store, [self.account, dream], self.policy(['battle_read']))
        self.assertIsNone(self.store.setting('dailyWorkflow:' + self.account))
        self.assertIsNone(self.store.setting('dailyWorkflow:' + dream))
        saved = save_policies(self.store, [dream], self.policy(['assets_read', 'items_read']))
        self.assertEqual(saved[0]['policy']['steps'], ['assets_read', 'items_read'])


if __name__ == '__main__':
    unittest.main()
