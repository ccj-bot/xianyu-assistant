"""Synthetic, offline tests of the fish read model and its claim boundaries."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fish_state import FishDataError, inspect_fish, probe_plan


def complete_role():
    return {'roleId': '101',
            'heroes': {'1': {'heroId': 1, 'artifactId': 11002, 'pearlId': 5001},
                       '2': {'heroId': 2, 'artifactId': 11001, 'pearlId': 0},
                       '3': {'heroId': 3, 'artifactId': 0, 'pearlId': 0}},
            'items': {'11001': {'itemId': 11001, 'quantity': 8},
                      '11002': {'itemId': 11002, 'quantity': 2},
                      '99999': {'itemId': 99999, 'quantity': 999}},
            'artifactBooks': {'11': {'artifactId': 11002, 'claimedStar': 1}},
            'artifactBook': {'11': 7},
            'pearlMap': {'5001': {'pearlId': 5001, 'artifactId': 11002,
                                  'skillId': 90, 'locked': True},
                         '5002': {'pearlId': 5002, 'artifactId': 11001,
                                  'skillId': 0, 'locked': False}}}


class FishStateTests(unittest.TestCase):
    def inspect(self, role=None, provider='cs'):
        return inspect_fish(complete_role() if role is None else role, provider=provider)

    def bag(self, summary, item_id):
        return next(row for row in summary['inventory'] if row['item_id'] == item_id)

    def test_all_three_providers_use_confirmed_wire_fields_without_cross_provider_config(self):
        expected = self.inspect()
        for provider in ('cs', 'wushuang', 'dream'):
            with self.subTest(provider=provider):
                actual = self.inspect(provider=provider)
                self.assertEqual(actual, dict(expected, provider=provider))
                self.assertTrue(actual['read_only'])
                self.assertEqual(actual['missing_fields'], [])

    def test_response_wrapper_and_direct_full_role_have_same_allowlisted_result(self):
        role = complete_role()
        self.assertEqual(self.inspect(role), self.inspect({'role': role, 'roleToken': 'SECRET'}))

    def test_plural_book_claimed_star_is_not_owned_fish_star_or_legacy_value(self):
        result = self.inspect()
        self.assertEqual(result['books'], [{'book_id': '11', 'artifact_item_id': 11002,
                                           'claimed_star': 1, 'fish_star': None}])
        self.assertEqual(result['legacy_book'], [{'id': '11', 'value': 7}])
        self.assertIsNone(self.bag(result, 11002)['fish_star'])

    def test_bag_and_equipped_fish_stay_separate_with_pearl_relationships(self):
        result = self.inspect()
        first, second = result['pearls']
        self.assertEqual(first['equipped_hero_ids'], ['1'])
        self.assertEqual(second['equipped_hero_ids'], [])
        self.assertEqual(result['equipment'][2], {'hero_id': '3', 'artifact_item_id': 0,
                                                'pearl_id': '0', 'has_fish': False})
        self.assertEqual(self.bag(result, 11001)['quantity'], 8)
        self.assertEqual(self.bag(result, 11001)['unequipped_pearl_count'], 1)
        self.assertEqual(self.bag(result, 11001)['plain_quantity'], 7)
        self.assertEqual(self.bag(result, 11002)['plain_quantity'], 2)

    def test_unreferenced_items_are_not_guessed_to_be_fish(self):
        result = self.inspect()
        self.assertEqual([r['item_id'] for r in result['inventory']], [11001, 11002])
        self.assertFalse(result['fish_inventory_complete'])
        self.assertEqual(result['inventory_scope'], 'referenced_item_ids_only')

    def test_cs_and_wushuang_minus_one_unequipped_and_dream_zero_keep_actual_sentinels(self):
        for provider, empty_id in (('cs', -1), ('wushuang', -1), ('dream', 0)):
            role = complete_role()
            role['heroes']['3']['artifactId'] = empty_id
            result = self.inspect(role, provider=provider)
            with self.subTest(provider=provider):
                self.assertEqual(result['equipment'][2]['artifact_item_id'], empty_id)
                self.assertIs(result['equipment'][2]['has_fish'], False)
                self.assertEqual([r['item_id'] for r in result['inventory']], [11001, 11002])
                self.assertEqual(result['missing_fields'], [])
                self.assertEqual(self.bag(result, 11001)['plain_quantity'], 7)

    def test_unequipped_sentinel_does_not_relax_other_negative_values_or_fields(self):
        for provider in ('cs', 'wushuang'):
            for value in (-2, -99, -1.0):
                role = complete_role()
                role['heroes']['3']['artifactId'] = value
                with self.subTest(provider=provider, value=value), self.assertRaises(FishDataError):
                    self.inspect(role, provider=provider)
            for source, entry, field in (('items', '11001', 'quantity'),
                                          ('artifactBooks', '11', 'artifactId'),
                                          ('pearlMap', '5001', 'artifactId'),
                                          ('heroes', '3', 'pearlId')):
                role = complete_role()
                role[source][entry][field] = -1
                with self.subTest(provider=provider, source=source), self.assertRaises(FishDataError):
                    self.inspect(role, provider=provider)
        role = complete_role()
        role['heroes']['3']['artifactId'] = -1
        with self.assertRaises(FishDataError):
            self.inspect(role, provider='dream')

    def test_missing_maps_are_unknown_while_present_empty_maps_are_known_empty(self):
        result = self.inspect({'roleId': 101})
        for field in ('books', 'equipment', 'pearls', 'inventory', 'legacy_book'):
            self.assertIsNone(result[field])
        self.assertTrue(all(v == 'missing' for v in result['source_fields'].values()))
        self.assertEqual(len(result['missing_fields']), 5)
        empty = self.inspect(dict(complete_role(), heroes={}, items={}, artifactBooks={},
                                  artifactBook={}, pearlMap={}))
        for field in ('books', 'equipment', 'pearls', 'inventory', 'legacy_book'):
            self.assertEqual(empty[field], [])
        self.assertEqual(empty['missing_fields'], [])

    def test_cs_locked_or_unreturned_maps_do_not_erase_observed_equipment(self):
        role = complete_role()
        del role['artifactBooks'], role['pearlMap']
        result = self.inspect(role)
        self.assertIsNone(result['books'])
        self.assertIsNone(result['pearls'])
        self.assertTrue(result['equipment'][0]['has_fish'])
        self.assertIsNone(self.bag(result, 11001)['plain_quantity'])
        self.assertIn('role.artifactBooks', result['missing_fields'])

    def test_missing_subfields_are_null_and_never_get_zero_defaults(self):
        role = complete_role()
        del role['artifactBooks']['11']['claimedStar']
        del role['heroes']['2']['artifactId']
        del role['pearlMap']['5002']['skillId']
        del role['items']['11001']['quantity']
        result = self.inspect(role)
        self.assertIsNone(result['books'][0]['claimed_star'])
        self.assertIsNone(result['equipment'][1]['has_fish'])
        self.assertIsNone(result['pearls'][1]['skill_id'])
        self.assertIsNone(self.bag(result, 11001)['quantity'])
        for path in ('role.artifactBooks.11.claimedStar', 'role.heroes.2.artifactId',
                     'role.pearlMap.5002.skillId', 'role.items.11001.quantity'):
            self.assertIn(path, result['missing_fields'])

    def test_missing_bag_entry_is_unknown_but_explicit_zero_is_preserved(self):
        role = complete_role()
        del role['items']['11001']
        role['items']['11002']['quantity'] = 0
        result = self.inspect(role)
        self.assertIsNone(self.bag(result, 11001)['quantity'])
        self.assertFalse(self.bag(result, 11001)['bag_entry_present'])
        self.assertEqual(self.bag(result, 11002)['quantity'], 0)
        self.assertTrue(self.bag(result, 11002)['bag_entry_present'])

    def test_missing_hero_pearl_field_prevents_asserting_unattached_instances(self):
        role = complete_role()
        del role['heroes']['2']['pearlId']
        result = self.inspect(role)
        self.assertTrue(all(p['equipped_hero_ids'] is None for p in result['pearls']))
        self.assertIsNone(self.bag(result, 11001)['unequipped_pearl_count'])
        self.assertIsNone(self.bag(result, 11001)['plain_quantity'])

    def test_missing_pearl_item_prevents_counting_unattached_fish(self):
        role = complete_role()
        del role['pearlMap']['5002']['artifactId']
        self.assertIsNone(self.bag(self.inspect(role), 11001)['plain_quantity'])

    def test_inconsistent_bag_count_is_reported_without_negative_plain_inventory(self):
        role = complete_role()
        role['items']['11001']['quantity'] = 0
        result = self.inspect(role)
        self.assertIsNone(self.bag(result, 11001)['plain_quantity'])
        self.assertIn('bag_quantity_below_unequipped_pearl_count', result['warnings'])

    def test_missing_or_mismatched_equipped_pearl_blocks_derived_counts(self):
        for change, warning in (('delete', 'equipped_pearl_missing_from_map'),
                                ('mismatch', 'equipped_fish_pearl_mismatch')):
            role = complete_role()
            if change == 'delete':
                del role['pearlMap']['5001']
            else:
                role['pearlMap']['5001']['artifactId'] = 777
            result = self.inspect(role)
            self.assertIn(warning, result['warnings'])
            self.assertIsNone(self.bag(result, 11001)['plain_quantity'])

    def test_same_pearl_on_two_heroes_is_not_counted_as_two_instances(self):
        role = complete_role()
        role['heroes']['2'].update(artifactId=11002, pearlId=5001)
        result = self.inspect(role)
        self.assertIn('pearl_referenced_by_multiple_heroes', result['warnings'])
        self.assertIsNone(result['pearls'][0]['equipped_hero_ids'])
        self.assertIsNone(self.bag(result, 11002)['plain_quantity'])

    def test_item_and_map_identities_must_agree_without_numeric_aliases(self):
        for field, entry, identity in (('heroes', '1', 'heroId'),
                                        ('items', '11001', 'itemId'),
                                        ('pearlMap', '5001', 'pearlId')):
            with self.subTest(field=field):
                role = complete_role()
                role[field][entry][identity] = 999
                with self.assertRaises(FishDataError):
                    self.inspect(role)
        role = complete_role()
        role['heroes'][1] = dict(role['heroes']['1'])
        with self.assertRaises(FishDataError):
            self.inspect(role)
        role = complete_role()
        role['heroes']['01'] = role['heroes'].pop('1')
        with self.assertRaises(FishDataError):
            self.inspect(role)

    def test_observed_map_keys_identify_rows_when_redundant_identity_field_is_absent(self):
        role = complete_role()
        del role['heroes']['1']['heroId'], role['pearlMap']['5001']['pearlId']
        del role['items']['11001']['itemId']
        result = self.inspect(role)
        self.assertEqual(result['equipment'][0]['hero_id'], '1')
        self.assertEqual(result['pearls'][0]['pearl_id'], '5001')
        self.assertEqual(self.bag(result, 11001)['quantity'], 8)

    def test_invalid_shapes_types_negative_numbers_and_boolean_ids_are_rejected(self):
        invalid = [None, [], {'role': []}, {'roleId': True}, {'roleId': 0},
                   {'roleId': '01'}, {'roleId': 101, 'items': None},
                   {'roleId': 101, 'items': []}]
        for role in invalid:
            with self.subTest(role=role), self.assertRaises(FishDataError):
                inspect_fish(role, provider='cs')
        for value in (True, -1, 1.0, '2'):
            role = complete_role()
            role['items']['11001']['quantity'] = value
            with self.subTest(value=value), self.assertRaises(FishDataError):
                self.inspect(role)
        role = complete_role()
        role['pearlMap']['5001']['locked'] = 1
        with self.assertRaises(FishDataError):
            self.inspect(role)

    def test_no_full_body_credentials_ext_seed_slots_or_arbitrary_fields_escape(self):
        secret = 'PRIVATE-FISH-SENTINEL'
        role = complete_role()
        role.update(roleToken=secret, auth={'password': secret}, name=secret, diamond=9999)
        role['items']['11001']['ext'] = {'authTicket': secret}
        role['heroes']['1']['nickName'] = secret
        role['pearlMap']['5001'].update(seed=secret, slotMap={'1': {'anything': secret}})
        result = self.inspect({'role': role, 'password': secret})
        rendered = json.dumps(result, allow_nan=False)
        self.assertNotIn(secret, rendered)
        for name in ('roleToken', 'password', 'authTicket', 'slotMap', 'seed', 'nickName'):
            self.assertNotIn(name, rendered)
        self.assertEqual(set(result), {'provider', 'role_id', 'read_only', 'source_fields',
            'missing_fields', 'books', 'equipment', 'pearls', 'inventory', 'legacy_book',
            'inventory_scope', 'fish_inventory_complete', 'warnings'})

    def test_errors_do_not_echo_malformed_values_or_credentials(self):
        role = complete_role()
        role['items']['11001']['quantity'] = 'PRIVATE-FISH-SENTINEL'
        with self.assertRaises(FishDataError) as caught:
            self.inspect(role)
        self.assertNotIn('PRIVATE-FISH-SENTINEL', str(caught.exception))

    def test_call_does_not_mutate_input_or_retain_mutable_references(self):
        role = complete_role()
        original = deepcopy(role)
        result = self.inspect(role)
        self.assertEqual(role, original)
        result['books'][0]['claimed_star'] = 99
        result['pearls'][0]['equipped_hero_ids'].append('999')
        self.assertEqual(role, original)
        self.assertEqual(self.inspect(role)['books'][0]['claimed_star'], 1)

    def test_unsupported_provider_never_falls_back_to_another_server(self):
        for provider in ('', 'CS', 'unknown', None, True):
            with self.subTest(provider=provider), self.assertRaises(FishDataError):
                self.inspect(provider=provider)

    def test_probe_plan_adds_no_enter_initialization_or_mutating_commands(self):
        for provider in ('cs', 'wushuang', 'dream'):
            self.assertEqual(probe_plan(provider), [])
        with self.assertRaises(FishDataError):
            probe_plan('unknown')


if __name__ == '__main__':
    unittest.main()
