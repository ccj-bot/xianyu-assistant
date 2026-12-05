"""Offline code-bank parsing, scoped one-attempt planning, and outcome checks."""
from copy import deepcopy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from redeem_codes import (MAX_COUNT, MAX_HISTORY, MAX_REWARD_ROWS, classify_redeem_error,
                          classify_redeem_response,
                          default_codes, normalize_codes, plan_redeem_codes,
                          redeem_platform_type, verify_redeem_code)


PROVIDERS = ('cs', 'wushuang', 'dream')
MISSING = object()


def role(statistics=MISSING, *, provider='cs', rid=9001, sid=1):
    value = {'roleId': rid, 'serverId': sid}
    if statistics is not MISSING:
        value['statistics'] = statistics
    return {'provider': provider, 'role': value}


def plan(body=None, codes=('VIP666',), *, provider='cs', history=None, **kwargs):
    if body is None:
        body = role({}, provider=provider)
    options = {'provider': provider, 'expected_role_id': '9001',
               'expected_server_id': 1, 'history': history, **kwargs}
    return plan_redeem_codes(body, codes, **options)


def verify(action, body, *, provider='cs', **kwargs):
    options = {'provider': provider, 'expected_role_id': '9001',
               'expected_server_id': 1, **kwargs}
    return verify_redeem_code(action, body, **options)


def record(code='VIP666', status='confirmed', *, provider='cs', rid='9001', sid=1):
    return {'provider': provider, 'roleId': rid, 'serverId': sid,
            'code': code, 'status': status}


class CodeBankTest(unittest.TestCase):
    def test_separate_seed_banks_have_exact_user_supplied_candidates(self):
        self.assertEqual(default_codes('cs'), [f'kq{i:03d}' for i in range(1, 11)] + ['cs001'])
        self.assertEqual(default_codes('wushuang'), [])
        dream = default_codes('dream')
        self.assertEqual(len(dream), 21)
        self.assertEqual(dream[:6], ['VIP666', 'VIP888', 'VIP999', 'qixi520', 'ycbc111', 'mx555'])
        self.assertEqual(dream[-3:], ['交出太乙，饶你不死！', 'VIP001', '跪谢166'])
        self.assertIn('国庆七天乐12138', dream)
        self.assertEqual(len(set(dream)), 21)

    def test_seed_copies_cannot_modify_later_default_calls(self):
        first = default_codes('dream')
        first.clear()
        self.assertEqual(len(default_codes('dream')), 21)
        self.assertEqual(default_codes('wushuang'), [])

    def test_invalid_providers_and_platform_ext_are_controlled_errors(self):
        for value in (None, '', [], {}, True, 1, 'unknown', 'CS'):
            with self.subTest(provider=value):
                with self.assertRaisesRegex(ValueError, '^provider_unsupported$'):
                    default_codes(value)
                with self.assertRaisesRegex(ValueError, '^provider_unsupported$'):
                    redeem_platform_type(value)
        for value in ('mix', '', None, [], {}, True):
            if value is None:
                continue  # None selects the client profile.
            with self.assertRaisesRegex(ValueError, '^platform_unsupported$'):
                redeem_platform_type('dream', value)

    def test_platform_defaults_follow_client_profiles_and_allow_explicit_platform(self):
        self.assertEqual([redeem_platform_type(p) for p in PROVIDERS], ['android', 'h5', 'android'])
        self.assertEqual(redeem_platform_type('dream', 'ios'), 'ios')

    def test_exact_dedup_preserves_case_punctuation_and_internal_space(self):
        source = [' VIP666 ', 'vip666', 'VIP666', '交出太乙，饶你不死！',
                  'VIP001', 'a,b;c', 'a b', 'a  b', 'Ａ', 'A', 'e\u0301', 'é']
        self.assertEqual(normalize_codes(source), ['VIP666', 'vip666', '交出太乙，饶你不死！',
                         'VIP001', 'a,b;c', 'a b', 'a  b', 'Ａ', 'A', 'e\u0301', 'é'])

    def test_only_line_breaks_separate_multiline_codes(self):
        self.assertEqual(normalize_codes(' VIP666\r\n\r\n交出太乙，饶你不死！\nVIP001\n'),
                         ['VIP666', '交出太乙，饶你不死！', 'VIP001'])
        self.assertEqual(normalize_codes(('   ', 'VIP001', '')), ['VIP001'])
        self.assertEqual(normalize_codes(''), [])
        self.assertEqual(normalize_codes([]), [])

    def test_controls_and_embedded_line_breaks_cannot_be_silently_repaired(self):
        for value in ('\tVIP666', 'VIP666\t', '\t', 'VIP\x00x', 'VIP\r666', 'VIP\n666',
                      'VIP\u200b666', '\ufeffVIP666', 'VIP\u2028666', 'VIP\u2029666', '\ud800'):
            with self.subTest(value=repr(value)):
                with self.assertRaisesRegex(ValueError, '^code_invalid$'):
                    normalize_codes([value])

    def test_non_text_code_collections_are_rejected(self):
        for values in (None, {}, set(), 1, True, [None], [1], [True], [['VIP666']], [{'key': 'VIP666'}]):
            with self.subTest(values=values):
                with self.assertRaises(ValueError):
                    normalize_codes(values)

    def test_unique_batch_and_raw_row_limits_are_independent(self):
        self.assertEqual(len(normalize_codes([f'code{i}' for i in range(200)])), 200)
        self.assertEqual(normalize_codes(['VIP666'] * 1000), ['VIP666'])
        for values in ([f'code{i}' for i in range(201)], ['VIP666'] * 1001, '\n' * 1000):
            with self.assertRaises(ValueError):
                normalize_codes(values)

    def test_code_and_total_input_size_limits_bound_lists_and_strings(self):
        self.assertEqual(normalize_codes(['😀' * 128]), ['😀' * 128])
        for values in (['a' * 129], 'a' * 65537, [' ' * 33000 + 'a', ' ' * 33000 + 'b']):
            with self.assertRaises(ValueError):
                normalize_codes(values)


class RedemptionPlanTest(unittest.TestCase):
    def test_default_bank_selection_and_empty_custom_bank(self):
        for provider, count in (('cs', 11), ('wushuang', 0), ('dream', 21)):
            with self.subTest(provider=provider):
                self.assertEqual(len(plan(codes=None, provider=provider)['actions']), count)
                result = plan(codes=[], provider=provider)
                self.assertFalse(result['stop'])
                self.assertEqual(result['actions'], [])

    def test_one_code_action_has_scoped_exact_command_and_no_retry(self):
        for provider, platform in (('cs', 'android'), ('wushuang', 'h5'), ('dream', 'android')):
            result = plan(provider=provider)
            action = result['actions'][0]
            self.assertFalse(result['stop'])
            self.assertIs(result['retryAllowed'], False)
            self.assertEqual((action['provider'], action['roleId'], action['serverId']), (provider, '9001', 1))
            self.assertEqual(action['command'], 'system_claimcdkreward')
            self.assertEqual(action['params'], {'key': 'VIP666', 'platformType': platform})
            self.assertIs(action['requiresFreshRoleAfter'], True)
            self.assertIs(action['requiresInFlightRecordBefore'], True)
            self.assertIs(action['retryAllowed'], False)

    def test_positive_exact_marker_is_skipped_before_any_write(self):
        result = plan(role({'cdk:VIP666_0': 1}), ['VIP666', 'vip666'])
        self.assertEqual([a['code'] for a in result['actions']], ['vip666'])
        self.assertEqual(result['skipped'][0]['status'], 'already_redeemed')

    def test_missing_statistics_remains_unknown_but_permits_first_attempt(self):
        for body in (role(), role(None)):
            result = plan(body)
            self.assertFalse(result['stop'])
            self.assertEqual(result['actions'][0]['before'],
                             {'statisticKey': 'cdk:VIP666_0', 'known': False,
                              'present': None, 'value': None, 'redeemed': None})

    def test_absent_marker_and_explicit_zero_are_distinct(self):
        absent = plan(role({}))['actions'][0]['before']
        zero = plan(role({'cdk:VIP666_0': 0}))['actions'][0]['before']
        self.assertIs(absent['known'], True)
        self.assertIs(absent['present'], False)
        self.assertIsNone(absent['value'])
        self.assertIs(zero['present'], True)
        self.assertEqual(zero['value'], 0)

    def test_malformed_statistics_or_marker_blocks_entire_current_plan(self):
        for statistics in ([], '', False, 1, {'cdk:VIP666_0': -1}, {'cdk:VIP666_0': True},
                           {'cdk:VIP666_0': 1.0}, {'cdk:VIP666_0': '1'},
                           {'cdk:VIP666_0': MAX_COUNT + 1}):
            result = plan(role(statistics), ['first', 'VIP666'])
            self.assertTrue(result['stop'])
            self.assertEqual(result['actions'], [])
        self.assertEqual(plan(role({'cdk:VIP666_0': MAX_COUNT}))['actions'], [])

    def test_expected_identity_is_required_and_strictly_scoped(self):
        invalid = [{'expected_role_id': None}, {'expected_server_id': None},
                   {'expected_role_id': True}, {'expected_server_id': True},
                   {'expected_role_id': '09001'}, {'expected_server_id': 1.0},
                   {'expected_role_id': 9002}, {'expected_server_id': 2},
                   {'provider': 'unsupported'}]
        for kwargs in invalid:
            result = plan(role({}), **kwargs)
            self.assertTrue(result['stop'])
            self.assertEqual(result['actions'], [])

    def test_role_and_body_provider_claims_cannot_cross_banks(self):
        for body in (role({}, provider='dream'),
                     {'role': {**role({})['role'], 'provider': 'dream'}},
                     role({}, rid=9002), role({}, sid=2), {}):
            self.assertTrue(plan(body)['stop'])

    def test_receipt_delta_is_never_a_role_read_even_with_identity_and_marker(self):
        receipt = {**role({'cdk:VIP666_0': 1}), 'reward': [{'itemId': 1, 'quantity': 10}]}
        result = plan(receipt)
        self.assertTrue(result['stop'])
        self.assertEqual(result['blocked'][0]['reason'], 'reward_receipt_not_role_read')

    def test_terminal_history_skips_only_same_exact_code(self):
        for status in ('confirmed', 'already_redeemed', 'invalid', 'expired', 'acknowledged', 'rejected'):
            result = plan(codes=['VIP666', 'vip666'], history=[record(status=status)])
            self.assertFalse(result['stop'])
            self.assertEqual([a['code'] for a in result['actions']], ['vip666'])
            self.assertEqual(result['skipped'][0]['status'], status)

    def test_unresolved_history_stops_account_even_after_code_removed_from_bank(self):
        for status in ('in_flight', 'uncertain', 'interrupted', 'unknown'):
            result = plan(codes=['different-code'], history=[record(status=status)])
            self.assertTrue(result['stop'])
            self.assertEqual(result['actions'], [])
            self.assertEqual(result['blocked'][0]['reason'], 'previous_attempt_unresolved')

    def test_all_history_rows_are_scoped_to_provider_role_and_server(self):
        for row in (record(provider='dream'), record(rid=9002), record(sid=2), record(sid=True)):
            self.assertTrue(plan(history=[row])['stop'])
        self.assertFalse(plan(history=[record(rid=9001, sid='1')])['stop'])

    def test_ambiguous_or_malformed_history_cannot_authorize_a_write(self):
        histories = [[record(), record(status='invalid')], [record(code=' VIP666 ')],
                     [record(status='success')], [record(status=None)], [None],
                     {}, (), [{'code': 'VIP666', 'status': 'confirmed'}]]
        for history in histories:
            self.assertTrue(plan(history=history)['stop'])

    def test_accumulated_history_can_exceed_one_bank_and_is_still_bounded(self):
        history = [record(f'old-code-{i}') for i in range(MAX_HISTORY)]
        result = plan(history=history)
        self.assertFalse(result['stop'])
        self.assertEqual(len(result['actions']), 1)
        history[-1]['status'] = 'in_flight'
        self.assertTrue(plan(history=history)['stop'])
        history.append(record('over-limit'))
        self.assertTrue(plan(history=history)['stop'])

    def test_inputs_are_unchanged_and_results_exclude_unrelated_role_secrets(self):
        body = role({})
        body['role']['roleToken'] = 'DO-NOT-COPY-THIS-FIXTURE'
        codes = [' VIP666 ', 'VIP666']
        history = [record('unselected')]
        saved = deepcopy((body, codes, history))
        result = plan(body, codes, history=history)
        self.assertEqual((body, codes, history), saved)
        self.assertNotIn('DO-NOT-COPY-THIS-FIXTURE', repr(result))
        result['actions'][0]['params']['key'] = 'other'
        self.assertEqual((body, codes, history), saved)


class RedemptionVerificationTest(unittest.TestCase):
    def test_positive_fresh_marker_confirms_state_for_each_provider(self):
        for provider in PROVIDERS:
            action = plan(provider=provider)['actions'][0]
            result = verify(action, role({'cdk:VIP666_0': 1}, provider=provider), provider=provider)
            self.assertIs(result['confirmed'], True)
            self.assertEqual(result['status'], 'confirmed')
            self.assertIs(result['continueBatch'], True)
            self.assertIs(result['newlyRedeemed'], True)
            self.assertIs(result['assetVerified'], False)
            self.assertIs(result['retryAllowed'], False)

    def test_unknown_initial_history_does_not_claim_new_reward_acquisition(self):
        action = plan(role())['actions'][0]
        result = verify(action, role({'cdk:VIP666_0': 1}))
        self.assertTrue(result['confirmed'])
        self.assertIsNone(result['newlyRedeemed'])
        self.assertIs(result['assetVerified'], False)

    def test_missing_post_marker_or_zero_stops_without_retry(self):
        action = plan()['actions'][0]
        for body in (role(), role(None), role({}), role({'cdk:VIP666_0': 0}),
                     role({'cdk:vip666_0': 1}), role({'cdk:VIP666_1': 1})):
            result = verify(action, body)
            self.assertFalse(result['confirmed'])
            self.assertFalse(result['continueBatch'])
            self.assertFalse(result['retryAllowed'])

    def test_success_ack_asset_delta_and_reward_receipt_never_confirm(self):
        action = plan()['actions'][0]
        for body in ({}, None, {'reward': [{'itemId': 1, 'quantity': 10}]},
                     {'role': {'statistics': {'cdk:VIP666_0': 1}}},
                     {**role({'cdk:VIP666_0': 1}), 'reward': []},
                     {'role': {**role({})['role'], 'items': {'1': {'quantity': 100}}}}):
            result = verify(action, body)
            self.assertFalse(result['confirmed'])
            self.assertFalse(result['continueBatch'])

    def test_provider_role_server_and_platform_cannot_change_during_attempt(self):
        action = plan()['actions'][0]
        cases = [(role({'cdk:VIP666_0': 1}, provider='dream'), {}),
                 (role({'cdk:VIP666_0': 1}, rid=9002), {}),
                 (role({'cdk:VIP666_0': 1}, sid=2), {}),
                 (role({'cdk:VIP666_0': 1}), {'platform_type': 'h5'}),
                 (role({'cdk:VIP666_0': 1}), {'expected_role_id': None})]
        for body, kwargs in cases:
            self.assertFalse(verify(action, body, **kwargs)['continueBatch'])

    def test_exact_chinese_punctuation_and_last_dream_code_remain_distinct(self):
        code = '交出太乙，饶你不死！'
        action = plan(codes=[code], provider='dream')['actions'][0]
        positive = role({'cdk:' + code + '_0': 1}, provider='dream')
        self.assertTrue(verify(action, positive, provider='dream')['confirmed'])
        other = role({'cdk:VIP001_0': 1, 'cdk:交出太乙,饶你不死!_0': 1}, provider='dream')
        self.assertFalse(verify(action, other, provider='dream')['confirmed'])

    def test_malformed_or_changed_action_never_confirms(self):
        base = plan()['actions'][0]
        invalid = [None, [], {}, {**base, 'feature': 'other'}, {**base, 'command': 'system_bind2platform'},
                   {**base, 'provider': 'dream'}, {**base, 'roleId': 9002},
                   {**base, 'serverId': 2}, {**base, 'code': ' VIP666 '},
                   {**base, 'params': {'key': 'VIP001', 'platformType': 'android'}},
                   {**base, 'params': {**base['params'], 'count': 1}},
                   {**base, 'params': None}]
        for action in invalid:
            self.assertFalse(verify(action, role({'cdk:VIP666_0': 1}))['continueBatch'])

    def test_forged_before_marker_types_or_inconsistent_unknown_state_are_rejected(self):
        base = plan()['actions'][0]
        before = base['before']
        invalid = [None, {}, {**before, 'known': 1}, {**before, 'present': 0},
                   {**before, 'redeemed': 0}, {**before, 'redeemed': None},
                   {**before, 'value': 0}, {**before, 'extra': True},
                   {**before, 'known': False}, {**before, 'statisticKey': 'cdk:VIP001_0'},
                   {**before, 'present': True, 'value': False},
                   {**before, 'present': True, 'value': 1}]
        for value in invalid:
            action = {**base, 'before': value}
            self.assertEqual(verify(action, role({'cdk:VIP666_0': 1}))['reason'], 'action_invalid')

    def test_explicit_zero_before_marker_can_confirm_and_inputs_stay_unchanged(self):
        action = plan(role({'cdk:VIP666_0': 0}))['actions'][0]
        body = role({'cdk:VIP666_0': 1})
        saved = deepcopy((action, body))
        self.assertIs(verify(action, body)['newlyRedeemed'], True)
        self.assertEqual((action, body), saved)


class RedemptionFailureTest(unittest.TestCase):
    def test_only_independently_audited_exact_rejections_continue(self):
        for provider in PROVIDERS:
            for code, status in ((200130, 'already_redeemed'), (200150, 'invalid'), (200230, 'expired')):
                result = classify_redeem_error('rejected', code, provider=provider)
                self.assertEqual(result['status'], status)
                self.assertTrue(result['continueBatch'])
                self.assertFalse(result['confirmed'])
                self.assertFalse(result['retryAllowed'])
                self.assertFalse(result['assetVerified'])

    def test_explicit_rejections_skip_code_and_continue_batch(self):
        for code in (200120, 200140, 7700020, 0, -1, 999999):
            result = classify_redeem_error('rejected', code)
            self.assertEqual(result['status'], 'rejected')
            self.assertTrue(result['continueBatch'])
            self.assertFalse(result['retryAllowed'])

    def test_timeout_network_and_interruption_never_become_known_rejection_or_retry(self):
        for kind in ('uncertain', 'network', 'disconnected', 'interrupted', 'timeout',
                     'authentication', 'protocol', 'DO-NOT-LEAK-RAW-EXCEPTION', None):
            result = classify_redeem_error(kind, 200130)
            self.assertEqual(result['status'], 'uncertain')
            self.assertFalse(result['continueBatch'])
            self.assertFalse(result['retryAllowed'])
            self.assertNotIn('DO-NOT-LEAK', repr(result))

    def test_string_bool_or_missing_error_code_does_not_guess_a_rejection(self):
        for code in ('200130', True, None, {}, []):
            result = classify_redeem_error('rejected', code)
            self.assertFalse(result['continueBatch'])
            self.assertIsNone(result['errorCode'])
        self.assertFalse(classify_redeem_error('rejected', 200130, provider='other')['continueBatch'])

    def test_cs_observed_outer_rejection_needs_exact_code_and_exact_message(self):
        result = classify_redeem_error('rejected', 10000, provider='cs', error_message='该礼包码已兑换过')
        self.assertEqual(result['status'], 'already_redeemed')
        self.assertTrue(result['continueBatch'])
        self.assertEqual(result['evidenceSource'], 'server_response_status')
        self.assertTrue(result['requiresFreshRoleAfter'])
        self.assertFalse(result['confirmed'])
        self.assertFalse(result['assetVerified'])
        self.assertFalse(result['retryAllowed'])

    def test_code_10000_without_the_observed_cs_message_stays_unclassified(self):
        for message in (None, '', '兑换码已经使用过', ' 该礼包码已兑换过', '该礼包码已兑换过 ',
                        '该礼包码已兑换过！', '该礼包码已兑换过\n', True, 1, [], {}):
            result = classify_redeem_error('rejected', 10000, provider='cs', error_message=message)
            self.assertEqual(result['status'], 'rejected')
            self.assertTrue(result['continueBatch'])
            self.assertFalse(result['retryAllowed'])

    def test_observed_message_cannot_cross_provider_error_kind_or_numeric_code(self):
        for provider in ('wushuang', 'dream', 'unknown'):
            result = classify_redeem_error('rejected', 10000, provider=provider, error_message='该礼包码已兑换过')
            self.assertEqual(result['continueBatch'],provider!='unknown')
        for kind, code in (('uncertain', 10000), ('network', 10000), ('rejected', '10000'),
                           ('rejected', True), ('rejected', 10001)):
            result = classify_redeem_error(kind, code, provider='cs', error_message='该礼包码已兑换过')
            self.assertEqual(result['continueBatch'],kind=='rejected' and type(code) is int)
            self.assertFalse(result['retryAllowed'])


def reward_row(**changes):
    return {'type': 3, 'itemId': 1001, 'value': 10, 'ext': 0, **changes}


def dream_status():
    return {'code': 0, 'status': 'done', 'msg': '该兑换码已领取，奖励已到账', 'reward': []}


class RedemptionReceiptTest(unittest.TestCase):
    def classify(self, response, *, provider='dream', action=None):
        if action is None:
            action = plan(provider=provider)['actions'][0]
        return classify_redeem_response(action, response, provider=provider)

    def assert_stopped(self, result):
        self.assertEqual(result['status'], 'uncertain')
        self.assertFalse(result['continueBatch'])
        self.assertFalse(result['confirmed'])
        self.assertFalse(result['assetVerified'])
        self.assertFalse(result['retryAllowed'])
        self.assertIsNone(result['newlyRedeemed'])

    def test_exact_observed_dream_status_is_already_used_without_asset_verification(self):
        result = self.classify(dream_status())
        self.assertEqual(result['status'], 'already_redeemed')
        self.assertEqual(result['evidenceSource'], 'server_response_status')
        self.assertTrue(result['continueBatch'])
        self.assertTrue(result['requiresFreshRoleAfter'])
        self.assertFalse(result['confirmed'])
        self.assertFalse(result['assetVerified'])
        self.assertFalse(result['retryAllowed'])
        self.assertIsNone(result['newlyRedeemed'])

    def test_dream_status_cannot_be_applied_to_other_providers(self):
        for provider in ('cs', 'wushuang'):
            self.assert_stopped(self.classify(dream_status(), provider=provider))

    def test_status_receipt_requires_every_exact_field_and_type(self):
        changes = [{'code': False}, {'code': True}, {'code': '0'}, {'code': None}, {'code': 1},
                   {'status': 'Done'}, {'status': 'done '}, {'status': True}, {'status': None},
                   {'msg': '该兑换码已领取,奖励已到账'}, {'msg': '该兑换码已领取，奖励已到账 '},
                   {'msg': '兑换成功'}, {'msg': None}, {'reward': None}, {'reward': ()},
                   {'reward': {}}, {'reward': [None]}, {'unexpected': True}]
        for change in changes:
            with self.subTest(change=change):
                self.assert_stopped(self.classify({**dream_status(), **change}))
        for missing in dream_status():
            self.assert_stopped(self.classify({key: value for key, value in dream_status().items() if key != missing}))

    def test_empty_success_ack_or_unrecognized_text_does_not_prove_a_receipt(self):
        for provider in PROVIDERS:
            for response in (None, {}, [], True, {'code': 0}, {'reward': []},
                             {'role': {}, 'reward': []}, {'code': 0, 'status': 'done', 'msg': 'ok', 'reward': []}):
                self.assert_stopped(self.classify(response, provider=provider))

    def test_valid_nonempty_standard_rewards_acknowledge_the_correlated_write_only(self):
        for provider in PROVIDERS:
            for response in ({'reward': [reward_row()]},
                             {'role': {}, 'reward': [reward_row()]},
                             {'role': {'roleId': 9001, 'serverId': 1}, 'reward': [reward_row()]},
                             {'code': 0, 'status': 'done', 'msg': 'ok', 'reward': [reward_row()]}):
                result = self.classify(response, provider=provider)
                self.assertEqual(result['status'], 'acknowledged')
                self.assertEqual(result['evidenceSource'], 'server_reward_receipt')
                self.assertTrue(result['continueBatch'])
                self.assertTrue(result['requiresFreshRoleAfter'])
                self.assertFalse(result['confirmed'])
                self.assertFalse(result['assetVerified'])
                self.assertFalse(result['retryAllowed'])
                self.assertIsNone(result['newlyRedeemed'])

    def test_constructor_defaults_apply_only_to_omitted_item_id_and_ext(self):
        for row in ({'type': 1, 'value': 10}, {'type': 3, 'itemId': 1001, 'value': 10},
                    {'type': 1, 'value': 10, 'ext': 0}):
            result = self.classify({'reward': [row]})
            self.assertEqual(result['status'], 'acknowledged')
            self.assertFalse(result['assetVerified'])
        for field in ('itemId', 'ext'):
            for value in (None, True, False, '0', 0.0, -1, 2 ** 53, [], {}):
                self.assert_stopped(self.classify({'reward': [reward_row(**{field: value})]}))

    def test_reward_type_and_value_must_be_explicit_positive_integers(self):
        for field in ('type', 'value'):
            row = reward_row()
            del row[field]
            self.assert_stopped(self.classify({'reward': [row]}))
            for value in (0, -1, None, True, False, '1', 1.0, [], {}):
                self.assert_stopped(self.classify({'reward': [reward_row(**{field: value})]}))
        self.assert_stopped(self.classify({'reward': [reward_row(type=2 ** 53)]}))
        self.assert_stopped(self.classify({'reward': [reward_row(value=MAX_COUNT + 1)]}))

    def test_numeric_reward_amounts_can_be_large_and_currency_item_id_can_be_zero(self):
        for value in (2 ** 200 + 93, MAX_COUNT):
            result = self.classify({'reward': [reward_row(type=1, itemId=0, value=value)]})
            self.assertEqual(result['status'], 'acknowledged')
            self.assertNotIn(str(value), repr(result))

    def test_unknown_reward_fields_or_any_malformed_row_reject_the_entire_array(self):
        for rows in ((reward_row(),), {'0': reward_row()}, 'reward', [None], [[]],
                     [reward_row(), None], [reward_row(), reward_row(value='10')],
                     [{**reward_row(), 'quantity': 10}]):
            self.assert_stopped(self.classify({'reward': rows}))

    def test_reward_array_is_nonempty_and_bounded(self):
        result = self.classify({'reward': [reward_row()] * MAX_REWARD_ROWS})
        self.assertEqual(result['status'], 'acknowledged')
        self.assert_stopped(self.classify({'reward': [reward_row()] * (MAX_REWARD_ROWS + 1)}))

    def test_nonempty_reward_with_dream_message_is_receipt_not_empty_already_used_pattern(self):
        response = {**dream_status(), 'reward': [reward_row()]}
        result = self.classify(response)
        self.assertEqual(result['status'], 'acknowledged')
        self.assertEqual(result['evidenceSource'], 'server_reward_receipt')

    def test_dream_empty_pay_center_sidecar_is_not_balance_or_reward_evidence(self):
        response = {'code': 0, 'status': 'done', 'msg': '兑换成功，奖励已到账',
                    'role': {}, 'reward': [reward_row()], 'payCenter': {}}
        saved = deepcopy(response)
        result = self.classify(response)
        self.assertEqual(result['status'], 'acknowledged')
        self.assertFalse(result['assetVerified'])
        self.assertEqual(response, saved)
        self.assertEqual(self.classify({**dream_status(), 'payCenter': {}})['status'],
                         'already_redeemed')
        self.assert_stopped(self.classify({'payCenter': {}}))
        self.assert_stopped(self.classify({'reward': [], 'payCenter': {}}))
        for value in (None, [], '', 0, False, {'balance': 10}, {'roleId': 9002}):
            self.assert_stopped(self.classify({**response, 'payCenter': value}))
        for provider in ('cs', 'wushuang'):
            self.assert_stopped(self.classify(response, provider=provider))

    def test_non_success_codes_or_status_cannot_be_overridden_by_a_reward_array(self):
        for change in ({'code': 10000}, {'code': 200150}, {'code': None}, {'code': False},
                       {'code': '0'}, {'status': 'failed'}, {'status': None}, {'status': True},
                       {'msg': None}, {'msg': True}, {'error': 'rejected'}):
            self.assert_stopped(self.classify({'reward': [reward_row()], **change}))

    def test_action_is_bound_to_provider_command_exact_code_params_and_platform(self):
        action = plan(provider='dream')['actions'][0]
        invalid = [None, [], {}, {**action, 'provider': 'cs'}, {**action, 'feature': 'other'},
                   {**action, 'command': 'system_bind2platform'}, {**action, 'code': ' VIP666 '},
                   {**action, 'roleId': None}, {**action, 'roleId': True}, {**action, 'serverId': 0},
                   {**action, 'params': {'key': 'vip666', 'platformType': 'android'}},
                   {**action, 'params': {'key': 'VIP666', 'platformType': 'mix'}},
                   {**action, 'params': {'key': 'VIP666', 'platformType': 'ios'}},
                   {**action, 'params': {**action['params'], 'count': 1}}, {**action, 'params': None}]
        for candidate in invalid:
            self.assert_stopped(classify_redeem_response(candidate, dream_status(), provider='dream'))
        self.assert_stopped(classify_redeem_response(action, dream_status(), provider='unsupported'))

    def test_each_provider_default_profile_is_checked_before_reward_receipt_acceptance(self):
        for provider in PROVIDERS:
            action = plan(provider=provider)['actions'][0]
            action['params']['platformType'] = 'android' if provider == 'wushuang' else 'h5'
            self.assert_stopped(self.classify({'reward': [reward_row()]}, provider=provider, action=action))

    def test_any_receipt_identity_must_match_the_action(self):
        for additions in ({'provider': 'cs'}, {'roleId': 9002}, {'serverId': 2},
                          {'roleId': True}, {'serverId': None}, {'role': None}, {'role': []},
                          {'role': {'provider': 'cs'}}, {'role': {'roleId': 9002}},
                          {'role': {'serverId': 2}}):
            self.assert_stopped(self.classify({'reward': [reward_row()], **additions}))
        result = self.classify({'roleId': '9001', 'serverId': '1', 'provider': 'dream',
                                'role': {'roleId': 9001, 'serverId': 1}, 'reward': [reward_row()]})
        self.assertEqual(result['status'], 'acknowledged')

    def test_receipt_classification_does_not_relax_existing_marker_verification(self):
        action = plan(provider='dream')['actions'][0]
        receipt = {'role': {'roleId': 9001, 'serverId': 1}, 'reward': [reward_row()]}
        self.assertEqual(self.classify(receipt, action=action)['status'], 'acknowledged')
        self.assertFalse(verify(action, receipt, provider='dream')['confirmed'])
        self.assertFalse(verify(action, role({}, provider='dream'), provider='dream')['confirmed'])
        self.assertTrue(verify(action, role({'cdk:VIP666_0': 1}, provider='dream'), provider='dream')['confirmed'])

    def test_acknowledged_history_skips_code_without_replaying_and_unknown_still_blocks(self):
        history = [record(status='acknowledged')]
        result = plan(codes=['VIP666', 'VIP001'], history=history)
        self.assertFalse(result['stop'])
        self.assertEqual([a['code'] for a in result['actions']], ['VIP001'])
        self.assertEqual(result['skipped'][0]['status'], 'acknowledged')
        result = plan(codes=['VIP001'], history=history + [record('other-code', 'uncertain')])
        self.assertTrue(result['stop'])
        self.assertEqual(result['actions'], [])

    def test_inputs_stay_unchanged_and_raw_response_or_private_role_values_are_not_copied(self):
        action = plan(provider='dream')['actions'][0]
        response = {'role': {'roleId': 9001, 'serverId': 1, 'roleToken': 'PRIVATE-ROLE-FIXTURE'},
                    'msg': 'PRIVATE-MESSAGE-FIXTURE', 'reward': [reward_row()]}
        saved = deepcopy((action, response))
        result = self.classify(response, action=action)
        self.assertEqual(result['status'], 'acknowledged')
        self.assertEqual((action, response), saved)
        self.assertNotIn('PRIVATE-', repr(result))
        result = classify_redeem_error('rejected', 10000, error_message='PRIVATE-ERROR-FIXTURE')
        self.assertNotIn('PRIVATE-', repr(result))


if __name__ == '__main__':
    unittest.main()
