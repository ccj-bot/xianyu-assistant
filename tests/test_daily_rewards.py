"""Offline eligibility and readback checks; no game transport is imported."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from daily_rewards import CLAIM_COMMANDS, DAY, OFFSET, extract_daily_tables, plan_daily_rewards, verify_claim


NOW_MS = 1792735200000
NOW = NOW_MS // 1000
DAY_NO = (NOW + OFFSET) // DAY
TODAY = DAY_NO * DAY - OFFSET
MONDAY = (DAY_NO - (DAY_NO + 3) % 7) * DAY - OFFSET


def role():
    return {'role': {'roleId': 421361, 'serverId': 26501,
                     'signInReward': {'1': NOW - 10},
                     'dailyTask': {'dailyTime': TODAY, 'weekTime': MONDAY,
                                   'complete': {'34': 3}, 'dailyPoint': 25, 'weekPoint': 50,
                                   'dailyReward': {}, 'weekReward': {}}}}


def config(provider='cs'):
    return {'provider': provider, 'version': 'fixture-current-v1', 'current': True,
            'source': 'offline authoritative fixture', 'serverId': 26501,
            'tables': {'DailyTaskConf': [{'id': 701, 'completeCondition': 34,
                                          'completeValue': 3, 'rewardPoints': 5}],
                       'DayLimitConf': [{'id': 910, 'limit': 30}],
                       'WeekLimitConf': [{'id': 1100, 'limit': 100}],
                       'SignConf': [{'id': 1}, {'id': 2}]}}


def plan(body, cfg=None, **kw):
    return plan_daily_rewards(body, cfg, server_time_ms=kw.pop('server_time_ms', NOW_MS), **kw)


def commands(result):
    return [(a['command'], a['params']) for a in result['actions']]


class DailyRewardsPlanningTest(unittest.TestCase):
    def test_points_use_condition_key_but_send_real_config_task_id(self):
        result = plan(role(), config())
        self.assertEqual(commands(result), [('task_claimdailypoint', {'taskId': 701})])
        self.assertEqual(result['actions'][0]['before']['completeCondition'], 34)

    def test_no_projected_point_threshold_until_fresh_role_confirms_claim(self):
        before = role()
        first = plan(before, config())
        self.assertNotIn('task_claimdailyreward', [c for c, _ in commands(first)])
        unchanged = verify_claim(first['actions'][0], before)
        self.assertFalse(unchanged['confirmed'])

        after = copy.deepcopy(before)
        after['role']['dailyTask']['complete']['34'] = -3
        after['role']['dailyTask']['dailyPoint'] = 30
        self.assertTrue(verify_claim(first['actions'][0], after)['confirmed'])
        self.assertEqual(commands(plan(after, config())),
                         [('task_claimdailyreward', {'rewardId': 910})])

    def test_already_claimed_and_unfinished_tasks_never_get_an_action(self):
        for value in (-3, 0, 2):
            body = role()
            body['role']['dailyTask']['complete']['34'] = value
            with self.subTest(value=value):
                self.assertEqual(plan(body, config())['actions'], [])
        body = role()
        body['role']['dailyTask']['complete'] = {}
        self.assertEqual(plan(body, config())['actions'], [])

    def test_daily_and_weekly_reward_ids_and_claimed_maps_are_separate(self):
        body = role()
        task = body['role']['dailyTask']
        task.update(complete={'34': -3}, dailyPoint=100, weekPoint=500,
                    dailyReward={'910': True}, weekReward={'1100': False})
        result = plan(body, config())
        self.assertEqual(commands(result), [('task_claimweekreward', {'rewardId': 1100})])
        action = result['actions'][0]
        self.assertFalse(verify_claim(action, body)['confirmed'])
        task['weekReward']['1100'] = True
        confirmed = verify_claim(action, body)
        self.assertTrue(confirmed['confirmed'])
        self.assertFalse(confirmed['assetVerified'])
        self.assertEqual(plan(body, config())['actions'], [])

    def test_nonsequential_current_table_mapping_never_uses_row_positions(self):
        cfg = config()
        cfg['tables']['DailyTaskConf'] = {'701': cfg['tables']['DailyTaskConf'][0]}
        cfg['tables']['DayLimitConf'] = {'8701': {'id': 8701, 'limit': 10},
                                        '90210': {'id': 90210, 'limit': 80}}
        body = role()
        body['role']['dailyTask']['dailyPoint'] = 35
        self.assertEqual(commands(plan(body, cfg)), [
            ('task_claimdailypoint', {'taskId': 701}),
            ('task_claimdailyreward', {'rewardId': 8701})])

    def test_missing_current_config_blocks_tasks_and_never_guesses_ids(self):
        for cfg, reason in ((None, 'config_missing'),
                            ({**config(), 'current': False}, 'config_not_current'),
                            ({**config(), 'version': ''}, 'config_version_missing'),
                            ({**config(), 'source': ''}, 'config_source_missing')):
            with self.subTest(reason=reason):
                result = plan(role(), cfg)
                self.assertEqual(result['actions'], [])
                self.assertEqual({x['reason'] for x in result['blocked']}, {reason})

    def test_cross_provider_or_server_config_is_not_reused(self):
        for cfg, reason in ((config('wushuang'), 'config_provider_mismatch'),
                            ({**config(), 'serverId': 123}, 'config_server_mismatch')):
            with self.subTest(reason=reason):
                result = plan(role(), cfg)
                self.assertEqual(result['actions'], [])
                self.assertEqual({x['reason'] for x in result['blocked']}, {reason})

    def test_missing_daily_task_does_not_get_zero_defaults_or_a_sync_action(self):
        body = role()
        del body['role']['dailyTask']
        body['role']['signInReward']['2'] = -NOW
        result = plan(body)
        self.assertEqual(commands(result), [('system_signinreward', {})])
        self.assertEqual({(x['feature'], x['reason']) for x in result['blocked']},
                         {('daily_points', 'state_missing'), ('daily_reward', 'state_missing'),
                          ('weekly_reward', 'state_missing')})

    def test_new_snapshot_with_other_role_is_rejected_before_any_feature(self):
        body = role()
        body['role']['signInReward']['2'] = -NOW
        result = plan(body, config(), expected_role_id='999999')
        self.assertEqual(result['actions'], [])
        self.assertEqual({x['reason'] for x in result['blocked']}, {'role_changed'})

    def test_daily_and_weekly_periods_must_be_current_independently(self):
        body = role()
        task = body['role']['dailyTask']
        task.update(dailyTime=TODAY - DAY, weekPoint=100)
        result = plan(body, config())
        self.assertEqual(commands(result), [('task_claimweekreward', {'rewardId': 1100})])
        self.assertEqual({x['feature'] for x in result['blocked']}, {'daily_points', 'daily_reward'})
        task.update(dailyTime=TODAY, weekTime=MONDAY - DAY * 7)
        result = plan(body, config())
        self.assertEqual(commands(result), [('task_claimdailypoint', {'taskId': 701})])
        self.assertIn({'feature': 'weekly_reward', 'reason': 'period_sync_required'}, result['blocked'])

    def test_future_task_period_never_gets_ready_even_inside_clock_skew_at_midnight(self):
        body = role()
        body['role']['dailyTask']['dailyTime'] = TODAY + DAY
        result = plan(body, config(), server_time_ms=(TODAY + DAY - 2) * 1000)
        self.assertFalse(any(a['feature'] in ('daily_points', 'daily_reward') for a in result['actions']))
        self.assertIn({'feature': 'daily_points', 'reason': 'clock_mismatch'}, result['blocked'])

    def test_missing_server_clock_and_seconds_instead_of_ms_never_authorize_claims(self):
        body = role()
        body['role']['signInReward']['2'] = -NOW
        for clock in (None, NOW, True):
            with self.subTest(clock=clock):
                result = plan(body, config(), server_time_ms=clock)
                self.assertEqual(result['actions'], [])
                self.assertEqual({x['reason'] for x in result['blocked']}, {'server_time_missing'})

    def test_invalid_config_does_not_emit_a_partial_task_feature(self):
        for second in ({'id': 702, 'completeCondition': 34, 'completeValue': 1},
                       {'id': 702, 'completeCondition': 35, 'completeValue': True}):
            cfg = config()
            cfg['tables']['DailyTaskConf'].append(second)
            with self.subTest(second=second):
                result = plan(role(), cfg)
                self.assertFalse(any(a['feature'] == 'daily_points' for a in result['actions']))
                self.assertTrue(any(x['feature'] == 'daily_points' for x in result['blocked']))

    def test_provider_variants_and_inputs_are_not_mutated(self):
        for provider in ('cs', 'wushuang', 'dream'):
            body, cfg = role(), config(provider)
            original = copy.deepcopy((body, cfg))
            result = plan(body, cfg, provider=provider)
            with self.subTest(provider=provider):
                self.assertEqual(commands(result), [('task_claimdailypoint', {'taskId': 701})])
                self.assertEqual((body, cfg), original)
                self.assertLessEqual({a['command'] for a in result['actions']}, CLAIM_COMMANDS)


class DailySigninPlanningTest(unittest.TestCase):
    def test_explicit_negative_days_create_one_config_free_claim_and_verify(self):
        body = {'role': {'roleId': 421361, 'signInReward': {'4': -(NOW - DAY), '5': -NOW}}}
        result = plan(body)
        self.assertEqual(commands(result), [('system_signinreward', {})])
        action = result['actions'][0]
        self.assertEqual(action['before']['pendingDays'], [4, 5])
        self.assertFalse(verify_claim(action, body)['confirmed'])
        after = copy.deepcopy(body)
        after['role']['signInReward'] = {'4': NOW, '5': NOW}
        self.assertTrue(verify_claim(action, after)['confirmed'])
        self.assertEqual(plan(after)['actions'], [])
        after['role']['roleId'] = 123
        self.assertEqual(verify_claim(action, after)['reason'], 'role_changed')

    def test_real_dream_future_day_marker_is_an_explicit_pending_signin(self):
        body = {'role': {'roleId': 421361,
                          'signInReward': {'4': -1792684800, '5': -1792771200}}}
        result = plan(body, provider='dream', server_time_ms=1792770746349)
        self.assertEqual(commands(result), [('system_signinreward', {})])
        self.assertEqual(result['actions'][0]['before']['pendingDays'], [4,5])

    def test_negative_midnight_marker_is_pending_for_all_three_provider_clients(self):
        body = {'role': {'roleId': 421361, 'signInReward': {'1': -(TODAY + DAY)}}}
        for provider in ('cs','wushuang','dream'):
            result = plan(body, provider=provider,server_time_ms=(TODAY + DAY - 2) * 1000)
            self.assertEqual(commands(result), [('system_signinreward', {})])

    def test_day_cursor_equal_to_midnight_uses_current_config_to_infer_next_day(self):
        body=role()
        body['role']['signInReward']={'1':TODAY}
        result=plan(body,config())
        signin=next(a for a in result['actions'] if a['feature']=='signin')
        self.assertEqual(signin['before']['pendingDays'],[2])
        self.assertTrue(signin['before']['inferredNextDay'])
        result=plan(body)
        self.assertFalse(any(a['feature']=='signin' for a in result['actions']))
        self.assertIn({'feature':'signin','reason':'config_missing'},result['blocked'])

    def test_positive_future_cursor_does_not_block_other_explicit_pending_days(self):
        body={'role':{'roleId':421361,'signInReward':{'1':TODAY+DAY,'2':-(TODAY+DAY)}}}
        result=plan(body,provider='dream')
        self.assertEqual(commands(result),[('system_signinreward',{})])
        body['role']['signInReward']['2']=TODAY+DAY
        result=plan(body,provider='dream')
        self.assertEqual(result['actions'],[])
        self.assertIn({'feature':'signin','reason':'already_claimed_current_day'},result['skipped'])

    def test_all_positive_current_day_is_skipped_without_sign_config(self):
        result = plan({'role': {'roleId': 1, 'signInReward': {'1': NOW}}})
        self.assertEqual(result['actions'], [])
        self.assertIn({'feature': 'signin', 'reason': 'already_claimed_current_day'}, result['skipped'])

    def test_cross_day_without_config_is_blocked_instead_of_inventing_day_count(self):
        result = plan({'role': {'roleId': 1, 'signInReward': {'1': TODAY - 1}}})
        self.assertEqual(result['actions'], [])
        self.assertIn({'feature': 'signin', 'reason': 'config_missing'}, result['blocked'])

    def test_cross_day_with_current_sign_config_can_claim_configured_next_day(self):
        body = role()
        body['role']['signInReward'] = {'1': TODAY - DAY + 100}
        result = plan(body, config())
        signin = next(a for a in result['actions'] if a['command'] == 'system_signinreward')
        self.assertTrue(signin['before']['inferredNextDay'])
        after = copy.deepcopy(body)
        after['role']['signInReward']['2'] = NOW
        self.assertTrue(verify_claim(signin, after)['confirmed'])
        body['role']['signInReward']['2'] = TODAY - 10
        self.assertIn({'feature': 'signin', 'reason': 'signin_cycle_complete'},
                      plan(body, config())['skipped'])

    def test_missing_and_malformed_sign_state_is_not_treated_as_unclaimed(self):
        for state in (None, [], {'1': True}, {'1': 'pending'}, {1: -NOW, '1': -NOW}):
            with self.subTest(state=state):
                result = plan({'role': {'roleId': 1, 'signInReward': state}})
                self.assertEqual(result['actions'], [])
                self.assertTrue(any(x['feature'] == 'signin' for x in result['blocked']))


class ConfigExtractionTest(unittest.TestCase):
    def test_plain_json_and_cocos_jsonasset_wrapper_produce_same_real_tables(self):
        tables = config()['tables']
        raw = {'UnrelatedConfig': {'1': {'id': 1}}, **copy.deepcopy(tables)}
        wrapped = [1, [], [], [], [], [[0, 'config', raw]]]
        for payload in (raw, json.dumps(raw), json.dumps(wrapped).encode('utf8')):
            with self.subTest(type=type(payload).__name__):
                actual = extract_daily_tables(payload)
                self.assertEqual(actual, tables)
                actual['DailyTaskConf'][0]['id'] = 999
                self.assertEqual(tables['DailyTaskConf'][0]['id'], 701)
        self.assertNotIn('current', extract_daily_tables(raw))

    def test_multiple_sources_and_binary_or_script_input_are_rejected(self):
        for payload in ([config()['tables'], copy.deepcopy(config()['tables'])],
                        b'\xff\x01\x02', 'window.config = {};', {'DailyTaskConf': 'not rows'}):
            with self.subTest(payload=type(payload).__name__), self.assertRaises(ValueError):
                extract_daily_tables(payload)

    def test_missing_tables_cannot_become_an_empty_current_config(self):
        with self.assertRaisesRegex(ValueError, 'config_tables_missing'):
            extract_daily_tables({'some': {'other': []}})


if __name__ == '__main__':
    unittest.main()
