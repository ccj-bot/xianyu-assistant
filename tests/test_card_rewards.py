"""Offline card eligibility and fresh-role readback; no network/game client."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from card_rewards import (CLAIM_COMMANDS, DAY, OFFSET, extract_card_tables,
                          plan_card_rewards, verify_card_reward)


NOW_MS = 1792804358635
NOW = NOW_MS // 1000
TODAY = (NOW + OFFSET) // DAY * DAY - OFFSET
RID = '421361'


def role():
    return {'role': {'roleId': int(RID), 'serverId': 26501,
                     'cardTime': {'1': {'expireTime': 0, 'lastClaimTime': TODAY - 1},
                                  '4001': {'expireTime': NOW + DAY, 'lastClaimTime': TODAY - 1},
                                  '4002': {'expireTime': NOW + DAY, 'lastClaimTime': TODAY - 1},
                                  '4003': {'expireTime': NOW + 10000 * DAY,
                                           'lastClaimTime': TODAY - 1}}}}


def config(provider='cs'):
    return {'provider': provider, 'current': True, 'version': 'fixture-current-v1',
            'source': 'offline authoritative fixture', 'serverId': 26501,
            'tables': {'CardConf': [{'id': 1, 'cardSpend': 0, 'cardDay': -1},
                                   {'id': 4001, 'cardSpend': 800, 'cardDay': 7},
                                   {'id': 4002, 'cardSpend': 3000, 'cardDay': 30},
                                   {'id': 4003, 'cardSpend': 12800, 'cardDay': -1}]}}


def plan(body, cfg=None, **kw):
    return plan_card_rewards(body, cfg, provider=kw.pop('provider', 'cs'),
                             server_time_ms=kw.pop('server_time_ms', NOW_MS),
                             expected_role_id=kw.pop('expected_role_id', RID), **kw)


def verify(action, body, **kw):
    return verify_card_reward(action, body, provider=kw.pop('provider', 'cs'),
                              server_time_ms=kw.pop('server_time_ms', NOW_MS),
                              expected_role_id=kw.pop('expected_role_id', RID), **kw)


def ids(result):
    return [a['params']['cardId'] for a in result['actions']]


def reasons(result, where='blocked'):
    return {x['reason'] for x in result[where]}


class CardPlanningTest(unittest.TestCase):
    def test_existing_paid_and_free_cards_emit_only_claim_for_real_ids(self):
        for provider in ('cs', 'wushuang'):
            with self.subTest(provider=provider):
                result = plan(role(), provider=provider)
                self.assertEqual(ids(result), [1, 4001, 4002, 4003])
                self.assertEqual({a['command'] for a in result['actions']}, CLAIM_COMMANDS)
                self.assertTrue(all(set(a['params']) == {'cardId'} for a in result['actions']))
                self.assertTrue(all(a['roleId'] == RID and a['provider'] == provider
                                    and a['serverId'] == 26501 and a['requiresFreshRoleAfter']
                                    for a in result['actions']))

    def test_explicit_free_rule_allows_absent_id_one_in_complete_map(self):
        body = role()
        body['role']['cardTime'] = {}
        result = plan(body)
        self.assertEqual(ids(result), [1])
        self.assertEqual(result['actions'][0]['before'],
                         {'entryPresent': False, 'expireTime': None, 'lastClaimTime': None, 'free': True})
        self.assertEqual({(x['cardId'], x['reason']) for x in result['skipped']},
                         {(4001, 'not_owned'), (4002, 'not_owned'), (4003, 'not_owned')})

    def test_free_expiry_is_not_needed_or_used_for_eligibility(self):
        for state in ({'lastClaimTime': TODAY - 1},
                      {'expireTime': 0, 'lastClaimTime': TODAY - 1},
                      {'expireTime': TODAY - DAY, 'lastClaimTime': TODAY - 1}):
            body = role()
            body['role']['cardTime']['1'] = state
            with self.subTest(state=state):
                result = plan(body)
                self.assertIn(1, ids(result))
                self.assertEqual(result['actions'][0]['before']['expireTime'], state.get('expireTime'))

    def test_free_missing_claim_stamp_is_unknown_even_with_zero_default_schema(self):
        for state in ({}, {'expireTime': 0}):
            body = role()
            body['role']['cardTime']['1'] = state
            result = plan(body)
            self.assertNotIn(1, ids(result))
            self.assertIn({'feature': 'card_reward', 'cardId': 1, 'reason': 'state_missing'},
                          result['blocked'])

    def test_empty_paid_entries_are_incomplete_not_invented_entitlements(self):
        body = role()
        body['role']['cardTime'] = {'1': {'lastClaimTime': TODAY - 1},
                                  '4001': {}, '4002': {}, '4003': {}}
        result = plan(body)
        self.assertEqual(ids(result), [1])
        self.assertEqual({(x['cardId'], x['reason']) for x in result['blocked']},
                         {(4001, 'state_missing'), (4002, 'state_missing'), (4003, 'state_missing')})
        self.assertEqual(result['skipped'], [])

    def test_expired_or_boundary_paid_cards_never_purchase_renew_or_claim(self):
        for expiry in (0, TODAY - 1, NOW):
            body = role()
            for cid in ('4001', '4002', '4003'):
                body['role']['cardTime'][cid]['expireTime'] = expiry
            result = plan(body, config())
            with self.subTest(expiry=expiry):
                self.assertEqual(ids(result), [1])
                self.assertEqual({(x['cardId'], x['reason']) for x in result['skipped']},
                                 {(4001, 'expired'), (4002, 'expired'), (4003, 'expired')})

    def test_negative_permanent_expiry_is_never_assumed_to_mean_owned(self):
        body = role()
        body['role']['cardTime']['4003']['expireTime'] = -1
        result = plan(body, config())
        self.assertNotIn(4003, ids(result))
        self.assertIn({'feature': 'card_reward', 'cardId': 4003, 'reason': 'state_invalid'},
                      result['blocked'])

    def test_current_day_claims_are_skipped_and_explicit_zero_is_unclaimed(self):
        body = role()
        for state in body['role']['cardTime'].values():
            state['lastClaimTime'] = NOW - 1
        self.assertEqual(ids(plan(body)), [])
        self.assertEqual(reasons(plan(body), 'skipped'), {'already_claimed'})
        body['role']['cardTime']['1']['lastClaimTime'] = 0
        self.assertEqual(ids(plan(body)), [1])

    def test_missing_map_or_role_delta_is_not_empty_complete_state(self):
        for value in (None, [], 'hidden'):
            body = role()
            body['role']['cardTime'] = value
            self.assertEqual(ids(plan(body)), [])
        body = role()
        del body['role']['cardTime']
        self.assertEqual(reasons(plan(body)), {'state_missing'})

    def test_missing_paid_fields_do_not_get_defaults(self):
        for state in ({'lastClaimTime': 0}, {'expireTime': NOW + DAY}, None):
            body = role()
            body['role']['cardTime']['4002'] = state
            result = plan(body)
            self.assertNotIn(4002, ids(result))
            self.assertIn({'feature': 'card_reward', 'cardId': 4002, 'reason': 'state_missing'},
                          result['blocked'])

    def test_expected_role_is_required_and_cannot_change(self):
        self.assertEqual(reasons(plan(role(), expected_role_id=None)), {'expected_role_id_missing'})
        self.assertEqual(reasons(plan(role(), expected_role_id='77')), {'role_changed'})

    def test_provider_markers_are_enforced_at_both_wrapper_levels(self):
        for path in ('wrapper', 'role'):
            body = role()
            node = body if path == 'wrapper' else body['role']
            node['provider'] = 'wushuang'
            self.assertEqual(ids(plan(body)), [])
            self.assertEqual(reasons(plan(body)), {'role_provider_mismatch'})
        self.assertEqual(reasons(plan(role(), provider=[])), {'provider_unsupported'})

    def test_clock_requires_server_milliseconds_not_seconds_or_wall_default(self):
        for clock in (None, NOW, True, 0, '1792804358635'):
            with self.subTest(clock=clock):
                result = plan(role(), server_time_ms=clock)
                self.assertEqual(ids(result), [])
                self.assertEqual(reasons(result), {'server_time_missing'})

    def test_future_last_claims_are_blocked(self):
        body = role()
        body['role']['cardTime']['1']['lastClaimTime'] = NOW + 6
        result = plan(body)
        self.assertNotIn(1, ids(result))
        self.assertIn({'feature': 'card_reward', 'cardId': 1, 'reason': 'clock_mismatch'},
                      result['blocked'])

    def test_next_day_claim_marker_cannot_use_skew_to_cross_midnight(self):
        body = role()
        body['role']['cardTime']['1']['lastClaimTime'] = TODAY + DAY
        result = plan(body, server_time_ms=(TODAY + DAY - 2) * 1000)
        self.assertNotIn(1, ids(result))
        self.assertIn({'feature': 'card_reward', 'cardId': 1, 'reason': 'clock_mismatch'},
                      result['blocked'])

    def test_server_day_is_utc_plus_eight_midnight(self):
        body = role()
        body['role']['cardTime']['1']['lastClaimTime'] = TODAY - 1
        self.assertIn(1, ids(plan(body, server_time_ms=TODAY * 1000)))
        self.assertNotIn(1, ids(plan(body, server_time_ms=(TODAY - 1) * 1000)))

    def test_malformed_fields_and_ids_are_controlled_and_do_not_claim_that_card(self):
        for field in ('expireTime', 'lastClaimTime'):
            for value in (True, '0', -1, 1.5, 2 ** 53):
                body = role()
                body['role']['cardTime']['4002'][field] = value
                result = plan(body)
                self.assertNotIn(4002, ids(result))
        for key in (True, '04001', '0', '-1', 2 ** 54):
            body = role()
            body['role']['cardTime'][key] = {'expireTime': NOW + DAY, 'lastClaimTime': 0}
            self.assertEqual(ids(plan(body)), [])

    def test_duplicate_numeric_map_ids_are_rejected_before_any_claim(self):
        body = role()
        body['role']['cardTime'][1] = {'expireTime': 0, 'lastClaimTime': 0}
        self.assertEqual(ids(plan(body)), [])
        self.assertEqual(reasons(plan(body)), {'state_invalid'})

    def test_unknown_ids_are_blocked_without_guessing_current_type(self):
        body = role()
        body['role']['cardTime']['7777'] = {'expireTime': NOW + DAY, 'lastClaimTime': 0}
        result = plan(body)
        self.assertEqual(ids(result), [1, 4001, 4002, 4003])
        self.assertIn({'feature': 'card_reward', 'cardId': 7777, 'reason': 'card_id_unverified'},
                      result['blocked'])

    def test_current_config_can_confirm_new_actual_ids_but_not_ownership(self):
        body, cfg = role(), config()
        cfg['tables']['CardConf'] = [{'id': 7777, 'cardSpend': 99}, {'id': 8888, 'cardSpend': 99}]
        body['role']['cardTime'] = {'7777': {'expireTime': NOW + DAY, 'lastClaimTime': 0}}
        result = plan(body, cfg)
        self.assertEqual(ids(result), [7777])
        self.assertEqual(result['skipped'], [{'feature': 'card_reward', 'cardId': 8888,
                                            'reason': 'not_owned'}])
        self.assertEqual(result['configVersion'], cfg['version'])

    def test_current_config_replaces_free_flag_instead_of_ignoring_server_changes(self):
        body, cfg = role(), config()
        cfg['tables']['CardConf'][0]['cardSpend'] = 10
        self.assertNotIn(1, ids(plan(body, cfg)))
        body['role']['cardTime'] = {}
        self.assertEqual(ids(plan(body, cfg)), [])

    def test_unowned_free_new_id_is_not_the_special_absent_id_one_branch(self):
        body, cfg = role(), config()
        body['role']['cardTime'] = {}
        cfg['tables']['CardConf'] = [{'id': 7777, 'cardSpend': 0}]
        self.assertEqual(ids(plan(body, cfg)), [])

    def test_dream_requires_current_provider_scoped_config_not_historical_defaults(self):
        self.assertEqual(reasons(plan(role(), provider='dream')), {'card_ids_unverified'})
        self.assertEqual(ids(plan(role(), config('dream'), provider='dream')), [1, 4001, 4002, 4003])

    def test_invalid_or_historical_supplied_config_never_silently_falls_back(self):
        cases = [(42, 'config_invalid'),
                 ({**config(), 'current': False}, 'config_not_current'),
                 ({**config(), 'provider': 'wushuang'}, 'config_provider_mismatch'),
                 ({**config(), 'serverId': 7}, 'config_server_mismatch'),
                 ({**config(), 'version': ''}, 'config_version_missing'),
                 ({**config(), 'source': ''}, 'config_source_missing'),
                 ({**config(), 'tables': {}}, 'config_table_missing')]
        for cfg, reason in cases:
            with self.subTest(reason=reason):
                result = plan(role(), cfg)
                self.assertEqual(ids(result), [])
                self.assertEqual(reasons(result), {reason})

    def test_mapping_config_keys_are_real_ids_and_invalid_tables_block_whole_plan(self):
        cfg = config()
        cfg['tables']['CardConf'] = {str(r['id']): r for r in cfg['tables']['CardConf']}
        self.assertEqual(ids(plan(role(), cfg)), [1, 4001, 4002, 4003])
        for bad in ([{'id': 1, 'cardSpend': True}],
                    [{'id': 1, 'cardSpend': 0}, {'id': 1, 'cardSpend': 0}],
                    {'2': {'id': 1, 'cardSpend': 0}},
                    [{'id': 1}]):
            cfg['tables']['CardConf'] = bad
            self.assertEqual(ids(plan(role(), cfg)), [])
            self.assertEqual(reasons(plan(role(), cfg)), {'config_invalid'})

    def test_inputs_are_not_modified_and_output_contains_no_raw_body(self):
        body, cfg = role(), config()
        body['secret'] = 'do-not-copy-this'
        original = copy.deepcopy((body, cfg))
        result = plan(body, cfg)
        self.assertEqual((body, cfg), original)
        self.assertNotIn('do-not-copy-this', json.dumps(result))
        result['actions'][0]['before']['lastClaimTime'] = 123
        self.assertEqual((body, cfg), original)


class CardVerificationTest(unittest.TestCase):
    def test_unchanged_role_is_unconfirmed_then_new_claim_stamp_confirms_state_only(self):
        body = role()
        action = plan(body)['actions'][1]
        self.assertFalse(verify(action, body)['confirmed'])
        body['role']['cardTime']['4001']['lastClaimTime'] = NOW
        result = verify(action, body)
        self.assertEqual(result, {'confirmed': True, 'reason': 'claim_state_confirmed',
                                  'assetVerified': False})
        self.assertNotIn(4001, ids(plan(body)))

    def test_absent_free_entry_can_appear_after_claim_without_expiry(self):
        body = role()
        body['role']['cardTime'] = {}
        action = plan(body)['actions'][0]
        self.assertFalse(verify(action, body)['confirmed'])
        body['role']['cardTime']['1'] = {'lastClaimTime': NOW}
        self.assertTrue(verify(action, body)['confirmed'])

    def test_existing_free_claim_does_not_require_ignored_expiry(self):
        body = role()
        body['role']['cardTime']['1'] = {'lastClaimTime': TODAY - 1}
        action = plan(body)['actions'][0]
        body['role']['cardTime']['1']['lastClaimTime'] = NOW
        self.assertTrue(verify(action, body)['confirmed'])

    def test_other_role_provider_and_server_never_confirm(self):
        body = role()
        action = plan(body)['actions'][0]
        body['role']['cardTime']['1']['lastClaimTime'] = NOW
        self.assertEqual(verify(action, body, provider='wushuang')['reason'],
                         'action_provider_mismatch')
        self.assertEqual(verify(action, body, expected_role_id='7')['reason'], 'role_changed')
        body['role']['serverId'] = 7
        self.assertEqual(verify(action, body)['reason'], 'server_changed')
        body['role']['roleId'] = 7
        self.assertEqual(verify(action, body, expected_role_id='7')['reason'], 'role_changed')

    def test_verification_requires_explicit_expected_role_and_server_clock(self):
        body = role()
        action = plan(body)['actions'][0]
        self.assertEqual(verify(action, body, expected_role_id=None)['reason'],
                         'expected_role_id_missing')
        self.assertEqual(verify(action, body, server_time_ms=None)['reason'], 'server_time_missing')

    def test_day_change_and_backward_clock_need_new_plan(self):
        body = role()
        action = plan(body)['actions'][0]
        self.assertEqual(verify(action, body, server_time_ms=(TODAY + DAY) * 1000)['reason'],
                         'period_changed')
        self.assertEqual(verify(action, body, server_time_ms=NOW_MS - 10000)['reason'],
                         'clock_mismatch')

    def test_future_claim_or_next_day_marker_does_not_confirm(self):
        body = role()
        action = plan(body)['actions'][0]
        for stamp in (NOW + 6, TODAY + DAY):
            body['role']['cardTime']['1']['lastClaimTime'] = stamp
            self.assertEqual(verify(action, body)['reason'], 'clock_mismatch')

    def test_old_claim_today_but_before_plan_is_not_fresh_confirmation(self):
        body = role()
        action = plan(body)['actions'][0]
        body['role']['cardTime']['1']['lastClaimTime'] = NOW - 100
        self.assertFalse(verify(action, body)['confirmed'])

    def test_malformed_actions_are_controlled_and_never_verified(self):
        body = role()
        good = plan(body)['actions'][0]
        bad = [None, {}, {**good, 'command': 'card_buy'}, {**good, 'command': []},
               {**good, 'params': {'cardId': True}},
               {**good, 'params': {'cardId': 1, 'pay': 1}},
               {**good, 'period': {'start': True, 'end': TODAY + DAY}},
               {**good, 'before': {'entryPresent': False, 'free': False}},
               {**good, 'feature': 'card_purchase'}]
        for action in bad:
            with self.subTest(action=action):
                self.assertFalse(verify(action, body)['confirmed'])


class CardConfigExtractionTest(unittest.TestCase):
    def test_plain_json_and_asset_wrapper_extract_without_marking_current(self):
        tables = config()['tables']
        wrapped = [1, [], [], [], [], [[0, 'config', tables]]]
        for payload in (tables, json.dumps(wrapped), json.dumps(tables).encode('utf8')):
            actual = extract_card_tables(payload)
            self.assertEqual(actual, tables)
            self.assertNotIn('current', actual)
            actual['CardConf'][0]['cardSpend'] = 999
            self.assertEqual(tables['CardConf'][0]['cardSpend'], 0)

    def test_ambiguous_missing_invalid_and_binary_sources_are_rejected(self):
        for payload, reason in (([config()['tables'], config()['tables']], 'config_tables_ambiguous'),
                                ({}, 'config_tables_missing'),
                                ({'CardConf': None}, 'config_table_invalid'),
                                (b'\xff\x00', 'config_binary_requires_explicit_decoder'),
                                ('loadConfig()', 'config_json_invalid')):
            with self.subTest(reason=reason):
                with self.assertRaisesRegex(ValueError, '^' + reason + '$'):
                    extract_card_tables(payload)


if __name__ == '__main__':
    unittest.main()
