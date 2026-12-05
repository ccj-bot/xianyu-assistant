import copy,json,unittest
from pathlib import Path
from unittest.mock import AsyncMock,Mock
from bootstrap_inventory_cycle import inventory_plan,inventory_step,validate_inventory_command
from feature_run import FeatureStop
from game_client import GameError
from bootstrap_inventory import verify_pet_talent_gain

TABLES=json.loads(Path(__file__).resolve().parents[1].joinpath('bootstrap_inventory_config22703.json').read_text())
def pet_role():
 return {'diamond':100000,'gold':0,'items':{'15001':{'quantity':1000}},'petData':{'pets':{'-1':{'petId':701,'uId':'abc','level':1,'exp':0}},'books':{'701':1},'bookReward':{'701':1},'bookAttr':{'3':10000000}}}

class InventoryTests(unittest.IsolatedAsyncioTestCase):
 def test_server_partial_batch_is_verified_at_material_exhaustion(self):
  before=pet_role();pet=before['petData']['pets']['-1'];pet.update(talentId=1001,starId=1001,talentAttack=0,talentHp=0)
  before['items']['15003']={'quantity':250};before['items']['15004']={'quantity':0}
  after=copy.deepcopy(before);after['items']['15003']['quantity']=10;after['petData']['pets']['-1']['talentHp']=480000
  receipt={'attr':2,'multi':20,'batchCount':2,'full':False,'role':copy.deepcopy(after)}
  self.assertEqual(verify_pet_talent_gain(before,after,receipt,TABLES['base'])['mode'],'server_partial_batch')
  receipt['full']=True;self.assertIsNone(verify_pet_talent_gain(before,after,receipt,TABLES['base']))
 async def test_plan_uses_fresh_pet_uid_and_material_without_mutation(self):
  role=pet_role();before=copy.deepcopy(role);step=await inventory_plan(role,TABLES)
  self.assertEqual(step.command,'pet_useexpitem');self.assertEqual(step.params['slotUId'],{'slot':-1,'uId':'abc'});self.assertEqual(role,before)
 async def test_no_pet_material_moves_on_to_book_reward(self):
  role=pet_role();role['items']={};role['petData']['bookReward']['701']=0
  self.assertEqual((await inventory_plan(role,TABLES)).command,'pet_claimbookreward')
 async def test_one_verified_operation_returns_to_outer_budget_loop(self):
  before=pet_role();step=await inventory_plan(before,TABLES);cost=step.cost['quantity'];after=copy.deepcopy(before)
  threshold=TABLES['base']['PetLevelConf']['1']['levelUpConsumeExp'];after['items']['15001']['quantity']-=cost
  pet=after['petData']['pets']['-1'];pet['level']=2 if cost==threshold else 1;pet['exp']=0 if cost==threshold else cost
  run=Mock();run.options={'maxDiamondSpend':100,'diamondReserve':70000};run.progress={'diamondSpent':0};run.snapshot=AsyncMock(return_value=after)
  run.runner.store.db.execute.return_value.fetchone.return_value=(0,'main','')
  async def write(command,params,verify):return await verify({})
  run.write=AsyncMock(side_effect=write)
  value,changed=await inventory_step(run,before,TABLES)
  self.assertTrue(changed);self.assertEqual(value,after);self.assertEqual(run.write.await_count,1)
 async def test_wrong_inventory_delta_keeps_transition_unconfirmed(self):
  role=pet_role();run=Mock();run.options={'maxDiamondSpend':100,'diamondReserve':70000};run.progress={'diamondSpent':0};run.snapshot=AsyncMock(return_value=role)
  run.runner.store.db.execute.return_value.fetchone.return_value=(0,'main','')
  async def write(command,params,verify):return await verify({})
  run.write=AsyncMock(side_effect=write)
  with self.assertRaises(FeatureStop):await inventory_step(run,role,TABLES)
 def test_inventory_commands_do_not_allow_pearls_or_arbitrary_fish(self):
  validate_inventory_command('artifact_load',{'heroId':111,'itemId':12095,'targetHeroId':-1,'pearlId':0})
  for params in ({'heroId':111,'itemId':12095,'targetHeroId':-1,'pearlId':1},{'heroId':111,'itemId':14105,'targetHeroId':-1,'pearlId':0}):
   with self.assertRaises(GameError):validate_inventory_command('artifact_load',params)
