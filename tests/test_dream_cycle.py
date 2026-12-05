import copy
import unittest
from unittest.mock import AsyncMock,Mock,patch
from dream_cycle import resource_step, cycle_options, reward_delta
from dream_cycle import CycleRun
from feature_run import FeatureStop
from game_client import GameError

NOW=1793123000
def tables():
 return {'ActFestivalConf':{'2609191':{'id':2609191,'start':NOW-1000000,'end':NOW+100000,'itemId':5282,'parameters':[0,0,80]}},
 'BattlePassMissionConf':{'1':{'id':1,'actId':2609191,'completeValue':10,'expPoints':300}},
 'BattlePassConf':{str(i):{'id':100+i,'actId':2609191,'level':i,'exp':i*1000,'freeReward':[{'type':3,'itemId':1003,'value':2000}]} for i in range(1,81)},
 'ItemConf':{'5282':{'price':5}}}
def role():return {'power':1,'gold':0,'diamond':1000000,'items':{},'tower':{'id':0,'energy':0,'reward':{}}}
def activity():return {'warOrderActivityInfo':{'2609191':{'complete':{},'taskClaimed':{},'rewardClaimed':{},'purchased':False}}}

class CycleTests(unittest.TestCase):
 def plan(self,r=None,a=None,t=None,progress=None,now=NOW):
  return resource_step(r or role(),a or activity(),t or tables(),now,cycle_options({}),progress or {})
 def test_completed_task_is_claimed_before_spending(self):
  a=activity();a['warOrderActivityInfo']['2609191']['complete']['1']=10
  step=self.plan(a=a);self.assertEqual(step['params'],{'actId':2609191,'missionId':1})
 def test_claimed_task_does_not_repeat(self):
  a=activity();a['warOrderActivityInfo']['2609191'].update(complete={'1':10},taskClaimed={'1':1})
  self.assertEqual(self.plan(a=a)['command'],'system_buyitem')
 def test_earned_reward_precedes_pass_purchase(self):
  r=role();r['items']['5282']={'quantity':1000}
  self.assertEqual(self.plan(r=r)['command'],'activity_warorderrewardclaim')
 def test_current_pass_buys_exact_next_ten_levels(self):
  step=self.plan();self.assertEqual(step['params'],{'itemId':5282,'buyNum':10,'chargeMode':'wz_diamond_634'});self.assertEqual(step['cost'],2000);self.assertEqual(step['gain'],10000)
 def test_regular_pass_caps_each_purchase_to_native_limit(self):
  t=tables();t['ActFestivalConf']['2609191']['itemId']=5065;t['ItemConf']['5065']={'price':1}
  step=self.plan(t=t);self.assertEqual(step['params'],{'itemId':5065,'buyNum':9999});self.assertEqual(step['gain'],9999)
 def test_rejected_pass_is_skipped_but_other_active_pass_can_buy(self):
  a=activity();a['warOrderActivityInfo']['2609192']=copy.deepcopy(a['warOrderActivityInfo']['2609191'])
  t=tables();t['ActFestivalConf']['2609192']={**t['ActFestivalConf']['2609191'],'id':2609192,'itemId':5065};t['ItemConf']['5065']={'price':1}
  for r in list(t['BattlePassConf'].values()):t['BattlePassConf']['b'+str(r['id'])]={**r,'id':r['id']+1000,'actId':2609192}
  self.assertEqual(self.plan(a=a,t=t,progress={'blockedPassPurchases':['2609191']})['params']['itemId'],5065)
 def test_skipped_purchase_still_allows_earned_reward(self):
  r=role();r['items']['5282']={'quantity':1000}
  self.assertEqual(self.plan(r=r,progress={'blockedPassPurchases':['2609191']})['command'],'activity_warorderrewardclaim')
 def test_reinvestment_does_not_reset_diamond_budget(self):
  self.assertIsNone(self.plan(progress={'diamondSpent':498001}))
  r=role();r['diamond']=71999;self.assertIsNone(self.plan(r=r))
 def test_expired_event_never_claimed_or_purchased(self):
  self.assertIsNone(self.plan(now=NOW+200000))
 def test_finished_pass_does_not_repeat_purchase(self):
  r=role();r['items']['5282']={'quantity':80000};a=activity();a['warOrderActivityInfo']['2609191']['rewardClaimed']={str(100+i):1 for i in range(1,81)}
  self.assertIsNone(self.plan(r=r,a=a))
 def test_lost_tower_retries_after_strength_changes(self):
  r=role();r['tower']['energy']=10
  self.assertNotEqual(self.plan(r=r,progress={'towerLostAtPower':1})['command'],'fight_starttower')
  r['power']=2;self.assertEqual(self.plan(r=r,progress={'towerLostAtPower':1})['command'],'fight_starttower')
 def test_old_free_chests_and_hammers_are_used_before_spending(self):
  r=role();r['items']['6001']={'quantity':20}
  self.assertEqual(self.plan(r=r)['params'],{'itemId':6001,'number':10,'index':0})
 def test_reward_requires_exact_currency_and_material_changes(self):
  a=role();b=copy.deepcopy(a);b['gold']=10;b['items']['1003']={'quantity':20}
  rewards=[{'type':1,'value':10},{'type':3,'itemId':1003,'value':20}]
  self.assertTrue(reward_delta(a,b,rewards));b['diamond']-=1;self.assertFalse(reward_delta(a,b,rewards))

class CycleExecutionTests(unittest.IsolatedAsyncioTestCase):
 async def scenario(self,error):
  run=CycleRun.__new__(CycleRun);run.provider='dream';run.account_id='test';run.job_id='job'
  run.options=cycle_options({'maxActions':3,'maxPointsSpend':0})
  run.progress={'diamondSpent':0,'pointsSpent':0,'resourceActions':0,'towerBattles':10,'blockedPassPurchases':[]}
  run.ensure_clear=Mock();run.snapshot=AsyncMock(return_value=role());run.checkpoint=AsyncMock();run.checkpoint_reason=Mock(return_value=None);run.publish=Mock()
  run.runner=Mock();run.runner.store.setting.return_value=[]
  run.client=Mock();run.client.server_time_ms=NOW*1000;run.client.request=AsyncMock(return_value=activity())
  run.write=AsyncMock(side_effect=error)
  with patch('dream_cycle.verified_bootstrap_config',new=AsyncMock(return_value={})),patch('dream_cycle.next_growth_step',return_value=None),patch('dream_cycle.inventory_step',new=AsyncMock(return_value=(role(),False))),patch('dream_cycle.growth_stop_reason',return_value='materials'),patch('dream_cycle.json.loads',side_effect=[{'tables':tables()},{}]):
   try:await run.work()
   except (FeatureStop,GameError) as exc:return run,exc
  self.fail('Expected a bounded stop')
 async def test_definite_refusal_continues_without_repeating_same_purchase(self):
  run,error=await self.scenario(GameError('rejected'))
  self.assertEqual(error.reason,'cycle_resources');self.assertEqual(run.progress['blockedPassPurchases'],['2609191']);self.assertEqual(run.write.await_count,1)
 async def test_unknown_result_is_not_skipped_or_retried(self):
  run,error=await self.scenario(GameError('uncertain'))
  self.assertEqual(error.kind,'uncertain');self.assertEqual(run.progress['blockedPassPurchases'],[]);self.assertEqual(run.write.await_count,1)

if __name__=='__main__':unittest.main()
