"""Dedicated arena command validation, without opening any game connection."""
from collections import UserDict
from copy import deepcopy
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from arena_client import ArenaClient, arena_client
from game_client import GameError


class ArenaClientTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.credentials = {'sessionProvider': 'cs', 'roleParams': {
            'platform': 'hortor', 'platformExt': 'mix', 'inviteUid': 0,
            'clientVersion': 'fixture-native', 'scene': ''}}

    async def assert_rejected_before_transport(self, command, params, *, kind='unsupported_parameters'):
        with patch('arena_client.GameClient.request', new=AsyncMock()) as transport:
            with self.assertRaises(GameError) as caught:
                await ArenaClient(self.credentials).request(command, params)
            self.assertEqual(caught.exception.kind, kind)
            transport.assert_not_awaited()

    async def test_exact_supported_shapes_reach_base_transport_for_both_providers(self):
        commands = (
            ('role_getroleinfo', self.credentials['roleParams']),
            ('arena_getarearank', {'rankType': 2, 'minRank': 0, 'maxRank': 0}),
            ('arena_getbattlerecord', {}), ('team_getallteam', {}), ('arena_startarea', {}),
            ('arena_getareatarget', {'refresh': False}),
            ('role_gettargetteam', {'targetId': 42, 'teamType': 1, 'cCMonsterId': 0}),
            ('fight_startpvp', {'targetId': 42, 'battleVersion': 0}),
            ('fight_startareaarena', {'targetId': 2 ** 64 - 1, 'battleVersion': 2 ** 31 - 1}),
        )
        for provider in ('cs', 'wushuang'):
            self.credentials['sessionProvider'] = provider
            with patch('arena_client.GameClient.request', new=AsyncMock(return_value={'ok': True})) as transport:
                client = arena_client(self.credentials)
                for command, params in commands:
                    before = deepcopy(params)
                    self.assertEqual(await client.request(command, params), {'ok': True})
                    self.assertEqual(params, before)
                    self.assertEqual(transport.await_args.args, (client, command, params))
                    self.assertIsNot(transport.await_args.args[2], params)
                self.assertEqual(transport.await_count, len(commands))

    async def test_role_read_requires_exact_bound_parameter_values_keys_and_types(self):
        expected = self.credentials['roleParams']
        for params in (None, {}, dict(expected, inviteUid=False), dict(expected, inviteUid=0.0),
                       dict(expected, scene='other'), dict(expected, extra=1),
                       {key: value for key, value in expected.items() if key != 'scene'},
                       UserDict(expected)):
            with self.subTest(params=params):
                await self.assert_rejected_before_transport('role_getroleinfo', params)
        self.credentials['roleParams'] = None
        await self.assert_rejected_before_transport('role_getroleinfo', {})

    async def test_nested_role_values_preserve_exact_types(self):
        self.credentials['roleParams'] = {'nested': {'flags': [0, False]}}
        await self.assert_rejected_before_transport(
            'role_getroleinfo', {'nested': {'flags': [False, 0]}})

    async def test_rank_read_rejects_every_extra_or_type_coercion(self):
        for params in ({}, {'rankType': 1, 'minRank': 0, 'maxRank': 0},
                       {'rankType': 2, 'minRank': False, 'maxRank': 0},
                       {'rankType': 2, 'minRank': 0, 'maxRank': 0.0},
                       {'rankType': 2, 'minRank': 0, 'maxRank': 0, 'number': 10}):
            with self.subTest(params=params):
                await self.assert_rejected_before_transport('arena_getarearank', params)

    async def test_only_refresh_false_is_allowed(self):
        for params in (None, {}, {'refresh': True}, {'refresh': 0}, {'refresh': 'false'},
                       {'refresh': False, 'free': True}):
            with self.subTest(params=params):
                await self.assert_rejected_before_transport('arena_getareatarget', params)

    async def test_fights_need_real_uint64_target_and_bounded_int_version(self):
        for command in ('fight_startpvp', 'fight_startareaarena'):
            for target in (True, False, 0, -1, 2 ** 64, '42', 42.0, None):
                with self.subTest(command=command, target=target):
                    await self.assert_rejected_before_transport(
                        command, {'targetId': target, 'battleVersion': 1})
            for version in (True, False, -1, 2 ** 31, '1', 1.0, None):
                with self.subTest(command=command, version=version):
                    await self.assert_rejected_before_transport(
                        command, {'targetId': 42, 'battleVersion': version})
            for params in (None, {}, {'targetId': 42}, {'battleVersion': 1},
                           {'targetId': 42, 'battleVersion': 1, 'buy': True}):
                with self.subTest(command=command, params=params):
                    await self.assert_rejected_before_transport(command, params)

    async def test_empty_commands_require_explicit_empty_plain_dict(self):
        for command in ('arena_getbattlerecord', 'team_getallteam', 'arena_startarea'):
            for params in (None, [], False, 0, UserDict(), {'buy': 1}):
                with self.subTest(command=command, params=params):
                    await self.assert_rejected_before_transport(command, params)

    async def test_target_team_read_only_allows_arena_type_and_explicit_native_shape(self):
        valid = {'targetId': 42, 'teamType': 1, 'cCMonsterId': 0}
        for params in (None, {}, dict(valid, targetId=True), dict(valid, targetId=2 ** 64),
                       dict(valid, targetId='42'), dict(valid, teamType=True),
                       dict(valid, teamType=2), dict(valid, cCMonsterId=False),
                       dict(valid, cCMonsterId=1), dict(valid, refresh=True)):
            with self.subTest(params=params):
                await self.assert_rejected_before_transport('role_gettargetteam', params)

    async def test_unrelated_commands_and_bad_command_types_never_reach_transport(self):
        for command in ('arena_apply', 'arena_signup', 'arena_buyticket', 'team_setteam',
                        'tower_getinfo', 'fight_starttower', 'store_buy', 'item_use',
                        'role_getroleinfo ', '', None, [], 1):
            with self.subTest(command=command):
                await self.assert_rejected_before_transport(command, {}, kind='unsupported')

    def test_factory_and_direct_construction_reject_non_cs_ws_providers(self):
        for provider in ('dream', 'dianfeng', 'unknown', '', None, True, []):
            credentials = dict(self.credentials, sessionProvider=provider)
            for factory in (ArenaClient, arena_client):
                with self.subTest(provider=provider, factory=factory), self.assertRaises(GameError) as caught:
                    factory(credentials)
                self.assertEqual(caught.exception.kind, 'unsupported')
        with self.assertRaises(GameError):
            arena_client({'roleParams': {}})

    async def test_changed_provider_is_rechecked_before_each_request(self):
        client = arena_client(self.credentials)
        self.credentials['sessionProvider'] = 'dream'
        with patch('arena_client.GameClient.request', new=AsyncMock()) as transport:
            with self.assertRaises(GameError) as caught:
                await client.request('arena_startarea', {})
            self.assertEqual(caught.exception.kind, 'unsupported')
            transport.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
