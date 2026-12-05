"""Refining schema fixtures from audited client declarations; no game calls."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from refine_state import MAX_EQUIPMENT, MAX_HEROES, MAX_ISSUES, inspect_refining


def attribute(color=6, *, locked=True):
    return {'colorId': color, 'attrId': 103, 'attrNum': 87.5,
            'allAttrNum': 87500, 'isLocked': locked}


def equipment():
    return {'equipId': 5001, 'level': 4000, 'curQuenchId': 1,
            'quenchTimes': 11000, 'quenchTimes2': 200,
            'quenches': {'1': attribute(), '2': attribute(5, locked=False)},
            'quenches2': {'1': attribute(3, locked=False)}, 'seed': 987654321}


def snapshot():
    return {'role': {'roleId': 42, 'heroes': {'101': {'heroId': 101,
                    'equipment': {'1': equipment()}}}}}


class RefineStateTest(unittest.TestCase):
    def inspect(self, body=None, *, provider='cs'):
        return inspect_refining(snapshot() if body is None else body, provider=provider)

    def test_current_declaration_contracts_parse_each_provider_without_execution_support(self):
        for provider in ('cs', 'wushuang', 'dream'):
            with self.subTest(provider=provider):
                value = self.inspect(provider=provider)
                self.assertEqual(value['provider'], provider)
                self.assertEqual(value['status'], 'known')
                self.assertTrue(value['readOnly'])
                self.assertFalse(value['evidence']['liveVerified'])
                self.assertFalse(value['evidence']['executionSupported'])
                self.assertEqual(value['roleId'], '42')
                self.assertEqual(value['counts'], {'heroes': 1, 'equipment': 1, 'slots': 3, 'locked': 1})
                self.assertEqual(value['unknown'], [])
        self.assertEqual(self.inspect(provider='dream')['evidence']['gameplayLogic'], 'historical_only')

    def test_bare_and_wrapped_roles_are_equivalent_and_inputs_are_not_modified(self):
        body = snapshot()
        before = deepcopy(body)
        wrapped = self.inspect(body)
        self.assertEqual(wrapped, self.inspect(body['role']))
        self.assertEqual(body, before)
        wrapped['rows'][0]['quenches'][0]['attrId'] = 999
        self.assertEqual(body, before)
        self.assertEqual(self.inspect(body)['rows'][0]['quenches'][0]['attrId'], 103)

    def test_two_faces_keep_original_maps_even_when_cur_quench_id_is_one(self):
        row = self.inspect()['rows'][0]
        self.assertEqual((row['heroId'], row['part'], row['partName']), ('101', 1, '武器'))
        self.assertEqual(row['curQuenchId'], 1)
        self.assertEqual((row['slotCount'], row['lockedCount']), (2, 1))
        self.assertEqual((row['reverseSlotCount'], row['reverseLockedCount']), (1, 0))
        self.assertEqual(row['quenches'][0]['colorName'], '红')
        self.assertEqual(row['quenches2'][0]['colorName'], '蓝')
        self.assertEqual((row['quenchTimes'], row['quenchTimes2']), (11000, 200))
        self.assertNotIn('pendingReplacement', row)
        self.assertNotIn('action', row)

    def test_part_and_slot_numeric_keys_support_protocol_integers_and_json_strings(self):
        body = snapshot()
        hero = body['role']['heroes'].pop('101')
        equip = hero['equipment'].pop('1')
        equip['quenches'] = {2: attribute(5, locked=False), '1': attribute()}
        hero['equipment'] = {4: equip}
        body['role']['heroes'][101] = hero
        row = self.inspect(body)['rows'][0]
        self.assertEqual((row['part'], row['partName']), (4, '坐骑'))
        self.assertEqual([slot['slot'] for slot in row['quenches']], [1, 2])

    def test_missing_or_invalid_identity_does_not_expose_unbound_equipment(self):
        for body in (None, [], {}, {'role': None}, {'role': []},
                     {'role': {'roleId': True}}, {'role': {'roleId': 'bad'}},
                     {'role': {'roleId': '42', 'heroes': None}}):
            with self.subTest(body=body):
                result = inspect_refining(body, provider='cs')
                self.assertEqual(result['status'], 'unknown')
                self.assertEqual(result['rows'], [])
                self.assertTrue(result['unknown'])
                self.assertIsNone(result['counts']['slots'])

    def test_unsupported_provider_types_return_controlled_json_summary(self):
        for provider in ('unknown', '', None, 1, [], {}):
            with self.subTest(provider=provider):
                result = inspect_refining(snapshot(), provider=provider)
                self.assertIsNone(result['provider'])
                self.assertEqual(result['status'], 'unknown')
                self.assertEqual(result['rows'], [])
                self.assertEqual(result['unknown'], [{'path': 'provider', 'reason': 'provider_unsupported'}])
                json.dumps(result, allow_nan=False)

    def test_explicit_empty_hero_map_is_known_empty_but_missing_map_is_unknown(self):
        empty = self.inspect({'role': {'roleId': 42, 'heroes': {}}})
        self.assertEqual(empty['status'], 'known')
        self.assertEqual(empty['counts'], {'heroes': 0, 'equipment': 0, 'slots': 0, 'locked': 0})
        missing = self.inspect({'role': {'roleId': 42}})
        self.assertEqual(missing['status'], 'unknown')
        self.assertIsNone(missing['counts']['heroes'])
        self.assertIsNone(missing['counts']['slots'])

    def test_missing_equipment_map_is_not_treated_as_empty_known_inventory(self):
        result = self.inspect({'role': {'roleId': 42, 'heroes': {'101': {'heroId': 101}}}})
        self.assertEqual(result['status'], 'partial')
        self.assertEqual(result['rows'], [])
        self.assertIsNone(result['counts']['locked'])
        self.assertIn({'path': 'role.heroes[101].equipment', 'reason': 'field_missing'}, result['unknown'])

    def test_missing_faces_and_scalars_remain_unknown_instead_of_client_defaults(self):
        body = snapshot()
        body['role']['heroes']['101']['equipment']['1'] = {}
        result = self.inspect(body)
        row = result['rows'][0]
        self.assertEqual(row['status'], 'unknown')
        for key in ('equipId', 'level', 'curQuenchId', 'quenchTimes', 'quenchTimes2',
                    'slotCount', 'lockedCount', 'reverseSlotCount', 'reverseLockedCount',
                    'hasConfirmationSeed'):
            self.assertIsNone(row[key], key)
        self.assertEqual(row['quenchesStatus'], 'unknown')
        self.assertIn('quenches2', row['unknownFields'])
        self.assertIsNone(result['counts']['slots'])

    def test_explicit_empty_faces_are_zero_without_inventing_unlocked_slots(self):
        body = snapshot()
        equip = body['role']['heroes']['101']['equipment']['1']
        equip.update(quenches={}, quenches2={}, quenchTimes=0, quenchTimes2=0, seed=0)
        value = self.inspect(body)
        row = value['rows'][0]
        self.assertEqual(row['status'], 'known')
        self.assertEqual((row['slotCount'], row['reverseSlotCount']), (0, 0))
        self.assertEqual(row['quenches'], [])
        self.assertFalse(row['hasConfirmationSeed'])
        self.assertEqual(value['counts']['locked'], 0)

    def test_missing_lock_state_does_not_count_as_unlocked(self):
        body = snapshot()
        del body['role']['heroes']['101']['equipment']['1']['quenches']['1']['isLocked']
        value = self.inspect(body)
        row = value['rows'][0]
        self.assertEqual(row['slotCount'], 2)
        self.assertIsNone(row['lockedCount'])
        self.assertIsNone(row['quenches'][0]['isLocked'])
        self.assertEqual(row['quenchesStatus'], 'partial')
        self.assertIsNone(value['counts']['locked'])

    def test_raw_attributes_are_not_converted_into_stats_without_current_tables(self):
        value = self.inspect()
        slot = value['rows'][0]['quenches'][0]
        self.assertEqual((slot['attrNum'], slot['allAttrNum']), (87.5, 87500))
        self.assertNotIn('percent', slot)
        self.assertNotIn('statValue', slot)
        self.assertEqual(value['costs']['status'], 'unknown')
        self.assertIsNone(value['costs']['baseItemId'])
        self.assertIsNone(value['costs']['canAfford'])
        self.assertIsNone(value['costs']['freeUses'])

    def test_seed_credentials_and_unrelated_role_fields_never_leave_the_allowlist(self):
        body = snapshot()
        body['credentials'] = {'roleToken': 'DO-NOT-EXPOSE-CREDENTIAL'}
        body['role']['auth'] = 'DO-NOT-EXPOSE-AUTH'
        body['role']['items'] = {'1': {'ext': 'DO-NOT-EXPOSE-ITEM-PAYLOAD'}}
        equip = body['role']['heroes']['101']['equipment']['1']
        equip['password'] = 'DO-NOT-EXPOSE-PASSWORD'
        equip['quenches']['1']['extra'] = 'DO-NOT-EXPOSE-SLOT-EXTRA'
        value = self.inspect(body)
        serialized = json.dumps(value, ensure_ascii=False, allow_nan=False)
        for forbidden in ('DO-NOT-EXPOSE', '987654321', '"seed":', '"role":', '"credentials":'):
            self.assertNotIn(forbidden, serialized)
        self.assertTrue(value['rows'][0]['hasConfirmationSeed'])

    def test_invalid_numeric_boolean_and_nonfinite_values_become_null_without_leaks(self):
        for field, invalid in (('colorId', 7), ('colorId', True), ('attrId', '103'),
                               ('attrNum', float('nan')), ('attrNum', float('inf')),
                               ('attrNum', 10 ** 1000), ('allAttrNum', False),
                               ('isLocked', 1), ('attrId', {'roleToken': 'hidden-value'})):
            with self.subTest(field=field, invalid_type=type(invalid).__name__):
                body = snapshot()
                body['role']['heroes']['101']['equipment']['1']['quenches']['1'][field] = invalid
                value = self.inspect(body)
                self.assertIsNone(value['rows'][0]['quenches'][0][field])
                self.assertEqual(value['status'], 'partial')
                self.assertNotIn('hidden-value', json.dumps(value, allow_nan=False))

    def test_missing_new_attribute_field_stays_unknown_for_older_or_partial_shapes(self):
        body = snapshot()
        del body['role']['heroes']['101']['equipment']['1']['quenches']['1']['allAttrNum']
        for provider in ('cs', 'wushuang', 'dream'):
            value = self.inspect(body, provider=provider)
            self.assertIsNone(value['rows'][0]['quenches'][0]['allAttrNum'])
            self.assertIn('quenches[1].allAttrNum', value['rows'][0]['unknownFields'])

    def test_identity_conflicts_and_invalid_equipment_parts_are_not_joined(self):
        body = snapshot()
        body['role']['heroes']['101']['heroId'] = 102
        value = self.inspect(body)
        self.assertEqual(value['rows'], [])
        self.assertEqual(value['unknown'][0]['reason'], 'identity_conflict')
        body = snapshot()
        body['role']['heroes']['101']['equipment'] = {'0': equipment(), '5': equipment()}
        value = self.inspect(body)
        self.assertEqual(value['rows'], [])
        self.assertIsNone(value['counts']['slots'])
        self.assertEqual({row['reason'] for row in value['unknown']}, {'key_invalid'})

    def test_duplicate_numeric_map_keys_do_not_choose_one_attribute(self):
        body = snapshot()
        body['role']['heroes']['101']['equipment']['1']['quenches'] = {1: attribute(), '1': attribute(1)}
        value = self.inspect(body)
        row = value['rows'][0]
        self.assertEqual(row['quenches'], [])
        self.assertIsNone(row['slotCount'])
        self.assertIn('duplicate_key', {entry['reason'] for entry in value['unknown']})

    def test_oversized_inputs_are_bounded_and_explicitly_marked_truncated(self):
        body = {'role': {'roleId': 42, 'heroes': {str(i): {'heroId': i,
            'equipment': {str(part): equipment() for part in range(1, 5)}}
            for i in range(1, MAX_HEROES + 2)}}}
        value = self.inspect(body)
        self.assertTrue(value['limits']['truncated'])
        self.assertLessEqual(len(value['rows']), MAX_EQUIPMENT)
        self.assertEqual(len(value['rows']), MAX_HEROES * 4)
        self.assertIsNone(value['counts']['heroes'])
        self.assertIsNone(value['counts']['slots'])
        self.assertEqual(value['status'], 'partial')
        self.assertTrue(all(len(row['quenches']) <= 5 for row in value['rows']))

    def test_unknown_reporting_is_bounded_even_when_many_records_are_incomplete(self):
        body = {'role': {'roleId': 42, 'heroes': {str(i): {'heroId': i,
            'equipment': {str(part): {} for part in range(1, 5)}} for i in range(1, MAX_HEROES + 1)}}}
        value = self.inspect(body)
        self.assertEqual(len(value['unknown']), MAX_ISSUES)
        self.assertTrue(value['limits']['truncated'])
        self.assertEqual(value['status'], 'partial')
        self.assertTrue(all(row['status'] == 'unknown' for row in value['rows']))
        json.dumps(value, allow_nan=False)


if __name__ == '__main__':
    unittest.main(verbosity=2)
