"""Offline failure injection; these fixtures do not establish live compatibility.

The runner tests use a real temporary SQLite/DPAPI Store and real Follower.
Only game transport and pacing sleeps are replaced; reconnects use injected read failures.
"""
from __future__ import annotations

import asyncio
import copy
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import jobs
from game_client import GameError
from jobs import Runner
from club import parse_roster
from salt import Field, Follower, SALT_WRITE, SaltClient
from storage import Store


def field_body(role_id='101', *, own_state='idle', leader_state='idle'):
    code = int(role_id)
    return {
        'battlefieldId': 'test', 'roleCodeId': code,
        'roleMap': {str(role_id): {'cId': code, 'n': '小号' + str(role_id)},
                    '999': {'cId': 999, 'n': '副团长'}},
        'battlefield': {
            'id': 'test', 'state': 'started', 'endTime': int(time.time()) + 3600,
            'roles': {
                str(code): {'codeIdV2': code, 'legionID': 10, 'state': own_state,
                            'position': {'x': 1, 'y': 1}},
                '999': {'codeIdV2': 999, 'legionID': 10, 'state': leader_state,
                        'position': {'x': 3, 'y': 3}},
            },
            'buildingData': {'3_3': {'hP': 30, 'belongsLegionId': 10},
                             '6_6': {'hP': 30, 'belongsLegionId': 10}},
            'marches': {}, 'constant': {'MoveTimeLowerLimit': 10},
        },
    }


class ScriptedClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def request(self, command, params):
        self.calls.append((command, copy.deepcopy(params)))
        if not self.responses:
            raise AssertionError('Unexpected extra request: ' + command)
        expected, value = self.responses.pop(0)
        if command != expected:
            raise AssertionError((command, expected))
        if isinstance(value, BaseException):
            raise value
        return copy.deepcopy(value)


class FollowerFailureTest(unittest.IsolatedAsyncioTestCase):
    def test_inactive_or_unknown_leader_never_triggers_march_or_speed(self):
        for leader_state in ('die', 'resurrect', 'over', 'watching',
                             'teaming', 'observing', 'future-state', None):
            for own_state in ('idle', 'march'):
                with self.subTest(leader=leader_state, own=own_state):
                    body = field_body(own_state=own_state, leader_state=leader_state)
                    body['battlefield']['marches']['7'] = {
                        'id': 7, 'codeId': 101, 'to': {'x': 3, 'y': 3},
                        'endTime': int(time.time()) + 60,
                    }
                    follower = Follower(None, 'test', '101', '副团长', speed=True)
                    self.assertIsNone(follower.decision(Field(body, '101'))[0])

    def test_missing_self_identity_or_mismatched_actor_is_rejected(self):
        for change in ('missing_mapping', 'missing_cId', 'wrong_actor', 'wrong_response'):
            with self.subTest(change=change):
                body = field_body()
                if change == 'missing_mapping':
                    body['roleMap'].pop('101')
                elif change == 'missing_cId':
                    body['roleMap']['101'].pop('cId')
                elif change == 'wrong_actor':
                    body['battlefield']['roles']['101']['codeIdV2'] = 999
                else:
                    body['roleCodeId'] = 999
                with self.assertRaises(GameError) as caught:
                    Field(body, '101')
                self.assertEqual(caught.exception.kind, 'salt_shape')

    def test_duplicate_own_marches_cannot_choose_an_arbitrary_march(self):
        body = field_body(own_state='march')
        body['battlefield']['marches'] = {
            str(i): {'id': i, 'codeId': 101, 'to': {'x': 3, 'y': 3},
                     'endTime': int(time.time()) + 60}
            for i in (7, 8)
        }
        with self.assertRaises(GameError) as caught:
            Follower(None, 'test', '101', '副团长').decision(Field(body, '101'))
        self.assertEqual(caught.exception.kind, 'salt_shape')

    async def test_march_timeout_is_verified_without_a_second_mutation(self):
        before = field_body()
        after = field_body(own_state='march')
        after['battlefield']['marches']['7'] = {
            'id': 7, 'codeId': 101, 'to': {'x': 3, 'y': 3},
            'endTime': int(time.time()) + 60,
        }
        client = ScriptedClient([
            ('war_startmarch', GameError('uncertain')),
            ('war_getbattlefieldinfo', after),
        ])
        follower = Follower(client, 'test', '101', '副团长', speed=False)
        note = await follower.step(Field(before, '101'))
        self.assertIn('未重发', note)
        await follower.step(Field(after, '101'))
        self.assertEqual([cmd for cmd, _ in client.calls],
                         ['war_startmarch', 'war_getbattlefieldinfo'])

    async def test_successful_march_ack_requires_the_requested_target(self):
        for result in ('unchanged', 'old_target', 'matching_target'):
            with self.subTest(result=result):
                before = field_body()
                after = copy.deepcopy(before)
                if result != 'unchanged':
                    after['battlefield']['roles']['101']['state'] = 'march'
                    # A stale departure position equals this request's target;
                    # the active march destination must take precedence.
                    after['battlefield']['roles']['101']['position'] = {'x': 3, 'y': 3}
                    after['battlefield']['marches']['7'] = {
                        'id': 7, 'codeId': 101,
                        'to': {'x': 6, 'y': 6} if result == 'old_target' else {'x': 3, 'y': 3},
                        'endTime': int(time.time()) + 60,
                    }
                client = ScriptedClient([
                    ('war_startmarch', {}), ('war_getbattlefieldinfo', after),
                ])
                follower = Follower(client, 'test', '101', '副团长')
                if result == 'matching_target':
                    self.assertIn('已复核', await follower.step(Field(before, '101')))
                else:
                    with self.assertRaises(GameError) as caught:
                        await follower.step(Field(before, '101'))
                    self.assertEqual(caught.exception.kind, 'uncertain')
                    # Even a caller that ignores the error cannot make the
                    # same Follower replay the action on a later iteration.
                    follower.last_action = 0
                    with self.assertRaises(GameError) as repeated:
                        await follower.step(Field(before, '101'))
                    self.assertEqual(repeated.exception.kind, 'uncertain')
                self.assertEqual([cmd for cmd, _ in client.calls],
                                 ['war_startmarch', 'war_getbattlefieldinfo'])

    async def test_successful_speed_ack_requires_shorter_same_march(self):
        for result in ('unchanged', 'other_march', 'other_target', 'invalid_time', 'shortened'):
            with self.subTest(result=result):
                before = field_body(own_state='march')
                before['battlefield']['marches']['7'] = {
                    'id': 7, 'codeId': 101, 'to': {'x': 3, 'y': 3},
                    'endTime': int(time.time()) + 60,
                }
                after = copy.deepcopy(before)
                march = after['battlefield']['marches']['7']
                if result != 'unchanged':
                    march['endTime'] -= 20
                if result == 'other_march':
                    march['id'] = 8
                elif result == 'other_target':
                    march['to'] = {'x': 6, 'y': 6}
                elif result == 'invalid_time':
                    march['endTime'] = float('nan')
                client = ScriptedClient([
                    ('war_speedup', {}), ('war_getbattlefieldinfo', after),
                ])
                follower = Follower(client, 'test', '101', '副团长')
                if result == 'shortened':
                    self.assertIn('已复核', await follower.step(Field(before, '101')))
                else:
                    with self.assertRaises(GameError) as caught:
                        await follower.step(Field(before, '101'))
                    self.assertEqual(caught.exception.kind, 'uncertain')
                self.assertEqual([cmd for cmd, _ in client.calls],
                                 ['war_speedup', 'war_getbattlefieldinfo'])

    async def test_completed_march_confirms_both_actions_after_success_or_timeout(self):
        for command in ('war_startmarch', 'war_speedup'):
            for timed_out in (False, True):
                for completed_state in ('idle', 'combat'):
                    with self.subTest(command=command, timed_out=timed_out, state=completed_state):
                        before = field_body(own_state='march' if command == 'war_speedup' else 'idle')
                        if command == 'war_speedup':
                            before['battlefield']['marches']['7'] = {
                                'id': 7, 'codeId': 101, 'to': {'x': 3, 'y': 3},
                                'endTime': int(time.time()) + 60,
                            }
                        after = field_body(own_state=completed_state)
                        after['battlefield']['roles']['101']['position'] = {'x': 3, 'y': 3}
                        client = ScriptedClient([
                            (command, GameError('uncertain') if timed_out else {}),
                            ('war_getbattlefieldinfo', after),
                        ])
                        note = await Follower(client, 'test', '101', '副团长').step(Field(before, '101'))
                        self.assertIn('已复核', note)
                        self.assertEqual([cmd for cmd, _ in client.calls],
                                         [command, 'war_getbattlefieldinfo'])

    async def test_completion_requires_matching_position_and_no_other_active_march(self):
        for command in ('war_startmarch', 'war_speedup'):
            for result in ('wrong_position', 'lingering_march', 'unknown_state'):
                with self.subTest(command=command, result=result):
                    before = field_body(own_state='march' if command == 'war_speedup' else 'idle')
                    if command == 'war_speedup':
                        before['battlefield']['marches']['7'] = {
                            'id': 7, 'codeId': 101, 'to': {'x': 3, 'y': 3},
                            'endTime': int(time.time()) + 60,
                        }
                    after = field_body()
                    after['battlefield']['roles']['101']['position'] = {'x': 3, 'y': 3}
                    if result == 'wrong_position':
                        after['battlefield']['roles']['101']['position'] = {'x': 6, 'y': 6}
                    elif result == 'unknown_state':
                        after['battlefield']['roles']['101']['state'] = 'future-state'
                    else:
                        after['battlefield']['marches']['8'] = {
                            'id': 8, 'codeId': 101, 'to': {'x': 6, 'y': 6},
                            'endTime': int(time.time()) + 60,
                        }
                    client = ScriptedClient([(command, {}), ('war_getbattlefieldinfo', after)])
                    with self.assertRaises(GameError) as caught:
                        await Follower(client, 'test', '101', '副团长').step(Field(before, '101'))
                    self.assertEqual(caught.exception.kind, 'uncertain')
                    self.assertEqual(len(client.calls), 2)

    async def test_unavailable_verification_snapshot_latches_uncertain(self):
        for request_timeout in (False, True):
            with self.subTest(request_timeout=request_timeout):
                body = field_body()
                client = ScriptedClient([
                    ('war_startmarch', GameError('uncertain') if request_timeout else {}),
                    ('war_getbattlefieldinfo', GameError('disconnected')),
                ])
                follower = Follower(client, 'test', '101', '副团长')
                with self.assertRaises(GameError) as caught:
                    await follower.step(Field(body, '101'))
                self.assertEqual(caught.exception.kind, 'uncertain')
                follower.last_action = 0
                with self.assertRaises(GameError) as repeated:
                    await follower.step(Field(body, '101'))
                self.assertEqual(repeated.exception.kind, 'uncertain')
                self.assertEqual([cmd for cmd, _ in client.calls],
                                 ['war_startmarch', 'war_getbattlefieldinfo'])

    async def test_unresolved_timeout_stops_after_one_read_only_recheck(self):
        body = field_body()
        client = ScriptedClient([
            ('war_startmarch', GameError('uncertain')),
            ('war_getbattlefieldinfo', body),
        ])
        with self.assertRaises(GameError) as caught:
            await Follower(client, 'test', '101', '副团长').step(Field(body, '101'))
        self.assertEqual(caught.exception.kind, 'uncertain')
        self.assertEqual([cmd for cmd, _ in client.calls],
                         ['war_startmarch', 'war_getbattlefieldinfo'])

    async def test_speed_timeout_requires_shorter_same_march(self):
        for same_march in (True, False):
            with self.subTest(same_march=same_march):
                before = field_body(own_state='march')
                before['battlefield']['marches']['7'] = {
                    'id': 7, 'codeId': 101, 'to': {'x': 3, 'y': 3},
                    'endTime': int(time.time()) + 60,
                }
                after = copy.deepcopy(before)
                after['battlefield']['marches']['7']['endTime'] -= 20
                if not same_march:
                    after['battlefield']['marches']['7']['id'] = 8
                client = ScriptedClient([
                    ('war_speedup', GameError('uncertain')),
                    ('war_getbattlefieldinfo', after),
                ])
                follower = Follower(client, 'test', '101', '副团长')
                if same_march:
                    self.assertIn('未重发', await follower.step(Field(before, '101')))
                else:
                    with self.assertRaises(GameError) as caught:
                        await follower.step(Field(before, '101'))
                    self.assertEqual(caught.exception.kind, 'uncertain')
                self.assertEqual([cmd for cmd, _ in client.calls],
                                 ['war_speedup', 'war_getbattlefieldinfo'])

    async def test_rejected_or_disconnected_action_is_never_replayed(self):
        for kind in ('rejected', 'disconnected'):
            with self.subTest(kind=kind):
                client = ScriptedClient([('war_startmarch', GameError(kind, 10000))])
                with self.assertRaises(GameError) as caught:
                    await Follower(client, 'test', '101', '副团长').step(Field(field_body(), '101'))
                self.assertEqual(caught.exception.kind, kind)
                self.assertEqual(len(client.calls), 1)


DEFAULT = object()


class SaltMutationLockTest(unittest.IsolatedAsyncioTestCase):
    async def test_broadcast_mutations_cannot_overlap_or_share_an_ack(self):
        client = SaltClient({'roleToken': 'offline-only'})
        client.ws = SimpleNamespace(closed=False)
        reader = asyncio.get_running_loop().create_future()
        client.tasks = [reader]
        client.self_code = 101
        sent = asyncio.Queue()

        async def capture(packet):
            sent.put_nowait(packet)

        client._send = capture
        first = asyncio.create_task(client.request('war_startmarch',
                                                   {'battlefieldId': 'test', 'target': {'x': 3, 'y': 3}}))
        second = asyncio.create_task(client.request('war_speedup',
                                                    {'battlefieldId': 'test', 'marchId': 7}))
        try:
            first_packet = await asyncio.wait_for(sent.get(), 1)
            await asyncio.sleep(0)
            self.assertEqual(first_packet['cmd'], 'war_startmarch')
            self.assertTrue(sent.empty())
            self.assertEqual(len(client.broadcast_pending), 1)
            client.on_message('war_startmarchresp', {'roleCodeId': 101, 'battlefieldId': 'test'},
                              {'code': 0, 'seq': 20})
            await asyncio.wait_for(first, 1)
            second_packet = await asyncio.wait_for(sent.get(), 1)
            self.assertEqual(second_packet['cmd'], 'war_speedup')
            self.assertEqual(second_packet['seq'], first_packet['seq'] + 1)
            client.on_message('war_startmarchresp', {'roleCodeId': 101, 'battlefieldId': 'test'},
                              {'code': 0, 'seq': 21})
            client.on_message('war_speedupresp', {'roleCodeId': 999, 'battlefieldId': 'test'},
                              {'code': 0, 'seq': 22})
            self.assertFalse(second.done())
            client.on_message('war_speedupresp', {'roleCodeId': 101, 'battlefieldId': 'test'},
                              {'code': 0, 'seq': 23})
            await asyncio.wait_for(second, 1)
            self.assertEqual(client.pending, {})
            self.assertEqual(client.broadcast_pending, {})
        finally:
            for task in (first, second):
                if not task.done():
                    task.cancel()
            await asyncio.gather(first, second, return_exceptions=True)
            reader.cancel()


class Scenario:
    """A mutable authoritative fixture, reached only by the fake transport."""
    def __init__(self, role_id, *, end_after_move=False):
        self.role_id = str(role_id)
        self.body = field_body(self.role_id)
        self.calls = []
        self.connections = []
        self.closed = []
        self.handler = None
        self.end_after_move = end_after_move

    def commands(self, *, mutations_only=False):
        return [command for command, _ in self.calls
                if not mutations_only or command in SALT_WRITE]

    def roster_body(self):
        return {'info':{'id':10,'name':'测试团','members':{
            self.role_id:{'roleId':int(self.role_id),'name':'小号'+self.role_id,'job':999,'online':0},
            '999':{'roleId':999,'name':'副团长','job':2,'online':0}}}}

    async def request(self, command, params):
        self.calls.append((command, copy.deepcopy(params)))
        if self.handler:
            override = await self.handler(command, params)
            if override is not DEFAULT:
                return copy.deepcopy(override)
        if command == 'role_getroleinfo':
            return {'role': {'roleId': int(self.role_id), 'name': '小号' + self.role_id,
                             'legionId':10,'battleTeam': {'0': {'heroId': 101}}}}
        if command == 'legion_getinfo':
            return self.roster_body()
        if command == 'legion_getbattlefield':
            return {'info': {'battlefieldId': 'test', 'sid': 'salt:' + self.role_id,
                             'canEnterWar': True}}
        if command == 'war_getbattlefieldinfo':
            return copy.deepcopy(self.body)
        if command == 'war_enterbattlefield':
            return {}
        if command == 'war_setbattleteam':
            self.body['battlefield']['roles'][self.role_id]['state'] = 'idle'
            return {}
        if command == 'war_startmarch':
            self.body['battlefield']['roles'][self.role_id]['state'] = 'march'
            self.body['battlefield']['marches']['7'] = {
                'id': 7, 'codeId': int(self.role_id), 'to': copy.deepcopy(params['target']),
                'endTime': int(time.time()) + 60,
            }
            if self.end_after_move:
                self.body['battlefield']['state'] = 'ended'
            return {}
        if command == 'war_speedup':
            self.body['battlefield']['marches']['7']['endTime'] -= 20
            return {}
        raise AssertionError('Unsupported fake command: ' + command)


class FakeSaltFactory:
    def __init__(self, scenarios):
        self.scenarios = scenarios

    def __call__(self, credentials):
        scenario = self.scenarios[credentials['fixture_role_id']]
        stage = 'salt' if credentials.get('extras', {}).get('sid2') else 'main'

        class Session:
            async def __aenter__(self):
                scenario.connections.append(stage)
                return self

            async def __aexit__(self, *_):
                scenario.closed.append(stage)

            async def request(self, command, params):
                return await scenario.request(command, params)

        return Session()


class FastPacing:
    """Shorten queue sleeps while preserving actual task/event ordering."""
    def __getattr__(self, name):
        return getattr(asyncio, name)

    async def sleep(self, delay):
        await asyncio.sleep(min(delay, .003))


class RunnerResilienceTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(self.temp.name)
        self.scenarios = {}
        self.runner = Runner(self.store, salt_factory=FakeSaltFactory(self.scenarios))
        self.pacing_patch = patch.object(jobs, 'asyncio', FastPacing())
        self.pacing_patch.start()

    async def asyncTearDown(self):
        try:
            await self.runner.close()
        finally:
            self.pacing_patch.stop()
            self.store.db.close()
            self.temp.cleanup()

    def account(self, role_id, *, end_after_move=False):
        role_id = str(role_id)
        self.scenarios[role_id] = Scenario(role_id, end_after_move=end_after_move)
        credentials = {'url': 'ws://offline.invalid/agent', 'roleToken': 'offline-only',
                       'fixture_role_id': role_id, 'version': 'fixture', 'extras': {}}
        account_id = self.store.save_account('fixture' + role_id, '创世', '测试组',
                                             credentials, 'fixture:' + role_id)
        self.store.mark_account(account_id, 'verified', {'roleId': role_id})
        self.store.set_setting('club:'+account_id,parse_roster(self.scenarios[role_id].roster_body(),
            account_id=account_id,own_role_id=role_id,legion_id=10))
        self.store.set_setting('follow:'+account_id,{'accountId':account_id,'ownRoleId':role_id,
            'legionId':'10','leaderRoleId':'999','leaderName':'副团长','speed':True})
        return account_id, self.scenarios[role_id]

    def item(self, job, account):
        return self.store.rows('SELECT * FROM items WHERE job_id=? AND account_id=?',
                               (job, account))[0]

    async def complete(self, job):
        task = self.runner.tasks.get(job)
        if task:
            await asyncio.wait_for(asyncio.shield(task), 2)

    async def wait_until(self, predicate):
        async def wait():
            while not predicate():
                await asyncio.sleep(.001)
        await asyncio.wait_for(wait(), 2)

    async def test_one_account_rejection_or_disconnect_does_not_stop_peer(self):
        for kind in ('rejected', 'disconnected'):
            with self.subTest(kind=kind):
                bad, failed = self.account(101 if kind == 'rejected' else 103)
                good, healthy = self.account(102 if kind == 'rejected' else 104,
                                              end_after_move=True)

                async def reject(command, params):
                    if command == 'war_startmarch':
                        raise GameError(kind, 10000)
                    return DEFAULT

                failed.handler = reject
                job = self.runner.create('salt_follow', [bad, good])
                await self.complete(job)
                self.assertEqual(self.item(job, bad)['state'], 'failed')
                self.assertEqual(self.item(job, good)['state'], 'done')
                self.assertEqual(failed.commands(mutations_only=True), ['war_startmarch'])
                self.assertEqual(healthy.commands(mutations_only=True), ['war_startmarch'])
                self.assertEqual(failed.connections, ['main', 'salt'])
                self.assertEqual(sorted(failed.closed), ['main', 'salt'])
                self.assertEqual(sorted(healthy.closed), ['main', 'salt'])
                self.assertEqual(self.store.account(good)['state'], 'verified')
                self.assertEqual(self.store.rows('SELECT state FROM jobs WHERE id=?', (job,))[0]['state'],
                                 'partial')

    async def test_snapshot_disconnect_reconnects_this_account_and_peer_keeps_running(self):
        recovering,bad=self.account(721,end_after_move=True)
        peer,good=self.account(722,end_after_move=True)
        reads=0
        async def drop_once(command,params):
            nonlocal reads
            if command=='war_getbattlefieldinfo':
                reads+=1
                if reads==2:raise GameError('disconnected')
            return DEFAULT
        bad.handler=drop_once
        job=self.runner.create('salt_follow',[recovering,peer])
        await self.wait_until(lambda:self.store.setting('saltConnection:'+recovering,{}).get('state')=='reconnecting')
        await self.wait_until(lambda:self.item(job,peer)['state']=='done')
        await self.complete(job)
        self.assertEqual(self.item(job,recovering)['state'],'done')
        self.assertEqual(bad.commands().count('role_getroleinfo'),2)
        self.assertEqual(bad.commands(mutations_only=True),['war_startmarch'])
        self.assertEqual(good.commands(mutations_only=True),['war_startmarch'])
        self.assertEqual(self.store.setting('saltConnection:'+recovering)['state'],'finished')

    async def test_stop_cancels_reconnect_backoff_without_new_connection(self):
        account,scenario=self.account(723)
        backoff=asyncio.Event();release=asyncio.Event()
        store=self.store
        class HeldBackoff(FastPacing):
            async def sleep(self,delay):
                if delay>.01 and store.setting('saltConnection:'+account,{}).get('state')=='reconnecting':
                    backoff.set();await release.wait()
                else:await super().sleep(delay)
        async def drop(command,params):
            if command=='war_getbattlefieldinfo':raise GameError('disconnected')
            return DEFAULT
        scenario.handler=drop
        with patch.object(jobs,'asyncio',HeldBackoff()):
            job=self.runner.create('salt_follow',[account])
            await asyncio.wait_for(backoff.wait(),5)
            self.runner.control(job,'stop');release.set()
            await self.complete(job)
        self.assertEqual(self.item(job,account)['state'],'stopped')
        self.assertEqual(scenario.commands().count('role_getroleinfo'),1)
        self.assertEqual(scenario.commands(mutations_only=True),[])

    async def test_unresolved_timeout_does_not_retry_or_reconnect(self):
        account, scenario = self.account(101)

        async def timeout(command, params):
            if command == 'war_startmarch':
                raise GameError('uncertain')
            return DEFAULT

        scenario.handler = timeout
        job = self.runner.create('salt_follow', [account])
        await self.complete(job)
        self.assertEqual(self.item(job, account)['state'], 'uncertain')
        self.assertEqual(scenario.commands(mutations_only=True), ['war_startmarch'])
        self.assertEqual(scenario.commands()[-1], 'war_getbattlefieldinfo')
        self.assertEqual(scenario.connections, ['main', 'salt'])
        self.assertEqual(sorted(scenario.closed), ['main', 'salt'])

    async def test_success_ack_without_state_effect_stops_before_a_later_retry(self):
        for command in ('war_startmarch', 'war_speedup'):
            with self.subTest(command=command):
                account, scenario = self.account(101 if command == 'war_startmarch' else 102)
                if command == 'war_speedup':
                    scenario.body['battlefield']['roles']['102']['state'] = 'march'
                    scenario.body['battlefield']['marches']['7'] = {
                        'id': 7, 'codeId': 102, 'to': {'x': 3, 'y': 3},
                        'endTime': int(time.time()) + 60,
                    }

                async def stale_success(requested, params):
                    if requested == command:
                        return {}  # Apparent acknowledgement; no state effect.
                    return DEFAULT

                scenario.handler = stale_success
                job = self.runner.create('salt_follow', [account])
                await self.complete(job)
                self.assertEqual(self.item(job, account)['state'], 'uncertain')
                self.assertEqual(scenario.commands(mutations_only=True), [command])
                self.assertEqual(scenario.commands()[-1], 'war_getbattlefieldinfo')
                self.assertEqual(scenario.connections, ['main', 'salt'])

    async def test_speed_finishing_the_march_is_confirmed_without_another_speed(self):
        account, scenario = self.account(101)
        scenario.body['battlefield']['roles']['101']['state'] = 'march'
        scenario.body['battlefield']['marches']['7'] = {
            'id': 7, 'codeId': 101, 'to': {'x': 3, 'y': 3},
            'endTime': int(time.time()) + 60,
        }

        async def finish_on_speed(command, params):
            if command == 'war_speedup':
                scenario.body['battlefield']['marches'].clear()
                scenario.body['battlefield']['roles']['101'].update(
                    state='idle', position={'x': 3, 'y': 3})
                scenario.body['battlefield']['state'] = 'ended'
                return {}
            return DEFAULT

        scenario.handler = finish_on_speed
        job = self.runner.create('salt_follow', [account])
        await self.complete(job)
        self.assertEqual(self.item(job, account)['state'], 'done')
        self.assertEqual(scenario.commands(mutations_only=True), ['war_speedup'])
        self.assertEqual(scenario.commands().count('war_speedup'), 1)

    async def test_field_already_ended_never_enters_or_forms_a_team(self):
        for expiry_only in (False, True):
            with self.subTest(expiry_only=expiry_only):
                account, scenario = self.account(101 if expiry_only else 102)
                scenario.body['battlefield']['roles'][scenario.role_id]['state'] = 'watching'
                if expiry_only:
                    scenario.body['battlefield']['endTime'] = int(time.time()) - 1
                else:
                    scenario.body['battlefield']['state'] = 'ended'
                job = self.runner.create('salt_follow', [account])
                await self.complete(job)
                self.assertEqual(self.item(job, account)['state'], 'done')
                self.assertNotIn('war_enterbattlefield', scenario.commands())
                self.assertEqual(scenario.commands(mutations_only=True), [])

    async def test_field_ending_during_enter_never_forms_or_moves(self):
        account, scenario = self.account(101)
        scenario.body['battlefield']['roles']['101']['state'] = 'watching'

        async def end_at_entry(command, params):
            if command == 'war_enterbattlefield':
                scenario.body['battlefield']['state'] = 'ended'
            return DEFAULT

        scenario.handler = end_at_entry
        job = self.runner.create('salt_follow', [account])
        await self.complete(job)
        self.assertEqual(self.item(job, account)['state'], 'done')
        self.assertIn('war_enterbattlefield', scenario.commands())
        self.assertEqual(scenario.commands(mutations_only=True), [])

    async def test_ended_field_can_close_after_leader_disappears(self):
        account, scenario = self.account(101)
        scenario.body['battlefield']['state'] = 'ended'
        scenario.body['battlefield']['roles'].pop('999')
        scenario.body['roleMap'].pop('999')
        job = self.runner.create('salt_follow', [account])
        await self.complete(job)
        self.assertEqual(self.item(job, account)['state'], 'done')
        self.assertEqual(scenario.commands(mutations_only=True), [])
        self.assertNotIn('war_enterbattlefield', scenario.commands())

    async def test_formation_timeout_is_never_replayed(self):
        for acknowledged_state in (False, True):
            with self.subTest(acknowledged_state=acknowledged_state):
                account, scenario = self.account(101 if acknowledged_state else 102,
                                                  end_after_move=True)
                scenario.body['battlefield']['roles'][scenario.role_id]['state'] = 'watching'

                async def uncertain_formation(command, params):
                    if command == 'war_setbattleteam':
                        if acknowledged_state:
                            scenario.body['battlefield']['roles'][scenario.role_id]['state'] = 'idle'
                        raise GameError('uncertain')
                    return DEFAULT

                scenario.handler = uncertain_formation
                job = self.runner.create('salt_follow', [account])
                await self.complete(job)
                self.assertEqual(self.item(job, account)['state'],
                                 'done' if acknowledged_state else 'uncertain')
                self.assertEqual(scenario.commands().count('war_setbattleteam'), 1)
                self.assertEqual(scenario.connections, ['main', 'salt'])
                self.assertEqual(scenario.commands(mutations_only=True),
                                 ['war_setbattleteam', 'war_startmarch'] if acknowledged_state
                                 else ['war_setbattleteam'])

    async def test_pause_and_stop_during_snapshot_prevent_pending_action(self):
        account, scenario = self.account(101)
        snapshot_waiting = asyncio.Event()
        release_snapshot = asyncio.Event()
        entered = False

        async def blocked_read(command, params):
            nonlocal entered
            if command == 'war_enterbattlefield':
                entered = True
            elif command == 'war_getbattlefieldinfo' and entered:
                value = copy.deepcopy(scenario.body)
                snapshot_waiting.set()
                await release_snapshot.wait()
                return value
            return DEFAULT

        scenario.handler = blocked_read
        job = self.runner.create('salt_follow', [account])
        await asyncio.wait_for(snapshot_waiting.wait(), 2)
        self.runner.control(job, 'pause')
        release_snapshot.set()
        await self.wait_until(lambda: self.item(job, account)['state'] == 'paused')
        self.assertEqual(scenario.commands(mutations_only=True), [])
        self.runner.control(job, 'stop')
        await self.complete(job)
        self.assertEqual(self.item(job, account)['state'], 'stopped')
        self.assertEqual(scenario.commands(mutations_only=True), [])

    async def test_resume_rereads_field_that_ended_while_paused(self):
        account, scenario = self.account(101)
        snapshot_waiting = asyncio.Event()
        release_snapshot = asyncio.Event()
        entered = False
        blocked = False

        async def old_inflight_snapshot(command, params):
            nonlocal entered, blocked
            if command == 'war_enterbattlefield':
                entered = True
            elif command == 'war_getbattlefieldinfo' and entered and not blocked:
                blocked = True
                value = copy.deepcopy(scenario.body)
                snapshot_waiting.set()
                await release_snapshot.wait()
                return value
            return DEFAULT

        scenario.handler = old_inflight_snapshot
        job = self.runner.create('salt_follow', [account])
        await asyncio.wait_for(snapshot_waiting.wait(), 2)
        self.runner.control(job, 'pause')
        release_snapshot.set()
        await self.wait_until(lambda: self.item(job, account)['state'] == 'paused')
        scenario.body['battlefield']['state'] = 'ended'
        self.runner.control(job, 'run')
        await self.complete(job)
        self.assertEqual(self.item(job, account)['state'], 'done')
        self.assertEqual(scenario.commands(mutations_only=True), [])

    async def test_brief_pause_and_resume_inside_snapshot_discards_old_field(self):
        account, scenario = self.account(101)
        snapshot_waiting = asyncio.Event()
        release_snapshot = asyncio.Event()
        entered = False
        blocked = False

        async def stale_read(command, params):
            nonlocal entered, blocked
            if command == 'war_enterbattlefield':
                entered = True
            elif command == 'war_getbattlefieldinfo' and entered and not blocked:
                blocked = True
                value = copy.deepcopy(scenario.body)
                snapshot_waiting.set()
                await release_snapshot.wait()
                return value
            return DEFAULT

        scenario.handler = stale_read
        job = self.runner.create('salt_follow', [account])
        await asyncio.wait_for(snapshot_waiting.wait(), 2)
        # Both controls finish while the request is still in flight. No
        # checkpoint gets a chance to observe a paused job in between them.
        self.runner.control(job, 'pause')
        scenario.body['battlefield']['state'] = 'ended'
        self.runner.control(job, 'run')
        release_snapshot.set()
        await self.complete(job)
        self.assertEqual(self.item(job, account)['state'], 'done')
        self.assertEqual(scenario.commands(mutations_only=True), [])
        self.assertGreaterEqual(scenario.commands().count('war_getbattlefieldinfo'), 3)

    async def test_paused_job_does_not_block_another_role_or_share_state(self):
        first_id, first = self.account(101)
        second_id, second = self.account(102, end_after_move=True)
        snapshot_waiting = asyncio.Event()
        release_snapshot = asyncio.Event()
        entered = False

        async def blocked_first_snapshot(command, params):
            nonlocal entered
            if command == 'war_enterbattlefield':
                entered = True
            elif command == 'war_getbattlefieldinfo' and entered:
                value = copy.deepcopy(first.body)
                snapshot_waiting.set()
                await release_snapshot.wait()
                return value
            return DEFAULT

        first.handler = blocked_first_snapshot
        first_job = self.runner.create('salt_follow', [first_id])
        await asyncio.wait_for(snapshot_waiting.wait(), 2)
        self.runner.control(first_job, 'pause')
        release_snapshot.set()
        await self.wait_until(lambda: self.item(first_job, first_id)['state'] == 'paused')
        second_job = self.runner.create('salt_follow', [second_id])
        await self.complete(second_job)
        self.assertEqual(self.item(first_job, first_id)['state'], 'paused')
        self.assertEqual(self.item(second_job, second_id)['state'], 'done')
        self.assertEqual(first.commands(mutations_only=True), [])
        self.assertEqual(second.commands(mutations_only=True), ['war_startmarch'])
        self.assertEqual(self.store.setting('salt:' + first_id)['self']['code'], 101)
        self.assertEqual(self.store.setting('salt:' + second_id)['self']['code'], 102)
        self.runner.control(first_job, 'stop')
        await self.complete(first_job)
        self.assertEqual(self.item(first_job, first_id)['state'], 'stopped')


if __name__ == '__main__':
    unittest.main(verbosity=2)
