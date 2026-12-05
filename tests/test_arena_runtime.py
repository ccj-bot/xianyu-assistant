"""Public metadata resolver tests; no accounts or public network requests."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import arena_runtime as runtime
from game_client import GameError


def descriptor():
    return {'name': 'config', 'importBase': 'import', 'packs': {},
            'paths': {'0': ['config', 0]}, 'types': ['cc.JsonAsset'],
            'uuids': ['26a3f138-2ad4-4bf6-a00a-fee2d2544281'],
            'versions': {'import': [0, 'abc12']}}


def asset():
    return [[{'ConstantConf': {'arenaEnergy': 1007}, 'VersionConf': {'battleVersion': 11},
              'privateUnused': 'DO-NOT-PERSIST'}]]


def credentials(provider):
    return {'sessionProvider': provider, 'version': runtime.CLIENT_VERSION,
            'roleToken': 'SECRET-ROLE-TOKEN', 'auth': {'password': 'SECRET-PASSWORD'}}


def manifest(**changes):
    now = int(time.time() * 1000)
    value = {'battleVersion': 2050003, 'dataBundleVer': 'fixture-a',
             'bundleVers': {'codeVersion': '2.50.3'}, 'issuedAt': now - 1000,
             'expiresAt': now + 60000}
    value.update(changes)
    return {'payload': json.dumps(value), 'signature': 'public-signature-fixture'}


class ArenaRuntimeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        runtime._CACHE.clear()

    async def ws_read(self, reader):
        with patch.object(runtime, '_read_json', side_effect=reader):
            return await runtime.resolve_arena_runtime(credentials('wushuang'), 'wushuang')

    async def test_ws_declared_asset_and_short_cache_never_send_credentials(self):
        calls = []

        async def read(session, url, limit, **kwargs):
            calls.append((url, kwargs))
            if url == runtime.WS_CONFIG_URL:
                return {'androidNative': {'cdn': 'https://cdn.example', 'bundleVers': {'config': 'a1'}}}, 'metadata'
            if '/config.a1.json' in url:
                return descriptor(), 'descriptor'
            self.assertIn('/import/26/26a3f138-2ad4-4bf6-a00a-fee2d2544281.abc12.json', url)
            return asset(), 'asset-hash'

        first = await self.ws_read(read)
        self.assertEqual((first['battleVersion'], first['ticketItemId']), (11, 1007))
        self.assertEqual(first['sourceVersion'], 'a1')
        self.assertNotIn('SECRET', str(first) + str(calls))
        self.assertNotIn('DO-NOT-PERSIST', str(first))
        first['battleVersion'] = 999
        second = await self.ws_read(read)
        self.assertEqual(second['battleVersion'], 11)
        self.assertEqual(len(calls), 4)  # metadata refreshed, asset reused.
        key = next(iter(runtime._CACHE))
        runtime._CACHE[key] = (time.monotonic() - runtime.CACHE_SECONDS - 1,
                               runtime._CACHE[key][1])
        await self.ws_read(read)
        self.assertEqual(len(calls), 7)  # expired asset and descriptor refetched.

    async def test_metadata_version_change_discards_old_asset_cache(self):
        version = 'a1'
        imports = 0

        async def read(session, url, limit, **kwargs):
            nonlocal imports
            if url == runtime.WS_CONFIG_URL:
                return {'androidNative': {'cdn': 'https://cdn.example', 'bundleVers': {'config': version}}}, 'm'
            if '/config.' in url: return descriptor(), 'd'
            imports += 1
            value = asset()
            value[0][0]['VersionConf']['battleVersion'] = imports
            return value, 'a'

        self.assertEqual((await self.ws_read(read))['battleVersion'], 1)
        version = 'a2'
        self.assertEqual((await self.ws_read(read))['battleVersion'], 2)
        self.assertEqual(len(runtime._CACHE), 1)

    async def test_cs_manifest_uses_local_static_ticket_identity(self):
        reader = AsyncMock(return_value=(manifest(), 'manifest-hash'))
        with patch.object(runtime, '_read_json', reader):
            value = await runtime.resolve_arena_runtime(credentials('cs'), 'cs')
        self.assertEqual((value['battleVersion'], value['ticketItemId']), (2050003, 1007))
        self.assertIs(value['signatureVerified'], False)
        self.assertIn('providers.cs.items.1007', value['ticketSource'])
        call = reader.call_args
        self.assertEqual(call.kwargs, {'method': 'POST', 'headers': {'X-Native-Manifest': '1'}})
        self.assertNotIn('SECRET', str(call))

    async def test_wrong_provider_version_or_cs_origin_refused_before_network(self):
        for provider, value in (('dream', credentials('dream')),
                                ('cs', credentials('wushuang')),
                                ('wushuang', {'sessionProvider': 'wushuang', 'version': 'unknown'}),
                                ('cs', {**credentials('cs'), 'url': 'ws://other.example/agent'})):
            reader = AsyncMock()
            with self.subTest(provider=provider), patch.object(runtime, '_read_json', reader):
                with self.assertRaises(GameError):
                    await runtime.resolve_arena_runtime(value, provider)
                reader.assert_not_awaited()

    async def test_cs_stale_manifest_and_wrong_native_version_refused(self):
        for envelope in (manifest(expiresAt=1), manifest(bundleVers={'codeVersion': 'other'}),
                         manifest(battleVersion=True), manifest(battleVersion=10 ** 1000)):
            with patch.object(runtime, '_read_json', AsyncMock(return_value=(envelope, 'h'))):
                with self.assertRaises(GameError) as caught:
                    await runtime.resolve_arena_runtime(credentials('cs'), 'cs')
                self.assertEqual(caught.exception.kind, 'arena_runtime')

    async def test_ambiguous_or_non_public_metadata_cannot_resolve(self):
        for cdn in ('http://127.0.0.1', 'http://localhost', 'https://user:secret@example.com'):
            reader = AsyncMock(return_value=({'androidNative': {'cdn': cdn, 'bundleVers': {'config': 'a'}}}, 'm'))
            with patch.object(runtime, '_read_json', reader), self.assertRaises(GameError):
                await runtime.resolve_arena_runtime(credentials('wushuang'), 'wushuang')
        value = descriptor(); value['paths']['1'] = ['config', 0]
        with self.assertRaises(GameError): runtime._declared_asset(value, 'https://cdn.example/remote/config')
        with self.assertRaises(GameError): runtime._tables([asset(), asset()])

    async def test_streamed_body_limit_and_redirect_are_enforced(self):
        class Content:
            async def iter_chunked(self, size):
                yield b'[' * 20
                yield b']' * 20

        class Response:
            status = 200
            content = Content()
            async def __aenter__(self): return self
            async def __aexit__(self, *_): pass

        class Session:
            def request(self, method, url, **kwargs):
                self.kwargs = kwargs
                return Response()

        session = Session()
        with self.assertRaises(GameError):
            await runtime._read_json(session, 'https://public.example/a', 25)
        self.assertIs(session.kwargs['allow_redirects'], False)


if __name__ == '__main__':
    unittest.main()
