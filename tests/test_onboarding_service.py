"""Offline native-auth HTTP contracts; no public account operations."""
from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
import socket
import sys
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from dianfeng_login import DianfengLogin
from dream_session import DreamLogin
from game_client import GameError
from onboarding_service import OnboardingService, _captcha_image


class FixtureResolver(aiohttp.abc.AbstractResolver):
    async def resolve(self, host, port=0, family=socket.AF_INET):
        return [{'hostname': host, 'host': '127.0.0.1', 'port': port,
                 'family': socket.AF_INET, 'proto': socket.IPPROTO_TCP, 'flags': 0}]

    async def close(self):
        pass


def svg_image(svg=b'<svg xmlns="http://www.w3.org/2000/svg"><text x="2" y="20">1234</text></svg>'):
    return 'data:image/svg+xml;base64,' + base64.b64encode(svg).decode()


class OnboardingHttpTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = []
        self.mode = 'success'
        self.stamp = 100.0
        self.register_started, self.register_release = asyncio.Event(), asyncio.Event()
        app = web.Application()
        app.router.add_get('/player-auth/api/version', self.version)
        app.router.add_get('/player-auth/api/client-version', self.version)
        app.router.add_get('/player-auth/api/captcha', self.captcha_handler)
        app.router.add_post('/player-auth/api/register', self.register_handler)
        app.router.add_route('*', '/{rest:.*}', self.forbidden)
        self.server = TestServer(app)
        await self.server.start_server()
        factory = lambda: aiohttp.TCPConnector(resolver=FixtureResolver())
        self.hub = SimpleNamespace(
            dream_login=DreamLogin(auth_base=f'http://dream-fixture.example:{self.server.port}', connector_factory=factory),
            dianfeng_login=DianfengLogin(auth_base=f'http://df-fixture.example:{self.server.port}', connector_factory=factory))
        self.service = OnboardingService(self.hub, clock=lambda: self.stamp)

    async def asyncTearDown(self):
        self.register_release.set()
        await self.server.close()

    async def version(self, request):
        self.calls.append((request.method, request.host, request.path))
        return web.json_response({'success': self.mode != 'outdated', 'accepted': self.mode != 'outdated'})

    async def captcha_handler(self, request):
        self.calls.append((request.method, request.host, request.path))
        return web.json_response({'captchaId': 'native-fixture-captcha', 'imageData': svg_image()})

    async def register_handler(self, request):
        self.calls.append((request.method, request.host, request.path))
        body = await request.json()
        self.assertEqual(set(body), {'username', 'password', 'agentCode', 'captchaId', 'captchaValue'})
        self.assertEqual(body['password'], 'transient-fixture-password')
        self.assertEqual(body['captchaId'], 'native-fixture-captcha')
        self.assertEqual(body['agentCode'], 'USER-CODE' if request.host.startswith('df-') else 'user-code')
        self.register_started.set()
        if self.mode == 'blocked':
            await self.register_release.wait()
        if self.mode == 'redirect':
            raise web.HTTPFound('/forbidden')
        if self.mode == 'malformed':
            return web.Response(text='invalid-json')
        if self.mode == 'network':
            request.transport.close()
            return web.Response()
        if self.mode == 'false':
            return web.json_response({'success': False, 'message': 'transient-fixture-password'})
        if self.mode == 'truthy':
            return web.json_response({'success': 1})
        return web.json_response({'success': True, 'message': 'server-raw-detail'})

    async def forbidden(self, request):
        self.calls.append(('forbidden', request.host, request.path))
        self.fail('onboarding must not login, create a role, follow redirects, or save accounts')

    async def submit(self, provider, challenge, **changes):
        form = dict(provider=provider, username='fixture-user', password='transient-fixture-password',
                    confirmPassword='transient-fixture-password', ticket=challenge['ticket'],
                    code='1234', agentCode='user-code', requestId=challenge['requestId'])
        form.update(changes)
        return await self.service.register(**form)

    def post_count(self):
        return sum(path == '/player-auth/api/register' for _, _, path in self.calls)

    async def test_each_provider_uses_own_origin_version_and_one_post(self):
        for provider, host, path in [('dream', 'dream-fixture.example', '/player-auth/api/version'),
                                     ('dianfeng', 'df-fixture.example', '/player-auth/api/client-version')]:
            with self.subTest(provider=provider):
                self.calls.clear()
                challenge = await self.service.captcha(provider)
                receipt = await self.submit(provider, challenge)
                self.assertEqual(receipt['status'], 'registered')
                self.assertFalse(receipt['roleVerified'])
                self.assertFalse(receipt['automaticLogin'])
                self.assertEqual([x[2] for x in self.calls], [path, '/player-auth/api/captcha', '/player-auth/api/register'])
                self.assertTrue(all(x[1].startswith(host) for x in self.calls))
                self.assertEqual(await self.submit(provider, challenge), receipt)
                self.assertEqual(self.post_count(), 1)
                snapshot = repr(vars(self.service)) + repr(self.service._challenges)
                for secret in ('transient-fixture-password', 'user-code', 'server-raw-detail'):
                    self.assertNotIn(secret, snapshot)
                    self.assertNotIn(secret, json.dumps(receipt))

    async def test_provider_bound_and_expired_challenges_stop_before_post(self):
        challenge = await self.service.captcha('dream')
        with self.assertRaises(ValueError):
            await self.submit('dianfeng', challenge)
        self.stamp += 240
        with self.assertRaises(ValueError):
            await self.submit('dream', challenge)
        self.assertEqual(self.post_count(), 0)

    async def test_invalid_form_does_not_spend_or_submit_challenge(self):
        challenge = await self.service.captcha('dream')
        for changes in ({'confirmPassword': 'different'}, {'agentCode': ''}, {'code': ''}, {'username': ''}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                await self.submit('dream', challenge, **changes)
        self.assertEqual(self.post_count(), 0)
        self.assertEqual((await self.submit('dream', challenge))['status'], 'registered')

    async def test_unknown_or_rejected_receipt_never_retries(self):
        for mode, status in [('false', 'rejected'), ('truthy', 'unknown'), ('malformed', 'unknown'),
                             ('redirect', 'unknown'), ('network', 'unknown')]:
            with self.subTest(mode=mode):
                self.calls.clear()
                self.mode = mode
                challenge = await self.service.captcha('dream')
                result = await self.submit('dream', challenge)
                self.assertEqual(result['status'], status)
                self.assertEqual(await self.submit('dream', challenge), result)
                self.assertEqual(self.post_count(), 1)
                self.assertNotIn('transient-fixture-password', json.dumps(result))

    async def test_parallel_double_click_shares_one_submission(self):
        self.mode = 'blocked'
        challenge = await self.service.captcha('dream')
        first = asyncio.create_task(self.submit('dream', challenge))
        await self.register_started.wait()
        second = asyncio.create_task(self.submit('dream', challenge))
        await asyncio.sleep(0)
        self.register_release.set()
        self.assertEqual(await first, await second)
        self.assertEqual(self.post_count(), 1)

    async def test_used_ticket_or_request_id_cannot_be_repurposed(self):
        challenge = await self.service.captcha('dream')
        await self.submit('dream', challenge)
        with self.assertRaises(ValueError):
            await self.submit('dream', challenge, username='another-user')
        with self.assertRaises(ValueError):
            await self.submit('dream', challenge, requestId='new-request')
        another = await self.service.captcha('dream')
        with self.assertRaises(ValueError):
            await self.submit('dream', another, requestId=challenge['requestId'])
        self.assertEqual(self.post_count(), 1)

    async def test_outdated_and_unsupported_providers_stop_before_captcha(self):
        for provider in ('cs', 'wushuang'):
            self.assertFalse(self.service.capabilities(provider)['registration'])
            with self.assertRaises(GameError):
                await self.service.captcha(provider)
        self.mode = 'outdated'
        with self.assertRaises(GameError):
            await self.service.captcha('dream')
        self.assertEqual(len(self.calls), 1)

    async def test_cancellation_preserves_unknown_and_does_not_resend(self):
        self.mode = 'blocked'
        challenge = await self.service.captcha('dream')
        task = asyncio.create_task(self.submit('dream', challenge))
        await self.register_started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual((await self.submit('dream', challenge))['status'], 'unknown')
        self.assertEqual(self.post_count(), 1)
        self.register_release.set()

    async def test_http_api_to_native_registration_stops_at_receipt(self):
        from onboarding_routes import mount_onboarding_routes

        async def forbidden_save(*args):
            self.fail('registration must not verify or save a role')

        app = web.Application()
        mount_onboarding_routes(app, self.service, forbidden_save)
        async with TestClient(TestServer(app)) as client:
            response = await client.post('/api/onboarding/captcha', json={'provider': 'dianfeng'})
            self.assertEqual(response.status, 200)
            challenge = await response.json()
            form = dict(provider='dianfeng', username='fixture-user', password='transient-fixture-password',
                        confirmPassword='transient-fixture-password', ticket=challenge['ticket'],
                        code='1234', agentCode='user-code', requestId=challenge['requestId'])
            response = await client.post('/api/onboarding/register', json=form)
            receipt = await response.json()
            self.assertEqual(response.status, 200)
            self.assertEqual(receipt['status'], 'registered')
            self.assertFalse(receipt['roleVerified'])
            response = await client.post('/api/onboarding/register', json=form)
            self.assertEqual(await response.json(), receipt)
            self.assertEqual(self.post_count(), 1)
            self.assertEqual([row[2] for row in self.calls], ['/player-auth/api/client-version',
                             '/player-auth/api/captcha', '/player-auth/api/register'])


class CaptchaImageTest(unittest.TestCase):
    def test_passive_svg_and_png_only(self):
        self.assertEqual(_captcha_image(svg_image()), svg_image())
        for raw in [b'<svg><script/></svg>', b'<svg onload="alert(1)"/>',
                    b'<svg><foreignObject/></svg>', b'<svg><image href="https://example.com"/></svg>',
                    b'<!DOCTYPE svg [<!ENTITY x "bad">]><svg>&x;</svg>',
                    b'<svg><text fill="url(https://example.com)">x</text></svg>']:
            with self.subTest(raw=raw), self.assertRaises(GameError):
                _captcha_image(svg_image(raw))
        with self.assertRaises(GameError):
            _captcha_image('data:image/png;base64,' + base64.b64encode(b'not-png').decode())


if __name__ == '__main__':
    unittest.main()
