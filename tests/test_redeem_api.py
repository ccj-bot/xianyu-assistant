"""Provider code-bank HTTP contract with real SQLite and loopback traffic only.

The fixture hub refuses every login/game connection. Saving code candidates is
configuration only; these tests neither redeem codes nor infer their validity.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from aiohttp.test_utils import TestClient, TestServer

from app import make_app

from storage import Store


TOKEN = 'OFFLINE-REDEEM-TOKEN-NEVER-RETURN'
AUTH = 'OFFLINE-REDEEM-AUTH-NEVER-RETURN'
FINGERPRINT = 'offline-redeem-private-fingerprint'
DEFAULTS = {
    'dianfeng': [],
    'cs': ['kq' + str(i).zfill(3) for i in range(1, 11)] + ['cs001'],
    'wushuang': [],
    'dream': ['VIP666', 'VIP888', 'VIP999', 'qixi520', 'ycbc111', 'mx555',
              '吃月饼', '中秋快乐', '梦想牛逼', '团团圆圆', '高级房卡', '我是彩蛋18866',
              '国庆快乐', '国庆快乐2', '国庆快乐3', '国庆快乐4', '国庆七天乐12138',
              '与天同庆', '交出太乙，饶你不死！', 'VIP001', '跪谢166'],
}


class NeverGameHub:
    def __init__(self):
        self.cs_login = object()
        self.calls = []

    def _refuse(self, method):
        self.calls.append(method)
        raise AssertionError('Code-bank APIs must not open game/login connections')

    def client(self, *args, **kwargs):
        return self._refuse('client')

    def redeem_client(self, *args, **kwargs):
        return self._refuse('redeem_client')

    def assets_client(self, *args, **kwargs):
        return self._refuse('assets_client')

    def prepare_session(self, *args, **kwargs):
        return self._refuse('prepare_session')


class NeverGameRunner:
    def __init__(self, store, *, session_hub):
        self.calls = []

    async def scheduler(self):
        await asyncio.Event().wait()

    async def close(self):
        pass

    def create(self, *args, **kwargs):
        self.calls.append('create')
        raise AssertionError('Saving candidates must not create a game job')


class RedeemApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        workspace = ROOT.parent.parent if ROOT.parent.name == 'outputs' else ROOT
        (workspace / 'work').mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix='redeem-api-', dir=workspace / 'work')
        self.store = Store(self.temp.name)
        self.accounts = {}
        for offset, (provider, game) in enumerate((('cs', '创世'), ('wushuang', '无双'), ('dream', '梦想'))):
            account = self.store.save_account('离线' + game, game, '离线分组',
                {'url': 'ws://offline.invalid/agent', 'sessionProvider': provider,
                 'roleToken': TOKEN + provider, 'auth': {'fixtureSign': AUTH}, 'serverId': 1},
                FINGERPRINT + provider)
            self.store.mark_account(account, 'verified',
                {'roleId': str(101 + offset), 'serverId': 1, 'name': '离线角色', 'sessionProvider': provider})
            self.accounts[provider] = account
        self.follow = {'ownRoleId': '101', 'leaderRoleId': '901', 'speed': True}
        self.store.set_setting('follow:' + self.accounts['cs'], self.follow)
        await self.start_app()

    async def start_app(self):
        self.hub, self.peers, self.hosts = NeverGameHub(), {'127.0.0.1'}, set()
        self.app = make_app(self.temp.name, self.peers, self.hosts, store=self.store,
                            runner_factory=NeverGameRunner, session_hub=self.hub)
        self.runner = self.app['runner']
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.host = self.client.server.host + ':' + str(self.client.server.port)
        self.hosts.add(self.host)

    async def asyncTearDown(self):
        try:
            await self.client.close()
        finally:
            self.temp.cleanup()

    def snapshot(self):
        return {table: self.store.rows('SELECT * FROM ' + table + ' ORDER BY rowid')
                for table in ('accounts', 'jobs', 'items', 'settings', 'events')}

    async def books(self):
        response = await self.client.get('/api/redeem-codes')
        self.assertEqual(response.status, 200, await response.text())
        body = await response.json()
        self.assertEqual(set(body), {'codes'})
        self.assertEqual(set(body['codes']), {'cs', 'wushuang', 'dream','dianfeng'})
        for codes in body['codes'].values():
            self.assertIs(type(codes), list)
            self.assertTrue(all(isinstance(code, str) for code in codes))
        return body['codes']

    async def state(self):
        response = await self.client.get('/api/state')
        self.assertEqual(response.status, 200, await response.text())
        return await response.json()

    async def post(self, provider='cs', codes=None, *, headers=None):
        return await self.client.post('/api/redeem-codes',
            json={'provider': provider, 'codes': ['fixture001'] if codes is None else codes}, headers=headers)

    def assert_offline(self):
        self.assertEqual(self.hub.calls, [])
        self.assertEqual(self.runner.calls, [])

    async def assert_refused(self, payload, *, status=400):
        before = self.snapshot()
        # aiohttp's json=None means no JSON body; send a literal JSON null too.
        response = await self.client.post('/api/redeem-codes', data=json.dumps(payload),
            headers={'Content-Type': 'application/json'})
        self.assertEqual(response.status, status, await response.text())
        if status == 400:
            self.assertIsInstance((await response.json()).get('error'), str)
        self.assertEqual(self.snapshot(), before)
        self.assert_offline()

    async def test_defaults_and_state_expose_all_four_independent_candidate_banks(self):
        self.assertEqual(await self.books(), DEFAULTS)
        state = await self.state()
        self.assertEqual(state['redeemCodes'], DEFAULTS)
        self.assertEqual(state['redemptions'], {})
        self.assertEqual((len(state['redeemCodes']['cs']), len(state['redeemCodes']['dream'])), (11, 21))
        self.assert_offline()

    async def test_save_each_provider_changes_only_its_bank_and_returns_all_banks(self):
        expected = await self.books()
        for provider, candidates in (('cs', ['CS-only']), ('dream', ['梦想专用，保留！']),
                                      ('wushuang', ['WS-only'])):
            with self.subTest(provider=provider):
                response = await self.post(provider, candidates,
                    headers={'Origin': 'http://' + self.host, 'Sec-Fetch-Site': 'same-origin'})
                self.assertEqual(response.status, 200, await response.text())
                body = await response.json()
                expected[provider] = candidates
                self.assertEqual(set(body), {'codes'})
                self.assertEqual(body['codes'], expected)
                self.assertEqual(await self.books(), expected)
                self.assertEqual((await self.state())['redeemCodes'], expected)
        self.assert_offline()

    async def test_saved_banks_survive_store_and_http_server_restart_including_explicit_empty(self):
        expected = {'cs': [], 'wushuang': ['WS-restart'], 'dream': ['交出太乙，饶你不死！', 'vip666'],'dianfeng':[]}
        for provider, candidates in expected.items():
            response = await self.post(provider, candidates)
            self.assertEqual(response.status, 200, await response.text())
        self.assert_offline()
        await self.client.close()
        self.store = Store(self.temp.name)
        await self.start_app()
        self.assertEqual(await self.books(), expected)
        self.assertEqual((await self.state())['redeemCodes'], expected)
        self.assertEqual((await self.state())['redemptions'], {})
        self.assert_offline()

    async def test_case_punctuation_internal_spaces_and_unicode_spelling_remain_exact(self):
        candidates = ['  VIP666  ', 'VIP666', 'vip666', 'Vip666', '交出太乙，饶你不死！',
                      'A,B;C', 'foo bar', 'ＦＯＯ', 'FOO', 'é', 'e\u0301', ' ', '　']
        expected = ['VIP666', 'vip666', 'Vip666', '交出太乙，饶你不死！',
                    'A,B;C', 'foo bar', 'ＦＯＯ', 'FOO', 'é', 'e\u0301']
        response = await self.post('dream', candidates)
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual((await response.json())['codes']['dream'], expected)
        self.assertEqual((await self.books())['dream'], expected)
        self.assertEqual((await self.books())['cs'], DEFAULTS['cs'])

    async def test_only_exact_object_keys_and_array_codes_are_accepted(self):
        valid = {'provider': 'cs', 'codes': ['fixture001']}
        invalid = [None, [], 'text', 1, True, {}, {'provider': 'cs'}, {'codes': []},
                   {'provider': 'cs', 'codes': 'first\nsecond'},
                   {'provider': 'cs', 'codes': None}, {'provider': 'cs', 'codes': False},
                   {'provider': 'cs', 'codes': 1}, {'provider': 'cs', 'codes': {}},
                   {'provider': 'cs', 'codes': [['nested']]},
                   {'provider': 'cs', 'codes': [{'roleToken': TOKEN}]}]
        invalid.extend(dict(valid, **{field: value}) for field, value in (
            ('accountId', self.accounts['cs']), ('action', 'redeem_codes'),
            ('platformType', 'android'), ('reset', True), ('credentials', {'roleToken': TOKEN})))
        for payload in invalid:
            with self.subTest(payload=payload):
                await self.assert_refused(payload)

    async def test_provider_aliases_wrong_types_and_unknown_provider_cannot_cross_save(self):
        for provider in ('创世', '无双', '梦想', 'CS', 'WUSHUANG', 'Dream', ' cs', 'cs ',
                         '', 'unknown', None, False, True, 0, 1, [], {}):
            with self.subTest(provider=provider):
                await self.assert_refused({'provider': provider, 'codes': ['wrong-scope']})

    async def test_control_characters_nested_values_and_overlong_codes_are_not_silently_repaired(self):
        invalid = [None, False, True, 1, {}, [], '\n', '\t', 'A\nB', 'A\rB', ' A\t',
                   'A\x00B', 'A\u200bB', 'A\ufeffB', 'A\u2028B', 'A\u2029B', '\ud800',
                   'a' * 129, '中' * 129]
        for candidate in invalid:
            with self.subTest(candidate=candidate):
                await self.assert_refused({'provider': 'cs', 'codes': ['valid-before', candidate]})

    async def test_two_hundred_unique_codes_allowed_but_two_hundred_one_changes_nothing(self):
        candidates = ['bulk-' + str(i) for i in range(200)]
        response = await self.post('wushuang', candidates)
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual((await self.books())['wushuang'], candidates)
        await self.assert_refused({'provider': 'wushuang', 'codes': candidates + ['bulk-200']})

    async def test_raw_input_limit_cannot_be_bypassed_by_duplicate_items(self):
        response = await self.post('cs', ['same'] * 1000)
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual((await self.books())['cs'], ['same'])
        await self.assert_refused({'provider': 'cs', 'codes': ['same'] * 1001})

    async def test_maximum_code_length_is_accepted_for_ascii_chinese_and_four_byte_characters(self):
        candidates = ['a' * 128, '中' * 128, '😀' * 128]
        response = await self.post('dream', candidates)
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual((await self.books())['dream'], candidates)

    async def test_cross_origin_cross_site_bad_host_and_unapproved_peer_cannot_write(self):
        before = self.snapshot()
        for headers in ({'Origin': 'https://external.invalid'}, {'Origin': 'null'},
                        {'Origin': 'https://' + self.host},
                        {'Origin': 'http://' + self.host, 'Sec-Fetch-Site': 'cross-site'},
                        {'Sec-Fetch-Site': 'same-site'}, {'Host': 'external.invalid'}):
            with self.subTest(headers=headers):
                response = await self.post(headers=headers)
                self.assertEqual(response.status, 403, await response.text())
                self.assertEqual(self.snapshot(), before)
        self.peers.clear()
        try:
            response = await self.post()
            self.assertEqual(response.status, 403, await response.text())
        finally:
            self.peers.add('127.0.0.1')
        self.assertEqual(self.snapshot(), before)
        self.assert_offline()

    async def test_bad_content_type_malformed_json_and_oversize_body_cannot_mutate_banks(self):
        before = self.snapshot()
        for body, content_type, expected in (
            (json.dumps({'provider': 'cs', 'codes': []}), 'text/plain', 415),
            ('{"provider":', 'application/json', 400),
            (json.dumps({'provider': 'cs', 'codes': ['A' * 48001]}), 'application/json', 413)):
            with self.subTest(content_type=content_type, status=expected):
                response = await self.client.post('/api/redeem-codes', data=body,
                    headers={'Content-Type': content_type})
                self.assertEqual(response.status, expected, await response.text())
                self.assertEqual(self.snapshot(), before)
        self.assert_offline()

    async def test_busy_accounts_keep_identity_jobs_follow_settings_and_no_credentials_are_decrypted(self):
        account = self.accounts['cs']
        self.store.execute("INSERT INTO jobs(id,action,state,created_at) VALUES('offline-job','salt_follow','running','fixture')")
        self.store.execute("INSERT INTO items(job_id,account_id,state,step,note) VALUES('offline-job',?,'running','跟随','离线测试')", (account,))
        before = self.snapshot()
        with patch.object(self.store, 'account', side_effect=AssertionError('Do not decrypt credentials')):
            response = await self.post('cs', ['configuration-only'])
            self.assertEqual(response.status, 200, await response.text())
            await self.books()
            self.assertEqual((await self.state())['redemptions'], {})
        after = self.snapshot()
        for table in ('accounts', 'jobs', 'items'):
            self.assertEqual(after[table], before[table])
        self.assertEqual(self.store.setting('follow:' + account), self.follow)
        self.assertTrue(self.store.busy(account))
        self.assert_offline()

    async def test_public_redemption_results_are_per_account_and_do_not_expose_private_history(self):
        public = {}
        for provider, code, status in (('cs', 'kq001', 'confirmed'), ('dream', 'VIP666', 'uncertain')):
            account = self.accounts[provider]
            value = {'observedAt': 1792843200, 'status': 'done' if status == 'confirmed' else 'uncertain',
                     'provider': provider, 'attemptedActions': 1, 'codeCount': 1,
                     'results': [{'code': code, 'status': status, 'note': '离线结果', 'observedAt': 1792843200}],
                     'blocked': []}
            public[account] = value
            self.store.set_setting('redemptions:' + account, value)
            self.store.set_setting('redeemHistory:' + account,
                [{'code': code, 'status': status, 'action': {'privateFixture': AUTH},
                  'privateFixture': TOKEN}])
        # A historical entry without a current account is not a public account result.
        self.store.set_setting('redemptions:deleted-account', {'privateFixture': FINGERPRINT})
        with patch.object(self.store, 'account', side_effect=AssertionError('Do not decrypt credentials')):
            state = await self.state()
        self.assertEqual(state['redemptions'], public)
        self.assertNotIn(self.accounts['wushuang'], state['redemptions'])
        raw = json.dumps(state)
        for forbidden in (TOKEN, AUTH, FINGERPRINT, 'redeemHistory', 'privateFixture'):
            self.assertNotIn(forbidden, raw)
        self.assert_offline()

    async def test_saving_a_new_bank_keeps_prior_results_and_private_one_attempt_history(self):
        account = self.accounts['cs']
        value = {'observedAt': 1792843200, 'status': 'uncertain', 'provider': 'cs',
                 'attemptedActions': 1, 'codeCount': 1,
                 'results': [{'code': 'removed-from-bank', 'status': 'uncertain',
                              'note': '结果待核实，未自动重发', 'observedAt': 1792843200}], 'blocked': []}
        history = [{'provider': 'cs', 'roleId': '101', 'serverId': 1,
                    'code': 'removed-from-bank', 'status': 'uncertain'}]
        self.store.set_setting('redemptions:' + account, value)
        self.store.set_setting('redeemHistory:' + account, history)
        response = await self.post('cs', ['new-code'])
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual((await self.books())['cs'], ['new-code'])
        self.assertEqual((await self.state())['redemptions'], {account: value})
        self.assertEqual(self.store.setting('redemptions:' + account), value)
        self.assertEqual(self.store.setting('redeemHistory:' + account), history)
        self.assert_offline()

    async def test_success_errors_and_following_public_state_never_return_private_credentials(self):
        responses = [await self.post('dream', ['公开候选码'])]
        responses.append(await self.client.post('/api/redeem-codes', json={
            'provider': 'cs', 'codes': [{'roleToken': TOKEN, 'auth': AUTH}]}))
        responses.extend([await self.client.get(endpoint) for endpoint in
                          ('/api/redeem-codes', '/api/state', '/api/health')])
        for response in responses:
            raw = await response.text()
            for forbidden in (TOKEN, AUTH, FINGERPRINT, '"credentials"', '"roleToken"',
                              '"secret"', '"fingerprint"'):
                self.assertNotIn(forbidden, raw)
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
            self.assertEqual(response.headers['X-Content-Type-Options'], 'nosniff')
            self.assertEqual(response.headers['Referrer-Policy'], 'no-referrer')
        self.assertEqual([response.status for response in responses], [200, 400, 200, 200, 200])
        self.assert_offline()


if __name__ == '__main__':
    unittest.main()
