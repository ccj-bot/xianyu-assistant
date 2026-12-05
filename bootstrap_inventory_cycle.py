"""Select one verified pet/fish/crystal operation for the shared growth loop."""
import inspect
import asyncio
import json
from pathlib import Path
import re

import bootstrap_inventory as inv
from feature_run import FeatureStop
from game_client import GameError
from storage import protect

INVENTORY_COMMANDS=frozenset({'pet_load','pet_useexpitem','pet_activatebook',
 'pet_claimbookreward','pet_quenchtalent','pet_upgradetalent',
 'artifact_load','artifact_upgradestar','trump_upgrade'})

async def save_private_evidence(path,evidence):
 temporary=path.with_suffix('.tmp')
 raw=protect(json.dumps(evidence).encode())
 for attempt in range(4):
  try:
   temporary.write_bytes(raw);temporary.replace(path);return
  except PermissionError:
   if attempt==3:raise
   # Windows file scanners can briefly hold a just-written file. Retry only
   # local persistence; never repeat the game request that produced it.
   await asyncio.sleep(.05*(attempt+1))

def validate_inventory_command(command,params):
 valid=False
 if type(params) is not dict:raise GameError('unsupported_parameters')
 if command=='item_openpack':
  valid=set(params)=={'itemId','number','index'} and all(type(v) is int for v in params.values()) and (params['itemId'],params['number'],params['index']) in ((37022,1,0),(3506,1,8),(3506,1,6),(3506,1,14))
 elif command.startswith('pet_') and command in INVENTORY_COMMANDS:
  if command in ('pet_activatebook','pet_claimbookreward'):
   valid=params=={'petId':701} and type(params['petId']) is int
  else:
   uid=params.get('slotUId');keys={'slotUId','isOneClick'} if command=='pet_useexpitem' else {'slotUId'}
   valid=set(params)==keys and type(uid) is dict and set(uid)=={'slot','uId'} and type(uid['slot']) is int and (1 if command=='pet_load' else -1)<=uid['slot']<=256 and type(uid['uId']) is str and re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}',uid['uId']) is not None and (command!='pet_useexpitem' or params['isOneClick'] is True)
 elif command=='artifact_load':
  targets={h:r[1] for h,r in {**inv.FISH_CHOICES,**inv.ORANGE_FISH_CHOICES}.items()}
  valid=set(params)=={'heroId','itemId','targetHeroId','pearlId'} and all(type(v) is int for v in params.values()) and params['heroId'] in targets and params['itemId']==targets[params['heroId']] and params['targetHeroId']==-1 and params['pearlId']==0
 elif command=='artifact_upgradestar':
  valid=set(params)=={'heroId','itemId'} and all(type(v) is int for v in params.values()) and params['heroId']==-1 and params['itemId'] in (*range(14101,14105),*range(14121,14125))
 elif command=='trump_upgrade':
  valid=set(params)=={'heroId','isLocked','isTrans'} and type(params['heroId']) is int and params['heroId'] in inv.TANKS and type(params['isLocked']) is bool and params['isTrans'] is False
 if not valid:raise GameError('unsupported_parameters')

class PlannedWrite(Exception):
 def __init__(self,command,params,before,verify,*,predicted_cost=None,receipt_verify=None):
  self.command,self.params,self.before,self.verify=command,params,before,verify
  self.cost=predicted_cost or {};self.receipt_verify=receipt_verify

class Planner:
 async def write(self,*args,**kwargs):
  # Stop before dispatch: this reuses each live-tested transition contract
  # while returning exactly one action to the task's budget/cancel loop.
  raise PlannedWrite(*args,**kwargs)

async def inventory_plan(role,tables):
 base,config=tables['base'],tables['config'];planner=Planner()
 operations=[]
 if type(role.get('petData',{}).get('pets')) is dict:
  pet=inv.selected_pet(role)
  if pet or inv.quantity(role,37022):
   operations.append(('养成宠物',lambda:inv.grow_pet(planner,role,base)))
   if pet:operations.append(('激活宠物图鉴和领奖',lambda:inv.pet_book(planner,role,base)))
   if pet and pet[1]==-1 and (inv.quantity(role,15003) or inv.quantity(role,15004)):
    operations.append(('提升宠物天赋',lambda:inv.pet_talent_probe(planner,role,base)))
 if all(str(h) in role.get('heroes',{}) for h in inv.TANKS) and type(role.get('pearlMap')) is dict:
  operations.extend([
   ('装备五星鱼灵',lambda:inv.equip_fish(planner,role,base,config)),
   ('升星并装备橙色鱼灵',lambda:inv.orange_fish(planner,role,config))])
  for hero in inv.TANKS:
   state=role['heroes'][str(hero)]
   if state.get('level',0)>=config['ConstantConf']['trumpUnlock']:
    operations.append(('提升生命梦魇水晶',lambda h=hero:inv.grow_trump(planner,role,config,hero_id=h)))
 for label,operation in operations:
  try:await operation()
  except PlannedWrite as step:
   step.label=label
   return step
  except ValueError:
   # No request has been sent by Planner. A missing material/empty slot or
   # unsupported existing build must allow the other modules to proceed.
   continue
 return None

async def inventory_step(run,role,tables):
 step=await inventory_plan(role,tables)
 if step is None:return role,False
 cost=step.cost.get('diamond',0)
 available=min(run.options['maxDiamondSpend']-run.progress['diamondSpent'],role['diamond']-run.options['diamondReserve'])
 if cost>max(0,available):return role,False
 run.publish(phase='growing',actionLabel=step.label)
 run.runner.item(run.job_id,run.account_id,'running','循环养成',step.label)
 evidence={'command':step.command,'params':step.params,'before':role,'jobId':run.job_id,'accountId':run.account_id}
 async def save_evidence():
  db_path=run.runner.store.db.execute('PRAGMA database_list').fetchone()[2]
  if type(db_path) is not str or not db_path:return
  folder=Path(db_path).parent/'cycle-evidence';folder.mkdir(exist_ok=True)
  path=folder/(run.account_id+'.dpapi')
  await save_private_evidence(path,evidence)
 await save_evidence()
 async def verify(receipt):
  evidence['receipt']=receipt;await save_evidence()
  after=await run.snapshot()
  evidence['after']=after;await save_evidence()
  ok=step.verify(after)
  if inspect.isawaitable(ok):ok=await ok
  other=True if step.receipt_verify is None else step.receipt_verify(after,receipt)
  if inspect.isawaitable(other):other=await other
  if not ok or not other:raise FeatureStop('bootstrap_transition')
  return after
 after=await run.write(step.command,step.params,verify)
 run.progress['diamondSpent']+=cost
 return after,True
