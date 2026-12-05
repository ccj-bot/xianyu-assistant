"""Offline native-wire limits for independent item use on three providers."""
from collections import UserDict
from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from dream_session import DreamClient
from game_client import GameClient, GameError
from item_use_client import (COMMANDS, DreamItemUseClient, ItemUseClient, item_use_client)
from protocol import decode, wire_decode
from session_hub import SessionHub


PROVIDERS = ('cs', 'wushuang', 'dream')


def credentials(provider='cs'):
    return SessionHub()._client_credentials({
        'sessionProvider': provider, 'url': 'wss://items.example.invalid/agent',
        'roleToken': 'OFFLINE-ITEM-USE-FIXTURE', 'serverId': 1,
        'clientVersion': '202607141130' if provider == 'dream' else 'fixture-v1'})


class OfflineSocket:
    closed = False

    def __init__(self, client):
        self.client = client
        self.frames = []
        self.envelopes = []

    async def send_bytes(self, raw):
        envelope = wire_decode(raw)
        self.frames.append(raw)
        self.envelopes.append(envelope)
        self.client.pending[envelope['seq']].set_result({'code': 0, 'body': {'offlineReceipt': True}})


class ItemUseTransportTest(unittest.IsolatedAsyncioTestCase):
    async def test_provider_classes_and_exact_command_whitelist(self):
        self.assertEqual(COMMANDS, {'role_getroleinfo', 'hero_recruit', 'item_openbox'})
        for provider in PROVIDERS:
            client = item_use_client(credentials(provider))
            self.assertIs(type(client), DreamItemUseClient if provider == 'dream' else ItemUseClient)
            self.assertEqual(client.allowed_commands, COMMANDS)
            if provider == 'dream':
                self.assertIsInstance(client, DreamClient)

    async def test_actual_wire_packets_keep_provider_framing_and_exact_bodies(self):
        for provider in PROVIDERS:
            client = item_use_client(credentials(provider))
            socket = OfflineSocket(client)
            client.ws = socket
            client.tasks = [SimpleNamespace(done=lambda: False)]
            calls = [('role_getroleinfo', client.credentials['roleParams'])]
            calls += [('hero_recruit', {'recruitNumber': number, 'recruitType': 1, 'byClub': False})
                      for number in (1, 10)]
            calls += [('item_openbox', {'itemId': box, 'number': number})
                      for box in range(2001, 2005) for number in range(1, 11)]
            for command, params in calls:
                self.assertEqual(await client.request(command, params), {'offlineReceipt': True})
                envelope = socket.envelopes[-1]
                self.assertEqual(envelope['cmd'], command)
                self.assertEqual(decode(envelope['body']), params)
                self.assertTrue(socket.frames[-1].startswith(b'pl' if provider == 'wushuang' else b'px'))
                self.assertEqual('sign' in envelope, provider == 'dream')
            self.assertEqual(client.pending, {})

    async def test_unsupported_providers_do_not_fall_back(self):
        for provider in ('unknown', True, [], {}):
            with self.assertRaises(GameError):
                item_use_client({'sessionProvider': provider})

    async def test_exact_role_read_parameters_only(self):
        with patch.object(GameClient, 'request', autospec=True, return_value={}) as wire:
            for provider in PROVIDERS:
                client = item_use_client(credentials(provider))
                expected = client.credentials['roleParams']
                await client.request('role_getroleinfo')
                wire.assert_awaited_with(client, 'role_getroleinfo', expected)
                wire.reset_mock()
                invalid = (False, [], UserDict(expected), {},
                           {**expected, 'inviteUid': True}, {**expected, 'createRole': True},
                           {**expected, 'platform': 'other'}, {**expected, 'extra': 1})
                for params in invalid:
                    with self.assertRaises(GameError):
                        await client.request('role_getroleinfo', params)
                wire.assert_not_awaited()

    async def test_buy_free_club_other_type_and_arbitrary_commands_are_rejected(self):
        invalid = [('shop_buy', {}), ('item_consume', {'itemId': 6001, 'count': 1}),
                   ('item_openpack', {}), ('activity_get', {}),
                   ('system_getdatabundlever', {'isAudit': False})]
        base = {'recruitNumber': 10, 'recruitType': 1, 'byClub': False}
        invalid += [('hero_recruit', {**base, field: value})
                    for field, values in (('recruitNumber', (True, False, 0, 2, 11, '10', 10.0)),
                                          ('recruitType', (True, 0, 2, '1', 1.0)),
                                          ('byClub', (True, 0, None, 'false')))
                    for value in values]
        invalid += [('hero_recruit', value) for value in (None, {}, UserDict(base), {**base, 'buy': True})]
        with patch.object(GameClient, 'request', new=AsyncMock()) as wire:
            for provider in PROVIDERS:
                client = item_use_client(credentials(provider))
                for command, params in invalid:
                    with self.assertRaises(GameError):
                        await client.request(command, params)
            wire.assert_not_awaited()

    async def test_box_id_type_and_ten_item_limit_are_strict(self):
        base = {'itemId': 2001, 'number': 1}
        invalid = (None, {}, UserDict(base), {**base, 'buy': True}, {'itemId': 2001},
                   *({**base, 'itemId': value} for value in (True, 0, 2005, 6001, '2001', 2001.0)),
                   *({**base, 'number': value} for value in (True, False, 0, -1, 11, '1', 1.0)))
        with patch.object(GameClient, 'request', new=AsyncMock()) as wire:
            for provider in PROVIDERS:
                client = item_use_client(credentials(provider))
                for params in invalid:
                    with self.assertRaises(GameError):
                        await client.request('item_openbox', params)
            wire.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
