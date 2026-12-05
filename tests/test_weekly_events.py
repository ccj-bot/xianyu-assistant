"""Offline active-week planning and bounded material verification fixtures."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from weekly_events import MAX_COUNT, plan_weekly_events, verify_weekly_action, weekly_events_view

NOW = 1792804358635
START = 1792339200000
END = 1792944000000
RID = '421361'
SID = 26501


def role():
    return {'role': {'roleId': int(RID), 'serverId': SID, 'expireItems': {},
                     'items': {'1001': {'itemId': 1001, 'quantity': 10000, 'ext': ''},
                               '2001': {'itemId': 2001, 'quantity': 10000, 'ext': ''},
                               '2004': {'itemId': 2004, 'quantity': 10000, 'ext': ''}}}}


def activity(provider='dream'):
    info = {}
    entries = []
    for aid, typ, thresholds in [(1, 1, [50, 100, 200, 300, 400]),
                                  (2, 2, [1000, 2000, 4000, 6000, 8000])]:
        entries.append({'id': aid, 'type': typ, 'openTime': START, 'endTime': END,
                        'data': {'rounds': 4, 'rewards': [{'num': n} for n in thresholds]}})
        state = {'rounds': 1, 'num': 0, 'complete': {}}
        if provider != 'wushuang':
            state['openTime'] = START // 1000 if provider == 'dream' else START
        info[str(aid)] = state
    return {'activity': {'activity': entries, 'myTotalInfo': info}}


def config(provider='dream'):
    return {'provider': provider, 'current': True, 'version': 'offline-v1',
            'source': 'offline runtime observation fixture', 'serverId': SID,
            'sourceEvidence': {'kind': 'runtime_observation'},
            'confirmedBoxScores': {'2001': 1, '2004': 50},
            'tables': {'ConstantConf': {'recruitTicketId': 1001},
                       'ItemConf': {'2001': {'id': 2001, 'type': 3, 'params': [1, 1, 1, 1, 1]},
                                    '2004': {'id': 2004, 'type': 3, 'params': [50, 4, 4, 1, 4]}}}}


def plan(body=None, act=None, cfg=None, *, provider='dream', **kw):
    return plan_weekly_events(role() if body is None else body,
                              activity(provider) if act is None else act,
                              config(provider) if cfg is None else cfg,
                              provider=provider,
                              server_time_ms=kw.pop('server_time_ms', NOW),
                              expected_role_id=kw.pop('expected_role_id', RID),
                              expected_server_id=kw.pop('expected_server_id', SID), **kw)


def verify(action, body, act, *, provider='dream', **kw):
    return verify_weekly_action(action, body, act, provider=provider,
                                server_time_ms=kw.pop('server_time_ms', NOW),
                                expected_role_id=kw.pop('expected_role_id', RID),
                                expected_server_id=kw.pop('expected_server_id', SID), **kw)


def set_progress(act, aid, round_number, num):
    obj = act['activity'] if isinstance(act.get('activity'), dict) else act
    state = obj['myTotalInfo'][str(aid)]
    entry = next(e for e in obj['activity'] if e['id'] == aid)
    state.update(rounds=round_number, num=num,
                 complete={str(i): round_number - 1 + int(num >= row['num'])
                           for i, row in enumerate(entry['data']['rewards'])
                           if round_number - 1 + int(num >= row['num']) > 0})


def action_for(result, typ):
    return next(a for a in result['actions'] if a['type'] == typ)


def reasons(result, where='blocked'):
    return {r['reason'] for r in result[where]}


class WeeklyPlanningTest(unittest.TestCase):
    def test_live_dynamic_ids_rounds_and_thresholds_are_used(self):
        act = activity()
        act['activity']['activity'][0]['id'] = 701
        act['activity']['activity'][0]['data']['rounds'] = 5
        act['activity']['myTotalInfo']['701'] = act['activity']['myTotalInfo'].pop('1')
        result = plan(act=act)
        recruit = action_for(result, 1)
        self.assertEqual(recruit['activityId'], 701)
        self.assertEqual(recruit['before']['event']['maxRounds'], 5)
        self.assertEqual(recruit['before']['event']['remainingTotal'], 2000)
        self.assertEqual(recruit['params'], {'recruitNumber': 10, 'recruitType': 1, 'byClub': False})

    def test_provider_marker_units_and_ws_omission(self):
        for provider, binding in [('cs', 'milliseconds'), ('dream', 'seconds'),
                                   ('wushuang', 'omitted_same_activity_response')]:
            with self.subTest(provider=provider):
                result = plan(provider=provider)
                self.assertEqual(len(result['actions']), 2)
                self.assertEqual(result['events'][0]['progressPeriodBinding'], binding)

    def test_other_period_and_mismatched_provider_units_never_consume(self):
        for provider, marker in [('dream', START), ('cs', START // 1000),
                                  ('dream', START // 1000 - 86400), ('wushuang', 0)]:
            act = activity(provider)
            act['activity']['myTotalInfo']['1']['openTime'] = marker
            result = plan(act=act, provider=provider, event_types=(1,))
            self.assertEqual(result['actions'], [])
            self.assertIn('progress_period_mismatch', reasons(result))

    def test_dream_or_cs_missing_marker_is_unknown(self):
        for provider in ('dream', 'cs'):
            act = activity(provider)
            del act['activity']['myTotalInfo']['1']['openTime']
            result = plan(act=act, provider=provider, event_types=(1,))
            self.assertEqual(reasons(result), {'progress_period_missing'})

    def test_exact_open_and_end_boundary_uses_server_milliseconds(self):
        self.assertEqual(len(plan(server_time_ms=START)['actions']), 2)
        for clock, reason in [(START - 1, 'event_not_open'), (END, 'event_ended')]:
            result = plan(server_time_ms=clock)
            self.assertEqual(result['actions'], [])
            self.assertEqual(reasons(result), {reason})
        for clock in (None, NOW // 1000, True):
            self.assertEqual(reasons(plan(server_time_ms=clock)), {'server_time_missing'})

    def test_all_rounds_complete_stops_even_with_abundant_inventory(self):
        act = activity()
        set_progress(act, 1, 4, 400)
        set_progress(act, 2, 4, 8000)
        result = plan(act=act)
        self.assertEqual(result['actions'], [])
        self.assertTrue(all(e['allRoundsDone'] for e in result['events']))
        self.assertEqual(reasons(result, 'skipped'), {'target_complete'})

    def test_absolute_target_rounds_stops_before_live_all_rounds(self):
        act = activity()
        set_progress(act, 1, 3, 0)
        result = plan(act=act, event_types=(1,), target_rounds=2)
        self.assertEqual(result['actions'], [])
        self.assertFalse(result['events'][0]['allRoundsDone'])
        self.assertTrue(result['events'][0]['targetDone'])

    def test_invalid_target_rounds_and_event_selection_are_controlled(self):
        for target in (0, True, '2', 5):
            result = plan(target_rounds=target, event_types=(1,))
            self.assertEqual(result['actions'], [])
            self.assertEqual(reasons(result), {'target_rounds_invalid'})
        for selected in ((), (1, 1), (True,), (3,), '1'):
            self.assertEqual(reasons(plan(event_types=selected)), {'event_types_invalid'})

    def test_recruit_one_when_inventory_or_round_remainder_below_ten(self):
        body, act = role(), activity()
        body['role']['items']['1001']['quantity'] = 9
        self.assertEqual(action_for(plan(body, act), 1)['number'], 1)
        body['role']['items']['1001']['quantity'] = 100
        set_progress(act, 1, 1, 397)
        self.assertEqual(action_for(plan(body, act), 1)['number'], 1)

    def test_exhausted_inventory_is_skipped_but_missing_quantity_is_unknown(self):
        body = role()
        del body['role']['items']['1001']
        result = plan(body=body, event_types=(1,))
        self.assertEqual(reasons(result, 'skipped'), {'materials_exhausted'})
        body['role']['items']['1001'] = {}
        self.assertEqual(reasons(plan(body=body, event_types=(1,))), {'inventory_incomplete'})
        del body['role']['items']
        self.assertEqual(reasons(plan(body=body, event_types=(1,))), {'inventory_incomplete'})

    def test_observed_recruit_rule_does_not_invent_item_type_from_role(self):
        cfg = config()
        del cfg['tables']['ItemConf']
        result = plan(cfg=cfg, event_types=(1,))
        self.assertEqual(len(result['actions']), 1)
        self.assertEqual(result['actions'][0]['before']['itemId'], 1001)

    def test_highest_confirmed_positive_box_score_and_cap_ten(self):
        result = plan(event_types=(2,))
        action = result['actions'][0]
        self.assertEqual(action['params'], {'itemId': 2004, 'number': 10})
        self.assertEqual(action['expectedProgressDelta'], 500)
        self.assertEqual(action['cooldownField'], 'openCDTime')

    def test_wood_box_fallback_is_bounded_by_observed_inventory(self):
        body = role()
        body['role']['items']['2004']['quantity'] = 0
        body['role']['items']['2001']['quantity'] = 3
        action = plan(body=body, event_types=(2,))['actions'][0]
        self.assertEqual(action['params'], {'itemId': 2001, 'number': 3})

    def test_box_score_requires_observation_and_current_table_match(self):
        cfg = config()
        del cfg['confirmedBoxScores']
        self.assertEqual(reasons(plan(cfg=cfg, event_types=(2,))), {'box_score_unverified'})
        cfg = config()
        cfg['confirmedBoxScores']['2004'] = 20
        self.assertEqual(reasons(plan(cfg=cfg, event_types=(2,))), {'box_score_config_mismatch'})
        cfg = config()
        cfg['tables']['ItemConf']['2004']['type'] = 5
        self.assertEqual(reasons(plan(cfg=cfg, event_types=(2,))), {'box_score_config_mismatch'})

    def test_zero_score_diamond_boxes_never_become_consumption_actions(self):
        cfg = config()
        cfg['confirmedBoxScores'] = {'2005': 0}
        self.assertEqual(plan(cfg=cfg, event_types=(2,))['actions'], [])
        self.assertEqual(reasons(plan(cfg=cfg, event_types=(2,))), {'box_score_unverified'})

    def test_last_box_batch_can_reach_cap_without_a_followup_consumption(self):
        act = activity()
        set_progress(act, 2, 4, 7999)
        action = plan(act=act, event_types=(2,))['actions'][0]
        self.assertEqual(action['params'], {'itemId': 2004, 'number': 1})
        set_progress(act, 2, 4, 8049)
        self.assertEqual(plan(act=act, event_types=(2,))['actions'], [])

    def test_pending_stage_rewards_or_round_transition_do_not_consume_more(self):
        act = activity()
        act['activity']['myTotalInfo']['1']['num'] = 50
        self.assertEqual(reasons(plan(act=act, event_types=(1,))), {'stage_rewards_sync_required'})
        set_progress(act, 1, 1, 400)
        self.assertEqual(reasons(plan(act=act, event_types=(1,))), {'round_transition_sync_required'})
        set_progress(act, 1, 4, 400)
        act['activity']['myTotalInfo']['1']['complete'] = {}
        self.assertEqual(reasons(plan(act=act, event_types=(1,))), {'stage_rewards_sync_required'})

    def test_missing_activity_or_progress_is_not_treated_as_zero(self):
        act = activity()
        act['activity']['activity'] = []
        self.assertEqual(reasons(plan(act=act), 'skipped'), {'event_absent'})
        act = activity()
        del act['activity']['myTotalInfo']['1']
        self.assertEqual(reasons(plan(act=act, event_types=(1,))), {'progress_missing'})
        del act['activity']['myTotalInfo']
        self.assertEqual(plan(act=act)['actions'], [])

    def test_duplicate_event_type_or_map_id_is_ambiguous(self):
        act = activity()
        act['activity']['activity'].append(deepcopy(act['activity']['activity'][0]))
        self.assertEqual(reasons(plan(act=act)), {'activity_ambiguous'})
        act = activity()
        act['activity']['myTotalInfo'][1] = act['activity']['myTotalInfo']['1']
        self.assertEqual(reasons(plan(act=act)), {'state_invalid'})

    def test_invalid_dynamic_rules_and_impossible_progress_are_blocked(self):
        mutations = [lambda e, s: e['data'].update(rounds=True),
                     lambda e, s: e['data'].update(rewards=[{'num': 100}, {'num': 50}]),
                     lambda e, s: e['data'].update(rewards=[]),
                     lambda e, s: s.update(rounds=5),
                     lambda e, s: s.update(num=-1),
                     lambda e, s: s.update(complete={'0': 4}),
                     lambda e, s: s.update(complete={'05': 1})]
        for mutation in mutations:
            act = activity()
            mutation(act['activity']['activity'][0], act['activity']['myTotalInfo']['1'])
            self.assertEqual(plan(act=act, event_types=(1,))['actions'], [])

    def test_expected_role_server_and_provider_are_isolated_before_action(self):
        self.assertEqual(reasons(plan(expected_role_id=None)), {'expected_identity_missing'})
        self.assertEqual(reasons(plan(expected_server_id=None)), {'expected_identity_missing'})
        self.assertEqual(reasons(plan(expected_role_id='7')), {'role_changed'})
        self.assertEqual(reasons(plan(expected_server_id=7)), {'server_changed'})
        act = activity()
        act['provider'] = 'cs'
        self.assertEqual(reasons(plan(act=act)), {'provider_mismatch'})
        act = activity()
        act['roleId'] = '7'
        self.assertEqual(reasons(plan(act=act)), {'role_changed'})

    def test_current_config_is_required_for_materials_but_not_progress_display(self):
        for change, reason in [({'current': False}, 'config_not_current'),
                               ({'provider': 'cs'}, 'config_provider_mismatch'),
                               ({'serverId': 7}, 'config_server_mismatch'),
                               ({'version': ''}, 'config_version_missing'),
                               ({'source': ''}, 'config_source_missing')]:
            result = plan(cfg={**config(), **change})
            self.assertEqual(len(result['events']), 2)
            self.assertEqual(result['actions'], [])
            self.assertEqual(reasons(result), {reason})
        result = plan_weekly_events(role(), activity(), provider='dream', server_time_ms=NOW,
                                    expected_role_id=RID, expected_server_id=SID)
        self.assertEqual(reasons(result), {'config_missing'})

    def test_bare_activity_body_and_input_immutability(self):
        body, act, cfg = role(), activity(), config()
        before = deepcopy((body, act, cfg))
        result = plan(body, act['activity'], cfg)
        self.assertEqual(len(result['actions']), 2)
        self.assertEqual((body, act, cfg), before)

    def test_regular_stock_remains_a_proven_lower_bound_without_expire_map(self):
        body = role()
        del body['role']['expireItems']
        action = action_for(plan(body=body), 1)
        self.assertEqual(action['number'], 10)
        self.assertFalse(action['before']['inventory']['complete'])
        self.assertEqual(action['before']['inventory']['expireItemsState'], 'missing')
        body['role']['items']['1001']['quantity'] = 1
        self.assertEqual(action_for(plan(body=body), 1)['number'], 1)
        body['role']['items']['1001']['quantity'] = 0
        result = plan(body=body, event_types=(1,))
        self.assertEqual(reasons(result), {'inventory_incomplete'})
        self.assertEqual(result['skipped'], [])

    def test_expired_regular_and_expiring_stocks_are_excluded_at_exact_boundary(self):
        body = role()
        body['role']['items']['1001'].update(quantity=100, ext={'expireTime': NOW // 1000})
        body['role']['expireItems'] = {
            '99': {'id': 99, 'itemId': 1001, 'quantity': 4, 'expire': NOW // 1000 + 100},
            '98': {'id': 98, 'itemId': 1001, 'quantity': 9999, 'expire': NOW // 1000},
            '97': {'id': 97, 'itemId': 2001, 'quantity': 9999, 'expire': 0}}
        action = action_for(plan(body=body), 1)
        self.assertEqual(action['before']['quantity'], 4)
        self.assertEqual(action['before']['inventory']['regularQuantity'], 0)
        self.assertTrue(action['before']['inventory']['complete'])
        self.assertEqual(action['number'], 1)

    def test_empty_wire_ext_keeps_all_three_material_stocks_known_on_each_provider(self):
        for provider in ('cs', 'wushuang', 'dream'):
            body = role()
            for item in body['role']['items'].values():
                item['ext'] = ''
            saved = deepcopy(body)
            result = plan(body=body, provider=provider)
            self.assertEqual(len(result['actions']), 2)
            for action in result['actions']:
                inventory = action['before']['inventory']
                self.assertEqual(inventory['regularState'], 'known')
                self.assertEqual(inventory['regularQuantity'], 10000)
                self.assertTrue(inventory['complete'])
            self.assertEqual(body, saved)

    def test_json_object_ext_and_mapping_ext_have_same_no_expiry_inventory(self):
        for ext in ({}, '{}', ' {"claimNum":0,"claimTime":0} ', '{"expireTime":0}',
                    '{"expireTime":-1}'):
            body = role()
            body['role']['items']['1001']['ext'] = ext
            action = action_for(plan(body=body, event_types=(1,)), 1)
            self.assertEqual(action['before']['inventory']['regularQuantity'], 10000)
            self.assertTrue(action['before']['inventory']['complete'])

    def test_json_expire_time_uses_seconds_and_never_counts_expired_regular_stock(self):
        for expiry in (NOW // 1000 - 1, NOW // 1000, NOW // 1000 + 1):
            body = role()
            body['role']['items']['1001'].update(quantity=100, ext=json.dumps({'expireTime': expiry}))
            body['role']['expireItems'] = {
                '9': {'id': 9, 'itemId': 1001, 'quantity': 4, 'expire': NOW // 1000 + 100}}
            action = action_for(plan(body=body, event_types=(1,)), 1)
            expected = 100 if expiry > NOW // 1000 else 0
            self.assertEqual(action['before']['inventory']['regularQuantity'], expected)
            self.assertEqual(action['before']['quantity'], expected + 4)
            self.assertEqual(action['number'], 10 if expected else 1)

    def test_json_expiry_boundary_is_excluded_at_exact_millisecond(self):
        expiry = NOW // 1000 + 1
        body = role()
        body['role']['items']['1001'].update(quantity=10, ext=json.dumps({'expireTime': expiry}))
        self.assertEqual(len(plan(body=body, event_types=(1,), server_time_ms=expiry * 1000 - 1)['actions']), 1)
        result = plan(body=body, event_types=(1,), server_time_ms=expiry * 1000)
        self.assertEqual(result['actions'], [])

    def test_bad_or_non_object_json_ext_is_unknown_and_not_zero_filled(self):
        extensions = [' ', 'bad-json', '{', '[]', 'null', 'false', '0', '"{}"',
                      '{"expireTime":0,"expireTime":1}',
                      '{"expireTime":1,"expireTime":0}', '{"expireTime":NaN}',
                      '{"other":Infinity}', ' ' * 65537,
                      '{"nested":' + '[' * 2000 + '0' + ']' * 2000 + '}']
        for ext in extensions:
            with self.subTest(ext_preview=ext[:60]):
                body = role()
                body['role']['items']['1001']['ext'] = ext
                result = plan(body=body, event_types=(1,))
                self.assertEqual(result['actions'], [])
                self.assertEqual(reasons(result), {'inventory_incomplete'})

    def test_malformed_json_expiry_types_never_authorize_regular_stock(self):
        for expiry in (None, True, False, '0', 0.0, -2, 2 ** 53):
            body = role()
            body['role']['items']['1001']['ext'] = json.dumps({'expireTime': expiry})
            result = plan(body=body, event_types=(1,))
            self.assertEqual(result['actions'], [])
            self.assertEqual(reasons(result), {'inventory_incomplete'})

    def test_invalid_regular_ext_does_not_hide_independently_proven_expiring_stock(self):
        body = role()
        body['role']['items']['1001']['ext'] = '{invalid}'
        body['role']['expireItems'] = {'9': {'itemId': 1001, 'quantity': 10, 'expire': 0}}
        action = action_for(plan(body=body, event_types=(1,)), 1)
        self.assertIsNone(action['before']['inventory']['regularQuantity'])
        self.assertEqual(action['before']['quantity'], 10)
        self.assertFalse(action['before']['inventory']['complete'])

    def test_wire_ext_is_also_checked_in_post_action_inventory_verification(self):
        for ext in ('', '{"expireTime":0}', json.dumps({'expireTime': NOW // 1000 + 100})):
            body = role()
            body['role']['items']['1001']['ext'] = ext
            action = action_for(plan(body=body, event_types=(1,)), 1)
            after = deepcopy(body)
            after['role']['items']['1001']['quantity'] -= 10
            act = activity()
            set_progress(act, 1, 1, 10)
            result = verify(action, after, act)
            self.assertTrue(result['confirmed'])
            self.assertTrue(result['inventoryVerified'])
            self.assertEqual(result['inventoryDelta'], -10)

    def test_expire_only_known_stock_can_supply_an_action_with_missing_regular_map(self):
        body = role()
        del body['role']['items']
        body['role']['expireItems'] = {'7': {'itemId': 1001, 'quantity': 10, 'expire': 0}}
        action = action_for(plan(body=body, event_types=(1,)), 1)
        self.assertEqual(action['number'], 10)
        self.assertIsNone(action['before']['inventory']['regularQuantity'])

    def test_invalid_expire_row_is_unknown_not_zero_or_added_to_available_stock(self):
        body = role()
        body['role']['items']['1001']['quantity'] = 0
        body['role']['expireItems'] = {'7': {'itemId': 1001, 'quantity': 999}}
        self.assertEqual(reasons(plan(body=body, event_types=(1,))), {'inventory_incomplete'})
        body['role']['items']['1001']['quantity'] = 1
        action = action_for(plan(body=body, event_types=(1,)), 1)
        self.assertEqual(action['before']['quantity'], 1)
        self.assertEqual(action['before']['inventory']['expireItemsState'], 'partial')

    def test_huge_private_stock_stays_integer_in_plan_and_string_in_js_view(self):
        body = role()
        body['role']['items']['1001']['quantity'] = 2 ** 200 + 93
        result = plan(body=body, event_types=(1,))
        action = result['actions'][0]
        self.assertEqual(action['before']['quantity'], 2 ** 200 + 93)
        view = weekly_events_view(result)
        self.assertEqual(view['actions'][0]['before']['quantity'], str(2 ** 200 + 93))
        self.assertEqual(view['actions'][0]['number'], 10)
        self.assertEqual(action['before']['quantity'], 2 ** 200 + 93)
        body['role']['items']['1001']['quantity'] = MAX_COUNT + 1
        self.assertEqual(reasons(plan(body=body, event_types=(1,))), {'inventory_incomplete'})

    def test_observed_box_scores_can_be_bound_to_this_period(self):
        cfg = config()
        cfg['boxScorePeriod'] = {'activityId': 2, 'openTime': START}
        self.assertEqual(len(plan(cfg=cfg, event_types=(2,))['actions']), 1)
        for scope in ({'activityId': 1, 'openTime': START},
                       {'activityId': 2, 'openTime': START - 1}):
            cfg['boxScorePeriod'] = scope
            self.assertEqual(reasons(plan(cfg=cfg, event_types=(2,))), {'box_score_period_mismatch'})


class WeeklyVerificationTest(unittest.TestCase):
    def test_exact_recruit_progress_confirms_and_inventory_net_is_only_observation(self):
        body, act = role(), activity()
        action = action_for(plan(body, act), 1)
        set_progress(act, 1, 1, 10)
        body['role']['items']['1001']['quantity'] -= 10
        result = verify(action, body, act)
        self.assertTrue(result['confirmed'])
        self.assertEqual(result['progressDelta'], 10)
        self.assertEqual(result['inventoryDelta'], -10)
        self.assertFalse(result['assetVerified'])

    def test_stage_reward_refund_may_make_inventory_net_positive(self):
        body, act = role(), activity()
        set_progress(act, 1, 1, 40)
        action = action_for(plan(body, act), 1)
        set_progress(act, 1, 1, 50)
        body['role']['items']['1001']['quantity'] += 10
        result = verify(action, body, act)
        self.assertTrue(result['confirmed'])
        self.assertEqual(result['progressDelta'], 10)
        self.assertEqual(result['inventoryDelta'], 10)
        self.assertTrue(result['stageRewardsVerified'])

    def test_new_round_replans_from_new_state_and_never_replays_old_remainder(self):
        body, act = role(), activity()
        set_progress(act, 1, 1, 390)
        action = action_for(plan(body, act), 1)
        set_progress(act, 1, 2, 0)
        result = verify(action, body, act)
        self.assertTrue(result['confirmed'])
        self.assertTrue(result['crossedRound'])
        following = action_for(plan(body, act), 1)
        self.assertEqual(following['before']['event']['currentRound'], 2)
        self.assertEqual(following['before']['event']['progress'], 400)

    def test_full_final_round_stops_after_verified_action(self):
        body, act = role(), activity()
        set_progress(act, 1, 4, 390)
        action = action_for(plan(body, act), 1)
        set_progress(act, 1, 4, 400)
        result = verify(action, body, act)
        self.assertTrue(result['confirmed'])
        self.assertTrue(result['allRoundsDone'])
        self.assertEqual(plan(body, act, event_types=(1,))['actions'], [])

    def test_box_score_increment_and_final_cap_clamp(self):
        body, act = role(), activity()
        action = action_for(plan(body, act), 2)
        set_progress(act, 2, 1, 500)
        self.assertTrue(verify(action, body, act)['confirmed'])
        set_progress(act, 2, 4, 7999)
        action = action_for(plan(body, act), 2)
        set_progress(act, 2, 4, 8000)
        self.assertTrue(verify(action, body, act)['confirmed'])

    def test_unchanged_reverse_and_unexpected_progress_never_confirm(self):
        body, act = role(), activity()
        set_progress(act, 1, 1, 40)
        action = action_for(plan(body, act), 1)
        for num, reason in [(40, 'progress_not_confirmed'), (30, 'progress_reversed'),
                             (60, 'progress_mismatch')]:
            set_progress(act, 1, 1, num)
            result = verify(action, body, act)
            self.assertFalse(result['confirmed'])
            self.assertEqual(result['reason'], reason)

    def test_threshold_progress_without_awarded_flag_needs_sync(self):
        body, act = role(), activity()
        set_progress(act, 1, 1, 40)
        action = action_for(plan(body, act), 1)
        act['activity']['myTotalInfo']['1']['num'] = 50
        result = verify(action, body, act)
        self.assertFalse(result['confirmed'])
        self.assertEqual(result['reason'], 'stage_rewards_not_confirmed')

    def test_inventory_unavailable_does_not_erase_exact_activity_evidence(self):
        body, act = role(), activity()
        action = action_for(plan(body, act), 1)
        set_progress(act, 1, 1, 10)
        del body['role']['items']
        result = verify(action, body, act)
        self.assertTrue(result['confirmed'])
        self.assertFalse(result['inventoryVerified'])
        self.assertEqual(result['inventoryObservation'], 'available_lower_bounds_only')

    def test_incomplete_sources_do_not_report_lower_bound_difference_as_exact_net(self):
        body, act = role(), activity()
        del body['role']['expireItems']
        action = action_for(plan(body, act), 1)
        set_progress(act, 1, 1, 10)
        body['role']['items']['1001']['quantity'] -= 10
        result = verify(action, body, act)
        self.assertTrue(result['confirmed'])
        self.assertFalse(result['inventoryVerified'])
        self.assertNotIn('inventoryDelta', result)
        self.assertEqual(result['inventoryKnownDelta'], -10)

    def test_activity_ended_changed_period_or_changed_rules_never_confirm(self):
        body, act = role(), activity()
        action = action_for(plan(body, act), 1)
        set_progress(act, 1, 1, 10)
        self.assertEqual(verify(action, body, act, server_time_ms=END)['reason'], 'event_ended')
        act['activity']['activity'][0]['endTime'] += 1000
        self.assertEqual(verify(action, body, act)['reason'], 'period_changed')
        act = activity()
        set_progress(act, 1, 1, 10)
        act['activity']['activity'][0]['data']['rounds'] = 5
        self.assertEqual(verify(action, body, act)['reason'], 'activity_rules_changed')

    def test_role_provider_server_and_clock_are_rechecked(self):
        body, act = role(), activity()
        action = action_for(plan(body, act), 1)
        self.assertEqual(verify(action, body, act, provider='cs')['reason'], 'action_provider_mismatch')
        self.assertEqual(verify(action, body, act, expected_role_id='7')['reason'], 'role_changed')
        self.assertEqual(verify(action, body, act, expected_server_id=7)['reason'], 'server_changed')
        self.assertEqual(verify(action, body, act, server_time_ms=NOW - 6000)['reason'], 'clock_mismatch')

    def test_malformed_or_expanded_actions_are_controlled_and_never_confirmed(self):
        body, act = role(), activity()
        action = action_for(plan(body, act), 1)
        for changes in [{'command': 'hero_buy'}, {'command': []}, {'number': 100},
                        {'params': {'recruitNumber': 10, 'recruitType': 2, 'byClub': False}},
                        {'params': {'recruitNumber': True, 'recruitType': 1, 'byClub': False}},
                        {'expectedProgressDelta': True}, {'before': {}}]:
            self.assertFalse(verify({**action, **changes}, body, act)['confirmed'])


if __name__ == '__main__':
    unittest.main()
