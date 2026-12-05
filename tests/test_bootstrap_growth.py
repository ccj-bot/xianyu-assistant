"""Inventory-growth contracts, using synthetic full roles and public journals.

No credentials, networking, game connection, Runner or database is used.
"""
from copy import deepcopy
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bootstrap_client import TANKS
from bootstrap_config import packaged_bootstrap_config
from bootstrap_growth import (GrowthStateError, TARGET_POWER, growth_stop_reason,
                              next_growth_step, verify_growth_step)


def full_role():
    return {'roleId': '1001', 'serverId': 20, 'power': 1, 'gold': 0, 'diamond': 3,
            'lord': {'level': 1, 'order': 0}, 'items': {}, 'heroes': {},
            'lordWeapon': {}, 'lordWeaponId': 0, 'battleTeam': {}}


def add_tank(role, hero=111, *, level=1, order=0, star=30, part_level=1):
    role['heroes'][str(hero)] = {'level': level, 'order': order, 'star': star,
        'equipment': {str(i): {'level': part_level} for i in range(1, 5)}}
    role['battleTeam'][str(TANKS.index(hero))] = {'heroId': hero}


def stock(role, item, count):
    role['items'][str(item)] = {'quantity': count}


def apply_known_step(role, step):
    after = deepcopy(role)
    after['gold'] -= step['cost']['gold']
    for item, count in step['cost']['items'].items():
        after['items'][item]['quantity'] -= count
    for update in step['updates']:
        node = after
        path = update['path']
        # Projection scalar leaves are dicts on the native full role.
        if path[0] == 'battleTeam':
            node['battleTeam'][path[1]] = {'heroId': update['value']}
            continue
        if 'passiveSkill' in path:
            path = path + ['level']
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = update['value']
    return after


class GrowthContractsTest(unittest.TestCase):
    def test_native_negative_coin_balance_can_plan_resource_recovery(self):
        role=full_role();role['gold']=-1935
        step=next_growth_step(role,packaged_bootstrap_config())
        self.assertTrue(step is None or step['cost']['gold']==0)
        self.assertIn('金币',growth_stop_reason(role,packaged_bootstrap_config()))
    def setUp(self):
        self.config = packaged_bootstrap_config()

    def assert_transition(self, role, command):
        step = next_growth_step(role, self.config)
        self.assertEqual(command, step['command'])
        after = apply_known_step(role, step)
        self.assertTrue(verify_growth_step(step, role, after, {'role': after}, self.config))
        return step, after

    def test_threshold_stops_before_reading_any_other_field(self):
        for power in (TARGET_POWER, TARGET_POWER + 1):
            self.assertIsNone(next_growth_step({'power': power}, {}))
            self.assertIn('手动', growth_stop_reason({'power': power}, {}))

    def test_unknown_fields_stop_instead_of_assuming_zero(self):
        for mutate in (lambda r: r.pop('items'), lambda r: stock(r, 1003, None),
                       lambda r: r.update(power=True), lambda r: r.update(roleId=True)):
            role = full_role()
            mutate(role)
            with self.assertRaises(GrowthStateError):
                next_growth_step(role, self.config)
        role = full_role()
        add_tank(role)
        role['heroes']['111']['equipment'].pop('4')
        with self.assertRaises(GrowthStateError):
            next_growth_step(role, self.config)

    def test_no_resources_returns_short_reason_without_mutation(self):
        role = full_role()
        original = deepcopy(role)
        self.assertIsNone(next_growth_step(role, self.config))
        self.assertIn('不足', growth_stop_reason(role, self.config))
        self.assertEqual(original, role)

    def test_fragment_pack_only_supplies_next_summon(self):
        role = full_role()
        stock(role, 3201, 500)
        stock(role, 111, 3)
        step = next_growth_step(role, self.config)
        self.assertEqual({'itemId': 3201, 'number': 5, 'index': 10}, step['params'])
        after = apply_known_step(role, step)
        stock(after, 111, 8)
        receipt = {'role': after, 'reward': [{'type': 3, 'itemId': 111, 'value': 5}]}
        self.assertTrue(verify_growth_step(step, role, after, receipt, self.config))
        receipt['reward'][0]['value'] = 6
        self.assertFalse(verify_growth_step(step, role, after, receipt, self.config))

    def test_existing_fragments_precede_pack_opening(self):
        role = full_role()
        stock(role, 111, 8)
        stock(role, 3201, 500)
        step = next_growth_step(role, self.config)
        self.assertEqual('hero_synthetic', step['command'])
        after = apply_known_step(role, step)
        add_tank(after, star=0)
        after['battleTeam'] = {}
        self.assertTrue(verify_growth_step(step, role, after, {'role': after}, self.config))

    def test_hero_star_and_fresh_threshold(self):
        role = full_role()
        add_tank(role, star=0)
        stock(role, 111, 8)
        _, after = self.assert_transition(role, 'hero_heroupgradestar')
        after['power'] = TARGET_POWER
        self.assertIsNone(next_growth_step(after, self.config))

    def test_one_random_bag_then_fresh_state(self):
        role = full_role()
        stock(role, 3001, 10)
        step = next_growth_step(role, self.config)
        self.assertEqual({'itemId': 3001, 'number': 1, 'index': 0}, step['params'])
        after = apply_known_step(role, step)
        after['gold'] = 500
        receipt = {'role': after, 'reward': [{'type': 1, 'value': 500}]}
        self.assertTrue(verify_growth_step(step, role, after, receipt, self.config))
        self.assertEqual('hero_lordupgradelevel', next_growth_step(after, self.config)['command'])
        self.assertFalse(verify_growth_step(step, role, after, {'role': after}, self.config))

    def test_resource_bag_reward_matches_config(self):
        role = full_role()
        role['lord']['level'] = 100
        stock(role, 3009, 8)
        step = next_growth_step(role, self.config)
        self.assertEqual(3009, step['params']['itemId'])
        self.assertEqual(8, step['params']['number'])
        after = apply_known_step(role, step)
        stock(after, 1003, 88 * 8)
        receipt = {'role': after, 'reward': [{'type': 3, 'itemId': 1003, 'value': 88 * 8}]}
        self.assertTrue(verify_growth_step(step, role, after, receipt, self.config))
        stock(after, 1003, 88 * 8 + 1)
        receipt['reward'][0]['value'] = 88 * 8 + 1
        self.assertFalse(verify_growth_step(step, role, after, receipt, self.config))

    def test_max_lord_coin_bags_are_batched_without_currency_purchase(self):
        role = full_role()
        role['lord']['level'] = self.config['lordMax']
        role['lord']['order'] = max(int(i) for i in self.config['lordOrders'])
        for hero in TANKS: add_tank(role, hero, level=100, order=1)
        stock(role, 3001, 100)
        step=next_growth_step(role,self.config)
        self.assertEqual(step['params'],{'itemId':3001,'number':10,'index':0})

    def test_lord_levels_and_order(self):
        role = full_role()
        role['gold'] = 25
        self.assert_transition(role, 'hero_lordupgradelevel')
        role['lord']['level'] = 100
        role['gold'] = 0
        stock(role, 1003, 20)
        self.assert_transition(role, 'hero_lordupgradeorder')

    def test_hero_levels_include_verified_per_level_adjustment(self):
        role = full_role()
        role['lord']['level'] = 100
        add_tank(role)
        role['gold'] = self.config['heroCosts'][1] + 128
        step, after = self.assert_transition(role, 'hero_heroupgradelevel')
        self.assertEqual(1, step['params']['upgradeNum'])
        self.assertEqual(145, step['cost']['gold'])
        after['gold'] = 128  # Spending only the public base table is incorrect.
        self.assertFalse(verify_growth_step(step, role, after, {'role': after}, self.config))

    def test_hero_order(self):
        role = full_role()
        role['lord'] = {'level': 101, 'order': 1}
        add_tank(role, level=100)
        stock(role, 1003, self.config['heroOrders']['0']['cost'])
        self.assert_transition(role, 'hero_heroupgradeorder')

    def test_toy_unlock_equip_and_active(self):
        role = full_role()
        role['lord']['level'] = 4001
        stock(role, 1026, 500)
        step = next_growth_step(role, self.config)
        self.assertEqual('lordweapon_unlock', step['command'])
        after = apply_known_step(role, step)
        after['lordWeapon'] = {'1': {'level': 1, 'passiveSkill': {}}}
        self.assertTrue(verify_growth_step(step, role, after, {'role': after}, self.config))
        self.assert_transition(after, 'lordweapon_changedefaultweapon')
        after['lordWeaponId'] = 1
        stock(after, 1026, 99999)
        self.assert_transition(after, 'lordweapon_upgradeactiveskilllevel')

    def test_native_passive_entry_required_then_exact_material_cost(self):
        role = full_role()
        role['lord'] = {'level': 6000, 'order': 19}
        role['lordWeaponId'] = 1
        role['lordWeapon'] = {'1': {'level': 150, 'passiveSkill': {}}}
        for hero in TANKS:
            add_tank(role, hero, level=6000, order=19, part_level=4000)
        stock(role, 1006, 100000)
        self.assertIsNone(next_growth_step(role, self.config))
        role['lordWeapon']['1']['passiveSkill']['1'] = {'level': 1}
        self.assert_transition(role, 'lordweapon_upgradepassiveskilllevel')

    def test_equipment_cost_comes_from_observed_part_deltas(self):
        role = full_role()
        role['lord']['level'] = 3
        add_tank(role, level=3)
        stock(role, 1006, 1000)
        step = next_growth_step(role, self.config)
        self.assertEqual('equipment_batchupgradelevel', step['command'])
        after = deepcopy(role)
        after['heroes']['111']['equipment']['1']['level'] = 3
        after['heroes']['111']['equipment']['2']['level'] = 2
        actual = self.config['equipmentCosts'][1] * 2 + self.config['equipmentCosts'][2]
        stock(after, 1006, 1000 - actual)
        self.assertTrue(verify_growth_step(step, role, after, {'role': after}, self.config))
        stock(after, 1006, 1000 - actual - 1)
        self.assertFalse(verify_growth_step(step, role, after, {'role': after}, self.config))

    def test_equipment_batch_needs_next_level_cost_for_every_unmaxed_part(self):
        role=full_role();role['lord']['level']=3;add_tank(role,level=3)
        each=self.config['equipmentCosts'][1]
        stock(role,1006,each)
        self.assertIsNone(next_growth_step(role,self.config))
        stock(role,1006,4*each)
        step=next_growth_step(role,self.config)
        self.assertEqual('equipment_batchupgradelevel',step['command'])
        self.assertEqual(4*each,step['cost']['items']['1006'])

    def test_lineup_placement_and_uncertain_move_block(self):
        role = full_role()
        add_tank(role)
        role['battleTeam'] = {}
        self.assert_transition(role, 'hero_gointobattle')
        role['battleTeam'] = {'1': {'heroId': 111}}
        with self.assertRaises(GrowthStateError):
            next_growth_step(role, self.config)
        role['battleTeam']['0'] = {'heroId': 111}
        with self.assertRaises(GrowthStateError):
            next_growth_step(role, self.config)

    def test_unrelated_changes_and_uncovered_receipts_rejected(self):
        role = full_role()
        role['gold'] = 25
        step = next_growth_step(role, self.config)
        after = apply_known_step(role, step)
        for change in (lambda r: r.update(diamond=2), lambda r: r.update(roleId='1002'),
                       lambda r: stock(r, 5096, 1), lambda r: r.update(gold=1)):
            changed = deepcopy(after)
            change(changed)
            self.assertFalse(verify_growth_step(step, role, changed, {'role': changed}, self.config))
        for receipt in ({}, {'code': True, 'role': after}, {'role': {'gold': after['gold']}},
                        {'role': after, 'roleInfo': {'gold': 999}}):
            self.assertFalse(verify_growth_step(step, role, after, receipt, self.config))
        changed_step = deepcopy(step)
        changed_step['cost']['gold'] = 0
        self.assertFalse(verify_growth_step(changed_step, role, after, {'role': after}, self.config))

    def test_native_placement_retains_displaced_starter_in_one_empty_slot(self):
        role = full_role()
        add_tank(role)
        role['battleTeam'] = {'0': {'heroId': 107}}
        step = next_growth_step(role, self.config)
        self.assertEqual({'slot': 0, 'heroId': 111}, step['params'])
        after = apply_known_step(role, step)
        after['battleTeam']['1'] = {'heroId': 107}
        self.assertTrue(verify_growth_step(step, role, after, {'role': after}, self.config))
        for change in (
                lambda r: r['battleTeam']['1'].update(heroId=106),
                lambda r: r['battleTeam'].update({'2': {'heroId': 106}}),
                lambda r: r.update(gold=1)):
            wrong = deepcopy(after)
            change(wrong)
            self.assertFalse(verify_growth_step(step, role, wrong, {'role': wrong}, self.config))
        receipt = {'role': {'battleTeam': {'0': {'heroId': 111}}}}
        self.assertFalse(verify_growth_step(step, role, after, receipt, self.config))

    def test_zero_inventory_explicit_null_receipt(self):
        role = full_role()
        add_tank(role, star=0)
        stock(role, 111, 8)
        step = next_growth_step(role, self.config)
        after = apply_known_step(role, step)
        after['items'].pop('111')
        receipt = {'role': {'items': {'111': None}, 'heroes': {'111': {'star': 1}}}}
        self.assertTrue(verify_growth_step(step, role, after, receipt, self.config))

    def test_public_journal_adjustment_matches_native_base_tables(self):
        root = Path(__file__).resolve().parents[1]
        paths = [root / 'work/dream9_live' / name for name in
                 ('growth_journal.json', 'support_lineup_journal.json')]
        if not all(path.exists() for path in paths):
            self.skipTest('Optional public audit journals are not packaged')
        checked = 0
        for path in paths:
            for row in json.loads(path.read_text(encoding='utf8')):
                quote = row['cost'].get('goldReferenceQuote') if type(row.get('cost')) is dict else None
                if (row.get('command') != 'hero_heroupgradelevel' or quote is None
                        or 'goldBefore' not in row or 'goldAfter' not in row):
                    continue
                self.assertEqual(row['goldBefore'] - row['goldAfter'],
                                 quote + 128 * row['params']['upgradeNum'])
                checked += 1
        self.assertEqual(523, checked)


if __name__ == '__main__':
    unittest.main()
