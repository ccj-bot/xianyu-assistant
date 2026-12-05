"""A fish schema difference must not hide the same role's bag and equipment."""
from pathlib import Path
import json
import sys
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from assets_task import inspect_assets


class PartialAssetTest(unittest.TestCase):
    def body(self):
        return {'role':{'roleId':42,'items':{'1001':{'itemId':1001,'quantity':99}},
            'heroes':{'101':{'heroId':101,'artifactId':-2,'pearlId':0,
                'equipment':{'1':{'equipId':5001,'quenches':{},'quenches2':{}}}}},
            'uKey':'NEVER_RETURN_ROLE_SECRET','auth':{'token':'NEVER_RETURN_ROLE_SECRET'}}}

    def test_unrecognized_fish_sentinel_preserves_bag_and_equipment(self):
        result=inspect_assets(self.body(),provider='cs',summary={'roleId':'42'},reference={})
        self.assertEqual(result['partialSections'],['fish'])
        self.assertEqual(result['items']['items'][0]['quantity'],99)
        self.assertEqual(result['refining']['rows'][0]['equipId'],5001)
        self.assertIsNone(result['fish']['books'])
        self.assertIsNone(result['fish']['equipment'])

    def test_failure_section_still_does_not_return_raw_role_or_exception(self):
        result=inspect_assets(self.body(),provider='wushuang',summary={'roleId':'42'},reference={})
        text=json.dumps(result)
        self.assertNotIn('NEVER_RETURN_ROLE_SECRET',text)
        self.assertNotIn('FishDataError',text)
        self.assertNotIn('artifactId.number',text)

    def test_known_other_sections_do_not_depend_on_optional_fish_maps(self):
        body=self.body();body['role']['heroes']['101']['artifactId']=0
        result=inspect_assets(body,provider='dream',summary={'roleId':'42'},reference={})
        self.assertEqual(result['partialSections'],[])
        self.assertEqual(result['items']['items'][0]['quantity'],99)
        self.assertIsNone(result['fish']['books'])


if __name__=='__main__':unittest.main()
