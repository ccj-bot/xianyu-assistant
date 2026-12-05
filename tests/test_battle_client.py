import asyncio
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from battle_client import BattleReadClient, battle_client
from game_client import GameError


class BattleClientTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.credentials = {'sessionProvider': 'cs', 'roleParams': {
            'platform': 'hortor', 'platformExt': 'mix', 'inviteUid': 0,
            'clientVersion': '2.50.3-native', 'scene': ''}}

    async def test_read_commands_require_exact_parameter_shapes(self):
        with patch('battle_client.GameClient.request', new=AsyncMock(return_value={'ok': True})) as request:
            client = BattleReadClient(self.credentials)
            for command, params in (
                ('role_getroleinfo', self.credentials['roleParams']),
                ('tower_getinfo', {}), ('arena_getbattlerecord', {}),
                ('arena_getarearank', {'rankType': 2, 'minRank': 0, 'maxRank': 0}),
                ('team_getallteam', {})):
                self.assertEqual(await client.request(command, params), {'ok': True})
            self.assertEqual(request.await_count, 5)

        client = BattleReadClient(self.credentials)
        for command, params in (
            ('arena_getarearank', {}), ('arena_getarearank', {'rankType': 1, 'minRank': 0, 'maxRank': 0}),
            ('tower_getinfo', {'buy': 1}), ('arena_startarea', {})):
            with self.subTest(command=command, params=params), self.assertRaises(GameError) as caught:
                await client.request(command, params)
            self.assertIn(caught.exception.kind, ('unsupported', 'unsupported_parameters'))

    def test_only_cs_and_wushuang_get_a_battle_client(self):
        for provider in ('dream', 'dianfeng', 'unknown'):
            with self.subTest(provider=provider), self.assertRaises(GameError) as caught:
                battle_client({'sessionProvider': provider})
            self.assertEqual(caught.exception.kind, 'unsupported')


if __name__ == '__main__':
    unittest.main()
