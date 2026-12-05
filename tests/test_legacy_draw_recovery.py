import unittest
from copy import deepcopy
from feature_run import FeatureStop
from legacy_draw_recovery import verify_lost_draw

class LostDrawTests(unittest.TestCase):
    def setUp(self):
        self.config={'LegacyConstant':{'createLegacyExp':100,'createLegacyConsume':{'value':200}},'LegacyConf':{'1':{'color':1},'607':{'color':7}}}
        self.ledger={'command':'legacy_create','params':{'num':10},'before':{'level':10,'exp':500,'dust':3000,'diamond':100},
            'progress':{'initial_uids':['old'],'created_uids':[],'target_draws':5,'best_quality':7,'schedule_id':11}}
        self.state={'scheduleId':11,'createLevelId':10,'exp':1500,'legacyStorage':{'old':{'legacyId':607,'scheduleId':11},**{str(i):{'legacyId':1,'scheduleId':11} for i in range(10)}}}
        self.role={'diamond':100,'items':{'37007':{'quantity':1000}}}
    def test_applied_batch_reconciles_without_replaying(self):
        result=verify_lost_draw(self.config,self.ledger,self.state,self.role)
        self.assertEqual(result['target_draws'],15);self.assertEqual(len(result['created_uids']),10);self.assertEqual(result['best_quality'],7)
    def test_unapplied_or_mismatched_batch_cannot_be_acknowledged(self):
        for field in ('dust','exp','uids','diamond'):
            state=deepcopy(self.state);role=deepcopy(self.role)
            if field=='dust':role['items']['37007']['quantity']=3000
            if field=='exp':state['exp']=500
            if field=='uids':state['legacyStorage'].pop('0')
            if field=='diamond':role['diamond']=99
            with self.subTest(field=field),self.assertRaises(FeatureStop):verify_lost_draw(self.config,self.ledger,state,role)
