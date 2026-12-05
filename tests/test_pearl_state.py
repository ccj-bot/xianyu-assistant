"""Synthetic pearl fixtures only; no game account, network or consumption."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pearl_state
from pearl_state import inspect_pearls


def complete_role():
    return {'roleId': 42,
        'heroes': {'101': {'heroId': 101, 'artifactId': 11011, 'pearlId': 5001},
                   '102': {'heroId': 102, 'artifactId': 0, 'pearlId': 0}},
        'pearlMap': {
            '5001': {'pearlId': 5001, 'artifactId': 11011, 'skillId': 90, 'locked': False,
                'slotMap': {'1': {'colorId': 5, 'attrId': 12, 'attrNum': 0.5},
                            '2': {'colorId': 0, 'attrId': 0, 'attrNum': 0}},
                'tmpSlot': {'colorId': 6, 'attrId': 21, 'attrNum': 50}},
            '5002': {'pearlId': 5002, 'artifactId': 11021, 'skillId': 0, 'locked': True,
                'slotMap': {}, 'tmpSlot': {'colorId': 0, 'attrId': 0, 'attrNum': 0}}}}


class PearlStateTest(unittest.TestCase):
    def inspect(self, body=None, *, provider='cs'):
        return inspect_pearls(complete_role() if body is None else body, provider=provider)

    def test_all_three_independently_supported_providers_and_role_wrappers(self):
        for provider in ('cs', 'wushuang', 'dream'):
            direct = self.inspect(provider=provider)
            self.assertEqual(direct, self.inspect({'role': complete_role()}, provider=provider))
            self.assertEqual((direct['provider'], direct['roleId'], direct['status']),
                             (provider, '42', 'ok'))
            self.assertTrue(direct['readOnly'])
        for provider in ('', 'unknown', None, True):
            with self.assertRaisesRegex(ValueError, '^unsupported_provider$'):
                self.inspect(provider=provider)

    def test_fixed_slots_and_temporary_slot_are_observed_separately(self):
        pearl = self.inspect()['pearls'][0]
        self.assertEqual([r['slot'] for r in pearl['slotMap']], [1, 2])
        self.assertEqual([r['attrId'] for r in pearl['slotMap']], [12, 0])
        self.assertEqual(pearl['slotMap'][0]['attrNum'], 0.5)
        self.assertEqual(pearl['tmpSlot']['attrId'], 21)
        self.assertTrue(pearl['hasTemporaryAttribute'])
        self.assertIs(pearl['tmpSlotEffective'], False)
        self.assertNotIn('replace', json.dumps(pearl))
        self.assertNotIn('actions', pearl)

    def test_missing_and_invalid_maps_are_not_empty_and_explicit_empty_is_known(self):
        missing = self.inspect({'roleId': 42})
        self.assertIsNone(missing['pearls'])
        self.assertIsNone(missing['equipment'])
        self.assertEqual(missing['sources']['pearlMap'], {'state': 'missing', 'entryCount': None})
        self.assertEqual(missing['status'], 'unavailable')
        empty = self.inspect({'roleId': 42, 'pearlMap': {}, 'heroes': {}})
        self.assertEqual(empty['pearls'], [])
        self.assertEqual(empty['equipment'], [])
        self.assertEqual(empty['sources']['pearlMap'], {'state': 'ok', 'entryCount': 0})
        self.assertEqual(empty['status'], 'ok')
        body = complete_role()
        body['pearlMap'] = []
        invalid = self.inspect(body)
        self.assertIsNone(invalid['pearls'])
        self.assertEqual(invalid['sources']['pearlMap']['state'], 'invalid')
        self.assertEqual(len(invalid['equipment']), 2)

    def test_missing_slot_values_are_null_while_returned_zeros_stay_zero(self):
        body = complete_role()
        del body['pearlMap']['5001']['slotMap']['1']['attrNum']
        pearl = self.inspect(body)['pearls'][0]
        self.assertIsNone(pearl['slotMap'][0]['attrNum'])
        self.assertEqual(pearl['slotMap'][0]['status'], 'partial')
        self.assertEqual(pearl['slotMap'][1]['attrNum'], 0)
        self.assertEqual(pearl['slotMapStatus'], 'partial')
        body['pearlMap']['5001'].pop('slotMap')
        pearl = self.inspect(body)['pearls'][0]
        self.assertIsNone(pearl['slotMap'])
        self.assertEqual(pearl['slotMapStatus'], 'missing')
        body['pearlMap']['5001']['slotMap'] = []
        self.assertEqual(self.inspect(body)['pearls'][0]['slotMapStatus'], 'invalid')

    def test_temporary_presence_needs_observed_attr_id_and_never_uses_other_fields(self):
        body = complete_role()
        del body['pearlMap']['5001']['tmpSlot']
        pearl = self.inspect(body)['pearls'][0]
        self.assertIsNone(pearl['tmpSlot'])
        self.assertIsNone(pearl['hasTemporaryAttribute'])
        self.assertEqual(pearl['tmpSlotStatus'], 'missing')
        body['pearlMap']['5001']['tmpSlot'] = {'colorId': 6, 'attrNum': 5}
        pearl = self.inspect(body)['pearls'][0]
        self.assertIsNone(pearl['tmpSlot']['attrId'])
        self.assertIsNone(pearl['hasTemporaryAttribute'])
        empty = self.inspect()['pearls'][1]
        self.assertFalse(empty['hasTemporaryAttribute'])
        self.assertIs(empty['tmpSlotEffective'], False)

    def test_real_pearl_locked_is_not_an_equipment_or_slot_lock_field(self):
        body = complete_role()
        first = body['pearlMap']['5001']
        del first['locked']
        first['isLocked'] = True
        first['slotMap']['1'].update(isLocked=True, allAttrNum=12345)
        first['tmpSlot']['isLocked'] = True
        result = self.inspect(body)
        self.assertIsNone(result['pearls'][0]['locked'])
        self.assertTrue(result['pearls'][1]['locked'])
        self.assertNotIn('isLocked', result['pearls'][0]['slotMap'][0])
        self.assertNotIn('allAttrNum', result['pearls'][0]['slotMap'][0])
        self.assertNotIn('isLocked', result['pearls'][0]['tmpSlot'])
        first['locked'] = 1
        self.assertIsNone(self.inspect(body)['pearls'][0]['locked'])

    def test_good_local_fields_survive_invalid_rows_and_nonfinite_attributes(self):
        for value in (True, -1, '5', float('nan'), float('inf'), {'secret': 'PRIVATE'}):
            body = complete_role()
            body['pearlMap']['5001']['tmpSlot']['attrNum'] = value
            result = self.inspect(body)
            self.assertEqual(result['pearls'][0]['artifactId'], 11011)
            self.assertIsNone(result['pearls'][0]['tmpSlot']['attrNum'])
            self.assertEqual(result['pearls'][1]['status'], 'ok')
            json.dumps(result, allow_nan=False)
        body = complete_role()
        body['pearlMap']['5001'] = 'PRIVATE'
        body['heroes']['102'] = None
        result = self.inspect(body)
        self.assertEqual(len(result['pearls']), 1)
        self.assertEqual(result['pearls'][0]['pearlId'], '5002')
        self.assertEqual(len(result['equipment']), 1)
        self.assertNotIn('PRIVATE', json.dumps(result))

    def test_id_conflicts_and_duplicate_numeric_map_keys_are_not_chosen(self):
        body = complete_role()
        body['pearlMap']['5001']['pearlId'] = 9999
        self.assertIsNone(self.inspect(body)['pearls'][0]['pearlId'])
        body = complete_role()
        body['pearlMap'][5001] = deepcopy(body['pearlMap']['5001'])
        result = self.inspect(body)
        self.assertEqual([p['pearlId'] for p in result['pearls']], ['5002'])
        self.assertEqual(result['status'], 'partial')
        body = complete_role()
        body['pearlMap']['5001']['slotMap'] = {1: {'attrId': 9}, '1': {'attrId': 10},
                                             '3': {'colorId': 5, 'attrId': 12, 'attrNum': 1}}
        self.assertEqual([s['slot'] for s in self.inspect(body)['pearls'][0]['slotMap']], [3])

    def test_omitted_identity_can_use_typed_map_key_without_creating_data(self):
        body = complete_role()
        del body['pearlMap']['5001']['pearlId']
        del body['heroes']['101']['heroId']
        pearl = self.inspect(body)['pearls'][0]
        self.assertEqual(pearl['pearlId'], '5001')
        self.assertEqual(pearl['equippedHeroIds'], ['101'])
        for key in ('05001', 'secret', True, 2 ** 53):
            body = complete_role()
            body['pearlMap'] = {key: body['pearlMap']['5001']}
            self.assertEqual(self.inspect(body)['pearls'], [])

    def test_slot_positions_are_only_the_three_independently_observed_ui_slots(self):
        for position in (0, 4, '01', 'secret', True):
            body = complete_role()
            body['pearlMap']['5001']['slotMap'] = {position: {'colorId': 5, 'attrId': 12, 'attrNum': 1}}
            pearl = self.inspect(body)['pearls'][0]
            self.assertEqual(pearl['slotMap'], [])
            self.assertEqual(pearl['slotMapStatus'], 'partial')

    def test_equipment_references_need_a_completeness_flag_to_assert_unequipped(self):
        equipped, spare = self.inspect()['pearls']
        self.assertEqual(equipped['equippedHeroIds'], ['101'])
        self.assertTrue(equipped['equippedHeroIdsComplete'])
        self.assertEqual(spare['equippedHeroIds'], [])
        self.assertTrue(spare['equippedHeroIdsComplete'])
        body = complete_role()
        del body['heroes']
        self.assertIsNone(self.inspect(body)['pearls'][0]['equippedHeroIds'])
        body['heroes'] = {'102': {'heroId': 102, 'artifactId': 0}}
        pearl = self.inspect(body)['pearls'][0]
        self.assertEqual(pearl['equippedHeroIds'], [])
        self.assertFalse(pearl['equippedHeroIdsComplete'])
        self.assertEqual(pearl['relationshipStatus'], 'partial')

    def test_conflicting_fish_or_duplicate_hero_references_do_not_erase_attributes(self):
        body = complete_role()
        body['heroes']['101']['artifactId'] = 11021
        pearl = self.inspect(body)['pearls'][0]
        self.assertEqual(pearl['relationshipStatus'], 'conflict')
        self.assertFalse(pearl['equippedHeroIdsComplete'])
        self.assertEqual(pearl['slotMap'][0]['attrId'], 12)
        body['heroes']['102'].update(artifactId=11011, pearlId=5001)
        pearl = self.inspect(body)['pearls'][0]
        self.assertEqual(pearl['equippedHeroIds'], ['101', '102'])
        self.assertEqual(pearl['relationshipStatus'], 'conflict')

    def test_provider_specific_unequipped_sentinel_does_not_relax_pearl_fields(self):
        for provider in ('cs', 'wushuang'):
            body = complete_role()
            body['heroes']['102']['artifactId'] = -1
            result = self.inspect(body, provider=provider)
            self.assertEqual(result['equipment'][1]['artifactId'], -1)
            self.assertEqual(result['equipment'][1]['status'], 'ok')
            body['pearlMap']['5002']['artifactId'] = -1
            self.assertIsNone(self.inspect(body, provider=provider)['pearls'][1]['artifactId'])
        body = complete_role()
        body['heroes']['102']['artifactId'] = -1
        self.assertIsNone(self.inspect(body, provider='dream')['equipment'][1]['artifactId'])

    def test_output_is_bounded_and_truncation_does_not_claim_complete_relations(self):
        body = complete_role()
        body['pearlMap']['5003'] = deepcopy(body['pearlMap']['5002'])
        body['pearlMap']['5003']['pearlId'] = 5003
        body['heroes']['103'] = {'heroId': 103, 'artifactId': 0, 'pearlId': 0}
        with patch.object(pearl_state, 'MAX_PEARLS', 2), patch.object(pearl_state, 'MAX_HEROES', 2), \
                patch.object(pearl_state, 'MAX_ISSUES', 2):
            result = self.inspect(body)
        self.assertTrue(result['limits']['truncated'])
        self.assertEqual(len(result['pearls']), 2)
        self.assertEqual(len(result['equipment']), 2)
        self.assertLessEqual(len(result['issues']), 2)
        self.assertEqual(result['sources']['pearlMap']['state'], 'truncated')
        self.assertFalse(result['pearls'][0]['equippedHeroIdsComplete'])

    def test_secret_fields_are_never_copied_and_input_is_unchanged(self):
        body = complete_role()
        body['roleToken'] = 'PRIVATE'
        body['session'] = {'secret': 'PRIVATE'}
        pearl = body['pearlMap']['5001']
        pearl.update(seed='PRIVATE', ext={'secret': 'PRIVATE'}, replace='PRIVATE', session='PRIVATE')
        pearl['tmpSlot']['ext'] = {'secret': 'PRIVATE'}
        body['heroes']['101']['equipment'] = {'PRIVATE': {'seed': 'PRIVATE'}}
        original = deepcopy(body)
        result = self.inspect(body)
        self.assertNotIn('PRIVATE', json.dumps(result, allow_nan=False))
        self.assertEqual(body, original)
        result['pearls'][0]['slotMap'][0]['attrNum'] = 999
        self.assertEqual(body, original)
        for invalid in ([], None, True, 'PRIVATE'):
            unknown = inspect_pearls(invalid, provider='cs')
            self.assertEqual(unknown['status'], 'unavailable')
            self.assertNotIn('PRIVATE', json.dumps(unknown))


if __name__ == '__main__':
    unittest.main()
