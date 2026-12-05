"""Loopback-only rule API with real SQLite and a game hub that always refuses."""
import asyncio
from copy import deepcopy
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from aiohttp.test_utils import TestClient, TestServer
from app import make_app
from storage import Store
from test_refine_service import (AUTH, NOW, TOKEN, add_fixture_account, db_snapshot,
                                 fixture_policy, temporary_workspace)


class NeverGameHub:
    def __init__(self):
        self.cs_login = object()
        self.calls = []

    def client(self, *args, **kwargs):
        self.calls.append('client')
        raise AssertionError('The rule API must never open a game client')

    def assets_client(self, *args, **kwargs):
        self.calls.append('assets_client')
        raise AssertionError('The rule API must not refresh game data')

    def prepare_session(self, *args, **kwargs):
        self.calls.append('prepare_session')
        raise AssertionError('The rule API must not prepare login credentials')


class NeverGameRunner:
    def __init__(self, store, *, session_hub):
        self.calls = []

    async def scheduler(self):
        await asyncio.Event().wait()

    async def close(self):
        pass

    def create(self, *args, **kwargs):
        self.calls.append('create')
        raise AssertionError('Saving a target must not create a game job')


class RefineRulesApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = temporary_workspace('refine-rules-api-')
        self.store = Store(self.temp.name)
        self.account = add_fixture_account(self.store)
        self.other = add_fixture_account(self.store, provider='wushuang', role_id='84')
        self.follow = {'accountId': self.account, 'ownRoleId': '42', 'legionId': '10',
                       'leaderRoleId': '901', 'leaderName': '离线副团长', 'speed': True}
        self.store.set_setting('follow:' + self.account, self.follow)
        self.hub, self.peers, self.hosts = NeverGameHub(), {'127.0.0.1'}, set()
        self.app = make_app(self.temp.name, self.peers, self.hosts, store=self.store,
                            runner_factory=NeverGameRunner, session_hub=self.hub)
        self.runner = self.app['runner']
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.host = self.client.server.host + ':' + str(self.client.server.port)
        self.hosts.add(self.host)
        self.clock = patch('refine_service.time.time', return_value=NOW)
        self.clock.start()

    async def asyncTearDown(self):
        try:
            await self.client.close()
        finally:
            self.clock.stop()
            self.temp.cleanup()

    async def post(self, *, policy=None, account=None, headers=None):
        return await self.client.post('/api/refine/rules', json={
            'accountId': self.account if account is None else account,
            'policy': fixture_policy() if policy is None else policy}, headers=headers)

    async def state(self):
        response = await self.client.get('/api/state')
        self.assertEqual(response.status, 200, await response.text())
        return await response.json()

    def assets(self, **changes):
        value = self.store.setting('assets:' + self.account)
        value.update(changes)
        self.store.set_setting('assets:' + self.account, value)
        return value

    async def assert_refused_without_mutation(self, *, policy=None, account=None):
        before = db_snapshot(self.store)
        response = await self.post(policy=policy, account=account)
        self.assertEqual(response.status, 400, await response.text())
        self.assertIsInstance((await response.json()).get('error'), str)
        self.assertEqual(db_snapshot(self.store), before)

    async def test_save_returns_bound_normalized_policy_and_non_executing_preview(self):
        response = await self.post(headers={'Origin': 'http://' + self.host,
                                            'Sec-Fetch-Site': 'same-origin'})
        self.assertEqual(response.status, 200, await response.text())
        value = await response.json()
        self.assertEqual((value['ownRoleId'], value['provider'], value['serverId']), ('42', 'cs', 1))
        self.assertEqual(value['rules']['101:1']['equipId'], 5001)
        self.assertEqual(value['rules']['101:1']['policy'], dict(fixture_policy(), preserveLocks=True))
        preview = value['previews']['101:1']
        self.assertTrue(preview['goalSatisfied'])
        self.assertTrue(preview['saveAllowed'])
        self.assertFalse(preview['executable'])
        self.assertEqual(preview['actions'], [])
        self.assertIn('current_cost_rules_unverified', preview['blocked'])
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertEqual(self.hub.calls, [])
        self.assertEqual(self.runner.calls, [])

    async def test_reference_options_round_trip_without_a_game_connection_or_job(self):
        policy = fixture_policy(autoLock=True, lockMaterialBudget=30, delayMs=500)
        policy['targets'][0]['minRatio'] = 90.5
        response = await self.post(policy=policy)
        self.assertEqual(response.status, 200, await response.text())
        saved = await response.json()
        self.assertEqual(saved['rules']['101:1']['policy'], dict(policy, preserveLocks=True))
        self.assertEqual(saved['previews']['101:1']['material']['lockBudget'], 30)
        self.assertFalse(saved['previews']['101:1']['executable'])
        self.assertEqual(saved['previews']['101:1']['actions'], [])
        self.assertEqual(self.hub.calls, [])
        self.assertEqual(self.runner.calls, [])

    async def test_state_exposes_saved_rules_and_previews_scoped_to_each_account(self):
        self.assertEqual((await self.post()).status, 200)
        self.assertEqual((await self.post(account=self.other, policy=fixture_policy(maxAttempts=25))).status, 200)
        state = await self.state()
        self.assertEqual(set(state['refineRules']), {self.account, self.other})
        own, other = state['refineRules'][self.account], state['refineRules'][self.other]
        self.assertEqual((own['ownRoleId'], own['provider']), ('42', 'cs'))
        self.assertEqual((other['ownRoleId'], other['provider']), ('84', 'wushuang'))
        self.assertEqual(own['rules']['101:1']['policy']['maxAttempts'], 100)
        self.assertEqual(other['rules']['101:1']['policy']['maxAttempts'], 25)
        for value in (own, other):
            self.assertFalse(value['previews']['101:1']['executable'])
            self.assertEqual(value['previews']['101:1']['actions'], [])

    async def test_saving_busy_account_does_not_decrypt_connect_or_change_jobs_follow_accounts(self):
        self.store.execute("INSERT INTO jobs(id,action,state,created_at) VALUES('offline-job','salt_follow','running','fixture')")
        self.store.execute("INSERT INTO items(job_id,account_id,state,step,note) VALUES('offline-job',?,'running','跟随','离线')", (self.account,))
        before = db_snapshot(self.store)
        with patch.object(self.store, 'account', side_effect=AssertionError('No credential decrypt')):
            response = await self.post()
            self.assertEqual(response.status, 200, await response.text())
            await self.state()
        after = db_snapshot(self.store)
        for table in ('accounts', 'jobs', 'items'):
            self.assertEqual(after[table], before[table])
        before_settings = {r['key']: r['value'] for r in before['settings']}
        after_settings = {r['key']: r['value'] for r in after['settings']}
        self.assertEqual({k: v for k, v in after_settings.items() if k != 'refineRules:' + self.account}, before_settings)
        self.assertEqual(self.store.setting('follow:' + self.account), self.follow)
        self.assertTrue(self.store.busy(self.account))
        self.assertEqual(self.hub.calls, [])
        self.assertEqual(self.runner.calls, [])

    async def test_raw_policy_unknown_keys_unlock_seed_and_false_locks_are_rejected(self):
        original = db_snapshot(self.store)
        for policy in (dict(fixture_policy(), seed='PRIVATE-DECOY'),
                       dict(fixture_policy(), unlock=True),
                       dict(fixture_policy(), preserveLocks=False),
                       dict(fixture_policy(), preserveLocks=1),
                       dict(fixture_policy(), heroId=101)):
            response = await self.post(policy=policy)
            with self.subTest(policy=policy):
                self.assertEqual(response.status, 400)
                error = (await response.json())['error']
                self.assertNotIn('PRIVATE-DECOY', error)
                self.assertNotIn('账号已存在', error)
                self.assertEqual(db_snapshot(self.store), original)

    async def test_top_level_unknown_missing_fields_and_non_object_bodies_are_rejected(self):
        valid = {'accountId': self.account, 'policy': fixture_policy()}
        invalid = [None, [], 'text', 1, True, {}, {'accountId': self.account},
                   {'policy': fixture_policy()}, dict(valid, accountId=123),
                   dict(valid, ownRoleId='84'), dict(valid, provider='dream'),
                   dict(valid, credentials={'roleToken': 'DECOY'})]
        before = db_snapshot(self.store)
        for body in invalid:
            response = await self.client.post('/api/refine/rules', json=body)
            with self.subTest(body=body):
                # aiohttp represents json=None as an empty untyped request,
                # which is rejected by the content-type gate before JSON parse.
                self.assertIn(response.status, (400, 415), await response.text())
                self.assertEqual(db_snapshot(self.store), before)

    async def test_access_control_rejects_foreign_origin_cross_site_host_peer_and_content_type(self):
        before = db_snapshot(self.store)
        for headers in ({'Origin': 'https://external.invalid'},
                        {'Origin': 'http://' + self.host, 'Sec-Fetch-Site': 'cross-site'},
                        {'Host': 'external.invalid'}):
            response = await self.post(headers=headers)
            with self.subTest(headers=headers):
                self.assertEqual(response.status, 403)
                self.assertEqual(db_snapshot(self.store), before)
        self.peers.clear()
        try:
            response = await self.post()
            self.assertEqual(response.status, 403)
        finally:
            self.peers.add('127.0.0.1')
        response = await self.client.post('/api/refine/rules', data=json.dumps({
            'accountId': self.account, 'policy': fixture_policy()}),
            headers={'Content-Type': 'text/plain'})
        self.assertEqual(response.status, 415)
        self.assertEqual(db_snapshot(self.store), before)
        self.assertEqual(self.hub.calls, [])

    async def test_missing_unverified_account_or_unread_assets_are_refused(self):
        await self.assert_refused_without_mutation(account='does-not-exist')
        self.store.mark_account(self.account, 'awaiting')
        await self.assert_refused_without_mutation()
        self.store.mark_account(self.account, 'verified')
        self.store.execute('DELETE FROM settings WHERE key=?', ('assets:' + self.account,))
        await self.assert_refused_without_mutation()

    async def test_wrong_role_provider_or_server_assets_cannot_be_saved(self):
        original = self.store.setting('assets:' + self.account)
        for field in ('role', 'provider', 'server'):
            value = deepcopy(original)
            if field == 'role':
                value['role']['roleId'] = '84'
            elif field == 'provider':
                value['provider'] = 'wushuang'
            else:
                value['role']['serverId'] = 2
            self.store.set_setting('assets:' + self.account, value)
            with self.subTest(field=field):
                await self.assert_refused_without_mutation()

    async def test_unknown_hero_missing_or_duplicate_equipment_is_refused(self):
        await self.assert_refused_without_mutation(policy=fixture_policy(heroId='999'))
        original = self.store.setting('assets:' + self.account)
        value = deepcopy(original)
        value['refining']['rows'][0]['equipId'] = None
        self.store.set_setting('assets:' + self.account, value)
        await self.assert_refused_without_mutation()
        value = deepcopy(original)
        value['refining']['rows'].append(deepcopy(value['refining']['rows'][0]))
        self.store.set_setting('assets:' + self.account, value)
        await self.assert_refused_without_mutation()

    async def test_changed_equipment_and_stale_snapshots_are_blocked_in_state(self):
        self.assertEqual((await self.post()).status, 200)
        self.assets(observedAt=NOW - 901)
        state = await self.state()
        preview = state['refineRules'][self.account]['previews']['101:1']
        self.assertIn('snapshot_stale', preview['blocked'])
        self.assertFalse(preview['executable'])
        value = self.store.setting('assets:' + self.account)
        value['refining']['rows'][0]['equipId'] = 9999
        self.store.set_setting('assets:' + self.account, value)
        state = await self.state()
        preview = state['refineRules'][self.account]['previews']['101:1']
        self.assertIn('equipment_binding_changed', preview['blocked'])
        self.assertIsNone(preview['goalSatisfied'])
        self.assertIsNone(preview['equipment']['equipId'])
        self.assertEqual(preview['actions'], [])

    async def test_targets_can_be_saved_with_old_data_but_preview_never_authorizes_consumption(self):
        self.assets(observedAt=NOW - 901)
        response = await self.post()
        self.assertEqual(response.status, 200, await response.text())
        value = await response.json()
        self.assertIn('snapshot_stale', value['previews']['101:1']['blocked'])
        self.assertTrue(value['previews']['101:1']['saveAllowed'])
        self.assertFalse(value['previews']['101:1']['executable'])
        self.assertEqual(value['previews']['101:1']['actions'], [])

    async def test_account_role_change_blocks_cached_preview_and_refuses_rebinding(self):
        self.assertEqual((await self.post()).status, 200)
        own = next(r for r in self.store.accounts() if r['id'] == self.account)
        self.store.mark_account(self.account, 'verified', dict(own['summary'], roleId='84'))
        state = await self.state()
        preview = state['refineRules'][self.account]['previews']['101:1']
        self.assertIn('equipment_binding_changed', preview['blocked'])
        self.assertIsNone(preview['goalSatisfied'])
        await self.assert_refused_without_mutation()

    async def test_normalized_saved_policy_can_be_updated_without_credential_or_raw_seed_leak(self):
        response = await self.post()
        self.assertEqual(response.status, 200)
        saved = (await response.json())['rules']['101:1']['policy']
        response = await self.post(policy=saved)
        self.assertEqual(response.status, 200)
        for raw in (await response.text(), json.dumps(await self.state())):
            for forbidden in (TOKEN, AUTH, '987654321', '"seed"', '"credentials"',
                              '"roleToken"', 'fixture-' + 'cs42', '"secret"'):
                self.assertNotIn(forbidden, raw)
        self.assertEqual(self.hub.calls, [])
        self.assertEqual(self.runner.calls, [])


if __name__ == '__main__':
    unittest.main()
