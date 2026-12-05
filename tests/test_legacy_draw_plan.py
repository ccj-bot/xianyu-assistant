"""Offline next-step contracts: budgets, completion reads and UID ownership."""
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from legacy_draw_plan import LegacyDrawOptions, LegacyDrawProgress, plan_legacy_draw


NOW = 1792900000000
ITEM = 99123  # Verify the planner reads the caller's config, not cached 37007.


def config():
    return {
        'LegacyConstant': {
            'createLegacyConsume': {'type': 3, 'itemId': ITEM, 'value': 200},
            'createLegacyExp': 100, 'exchangeExpRate': [10, 8], 'speedUpConsume': 10,
            'bagMax': 500, 'bagExtra': 2000, 'bagMaxLevelNeed': 10,
        },
        'LegacyCreateLevelConf': {
            str(level): {'levelId': level, 'levelUpConsume': 1000 if level < 10 else 0,
                         'createLegacyColor': [1, 7] if level == 10 else [1],
                         'createLegacyWeight': [9999, 1] if level == 10 else [10000]}
            for level in range(1, 11)
        },
        'LegacyConf': {'1': {'legacyId': 1, 'color': 1},
                       '401': {'legacyId': 401, 'color': 5},
                       '601': {'legacyId': 601, 'color': 7}},
    }


def snapshot(level=1, *, exp=0, end=0):
    return {'provider': 'dream', 'roleId': 42, 'serverId': 7,
            'serverTimeMs': NOW, 'moduleUnlocked': True, 'seasonActive': True,
            'activeScheduleId': 11, 'exchangeExpUnlocked': False,
            'roleLegacy': {'scheduleId': 11, 'createLevelId': level, 'exp': exp,
                           'createLevelEndTime': end, 'legacyStorage': {}, 'usedUId': ''}}


def materials(dust=100_000, diamond=100):
    return {'provider': 'dream', 'roleId': '42', 'serverId': '7',
            'diamond': diamond, 'items': {str(ITEM): dust}}


def instance(uid, *, legacy_id=1, **changes):
    return {'uId': uid, 'legacyId': legacy_id, 'isLocked': False,
            'max': False, 'scheduleId': 11, **changes}


class LegacyDrawPlanTests(unittest.TestCase):
    def test_rare_only_cleans_old_red_gold_and_max_before_final_stop(self):
        cfg=config();cfg['LegacyConf']['501']={'legacyId':501,'color':6}
        state=snapshot(10)
        state['roleLegacy']['legacyStorage']={
            'red':instance('red',legacy_id=401),
            'gold':instance('gold',legacy_id=501,max=True),
            'rare':instance('rare',legacy_id=601),
            'locked':instance('locked',isLocked=True),
            'used':instance('used'),
        }
        state['roleLegacy']['usedUId']='used'
        progress=LegacyDrawProgress('dream','42',7,11,tuple(state['roleLegacy']['legacyStorage']),target_draws=100,best_quality=7)
        options=LegacyDrawOptions(draw_count=100,keep_only_rare=True)
        result=plan_legacy_draw(cfg,state,materials(dust=0),options=options,progress=progress)
        self.assertEqual(set(result['action']['params']['uIds']),{'red','gold'})
        for uid in result['action']['params']['uIds']:del state['roleLegacy']['legacyStorage'][uid]
        result=plan_legacy_draw(cfg,state,materials(dust=0),options=options,progress=progress)
        self.assertEqual(result['reason'],'target_quality_observed')

    def test_rare_only_preparation_reserves_one_batch_not_entire_large_limit(self):
        options=LegacyDrawOptions(draw_count=100000,keep_only_rare=True,max_preparation_draws=100)
        result=plan_legacy_draw(config(),snapshot(),materials(dust=5000),options=options,
            progress=LegacyDrawProgress('dream','42',7,11,()))
        self.assertEqual(result['action']['command'],'legacy_create')
        self.assertEqual(result['reservedDust'],2000)

    def setUp(self):
        self.cfg = config()
        self.state = snapshot()
        self.balances = materials()
        self.options = LegacyDrawOptions(draw_count=11, max_preparation_draws=100)
        self.progress = LegacyDrawProgress('dream', '42', 7, 11, ())

    def plan(self, **changes):
        values = dict(config=self.cfg, snapshot=self.state, materials=self.balances,
                      options=self.options, progress=self.progress)
        values.update(changes)
        return plan_legacy_draw(**values)

    def test_no_exchange_qualification_uses_preparation_draw_budget(self):
        options = replace(self.options, allow_exchange_exp=True, max_exchange_dust=10_000)
        for qualification in (False, None):
            self.state['exchangeExpUnlocked'] = qualification
            result = self.plan(options=options)
            self.assertEqual(result['action'], {'command': 'legacy_create', 'params': {'num': 10}})
            self.assertEqual(result['phase'], 'preparation')
            self.assertEqual(result['costs'][0], {'resource': 'item', 'itemId': ITEM, 'quantity': 2000})

    def test_exchange_uses_dust_count_and_reserves_target_draw_materials(self):
        self.state['exchangeExpUnlocked'] = True
        self.state['roleLegacy']['exp'] = 995
        options = replace(self.options, allow_exchange_exp=True, max_exchange_dust=100)
        result = self.plan(options=options, materials=materials(dust=2210))
        self.assertEqual(result['action'], {'command': 'legacy_exchangeexp', 'params': {'itemCnt': 10}})
        self.assertEqual(result['quotedExperience'], 8)
        self.assertEqual(result['reservedDust'], 2200)
        self.assertEqual(self.plan(options=options, materials=materials(dust=2200))['status'], 'stopped')

    def test_exchange_total_budget_cannot_reset_between_steps(self):
        self.state['exchangeExpUnlocked'] = True
        options = replace(self.options, allow_exchange_exp=True, max_exchange_dust=100)
        progress = replace(self.progress, exchange_dust_spent=90)
        result = self.plan(options=options, progress=progress)
        self.assertEqual(result['action']['params'], {'itemCnt': 10})
        progress = replace(progress, exchange_dust_spent=100)
        self.assertEqual(self.plan(options=options, progress=progress)['action']['command'], 'legacy_create')

    def test_preparation_cannot_spend_final_draw_reserve(self):
        result = self.plan(materials=materials(dust=2400))
        self.assertEqual(result['action']['params'], {'num': 1})
        self.assertEqual(result['reservedDust'], 2200)
        result = self.plan(materials=materials(dust=2200))
        self.assertEqual(result['reason'], 'preparation_material_reserve')

    def test_preparation_stops_at_experience_gap_and_own_budget(self):
        self.state['roleLegacy']['exp'] = 950
        self.assertEqual(self.plan()['action']['params'], {'num': 1})
        self.assertEqual(self.plan(progress=replace(self.progress, preparation_draws=100))['reason'],
                         'preparation_draw_budget_exhausted')

    def test_threshold_reached_proposes_only_upgrade_not_more_draws(self):
        self.state['roleLegacy']['exp'] = 1000
        result = self.plan()
        self.assertEqual(result['action'], {'command': 'legacy_upgradecreatelevel', 'params': {}})
        self.assertEqual(result['costs'], [])  # Exp is a threshold; deduction is a server receipt.
        self.assertEqual(result['requiredExperience'], 1000)

    def test_countdown_waits_unless_quote_fits_remaining_total_budget(self):
        self.state['roleLegacy']['createLevelEndTime'] = NOW + 60_001
        result = self.plan()
        self.assertEqual(result['status'], 'wait')
        self.assertEqual(result['speedupDiamond'], 20)
        options = replace(self.options, max_diamond_speedup=20)
        result = self.plan(options=options)
        self.assertEqual(result['action'], {'command': 'legacy_speedcreatelevel', 'params': {'diamond': 20}})
        self.assertEqual(self.plan(options=options, progress=replace(self.progress, diamond_speedup_spent=10))['status'], 'wait')
        self.assertEqual(self.plan(options=options, materials=materials(diamond=19))['status'], 'wait')

    def test_free_completion_refreshes_instead_of_zero_cost_speedup(self):
        self.state = snapshot(9, end=NOW - 1)
        result = self.plan(progress=replace(self.progress, pending_upgrade_from_level=9))
        self.assertEqual(result['action'], {'command': 'legacy_getinfo', 'params': {}})
        self.assertEqual(result['costs'], [])

    def test_nine_upgrading_to_ten_never_draws_at_ten_weights(self):
        self.state = snapshot(9, end=NOW + 1)
        result = self.plan(progress=replace(self.progress, pending_upgrade_from_level=9))
        self.assertEqual(result['status'], 'wait')
        self.state = snapshot(10)
        result = self.plan(progress=replace(self.progress, pending_upgrade_from_level=9))
        self.assertEqual(result['phase'], 'draw')
        self.assertEqual(result['actualLevel'], 10)

    def test_target_batches_are_only_ten_or_one_and_count_receipts(self):
        self.state = snapshot(10)
        result = self.plan()
        self.assertEqual(result['action']['params'], {'num': 10})
        progress = replace(self.progress, target_draws=10)
        self.assertEqual(self.plan(progress=progress)['action']['params'], {'num': 1})
        self.assertEqual(self.plan(progress=replace(progress, target_draws=11))['status'], 'complete')
        self.assertEqual(self.plan(options=replace(self.options, draw_count=7))['action']['params'], {'num': 1})

    def test_observed_quality_stops_without_proposing_purchase_or_clear(self):
        self.state = snapshot(10)
        result = self.plan(progress=replace(self.progress, best_quality=7))
        self.assertEqual(result['reason'], 'target_quality_observed')
        self.assertNotIn('action', result)

    def test_actual_ten_capacity_is_2000_not_500_plus_2000(self):
        self.state = snapshot(10)
        self.state['roleLegacy']['legacyStorage'] = {str(i): {} for i in range(2000)}
        self.assertEqual(self.plan()['reason'], 'bag_full_no_safe_cleanup')
        del self.state['roleLegacy']['legacyStorage']['0']
        self.assertEqual(self.plan()['action']['params'], {'num': 1})

    def test_cleanup_preserves_baseline_even_for_same_legacy_id(self):
        self.cfg['LegacyConstant']['bagMax'] = 2
        self.state['roleLegacy']['legacyStorage'] = {
            'old': instance('old'), 'new': instance('new')}
        progress = replace(self.progress, initial_uids=('old',), created_uids=('new',))
        self.assertEqual(self.plan(progress=progress)['reason'], 'bag_full_no_safe_cleanup')
        options = replace(self.options, allow_resolve_own_new_low_quality=True)
        result = self.plan(progress=progress, options=options)
        self.assertEqual(result['action'], {'command': 'legacy_resolve', 'params': {'uIds': ['new']}})

    def test_cleanup_rejects_locked_equipped_max_unknown_and_other_season(self):
        self.cfg['LegacyConstant']['bagMax'] = 1
        progress = replace(self.progress, created_uids=('new',))
        options = replace(self.options, allow_resolve_own_new_low_quality=True)
        cases = [instance('new', isLocked=True), instance('new', max=True),
                 instance('new', scheduleId=12), instance('new', legacy_id=401),
                 instance('new', legacy_id=601), instance('new', fS=1)]
        unknown = instance('new')
        del unknown['isLocked']
        cases.append(unknown)
        for row in cases:
            with self.subTest(row=row):
                self.state['roleLegacy']['legacyStorage'] = {'new': row}
                self.assertEqual(self.plan(progress=progress, options=options)['reason'], 'bag_full_no_safe_cleanup')
        self.state['roleLegacy']['legacyStorage'] = {'new': instance('new')}
        self.state['roleLegacy']['usedUId'] = 'new'
        self.assertEqual(self.plan(progress=progress, options=options)['reason'], 'bag_full_no_safe_cleanup')

    def test_unknown_receipt_identity_or_season_never_produces_write(self):
        self.assertEqual(self.plan(progress=replace(self.progress, receipt_unknown=True))['reason'], 'previous_receipt_unknown')
        for obj, key, value in [(self.balances, 'roleId', 99),
                                (self.balances, 'provider', 'cs'),
                                (self.state, 'activeScheduleId', 12),
                                (self.state, 'seasonActive', None),
                                (self.state, 'moduleUnlocked', False)]:
            old = obj[key]
            obj[key] = value
            self.assertEqual(self.plan()['status'], 'stopped')
            obj[key] = old

    def test_unknown_material_and_invalid_numeric_inputs_fail_closed(self):
        self.balances['items'] = {}
        self.assertEqual(self.plan()['reason'], 'material_balance_unknown')
        self.balances = materials()
        for field, value in [('serverTimeMs', NOW // 1000), ('serverTimeMs', True)]:
            self.state[field] = value
            self.assertEqual(self.plan()['status'], 'stopped')
        self.state = snapshot()
        self.state['roleLegacy']['createLevelEndTime'] = NOW // 1000
        self.assertEqual(self.plan()['reason'], 'clock_unit_unknown')
        self.state = snapshot()
        self.assertEqual(self.plan(options=replace(self.options, draw_count=True))['status'], 'stopped')
        self.assertEqual(self.plan(options=replace(self.options, max_resolve_quality=7))['status'], 'stopped')
        self.assertEqual(self.plan(progress=replace(self.progress, initial_uids=('x',), created_uids=('x',)))['status'], 'stopped')

    def test_unavailable_quality_is_not_selected_or_faked(self):
        options = replace(self.options, target_level=9)
        self.assertEqual(self.plan(options=options)['reason'], 'target_quality_unavailable')

    def test_nested_identity_and_boolean_config_ids_are_not_coerced(self):
        self.state['roleLegacy']['roleId'] = 99
        self.assertEqual(self.plan()['reason'], 'identity_mismatch')
        del self.state['roleLegacy']['roleId']
        self.cfg['LegacyCreateLevelConf']['1']['levelId'] = True
        self.assertEqual(self.plan()['reason'], 'config_row_unknown')

    def test_does_not_mutate_any_input(self):
        before = deepcopy((self.cfg, self.state, self.balances))
        self.plan()
        self.assertEqual((self.cfg, self.state, self.balances), before)


if __name__ == '__main__':
    unittest.main()
