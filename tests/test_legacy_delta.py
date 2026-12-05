from copy import deepcopy
import unittest
from feature_run import FeatureStop
from legacy_draw_state import reconcile,materials
from legacy_draw_config import packaged_legacy_config

def item(uid):
    return {'uId':uid,'legacyId':1,'scheduleId':11,'isLocked':False,'max':False,'fS':False}

class LegacyDeltaTest(unittest.TestCase):
    def setUp(self):
        self.config=packaged_legacy_config()['config']
        self.before={'scheduleId':11,'exp':1000,'createLevelId':1,'createLevelEndTime':0,'usedUId':'','legacyStorage':{'old':item('old')}}
        self.after=deepcopy(self.before)
        self.after['exp']=1100;self.after['legacyStorage']['new']=item('new')
        self.stock={'diamond':10000,'items':{37007:4000}}
        self.after_stock={'diamond':10000,'items':{37007:3800}}
        self.receipt={'uIds':['new'],'roleLegacy':{'exp':1100,'legacyStorage':{'new':item('new')}}}
    def check_receipt(self,receipt):
        return reconcile(self.config,'legacy_create',{'num':1},self.before,self.stock,receipt,self.after,self.after_stock,'42',1)
    def test_delta_and_full_snapshot_both_bind_existing_inventory(self):
        self.assertEqual(('new',),self.check_receipt(self.receipt))
        self.assertEqual(('new',),self.check_receipt({'uIds':['new'],'roleLegacy':self.after}))
    def test_conflicting_patch_uid_old_item_and_cost_still_rejected(self):
        for mutate in (
                lambda r:r['roleLegacy'].update(scheduleId=12),
                lambda r:r['roleLegacy'].update(exp=9999),
                lambda r:r.update(uIds=['other']),
                lambda r:r['roleLegacy']['legacyStorage'].update(old=None),
                lambda r:r['roleLegacy']['legacyStorage']['new'].update(uId='other'),
                lambda r:r.pop('roleLegacy')):
            receipt=deepcopy(self.receipt);mutate(receipt)
            with self.assertRaises(FeatureStop):self.check_receipt(receipt)
        self.after_stock['items'][37007]=3799
        with self.assertRaises(FeatureStop):self.check_receipt(self.receipt)
    def test_full_inventory_missing_unowned_dust_is_zero_but_malformed_is_unknown(self):
        body={'role':{'roleId':42,'serverId':1,'diamond':1000,'items':{}}}
        self.assertEqual(0,materials(body,'dream','42',1)['items'][37007])
        del body['role']['items']
        with self.assertRaises(Exception):materials(body,'dream','42',1)
    def test_server_can_complete_upgrade_immediately_without_diamond_speedup(self):
        before=deepcopy(self.before);before['exp']=2000
        after=deepcopy(before);after.update(createLevelId=2,exp=1000)
        receipt={'roleLegacy':{'createLevelId':2,'exp':1000}}
        self.assertEqual((),reconcile(self.config,'legacy_upgradecreatelevel',{},before,self.stock,receipt,after,self.stock,'42',1))
        wrong=deepcopy(after);wrong['createLevelId']=3
        with self.assertRaises(FeatureStop):reconcile(self.config,'legacy_upgradecreatelevel',{},before,self.stock,receipt,wrong,self.stock,'42',1)
