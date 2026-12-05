"""Pet projection stays within the existing asset-read pipeline."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from assets_task import inspect_assets


def pet_data():
    return {'pets': {'-1': {
        'uId': 'fixture-pet-1', 'petId': 101, 'level': 4, 'starId': 2,
        'isLocked': False, 'quenchId': 1,
        'quenches': {'0': {'hp': 100, 'color': 2, 'locked': False,
            'attrs': [{'attrId': 5, 'attrNum': 2 ** 53 + 7, 'newAttrNum': 2.5,
                       'seed': 'PRIVATE-PET-SEED'}]}},
        'seed': 'PRIVATE-PET-SEED',
    }}, 'quenchInfoMap': {'private': 'PRIVATE-PET-SEED'}}


class PetAssetTests(unittest.TestCase):
    def inspect(self, data, provider='cs'):
        body = {'role': {'roleId': 42, 'items': {'1001': {'itemId': 1001, 'quantity': 8}},
                         'petData': data}}
        before = deepcopy(body)
        result = inspect_assets(body, provider=provider, summary={'roleId': '42'}, reference={})
        self.assertEqual(body, before)
        return result

    def test_three_provider_asset_reads_include_bounded_pet_projection(self):
        for provider in ('cs', 'wushuang', 'dream'):
            with self.subTest(provider=provider):
                result = self.inspect(pet_data(), provider)
                self.assertEqual(result['pets']['provider'], provider)
                self.assertEqual(result['pets']['status'], 'known')
                self.assertEqual(result['pets']['currentPetUId'], 'fixture-pet-1')
                self.assertIsNone(result['pets']['pets'][0]['quality'])
                attr = result['pets']['pets'][0]['quenches'][0]['attrs'][0]
                self.assertEqual(attr['attrNum'], str(2 ** 53 + 7))
                self.assertNotIn('PRIVATE-PET-SEED', json.dumps(result))
                self.assertEqual(result['partialSections'], [])

    def test_malformed_pet_section_preserves_other_assets_and_marks_partial(self):
        result = self.inspect({'pets': False})
        self.assertIsNone(result['pets']['pets'])
        self.assertEqual(result['partialSections'], ['pets'])
        self.assertEqual(result['items']['items'][0]['quantity'], 8)

    def test_missing_pet_section_stays_unknown_without_downgrading_legacy_reads(self):
        result = inspect_assets({'role': {'roleId': 42}}, provider='cs',
                                summary={'roleId': '42'}, reference={})
        self.assertIsNone(result['pets']['pets'])
        self.assertEqual(result['pets']['status'], 'unknown')
        self.assertNotIn('pets', result['partialSections'])


if __name__ == '__main__':
    unittest.main()
