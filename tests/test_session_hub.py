"""Provider dispatch plus real local WebSocket contracts, no game accounts."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
import unittest
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from dream_session import DreamClient, DreamLogin
from game_client import GameClient, GameError
from login import Login
from protocol import decode, wire_decode, wire_encode
from session_hub import SessionHub
from wushuang_login import WushuangLogin


class RefreshSpy:
    def __init__(self, provider):
        self.provider = provider
        self.calls = []

    async def refresh(self, credentials):
        self.calls.append(dict(credentials))
        return {**credentials, 'roleToken': self.provider + '-refreshed-fixture'}


class HubShapeTest(unittest.TestCase):
    def test_default_instances_and_actual_client_classes(self):
        hub = SessionHub()
        self.assertIsInstance(hub.cs_login, Login)
        self.assertIsInstance(hub.wushuang_login, WushuangLogin)
        self.assertIsInstance(hub.dream_login, DreamLogin)
        for provider in ('cs', 'wushuang', 'dream'):
            with self.subTest(provider=provider):
                data = {'sessionProvider': provider, 'url': 'ws://example.com/agent', 'roleToken': 'fixture'}
                client = hub.client(data)
                self.assertIs(type(client), DreamClient if provider == 'dream' else GameClient)
                self.assertEqual(client.credentials['encoding'], 'lx' if provider == 'wushuang' else 'x')
                self.assertIs(client.credentials['signing'], provider == 'dream')
                self.assertNotIn('encoding', data)
        self.assertEqual(hub.client({'roleToken': 'legacy'}).credentials['sessionProvider'], 'cs')
        self.assertEqual(hub.client({'sessionProvider': 'dream', 'roleToken': 'fixture'}).allowed_commands,
                         {'role_getroleinfo'})

    def test_provider_specific_role_parameters_and_stored_version(self):
        hub = SessionHub()
        for provider, ext in [('cs', 'mix'), ('wushuang', 'h5'), ('dream', 'mix')]:
            credentials = {'sessionProvider': provider, 'roleParams': {'clientVersion': 'verified-fixture-version'}}
            params = hub.role_params(credentials)
            self.assertEqual(params, {'platform': 'hortor', 'platformExt': ext, 'inviteUid': 0,
                                     'clientVersion': 'verified-fixture-version', 'scene': ''})
            params['clientVersion'] = 'caller-change'
            self.assertEqual(credentials['roleParams']['clientVersion'], 'verified-fixture-version')
        dream = hub.client({'sessionProvider': 'dream', 'roleToken': 'fixture',
                            'roleParams': {'clientVersion': 'verified-fixture-version'}})
        self.assertEqual(dream.credentials['clientVersion'], 'verified-fixture-version')
        with self.assertRaises(GameError):
            hub.role_params({'sessionProvider': 'wushuang', 'roleParams': {'platformExt': 'mix'}})
        with self.assertRaises(GameError):
            hub.client({'sessionProvider': 'unknown', 'roleToken': 'fixture'})


class HubPreparationTest(unittest.TestCase):
    def test_dream_normal_auth_route_and_signature_survive_without_form_password(self):
        hub = SessionHub()
        auth = {'account': 'fixture-user', 'authTicket': 'fixture-ticket', 'serverId': 27001,
                'serverUrl': 'http://202.189.8.250:28080', 'region': '梦想离线区',
                'ip': '202.189.8.250', 'port': '28080'}
        data = {'sessionProvider': 'dream', 'url': 'ws://202.189.8.250:28080/agent',
                'roleToken': 'fixture-token', 'auth': auth, 'regionId': 27001, 'serverId': 27001,
                'baseUrl': 'http://202.189.8.250:28080', 'deviceId': 'fixture-device',
                'regionName': '离线战区 · 梦想离线区',
                'clientVersion': 'fixture-version', 'signing': True, 'extras': {'lang': 'chinese'},
                'password': 'must-never-be-stored', 'label': 'UI-only'}
        credentials, fingerprint = hub.prepare_session(data, 'dream')
        self.assertEqual(credentials['auth'], auth)
        self.assertIsNot(credentials['auth'], auth)
        for key in ('baseUrl', 'regionId', 'regionName', 'serverId', 'deviceId'):
            self.assertEqual(credentials[key], data[key])
        self.assertIs(credentials['signing'], True)
        self.assertEqual(credentials['roleParams']['clientVersion'], 'fixture-version')
        self.assertEqual(len(fingerprint), 64)
        self.assertNotIn('password', credentials)
        self.assertNotIn('label', credentials)
        self.assertEqual(credentials['extras'], {'lang': 'chinese'})

    def test_cs_and_wushuang_normal_auth_metadata_survive(self):
        hub = SessionHub()
        fixtures = [
            ('cs', {'url': 'ws://game.xyzw.rest/agent', 'roleToken': 'fixture-cs',
                    'auth': {'gameId': 'xyzwprod', 'id': 'fixture-user', 'uniqueId': 'fixture-user',
                             'time': '123', 'sign': 'fixture-sign'}, 'deviceId': 'cs-device', 'serverId': 1}),
            ('wushuang', {'url': 'ws://47.107.106.63:8112/agent', 'roleToken': 'fixture-ws',
                    'sessionProvider': 'wushuang', 'auth': {'captcha_token': '', 'time': 123,
                             'uniqueId': 'fixture-user', 'sign': 'fixture-sign'},
                    'deviceId': 'ws-device', 'serverId': 2101, 'zoneId': 1878, 'zoneName': '离线无双区',
                    'baseUrl': 'http://47.107.106.63:8112'})]
        for provider, data in fixtures:
            with self.subTest(provider=provider):
                credentials, _ = hub.prepare_session(data, provider)
                self.assertEqual(credentials['auth'], data['auth'])
                self.assertEqual(credentials['deviceId'], data['deviceId'])
                if provider == 'wushuang':
                    self.assertEqual(credentials['zoneName'], data['zoneName'])
                self.assertIs(credentials['signing'], False)
                self.assertEqual(credentials['encoding'], 'lx' if provider == 'wushuang' else 'x')
                self.assertEqual(credentials['roleParams']['platformExt'], 'h5' if provider == 'wushuang' else 'mix')

    def test_explicit_import_provider_controls_transport_despite_url_encoding(self):
        hub = SessionHub()
        token = {'roleToken': 'imported-fixture'}
        for provider, expected in [('cs', 'x'), ('wushuang', 'lx'), ('dream', 'x')]:
            url = 'ws://example.com/agent?' + urlencode({'p': json.dumps(token),
                                 'e': 'xtm', 'lang': 'chinese', 'perMessageDeflate': '0'})
            credentials, fingerprint = hub.prepare_session({'url': url}, provider)
            self.assertEqual(credentials['sessionProvider'], provider)
            self.assertEqual(credentials['encoding'], expected)
            self.assertEqual(credentials['url'], 'ws://example.com/agent')
            self.assertEqual(credentials['roleToken'], 'imported-fixture')
            self.assertIs(credentials['signing'], provider == 'dream')
            self.assertNotIn('auth', credentials)
            self.assertEqual(len(fingerprint), 64)

    def test_conflicting_provider_ticket_route_and_token_are_rejected(self):
        hub = SessionHub()
        base = {'url': 'ws://example.com/agent', 'roleToken': 'fixture-token'}
        cases = [({**base, 'sessionProvider': 'dream'}, 'wushuang'),
                 ({**base, 'signing': 'dream-v1'}, 'cs'),
                 ({**base, 'auth': {'account': 'fixture', 'authTicket': 'fixture-ticket'}}, 'cs'),
                 ({**base, 'regionId': 1}, 'wushuang'),
                 ({**base, 'baseUrl': 'http://different.example'}, 'wushuang'),
                 ({**base, 'url': base['url'] + '?' + urlencode({'p': json.dumps({'roleToken': 'other-token'})})}, 'cs')]
        for data, provider in cases:
            with self.subTest(provider=provider, fields=sorted(data)):
                with self.assertRaises(ValueError):
                    hub.prepare_session(data, provider)

    def test_extras_cannot_override_encoding_or_connection_payload(self):
        hub = SessionHub()
        for extras in ({'e': 'lx'}, {'p': 'injected'}, {'lang': ['chinese']}):
            with self.assertRaises(ValueError):
                hub.prepare_session({'url': 'ws://example.com/agent', 'roleToken': 'fixture', 'extras': extras}, 'cs')
        with self.assertRaises(ValueError):
            hub.prepare_session({'url': 'ws://example.com/agent?lang=other', 'roleToken': 'fixture',
                                 'extras': {'lang': 'chinese'}}, 'cs')


class HubRefreshTest(unittest.IsolatedAsyncioTestCase):
    async def test_refresh_dispatch_and_legacy_cs_never_use_another_provider(self):
        adapters = {name: RefreshSpy(name) for name in ('cs', 'wushuang', 'dream')}
        hub = SessionHub(cs_login=adapters['cs'], wushuang_login=adapters['wushuang'], dream_login=adapters['dream'])
        for provider in ('cs', 'wushuang', 'dream'):
            credentials = {'sessionProvider': provider, 'auth': {'fixture': 'signed-info'}, 'roleToken': 'old'}
            result = await hub.refresh(credentials)
            self.assertEqual(result['roleToken'], provider + '-refreshed-fixture')
            self.assertEqual(result['sessionProvider'], provider)
            self.assertEqual(credentials['roleToken'], 'old')
            self.assertEqual(result['roleParams']['platformExt'], 'h5' if provider == 'wushuang' else 'mix')
        legacy = await hub.refresh({'auth': {'fixture': 'signed-info'}, 'roleToken': 'legacy-old'})
        self.assertEqual(legacy['sessionProvider'], 'cs')
        self.assertEqual([len(adapters[p].calls) for p in ('cs', 'wushuang', 'dream')], [2, 1, 1])

    async def test_imported_sessions_skip_all_refresh_and_unknown_auth_stops(self):
        spy = RefreshSpy('must-not-run')
        hub = SessionHub(cs_login=spy, wushuang_login=spy, dream_login=spy)
        for provider in ('cs', 'wushuang', 'dream', 'future-provider'):
            imported = {'sessionProvider': provider, 'roleToken': 'imported-fixture'}
            self.assertEqual(await hub.refresh(imported), imported)
            self.assertEqual(await hub.refresh({**imported, 'auth': {}}), {**imported, 'auth': {}})
        with self.assertRaises(GameError):
            await hub.refresh({'sessionProvider': 'future-provider', 'auth': {'fixture': 1}})
        self.assertEqual(spy.calls, [])

    async def test_refresh_cannot_change_provider_or_return_empty_token(self):
        class CrossProvider:
            async def refresh(self, credentials):
                return {'sessionProvider': 'cs', 'roleToken': 'wrong-fixture'}
        hub = SessionHub(wushuang_login=CrossProvider())
        with self.assertRaises(GameError):
            await hub.refresh({'sessionProvider': 'wushuang', 'auth': {'fixture': 1}, 'roleToken': 'old'})
        class EmptyToken:
            async def refresh(self, credentials):
                return {'roleToken': ''}
        hub = SessionHub(cs_login=EmptyToken())
        with self.assertRaises(GameError):
            await hub.refresh({'auth': {'fixture': 1}, 'roleToken': 'old'})


class HubWireTest(unittest.IsolatedAsyncioTestCase):
    async def test_all_three_providers_reach_the_local_server_with_their_real_wire_profiles(self):
        received = []
        async def game(request):
            connection = json.loads(request.query['p'])
            provider = connection['roleToken']
            expected_encoding = 'lx' if provider == 'wushuang' else 'x'
            self.assertEqual(request.query['e'], expected_encoding)
            self.assertEqual('version' in connection, provider != 'dream')
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for message in ws:
                if message.type != aiohttp.WSMsgType.BINARY or len(message.data) <= 1:
                    continue
                packet = wire_decode(message.data)
                self.assertEqual(packet['cmd'], 'role_getroleinfo')
                params = decode(packet['body'])
                self.assertEqual(params['platformExt'], 'h5' if provider == 'wushuang' else 'mix')
                self.assertEqual(params['clientVersion'], provider + '-fixture-version')
                if provider == 'dream':
                    digest = hashlib.md5(packet['body']).hexdigest()
                    material = (provider + '|role_getroleinfo|' + str(packet['seq']) + '|'
                                + str(packet['time']) + '|' + digest + '|xianyu-ws-packet-sign-v1')
                    self.assertEqual(packet['sign'], hashlib.md5(material.encode()).hexdigest())
                else:
                    self.assertNotIn('sign', packet)
                received.append(provider)
                await ws.send_bytes(wire_encode({'cmd': 'role_getroleinforesp', 'resp': packet['seq'],
                                  'seq': 1, 'code': 0, 'body': {'role': {'roleId': 42}}}, expected_encoding))
            return ws
        app = web.Application()
        app.router.add_get('/agent', game)
        async with TestServer(app) as server:
            hub = SessionHub(game_client_factory=lambda c: GameClient(c, connector=aiohttp.TCPConnector()),
                             dream_client_factory=lambda c: DreamClient(c, connector=aiohttp.TCPConnector()))
            for provider in ('cs', 'wushuang', 'dream'):
                credentials = {'url': str(server.make_url('/agent')).replace('http:', 'ws:'),
                               'sessionProvider': provider, 'roleToken': provider,
                               # Deliberately stale transport metadata must not override the provider.
                               'encoding': 'x' if provider == 'wushuang' else 'lx', 'signing': False,
                               'roleParams': {'clientVersion': provider + '-fixture-version'}}
                async with hub.client(credentials) as client:
                    response = await client.request('role_getroleinfo', hub.role_params(credentials))
                    self.assertEqual(response['role']['roleId'], 42)
        self.assertEqual(received, ['cs', 'wushuang', 'dream'])


if __name__ == '__main__':
    unittest.main()
