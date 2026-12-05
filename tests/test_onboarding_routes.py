from __future__ import annotations

import asyncio
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from onboarding_routes import mount_onboarding_routes
from onboarding_service import OnboardingService
from game_client import GameError


class FakeAdapter:
    def __init__(self):
        self.calls = []

    async def discover_roles(self, username, password, *args, **selection):
        self.calls.append(('roles', args, selection))
        return {'roles': [{'serverId': 7, 'roleId': 9, 'name': '已有角色'}], 'defaultServerId': 7}

    async def login(self, username, password, *args, **selection):
        self.calls.append(('login', args, selection))
        return {'sessionProvider': 'dream', 'serverId': 7, 'expectedRoleId': 9,
                'roleToken': 'fixture-role-token'}


class RouteTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.adapter = FakeAdapter()
        self.service = OnboardingService(SimpleNamespace(dream_login=self.adapter, dianfeng_login=self.adapter,
                                                         cs_login=self.adapter, wushuang_login=self.adapter))

        @web.middleware
        async def errors(request, handler):
            try:
                return await handler(request)
            except (ValueError, GameError):
                return web.json_response({'error': 'controlled-error'}, status=400)

        self.app = web.Application(middlewares=[errors])
        self.saved = []

        async def save(label, group, credentials, provider):
            self.saved.append((label, group, credentials, provider))
            return {'id': 'fixture-account', 'provider': provider}

        self.handlers = mount_onboarding_routes(self.app, self.service, save)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    async def test_capabilities_and_roles(self):
        response = await self.client.get('/api/onboarding/capabilities?provider=dream')
        self.assertEqual(response.status, 200)
        self.assertTrue((await response.json())['registration'])
        response = await self.client.post('/api/onboarding/roles', json={
            'provider': 'dream', 'username': 'u', 'password': 'p', 'regionId': 7})
        self.assertEqual((await response.json())['roles'][0]['roleId'], 9)

    async def test_login_passes_existing_metadata_callback(self):
        response = await self.client.post('/api/onboarding/login', json={
            'provider': 'dream', 'username': 'u', 'password': 'p', 'regionId': 7,
            'serverId': 7, 'roleId': 9, 'label': '主号', 'group': '默认分组'})
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())['id'], 'fixture-account')
        self.assertEqual(self.saved[0][0:2], ('主号', '默认分组'))

    async def test_registration_shape_and_unsupported_provider_are_rejected(self):
        response = await self.client.post('/api/onboarding/register', json={
            'provider': 'dream', 'username': 'u'})
        self.assertEqual(response.status, 400)
        # Handlers themselves expose the validation contract without relying on app middleware.
        with self.assertRaises(ValueError):
            await self.handlers['register'](SimpleNamespace(json=lambda: asyncio.sleep(0, result={'provider': 'cs'})))

    async def test_camel_case_selection_is_forwarded(self):
        await self.client.post('/api/onboarding/login', json={
            'provider': 'dream', 'username': 'u', 'password': 'p', 'regionId': 7,
            'serverId': 7, 'roleId': 9, 'label': '主号', 'group': '默认分组'})
        self.assertEqual(self.saved[0][2]['expectedRoleId'], 9)
        self.assertEqual(self.adapter.calls[-1], ('login', (7,), {'server_id': 7, 'role_id': 9}))

    async def test_registration_receipt_does_not_call_verified_account_callback(self):
        self.service.register = AsyncMock(return_value={
            'provider': 'dream', 'status': 'registered', 'registered': True,
            'roleVerified': False, 'automaticLogin': False})
        response = await self.client.post('/api/onboarding/register', json={
            'provider': 'dream', 'username': 'u', 'password': 'p', 'confirmPassword': 'p',
            'ticket': 'fixture-ticket', 'code': '1234', 'agentCode': 'explicit', 'requestId': 'fixture-request'})
        self.assertEqual(response.status, 200)
        receipt = await response.json()
        self.assertEqual(receipt['status'], 'registered')
        self.assertFalse(receipt['automaticLogin'])
        self.assertFalse(self.saved)
        self.assertFalse(self.adapter.calls)
        self.service.register.assert_awaited_once_with('dream', 'u', 'p', 'p', 'fixture-ticket',
                                                       '1234', 'explicit', 'fixture-request')


if __name__ == '__main__':
    unittest.main()
