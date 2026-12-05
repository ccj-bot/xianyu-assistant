"""Dream resource loop: fresh activities, growth, tower, materials, repeat."""
import asyncio
from copy import deepcopy
import json
import uuid
from pathlib import Path

from bootstrap_client import DreamBootstrapClient, COMMANDS
from bootstrap_config import verified_bootstrap_config
from bootstrap_growth import next_growth_step, verify_growth_step, growth_stop_reason
from bootstrap_task import _BootstrapRun, NOTES as BOOTSTRAP_NOTES
from feature_run import FeatureStop, execute_feature
from game_client import GameClient, GameError
from item_use import verify_item_use
from item_use_client import _validate_action
from dream_points import PointShop
from bootstrap_inventory_cycle import inventory_step, INVENTORY_COMMANDS, validate_inventory_command

EXTRA=frozenset({'activity_get','tower_getinfo','fight_starttower','tower_claimreward',
 'activity_warorderrewardclaim','activity_warordertaskclaim','system_buyitem',
 'hero_recruit','item_openbox','mail_getlist','mail_claimattachment'})
DEFAULTS={'maxDiamondSpend':500000,'diamondReserve':70000,'maxActions':5000,'maxPointsSpend':230,'pointReserve':576}

def cycle_options(raw):
 if type(raw) is not dict or set(raw)-set(DEFAULTS):raise ValueError('循环养成选项无效')
 value={**DEFAULTS,**raw}
 for k,v in value.items():
  if type(v) is not int or v<0 or v>({'maxActions':20000}.get(k,10000000)):raise ValueError('循环养成预算无效')
 if value['maxActions']<1:raise ValueError('循环养成操作上限至少为1')
 return value

class DreamCycleClient(DreamBootstrapClient):
 allowed_commands=COMMANDS|EXTRA|INVENTORY_COMMANDS
 async def request(self,command,params=None):
  if command=='point_shop_buy':
   if self.credentials.get('sessionProvider')!='dream':raise GameError('unsupported')
   if not hasattr(self,'point_shop'):self.point_shop=PointShop(self)
   return await self.point_shop.order(params)
  if command in INVENTORY_COMMANDS or command=='item_openpack' and params and params.get('itemId') in (37022,3506):
   if self.credentials.get('sessionProvider')!='dream':raise GameError('unsupported')
   validate_inventory_command(command,params)
   return await GameClient.request(self,command,deepcopy(params))
  if command in COMMANDS and command!='item_openpack':return await super().request(command,params)
  if self.credentials.get('sessionProvider')!='dream' or type(params) is not dict:raise GameError('unsupported')
  valid=False
  if command in ('activity_get','tower_getinfo','fight_starttower'):valid=params=={}
  elif command in ('hero_recruit','item_openbox'):
   _validate_action(command,params);valid=True
  elif command=='tower_claimreward':valid=set(params)=={'rewardId'} and type(params['rewardId']) is int and 1<=params['rewardId']<=450
  elif command in ('activity_warorderrewardclaim','activity_warordertaskclaim'):
   keys={'actId'} if command.endswith('rewardclaim') else {'actId','missionId'}
   valid=set(params)==keys and all(type(v) is int and 0<v<2**53 for v in params.values())
  elif command=='system_buyitem':
   special=params.get('itemId')==5282
   valid=set(params)==({'itemId','buyNum','chargeMode'} if special else {'itemId','buyNum'}) and type(params.get('itemId')) is int and type(params.get('buyNum')) is int and 4000<=params['itemId']<10000 and 1<=params['buyNum']<=9999 and (not special or params['chargeMode']=='wz_diamond_634')
  elif command=='mail_getlist':valid=params=={'lastId':0,'size':60,'category':[0,4,5]}
  elif command=='mail_claimattachment':valid=set(params)=={'mailId'} and type(params['mailId']) is int and params['mailId']>0
  elif command=='item_openpack' and params.get('itemId') in (6001,5242,5096,5099):valid=set(params)=={'itemId','number','index'} and all(type(v) is int for v in params.values()) and params['index']==0 and 1<=params['number']<=(999 if params['itemId'] in (5096,5099) else 10)
  elif command=='item_openpack':return await super().request(command,params)
  if not valid:raise GameError('unsupported_parameters')
  return await GameClient.request(self,command,deepcopy(params))

def quantity(role,item):return role['items'].get(str(item),{}).get('quantity',0)

def activity_data(body):
 return body['activity'] if type(body.get('activity')) is dict else body

def reward_delta(before,after,rewards):
 if type(rewards) is not list or not rewards:return False
 totals={}
 for r in rewards:
  if type(r) is not dict or r.get('type') not in (1,2,3) or type(r.get('value')) is not int or r['value']<0:return False
  key=(r['type'],r.get('itemId',0) if r['type']==3 else 0)
  totals[key]=totals.get(key,0)+r['value']
 for (typ,item),n in totals.items():
  delta=after['gold']-before['gold'] if typ==1 else after['diamond']-before['diamond'] if typ==2 else quantity(after,item)-quantity(before,item)
  if delta!=n:return False
 return all(after[k]-before[k]==totals.get((typ,0),0) for k,typ in (('gold',1),('diamond',2)))

def resource_step(role,activity,tables,now,options,progress):
 """Plan one operation from currently active passes and owned inventory."""
 passes=activity.get('warOrderActivityInfo',{})
 for aid,state in passes.items():
  conf=tables['ActFestivalConf'].get(aid)
  if not conf or not conf['start']<=now<conf['end']:continue
  for row in tables['BattlePassMissionConf'].values():
   mid=str(row['id'])
   if row['actId']==int(aid) and not state.get('taskClaimed',{}).get(mid) and state.get('complete',{}).get(mid,0)>=row['completeValue']:
    return {'command':'activity_warordertaskclaim','params':{'actId':int(aid),'missionId':row['id']},'label':'领取通行证任务奖励','itemId':conf['itemId'],'gain':row['expPoints']}
  balance=quantity(role,conf['itemId'])
  rows=sorted((r for r in tables['BattlePassConf'].values() if r['actId']==int(aid) and r['level']<=conf['parameters'][2]),key=lambda r:r['level'])
  eligible=[r for r in rows if balance>=r['exp'] and ((state.get('rewardClaimed',{}).get(str(r['id']),0)==0 and r['freeReward']) or (state.get('purchased') and state.get('rewardClaimed',{}).get(str(r['id']),0)<2 and r.get('payReward')))]
  if eligible:return {'command':'activity_warorderrewardclaim','params':{'actId':int(aid)},'label':'领取通行证等级奖励','eligibleIds':[str(r['id']) for r in eligible]}
 # Use a resource immediately when available; fresh growth gets first refusal
 # in the executor before another resource step is selected.
 for pack in (6001,5242,5096,5099):
  if quantity(role,pack)>0:return {'command':'item_openpack','params':{'itemId':pack,'number':min(999 if pack in (5096,5099) else 10,quantity(role,pack)),'index':0},'label':'使用库存道具'}
 tower=role.get('tower',{});stage=tower.get('id',0)
 if stage and stage%10==0 and str(stage//10) not in tower.get('reward',{}):
  return {'command':'tower_claimreward','params':{'rewardId':stage//10},'label':'领取爬塔奖励'}
 if tower.get('energy',0)>0 and progress.get('towerLostAtPower')!=role['power'] and progress.get('towerBattles',0)<10:
  return {'command':'fight_starttower','params':{},'label':'爬塔获取资源'}
 for item in (1001,2004,2003,2002,2001):
  stock=quantity(role,item)
  if not stock:continue
  n=10 if stock>=10 else 1 if item==1001 else stock
  params={'recruitNumber':n,'recruitType':1,'byClub':False} if item==1001 else {'itemId':item,'number':n}
  return {'command':'hero_recruit' if item==1001 else 'item_openbox','params':params,'label':'使用招募令或宝箱','itemId':item,'number':n}
 # Buy only enough for the next ten levels of a live pass. The task has one
 # shared diamond budget, so reward reinvestment cannot reset its spend cap.
 for aid,state in passes.items():
  if str(aid) in progress.get('blockedPassPurchases',[]):continue
  conf=tables['ActFestivalConf'].get(aid)
  if not conf or not conf['start']<=now<conf['end'] or now<conf['start']+conf['parameters'][1]:continue
  item=conf['itemId'];price=tables['ItemConf'].get(str(item),{}).get('price',0)
  if type(price) is not int or price<=0:continue
  rows=sorted((r for r in tables['BattlePassConf'].values() if r['actId']==int(aid) and r['level']<=conf['parameters'][2]),key=lambda r:r['level'])
  future=[r for r in rows if r['exp']>quantity(role,item)]
  if not future:continue
  next_row=future[min(9,len(future)-1)];needed=next_row['exp']-quantity(role,item)
  # The current native client caps a request at 9999. Wei Zhen sells
  # bundles of 1000 flags for 200 diamonds using an explicit charge mode.
  count=min(9999,(needed+999)//1000 if item==5282 else needed)
  gain=count*1000 if item==5282 else count;cost=count*(200 if item==5282 else price)
  available=min(options['maxDiamondSpend']-progress.get('diamondSpent',0),role['diamond']-options['diamondReserve'])
  if 0<cost<=available:
   params={'itemId':item,'buyNum':count}
   if item==5282:params['chargeMode']='wz_diamond_634'
   return {'command':'system_buyitem','params':params,'label':'用金砖提升活动通行证','cost':cost,'gain':gain,'activityId':int(aid),'targetLevel':next_row['level']}
 return None

class CycleRun(_BootstrapRun):
 def __init__(self,*args,options):
  super().__init__(*args,execute=True);self.options=options
  self.progress={'diamondSpent':0,'pointsSpent':0,'resourceActions':0,'towerLostAtPower':None,'towerBattles':0,'blockedPassPurchases':[]}
 async def work(self):
  if self.provider!='dream':raise GameError('unsupported')
  self.ensure_clear();role=await self.snapshot()
  config=await verified_bootstrap_config(self.client)
  tables=json.loads(Path(__file__).with_name('dream_cycle_config22703.json').read_text(encoding='utf8'))['tables']
  inventory=json.loads(Path(__file__).with_name('bootstrap_inventory_config22703.json').read_text(encoding='utf8'))
  activity=activity_data(await self.client.request('activity_get',{}));count=0
  blocked_equipment=set()
  deliveries_key='dreamPointDeliveries:'+self.account_id
  if not hasattr(self.client,'point_shop'):self.client.point_shop=PointShop(self.client)
  while count<self.options['maxActions']:
   await self.checkpoint()
   reached=self.checkpoint_reason()
   if reached:raise FeatureStop(reached,'done')
   step=next_growth_step(role,config)
   if step and step['command']=='equipment_batchupgradelevel' and step['params']['heroId'] in blocked_equipment:step=None
   if step is not None:
    before=role
    async def verify(receipt):
     after=await self.snapshot()
     if not verify_growth_step(step,before,after,receipt,config):raise FeatureStop('bootstrap_transition')
     return after
    self.publish(phase='growing',actionLabel=step['label'],**self.progress)
    self.runner.item(self.job_id,self.account_id,'running','循环养成',step['label'])
    try:role=await self.write(step['command'],step['params'],verify)
    except GameError as exc:
     if exc.kind!='rejected' or step['command']!='equipment_batchupgradelevel':raise
     blocked_equipment.add(step['params']['heroId']);role=await self.snapshot();continue
   else:
    role,changed=await inventory_step(self,role,inventory)
    if changed:
     count+=1;self.publish(actions=count,**self.progress);continue
    activity=activity_data(await self.client.request('activity_get',{}))
    now=getattr(self.client,'server_time_ms',0)//1000
    step=resource_step(role,activity,tables,now,self.options,self.progress)
    pending=self.runner.store.setting(deliveries_key,[])
    if pending:
     step={'command':'mail_claimattachment','params':{'mailId':pending[0]['mailId']},'label':'领取刚购买的礼包','rewards':pending[0]['rewards']}
    elif (step is None or step['command'] in ('item_openbox','hero_recruit','fight_starttower')) and self.progress['pointsSpent']<self.options['maxPointsSpend']:
     gift=await self.client.point_shop.quote(growth_stop_reason(role,config),self.options['maxPointsSpend']-self.progress['pointsSpent'],self.options['pointReserve'])
     if gift:
      step={'command':'point_shop_buy','params':{'shopId':gift['id'],'goodsId':gift['goodsId'],'price':gift['price'],'reserve':self.options['pointReserve'],'orderKey':'faststart-'+uuid.uuid4().hex},'label':'按资源缺口购买积分礼包','cost':gift['price']}
    if step is None:
     self.publish(stage='resources_needed',resourceReason=growth_stop_reason(role,config),**self.progress)
     raise FeatureStop('cycle_resources')
    self.publish(phase='resources',actionLabel=step['label'],activityId=step.get('activityId',step['params'].get('actId')),itemId=step['params'].get('itemId'),**self.progress)
    self.runner.item(self.job_id,self.account_id,'running','循环养成',step['label'])
    before=role;old_activity=activity;command=step['command'];params=step['params']
    async def verify_resource(receipt):
     after=await self.snapshot();new_activity=activity_data(await self.client.request('activity_get',{}));ok=False
     if command=='point_shop_buy':
      ok=receipt['balanceBefore']-receipt['balanceAfter']==step['cost']
      if ok:
       pending=self.runner.store.setting(deliveries_key,[]);pending.append(receipt);self.runner.store.set_setting(deliveries_key,pending)
     elif command=='mail_claimattachment':
      ok=reward_delta(before,after,step['rewards'])
      if ok:self.runner.store.set_setting(deliveries_key,[p for p in self.runner.store.setting(deliveries_key,[]) if p['mailId']!=params['mailId']])
     elif command=='system_buyitem':
      ok=after['diamond']==before['diamond']-step['cost'] and quantity(after,params['itemId'])==quantity(before,params['itemId'])+step['gain']
     elif command in ('hero_recruit','item_openbox'):
      evidence=verify_item_use(step,receipt,{'itemId':step['itemId'],'quantity':quantity(before,step['itemId']),'complete':True},{'itemId':step['itemId'],'quantity':quantity(after,step['itemId']),'complete':True})
      ok=evidence['confirmed'];cooldown=receipt.get('cDTime' if command=='hero_recruit' else 'openCDTime',0)
      if type(cooldown) in (int,float) and 0<cooldown<=3600:
       deadline=asyncio.get_running_loop().time()+cooldown
       while asyncio.get_running_loop().time()<deadline:
        await self.checkpoint();await asyncio.sleep(min(.5,deadline-asyncio.get_running_loop().time()))
     elif command=='fight_starttower':
      win=receipt.get('battleData',{}).get('result',{}).get('isWin')
      ok=type(win) is bool and after['tower']['id']==before['tower']['id']+int(win)
      if win is False:self.progress['towerLostAtPower']=after['power']
     elif command=='tower_claimreward':ok=str(params['rewardId']) in after['tower']['reward'] and reward_delta(before,after,receipt.get('reward'))
     elif command=='item_openpack':
      if params['itemId'] in (5096,5099):
       ok=quantity(after,params['itemId'])==quantity(before,params['itemId'])-params['number'] and after['diamond']==before['diamond'] and after['gold']==before['gold'] and receipt.get('payCenter') is not None
      else:ok=quantity(after,params['itemId'])==quantity(before,params['itemId'])-params['number'] and reward_delta(before,after,receipt.get('reward'))
     elif command=='activity_warordertaskclaim':
      state=new_activity['warOrderActivityInfo'][str(params['actId'])]
      ok=bool(state['taskClaimed'].get(str(params['missionId']))) and quantity(after,step['itemId'])==quantity(before,step['itemId'])+step['gain']
     elif command=='activity_warorderrewardclaim':
      state=new_activity['warOrderActivityInfo'][str(params['actId'])]
      old=old_activity['warOrderActivityInfo'][str(params['actId'])]
      ok=any(state.get('rewardClaimed',{}).get(i)!=old.get('rewardClaimed',{}).get(i) for i in step['eligibleIds']) and reward_delta(before,after,receipt.get('reward'))
     if not ok:raise FeatureStop('bootstrap_transition')
     return after
    try:role=await self.write(command,params,verify_resource)
    except GameError as exc:
     if exc.kind!='rejected' or command!='system_buyitem':raise
     self.progress['blockedPassPurchases'].append(str(step['activityId']))
     self.runner.store.log(self.job_id,self.account_id,'活动通行证购买未开放，本轮跳过：'+str(step['activityId'])+'，道具'+str(params['itemId']))
     role=await self.snapshot();count+=1;self.publish(actions=count,**self.progress);continue
    if command=='system_buyitem':self.progress['diamondSpent']+=step['cost']
    if command=='point_shop_buy':self.progress['pointsSpent']+=step['cost']
    if command in ('mail_claimattachment','system_buyitem'):blocked_equipment.clear()
    if command=='fight_starttower':self.progress['towerBattles']+=1
    self.progress['resourceActions']+=1
   count+=1;self.publish(actions=count,**self.progress)
   await asyncio.sleep(.1)
  raise FeatureStop('cycle_limit')

async def run_cycle(runner,job_id,account_id,client,credentials,role_params,summary,options):
 run=CycleRun(runner,job_id,account_id,client,credentials,role_params,summary,options=cycle_options(options))
 return await execute_feature(run,run.work,{**BOOTSTRAP_NOTES,'cycle_resources':'本轮资源循环完成，暂时没有可继续使用的材料或奖励','cycle_limit':'已到本轮操作上限，可继续启动','points_unavailable':'积分礼包暂不可用，当前任务已结束','points_delivery':'购买回执或礼包邮件尚未核对完成'})
