import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lineup_state import inspect_lineup, preview_from_lineup
from lineup_service import lineup_view,save_lineup_preview


class LineupStateTest(unittest.TestCase):
    def body(self):
        return {'role': {'roleId': 42, 'serverId': 7,
            'battleTeam': {'0': {'heroId': 101, 'uiOnly': 'front'}, '1': 102, '2': None},
            'heroes': {'101': {'heroId': 101, 'artifactId': 1101, 'pearlId': 5001,
                               'toyId': 9001, 'skillBallId': 9101,
                               'equipment': {'1': {'equipId': 501}, '2': {'equipId': 502}},
                               'privateNote': 'kept'},
                       '102': {'heroId': 102, 'artifactId': 0, 'pearlId': 0}}}}

    def test_extracts_bound_slots_without_raw_credentials(self):
        result = inspect_lineup(self.body(), provider='dream', summary={'roleId': '42', 'serverId': 7})
        self.assertEqual(result['status'], 'known')
        self.assertEqual(result['binding'], {'roleId': '42', 'serverId': 7, 'sessionProvider': 'dream'})
        self.assertEqual(result['slots'][0]['heroId'], '101')
        self.assertEqual(result['slots'][0]['artifactId'], '1101')
        self.assertEqual(result['slots'][0]['equipmentIds'], ['501', '502'])
        self.assertNotIn('extra', result['slots'][0])
        self.assertNotIn('privateNote', json.dumps(result))
        self.assertNotIn('password', json.dumps(result))

    def test_missing_team_is_explicitly_unknown(self):
        result = inspect_lineup({'role': {'roleId': 42, 'heroes': {}}},
                                provider='cs', summary={'roleId': '42'})
        self.assertEqual(result['status'], 'unknown')
        self.assertIsNone(result['slotCount'])

    def test_ambiguous_slots_or_heroes_do_not_make_a_known_lineup(self):
        for team in ({'00': 101}, {'0': 101, 0: 102}, {'0': False},
                     {'0': 0.0}, {'0': 101, '1': 101}, [101]):
            body = self.body()
            body['role']['battleTeam'] = team
            with self.subTest(team=team):
                self.assertEqual(inspect_lineup(body, provider='cs', summary={'roleId': '42'})['status'], 'unknown')

    def test_numeric_hero_map_keys_work_and_conflicting_identity_is_unknown(self):
        body = self.body()
        body['role']['heroes'] = {101: body['role']['heroes']['101']}
        result = inspect_lineup(body, provider='cs', summary={'roleId': '42'})
        self.assertEqual(result['slots'][0]['artifactId'], '1101')
        body['role']['heroes'][101]['heroId'] = 102
        result = inspect_lineup(body, provider='cs', summary={'roleId': '42'})
        self.assertIsNone(result['slots'][0]['artifactId'])

    def test_team_shape_is_strict_and_private_fields_are_dropped(self):
        malformed=self.body(); malformed['role']['battleTeam']={'0':101,'5':102}
        self.assertEqual(inspect_lineup(malformed,provider='cs',summary={'roleId':'42'})['status'],'unknown')
        malformed['role']['battleTeam']={'0':{'heroId':101,'password':'secret'}}
        result=inspect_lineup(malformed,provider='cs',summary={'roleId':'42'})
        self.assertNotIn('password',json.dumps(result))
        for value in (True, 1.0, '1', 0, 6):
            with self.assertRaises(ValueError): preview_from_lineup({'status':'known','slots':[]},account_id='a',name='队',index=value)

    def test_preview_is_local_and_keeps_binding(self):
        lineup = inspect_lineup(self.body(), provider='cs', summary={'roleId': '42', 'serverId': 7})
        preview = preview_from_lineup(lineup, account_id='a1', name='主队', index=2)
        self.assertEqual(preview['accountId'], 'a1')
        self.assertEqual(preview['index'], 2)
        self.assertEqual(preview['binding']['roleId'], '42')
        self.assertTrue(preview['readOnly'])
        self.assertIn('不会调用游戏阵容保存', preview['scope'])

    def test_invalid_preview_requires_known_lineup(self):
        with self.assertRaises(ValueError):
            preview_from_lineup({'status': 'unknown'}, account_id='a1', name='主队', index=1)

    def test_service_checks_role_provider_and_server_for_reads_and_saves(self):
        lineup=inspect_lineup(self.body(),provider='cs',summary={'roleId':'42','serverId':7})
        account={'id':'a1','game':'创世','state':'verified',
                 'summary':{'roleId':'42','serverId':7,'sessionProvider':'cs'}}
        class MemoryStore:
            def __init__(self):self.saved={}
            def accounts(self):return [account]
            def setting(self,key,default=None):return {'lineup':lineup} if key=='assets:a1' else self.saved.get(key,default)
            def set_setting(self,key,value):self.saved[key]=value
            def log(self,*args):pass
        store=MemoryStore()
        self.assertEqual(lineup_view(store,'a1')['binding']['roleId'],'42')
        self.assertEqual(save_lineup_preview(store,'a1',name='主队',index=1)['accountId'],'a1')
        save_lineup_preview(store,'a1',name='二队',index=2)
        self.assertEqual(set(store.saved['lineupPreview:a1']),{'1','2'})
        for field,value in (('roleId','43'),('serverId',8),('sessionProvider','dream')):
            old=lineup['binding'][field];lineup['binding'][field]=value
            for action in (lambda:lineup_view(store,'a1'),lambda:save_lineup_preview(store,'a1',name='主队',index=1)):
                with self.assertRaises(ValueError):action()
            lineup['binding'][field]=old


if __name__ == '__main__':
    unittest.main()
