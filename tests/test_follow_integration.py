"""Offline integration for account-scoped club choices and salt following.

HTTP requests use a loopback aiohttp test server. All game, login and salt
transports are injected fixtures; these tests do not establish live behavior.
"""
from __future__ import annotations

import asyncio
import copy
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import jobs
from app import make_app
from game_client import GameError
from jobs import Runner
from salt import Field, Follower
from session_hub import SessionHub
from storage import Store
from test_salt_resilience import DEFAULT, FakeSaltFactory, FastPacing, Scenario, field_body


def scoped_field(role_id, legion_id, leader_id, *, leader_name='同名副团长',
                 own_code=None, leader_code=701, target=None, field_id='test'):
    """Real role IDs intentionally differ from the salt anonymous codes."""
    role_id, leader_id = str(role_id), str(leader_id)
    own_code = int(role_id) if own_code is None else own_code
    target = {'x': 3, 'y': 3} if target is None else dict(target)
    body = field_body(role_id)
    body.update({'battlefieldId': field_id, 'roleCodeId': own_code,
                 'roleMap': {
                     role_id: {'rId': int(role_id), 'cId': own_code, 'n': '测试小号' + role_id},
                     leader_id: {'rId': int(leader_id), 'cId': leader_code, 'n': leader_name}}})
    body['battlefield'].update({
        'id': field_id,
        'roles': {
            str(own_code): {'codeIdV2': own_code, 'legionID': legion_id,
                            'state': 'idle', 'position': {'x': 1, 'y': 1}},
            str(leader_code): {'codeIdV2': leader_code, 'legionID': legion_id,
                               'state': 'idle', 'position': target}},
        'buildingData': {'3_3': {'hP': 30, 'belongsLegionId': legion_id},
                         '6_6': {'hP': 30, 'belongsLegionId': legion_id}}})
    return body


def add_decoy(body, role_id, code, legion_id, *, name='同名副团长', target=None):
    body['roleMap'][str(role_id)] = {'rId': int(role_id), 'cId': code, 'n': name}
    body['battlefield']['roles'][str(code)] = {
        'codeIdV2': code, 'legionID': legion_id, 'state': 'idle',
        'position': {'x': 6, 'y': 6} if target is None else dict(target)}


class ClubScenario(Scenario):
    def __init__(self, role_id, legion_id, leader_id, *, target=None):
        super().__init__(role_id, end_after_move=True)
        self.legion_id = legion_id
        self.own_legion_id = legion_id
        self.leader_id = str(leader_id)
        self.leader_name = '同名副团长'
        self.target_present = True
        self.body = scoped_field(role_id, legion_id, leader_id, target=target)
        self.handler = self.role_response

    async def role_response(self, command, _):
        if command == 'role_getroleinfo':
            return {'role': {'roleId': int(self.role_id), 'name': '测试小号' + self.role_id,
                             'legionId': self.own_legion_id,
                             'battleTeam': {'0': {'heroId': 101}}}}
        return DEFAULT

    def roster_body(self):
        members = {self.role_id: {'roleId': int(self.role_id), 'name': '测试小号' + self.role_id,
                                  'job': 999, 'online': 0}}
        if self.target_present:
            members[self.leader_id] = {'roleId': int(self.leader_id), 'name': self.leader_name,
                                       'job': 2, 'online': 0}
        return {'info': {'id': self.legion_id, 'name': '测试团' + str(self.legion_id),
                          'members': members}}


class FollowApiIntegrationTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(__file__).resolve().parents[1]
        workspace = root.parent.parent if root.parent.name == 'outputs' else root
        (workspace / 'work').mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix='follow-integration-', dir=workspace / 'work')
        self.store = Store(self.temp.name)
        self.scenarios = {}
        factory = FakeSaltFactory(self.scenarios)
        # Empty adapters ensure none of these integration paths can log in.
        self.hub = SessionHub(cs_login=SimpleNamespace(), wushuang_login=SimpleNamespace(),
                              dream_login=SimpleNamespace(), game_client_factory=factory,
                              dream_client_factory=factory)

        def runner_factory(store, *, session_hub):
            return Runner(store, session_hub=session_hub, salt_factory=factory,
                          club_factory=factory)

        self.pacing_patch = patch.object(jobs, 'asyncio', FastPacing())
        self.pacing_patch.start()
        hosts = set()
        self.app = make_app(self.temp.name, {'127.0.0.1'}, hosts, store=self.store,
                            session_hub=self.hub, runner_factory=runner_factory)
        self.runner = self.app['runner']
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        hosts.add(self.client.server.host + ':' + str(self.client.server.port))

    async def asyncTearDown(self):
        try:
            await self.client.close()
        finally:
            self.pacing_patch.stop()
            self.temp.cleanup()

    async def account(self, role_id, legion_id, leader_id, *, target=None,provider='cs'):
        role_id = str(role_id)
        scenario = self.scenarios[role_id] = ClubScenario(role_id, legion_id, leader_id, target=target)
        credentials = {'url': 'ws://offline.invalid/agent', 'roleToken': 'offline-only',
                       'fixture_role_id': role_id, 'version': 'fixture', 'extras': {}}
        if provider!='cs':
            from test_dianfeng_integration import credentials as native_credentials
            credentials={**native_credentials(provider,auth=False),'fixture_role_id':role_id,'expectedRoleId':role_id}
        account_id = self.store.save_account('fixture' + role_id, {'cs':'创世','dream':'梦想','dianfeng':'巅峰'}[provider], '离线测试组',
                                             credentials, 'follow-fixture:' + role_id)
        self.store.mark_account(account_id, 'verified', {'roleId': role_id})
        await self.refresh(account_id)
        return account_id, scenario

    async def test_dream_and_df_can_save_scoped_follow_and_execute_same_verified_loop(self):
        for provider,role in (('dream',501),('dianfeng',502)):
            account,scenario=await self.account(role,10,999,provider=provider)
            response=await self.client.post('/api/salt/settings?provider='+provider,json={
                'accountId':account,'legionId':'10','leaderRoleId':'999','speed':True})
            self.assertEqual(response.status,200,await response.json())
            self.assertEqual(self.store.setting('follow:'+account)['attackMode'], 'auto')
            response=await self.client.post('/api/tasks?provider='+provider,json={
                'kind':'salt_follow','accountIds':[account]})
            result=await response.json();self.assertEqual(response.status,200,result)
            await self.complete(result['id'])
            self.assertEqual(self.item(result['id'],account)['state'],'done')
            self.assertIn('war_startmarch',scenario.commands(mutations_only=True))

    async def test_shared_workbench_starts_three_providers_in_parallel(self):
        accounts=[]
        for provider,role in [('cs',851),('dream',852),('dianfeng',853)]:
            aid,scenario=await self.account(role,10,999,provider=provider)
            status,_=await self.save_follow(aid,scenario)
            self.assertEqual(status,200)
            accounts.append(aid)
        response=await self.client.post('/api/tasks',json={'kind':'salt_follow','accountIds':accounts})
        self.assertEqual(response.status,200,await response.text())
        job=(await response.json())['id'];await self.complete(job)
        self.assertTrue(all(self.item(job,aid)['state']=='done' for aid in accounts))

    async def test_direct_configuration_uses_own_identity_without_follow_member(self):
        account, scenario = await self.account(503, 10, 999, provider='dianfeng')
        response = await self.client.post('/api/salt/settings?provider=dianfeng', json={
            'accountId': account, 'legionId': '10', 'leaderRoleId': 'untrusted',
            'speed': True, 'mode': 'direct', 'destination': '3,3', 'attackMode': 'player'})
        result = await response.json()
        self.assertEqual(response.status, 200, result)
        self.assertEqual(result['follow']['leaderRoleId'], '503')
        self.assertEqual(result['follow']['destination'], '3,3')
        response = await self.client.post('/api/tasks?provider=dianfeng', json={
            'kind': 'salt_follow', 'accountIds': [account]})
        result = await response.json()
        self.assertEqual(response.status, 200, result)
        await self.complete(result['id'])
        self.assertEqual(self.item(result['id'], account)['state'], 'done')
        self.assertIn('war_startmarch', scenario.commands(mutations_only=True))

    async def refresh(self, account_id):
        response = await self.client.post('/api/club/refresh', json={'accountId': account_id})
        body = await response.json()
        self.assertEqual(response.status, 200, body)
        self.assertEqual(body['club']['accountId'], account_id)
        return body['club']

    async def save_follow(self, account_id, scenario, *, speed=True, **changes):
        payload = {'accountId': account_id, 'legionId': str(scenario.legion_id),
                   'leaderRoleId': scenario.leader_id, 'speed': speed, **changes}
        response = await self.client.post('/api/salt/settings', json=payload)
        return response.status, await response.json()

    async def complete(self, job_id):
        task = self.runner.tasks.get(job_id)
        if task:
            await asyncio.wait_for(asyncio.shield(task), 2)

    def item(self, job_id, account_id):
        return self.store.rows('SELECT * FROM items WHERE job_id=? AND account_id=?',
                               (job_id, account_id))[0]

    async def test_save_binds_account_cached_roster_and_ignores_submitted_nickname(self):
        first, a = await self.account(101, 10, 901)
        second, b = await self.account(102, 20, 902)
        status, body = await self.save_follow(first, a, leaderName='客户端伪造昵称')
        self.assertEqual(status, 200, body)
        saved = body['follow']
        self.assertEqual({k: saved[k] for k in ('accountId', 'ownRoleId', 'legionId',
                                               'leaderRoleId', 'leaderName', 'speed')},
                         {'accountId': first, 'ownRoleId': '101', 'legionId': '10',
                          'leaderRoleId': '901', 'leaderName': '同名副团长', 'speed': True})
        self.assertIsNone(self.store.setting('follow:' + second))

        for changes in ({'leaderRoleId': b.leader_id},
                        {'legionId': '20', 'leaderRoleId': b.leader_id},
                        {'leaderRoleId': '101'}):
            with self.subTest(changes=changes):
                status, _ = await self.save_follow(first, a, **changes)
                self.assertEqual(status, 400)
                self.assertEqual(self.store.setting('follow:' + first), saved)

        # Even a same-named foreign roster cannot be used under another account key.
        self.store.set_setting('club:' + first, self.store.setting('club:' + second))
        status, _ = await self.save_follow(first, a, legionId='20', leaderRoleId=b.leader_id)
        self.assertEqual(status, 400)
        self.assertEqual(self.store.setting('follow:' + first), saved)

    async def test_save_rejects_changed_cached_membership_role_club_and_stale_list(self):
        account, scenario = await self.account(101, 10, 901)
        status, original = await self.save_follow(account, scenario)
        self.assertEqual(status, 200, original)
        baseline = self.store.setting('club:' + account)
        cases = ('target_left', 'changed_club', 'changed_own_role', 'stale')
        for case in cases:
            roster = copy.deepcopy(baseline)
            if case == 'target_left':
                roster['members'] = [m for m in roster['members'] if m['roleId'] != '901']
            elif case == 'changed_club':
                roster['legionId'] = '20'
            elif case == 'changed_own_role':
                roster['ownRoleId'] = '103'
            else:
                roster['fetchedAt'] -= 86401
            self.store.set_setting('club:' + account, roster)
            with self.subTest(case=case):
                status, _ = await self.save_follow(account, scenario)
                self.assertEqual(status, 400)
                self.assertEqual(self.store.setting('follow:' + account), original['follow'])

    async def test_two_clubs_same_nickname_keep_separate_ids_destinations_and_settings(self):
        first, a = await self.account(101, 10, 901, target={'x': 3, 'y': 3})
        second, b = await self.account(102, 20, 902, target={'x': 6, 'y': 6})
        # Each field also exposes the other account's same-named target.
        add_decoy(a.body, 902, 802, 20, target={'x': 6, 'y': 6})
        add_decoy(b.body, 901, 801, 10, target={'x': 3, 'y': 3})
        for account, scenario, speed in ((first, a, True), (second, b, False)):
            status, body = await self.save_follow(account, scenario, speed=speed)
            self.assertEqual(status, 200, body)

        response = await self.client.post('/api/tasks', json={
            'kind': 'salt_follow', 'accountIds': [first, second]})
        created = await response.json()
        self.assertEqual(response.status, 200, created)
        await self.complete(created['id'])
        for account, scenario, role, club, leader, target, speed in (
                (first, a, '101', '10', '901', {'x': 3, 'y': 3}, True),
                (second, b, '102', '20', '902', {'x': 6, 'y': 6}, False)):
            with self.subTest(account=role):
                self.assertEqual(self.item(created['id'], account)['state'], 'done')
                marches = [params for command, params in scenario.calls if command == 'war_startmarch']
                self.assertEqual(marches, [{'battlefieldId': 'test', 'target': target}])
                follow = self.store.setting('follow:' + account)
                self.assertEqual((follow['ownRoleId'], follow['legionId'], follow['leaderRoleId'],
                                  follow['speed']), (role, club, leader, speed))
                salt = self.store.setting('salt:' + account)
                self.assertEqual(salt['leader']['roleId'], leader)
                self.assertEqual(salt['leader']['target'], target)
                self.assertEqual(salt['self']['code'], int(role))
        state = await (await self.client.get('/api/state')).json()
        self.assertEqual(state['follows'][first]['leaderRoleId'], '901')
        self.assertEqual(state['follows'][second]['leaderRoleId'], '902')

    async def test_batch_rejects_global_target_options_without_creating_a_job(self):
        account, scenario = await self.account(101, 10, 901)
        self.assertEqual((await self.save_follow(account, scenario))[0], 200)
        calls_before = copy.deepcopy(scenario.calls)
        response = await self.client.post('/api/tasks', json={
            'kind': 'salt_follow', 'accountIds': [account],
            'options': {'leaderRoleId': '902', 'leaderName': '同名副团长', 'speed': False}})
        self.assertEqual(response.status, 400, await response.json())
        self.assertEqual(self.store.rows('SELECT id FROM jobs'), [])
        self.assertEqual(scenario.calls, calls_before)

    async def test_fresh_roster_rejects_departure_or_club_change_only_for_affected_account(self):
        for index, change in enumerate(('target_left', 'own_club_changed')):
            bad, failed = await self.account(101 + index * 2, 10, 901)
            good, healthy = await self.account(102 + index * 2, 20, 902,
                                                target={'x': 6, 'y': 6})
            for account, scenario in ((bad, failed), (good, healthy)):
                self.assertEqual((await self.save_follow(account, scenario))[0], 200)
                scenario.calls.clear()
                scenario.connections.clear()
                scenario.closed.clear()
            if change == 'target_left':
                failed.target_present = False
            else:
                failed.legion_id = failed.own_legion_id = 30

            response = await self.client.post('/api/tasks', json={
                'kind': 'salt_follow', 'accountIds': [bad, good]})
            created = await response.json()
            self.assertEqual(response.status, 200, created)
            await self.complete(created['id'])
            with self.subTest(change=change):
                self.assertEqual(self.item(created['id'], bad)['state'], 'failed')
                self.assertEqual(self.item(created['id'], good)['state'], 'done')
                self.assertEqual(failed.commands(), ['role_getroleinfo', 'legion_getinfo'])
                self.assertFalse(any(command.startswith('war_') for command in failed.commands()))
                self.assertEqual(failed.connections, ['main'])
                self.assertEqual(failed.closed, ['main'])
                self.assertEqual(healthy.commands(mutations_only=True), ['war_startmarch'])
                self.assertEqual(self.store.account(bad)['state'], 'verified')
                self.assertEqual(self.store.rows('SELECT state FROM jobs WHERE id=?',
                                                (created['id'],))[0]['state'], 'partial')
                latest = self.store.setting('club:' + bad)
                if change == 'target_left':
                    self.assertNotIn('901', [m['roleId'] for m in latest['members']])
                else:
                    self.assertEqual(latest['legionId'], '30')


class FieldIdentityIntegrationTest(unittest.TestCase):
    def test_stable_role_id_survives_nickname_and_per_battlefield_code_changes(self):
        for field_id, own_code, leader_code, current_name in (
                ('first-field', 101, 701, '同名副团长'),
                ('next-field', 501, 801, '副团长新昵称')):
            body = scoped_field(101, 10, 901, own_code=own_code, leader_code=leader_code,
                                leader_name=current_name, field_id=field_id)
            # In the first field both targets have the same nickname. In the
            # next field the decoy retains the persisted old nickname.
            add_decoy(body, 902, 999, 10)
            field = Field(body, '101')
            follower = Follower(None, field_id, '101', '同名副团长',
                                leader_role_id='901', legion_id='10')
            with self.subTest(field=field_id):
                action, _ = follower.decision(field)
                self.assertEqual(action, ('war_startmarch', {
                    'battlefieldId': field_id, 'target': {'x': 3, 'y': 3}}))
                status = field.summary('同名副团长', leader_role_id='901', legion_id='10')
                self.assertEqual(status['leader']['roleId'], '901')
                self.assertEqual(status['leader']['code'], leader_code)
                self.assertEqual(status['leader']['name'], current_name)
                self.assertEqual(status['self']['code'], own_code)

    def test_field_rejects_target_departure_self_club_change_and_conflicting_real_id(self):
        for change in ('target_other_club', 'self_other_club', 'target_missing', 'conflicting_real_id'):
            body = scoped_field(101, 10, 901)
            if change == 'target_other_club':
                body['battlefield']['roles']['701']['legionID'] = 20
            elif change == 'self_other_club':
                body['battlefield']['roles']['101']['legionID'] = 20
            elif change == 'target_missing':
                del body['roleMap']['901']
            else:
                body['roleMap']['901']['rId'] = 902
            follower = Follower(None, 'test', '101', '同名副团长',
                                leader_role_id='901', legion_id='10')
            with self.subTest(change=change), self.assertRaises(GameError) as caught:
                follower.decision(Field(body, '101'))
            self.assertEqual(caught.exception.kind, 'salt_leader')


if __name__ == '__main__':
    unittest.main()
