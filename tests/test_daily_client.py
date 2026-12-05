"""Exact Dream claim boundaries and actual local multi-provider wire checks."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from daily_client import DreamDailyClient, daily_client
from daily_plans import daily_plan
from dream_session import DreamClient
from game_client import GameClient, GameError
from protocol import decode, wire_decode, wire_encode
from session_hub import SessionHub


class DailySelectionTest(unittest.TestCase):
    def test_daily_selection_does_not_expand_the_ordinary_dream_client(self):
        hub = SessionHub()
        for provider in ('cs', 'wushuang', 'dream'):
            credentials = {'sessionProvider': provider, 'roleToken': 'local-fixture'}
            basic, claims = hub.client(credentials), hub.daily_client(credentials)
            self.assertIs(type(basic), DreamClient if provider == 'dream' else GameClient)
            self.assertIs(type(claims), DreamDailyClient if provider == 'dream' else GameClient)
            self.assertEqual(claims.credentials['encoding'], 'lx' if provider == 'wushuang' else 'x')
            self.assertIs(claims.credentials['signing'], provider == 'dream')
            if provider == 'dream':
                self.assertEqual(basic.allowed_commands, {'role_getroleinfo'})
                self.assertEqual(claims.allowed_commands, {
                    'role_getroleinfo', 'mail_claimallattachment',
                    'system_claimhangupreward', 'legion_signin',
                })
            self.assertNotIn('encoding', credentials)
        self.assertIs(type(daily_client({'roleToken': 'legacy'})), GameClient)
        for credentials in ({'sessionProvider': 'unknown'}, []):
            with self.assertRaises(GameError):
                daily_client(credentials)
            with self.assertRaises(GameError):
                hub.daily_client(credentials)

    def test_custom_factories_are_retained_on_both_probe_and_daily_paths(self):
        calls = []
        def factory(kind):
            def create(credentials):
                calls.append((kind, credentials))
                return kind, credentials
            return create
        hub = SessionHub(game_client_factory=factory('game'), dream_client_factory=factory('dream'))
        for provider in ('cs', 'wushuang', 'dream'):
            credentials = {'sessionProvider': provider, 'roleToken': 'local-fixture',
                           'encoding': 'lx' if provider == 'dream' else 'x', 'signing': False}
            for method in (hub.client, hub.daily_client):
                kind, result = method(credentials)
                self.assertEqual(kind, 'dream' if provider == 'dream' else 'game')
                self.assertEqual(result['sessionProvider'], provider)
                self.assertIs(result['signing'], provider == 'dream')
                self.assertEqual(result['encoding'], 'lx' if provider == 'wushuang' else 'x')
                self.assertIsNot(result, credentials)
        self.assertEqual([kind for kind, _ in calls], ['game'] * 4 + ['dream'] * 2)


class DreamParameterTest(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_claim_shapes_never_reach_the_transport(self):
        client = DreamDailyClient({'sessionProvider': 'dream'})
        bad_mail = [None, {}, [], {'category': False}, {'category': True},
                    {'category': 0.0}, {'category': '0'}, {'category': [0, 4]},
                    *({'category': value} for value in (-1, 1, 2, 3, 5, 99)),
                    {'category': 0, 'buy': True}, {'category': 4, 'count': 1}]
        with patch.object(GameClient, 'request', new_callable=AsyncMock) as transport:
            for params in bad_mail:
                with self.subTest(command='mail', params=params), self.assertRaises(GameError) as caught:
                    await client.request('mail_claimallattachment', params)
                self.assertEqual(caught.exception.kind, 'unsupported_parameters')
            for command in ('system_claimhangupreward', 'legion_signin'):
                for params in (None, [], False, {'buy': True}, {'count': 1}):
                    with self.subTest(command=command, params=params), self.assertRaises(GameError):
                        await client.request(command, params)
            for command in ('system_buyitem', 'system_buygold', 'war_speedup',
                            'mail_claimattachment', 'activity_claimreward', 'unknown'):
                with self.subTest(command=command), self.assertRaises(GameError) as caught:
                    await client.request(command, {})
                self.assertEqual(caught.exception.kind, 'unsupported')
            transport.assert_not_awaited()

    async def test_ordinary_dream_client_stays_read_only(self):
        with patch.object(GameClient, 'request', new_callable=AsyncMock) as transport:
            for command, _, params in daily_plan('dream'):
                with self.assertRaises(GameError) as caught:
                    await DreamClient({'sessionProvider': 'dream'}).request(command, params)
                self.assertEqual(caught.exception.kind, 'unsupported')
            transport.assert_not_awaited()

    async def test_dedicated_dream_role_query_keeps_original_parameter_check(self):
        hub = SessionHub()
        credentials = {'sessionProvider': 'dream', 'roleToken': 'local-fixture'}
        client = hub.daily_client(credentials)
        with patch.object(GameClient, 'request', new_callable=AsyncMock, return_value={}) as transport:
            expected = hub.role_params(credentials)
            await client.request('role_getroleinfo', expected)
            transport.assert_awaited_once_with('role_getroleinfo', expected)
            with self.assertRaises(GameError):
                await client.request('role_getroleinfo', {'platformExt': 'h5'})
            self.assertEqual(transport.await_count, 1)


class DailyWireTest(unittest.IsolatedAsyncioTestCase):
    async def test_claims_use_real_provider_wire_profiles_and_preserve_game_rejections(self):
        received = []
        async def game(request):
            connection = json.loads(request.query['p'])
            provider = connection['roleToken']
            encoding = 'lx' if provider == 'wushuang' else 'x'
            self.assertEqual(request.query['e'], encoding)
            self.assertEqual('version' in connection, provider != 'dream')
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            response_seq = 0
            async for message in ws:
                if message.type != aiohttp.WSMsgType.BINARY or len(message.data) <= 1:
                    continue
                packet = wire_decode(message.data)
                params = decode(packet['body'])
                if provider == 'dream':
                    material = (provider + '|' + packet['cmd'] + '|' + str(packet['seq']) + '|'
                                + str(packet['time']) + '|' + hashlib.md5(packet['body']).hexdigest()
                                + '|xianyu-ws-packet-sign-v1')
                    self.assertEqual(packet['sign'], hashlib.md5(material.encode()).hexdigest())
                else:
                    self.assertNotIn('sign', packet)
                received.append((provider, packet['cmd'], params))
                code = 1 if (provider == 'dream' and packet['cmd'] == 'mail_claimallattachment'
                             and params == {'category': 4}) else 0
                response_seq += 1
                await ws.send_bytes(wire_encode({'cmd': packet['cmd'] + 'resp',
                    'resp': packet['seq'], 'seq': response_seq, 'code': code,
                    'body': {'role': {'roleId': 42}}}, encoding))
            return ws

        app = web.Application()
        app.router.add_get('/agent', game)
        async with TestServer(app) as server:
            hub = SessionHub(game_client_factory=lambda c: GameClient(c, connector=aiohttp.TCPConnector()),
                dream_client_factory=lambda c: DreamDailyClient(c, connector=aiohttp.TCPConnector()))
            for provider in ('cs', 'wushuang', 'dream'):
                credentials = {'url': str(server.make_url('/agent')).replace('http:', 'ws:'),
                               'sessionProvider': provider, 'roleToken': provider}
                async with hub.daily_client(credentials) as client:
                    role_params = hub.role_params(credentials)
                    await client.request('role_getroleinfo', role_params)
                    for command, _, params in daily_plan(provider):
                        if provider == 'dream' and params == {'category': 4}:
                            with self.assertRaises(GameError) as caught:
                                await client.request(command, params)
                            self.assertEqual((caught.exception.kind, caught.exception.code), ('rejected', 1))
                        else:
                            await client.request(command, params)
                    await client.request('role_getroleinfo', role_params)
        for provider in ('cs', 'wushuang', 'dream'):
            actual = [(cmd, params) for p, cmd, params in received if p == provider]
            expected_role = ('role_getroleinfo', hub.role_params({'sessionProvider': provider}))
            self.assertEqual(actual, [expected_role,
                *((command, params) for command, _, params in daily_plan(provider)), expected_role])


if __name__ == '__main__':
    unittest.main()
