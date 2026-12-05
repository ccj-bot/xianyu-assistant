"""Focused regression of reference-inspired refining options; previews only."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from refine_rules import (MAX_INTEGER, RefinePolicyError, normalize_refine_policy,
                          preview_refine_policy)
from test_refine_rules import policy, runtime, summaries, word


def target(attr=103, *, color=5, count=1, ratio=None):
    result = {'attrId': attr, 'minColor': color, 'count': count}
    if ratio is not None:
        result['minRatio'] = ratio
    return result


def parsed_word(slot, attr=103, *, color=6, locked=False, ratio=87.5, all_value=87500):
    result = {**word(attr=attr, color=color, locked=locked), 'slot': slot,
              'attrNum': ratio, 'allAttrNum': all_value}
    return result


def with_words(refining, values):
    row = refining['rows'][0]
    row.update(quenches=deepcopy(values), slotCount=len(values),
               lockedCount=sum(value['isLocked'] for value in values),
               quenchesStatus='known', status='known', unknownFields=[])
    return refining


class ReferencePolicyValidationTest(unittest.TestCase):
    def test_mismatched_account_summaries_never_show_lock_candidates(self):
        refine, items = summaries()
        with_words(refine, [parsed_word(1), parsed_word(2, attr=104)])
        p = dict(policy(), autoLock=True, lockMaterialBudget=5,
                 targets=[target(count=2)])
        self.assertEqual(preview_refine_policy(p, refine, items)['lockPreview']['candidateSlots'], [1])
        items['roleId'] = '99'
        result = preview_refine_policy(p, refine, items)
        self.assertIn('snapshot_identity_mismatch', result['blocked'])
        self.assertEqual(result['lockPreview']['candidateSlots'], [])

    def test_old_schema_remains_identical_and_does_not_gain_guessed_optional_settings(self):
        original = policy()
        self.assertEqual(normalize_refine_policy(original), {**original, 'preserveLocks': True})
        preview = preview_refine_policy(original, *summaries())
        self.assertTrue(preview['goalSatisfied'])
        self.assertEqual(preview['lockPreview'], {'autoLock': False, 'candidateSlots': [], 'readOnly': True})
        self.assertIsNone(preview['material']['lockBudget'])
        for key in ('autoLock', 'delayMs', 'lockMaterialBudget'):
            self.assertNotIn(key, preview['policy'])
        self.assertNotIn('minRatio', preview['targetProgress'][0])

    def test_optional_fields_round_trip_without_mutating_the_supplied_policy(self):
        original = {**policy(), 'autoLock': True, 'delayMs': 0, 'lockMaterialBudget': 0,
                    'targets': [target(color=0, ratio=80.5)]}
        before = deepcopy(original)
        result = normalize_refine_policy(original)
        self.assertEqual(normalize_refine_policy(result), result)
        self.assertEqual(result['delayMs'], 0)
        self.assertIs(result['autoLock'], True)
        self.assertEqual(result['lockMaterialBudget'], 0)
        result['targets'][0]['minRatio'] = 100
        self.assertEqual(original, before)

    def test_auto_lock_requires_boolean_and_an_explicit_nonnegative_lock_budget(self):
        for invalid in (0, 1, 'true', None, [], {}):
            with self.subTest(invalid=invalid), self.assertRaises(RefinePolicyError) as caught:
                normalize_refine_policy({**policy(), 'autoLock': invalid, 'lockMaterialBudget': 0})
            self.assertEqual(caught.exception.code, 'auto_lock_invalid')
        with self.assertRaises(RefinePolicyError) as caught:
            normalize_refine_policy({**policy(), 'autoLock': True})
        self.assertEqual(caught.exception.code, 'lock_material_budget_required')
        self.assertFalse(normalize_refine_policy({**policy(), 'autoLock': False})['autoLock'])
        for budget in (0, 1, MAX_INTEGER):
            result = normalize_refine_policy({**policy(), 'autoLock': True, 'lockMaterialBudget': budget})
            self.assertEqual(result['lockMaterialBudget'], budget)
        for budget in (-1, True, 1.0, '1', None, MAX_INTEGER + 1):
            with self.subTest(budget=budget), self.assertRaises(RefinePolicyError) as caught:
                normalize_refine_policy({**policy(), 'lockMaterialBudget': budget})
            self.assertEqual(caught.exception.code, 'lock_material_budget_invalid')

    def test_delay_accepts_exact_integer_boundaries_and_rejects_boolean_or_coerced_values(self):
        for delay in (0, 1, 9999, 10000):
            self.assertEqual(normalize_refine_policy({**policy(), 'delayMs': delay})['delayMs'], delay)
        for delay in (-1, 10001, True, False, '1000', 1000.0, None, 10 ** 1000):
            with self.subTest(delay_type=type(delay).__name__), self.assertRaises(RefinePolicyError) as caught:
                normalize_refine_policy({**policy(), 'delayMs': delay})
            self.assertEqual(caught.exception.code, 'delay_invalid')

    def test_minimum_ratio_accepts_one_to_one_hundred_inclusive_and_rejects_nonfinite_or_huge_values(self):
        for ratio in (1, 1.001, 80, 87.5, 99.999, 100):
            result = normalize_refine_policy({**policy(), 'targets': [target(color=0, ratio=ratio)]})
            self.assertEqual(result['targets'][0]['minRatio'], ratio)
        for ratio in (0, 0.999, 100.001, -1, True, False, '80', None,
                      float('nan'), float('inf'), -float('inf'), 10 ** 1000):
            invalid_target = {**target(color=0), 'minRatio': ratio}
            with self.subTest(ratio_type=type(ratio).__name__), self.assertRaises(RefinePolicyError) as caught:
                normalize_refine_policy({**policy(), 'targets': [invalid_target]})
            self.assertEqual(caught.exception.code, 'minimum_ratio_invalid')

    def test_color_zero_requires_a_ratio_while_nonzero_quality_can_combine_with_ratio(self):
        with self.assertRaises(RefinePolicyError) as caught:
            normalize_refine_policy({**policy(), 'targets': [target(color=0)]})
        self.assertEqual(caught.exception.code, 'minimum_color_invalid')
        for color in range(7):
            normalized = normalize_refine_policy({**policy(), 'targets': [target(color=color, ratio=80)]})
            self.assertEqual(normalized['targets'][0]['minColor'], color)
        for color in (-1, 7, True, 0.0, '0', None):
            with self.subTest(color=color), self.assertRaises(RefinePolicyError):
                normalize_refine_policy({**policy(), 'targets': [target(color=color, ratio=80)]})

    def test_new_fields_do_not_admit_unlock_commands_duplicate_targets_or_more_than_five_slots(self):
        for extra in ({'command': 'equipment_quench'}, {'unlock': True}, {'seed': 'SECRET-SENTINEL'}):
            with self.subTest(extra=extra), self.assertRaises(RefinePolicyError) as caught:
                normalize_refine_policy({**policy(), 'autoLock': True, 'lockMaterialBudget': 0, **extra})
            self.assertNotIn('SECRET-SENTINEL', str(caught.exception))
        for targets in ([target(count=1), target(count=1, ratio=80)],
                        [target(count=3), target(attr=104, count=3)]):
            with self.assertRaises(RefinePolicyError):
                normalize_refine_policy({**policy(), 'targets': targets})


class ReferenceProgressTest(unittest.TestCase):
    def preview(self, *, targets=None, values=None, provider='cs', **options):
        refining, items = summaries(provider)
        if values is not None:
            with_words(refining, values)
        setting = {**policy(), **options}
        if targets is not None:
            setting['targets'] = targets
        return preview_refine_policy(setting, refining, items)

    def test_current_cs_and_ws_ratios_use_all_value_scale_and_precise_thresholds(self):
        for provider in ('cs', 'wushuang'):
            for all_value, expected in ((79999, False), (80000, True), (80001, True)):
                with self.subTest(provider=provider, all_value=all_value):
                    result = self.preview(provider=provider, targets=[target(color=0, ratio=80)],
                        values=[parsed_word(1, color=1, ratio=99, all_value=all_value)])
                    self.assertIs(result['goalSatisfied'], expected)
                    self.assertEqual(result['targetProgress'][0]['matched'], int(expected))
                    self.assertEqual(result['targetProgress'][0]['minRatio'], 80)
            result = self.preview(provider=provider, targets=[target(color=0, ratio=80)],
                values=[parsed_word(1, ratio=100, all_value=1000)])
            self.assertFalse(result['goalSatisfied'])  # allAttrNum takes precedence over attrNum.

    def test_zero_all_value_falls_back_to_attr_num_without_rescaling(self):
        for provider in ('cs', 'wushuang'):
            for ratio, expected in ((79.999, False), (80, True), (80.001, True)):
                result = self.preview(provider=provider, targets=[target(color=0, ratio=80)],
                    values=[parsed_word(1, color=1, ratio=ratio, all_value=0)])
                with self.subTest(provider=provider, ratio=ratio):
                    self.assertIs(result['goalSatisfied'], expected)
        blank = self.preview(targets=[target(color=0, ratio=80)],
            values=[parsed_word(1, color=0, ratio=99, all_value=0)])
        self.assertFalse(blank['goalSatisfied'])

    def test_quality_and_ratio_require_both_to_match(self):
        for color, ratio, expected in ((5, 99, False), (6, 79.999, False), (6, 80, True)):
            with self.subTest(color=color, ratio=ratio):
                result = self.preview(targets=[target(color=6, ratio=80)],
                    values=[parsed_word(1, color=color, ratio=ratio, all_value=0)])
                self.assertIs(result['goalSatisfied'], expected)

    def test_ratio_boundaries_one_and_one_hundred_are_inclusive(self):
        for ratio in (1, 100):
            result = self.preview(targets=[target(color=0, ratio=ratio)],
                values=[parsed_word(1, color=1, ratio=0, all_value=ratio * 1000)])
            self.assertTrue(result['goalSatisfied'])

    def test_dream_ratio_progress_stays_unknown_and_never_plans_locks(self):
        result = self.preview(provider='dream', targets=[target(color=0, ratio=80)],
            autoLock=True, lockMaterialBudget=10, values=[parsed_word(1)])
        self.assertIn('ratio_scale_unverified', result['blocked'])
        self.assertIsNone(result['goalSatisfied'])
        for key in ('matched', 'lockedMatched', 'remaining', 'satisfied'):
            self.assertIsNone(result['targetProgress'][0][key], key)
        self.assertEqual(result['lockPreview']['candidateSlots'], [])
        legacy = self.preview(provider='dream')
        self.assertTrue(legacy['goalSatisfied'])
        self.assertNotIn('ratio_scale_unverified', legacy['blocked'])

    def test_one_unknown_ratio_target_clears_other_targets_candidate_locks(self):
        result = self.preview(provider='dream', autoLock=True, lockMaterialBudget=10,
            targets=[target(count=2), target(attr=104, color=0, ratio=80)],
            values=[parsed_word(1), parsed_word(2, attr=105), parsed_word(3, attr=106)])
        self.assertIsNone(result['goalSatisfied'])
        self.assertIsNone(result['targetProgress'][1]['matched'])
        self.assertEqual(result['lockPreview']['candidateSlots'], [])

    def test_same_attribute_many_matches_only_selects_count_remaining_after_matching_locks(self):
        values = [parsed_word(5), parsed_word(2, locked=True), parsed_word(4),
                  parsed_word(1), parsed_word(3, attr=104, color=1)]
        result = self.preview(autoLock=True, lockMaterialBudget=50,
            targets=[target(count=2), target(attr=104, color=6)], values=values)
        self.assertFalse(result['goalSatisfied'])
        progress = result['targetProgress'][0]
        self.assertEqual((progress['matched'], progress['lockedMatched'], progress['required']), (4, 1, 2))
        self.assertEqual(result['lockPreview']['candidateSlots'], [1])

    def test_already_locked_matching_target_uses_no_further_lock_candidates(self):
        result = self.preview(autoLock=True, lockMaterialBudget=50,
            targets=[target(count=1), target(attr=104, color=6)],
            values=[parsed_word(1, locked=True), parsed_word(2), parsed_word(3, attr=104, color=1)])
        self.assertFalse(result['goalSatisfied'])
        self.assertEqual(result['targetProgress'][0]['lockedMatched'], 1)
        self.assertEqual(result['lockPreview']['candidateSlots'], [])

    def test_wrong_attribute_or_below_threshold_locks_are_preserved_but_not_counted_as_matches(self):
        result = self.preview(autoLock=True, lockMaterialBudget=20,
            targets=[target(count=2, color=6)], values=[parsed_word(1, attr=104, locked=True),
                parsed_word(2, color=5, locked=True), parsed_word(3), parsed_word(4, attr=105)])
        self.assertFalse(result['goalSatisfied'])
        self.assertEqual(result['equipment']['lockedCount'], 2)
        self.assertEqual(result['targetProgress'][0]['lockedMatched'], 0)
        self.assertEqual(result['lockPreview']['candidateSlots'], [3])
        self.assertTrue(result['preserveLocks'])

    def test_multiple_targets_all_satisfied_clear_otherwise_eligible_unlocked_candidates(self):
        result = self.preview(autoLock=True, lockMaterialBudget=10,
            targets=[target(count=1), target(attr=104, color=5)],
            values=[parsed_word(1), parsed_word(2, attr=104)])
        self.assertTrue(result['goalSatisfied'])
        self.assertEqual(result['lockPreview']['candidateSlots'], [])

    def test_auto_lock_off_never_suggests_slots_and_legacy_missing_option_is_equivalent(self):
        targets = [target(count=2), target(attr=104, color=6)]
        values = [parsed_word(1), parsed_word(2, attr=104, color=1), parsed_word(3, attr=105)]
        absent = self.preview(targets=targets, values=values)
        disabled = self.preview(targets=targets, values=values, autoLock=False, delayMs=1000)
        self.assertFalse(absent['goalSatisfied'])
        self.assertEqual(absent['lockPreview'], disabled['lockPreview'])
        self.assertEqual(disabled['lockPreview']['candidateSlots'], [])

    def test_missing_attributes_never_become_zero_ratio_or_lock_candidates(self):
        refining, items = summaries()
        refining['rows'][0]['quenches'][0]['allAttrNum'] = None
        result = preview_refine_policy({**policy(), 'targets': [target(color=0, ratio=80)],
            'autoLock': True, 'lockMaterialBudget': 10}, refining, items)
        self.assertIsNone(result['goalSatisfied'])
        self.assertIsNone(result['targetProgress'][0]['matched'])
        self.assertIn('current_attributes_unverified', result['blocked'])
        self.assertEqual(result['lockPreview']['candidateSlots'], [])

    def test_cross_account_or_provider_snapshots_remain_blocked_and_inputs_unchanged(self):
        for mutation in ('role', 'provider'):
            refining, items = summaries()
            setting = {**policy(), 'autoLock': True, 'delayMs': 1000,
                       'lockMaterialBudget': 20, 'targets': [target(color=0, ratio=80, count=3)]}
            if mutation == 'role':
                items['roleId'] = '999'
            else:
                items['provider'] = 'dream'
            before = deepcopy((setting, refining, items))
            result = preview_refine_policy(setting, refining, items, runtime_rules=runtime())
            with self.subTest(mutation=mutation):
                self.assertIn('snapshot_identity_mismatch', result['blocked'])
                self.assertIsNone(result['material']['observedBaseQuantity'])
                self.assertIsNone(result['material']['observedLockQuantity'])
                self.assertEqual((setting, refining, items), before)
                self.assertEqual(result['actions'], [])
                self.assertFalse(result['executable'])

    def test_every_new_option_combination_is_readonly_even_with_current_configured_costs(self):
        refining, items = summaries()
        for auto_lock in (False, True):
            for delay in (0, 10000):
                setting = {**policy(), 'autoLock': auto_lock, 'delayMs': delay,
                    'lockMaterialBudget': 0, 'targets': [target(color=0, ratio=100, count=2)]}
                result = preview_refine_policy(setting, refining, items, runtime_rules=runtime())
                self.assertEqual(result['actions'], [])
                self.assertFalse(result['executable'])
                self.assertTrue(result['previewOnly'])
                self.assertTrue(result['lockPreview']['readOnly'])
                self.assertIsNone(result['material']['estimatedAttempts'])
                self.assertIn('automatic_refining_not_connected', result['blocked'])
                json.dumps(result, allow_nan=False)


if __name__ == '__main__':
    unittest.main(verbosity=2)
