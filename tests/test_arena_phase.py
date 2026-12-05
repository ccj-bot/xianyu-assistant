"""Server acknowledgement drives arena availability, without local phase guesses."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from arena_phase import parse_arena_phase
from game_client import GameError

def response(phases=None):
    return {'areaArena':{'roleId':42,'phaseInfo':{} if phases is None else phases},'isNewPhase':False}

class ArenaPhaseTests(unittest.TestCase):
    def parse(self,body,**kwargs):
        return parse_arena_phase(body,own_role_id='42',**kwargs)
    def test_successful_acknowledgement_does_not_claim_weekly_registration(self):
        view=self.parse(response({'261019':{'phase':'261019'}}))
        self.assertTrue(view['synchronized'])
        self.assertEqual(view['scope'],'server_acknowledgement')
        self.assertEqual(view['phaseKeys'],['261019'])
        self.assertNotIn('signedUp',view)
        self.assertNotIn('weekKey',view)
    def test_beginner_old_empty_and_unknown_keys_do_not_add_eligibility_restrictions(self):
        for phases in ({'beginner':{}},{'260101':{}},{},{'server-defined':{'phase':123}}):
            with self.subTest(phases=phases):
                self.assertTrue(self.parse(response(phases))['synchronized'])
    def test_new_phase_is_presentation_only(self):
        body=response();body['isNewPhase']=True
        self.assertTrue(self.parse(body)['synchronized'])
        self.assertTrue(self.parse(body)['isNewPhase'])
    def test_missing_optional_wire_fields_are_not_a_false_failure(self):
        for body in ({},{'areaArena':{}},{'areaArena':{'roleId':0}}, {'areaArena':{'phaseInfo':{}}}):
            with self.subTest(body=body):
                self.assertTrue(self.parse(body)['synchronized'])
                self.assertIsNone(self.parse(body)['isNewPhase'])
    def test_explicit_wrong_role_is_rejected(self):
        for role in (True,False,-1,43,'invalid'):
            body=response();body['areaArena']['roleId']=role
            with self.subTest(role=role),self.assertRaises(GameError):self.parse(body)
        for own in (None,False,0,-1):
            with self.assertRaises(GameError):parse_arena_phase(response(),own_role_id=own)
    def test_unusable_response_structure_is_rejected(self):
        for body in (None,[],{'areaArena':[]}):
            with self.subTest(body=body),self.assertRaises(GameError):self.parse(body)
    def test_phase_clock_is_not_used_to_guess_registration(self):
        for stamp in (None,0,True,'not-a-clock',10**100):
            self.assertTrue(self.parse(response(),server_time_ms=stamp)['synchronized'])
    def test_only_allowlisted_summary_is_returned_without_mutation(self):
        body=response({'beginner':{'seed':'PRIVATE_SENTINEL'}})
        body['token']='PRIVATE_SENTINEL';before=deepcopy(body)
        view=self.parse(body)
        self.assertEqual(body,before)
        self.assertNotIn('PRIVATE_SENTINEL',json.dumps(view))

if __name__=='__main__':unittest.main()
