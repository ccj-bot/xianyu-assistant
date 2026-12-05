"""Task registration invariants; no Runner, connection or database is opened."""
from dataclasses import FrozenInstanceError
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from task_catalog import (CONCURRENCY_LIMITS, PROVIDER_NAMES, TaskSpec,
                          lookup_task, task_capabilities)


EXPECTED = (
    'dream_research','dream_support','dream_legacy_gifts','dream_native_mainline',
    'growth_read', 'growth_run',
    'probe', 'daily', 'daily_rewards_read', 'daily_rewards', 'daily_workflow', 'assets_read',
    'battle_read', 'arena_run', 'bootstrap_read', 'bootstrap_cycle', 'bootstrap_prepare', 'mainline_read', 'mainline_run',
    'cultivation_read', 'cultivation_claim', 'cultivation_draw',
    'items_read', 'items_use', 'weekly_read', 'weekly_run', 'weekly_fill',
    'round_rewards_read', 'round_rewards_claim', 'redeem_codes',
    'salt_probe', 'salt_follow',
)


class TaskCatalogTest(unittest.TestCase):
    def test_only_current_runner_task_entry_points_are_registered(self):
        rows = task_capabilities()
        self.assertEqual(tuple(row['action'] for row in rows), EXPECTED)
        self.assertEqual(len(rows), len({row['action'] for row in rows}))
        for action in EXPECTED:
            spec = lookup_task(action)
            self.assertIsInstance(spec, TaskSpec)
            self.assertEqual(spec.action, action)
            self.assertTrue(spec.title)
            self.assertTrue(spec.description)

    def test_pending_and_display_only_features_never_become_task_commands(self):
        for action in ('tower', 'arena', 'daily_tower', 'daily_arena', 'peach', 'flag',
                       'peach_state', 'flag_auto', 'salt_random_follow', 'salt_reconnect',
                       'task_claimdailyreward', 'war_startmarch', 'salt_anything'):
            with self.subTest(action=action), self.assertRaisesRegex(ValueError, '此任务尚未开放'):
                lookup_task(action)

    def test_malformed_actions_are_not_normalized_or_inferred(self):
        for action in (None, [], {}, True, 1, '', 'PROBE', ' probe', 'daily ', 'salt_'):
            with self.subTest(action=action), self.assertRaises(ValueError):
                lookup_task(action)

    def test_provider_filter_preserves_dream_draw_and_cs_salt_boundaries(self):
        self.assertEqual(tuple(PROVIDER_NAMES), ('cs', 'wushuang', 'dream', 'dianfeng'))
        self.assertEqual([row['action'] for row in task_capabilities('cs')],
                         [action for action in EXPECTED if not action.startswith('dream_') and action not in ('cultivation_draw', 'bootstrap_read', 'bootstrap_prepare', 'bootstrap_cycle')])
        self.assertEqual([row['action'] for row in task_capabilities('dianfeng')], ['growth_read','growth_run','probe','daily','daily_rewards_read','daily_rewards','daily_workflow','assets_read','items_read','items_use','weekly_read','weekly_run','weekly_fill','round_rewards_read','round_rewards_claim','redeem_codes','salt_probe','salt_follow'])
        for provider in ('wushuang', 'dream'):
            with self.subTest(provider=provider):
                expected = ['probe', 'daily', 'daily_rewards_read', 'daily_rewards','daily_workflow','assets_read','battle_read','arena_run','mainline_read','mainline_run','cultivation_read','cultivation_claim','items_read','items_use','weekly_read','weekly_run','weekly_fill','round_rewards_read','round_rewards_claim','redeem_codes']
                if provider == 'wushuang':expected[:0]=['growth_read','growth_run']
                if provider == 'dream':
                    expected[:0]=['dream_research','dream_support','dream_legacy_gifts','dream_native_mainline']
                    expected.remove('battle_read')
                    expected.remove('arena_run')
                    expected[expected.index('mainline_read'):expected.index('mainline_read')] = ['bootstrap_read','bootstrap_cycle','bootstrap_prepare']
                    expected.insert(expected.index('cultivation_claim') + 1, 'cultivation_draw')
                    expected.extend(('salt_probe','salt_follow'))
                self.assertEqual([row['action'] for row in task_capabilities(provider)], expected)
                self.assertTrue(all(provider in row['providers']
                                    for row in task_capabilities(provider)))
        for provider in ('other', '', '创世', [], {}, 1, False):
            with self.subTest(provider=provider), self.assertRaisesRegex(ValueError, '不支持的游戏端'):
                task_capabilities(provider)

    def test_normal_tasks_share_three_slots_and_salt_tasks_share_thirty_two(self):
        self.assertEqual(dict(CONCURRENCY_LIMITS), {'normal': 3, 'salt': 32,'cultivation':6,'native':1})
        for action in EXPECTED:
            spec = lookup_task(action)
            group = 'salt' if action.startswith('salt_') else 'native' if action=='dream_native_mainline' else 'cultivation' if action in ('cultivation_draw','dream_legacy_gifts') else 'normal'
            with self.subTest(action=action):
                self.assertEqual(spec.concurrency_group, group)
                self.assertEqual(spec.concurrency, CONCURRENCY_LIMITS[group])
                self.assertEqual(spec.max_accounts, 32 if action == 'salt_follow' else 1 if action == 'growth_run' else 200)

    def test_client_kinds_and_verification_requirements_match_current_dispatch(self):
        kinds = {'growth_read':'growth','growth_run':'growth','probe': 'normal', 'daily': 'daily', 'daily_rewards_read':'rewards', 'daily_rewards': 'rewards','daily_workflow':'normal','assets_read':'assets','battle_read':'battle','arena_run':'arena','bootstrap_read':'bootstrap','bootstrap_prepare':'bootstrap','mainline_read':'mainline','mainline_run':'mainline','cultivation_read':'cultivation','cultivation_claim':'cultivation','cultivation_draw':'legacy_draw',
                 'items_read':'items','items_use':'items','weekly_read':'weekly','weekly_run':'weekly','weekly_fill':'weekly','round_rewards_read':'round_rewards','round_rewards_claim':'round_rewards','redeem_codes':'redeem','salt_probe': 'salt', 'salt_follow': 'salt'}
        for action, kind in kinds.items():
            with self.subTest(action=action):
                self.assertEqual(lookup_task(action).client_kind, kind)
                self.assertIs(lookup_task(action).requires_verified, action not in ('probe','salt_probe'))

    def test_cultivation_draw_uses_dedicated_dream_only_task_contract(self):
        spec = lookup_task('cultivation_draw')
        self.assertEqual(spec.providers, ('dream',))
        self.assertEqual(spec.client_kind, 'legacy_draw')
        self.assertEqual(spec.concurrency_group, 'cultivation')
        self.assertTrue(spec.requires_verified)
        self.assertIn('10级丹炉', spec.description)
        self.assertIn('未锁定未装备', spec.description)
        for provider in ('cs', 'wushuang', 'dianfeng'):
            with self.subTest(provider=provider):
                self.assertNotIn('cultivation_draw',
                                 [row['action'] for row in task_capabilities(provider)])

    def test_lookup_and_shared_metadata_are_immutable(self):
        spec = lookup_task('probe')
        self.assertIsInstance(spec.providers, tuple)
        with self.assertRaises(FrozenInstanceError):
            spec.concurrency = 999
        with self.assertRaises(TypeError):
            CONCURRENCY_LIMITS['normal'] = 999
        with self.assertRaises(TypeError):
            PROVIDER_NAMES['other'] = '未知端'

    def test_capabilities_are_json_compatible_and_caller_edits_do_not_leak(self):
        first = task_capabilities()
        self.assertEqual(json.loads(json.dumps(first, ensure_ascii=False)), first)
        first[0]['providers'].clear()
        first[0]['concurrency'] = 999
        first[0]['action'] = 'arena'
        first.clear()
        second = task_capabilities()
        self.assertEqual(tuple(row['action'] for row in second), EXPECTED)
        self.assertEqual(second[0]['providers'], ['dream'])
        self.assertEqual(second[0]['concurrency'], 3)
        for row in second:
            self.assertTrue({'action', 'title', 'providers', 'concurrency', 'client_kind',
                             'concurrency_group', 'max_accounts', 'requires_verified',
                             'description'} <= row.keys())
            self.assertNotIn('command', row)
            self.assertNotIn('credentials', row)
            self.assertNotIn('live_verified', row)

    def test_rewards_description_preserves_missing_config_limit(self):
        spec = lookup_task('daily_rewards')
        self.assertIn('缺少当前配表', spec.description)
        self.assertIn('明确待领的签到', spec.description)
        self.assertIn('当前配置', spec.description)
        self.assertNotIn('完整福利已通', spec.description)


if __name__ == '__main__':
    unittest.main()
