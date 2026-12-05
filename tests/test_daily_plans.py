"""Offline contracts: provider isolation and non-overlapping reward claims."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from daily_plans import (
    SUPPORTED_DAILY_PROVIDERS, WUSHUANG_ATTACHMENT_CATEGORIES,
    WushuangMailCategory, daily_plan,
)


class DailyPlanTest(unittest.TestCase):
    def test_cs_keeps_the_existing_three_empty_parameter_calls(self):
        self.assertEqual(daily_plan('cs'), [
            ('mail_claimallattachment', '邮件附件', {}),
            ('system_claimhangupreward', '挂机奖励', {}),
            ('legion_signin', '俱乐部签到', {}),
        ])

    def test_wushuang_claims_each_supported_attachment_category_once(self):
        plan = daily_plan('wushuang')
        claims = [params for command, _, params in plan
                  if command == 'mail_claimallattachment']
        self.assertEqual(claims, [{'category': 0}, {'category': 4}])
        categories = [params['category'] for params in claims]
        self.assertEqual(len(categories), len(set(categories)))
        self.assertTrue(all(type(category) is int for category in categories))
        self.assertEqual(categories, list(map(int, WUSHUANG_ATTACHMENT_CATEGORIES)))
        self.assertFalse(set(categories) & {1, 2, 3, 5})
        self.assertEqual([(cmd, params) for cmd, _, params in plan[2:]], [
            ('system_claimhangupreward', {}), ('legion_signin', {}),
        ])

    def test_full_enum_is_documented_without_enabling_every_category(self):
        self.assertEqual({member.name: member.value for member in WushuangMailCategory}, {
            'SYSTEM': 0, 'REPORT_LORD': 1, 'REPORT_BOTTLE': 2,
            'LEGION': 3, 'DAILY': 4, 'PUBLIC_NOTICE': 5,
        })

    def test_plans_do_not_share_caller_mutations_or_parameter_dicts(self):
        for provider in SUPPORTED_DAILY_PROVIDERS:
            with self.subTest(provider=provider):
                first = daily_plan(provider)
                expected = daily_plan(provider)
                self.assertEqual(len({id(step[2]) for step in first}), len(first))
                for _, _, params in first:
                    params['caller_mutation'] = 99
                first.clear()
                self.assertEqual(daily_plan(provider), expected)
        daily_plan('cs')[0][2]['category'] = 99
        self.assertEqual(daily_plan('wushuang')[0][2], {'category': 0})

    def test_dream_has_the_separately_verified_four_claim_shapes(self):
        self.assertEqual([(cmd, params) for cmd, _, params in daily_plan('dream')], [
            ('mail_claimallattachment', {'category': 0}),
            ('mail_claimallattachment', {'category': 4}),
            ('system_claimhangupreward', {}), ('legion_signin', {}),
        ])

    def test_unknown_provider_does_not_fall_back_to_cs(self):
        self.assertEqual(SUPPORTED_DAILY_PROVIDERS, {'cs', 'wushuang', 'dream', 'dianfeng'})
        for provider in ('unknown', '', None, 'CS', ' wushuang '):
            with self.subTest(provider=provider), self.assertRaises(ValueError):
                daily_plan(provider)


if __name__ == '__main__':
    unittest.main()
