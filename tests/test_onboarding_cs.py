"""创世 existing-role gate, verified with an isolated HTTP server."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from game_client import GameError
from login import Login
from protocol import wire_decode, wire_encode
from test_onboarding_service import FixtureResolver


class CsOnboardingHttpTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = []
        self.roles = {'1000007': {'roleId': 42, 'name': '已有合区角色', 'private': 'not-public'}}
        self.bad_role = False
        app = web.Application()
        app.router.add_post('/gc/publisherapp/generate_numeric_captcha', self.captcha_handler)
        app.router.add_get('/gc/publisherapp/numeric_captcha_image/fixture', self.image_handler)
        app.router.add_post('/gc/publisherapp/verify_numeric_captcha', self.verify_handler)
        app.router.add_post('/gc/publisherapp/wx/login', self.login_handler)
        app.router.add_post('/login/serverlist', self.serverlist)
        app.router.add_post('/login/authuser', self.authuser)
        self.server = TestServer(app)
        await self.server.start_server()
        self.adapter = Login(base=f'http://cs-fixture.example:{self.server.port}',
                             connector_factory=lambda: aiohttp.TCPConnector(resolver=FixtureResolver()))

    async def asyncTearDown(self):
        await self.server.close()

    def result(self, body):
        return web.json_response({'meta': {'errCode': 0}, 'data': body})

    async def captcha_handler(self, request):
        self.calls.append('captcha')
        return self.result({'image_url': '/gc/publisherapp/numeric_captcha_image/fixture', 'captcha_token': 'native-ticket'})

    async def image_handler(self, request):
        self.calls.append('image')
        return web.Response(body=b'\x89PNG\r\n\x1a\nfixture')

    async def verify_handler(self, request):
        self.calls.append('verify')
        self.assertEqual(await request.json(), {'captcha_token': 'native-ticket', 'captcha_code': '1234'})
        return self.result({'verified': True})

    async def login_handler(self, request):
        self.calls.append('login')
        self.assertEqual((await request.json())['password'], 'transient-cs-password')
        return self.result({'uniqueId': 70, 'sign': 'fixture-sign', 'time': '123'})

    async def serverlist(self, request):
        self.calls.append('roles')
        params = wire_decode(await request.read())
        self.assertEqual(params['platformExt'], 'mix')
        self.assertEqual(params['areaId'], 0)
        self.assertEqual(json.loads(params['info'])['uniqueId'], 70)
        return web.Response(body=wire_encode({'code': 0, 'body': {'roles': self.roles, 'recommendId': 7}}, 'lx'))

    async def authuser(self, request):
        self.calls.append('authuser')
        params = wire_decode(await request.read())
        self.assertEqual(params['serverId'], 1000007)
        return web.Response(body=wire_encode({'code': 0, 'body': {
            'roleToken': 'fixture-role-token', 'roleId': 99 if self.bad_role else 42}}, 'lx'))

    async def login(self, **selection):
        challenge = await self.adapter.captcha()
        return await self.adapter.login('fixture-user', 'transient-cs-password', challenge['ticket'], '1234', **selection)

    async def test_existing_role_gate_and_password_free_refresh(self):
        credentials = await self.login(server_id=1000007, role_id=42)
        self.assertEqual(self.calls, ['captcha', 'image', 'verify', 'login', 'roles', 'authuser'])
        self.assertEqual(credentials['expectedRoleId'], 42)
        self.assertNotIn('transient-cs-password', json.dumps(credentials))
        self.calls.clear()
        await self.adapter.refresh(credentials)
        self.assertEqual(self.calls, ['roles', 'authuser'])

    async def test_discovery_never_authuser_and_never_exposes_private_auth(self):
        challenge = await self.adapter.captcha()
        reply = await self.adapter.discover_roles('fixture-user', 'transient-cs-password', challenge['ticket'], '1234')
        self.assertEqual(reply['roles'], [{'serverId': 1000007, 'roleId': 42, 'name': '已有合区角色'}])
        self.assertNotIn('authuser', self.calls)
        for secret in ('fixture-sign', 'not-public', 'transient-cs-password'):
            self.assertNotIn(secret, json.dumps(reply))
        with self.assertRaises(ValueError):
            await self.adapter.discover_roles('fixture-user', 'transient-cs-password', challenge['ticket'], '1234')

    async def test_missing_or_invalid_role_stops_before_authuser(self):
        for roles in ({}, {'1000007': {}}, {'1000007': {'roleId': 0}}):
            with self.subTest(roles=roles):
                self.roles, self.calls = roles, []
                with self.assertRaises(GameError) as ctx:
                    await self.login()
                self.assertEqual(ctx.exception.kind, 'existing_role_required')
                self.assertNotIn('authuser', self.calls)

    async def test_selected_identity_checked_during_exchange_and_refresh(self):
        with self.assertRaises(GameError):
            await self.login(server_id=1000007, role_id=99)
        self.assertNotIn('authuser', self.calls)
        self.bad_role = True
        with self.assertRaises(GameError) as ctx:
            await self.login()
        self.assertEqual(ctx.exception.kind, 'role_shape')
        self.bad_role = False
        credentials = await self.login()
        self.roles['1000007']['roleId'] = 99
        self.calls.clear()
        with self.assertRaises(GameError):
            await self.adapter.refresh(credentials)
        self.assertEqual(self.calls, ['roles'])


if __name__ == '__main__':
    unittest.main()
