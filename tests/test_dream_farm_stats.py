import json,tempfile,unittest
from storage import Store
from dream_farm_stats import region_stats

class RegionStatsTests(unittest.TestCase):
 def setUp(self):
  self.temp=tempfile.TemporaryDirectory();self.store=Store(self.temp.name)
 def tearDown(self):self.store.db.close();self.temp.cleanup()
 def test_queued_slots_are_not_registered_and_merged_regions_stay_distinct(self):
  self.store.set_setting('dreamFarmRegions',[{'regionId':26501,'serverName':'梦想1区'},{'regionId':27001,'serverName':'梦想2区'}])
  self.store.set_setting('dreamFarmBatch:x',{'id':'x','regionId':27001,'count':20,'registered':1,'state':'registering','slots':[{'accountId':'new'}]})
  accounts=[{'id':'old','game':'梦想','label':'old','summary':{'serverId':26501,'roleId':'1'}},
            {'id':'new','game':'梦想','label':'new','summary':{'serverId':26501,'regionId':27001,'roleId':'2'}},
            {'id':'other','game':'创世','label':'other','summary':{'serverId':26501,'roleId':'3'}}]
  self.store.set_setting('dreamFarm:old',{'state':'complete','step':8,'enabled':False})
  self.store.set_setting('dreamFarm:new',{'state':'waiting','step':2,'enabled':True,'requestedRegionId':27001})
  self.store.set_setting('cultivation:old',{'keptRareCount':1,'keptRares':[{'legacyId':607,'name':'rare','count':1}]})
  rows=region_stats(self.store,accounts)['regions'];self.assertEqual(len(rows),2)
  self.assertEqual((rows[0]['existing'],rows[0]['rareTotal'],rows[0]['passed']),(1,1,1))
  self.assertEqual((rows[1]['planned'],rows[1]['registered'],rows[1]['pendingRegistration'],rows[1]['existing']),(20,1,19,0))
  self.assertEqual(rows[1]['accounts'][0]['accountId'],'new')
 def test_empty_rare_inventory_does_not_count_historical_success(self):
  self.store.set_setting('dreamFarm:a',{'state':'complete','step':8,'enabled':False})
  self.store.set_setting('cultivation:a',{'bestQuality':7,'keptRareCount':0,'keptRareNames':[]})
  result=region_stats(self.store,[{'id':'a','game':'梦想','label':'a','summary':{'serverId':26501}}])
  self.assertEqual(result['regions'][0]['rareTotal'],0)
