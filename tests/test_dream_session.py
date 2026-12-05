"""Offline 梦想 normal-login and signed read-only WebSocket contracts."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import socket
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from dream_session import DreamClient, DreamLogin, parse_regions, prepare_session, role_params
from game_client import GameError
from protocol import decode, wire_decode, wire_encode


class FixtureResolver(aiohttp.abc.AbstractResolver):
    async def resolve(self, host, port=0, family=socket.AF_INET):
        return [{'hostname': host, 'host': '127.0.0.1', 'port': port,
                 'family': socket.AF_INET, 'proto': socket.IPPROTO_TCP, 'flags': 0}]

    async def close(self):
        pass


class DreamShapeTest(unittest.TestCase):
    def test_signature_survives_normalization_and_readonly_gate(self):
        creds, fingerprint = prepare_session({'url': 'ws://202.189.8.250:28080/agent',
                                               'roleToken': 'fixture-token'})
        self.assertIs(creds['signing'], True)
        self.assertEqual(creds['encoding'], 'x')
        self.assertEqual(creds['roleParams']['platformExt'], 'mix')
        self.assertEqual(len(fingerprint), 64)
        self.assertEqual(DreamClient.allowed_commands, {'role_getroleinfo'})

    def test_public_region_requires_consistent_server_endpoint(self):
        row = {'regionId': 27001, 'serverId': 27001, 'serverName': '梦想离线区',
               'serverUrl': 'http://202.189.8.250:28080', 'ip': '202.189.8.250', 'port': 28080}
        valid = parse_regions({'success': True, 'list': [row, {**row, 'regionId': 2,
                               'serverUrl': 'http://127.0.0.1:18882'}]})
        self.assertEqual([r['regionId'] for r in valid], [27001])
        with self.assertRaises(GameError):
            parse_regions({'success': True, 'list': [{**row, 'port': 9999}]})


class DreamContractTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = []
        self.no_role = False
        self.role_rows = {'27001': {'roleId': 42, 'name': '离线角色'}}
        self.selected_server = 27001
        self.bad_role = False
        self.bad_destination = False
        app = web.Application()
        app.router.add_get('/player-auth/api/version', self.version)
        app.router.add_get('/player-auth/api/regions', self.regions)
        app.router.add_post('/player-auth/api/login', self.login_handler)
        app.router.add_post('/login/serverlist', self.serverlist)
        app.router.add_post('/login/authuser', self.authuser)
        app.router.add_get('/agent', self.agent)
        self.server = TestServer(app)
        await self.server.start_server()
        self.auth = 'http://auth-dream.example:' + str(self.server.port)
        self.game = 'http://game-dream.example:' + str(self.server.port)
        self.login = DreamLogin(auth_base=self.auth,
                   connector_factory=lambda: aiohttp.TCPConnector(resolver=FixtureResolver()))

    async def asyncTearDown(self):
        await self.server.close()

    async def version(self, request):
        self.calls.append('version')
        self.assertEqual(request.query['apkVersion'], '1.11.0')
        return web.json_response({'success': True, 'minimumApkVersion': '1.11.0'})

    async def regions(self, request):
        self.calls.append('regions')
        return web.json_response({'success': True, 'list': [{
            'regionId': 27001, 'serverId': 27001, 'serverName': '梦想离线区', 'groupName': '离线战区',
            'serverUrl': self.game, 'ip': 'game-dream.example', 'port': self.server.port}]})

    async def login_handler(self, request):
        self.calls.append('login')
        self.assertEqual(await request.json(), {'username': 'offline-user', 'password': 'fixture-password',
                         'regionId': 27001, 'serverId': 27001, 'apkVersion': '1.11.0'})
        return web.json_response({'success': True, 'authTicket': 'fixture-auth-ticket',
                    'serverId': 27001, 'serverUrl': self.game if not self.bad_destination else 'https://elsewhere.example',
                    'region': '梦想离线区', 'ip': 'game-dream.example', 'port': self.server.port})

    async def rpc_params(self, request):
        self.assertEqual(request.headers['O4e-Encoding'], 'lx')
        params = wire_decode(await request.read())
        self.assertEqual(params['platform'], 'hortor')
        self.assertEqual(params['platformExt'], 'mix')
        self.assertEqual(params['oriPlatform'], '')
        info = json.loads(params['info'])
        self.assertEqual(set(info), {'account', 'authTicket', 'serverId', 'serverUrl', 'region', 'ip', 'port'})
        self.assertEqual(info['account'], 'offline-user')
        self.assertEqual(info['authTicket'], 'fixture-auth-ticket')
        self.assertEqual(info['serverId'], 27001)
        self.assertEqual(info['serverUrl'], self.game)
        self.assertNotIn('password', params['info'])
        return params

    async def serverlist(self, request):
        self.calls.append('serverlist')
        params = await self.rpc_params(request)
        self.assertEqual(params['areaId'], 0)
        return web.Response(body=wire_encode({'code': 0, 'body': {'roles': {} if self.no_role else
                           self.role_rows}}, 'lx'))

    async def authuser(self, request):
        self.calls.append('authuser')
        params = await self.rpc_params(request)
        self.assertEqual(params['serverId'], self.selected_server)
        self.assertEqual(params['scene'], 0)
        return web.Response(body=wire_encode({'code': 0, 'cmd': 'login_authuserresp', 'body': {
                    'roleToken': 'fixture-role-token', 'roleId': (999 if self.bad_role else
                        self.role_rows[str(self.selected_server)]['roleId']), 'serverId': self.selected_server,
                    'serverUrl': self.game}}, 'lx'))

    async def agent(self, request):
        self.calls.append('ws-connect')
        self.assertEqual(request.query['e'], 'x')
        self.assertNotIn('version', json.loads(request.query['p']))
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for message in ws:
            if message.type != aiohttp.WSMsgType.BINARY or len(message.data) <= 1:
                continue
            envelope = wire_decode(message.data)
            self.calls.append(envelope['cmd'])
            self.assertEqual(envelope['cmd'], 'role_getroleinfo')
            self.assertEqual(decode(envelope['body']), role_params())
            digest = hashlib.md5(envelope['body']).hexdigest()
            text = ('fixture-role-token|role_getroleinfo|' + str(envelope['seq']) + '|'
                    + str(envelope['time']) + '|' + digest + '|xianyu-ws-packet-sign-v1')
            self.assertEqual(envelope['sign'], hashlib.md5(text.encode()).hexdigest())
            await ws.send_bytes(wire_encode({'cmd': 'role_getroleinforesp', 'resp': envelope['seq'],
                        'seq': 1, 'code': 0, 'body': {'role': {'roleId': 42, 'name': '离线角色',
                        'dailyTask': {'complete': {'mail': 1}}, 'hangUp': {'gain': 3}}}}, 'x'))
        return ws

    async def test_normal_login_signed_readonly_probe_and_password_free_refresh(self):
        creds = await self.login.login('offline-user', 'fixture-password', 27001)
        self.assertEqual(creds['regionName'], '离线战区 · 梦想离线区')
        self.assertEqual(self.calls, ['version', 'regions', 'login', 'serverlist', 'authuser'])
        self.assertNotIn('fixture-password', json.dumps(creds))
        self.assertIs(creds['signing'], True)
        connector = aiohttp.TCPConnector(resolver=FixtureResolver())
        async with DreamClient(creds, connector=connector) as client:
            role = await client.request('role_getroleinfo')
            self.assertEqual(role['role']['roleId'], 42)
            self.assertIn('dailyTask', role['role'])
            for command, params in [('mail_claimallattachment', {}), ('role_getroleinfo', {})]:
                with self.assertRaises(GameError):
                    await client.request(command, params)
        self.assertEqual(self.calls.count('role_getroleinfo'), 1)
        self.calls.clear()
        await self.login.refresh(creds)
        self.assertEqual(self.calls, ['version', 'regions', 'serverlist', 'authuser'])

    async def test_absent_role_stops_before_creating_or_connecting(self):
        self.no_role = True
        with self.assertRaises(GameError) as ctx:
            await self.login.login('offline-user', 'fixture-password', 27001)
        self.assertEqual(ctx.exception.kind, 'existing_role_required')
        self.assertNotIn('authuser', self.calls)
        self.assertNotIn('ws-connect', self.calls)

    async def test_login_destination_cannot_switch_the_selected_region(self):
        self.bad_destination = True
        with self.assertRaises(GameError) as ctx:
            await self.login.login('offline-user', 'fixture-password', 27001)
        self.assertEqual(ctx.exception.kind, 'server_mismatch')
        self.assertEqual(self.calls, ['version', 'regions', 'login'])

    async def test_role_discovery_exposes_only_public_identity_and_never_authuser(self):
        self.role_rows['1027001'] = {'roleId': 84, 'name': '合区角色', 'private': 'not-public'}
        listing = await self.login.discover_roles('offline-user', 'fixture-password', 27001)
        self.assertEqual([row['serverId'] for row in listing['roles']], [27001, 1027001])
        self.assertEqual(listing['defaultServerId'], 27001)
        self.assertNotIn('not-public', json.dumps(listing))
        self.assertNotIn('fixture-auth-ticket', json.dumps(listing))
        self.assertEqual(self.calls, ['version', 'regions', 'login', 'serverlist'])

    async def test_explicit_merged_slot_preserves_auth_default_and_refresh_binding(self):
        self.role_rows['1027001'] = {'roleId': 84, 'name': '合区角色'}
        self.selected_server = 1027001
        credentials = await self.login.login('offline-user', 'fixture-password', 27001, 1027001, role_id=84)
        self.assertEqual(credentials['serverId'], 1027001)
        self.assertEqual(credentials['authDefaultServerId'], 27001)
        self.assertEqual(credentials['auth']['serverId'], 27001)
        self.assertEqual(credentials['expectedRoleId'], 84)
        self.calls.clear()
        await self.login.refresh(credentials)
        self.assertEqual(self.calls, ['version', 'regions', 'serverlist', 'authuser'])
        self.role_rows['1027001']['roleId'] = 85
        self.calls.clear()
        with self.assertRaises(GameError):
            await self.login.refresh(credentials)
        self.assertNotIn('authuser', self.calls)

    async def test_selected_role_disagrees_with_authuser(self):
        self.bad_role = True
        with self.assertRaises(GameError) as ctx:
            await self.login.login('offline-user', 'fixture-password', 27001)
        self.assertEqual(ctx.exception.kind, 'role_shape')


if __name__ == '__main__':
    unittest.main()
