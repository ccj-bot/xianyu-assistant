"""Comparison is pure and conservative about unavailable observations."""
from copy import deepcopy
from pathlib import Path
import sys
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from lineup_compare import compare_lineups
from lineup_state import inspect_lineup,preview_from_lineup


class LineupComparisonTests(unittest.TestCase):
    def row(self, hero='101', **changes):
        return {'position':1,'slotState':'occupied','heroId':hero,'artifactId':'1101',
                'pearlId':'5001','toyId':None,'skillBallId':None,'equipmentIds':['501'],**changes}

    def compare(self,current,preview):
        return compare_lineups({'status':'known','slots':current},{'slots':preview})['slots'][0]

    def test_missing_position_does_not_mean_empty(self):
        result=self.compare([], [self.row()])
        self.assertEqual(result['current']['state'],'not_returned')
        self.assertEqual(result['status'],'unknown')

    def test_explicit_empty_is_different_from_occupied_but_fields_stay_unknown(self):
        empty={'position':1,'slotState':'empty','heroId':None}
        result=self.compare([empty],[self.row()])
        self.assertEqual(result['current']['state'],'empty')
        self.assertEqual(result['status'],'changed')
        self.assertTrue(all(value['status']=='unknown' for value in result['fields'].values()))
        self.assertEqual(self.compare([empty],[empty])['status'],'same')

    def test_legacy_null_hero_without_empty_marker_remains_unknown(self):
        self.assertEqual(self.compare([{'position':1,'heroId':None}],[self.row()])['status'],'unknown')

    def test_none_equipment_and_items_are_unknown_not_removed(self):
        result=self.compare([self.row(artifactId=None,equipmentIds=None)],[self.row()])
        self.assertEqual(result['fields']['artifactId']['status'],'unknown')
        self.assertEqual(result['fields']['equipmentIds']['status'],'unknown')
        self.assertEqual(result['status'],'partial')

    def test_changed_known_fields_and_same_known_fields_are_separate(self):
        result=self.compare([self.row(artifactId='1102')],[self.row()])
        self.assertEqual(result['fields']['artifactId']['status'],'changed')
        self.assertEqual(result['fields']['heroId']['status'],'same')
        self.assertEqual(result['status'],'changed')

    def test_parser_and_preview_preserve_explicit_empty_marker(self):
        lineup=inspect_lineup({'role':{'roleId':42,'battleTeam':{'0':None,'1':0}}},
                              provider='cs',summary={'roleId':'42'})
        self.assertEqual([row['slotState'] for row in lineup['slots']],['empty','empty'])
        self.assertTrue(all(row['slotState']=='empty' for row in preview_from_lineup(lineup,account_id='a',index=1,name='队')['slots']))

    def test_comparison_is_pure_and_has_five_positions(self):
        current={'status':'known','slots':[self.row()]};preview={'slots':[self.row()]}
        before=deepcopy((current,preview));result=compare_lineups(current,preview)
        self.assertEqual((current,preview),before)
        self.assertEqual([row['position'] for row in result['slots']],[1,2,3,4,5])

    def test_unknown_current_snapshot_cannot_reuse_old_rows(self):
        result=compare_lineups({'status':'unknown','slots':[self.row()]},{'slots':[self.row()]})
        self.assertEqual(result['slots'][0]['current']['state'],'not_returned')
        self.assertEqual(result['changedSlots'],[])

    def test_equipment_list_order_is_not_a_change(self):
        result=self.compare([self.row(equipmentIds=['502','501'])],[self.row(equipmentIds=['501','502'])])
        self.assertEqual(result['fields']['equipmentIds']['status'],'same')

    def test_malformed_equipment_observation_cannot_imply_removal(self):
        body = {'role': {'roleId': 42, 'battleTeam': {'0': 101},
                         'heroes': {'101': {'heroId': 101, 'equipment': {'1': {'equipId': 501}}}}}}
        before = inspect_lineup(body, provider='cs', summary={'roleId': '42'})
        preview = preview_from_lineup(before, account_id='a', index=1, name='队')
        for equipment in ({'1': {}}, {'1': None}, {'1': {'equipId': False}},
                          {'1': {'equipId': 501}, '2': {'unrecognized': 502}}):
            with self.subTest(equipment=equipment):
                body['role']['heroes']['101']['equipment'] = equipment
                current = inspect_lineup(body, provider='cs', summary={'roleId': '42'})
                result = compare_lineups(current, preview)['slots'][0]
                self.assertIsNone(current['slots'][0]['equipmentIds'])
                self.assertEqual(result['fields']['equipmentIds']['status'], 'unknown')
                self.assertNotEqual(result['status'], 'changed')
        body['role']['heroes']['101']['equipment'] = {}
        empty = inspect_lineup(body, provider='cs', summary={'roleId': '42'})
        self.assertEqual(empty['slots'][0]['equipmentIds'], [])
        self.assertEqual(compare_lineups(empty, preview)['slots'][0]['fields']['equipmentIds']['status'], 'changed')


if __name__=='__main__':unittest.main()
