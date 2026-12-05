import asyncio
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from battle_task import run_battle_read
from game_client import GameError
from task_control import WorkflowStopRequested


class FakeStore:
    def __init__(self): self.values = {}; self.items = []
    def set_setting(self, key, value): self.values[key] = value
    def log(self, *args): pass


class FakeRunner:
    def __init__(self):
        self.store = FakeStore()
        self.control_versions = {}
        self.hub = type('Hub', (), {'provider': lambda _self, credentials: credentials['sessionProvider']})()
    async def checkpoint(self, *_): pass
    def item(self, *args, **kwargs): self.store.items.append(args)


class FakeClient:
    credentials = {'sessionProvider': 'cs'}
    def __init__(self):
        self.commands = []
    async def request(self, command, params):
        self.commands.append((command, params))
        if command == 'role_getroleinfo':
            return {'role': {'roleId': 42, 'battleTeam': {'1': 101},
                'tower': {'id': 8, 'energy': 7, 'energyRecoveryTime': 1234, 'reward': {}},
                'statistics': {}, 'statisticsTime': {}}}
        return {'ok': True}


class BattleTaskTest(unittest.IsolatedAsyncioTestCase):
    async def read(self, runner, client):
        return await run_battle_read(runner, 'job', 'account', client,
                                     client.credentials, {'scene': ''}, {'roleId': '42'})

    async def test_read_task_reuses_role_probe_and_never_sends_write(self):
        runner, client = FakeRunner(), FakeClient()
        await client.request('role_getroleinfo', {'scene': ''})
        result = await run_battle_read(runner, 'job', 'account', client, client.credentials, {'scene': ''}, {'roleId': '42'})
        self.assertEqual([command for command, _ in client.commands], [
            'role_getroleinfo', 'tower_getinfo', 'arena_getbattlerecord',
            'arena_getarearank', 'team_getallteam', 'role_getroleinfo'])
        self.assertEqual(result['tower']['stageId'], 8)
        self.assertEqual(runner.store.values['battle:account']['provider'], 'cs')
        self.assertFalse(any(any(word in command for word in ('start', 'buy', 'match', 'claim'))
                             for command, _ in client.commands))

    async def test_changed_controls_discard_observation_and_read_fresh_state(self):
        runner, client = FakeRunner(), FakeClient()
        request = client.request
        reads = 0

        async def change_once(command, params):
            nonlocal reads
            body = await request(command, params)
            if command == 'role_getroleinfo':
                reads += 1
                if reads == 1:
                    runner.control_versions['job'] = 1
                body['role']['tower']['id'] = 8 + reads
            else:
                # This must never be persisted even under an innocuous key.
                body['privateNote'] = 'PRIVATE-FIXTURE'
            return body

        client.request = change_once
        result = await self.read(runner, client)
        self.assertEqual(reads, 2)
        self.assertEqual(result['tower']['stageId'], 10)
        self.assertNotIn('PRIVATE-FIXTURE', str(runner.store.values))

    async def test_stop_after_response_does_not_publish(self):
        runner, client = FakeRunner(), FakeClient()
        request = client.request
        stopped = False

        async def stop_request(command, params):
            nonlocal stopped
            body = await request(command, params)
            stopped = True
            return body

        async def checkpoint(*_):
            if stopped:
                raise WorkflowStopRequested()

        client.request = stop_request
        runner.checkpoint = checkpoint
        with self.assertRaises(WorkflowStopRequested):
            await self.read(runner, client)
        self.assertFalse(runner.store.values)

    async def test_changed_role_or_server_does_not_publish(self):
        for field, value in (('roleId', 99), ('serverId', 7)):
            runner, client = FakeRunner(), FakeClient()
            request = client.request

            async def replaced_role(command, params):
                body = await request(command, params)
                if command == 'role_getroleinfo':
                    body['role'][field] = value
                return body

            client.request = replaced_role
            with self.subTest(field=field), self.assertRaises(GameError) as caught:
                await self.read(runner, client)
            self.assertEqual(caught.exception.kind, 'role_shape')
            self.assertFalse(runner.store.values)

    async def test_audited_arena_fields_publish_without_raw_private_data(self):
        runner, client = FakeRunner(), FakeClient()
        request = client.request

        async def arena_request(command, params):
            body = await request(command, params)
            if command == 'role_getroleinfo':
                body['role']['serverId'] = 1
            if command == 'arena_getarearank':
                return {'myRank': {'roleId': 42, 'serverId': 1, 'rank': 8,
                                    'score': 12.9, 'secret': 'PRIVATE-FIXTURE'}}
            if command == 'arena_getbattlerecord':
                return {'list': [{'id': 7, 'roleId': 42, 'oppositeId': 99,
                    'isWin': False, 'isAttack': True, 'score': 5,
                    'oppositeName': '对手', 'result': 'PRIVATE-REPLAY'}]}
            if command == 'team_getallteam':
                return {'roleTeam': {'roleId': 42, 'powerInfo': {'1': 12345}}}
            return body

        client.request = arena_request
        value = await run_battle_read(runner, 'job', 'account', client,
            client.credentials, {'scene': ''}, {'roleId': '42', 'serverId': 1})
        self.assertEqual(value['arena']['rank']['score'], 12)
        self.assertEqual(value['arena']['history']['records'][0]['opponentRoleId'], '99')
        self.assertEqual(value['arena']['team']['power'], 12345)
        self.assertIsNone(value['arena']['freeRemaining'])
        self.assertNotIn('PRIVATE', str(runner.store.values))

    async def test_missing_or_rejected_arena_sections_stay_unknown(self):
        runner, client = FakeRunner(), FakeClient()
        request = client.request

        async def rejected_history(command, params):
            if command == 'arena_getbattlerecord':
                raise GameError('rejected', 123)
            return await request(command, params)

        client.request = rejected_history
        value = await self.read(runner, client)
        self.assertEqual(value['arena']['rank']['status'], 'unknown')
        self.assertEqual(value['arena']['history']['status'], 'unknown')
        self.assertNotIn('rank', value['arena']['rank'])
        self.assertNotIn('records', value['arena']['history'])

    async def test_revision_discards_arena_as_well_as_tower_observation(self):
        runner, client = FakeRunner(), FakeClient()
        request = client.request
        rank_reads = 0

        async def changed_rank(command, params):
            nonlocal rank_reads
            body = await request(command, params)
            if command == 'arena_getarearank':
                rank_reads += 1
                if rank_reads == 1:
                    runner.control_versions['job'] = 1
                return {'myRank': {'roleId': 42, 'serverId': 1, 'rank': rank_reads,
                                    'score': 12}}
            if command == 'role_getroleinfo':
                body['role']['serverId'] = 1
            return body

        client.request = changed_rank
        value = await run_battle_read(runner, 'job', 'account', client,
            client.credentials, {'scene': ''}, {'roleId': '42', 'serverId': 1})
        self.assertEqual(rank_reads, 2)
        self.assertEqual(value['arena']['rank']['rank'], 2)


if __name__ == '__main__':
    unittest.main()
