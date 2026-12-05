"""Panel -> SessionHub -> Runner integration with entirely local fixtures."""
from __future__ import annotations

import asyncio
from copy import deepcopy
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from aiohttp.test_utils import TestClient, TestServer

from app import make_app
from daily_plans import daily_plan
from game_client import GameError
from session_hub import SessionHub
from storage import Store


GAME_NAMES = {'cs': '创世', 'wushuang': '无双', 'dream': '梦想'}
ROLE_IDS = {'cs': 101, 'wushuang': 202, 'dream': 303}
PASSWORDS = {p: p + '-RAW-PASSWORD-NEVER-PERSIST' for p in GAME_NAMES}


def credentials(provider):
    if provider == 'cs':
        base, sid = 'http://game.xyzw.rest', 1
        auth = {'gameId': 'xyzwprod', 'id': 'cs-uid', 'uniqueId': 'cs-uid',
                'time': '123', 'sign': 'CS-SIGN-NEVER-RETURN'}
    elif provider == 'wushuang':
        base, sid = 'http://47.107.106.63:8112', 2101
        auth = {'captcha_token': '', 'time': 123, 'uniqueId': 'ws-uid',
                'sign': 'WS-SIGN-NEVER-RETURN'}
    else:
        base, sid = 'http://202.189.8.250:28080', 27001
        auth = {'account': 'dream-account', 'authTicket': 'DREAM-TICKET-NEVER-RETURN',
                'serverId': sid, 'serverUrl': base, 'region': '离线梦想区',
                'ip': '202.189.8.250', 'port': '28080'}
    result = {'url': base.replace('http:', 'ws:') + '/agent',
              'roleToken': provider + '-ROLE-TOKEN-NEVER-RETURN', 'encoding': 'x',
              'version': '202607141130' if provider == 'dream' else '2.50.3-native',
              'connVer': 0, 'frameSize': 0, 'extras': {'lang': 'chinese'},
              'signing': provider == 'dream', 'auth': auth, 'serverId': sid,
              'deviceId': provider + '-DEVICE-NOT-FOR-API'}
    if provider != 'cs':
        result.update({'sessionProvider': provider, 'baseUrl': base})
        result['zoneId' if provider == 'wushuang' else 'regionId'] = 1878 if provider == 'wushuang' else 27001
    return result


class AdapterFixture:
    def __init__(self, provider):
        self.provider = provider
        self.captcha_count = 0
        self.login_calls = []
        self.refresh_calls = []
        self.ticket = None

    async def captcha(self):
        self.captcha_count += 1
        self.ticket = 'LOCAL-CAPTCHA-' + str(self.captcha_count)
        return {'ticket': self.ticket, 'image': 'data:image/png;base64,LOCAL-FIXTURE'}

    async def discover(self):
        if self.provider == 'wushuang':
            return {'cdn': 'PUBLIC-ROUTE-NOT-FOR-PANEL', 'zones': [
                {'id': 1878, 'name': '离线无双区', 'addr': 'ROUTE-MUST-NOT-LEAK',
                 'authUrl': 'AUTH-ROUTE-MUST-NOT-LEAK'}]}
        return {'authBase': 'PUBLIC-AUTH-BASE-NOT-FOR-PANEL', 'regions': [
            {'regionId': 27001, 'serverId': 27001, 'groupName': '离线战区',
             'serverName': '离线梦想区', 'serverUrl': 'ROUTE-MUST-NOT-LEAK'}]}

    async def login(self, username, password, *args):
        if username != self.provider + '-account' or password != PASSWORDS[self.provider]:
            raise AssertionError('normal login arguments did not reach the selected adapter')
        if self.provider == 'cs' and (len(args) != 3 or args[:2] != (self.ticket, '1234')):
            raise AssertionError('CAPTCHA ticket did not reach the same 创世 adapter instance')
        if self.provider == 'wushuang' and args != (1878, 2101):
            raise AssertionError('zone and optional existing server were not passed through')
        if self.provider == 'dream' and args != (27001,):
            raise AssertionError('selected dream region was not passed through')
        self.login_calls.append((username, args))
        return credentials(self.provider)

    async def refresh(self, value):
        if value.get('sessionProvider') != self.provider:
            raise AssertionError('cross-provider refresh')
        if value['auth'] != credentials(self.provider)['auth']:
            raise AssertionError('normal refresh metadata was lost')
        self.refresh_calls.append(value['sessionProvider'])
        return {**value, 'roleToken': self.provider + '-REFRESHED-TOKEN-NEVER-RETURN'}


class FixtureClient:
    def __init__(self, value, factory_kind, observations):
        self.value = deepcopy(value)
        self.factory_kind = factory_kind
        self.observations = observations

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        pass

    async def request(self, command, params):
        provider = self.value['sessionProvider']
        expected_version = '202607141130' if provider == 'dream' else '2.50.3-native'
        expected = {'platform': 'hortor', 'platformExt': 'h5' if provider == 'wushuang' else 'mix',
                    'inviteUid': 0, 'clientVersion': expected_version, 'scene': ''}
        if command == 'role_getroleinfo':
            if params != expected:
                raise AssertionError('wrong provider role parameters')
        elif not any(command == cmd and params == allowed
                     for cmd, _, allowed in daily_plan(provider)):
            raise AssertionError('wrong provider daily command or parameters')
        if self.value['encoding'] != ('lx' if provider == 'wushuang' else 'x'):
            raise AssertionError('wrong provider wire encoding')
        if self.value['signing'] is not (provider == 'dream'):
            raise AssertionError('provider packet-signature setting was lost')
        if self.factory_kind != ('dream' if provider == 'dream' else 'game'):
            raise AssertionError('wrong client factory')
        self.observations.append({'provider': provider, 'factory': self.factory_kind,
                                  'command': command, 'params': dict(params)})
        # Model observed rejections without converting them into successful
        # rewards. The runner should continue and verify the role afterwards.
        if provider == 'dream' and command == 'mail_claimallattachment' and params == {'category': 4}:
            raise GameError('rejected', 1)
        if provider == 'wushuang' and command == 'legion_signin':
            raise GameError('rejected', 2300190)
        return {'role': {'roleId': ROLE_IDS[provider], 'name': '离线' + GAME_NAMES[provider], 'level': 1}}


class ProviderIntegrationTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(__file__).resolve().parents[1]
        workspace = root.parent.parent if root.parent.name == 'outputs' else root
        (workspace / 'work').mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(prefix='provider-integration-', dir=workspace / 'work')
        self.store = Store(self.tmp.name)
        self.adapters = {p: AdapterFixture(p) for p in GAME_NAMES}
        self.observations = []
        self.hub = SessionHub(cs_login=self.adapters['cs'], wushuang_login=self.adapters['wushuang'],
                   dream_login=self.adapters['dream'],
                   game_client_factory=lambda c: FixtureClient(c, 'game', self.observations),
                   dream_client_factory=lambda c: FixtureClient(c, 'dream', self.observations))
        allowed_hosts = set()
        self.app = make_app(self.tmp.name, {'127.0.0.1'}, allowed_hosts, store=self.store, session_hub=self.hub)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        allowed_hosts.add(self.client.server.host + ':' + str(self.client.server.port))

    async def asyncTearDown(self):
        await self.client.close()
        self.tmp.cleanup()

    async def idle(self):
        tasks = list(self.app['runner'].tasks.values())
        if tasks:
            await asyncio.wait_for(asyncio.gather(*tasks), 8)

    async def normal_login(self, provider):
        payload = {'label': GAME_NAMES[provider] + '测试', 'group': '离线组',
                   'username': provider + '-account', 'password': PASSWORDS[provider]}
        if provider == 'cs':
            response = await self.client.post('/api/login/captcha', json={})
            self.assertEqual(response.status, 200)
            payload.update({'ticket': (await response.json())['ticket'], 'captcha': '1234', 'serverId': 1})
            path = '/api/login/chuangshi'
        elif provider == 'wushuang':
            payload.update({'zoneId': 1878, 'serverId': 2101})
            path = '/api/login/wushuang'
        else:
            payload['regionId'] = 27001
            path = '/api/login/dream'
        response = await self.client.post(path, json=payload)
        body = await response.json()
        self.assertEqual(response.status, 200, body)
        self.assertEqual(set(body), {'id', 'job_id'})
        await self.idle()
        row = self.store.account(body['id'])
        self.assertEqual(row['state'], 'verified')
        self.assertEqual(row['summary']['roleId'], str(ROLE_IDS[provider]))
        job = self.store.rows('SELECT state FROM jobs WHERE id=?', (body['job_id'],))[0]
        self.assertEqual(job['state'], 'done')
        return body['id']

    async def test_three_normal_routes_probe_correct_provider_and_keep_secrets_off_disk_and_api(self):
        for provider in GAME_NAMES:
            with self.subTest(provider=provider):
                account_id = await self.normal_login(provider)
                saved = self.store.account(account_id)['credentials']
                self.assertEqual(saved['sessionProvider'], provider)
                self.assertEqual(saved['auth'], credentials(provider)['auth'])
                self.assertNotIn(PASSWORDS[provider], json.dumps(saved))
        self.assertIs(self.app['login'], self.adapters['cs'])
        self.assertIs(self.app['session_hub'], self.hub)
        self.assertEqual(self.adapters['cs'].captcha_count, 1)
        self.assertEqual([o['provider'] for o in self.observations], ['cs', 'wushuang', 'dream'])
        self.assertTrue(all(not adapter.refresh_calls for adapter in self.adapters.values()))
        secrets = list(PASSWORDS.values()) + [
            'CS-SIGN-NEVER-RETURN', 'WS-SIGN-NEVER-RETURN', 'DREAM-TICKET-NEVER-RETURN']
        for p in GAME_NAMES:
            secrets += [p + '-ROLE-TOKEN-NEVER-RETURN', p + '-REFRESHED-TOKEN-NEVER-RETURN']
        for path in ('/api/state', '/api/health'):
            response = await self.client.get(path)
            self.assertEqual(response.status, 200)
            raw = await response.text()
            for secret in secrets:
                self.assertNotIn(secret, raw)
        state = await (await self.client.get('/api/state')).json()
        for account in state['accounts']:
            self.assertNotIn('credentials', account)
            self.assertNotIn('secret', account)
        for file in Path(self.tmp.name).iterdir():
            if file.is_file():
                content = file.read_bytes()
                for secret in secrets:
                    self.assertNotIn(secret.encode(), content)

    async def test_region_api_only_exposes_ids_and_names(self):
        for provider in ('wushuang', 'dream'):
            response = await self.client.get('/api/login/regions', params={'provider': provider})
            self.assertEqual(response.status, 200)
            body = await response.json()
            self.assertEqual(set(body), {'provider', 'regions'})
            self.assertEqual(body['provider'], provider)
            self.assertEqual(len(body['regions']), 1)
            self.assertEqual(set(body['regions'][0]), {'id', 'name'})
            self.assertNotIn('MUST-NOT-LEAK', json.dumps(body))

    async def test_batch_probe_refreshes_cs_and_ws_once_and_uses_existing_dream_role_token(self):
        accounts = [await self.normal_login(p) for p in GAME_NAMES]
        response = await self.client.post('/api/jobs', json={'action': 'probe', 'accounts': accounts})
        self.assertEqual(response.status, 200)
        job = (await response.json())['id']
        await self.idle()
        self.assertEqual(self.store.rows('SELECT state FROM jobs WHERE id=?', (job,))[0]['state'], 'done')
        for provider, adapter in self.adapters.items():
            self.assertEqual(adapter.refresh_calls, [] if provider == 'dream' else [provider])
        self.assertEqual(len(self.observations), 6)

    async def test_three_daily_plans_are_allowed_and_rejections_remain_partial(self):
        for provider, path in [('cs', '/api/jobs'), ('wushuang', '/api/tasks'), ('dream', '/api/jobs')]:
            account_id = await self.normal_login(provider)
            before = len(self.observations)
            payload = ({'action': 'daily', 'accounts': [account_id]} if path == '/api/jobs'
                       else {'kind': 'daily', 'accountIds': [account_id]})
            response = await self.client.post(path, json=payload)
            body = await response.json()
            self.assertEqual(response.status, 200, body)
            job_id = body['id']
            await self.idle()
            expected_state = 'done' if provider == 'cs' else 'partial'
            self.assertEqual(self.store.rows('SELECT state FROM jobs WHERE id=?', (job_id,))[0]['state'], expected_state)
            item = self.store.rows('SELECT state,note FROM items WHERE job_id=?', (job_id,))[0]
            self.assertEqual(item['state'], expected_state)
            self.assertIn('角色复核通过', item['note'])
            row = self.store.account(account_id)
            self.assertEqual(row['state'], 'verified')
            actual = self.observations[before:]
            self.assertTrue(all(o['provider'] == provider for o in actual))
            self.assertEqual([o['command'] for o in actual], ['role_getroleinfo',
                *(command for command, _, _ in daily_plan(provider)), 'role_getroleinfo'])
            self.assertEqual([o['params'] for o in actual[1:-1]],
                             [params for _, _, params in daily_plan(provider)])
            if provider != 'cs':
                messages = [r['message'] for r in self.store.rows('SELECT message FROM events WHERE job_id=?', (job_id,))]
                self.assertTrue(any(('2300190' if provider == 'wushuang' else '（1）') in m for m in messages))
        self.assertEqual(self.adapters['dream'].refresh_calls, [])

    async def test_unknown_provider_daily_is_rejected_without_contacting_a_client(self):
        account_id = self.store.save_account('未知端', '未知', '离线组',
            {'sessionProvider': 'unknown', 'roleToken': 'UNKNOWN-FIXTURE'}, 'unknown-fixture')
        self.store.mark_account(account_id, 'verified', {'roleId': '404'})
        before = len(self.observations)
        with self.assertRaises(ValueError):
            self.app['runner'].create('daily', [account_id])
        for path, payload in [('/api/jobs', {'action': 'daily', 'accounts': [account_id]}),
                              ('/api/tasks', {'kind': 'daily', 'accountIds': [account_id]})]:
            response = await self.client.post(path, json=payload)
            self.assertEqual(response.status, 400)
        self.assertEqual(len(self.observations), before)

    async def test_import_selection_keeps_provider_and_never_refreshes_role_token_only_sessions(self):
        for provider, game in GAME_NAMES.items():
            response = await self.client.post('/api/accounts', json={
                'label': game + '导入', 'group': '离线导入', 'game': game,
                'url': 'ws://fixture.example/' + 'agent?e=xtm',
                'roleToken': provider + '-IMPORTED-TOKEN-NEVER-RETURN'})
            self.assertEqual(response.status, 200)
            account_id = (await response.json())['id']
            response = await self.client.post('/api/jobs', json={'action': 'probe', 'accounts': [account_id]})
            self.assertEqual(response.status, 200)
            await self.idle()
            row = self.store.account(account_id)
            self.assertEqual(row['state'], 'verified')
            self.assertEqual(row['credentials']['sessionProvider'], provider)
            self.assertNotIn('auth', row['credentials'])
        self.assertTrue(all(not adapter.refresh_calls for adapter in self.adapters.values()))


if __name__ == '__main__':
    unittest.main()
