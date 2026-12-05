"""Provider framing, narrow command gates, and localhost WebSocket round trips."""
from collections import UserDict
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from dream_session import DreamClient
from game_client import GameClient, GameError
from mainline_client import (COMMANDS, DreamMainlineClient, MainlineClient, mainline_client)
from protocol import decode, wire_decode, wire_encode
from session_hub import SessionHub
from storage import Store


PROVIDERS = ('cs', 'wushuang', 'dream')


def credentials(provider='cs', url='wss://mainline.example.invalid/agent'):
    return SessionHub()._client_credentials({'sessionProvider': provider, 'url': url,
        'roleToken': 'OFFLINE-MAINLINE-ONLY', 'serverId': 1,
        'clientVersion': '202607141130' if provider == 'dream' else '2.50.3-native'})


class OfflineSocket:
    closed = False

    def __init__(self, client):
        self.client, self.frames, self.envelopes = client, [], []

    async def send_bytes(self, raw):
        value = wire_decode(raw)
        self.frames.append(raw)
        self.envelopes.append(value)
        self.client.pending[value['seq']].set_result({'code': 0, 'body': {'offline': True}})


class MainlineClientTest(unittest.IsolatedAsyncioTestCase):
    async def test_exact_wire_bodies_and_provider_signing(self):
        self.assertEqual(COMMANDS, {'role_getroleinfo', 'fight_calcleveltime', 'fight_level'})
        for provider in PROVIDERS:
            client = mainline_client(credentials(provider))
            self.assertIs(type(client), DreamMainlineClient if provider == 'dream' else MainlineClient)
            client.ws = socket = OfflineSocket(client)
            client.tasks = [SimpleNamespace(done=lambda: False)]
            for command, params in (('role_getroleinfo', client.credentials['roleParams']),
                                    ('fight_calcleveltime', {}), ('fight_level', {})):
                self.assertEqual(await client.request(command, params), {'offline': True})
                envelope = socket.envelopes[-1]
                self.assertEqual(envelope['cmd'], command)
                self.assertEqual(decode(envelope['body']), params)
                self.assertEqual('sign' in envelope, provider == 'dream')
                self.assertTrue(socket.frames[-1].startswith(b'pl' if provider == 'wushuang' else b'px'))
            self.assertEqual(client.pending, {})
        self.assertEqual(DreamClient.allowed_commands, {'role_getroleinfo'})

    async def test_invalid_commands_and_params_never_reach_transport(self):
        for provider in PROVIDERS:
            client = mainline_client(credentials(provider))
            expected = client.credentials['roleParams']
            invalid = [(command, {}) for command in ('fight_endlevel', 'fight_startlevel',
                       'fight_starttower', 'item_openpack', 'store_purchase', '', None, [])]
            invalid += [(command, params) for command in ('fight_calcleveltime', 'fight_level')
                        for params in (None, [], UserDict(), {'battleVersion': 1}, {'levelId': 1})]
            invalid += [('role_getroleinfo', params) for params in ({}, UserDict(expected),
                        dict(expected, inviteUid=False), dict(expected, extra=True))]
            with patch.object(GameClient, 'request', new=AsyncMock()) as transport:
                for command, params in invalid:
                    with self.subTest(provider=provider, command=command, params=params), self.assertRaises(GameError):
                        await client.request(command, params)
                transport.assert_not_awaited()

    def test_unsupported_provider_and_cross_provider_construction_are_rejected(self):
        for provider in ('dianfeng', 'unknown', True, [], {}):
            with self.subTest(provider=provider), self.assertRaises(GameError):
                mainline_client({'sessionProvider': provider})
        with self.assertRaises(GameError):
            MainlineClient(credentials('dream'))
        with self.assertRaises(GameError):
            DreamMainlineClient(credentials('cs'))

    async def test_changed_provider_is_rechecked_before_dispatch(self):
        for provider in PROVIDERS:
            client = mainline_client(credentials(provider))
            client.credentials['sessionProvider'] = 'dianfeng'
            with patch.object(GameClient, 'request', new=AsyncMock()) as transport:
                with self.assertRaises(GameError):
                    await client.request('fight_level', {})
                transport.assert_not_awaited()

    async def test_real_local_websocket_round_trip_for_each_provider(self):
        calls = []

        async def agent(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            sequence = 0
            async for message in ws:
                if message.type != aiohttp.WSMsgType.BINARY or len(message.data) <= 1:
                    continue
                envelope = wire_decode(message.data)
                command = envelope['cmd']
                if command.startswith('_sys/'):
                    continue
                calls.append((command, decode(envelope['body']), 'sign' in envelope))
                body = ({'role': {'roleId': 42, 'serverId': 1, 'levelId': 8, 'chapter': 1}}
                        if command == 'role_getroleinfo' else {'currLevel': 8, 'battleTime': 1}
                        if command == 'fight_calcleveltime' else
                        {'success': True, 'currLevel': 9, 'nextTime': 1})
                sequence += 1
                await ws.send_bytes(wire_encode({'cmd': command + 'resp', 'seq': sequence,
                    'resp': envelope['seq'], 'time': 1792891200000, 'code': 0, 'body': body}, 'x'))
            return ws

        app = web.Application()
        app.router.add_get('/agent', agent)
        server = TestServer(app)
        await server.start_server()
        try:
            for provider in PROVIDERS:
                cls = DreamMainlineClient if provider == 'dream' else MainlineClient
                url = str(server.make_url('/agent')).replace('http://', 'ws://')
                client = cls(credentials(provider, url), connector=aiohttp.TCPConnector())
                async with client:
                    role = await client.request('role_getroleinfo', client.credentials['roleParams'])
                    self.assertEqual(role['role']['levelId'], 8)
                    self.assertEqual((await client.request('fight_calcleveltime', {}))['battleTime'], 1)
                    self.assertTrue((await client.request('fight_level', {}))['success'])
                self.assertEqual([row[0] for row in calls[-3:]], list(('role_getroleinfo', 'fight_calcleveltime', 'fight_level')))
                self.assertEqual([row[2] for row in calls[-3:]], [provider == 'dream'] * 3)
        finally:
            await server.close()

    async def test_complete_workflow_over_local_socket_persists_real_sqlite_progress(self):
        from mainline_task import run_mainline
        from test_mainline_task import ACCOUNT, Runner, SUMMARY

        active_store = None
        traces = []

        async def agent(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            sequence, current = 0, 7999
            trace = []
            traces.append(trace)
            async for message in ws:
                if message.type != aiohttp.WSMsgType.BINARY or len(message.data) <= 1:
                    continue
                envelope = wire_decode(message.data)
                command = envelope['cmd']
                if command.startswith('_sys/'):
                    continue
                trace.append(command)
                params = decode(envelope['body'])
                if command == 'role_getroleinfo':
                    body = {'role': {'roleId': 42, 'serverId': 1, 'levelId': current, 'chapter': 80}}
                else:
                    attempt = active_store.setting('mainlineAttempt:' + ACCOUNT)
                    self.assertEqual(attempt['status'], 'in_flight')
                    self.assertEqual(attempt['command'], command)
                    self.assertEqual(params, {})
                    if command == 'fight_calcleveltime':
                        body = {'currLevel': current, 'battleTime': .01}
                    else:
                        self.assertEqual(command, 'fight_level')
                        current += 1
                        body = {'success': True, 'currLevel': current, 'nextTime': .01}
                sequence += 1
                await ws.send_bytes(wire_encode({'cmd': command + 'resp', 'seq': sequence,
                    'resp': envelope['seq'], 'time': 1792891200000, 'code': 0, 'body': body}, 'x'))
            return ws

        app = web.Application()
        app.router.add_get('/agent', agent)
        server = TestServer(app)
        await server.start_server()
        try:
            for provider in PROVIDERS:
                with self.subTest(provider=provider), tempfile.TemporaryDirectory() as folder:
                    active_store = Store(folder)
                    try:
                        runner = Runner(active_store)
                        url = str(server.make_url('/agent')).replace('http://', 'ws://')
                        cls = DreamMainlineClient if provider == 'dream' else MainlineClient
                        client = cls(credentials(provider, url), connector=aiohttp.TCPConnector())
                        async with client:
                            result = await run_mainline(runner, 'local-job', ACCOUNT, client,
                                client.credentials, client.credentials['roleParams'], SUMMARY,
                                {'targetCompleted': 8000}, execute=True)
                        self.assertEqual(result['state'], 'done')
                        self.assertEqual(result['completedLevels'], 8000)
                        self.assertEqual(result['wins'], 2)
                        self.assertEqual(active_store.setting('mainline:' + ACCOUNT)['currentLevelId'], 8001)
                        self.assertEqual(active_store.setting('mainlineAttempt:' + ACCOUNT)['status'], 'confirmed')
                        self.assertEqual(traces[-1].count('fight_level'), 2)
                        self.assertEqual(traces[-1].count('fight_calcleveltime'), 2)
                    finally:
                        active_store.db.close()
        finally:
            await server.close()


if __name__ == '__main__':
    unittest.main()
