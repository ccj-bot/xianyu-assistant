"""Reward queue integration fixtures; no sockets, accounts or game credentials."""
import asyncio
from copy import deepcopy
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import jobs
from game_client import GameError
from jobs import Runner
from storage import Store


NOW = 1792800000
TODAY = 1792771200
MONDAY = 1792339200
DEFAULT = object()


def role_body(role_id=42, *, pending=True, tasks=False):
    role = {'roleId': role_id, 'serverId': 1, 'name': 'offline reward fixture',
            'cardTime': {'1': {'expireTime': 0, 'lastClaimTime': NOW}},
            'signInReward': {'1': -NOW if pending else NOW}}
    if tasks:
        role['dailyTask'] = {'dailyTime': TODAY, 'weekTime': MONDAY,
            'complete': {'7': 3}, 'dailyPoint': 30, 'weekPoint': 100,
            'dailyReward': {}, 'weekReward': {}}
    return {'role': role}


def checked_config(provider='cs'):
    return {'provider': provider, 'version': 'fixture-current', 'current': True,
            'source': 'offline checked fixture', 'serverId': 1,
            'tables': {'DailyTaskConf': [{'id': 101, 'completeCondition': 7,
                                         'completeValue': 3, 'rewardPoints': 5}],
                       'DayLimitConf': [{'id': 9, 'limit': 30}],
                       'WeekLimitConf': [{'id': 17, 'limit': 100}],
                       'SignConf': [{'id': 1}, {'id': 2}]}}


def checked_card_config(provider='dream'):
    return {'provider': provider, 'version': 'fixture-current', 'current': True,
            'source': 'offline checked card fixture', 'serverId': 1,
            'tables': {'CardConf': [{'id': 1, 'cardSpend': 0},
                                    {'id': 4001, 'cardSpend': 10},
                                    {'id': 4002, 'cardSpend': 20},
                                    {'id': 4003, 'cardSpend': 30}]}}


class Scenario:
    def __init__(self, body=None, *, server_time_ms=NOW * 1000):
        self.body = deepcopy(body if body is not None else role_body())
        self.server_time_ms = server_time_ms
        self.calls = []
        self.role_reads = 0
        self.connections = 0
        self.closed = 0
        self.handler = None
        self.read_handler = None
        self.version_body = {'dataBundleVer': 'fixture-current'}
        self.version_error = None

    def writes(self):
        return [(command, params) for command, params in self.calls
                if command not in ('role_getroleinfo', 'system_getdatabundlever')]

    async def request(self, command, params):
        self.calls.append((command, deepcopy(params)))
        if command == 'role_getroleinfo':
            self.role_reads += 1
            snapshot = deepcopy(self.body)
            if self.read_handler:
                await self.read_handler(self.role_reads, snapshot)
            return snapshot
        if command == 'system_getdatabundlever':
            if params != {'isAudit': False}:
                raise AssertionError('Unexpected version query parameters: ' + repr(params))
            if self.version_error:
                raise self.version_error
            return deepcopy(self.version_body)
        if self.handler:
            result = await self.handler(command, params)
            if result is not DEFAULT:
                return result
        if command == 'system_signinreward' and params == {}:
            self.body['role']['signInReward'] = {
                day: abs(value) for day, value in self.body['role']['signInReward'].items()}
            return {}
        if command == 'card_claimreward' and set(params) == {'cardId'}:
            state = self.body['role']['cardTime'].setdefault(str(params['cardId']), {})
            state['lastClaimTime'] = self.server_time_ms // 1000
            return {}
        if command == 'task_claimdailypoint' and params == {'taskId': 101}:
            self.body['role']['dailyTask']['complete']['7'] = -3
            return {}
        if command == 'task_claimdailyreward' and params == {'rewardId': 9}:
            self.body['role']['dailyTask']['dailyReward']['9'] = True
            return {}
        if command == 'task_claimweekreward' and params == {'rewardId': 17}:
            self.body['role']['dailyTask']['weekReward']['17'] = True
            return {}
        raise AssertionError('Unexpected fixture write: ' + repr((command, params)))


class FakeFactory:
    def __init__(self, scenarios):
        self.scenarios = scenarios

    def __call__(self, credentials):
        scenario = self.scenarios[credentials['fixtureId']]

        class Client:
            @property
            def server_time_ms(self):
                return scenario.server_time_ms

            async def __aenter__(self):
                scenario.connections += 1
                return self

            async def __aexit__(self, *_):
                scenario.closed += 1

            async def request(self, command, params):
                return await scenario.request(command, params)

        return Client()


class FastPacing:
    def __getattr__(self, name):
        return getattr(asyncio, name)

    async def sleep(self, delay):
        await asyncio.sleep(min(delay, .002))


class RewardQueueTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(self.temp.name)
        self.scenarios = {}
        factory = FakeFactory(self.scenarios)
        self.runner = Runner(self.store, client_factory=factory, rewards_factory=factory)
        self.pacing = patch.object(jobs, 'asyncio', FastPacing())
        self.pacing.start()

    async def asyncTearDown(self):
        try:
            await self.runner.close()
        finally:
            self.pacing.stop()
            self.store.db.close()
            self.temp.cleanup()

    def account(self, body=None, *, provider='cs', server_time_ms=NOW * 1000):
        key = str(len(self.scenarios) + 1)
        scenario = Scenario(body, server_time_ms=server_time_ms)
        self.scenarios[key] = scenario
        role_id = str(scenario.body['role']['roleId'])
        credentials = {'url': 'ws://offline.invalid/agent', 'roleToken': 'fixture-only',
                       'sessionProvider': provider, 'serverId': 1, 'fixtureId': key,
                       'version': 'fixture', 'extras': {}}
        account_id = self.store.save_account('fixture-' + key,
            {'cs': '创世', 'wushuang': '无双', 'dream': '梦想'}[provider], 'fixture',
            credentials, 'fixture:' + key)
        self.store.mark_account(account_id, 'verified',
            {'roleId': role_id, 'serverId': 1, 'sessionProvider': provider})
        return account_id, scenario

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

    async def test_explicit_negative_sign_claim_is_empty_params_reverified_and_not_repeated(self):
        account, scenario = self.account()
        job = self.runner.create('daily_rewards', [account])
        await self.complete(job)
        self.assertEqual(scenario.writes(), [('system_signinreward', {})])
        write_index = next(i for i, (cmd, _) in enumerate(scenario.calls) if cmd == 'system_signinreward')
        self.assertEqual(scenario.calls[write_index + 1][0], 'role_getroleinfo')
        self.assertGreater(scenario.body['role']['signInReward']['1'], 0)
        self.assertIn('已核对 1 项', self.item(job, account)['note'])
        self.assertEqual(self.item(job, account)['state'], 'partial')
        self.assertEqual((scenario.connections, scenario.closed), (1, 1))

        # A second invocation sees the confirmed state rather than replaying a
        # previously available action or a cached pre-claim role snapshot.
        second = self.runner.create('daily_rewards', [account])
        await self.complete(second)
        self.assertEqual(scenario.writes(), [('system_signinreward', {})])
        self.assertIn('已核对 0 项', self.item(second, account)['note'])

    async def test_explicit_negative_sign_day_cursor_claims_once_even_when_in_future(self):
        body = role_body()
        body['role']['signInReward']['2'] = -(NOW + 3600)
        account, scenario = self.account(body)
        job = self.runner.create('daily_rewards', [account])
        await self.complete(job)
        self.assertEqual(scenario.writes(), [('system_signinreward',{})])
        self.assertEqual(self.item(job, account)['state'], 'partial')
        blocked = self.store.setting('rewards:' + account)['blocked']
        self.assertFalse(any(row['feature']=='每日签到' for row in blocked))
        self.assertEqual(self.store.setting('rewards:'+account)['signin']['status'],'confirmed')
        self.assertEqual(self.store.account(account)['state'], 'verified')

    async def test_missing_config_never_guesses_task_or_reward_ids(self):
        account, scenario = self.account(role_body(pending=False, tasks=True))
        job = self.runner.create('daily_rewards', [account])
        await self.complete(job)
        self.assertEqual(scenario.writes(), [])
        self.assertFalse(any(cmd == 'system_getdatabundlever' for cmd, _ in scenario.calls))
        self.assertEqual(self.item(job, account)['state'], 'partial')
        blocked = self.store.setting('rewards:' + account)['blocked']
        self.assertEqual({row['feature'] for row in blocked},
                         {'日常任务积分', '每日档位奖励', '每周档位奖励'})
        self.assertEqual({row['reason'] for row in blocked}, {'该端当前规则尚未核实'})

    async def test_missing_server_clock_blocks_an_explicit_pending_sign(self):
        account, scenario = self.account(server_time_ms=None)
        job = self.runner.create('daily_rewards', [account])
        await self.complete(job)
        self.assertEqual(scenario.writes(), [])
        self.assertEqual(self.item(job, account)['state'], 'partial')
        self.assertIn({'feature': '每日签到', 'reason': '未取得游戏服务器时间'},
                      self.store.setting('rewards:' + account)['blocked'])

    async def test_timed_out_write_is_uncertain_with_no_reconnect_or_retry(self):
        account, scenario = self.account()

        async def timeout(command, params):
            raise GameError('uncertain')

        scenario.handler = timeout
        job = self.runner.create('daily_rewards', [account])
        await self.complete(job)
        self.assertEqual(scenario.writes(), [('system_signinreward', {})])
        self.assertEqual(self.item(job, account)['state'], 'uncertain')
        self.assertIn('未自动重发', self.item(job, account)['note'])
        self.assertEqual((scenario.connections, scenario.closed), (1, 1))

    async def test_success_ack_without_confirmed_state_is_uncertain_and_never_replayed(self):
        account, scenario = self.account()

        async def acknowledge_without_effect(command, params):
            return {}

        scenario.handler = acknowledge_without_effect
        job = self.runner.create('daily_rewards', [account])
        await self.complete(job)
        self.assertEqual(scenario.writes(), [('system_signinreward', {})])
        self.assertEqual(self.item(job, account)['state'], 'uncertain')
        self.assertEqual(scenario.calls[-1][0], 'role_getroleinfo')

    async def test_rejected_write_remains_partial_and_is_not_retried_from_unchanged_state(self):
        account, scenario = self.account()

        async def reject(command, params):
            raise GameError('rejected', 10000)

        scenario.handler = reject
        job = self.runner.create('daily_rewards', [account])
        await self.complete(job)
        self.assertEqual(scenario.writes(), [('system_signinreward', {})])
        self.assertEqual(self.item(job, account)['state'], 'partial')
        self.assertIn('1 项被拒绝', self.item(job, account)['note'])
        self.assertEqual(self.store.account(account)['state'], 'verified')

    async def test_initial_pause_then_stop_opens_no_client_and_sends_no_requests(self):
        account, scenario = self.account()
        job = self.runner.create('daily_rewards', [account])
        self.runner.control(job, 'pause')
        await self.wait_until(lambda: self.item(job, account)['state'] == 'paused')
        self.assertEqual(scenario.calls, [])
        self.assertEqual(scenario.connections, 0)
        self.runner.control(job, 'stop')
        await self.complete(job)
        self.assertEqual(scenario.calls, [])
        self.assertEqual(self.item(job, account)['state'], 'stopped')

    async def test_pause_then_stop_during_role_read_prevents_all_pending_writes(self):
        account, scenario = self.account()
        started, release = asyncio.Event(), asyncio.Event()

        async def block_read(number, snapshot):
            if number == 1:
                started.set()
                await release.wait()

        scenario.read_handler = block_read
        job = self.runner.create('daily_rewards', [account])
        await asyncio.wait_for(started.wait(), 2)
        self.runner.control(job, 'pause')
        release.set()
        await self.wait_until(lambda: self.item(job, account)['state'] == 'paused')
        self.assertEqual(scenario.writes(), [])
        self.runner.control(job, 'stop')
        await self.complete(job)
        self.assertEqual(scenario.writes(), [])
        self.assertEqual(self.item(job, account)['state'], 'stopped')

    async def test_initial_role_crossing_pause_is_not_used_after_external_claim(self):
        account, scenario = self.account()
        started, release = asyncio.Event(), asyncio.Event()

        async def block_initial(number, snapshot):
            if number == 1:
                started.set()
                await release.wait()

        scenario.read_handler = block_initial
        job = self.runner.create('daily_rewards', [account])
        await asyncio.wait_for(started.wait(), 2)
        self.runner.control(job, 'pause')
        scenario.body['role']['signInReward']['1'] = NOW
        release.set()
        await self.wait_until(lambda: self.item(job, account)['state'] == 'paused')
        self.assertEqual(scenario.writes(), [])
        self.runner.control(job, 'run')
        await self.complete(job)
        self.assertEqual(scenario.writes(), [])
        self.assertGreaterEqual(scenario.role_reads, 2)
        self.assertIn('已核对 0 项', self.item(job, account)['note'])

    async def test_brief_pause_and_resume_during_planning_read_discards_old_snapshot(self):
        account, scenario = self.account()
        started, release = asyncio.Event(), asyncio.Event()

        async def block_planning(number, snapshot):
            if number == 2:
                started.set()
                await release.wait()

        scenario.read_handler = block_planning
        job = self.runner.create('daily_rewards', [account])
        await asyncio.wait_for(started.wait(), 2)
        self.runner.control(job, 'pause')
        self.runner.control(job, 'run')
        scenario.body['role']['signInReward']['1'] = NOW
        release.set()
        await self.complete(job)
        self.assertEqual(scenario.writes(), [])
        self.assertGreaterEqual(scenario.role_reads, 3)
        self.assertIn('已核对 0 项', self.item(job, account)['note'])

    async def test_fresh_post_claim_state_replaces_older_available_actions(self):
        account, scenario = self.account(role_body(tasks=True))
        self.store.set_setting('dailyConfig:cs:1', checked_config())

        async def claim_and_complete_other_rewards(command, params):
            self.assertEqual(command, 'system_signinreward')
            scenario.body['role']['dailyTask'].update(
                complete={'7': -3}, dailyReward={'9': True}, weekReward={'17': True})
            return DEFAULT

        scenario.handler = claim_and_complete_other_rewards
        job = self.runner.create('daily_rewards', [account])
        await self.complete(job)
        self.assertEqual(scenario.writes(), [('system_signinreward', {})])
        self.assertEqual(self.item(job, account)['state'], 'done')
        self.assertIn('已核对 1 项', self.item(job, account)['note'])

    async def test_matching_runtime_config_version_allows_only_configured_earned_claims(self):
        account, scenario = self.account(role_body(pending=False, tasks=True))
        self.store.set_setting('dailyConfig:cs:1', checked_config())
        job = self.runner.create('daily_rewards', [account])
        await self.complete(job)
        self.assertEqual(scenario.writes(), [
            ('task_claimdailypoint', {'taskId': 101}),
            ('task_claimdailyreward', {'rewardId': 9}),
            ('task_claimweekreward', {'rewardId': 17})])
        version_reads = [(i, params) for i, (cmd, params) in enumerate(scenario.calls)
                         if cmd == 'system_getdatabundlever']
        self.assertTrue(version_reads)
        self.assertTrue(all(params == {'isAudit': False} for _, params in version_reads))
        first_claim = next(i for i, (cmd, _) in enumerate(scenario.calls) if cmd.startswith('task_claim'))
        self.assertLess(version_reads[0][0], first_claim)
        self.assertEqual(self.item(job, account)['state'], 'done')
        self.assertIn('已核对 3 项', self.item(job, account)['note'])
        self.assertEqual((scenario.connections, scenario.closed), (1, 1))

    async def test_mismatching_runtime_version_blocks_all_config_dependent_claims(self):
        account, scenario = self.account(role_body(pending=False, tasks=True))
        scenario.version_body = {'dataBundleVer': 'new-runtime-version'}
        config = checked_config()
        self.store.set_setting('dailyConfig:cs:1', config)
        job = self.runner.create('daily_rewards', [account])
        await self.complete(job)
        self.assertTrue(any(cmd == 'system_getdatabundlever' for cmd, _ in scenario.calls))
        self.assertEqual(scenario.writes(), [])
        self.assertEqual(self.item(job, account)['state'], 'partial')
        blocked = self.store.setting('rewards:' + account)['blocked']
        self.assertEqual({row['feature'] for row in blocked},
                         {'日常任务积分', '每日档位奖励', '每周档位奖励'})
        self.assertEqual(self.store.account(account)['state'], 'verified')
        self.assertEqual(self.store.setting('dailyConfig:cs:1'), config)

    async def test_rejected_runtime_version_read_only_blocks_config_claims_and_keeps_pending_sign(self):
        account, scenario = self.account(role_body(tasks=True))
        scenario.version_error = GameError('rejected', 10000)
        self.store.set_setting('dailyConfig:cs:1', checked_config())
        job = self.runner.create('daily_rewards', [account])
        await self.complete(job)
        self.assertTrue(any(cmd == 'system_getdatabundlever' for cmd, _ in scenario.calls))
        self.assertEqual(scenario.writes(), [('system_signinreward', {})])
        self.assertEqual(self.item(job, account)['state'], 'partial')
        self.assertIn('已核对 1 项', self.item(job, account)['note'])
        blocked = self.store.setting('rewards:' + account)['blocked']
        self.assertEqual({row['feature'] for row in blocked},
                         {'日常任务积分', '每日档位奖励', '每周档位奖励'})
        self.assertEqual(self.store.account(account)['state'], 'verified')

    async def test_stale_stored_config_is_not_revalidated_as_current(self):
        account, scenario = self.account(role_body(pending=False, tasks=True))
        config = checked_config()
        config['current'] = False
        self.store.set_setting('dailyConfig:cs:1', config)
        job = self.runner.create('daily_rewards', [account])
        await self.complete(job)
        self.assertFalse(any(cmd == 'system_getdatabundlever' for cmd, _ in scenario.calls))
        self.assertEqual(scenario.writes(), [])
        self.assertEqual(self.item(job, account)['state'], 'partial')

    async def test_one_accounts_uncertain_write_does_not_stop_healthy_peer(self):
        bad, failed = self.account(role_body(42))
        good, healthy = self.account(role_body(43))

        async def timeout(command, params):
            raise GameError('uncertain')

        failed.handler = timeout
        job = self.runner.create('daily_rewards', [bad, good])
        await self.complete(job)
        self.assertEqual(self.item(job, bad)['state'], 'uncertain')
        self.assertEqual(self.item(job, good)['state'], 'partial')
        self.assertIn('已核对 1 项', self.item(job, good)['note'])
        self.assertEqual(failed.writes(), [('system_signinreward', {})])
        self.assertEqual(healthy.writes(), [('system_signinreward', {})])
        self.assertEqual((failed.closed, healthy.closed), (1, 1))
        self.assertEqual(self.store.account(good)['state'], 'verified')

    async def test_card_rewards_do_not_depend_on_missing_daily_task_tables(self):
        body = role_body(pending=False)
        body['role']['cardTime'] = {'1': {'lastClaimTime': TODAY - 1},
            '4001': {'expireTime': NOW + 100, 'lastClaimTime': TODAY - 1},
            '4002': {'expireTime': NOW - 1, 'lastClaimTime': TODAY - 1}}
        account, scenario = self.account(body)
        job = self.runner.create('daily_rewards', [account])
        await self.complete(job)
        self.assertEqual(scenario.writes(), [('card_claimreward', {'cardId': 1}),
                                             ('card_claimreward', {'cardId': 4001})])
        value = self.store.setting('rewards:' + account)
        cards = {r['cardId']: r for r in value['cards']}
        self.assertEqual(value['completed'], 2)
        self.assertEqual(cards[1]['status'], 'confirmed')
        self.assertEqual(cards[4001]['status'], 'confirmed')
        self.assertEqual(cards[4002]['status'], 'expired')
        self.assertEqual(cards[4003]['status'], 'not_owned')
        self.assertTrue(cards[1]['confirmedThisRun'])
        self.assertEqual(cards[1]['lastClaimTime'], NOW)
        second = self.runner.create('daily_rewards', [account])
        await self.complete(second)
        self.assertEqual(len(scenario.writes()), 2)
        self.assertEqual(self.store.setting('rewards:' + account)['cards'][0]['status'], 'claimed')

    async def test_empty_paid_card_state_remains_unknown_while_free_card_is_claimed(self):
        body = role_body(pending=False)
        body['role']['cardTime'] = {'1': {'lastClaimTime': TODAY - 1}, '4003': {}}
        account, scenario = self.account(body)
        job = self.runner.create('daily_rewards', [account])
        await self.complete(job)
        self.assertEqual(scenario.writes(), [('card_claimreward', {'cardId': 1})])
        cards = {r['cardId']: r for r in self.store.setting('rewards:' + account)['cards']}
        self.assertEqual(cards[4003]['status'], 'blocked')
        self.assertNotIn('expireTime', cards[4003])
        self.assertNotIn('lastClaimTime', cards[4003])

    async def test_dream_scoped_card_config_is_verified_on_the_same_connection(self):
        body = role_body(pending=False)
        body['role']['cardTime']['1'] = {'expireTime': NOW + 1000, 'lastClaimTime': TODAY - 1}
        account, scenario = self.account(body, provider='dream')
        self.store.set_setting('cardConfig:dream:1', checked_card_config())
        job = self.runner.create('daily_rewards', [account])
        await self.complete(job)
        self.assertEqual(scenario.writes(), [('card_claimreward', {'cardId': 1})])
        self.assertLess(next(i for i,(c,_) in enumerate(scenario.calls) if c=='system_getdatabundlever'),
                        next(i for i,(c,_) in enumerate(scenario.calls) if c=='card_claimreward'))
        self.assertEqual(self.store.setting('rewards:' + account)['cards'][0]['status'], 'confirmed')

    async def test_dream_missing_or_mismatching_card_config_cannot_use_another_provider(self):
        for version, candidate in [('fixture-current', None),
                                    ('fixture-current', checked_card_config('cs')),
                                    ('new-version', checked_card_config())]:
            body = role_body(pending=False)
            body['role']['cardTime']['1']['lastClaimTime'] = TODAY - 1
            account, scenario = self.account(body, provider='dream')
            scenario.version_body = {'dataBundleVer': version}
            if candidate:self.store.set_setting('cardConfig:dream:1', candidate)
            else:self.store.set_setting('cardConfig:dream:1', None)
            job = self.runner.create('daily_rewards', [account])
            await self.complete(job)
            self.assertEqual(scenario.writes(), [])
            self.assertEqual(self.item(job, account)['state'], 'partial')

    async def test_card_rejection_is_displayed_and_never_replayed(self):
        body = role_body(pending=False)
        body['role']['cardTime']['1']['lastClaimTime'] = TODAY - 1
        account, scenario = self.account(body)
        async def reject(command, params):
            raise GameError('rejected', 10000)
        scenario.handler = reject
        job = self.runner.create('daily_rewards', [account])
        await self.complete(job)
        self.assertEqual(scenario.writes(), [('card_claimreward', {'cardId': 1})])
        self.assertEqual(self.store.setting('rewards:' + account)['cards'][0]['status'], 'rejected')
        self.assertIn('1 项被拒绝', self.item(job, account)['note'])

    async def test_card_timeout_stops_account_with_an_uncertain_card_result(self):
        body = role_body(pending=False)
        body['role']['cardTime'] = {'1': {'lastClaimTime': TODAY - 1},
            '4001': {'expireTime': NOW + 1000, 'lastClaimTime': TODAY - 1}}
        account, scenario = self.account(body)
        async def timeout(command, params):
            raise GameError('uncertain')
        scenario.handler = timeout
        job = self.runner.create('daily_rewards', [account])
        await self.complete(job)
        self.assertEqual(scenario.writes(), [('card_claimreward', {'cardId': 1})])
        self.assertEqual(self.item(job, account)['state'], 'uncertain')
        self.assertEqual(self.store.setting('rewards:' + account)['cards'][0]['status'], 'uncertain')

    async def test_card_ack_without_new_claim_time_is_not_counted_as_success(self):
        body = role_body(pending=False)
        body['role']['cardTime']['1']['lastClaimTime'] = TODAY - 1
        account, scenario = self.account(body)
        async def acknowledge(command, params):
            return {}
        scenario.handler = acknowledge
        job = self.runner.create('daily_rewards', [account])
        await self.complete(job)
        self.assertEqual(self.item(job, account)['state'], 'uncertain')
        value = self.store.setting('rewards:' + account)
        self.assertEqual(value['completed'], 0)
        self.assertEqual(value['cards'][0]['status'], 'uncertain')
        self.assertEqual(scenario.writes(), [('card_claimreward', {'cardId': 1})])

    async def test_card_readback_after_role_change_cannot_confirm_or_send_next_claim(self):
        body = role_body(pending=False)
        body['role']['cardTime']['1']['lastClaimTime'] = TODAY - 1
        account, scenario = self.account(body)
        async def change_role(command, params):
            scenario.body['role']['roleId'] = 999
            return DEFAULT
        scenario.handler = change_role
        job = self.runner.create('daily_rewards', [account])
        await self.complete(job)
        self.assertEqual(self.item(job, account)['state'], 'failed')
        self.assertEqual(self.store.setting('rewards:' + account)['completed'], 0)
        self.assertEqual(scenario.writes(), [('card_claimreward', {'cardId': 1})])

    async def test_each_planning_read_checks_server_identity_before_any_write(self):
        account, scenario = self.account()
        async def change_server(number,snapshot):
            if number==2:snapshot['role']['serverId']=2
        scenario.read_handler=change_server
        job=self.runner.create('daily_rewards',[account])
        await self.complete(job)
        self.assertEqual(scenario.writes(),[])
        self.assertEqual(self.item(job,account)['state'],'failed')

    async def test_pause_resume_requires_new_runtime_version_before_using_old_tables(self):
        account,scenario=self.account(role_body(pending=False,tasks=True))
        self.store.set_setting('dailyConfig:cs:1',checked_config())
        started,release=asyncio.Event(),asyncio.Event()
        async def block_read(number,snapshot):
            if number==2:
                started.set()
                await release.wait()
        scenario.read_handler=block_read
        job=self.runner.create('daily_rewards',[account])
        await asyncio.wait_for(started.wait(),2)
        self.runner.control(job,'pause')
        scenario.version_body={'dataBundleVer':'changed-during-pause'}
        release.set()
        await self.wait_until(lambda:self.item(job,account)['state']=='paused')
        self.runner.control(job,'run')
        await self.complete(job)
        self.assertEqual(scenario.writes(),[])
        self.assertGreaterEqual(sum(c=='system_getdatabundlever' for c,_ in scenario.calls),2)
        self.assertEqual(self.item(job,account)['state'],'partial')

    async def test_raw_network_error_during_card_claim_is_saved_as_unknown_and_stops(self):
        body=role_body(pending=False)
        body['role']['cardTime']['1']['lastClaimTime']=TODAY-1
        account,scenario=self.account(body)
        async def disconnect(command,params):raise OSError('offline fixture socket closed')
        scenario.handler=disconnect
        job=self.runner.create('daily_rewards',[account])
        await self.complete(job)
        self.assertEqual(scenario.writes(),[('card_claimreward',{'cardId':1})])
        self.assertEqual(self.item(job,account)['state'],'uncertain')
        self.assertEqual(self.store.setting('rewards:'+account)['cards'][0]['status'],'uncertain')

    async def test_already_signed_in_is_displayed_as_claimed(self):
        account,scenario=self.account(role_body(pending=False))
        job=self.runner.create('daily_rewards',[account])
        await self.complete(job)
        self.assertEqual(scenario.writes(),[])
        self.assertEqual(self.store.setting('rewards:'+account)['signin']['status'],'claimed')


if __name__ == '__main__':
    unittest.main(verbosity=2)
