"""Display catalog boundaries; these tests do not execute game tasks."""
import copy
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from feature_catalog import (feature_catalog, parse_reference_features,
                             REFERENCE_UI_FEATURES, PROVIDER_NAMES, STATUS_LABELS)


class FeatureCatalogTest(unittest.TestCase):
    def test_catalog_is_serializable_complete_and_has_unique_ids(self):
        rows = feature_catalog()
        self.assertEqual(json.loads(json.dumps(rows, ensure_ascii=False)), rows)
        self.assertEqual(len(rows), len({row['id'] for row in rows}))
        self.assertEqual({row['group'] for row in rows}, {'daily', 'assets', 'salt', 'peach', 'flag'})
        required = {'id', 'name', 'group', 'providers', 'status', 'description'}
        for row in rows:
            with self.subTest(feature=row['id']):
                self.assertTrue(required <= row.keys())
                self.assertTrue(row['description'])
                self.assertTrue(row['providers'])
                self.assertEqual(set(row['provider_status']), set(row['providers']))
                self.assertTrue(set(row['providers']) <= PROVIDER_NAMES.keys())
                self.assertIn(row['status'], STATUS_LABELS)
                self.assertTrue(set(row['provider_status'].values()) <= STATUS_LABELS.keys())
                self.assertTrue(row['evidence'])
                self.assertNotIn('command', row)
                self.assertNotIn('action', row)

    def test_all_recognized_reference_labels_are_accounted_for_without_adding_mail_or_flag(self):
        mapped = parse_reference_features({'confirmed_ui_features': REFERENCE_UI_FEATURES})
        catalog = {row['id']: row for row in feature_catalog()}
        self.assertTrue(set(mapped) <= catalog.keys())
        for group, labels in REFERENCE_UI_FEATURES.items():
            for label in labels:
                with self.subTest(group=group, label=label):
                    self.assertTrue(any({'group': group, 'label': label} in refs for refs in mapped.values()))
        self.assertNotIn('daily_mail', mapped)
        self.assertNotIn('flag_auto', mapped)
        self.assertEqual(catalog['daily_mail']['reference_source'], 'existing_implementation')
        self.assertEqual(catalog['flag_auto']['reference_source'], 'user_request')

    def test_reference_parser_never_promotes_unknown_ui_options(self):
        audit = {'confirmed_ui_features': {
            'daily': [' idle reward ', 'ARena', 'one-click win every activity'],
            'accounts': ['multiple game accounts'], 'flag': ['capture all flags']}}
        before = copy.deepcopy(audit)
        mapped = parse_reference_features(audit)
        self.assertEqual(set(mapped), {'daily_hangup', 'daily_arena'})
        self.assertEqual(audit, before)
        rows = {row['id']: row for row in feature_catalog(reference_audit=audit)}
        self.assertEqual(rows['daily_arena']['status'], 'partial')
        self.assertEqual(rows['flag_auto']['status'], 'planned')
        self.assertEqual(rows['salt_follow']['reference'], [])

    def test_invalid_reference_and_runtime_shapes_fail_explicitly(self):
        for value in (None, [], 'text', {'confirmed_ui_features': []},
                      {'confirmed_ui_features': {'daily': 'arena'}},
                      {'confirmed_ui_features': {'salt_field': [None]}}):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    parse_reference_features(value)
        for value in ([], 'all enabled', {'providers': []}):
            with self.assertRaises(ValueError):
                feature_catalog(value)

    def test_partial_live_results_and_salt_new_rule_limits_remain_visible(self):
        rows = {row['id']: row for row in feature_catalog()}
        self.assertEqual(rows['daily_hangup']['status'], 'live')
        self.assertEqual(rows['daily_mail']['provider_status'],
                         {'cs': 'live', 'wushuang': 'live', 'dream': 'partial'})
        self.assertEqual(rows['daily_club_signin']['provider_status'],
                         {'cs': 'partial', 'wushuang': 'partial', 'dream': 'live'})
        self.assertIn('2300190', rows['daily_club_signin']['description'])
        self.assertEqual(rows['salt_follow']['status'], 'partial')
        self.assertEqual(rows['salt_follow']['providers'], ['cs','dream','dianfeng'])
        self.assertIn('仅离线验证', rows['salt_follow']['description'])
        self.assertEqual(rows['daily_welfare']['status'], 'partial')
        self.assertIn('梦想使用独立当前配表', rows['daily_welfare']['description'])
        self.assertEqual(rows['daily_welfare']['available_providers'], ['cs','wushuang','dream'])
        self.assertEqual(rows['salt_end_stop']['status'], 'partial')
        self.assertEqual(rows['salt_end_stop']['provider_status']['cs'], 'live')

    def test_activity_read_only_components_are_not_executable_strategies(self):
        rows = {row['id']: row for row in feature_catalog()}
        for feature_id in ('peach_state', 'flag_state'):
            self.assertEqual(rows[feature_id]['status'], 'read_only')
            self.assertEqual(rows[feature_id]['providers'], ['cs'])
            self.assertFalse(rows[feature_id]['available'])
        for feature_id in ('peach_low_power', 'peach_high_power', 'peach_timed_entry',
                           'peach_reconnect', 'flag_auto', 'salt_priority3', 'salt_autonomous',
                            'salt_random_follow', 'salt_timed_entry',
                           'salt_revive_limit', 'daily_activity_rewards',
                           'daily_tower', 'game_role_creation'):
            self.assertEqual(rows[feature_id]['status'], 'planned')
            self.assertFalse(rows[feature_id]['available'])
            self.assertEqual(rows[feature_id]['available_providers'], [])
        self.assertEqual(rows['daily_mainline']['status'], 'partial')
        self.assertEqual(rows['assets_cultivation']['status'], 'partial')
        self.assertEqual(rows['game_account_registration']['status'], 'partial')

    def test_arena_execution_is_provider_scoped_and_describes_history_selection(self):
        row = next(row for row in feature_catalog() if row['id'] == 'daily_arena')
        self.assertEqual(row['provider_status'], {'cs': 'partial', 'wushuang': 'partial'})
        self.assertEqual(row['available_providers'], ['cs', 'wushuang'])
        self.assertIn('历史最近交手获胜', row['description'])
        self.assertIn('无战绩时切磋10场至少6胜', row['description'])
        disabled = next(row for row in feature_catalog({'providers': {}}) if row['id'] == 'daily_arena')
        self.assertFalse(disabled['available'])

    def test_task_switches_only_restrict_availability_and_cannot_invent_live_evidence(self):
        disabled = {'providers': {provider: {'daily': False, 'salt': False} for provider in PROVIDER_NAMES}}
        before = copy.deepcopy(disabled)
        off = feature_catalog(disabled)
        self.assertEqual(disabled, before)
        self.assertFalse(any(row['available'] for row in off))
        all_enabled = {'providers': {provider: {'daily': True, 'salt': True,
                                               'peach': True, 'flag': True} for provider in PROVIDER_NAMES}}
        on = {row['id']: row for row in feature_catalog(all_enabled)}
        self.assertEqual(on['daily_hangup']['available_providers'], ['cs', 'wushuang', 'dream'])
        self.assertEqual(on['salt_follow']['available_providers'], ['cs','dream','dianfeng'])
        for row in on.values():
            if row['status'] in ('planned', 'read_only'):
                self.assertFalse(row['available'])
        baseline = {row['id']: row['status'] for row in feature_catalog()}
        self.assertEqual({row['id']: row['status'] for row in off}, baseline)
        self.assertEqual({key: row['status'] for key, row in on.items()}, baseline)

    def test_only_explicit_boolean_provider_flags_enable_current_task_scope(self):
        rows = {row['id']: row for row in feature_catalog({'providers': {
            'cs': {'daily': True, 'salt': 1}, 'wushuang': {'daily': 'true'},
            'dream': {'daily': 1}, 'other': {'daily': True}}})}
        self.assertEqual(rows['daily_hangup']['available_providers'], ['cs'])
        self.assertFalse(rows['salt_follow']['available'])
        self.assertFalse(any(row['available'] for row in feature_catalog({})))

    def test_caller_changes_do_not_leak_into_later_catalogs(self):
        first = next(row for row in feature_catalog() if row['id']=='daily_hangup')
        first['providers'].clear()
        first['provider_status']['cs'] = 'planned'
        first['evidence'].append('invented')
        first['reference'].clear()
        second = next(row for row in feature_catalog() if row['id']=='daily_hangup')
        self.assertEqual(second['providers'], ['cs', 'wushuang', 'dream'])
        self.assertEqual(second['provider_status']['cs'], 'live')
        self.assertNotIn('invented', second['evidence'])
        self.assertTrue(second['reference'])

    def test_saved_web_audit_matches_reference_constants_when_source_is_present(self):
        audit_path = Path(__file__).resolve().parents[2] / 'xianyu_local_probe' / 'web_script_audit.json'
        if not audit_path.exists():
            self.skipTest('The paid web UI audit is not a deployment dependency')
        audit = json.loads(audit_path.read_text(encoding='utf8'))
        # The historical audit predates the separate assets UI review. Compare
        # only the feature groups that this source actually inspected.
        covered = {group: labels for group, labels in REFERENCE_UI_FEATURES.items()
                   if group in audit['confirmed_ui_features']}
        self.assertEqual(parse_reference_features(audit),
                         parse_reference_features({'confirmed_ui_features': covered}))
        self.assertFalse(audit['batch_tasks_triggered'])
        self.assertFalse(audit['frontend_backend_boundary']['execution_logic_visible'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
