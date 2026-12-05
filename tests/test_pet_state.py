"""Native-field fixture tests; no transport or live game access."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pet_state import MAX_ATTRIBUTES, MAX_PETS, MAX_QUENCHES, inspect_pets


def fixture():
    return {'role': {'roleId': 2 ** 63 + 5, 'petData': {'pets': {
        '-1': {'uId': 'pet-123', 'petId': 101, 'level': 9, 'starId': 1001,
               'isLocked': True, 'quenchId': 0, 'quenches': {
                   '0': {'hp': 33, 'color': 6, 'locked': False,
                         'attrs': [{'attrId': 100, 'attrNum': 1.5, 'newAttrNum': 2.5}]}}}}}}}


class PetStateTests(unittest.TestCase):
    def test_independently_supported_providers_extract_native_fields(self):
        for provider in ('cs', 'wushuang', 'dream'):
            with self.subTest(provider=provider):
                view = inspect_pets(fixture(), provider=provider)
                self.assertEqual(view['status'], 'known')
                self.assertEqual(view['roleId'], str(2 ** 63 + 5))
                self.assertEqual(view['currentPetUId'], 'pet-123')
                self.assertEqual(view['slotState'], 'known')
                row = view['pets'][0]
                self.assertEqual(row['slot'], '-1')
                self.assertEqual(row['petId'], '101')
                self.assertEqual(row['level'], 9)
                self.assertTrue(row['isLocked'])
                self.assertIsNone(row['quality'])
                self.assertEqual(row['quenches'][0]['attrs'][0]['newAttrNum'], 2.5)

    def test_missing_empty_and_explicit_equipped_empty_are_distinct(self):
        missing = inspect_pets({'roleId': 42}, provider='cs')
        self.assertIsNone(missing['pets'])
        self.assertEqual(missing['slotState'], 'unknown')
        for pets in ({}, {'-1': {'uId': '', 'petId': 0}}):
            view = inspect_pets({'roleId': 42, 'petData': {'pets': pets}}, provider='cs')
            self.assertEqual(view['status'], 'known')
            self.assertEqual(view['pets'], [])
            self.assertEqual(view['slotState'], 'none')
            self.assertIsNone(view['currentPetUId'])

    def test_bad_fields_stay_unknown_without_dropping_neighbor_fields(self):
        body = fixture()
        pet = body['role']['petData']['pets']['-1']
        pet.update(level=True, starId=-5, isLocked='false', petId=2.5)
        pet['quenches']['0'].update(hp=float('nan'), locked=1)
        view = inspect_pets(body, provider='cs')
        self.assertEqual(view['status'], 'partial')
        row = view['pets'][0]
        for key in ('level', 'starId', 'isLocked', 'petId'):
            self.assertIsNone(row[key])
        self.assertEqual(row['uId'], 'pet-123')
        self.assertIsNone(row['quenches'][0]['hp'])
        self.assertEqual(row['quenches'][0]['color'], 6)
        json.dumps(view, allow_nan=False)

    def test_unknown_provider_and_unbound_role_are_not_adapted(self):
        with self.assertRaisesRegex(ValueError, 'provider_unsupported'):
            inspect_pets(fixture(), provider='unknown')
        body = fixture()
        body['role']['roleId'] = True
        view = inspect_pets(body, provider='cs')
        self.assertIsNone(view['pets'])

    def test_no_private_fields_temporary_plans_or_quality_guesses_escape(self):
        body = fixture()
        pet = body['role']['petData']['pets']['-1']
        pet.update(secret='PRIVATE_SENTINEL', seed='PRIVATE_SENTINEL', quality=9,
                   quenchInfoMap={'PRIVATE_SENTINEL': {}}, tmpQuenches='PRIVATE_SENTINEL')
        body['role']['credentials'] = 'PRIVATE_SENTINEL'
        before = deepcopy(body)
        view = inspect_pets(body, provider='dream')
        self.assertEqual(body, before)
        self.assertNotIn('PRIVATE_SENTINEL', json.dumps(view))
        self.assertNotIn('quenchInfoMap', view['pets'][0])
        self.assertIsNone(view['pets'][0]['quality'])

    def test_limits_bound_every_nested_collection(self):
        body = fixture()
        pet = body['role']['petData']['pets']['-1']
        attr = pet['quenches']['0']['attrs'][0]
        pet['quenches']['0']['attrs'] = [attr] * (MAX_ATTRIBUTES + 10)
        quench = pet['quenches']['0']
        pet['quenches'] = {str(i): quench for i in range(MAX_QUENCHES + 10)}
        body['role']['petData']['pets'] = {str(i): pet for i in range(MAX_PETS + 10)}
        view = inspect_pets(body, provider='cs')
        self.assertTrue(view['limits']['truncated'])
        self.assertEqual(len(view['pets']), MAX_PETS)
        self.assertEqual(len(view['pets'][0]['quenches']), MAX_QUENCHES)
        self.assertEqual(len(view['pets'][0]['quenches'][0]['attrs']), MAX_ATTRIBUTES)
        self.assertLessEqual(len(view['issues']), 512)

    def test_duplicate_slots_long_uid_and_ids_do_not_leak_or_lose_precision(self):
        body = fixture()
        pets = body['role']['petData']['pets']
        pets[-1] = deepcopy(pets['-1'])
        duplicate = inspect_pets(body, provider='cs')
        self.assertEqual(duplicate['pets'], [])
        self.assertEqual(duplicate['slotState'], 'unknown')
        body = fixture()
        pet = body['role']['petData']['pets']['-1']
        pet['uId'] = 'X' * 129
        pet['petId'] = 2 ** 64
        pet['quenches']['0']['attrs'][0]['newAttrNum'] = 2 ** 63
        view = inspect_pets(body, provider='cs')
        self.assertIsNone(view['currentPetUId'])
        self.assertIsNone(view['pets'][0]['petId'])
        self.assertEqual(view['pets'][0]['quenches'][0]['attrs'][0]['newAttrNum'], str(2 ** 63))


if __name__ == '__main__':
    unittest.main()
