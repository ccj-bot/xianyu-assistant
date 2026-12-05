"""Local contract fixtures; no test here reaches a real game account."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import socket
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from game_client import GameError, role_summary
from protocol import wire_decode, wire_encode
from wushuang_login import WushuangLogin, parse_zones, role_params, select_existing_server, signed_info


PUBLIC_ZONE = {'zone_name': '离线无双测试区', 'server_id': 1878,
               'server_addr': 'http://47.107.106.63:8112',
               'authUrl': 'http://47.117.94.43:9012/login',
               'payUrl': 'http://47.117.94.43:8199'}
SIGN_RESPONSE = {'meta': {'errCode': 0}, 'data': {'time': 1234567890123,
                 'uniqueId': 'offline-user', 'sign': 'fixture-only-sign', 'ignored': 'must-not-be-added'}}
ROLE_RESPONSE = {'code': 0, 'body': {'recommendId': 2101,
                 'roles': {'2101': {'name': '离线角色', 'roleId': 42}}}}


class ParsingTest(unittest.TestCase):
    def test_per_zone_auth_required_and_private_routes_rejected(self):
        bad = [{**PUBLIC_ZONE, 'server_id': 3, 'authUrl': ''},
               {**PUBLIC_ZONE, 'server_id': 4, 'server_addr': 'http://127.0.0.1:18882'},
               {**PUBLIC_ZONE, 'server_id': 5, 'authUrl': 'http://localhost:18882/login'},
               {**PUBLIC_ZONE, 'server_id': 6, 'authUrl': 'https://auth.example/login?password=bad'},
               {**PUBLIC_ZONE, 'server_id': True}]
        zones = parse_zones({'list': [None, *bad, PUBLIC_ZONE]})
        self.assertEqual([z.id for z in zones], [1878])
        self.assertEqual(zones[0].authUrl, PUBLIC_ZONE['authUrl'])
        self.assertEqual(zones[0].avatarCdn, '')
        with self.assertRaises(GameError):
            parse_zones(bad)
        with self.assertRaises(GameError):
            parse_zones([PUBLIC_ZONE, {**PUBLIC_ZONE, 'server_addr': 'https://other.example'}])

    def test_signature_has_exact_four_keys_including_empty_captcha(self):
        info = signed_info(SIGN_RESPONSE)
        self.assertEqual(set(info), {'captcha_token', 'time', 'uniqueId', 'sign'})
        self.assertEqual(info['captcha_token'], '')
        self.assertEqual(info['time'], 1234567890123)
        with self.assertRaises(GameError):
            signed_info({'meta': {'errCode': 1}, 'data': {}})
        with self.assertRaises(GameError):
            signed_info({'meta': {'errCode': 0}, 'data': {'sign': 'missing-other-fields'}})

    def test_existing_role_required_before_authuser(self):
        self.assertEqual(select_existing_server(ROLE_RESPONSE, 1878), 2101)
        with self.assertRaises(GameError) as ctx:
            select_existing_server({'body': {'recommendId': 1878, 'roles': {}}}, 1878)
        self.assertEqual(ctx.exception.kind, 'existing_role_required')
        with self.assertRaises(GameError):
            select_existing_server(ROLE_RESPONSE, 1878, requested=1878)
        ambiguous = {'body': {'recommendId': 999, 'roles': {'2101': {'roleId': 1}, '2102': {'roleId': 2}}}}
        with self.assertRaises(GameError) as ctx:
            select_existing_server(ambiguous, 1878)
        self.assertEqual(ctx.exception.kind, 'server_selection')
        self.assertEqual(select_existing_server(ambiguous, 1878, requested=2102), 2102)


class FixtureResolver(aiohttp.abc.AbstractResolver):
    async def resolve(self, host, port=0, family=socket.AF_INET):
        return [{'hostname': host, 'host': '127.0.0.1', 'port': port,
                 'family': socket.AF_INET, 'proto': socket.IPPROTO_TCP, 'flags': 0}]

    async def close(self):
        pass


class LoginContractTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = []
        self.mode = 'normal'
        self.auth_reply = json.loads(json.dumps(ROLE_RESPONSE))
        self.info = signed_info(SIGN_RESPONSE)
        app = web.Application()
        app.router.add_get('/server_config.json', self.config)
        app.router.add_get('/serverlist.json', self.zones)
        app.router.add_get('/login', self.external)
        app.router.add_get('/forbidden', self.forbidden)
        app.router.add_post('/gc/publisherapp/wx/login', self.wx_login)
        app.router.add_post('/login/serverlist', self.roles)
        app.router.add_post('/login/authuser', self.authuser)
        self.server = TestServer(app)
        await self.server.start_server()
        self.base = 'http://game-fixture.example:' + str(self.server.port)
        self.auth_base = 'http://auth-fixture.example:' + str(self.server.port)
        self.adapter = WushuangLogin(config_url=self.base + '/server_config.json',
                      connector_factory=lambda: aiohttp.TCPConnector(resolver=FixtureResolver()))

    async def asyncTearDown(self):
        await self.server.close()

    async def config(self, request):
        self.calls.append('config')
        return web.json_response({'androidNative': {'cdn': self.base,
                    'bundleVers': {'launcher': 'fixture-launcher', 'game': 'fixture-game'}}})

    async def zones(self, request):
        self.calls.append('zones')
        row = {**PUBLIC_ZONE, 'server_addr': self.base if self.mode != 'route-changed' else 'https://changed.example',
               'authUrl': self.auth_base + '/login?region=fixture'}
        data = json.dumps([row], ensure_ascii=False).encode()
        response = web.StreamResponse(headers={'Content-Type': 'application/json'})
        await response.prepare(request)
        # Exercise actual chunked delivery, including a split UTF-8 sequence.
        await response.write(data[:31])
        await asyncio.sleep(.001)
        await response.write(data[31:])
        await response.write_eof()
        return response

    async def external(self, request):
        self.calls.append('external')
        self.assertEqual(request.host, 'auth-fixture.example:' + str(self.server.port))
        self.assertEqual(dict(request.query), {'region': 'fixture', 'account': 'offline-user',
                                              'password': 'offline password &+测试'})
        if self.mode == 'redirect':
            raise web.HTTPFound(location=self.base + '/forbidden')
        if self.mode == 'rejected':
            return web.json_response({'status': 0, 'return_msg': 'denied'})
        return web.json_response({'status': 1, 'user_id': 42, 'token': 'first-stage-fixture-token'})

    async def forbidden(self, request):
        self.calls.append('forbidden')
        raise AssertionError('credential-bearing redirect was followed')

    async def wx_login(self, request):
        self.calls.append('wx_login')
        self.assertEqual(await request.json(), {'username': 'offline-user', 'password': '',
                         'channel': 'h5web', 'captcha_token': '',
                         'token': 'first-stage-fixture-token', 'userId': '42'})
        return web.json_response(SIGN_RESPONSE)

    async def roles(self, request):
        self.calls.append('roles')
        payload = await request.json()
        self.assertEqual(payload['platform'], 'hortor')
        self.assertEqual(payload['platformExt'], 'h5')
        self.assertEqual(json.loads(payload['info']), self.info)
        return web.json_response(self.auth_reply)

    async def authuser(self, request):
        self.calls.append('authuser')
        self.assertEqual(request.headers['O4e-Encoding'], 'lx')
        payload = wire_decode(await request.read())
        self.assertEqual(json.loads(payload['info']), self.info)
        self.assertEqual(payload['serverId'], 2101)
        self.assertEqual(payload['platform'], 'hortor')
        self.assertEqual(payload['platformExt'], 'h5')
        self.assertEqual(payload['oriPlatform'], '')
        self.assertEqual(payload['scene'], 0)
        self.assertEqual(len(payload['deviceUniqueId']), 32)
        return web.Response(body=wire_encode({'cmd': 'login_authuserresp', 'code': 0,
                         'body': {'roleToken': 'role-session-fixture-only',
                                  'roleId': getattr(self, 'auth_role_id', 42)}}, 'lx'))

    async def login(self):
        return await self.adapter.login('offline-user', 'offline password &+测试', 1878)

    async def test_two_stage_contract_and_password_free_refresh(self):
        credentials = await self.login()
        self.assertEqual(credentials['zoneName'], PUBLIC_ZONE['zone_name'])
        self.assertEqual(self.calls, ['config', 'zones', 'external', 'wx_login', 'roles', 'authuser'])
        serialized = json.dumps(credentials)
        self.assertNotIn('offline password', serialized)
        self.assertNotIn('first-stage-fixture-token', serialized)
        self.assertEqual(credentials['auth'], self.info)
        self.assertEqual(credentials['encoding'], 'lx')
        self.assertEqual(credentials['roleParams'], role_params())
        self.assertEqual(credentials['url'], self.base.replace('http:', 'ws:') + '/agent')
        self.calls.clear()
        refreshed = await self.adapter.refresh(credentials)
        self.assertEqual(refreshed['roleToken'], 'role-session-fixture-only')
        self.assertEqual(self.calls, ['config', 'zones', 'roles', 'authuser'])

    async def test_no_role_never_creates_an_entry_role(self):
        self.auth_reply = {'code': 0, 'body': {'recommendId': 1878, 'roles': {}}}
        with self.assertRaises(GameError) as ctx:
            await self.login()
        self.assertEqual(ctx.exception.kind, 'existing_role_required')
        self.assertNotIn('authuser', self.calls)

    async def test_rejection_and_redirect_stop_before_game_login(self):
        for mode in ('rejected', 'redirect'):
            with self.subTest(mode=mode):
                self.mode = mode
                self.calls.clear()
                with self.assertRaises(GameError) as ctx:
                    await self.login()
                self.assertNotIn('password', str(ctx.exception))
                self.assertNotIn('wx_login', self.calls)
                self.assertNotIn('forbidden', self.calls)

    async def test_refresh_route_change_does_not_forward_signature(self):
        credentials = await self.login()
        self.calls.clear()
        self.mode = 'route-changed'
        with self.assertRaises(GameError) as ctx:
            await self.adapter.refresh(credentials)
        self.assertEqual(ctx.exception.kind, 'zone_changed')
        self.assertEqual(self.calls, ['config', 'zones'])

    async def test_role_discovery_stops_before_authuser_and_returns_only_identity(self):
        self.auth_reply['body']['roles']['1002101'] = {'roleId': 84, 'name': '合区角色', 'private': 'not-public'}
        listing = await self.adapter.discover_roles('offline-user', 'offline password &+测试', 1878)
        self.assertEqual([row['serverId'] for row in listing['roles']], [2101, 1002101])
        self.assertNotIn('not-public', json.dumps(listing))
        self.assertEqual(self.calls, ['config', 'zones', 'external', 'wx_login', 'roles'])

    async def test_explicit_role_mismatch_stops_before_authuser(self):
        with self.assertRaises(GameError):
            await self.adapter.login('offline-user', 'offline password &+测试', 1878, 2101, role_id=999)
        self.assertNotIn('authuser', self.calls)

    async def test_refresh_keeps_the_selected_role_identity(self):
        credentials = await self.login()
        self.assertEqual(credentials['expectedRoleId'], 42)
        self.auth_reply['body']['roles']['2101']['roleId'] = 84
        self.calls.clear()
        with self.assertRaises(GameError):
            await self.adapter.refresh(credentials)
        self.assertNotIn('authuser', self.calls)

    async def test_authuser_role_id_does_not_replace_or_reject_selected_ws_role(self):
        self.auth_role_id = 99
        credentials = await self.login()
        self.assertEqual(credentials['expectedRoleId'], 42)
        refreshed = await self.adapter.refresh(credentials)
        self.assertEqual(refreshed['expectedRoleId'], 42)
        self.assertEqual(role_summary({'role': {'roleId': 42, 'serverId': 2101}}, refreshed)['roleId'], '42')
        for role in ({'roleId': 99, 'serverId': 2101}, {'roleId': 42, 'serverId': 2102}):
            with self.subTest(role=role), self.assertRaises(GameError):
                role_summary({'role': role}, refreshed)


if __name__ == '__main__':
    unittest.main()
