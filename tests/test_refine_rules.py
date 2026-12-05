"""Personal-target validation and pure previews, with no game connections."""
from copy import deepcopy
import json
import math
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from item_state import inspect_items
from refine_state import inspect_refining
from refine_rules import (MAX_INTEGER, RefinePolicyError, normalize_refine_policy,
                          preview_refine_policy)


def policy():
    return {'heroId': '101', 'part': 1,
            'targets': [{'attrId': 103, 'minColor': 5, 'count': 2}],
            'maxAttempts': 100, 'materialBudget': 5000}


def word(attr=103, color=6, locked=True):
    return {'colorId': color, 'attrId': attr, 'attrNum': 87.5,
            'allAttrNum': 87500, 'isLocked': locked}


def body():
    return {'role': {'roleId': 42, 'heroes': {'101': {'heroId': 101, 'equipment': {
        '1': {'equipId': 5001, 'level': 4000, 'curQuenchId': 1, 'quenchTimes': 11000,
              'quenchTimes2': 200, 'quenches': {'1': word(),
                                              '2': word(color=5, locked=False)},
              'quenches2': {'1': word(attr=999, color=6)}, 'seed': 987654321}}}},
        'items': {'1022': {'itemId': 1022, 'quantity': 3000},
                  '1023': {'itemId': 1023, 'quantity': 20}},
        'expireItems': {}, 'pack': {}}}


def summaries(provider='cs'):
    snapshot = body()
    return (inspect_refining(snapshot, provider=provider),
            inspect_items(snapshot, provider=provider))


def runtime(provider='cs'):
    # Deliberate fixture values, not current server configuration evidence.
    return {'provider': provider, 'current': True, 'baseItemId': 1022,
            'baseItemNum': 10, 'lockItemId': 1023, 'lockItemNumPerLockedSlot': 1}


class RefineRulesTests(unittest.TestCase):
    def preview(self, p=None, *, refine=None, items=None, rules=None):
        original_refine, original_items = summaries()
        return preview_refine_policy(policy() if p is None else p,
            original_refine if refine is None else refine,
            original_items if items is None else items, runtime_rules=rules)

    def test_normalized_setting_is_strict_independent_and_round_trips(self):
        p = policy()
        result = normalize_refine_policy(p)
        self.assertEqual(result, dict(p, preserveLocks=True))
        self.assertEqual(normalize_refine_policy(result), result)
        result['targets'][0]['count'] = 1
        self.assertEqual(p['targets'][0]['count'], 2)

    def test_all_real_target_colors_include_red_six_but_not_zero(self):
        for color in range(1, 7):
            p = policy()
            p['targets'][0]['minColor'] = color
            self.assertEqual(normalize_refine_policy(p)['targets'][0]['minColor'], color)
        for color in (0, 7, True, 5.0, '6', None):
            p = policy()
            p['targets'][0]['minColor'] = color
            with self.subTest(color=color), self.assertRaises(RefinePolicyError):
                normalize_refine_policy(p)

    def test_hero_identity_must_be_positive_canonical_decimal_string(self):
        for hero in (0, 101, '', '0', '01', '+101', ' 101', '１０１', True, None):
            p = dict(policy(), heroId=hero)
            with self.subTest(hero=hero), self.assertRaises(RefinePolicyError):
                normalize_refine_policy(p)

    def test_part_attempt_and_material_budget_bounds_and_bool_rejection(self):
        for part in (1, 2, 3, 4):
            self.assertEqual(normalize_refine_policy(dict(policy(), part=part))['part'], part)
        for key, values in {'part': (0, 5, True, '1', 1.0),
                            'maxAttempts': (0, 10001, True, '1', 1.0),
                            'materialBudget': (0, MAX_INTEGER + 1, True, '1', 1.0)}.items():
            for value in values:
                with self.subTest(key=key, value=value), self.assertRaises(RefinePolicyError):
                    normalize_refine_policy(dict(policy(), **{key: value}))
        self.assertEqual(normalize_refine_policy(dict(policy(), maxAttempts=10000,
            materialBudget=MAX_INTEGER))['materialBudget'], MAX_INTEGER)

    def test_targets_nonempty_exact_fields_unique_attributes_total_at_most_five(self):
        invalid = [[], (), None, [{'attrId': 103, 'count': 1}],
            [{'attrId': 103, 'minColor': 5, 'count': 0}],
            [{'attrId': 103, 'minColor': 5, 'count': 6}],
            [{'attrId': 0, 'minColor': 5, 'count': 1}],
            [{'attrId': True, 'minColor': 5, 'count': 1}],
            [{'attrId': 103, 'minColor': 5, 'count': True}],
            [{'attrId': 103, 'minColor': 5, 'count': 1, 'seed': 12}],
            [{'attrId': 103, 'minColor': 5, 'count': 1},
             {'attrId': 103, 'minColor': 6, 'count': 1}],
            [{'attrId': 103, 'minColor': 5, 'count': 3},
             {'attrId': 104, 'minColor': 6, 'count': 3}]]
        for targets in invalid:
            with self.subTest(targets=targets), self.assertRaises(RefinePolicyError):
                normalize_refine_policy(dict(policy(), targets=targets))
        five = [{'attrId': i + 1, 'minColor': 1, 'count': 1} for i in range(5)]
        self.assertEqual(len(normalize_refine_policy(dict(policy(), targets=five))['targets']), 5)

    def test_unlock_seed_replacement_unknown_fields_and_non_true_lock_policy_rejected(self):
        for key in ('unlock', 'replaceSeed', 'seed', 'quenchId', 'cmd', 'price', 'unknown'):
            with self.subTest(key=key), self.assertRaises(RefinePolicyError):
                normalize_refine_policy(dict(policy(), **{key: 'PRIVATE-SENTINEL'}))
        for value in (False, 1, 'true', None, []):
            with self.subTest(value=value), self.assertRaises(RefinePolicyError):
                normalize_refine_policy(dict(policy(), preserveLocks=value))
        missing = policy()
        del missing['part']
        with self.assertRaises(RefinePolicyError):
            normalize_refine_policy(missing)

    def test_policy_validation_errors_never_echo_supplied_unknown_keys_or_values(self):
        p = dict(policy(), **{'PRIVATE-SENTINEL': 'SECRET'})
        with self.assertRaises(RefinePolicyError) as caught:
            normalize_refine_policy(p)
        self.assertNotIn('PRIVATE-SENTINEL', str(caught.exception))
        self.assertNotIn('SECRET', str(caught.exception))

    def test_current_attributes_match_at_or_above_color_and_report_preserved_locks(self):
        result = self.preview()
        self.assertTrue(result['goalSatisfied'])
        self.assertEqual(result['equipment']['lockedCount'], 1)
        self.assertEqual(result['equipment']['unlockedCount'], 1)
        self.assertEqual(result['targetProgress'], [{'attrId': 103, 'minColor': 5,
            'required': 2, 'matched': 2, 'lockedMatched': 1, 'remaining': 0, 'satisfied': True}])
        self.assertEqual(result['equipment']['curQuenchId'], 1)

    def test_red_requirement_does_not_count_orange(self):
        p = policy()
        p['targets'][0]['minColor'] = 6
        result = self.preview(p)
        self.assertFalse(result['goalSatisfied'])
        self.assertEqual(result['targetProgress'][0]['matched'], 1)
        self.assertEqual(result['targetProgress'][0]['remaining'], 1)

    def test_reverse_face_is_never_a_replacement_candidate_or_target_source(self):
        p = dict(policy(), targets=[{'attrId': 999, 'minColor': 6, 'count': 1}])
        result = self.preview(p)
        self.assertFalse(result['goalSatisfied'])
        self.assertEqual(result['targetProgress'][0]['matched'], 0)
        self.assertEqual(result['actions'], [])

    def test_missing_equipment_blocks_with_unknown_progress_not_zero_matches(self):
        refine, items = summaries()
        refine['rows'] = []
        result = self.preview(refine=refine, items=items)
        self.assertIn('equipment_not_observed', result['blocked'])
        self.assertIsNone(result['goalSatisfied'])
        self.assertIsNone(result['targetProgress'][0]['matched'])
        self.assertIsNone(result['equipment']['lockedCount'])

    def test_ambiguous_or_missing_equipment_identity_cannot_become_actionable(self):
        refine, _ = summaries()
        refine['rows'].append(deepcopy(refine['rows'][0]))
        result = self.preview(refine=refine)
        self.assertIn('equipment_identity_ambiguous', result['blocked'])
        self.assertIsNone(result['goalSatisfied'])
        refine, _ = summaries()
        refine['rows'][0]['equipId'] = None
        self.assertIn('equipment_identity_unverified', self.preview(refine=refine)['blocked'])

    def test_missing_lock_or_attribute_fields_block_and_preserve_unknown(self):
        for field in ('colorId', 'attrId', 'isLocked', 'attrNum', 'allAttrNum'):
            refine, _ = summaries()
            del refine['rows'][0]['quenches'][0][field]
            result = self.preview(refine=refine)
            with self.subTest(field=field):
                self.assertIn('current_attributes_unverified', result['blocked'])
                self.assertIsNone(result['goalSatisfied'])
                self.assertIsNone(result['targetProgress'][0]['matched'])
        refine, _ = summaries()
        refine['rows'][0]['lockedCount'] = None
        result = self.preview(refine=refine)
        self.assertIn('lock_count_unverified', result['blocked'])
        self.assertIsNone(result['equipment']['lockedCount'])

    def test_empty_known_slots_are_distinct_from_missing_attributes(self):
        refine, _ = summaries()
        refine['rows'][0].update(quenches=[], slotCount=0, lockedCount=0)
        result = self.preview(refine=refine)
        self.assertFalse(result['goalSatisfied'])
        self.assertEqual(result['targetProgress'][0]['matched'], 0)
        self.assertEqual(result['equipment']['lockedCount'], 0)
        self.assertIn('usable_refining_slots_missing', result['blocked'])
        refine['rows'][0]['quenches'] = None
        result = self.preview(refine=refine)
        self.assertIsNone(result['goalSatisfied'])
        self.assertIsNone(result['equipment']['slotCount'])

    def test_duplicate_slots_inconsistent_counts_and_invalid_numbers_are_blocked(self):
        for mutation in ('duplicate', 'count', 'nan', 'huge'):
            refine, _ = summaries()
            row = refine['rows'][0]
            if mutation == 'duplicate':
                row['quenches'][1]['slot'] = row['quenches'][0]['slot']
            elif mutation == 'count':
                row['slotCount'] = 5
            else:
                row['quenches'][0]['attrNum'] = math.nan if mutation == 'nan' else 10 ** 1000
            result = self.preview(refine=refine)
            with self.subTest(mutation=mutation):
                self.assertIsNone(result['goalSatisfied'])
                self.assertIn('current_attributes_unverified', result['blocked'])

    def test_fewer_available_slots_and_preserved_wrong_locks_explain_infeasible_targets(self):
        p = dict(policy(), targets=[{'attrId': 999, 'minColor': 6, 'count': 2}])
        result = self.preview(p)
        self.assertIn('preserved_locks_prevent_targets', result['blocked'])
        p['targets'][0]['count'] = 3
        result = self.preview(p)
        self.assertIn('target_slot_count_exceeds_available', result['blocked'])
        self.assertTrue(result['preserveLocks'])

    def test_all_locked_unmet_goal_blocks_without_suggesting_unlock(self):
        refine, _ = summaries()
        row = refine['rows'][0]
        row['quenches'][1]['isLocked'] = True
        row['lockedCount'] = 2
        p = dict(policy(), targets=[{'attrId': 999, 'minColor': 1, 'count': 1}])
        result = self.preview(p, refine=refine)
        self.assertIn('no_unlocked_refining_slots', result['blocked'])
        self.assertEqual(result['equipment']['unlockedCount'], 0)
        self.assertEqual(result['actions'], [])
        self.assertTrue(self.preview(refine=refine)['goalSatisfied'])

    def test_account_provider_missing_identity_and_truncated_snapshots_remain_blocked(self):
        for change in ('role', 'provider', 'missing_role', 'truncated', 'bad_provider'):
            refine, items = summaries()
            if change == 'role':
                items['roleId'] = '99'
            elif change == 'provider':
                items['provider'] = 'dream'
            elif change == 'missing_role':
                refine['roleId'] = None
            elif change == 'bad_provider':
                refine['provider'] = []
            else:
                refine['limits']['truncated'] = True
            result = self.preview(refine=refine, items=items, rules=runtime())
            expected = ('snapshot_identity_mismatch' if change in ('role', 'provider') else
                        'refining_snapshot_incomplete' if change == 'truncated' else
                        'snapshot_identity_unverified')
            with self.subTest(change=change):
                self.assertIn(expected, result['blocked'])
                if change != 'truncated':
                    self.assertIsNone(result['material']['observedBaseQuantity'])

    def test_unknown_costs_do_not_prevent_saving_or_invent_free_attempts(self):
        result = self.preview()
        self.assertTrue(result['saveAllowed'])
        self.assertIn('current_cost_rules_unverified', result['blocked'])
        self.assertIsNone(result['material']['configuredCost'])
        self.assertIsNone(result['material']['availableQuantity'])
        self.assertIsNone(result['material']['estimatedAttempts'])
        self.assertIn('仍可保存个人目标', result['message'])

    def test_historical_wrong_provider_boolean_prices_or_extra_runtime_fields_not_current_rules(self):
        for rules in (dict(runtime(), current=False), dict(runtime(), current=1),
                      dict(runtime(), provider='dream'), dict(runtime(), baseItemNum=True),
                      dict(runtime(), metadataOnly=True), {'current': True}, []):
            result = self.preview(rules=rules)
            with self.subTest(rules=rules):
                self.assertIn('current_cost_rules_unverified', result['blocked'])
                self.assertIsNone(result['material']['configuredCost'])

    def test_current_configured_costs_and_raw_inventory_remain_display_only(self):
        result = self.preview(rules=runtime())
        self.assertEqual(result['material']['rulesStatus'], 'configured')
        self.assertEqual(result['material']['observedBaseQuantity'], 3000)
        self.assertEqual(result['material']['observedLockQuantity'], 20)
        self.assertIsNone(result['material']['availableQuantity'])
        self.assertIsNone(result['material']['estimatedAttempts'])
        self.assertIn('material_availability_and_free_uses_unverified', result['blocked'])
        self.assertFalse(result['executable'])
        self.assertEqual(result['actions'], [])

    def test_missing_material_fields_are_unknown_while_observed_zero_is_preserved(self):
        _, items = summaries()
        items['items'][0]['quantity'] = 0
        result = self.preview(items=items, rules=runtime())
        self.assertEqual(result['material']['observedBaseQuantity'], 0)
        del items['items'][0]['quantity']
        result = self.preview(items=items, rules=runtime())
        self.assertIsNone(result['material']['observedBaseQuantity'])
        self.assertIn('material_quantity_unverified', result['blocked'])

    def test_all_three_provider_summaries_can_inspect_personal_goals(self):
        for provider in ('cs', 'wushuang', 'dream'):
            refine, items = summaries(provider)
            result = preview_refine_policy(policy(), refine, items)
            with self.subTest(provider=provider):
                self.assertTrue(result['goalSatisfied'])
                self.assertTrue(result['saveAllowed'])
                self.assertFalse(result['executable'])

    def test_output_does_not_echo_snapshot_credentials_raw_seed_or_unexpected_fields(self):
        refine, items = summaries()
        for source in (refine, items):
            source.update(password='PRIVATE-SENTINEL', roleToken='PRIVATE-SENTINEL')
        refine['rows'][0]['seed'] = 'PRIVATE-SENTINEL'
        result = self.preview(refine=refine, items=items)
        rendered = json.dumps(result, allow_nan=False)
        for forbidden in ('PRIVATE-SENTINEL', 'roleToken', 'password', 'seed', 'cmd'):
            self.assertNotIn(forbidden, rendered)

    def test_preview_does_not_mutate_inputs_or_keep_mutable_references(self):
        p, (refine, items), rules = policy(), summaries(), runtime()
        originals = deepcopy((p, refine, items, rules))
        result = preview_refine_policy(p, refine, items, runtime_rules=rules)
        result['policy']['targets'][0]['count'] = 5
        result['material']['configuredCost']['baseItemNum'] = 999
        self.assertEqual((p, refine, items, rules), originals)

    def test_unknown_function_parameters_are_rejected_instead_of_becoming_commands(self):
        refine, items = summaries()
        with self.assertRaises(TypeError):
            preview_refine_policy(policy(), refine, items, seed=12)
        with self.assertRaises(TypeError):
            normalize_refine_policy(policy(), unlock=True)


if __name__ == '__main__':
    unittest.main()
