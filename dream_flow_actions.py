"""Serial support, research and Legacy-gift tasks with durable receipts."""
import inspect,json,uuid
from pathlib import Path
from feature_run import FeatureRun,FeatureStop,execute_feature
from game_client import GameError,GameClient
from dream_cycle import DreamCycleClient,reward_delta
from dream_points import PointShop
from storage import protect
from dream_flow_growth import research,grow_hb
from bootstrap_config import verified_bootstrap_config
ROOT=Path(__file__).resolve().parent

class DreamFlowClient(DreamCycleClient):
 allowed_commands=DreamCycleClient.allowed_commands|frozenset({'legion_create','legion_research','hb_unlock','hb_quench','hb_upgradeorder'})
 async def request(self,command,params=None):
  valid=False
  if command=='legion_create':valid=set(params)=={'name','announcement','noApply'} and isinstance(params['name'],str) and params['name'].startswith('功法') and len(params['name'])<=25 and params['announcement']=='' and params['noApply'] is False
  elif command=='legion_research':valid=set(params)=={'researchId','isMax'} and type(params['researchId']) is int and 601<=params['researchId']<=614 and params['isMax'] is True
  elif command=='hero_heroupgradelevel' and params.get('heroId')==106:valid=set(params)=={'heroId','upgradeNum'} and type(params['upgradeNum']) is int and 1<=params['upgradeNum']<=50
  elif command in ('hero_heroupgradeorder','hero_heroupgradestar') and params=={'heroId':106}:valid=True
  elif command=='item_openpack' and params.get('itemId')==3201 and params.get('index')==5:valid=set(params)=={'itemId','number','index'} and type(params['number']) is int and 1<=params['number']<=999
  elif command in ('hb_unlock','hb_quench','hb_upgradeorder'):valid=set(params)=={'heroId'} and params['heroId'] in (111,113)
  elif command=='hero_gointobattle' and params=={'heroId':106,'slot':4}:valid=True
  else:return await super().request(command,params)
  if not valid:raise GameError('unsupported_parameters')
  return await GameClient.request(self,command,params)

class FlowRun(FeatureRun):
 def __init__(self,*args,phase):
  self.phase_name=phase
  super().__init__(*args,key='dreamFlowAction',title={'research':'俱乐部科技','support':'过关补强','legacy_points':'领取残卷礼包'}[phase])
  folder=Path(self.runner.store.db.execute('PRAGMA database_list').fetchone()[2]).parent
  self.out=folder/'dream-flow-evidence'/self.account_id/phase;self.out.mkdir(parents=True,exist_ok=True)
  self.journal_key='dreamFlowJournal:'+self.account_id+':'+phase
  self.journal=self.runner.store.setting(self.journal_key,[])
 async def read(self):return (await self.role())['role']
 async def write(self,command,params,before,verify,*,predicted_cost=None,receipt_verify=None):
  self.ensure_clear()
  if any(x['status'] in ('in_flight','uncertain') for x in self.journal):raise FeatureStop('unresolved','uncertain')
  entry={'id':len(self.journal)+1,'command':command,'params':params,'status':'in_flight'}
  self.journal.append(entry);self.runner.store.set_setting(self.journal_key,self.journal)
  (self.out/'before.dpapi').write_bytes(protect(json.dumps(before).encode()))
  async def check(receipt):
   (self.out/('receipt-'+str(entry['id'])+'.dpapi')).write_bytes(protect(json.dumps(receipt).encode()))
   after=await self.read();ok=verify(after);ok=await ok if inspect.isawaitable(ok) else ok
   other=receipt_verify(after,receipt) if receipt_verify else True;other=await other if inspect.isawaitable(other) else other
   if not ok or not other:raise FeatureStop('bootstrap_transition')
   return after
  try:
   after=await super().write(command,params,check);entry['status']='confirmed';return after
  except BaseException as exc:
   entry['status']='rejected' if isinstance(exc,GameError) and exc.kind=='rejected' else 'uncertain';raise
  finally:self.runner.store.set_setting(self.journal_key,self.journal)
 async def work(self):
  self.ensure_clear();await verified_bootstrap_config(self.client)
  run=self;c=self.client;phase=self.phase_name;aid=self.account_id;a={'roleId':self.summary['roleId']}
  tables_all=json.loads((ROOT/'dream_flow_config22703.json').read_text(encoding='utf8'))
  role=await self.read()
  if phase=='research':
   tables=tables_all['research'];assert role['lord']['level']>=1000
   if not role.get('legionId'):
    old=role;assert role['diamond']>=71000
    role=await run.write('legion_create',{'name':'功法'+str(a['roleId']),'announcement':'','noApply':False},role,lambda r:bool(r['legionId']) and old['diamond']-r['diamond'] in (0,1000),receipt_verify=lambda r,receipt:str(receipt.get('info',{}).get('leaderId'))==str(a['roleId']))
   for tech in range(601,615):
    if tech>=609 and any(role['legionResearch'].get(str(k),0)<tables['ResearchConf'][str(k)]['researchMaxLevel'] for k in range(601,609)):break
    role=await research(run,role,tables,tech,maximum=True)
  elif phase=='support':
   conf=tables_all['support'];assert role['lord']['level']>=6000 and '106' in role['heroes']
   full=tables_all['full']
   star_costs=full['HeroStarSpend'][str(full['HeroConf']['106']['color'])]['starSpend']
   pack=json.loads((ROOT/'bootstrap_inventory_config22703.json').read_text(encoding='utf8'))['base']['PackConf']['3']['diamondPackRewardWeight'][5]
   assert pack['type']==3 and pack['itemId']==106 and pack['value']==1
   while role['heroes']['106']['star']<full['HeroConf']['106']['star']:
    star=role['heroes']['106']['star'];cost=star_costs[star];stock=role['items'].get('106',{}).get('quantity',0);packs=role['items'].get('3201',{}).get('quantity',0)
    if stock<cost:
     count=min(cost-stock,packs,999)
     if count<cost-stock:break
     old=role
     role=await run.write('item_openpack',{'itemId':3201,'number':count,'index':5},role,lambda r:r['items']['106']['quantity']==stock+count and r['items']['3201']['quantity']==packs-count and r['gold']==old['gold'] and r['diamond']==old['diamond'])
     stock+=count
    old=role
    role=await run.write('hero_heroupgradestar',{'heroId':106},role,lambda r:r['heroes']['106']['star']==star+1 and r['items']['106']['quantity']==stock-cost and r['gold']==old['gold'] and r['diamond']==old['diamond'],predicted_cost={'itemId':106,'quantity':cost})
   while role['heroes']['106']['level']<700:
    hero=role['heroes']['106'];level,order=hero['level'],hero['order'];orderconf=conf['HeroOrder'][str(order)];cap=min(700,orderconf['heroLv'])
    if level<cap:
     count=min(50,cap-level);gold=role['gold'];cost=sum(conf['HeroLvSpend'][str(i)]['LvSpend']+128 for i in range(level,level+count))
     while count>0 and cost>gold:
      count-=1;cost=sum(conf['HeroLvSpend'][str(i)]['LvSpend']+128 for i in range(level,level+count))
     if not count:break
     role=await run.write('hero_heroupgradelevel',{'heroId':106,'upgradeNum':count},role,lambda r:r['heroes']['106']['level']==level+count and r['gold']==gold-cost,predicted_cost={'gold':cost})
    else:
     item=conf['ConstantConf']['heroOrderItemId'];old=role['items'].get(str(item),{}).get('quantity',0);cost=orderconf['orderSpend']
     if old<cost:break
     role=await run.write('hero_heroupgradeorder',{'heroId':106},role,lambda r:r['heroes']['106']['order']==order+1 and r['items'][str(item)]['quantity']==old-cost,predicted_cost={'itemId':item,'quantity':cost})
   if role['battleTeam']['4']['heroId']!=106:
    assert role['battleTeam']['4']['heroId']==204
    expected={**{k:v['heroId'] for k,v in role['battleTeam'].items()},'4':106}
    role=await run.write('hero_gointobattle',{'heroId':106,'slot':4},role,lambda r:{k:v['heroId'] for k,v in r['battleTeam'].items()}==expected)
   role=await grow_hb(run,role,tables_all['base'],target_order=1,max_quenches=100)
   await c.request('lordweapon_get',{});role=await run.read()
   stars=sum(role['heroes'][str(v['heroId'])]['star'] for v in role['battleTeam'].values())
   for skill in range(1,5):
    if stars<full['WeaponConf']['1']['passiveSkillUnlock'][skill-1]:continue
    if str(skill) not in role.get('lordWeapon',{}).get('1',{}).get('passiveSkill',{}):continue
    cfg=full['WeaponPassiveConf'][str(skill)]
    while role['lordWeapon']['1']['passiveSkill'][str(skill)]['level']<50:
     level=role['lordWeapon']['1']['passiveSkill'][str(skill)]['level'];item=cfg['costItemId'];cost=cfg['costItemNum'][level];gold=cfg['coinCost'][level];stock=role['items'].get(str(item),{}).get('quantity',0);old=role
     if stock<cost or role['gold']<gold:break
     role=await run.write('lordweapon_upgradepassiveskilllevel',{'weaponId':1,'skillId':skill},role,lambda r:r['lordWeapon']['1']['passiveSkill'][str(skill)]['level']==level+1 and r['items'][str(item)]['quantity']==stock-cost and r['gold']==old['gold']-gold and r['diamond']==old['diamond'],predicted_cost={'itemId':item,'quantity':cost,'gold':gold})
  elif phase=='legacy_points':
   assert role['levelId']>=8001 and role['lord']['level']>=6000
   shop=c.point_shop=PointShop(c)
   while True:
    buys=[x for x in run.journal if x['command']=='point_shop_buy' and x['status']=='confirmed'];claims=[x for x in run.journal if x['command']=='mail_claimattachment' and x['status']=='confirmed']
    assert len(claims)<=len(buys)<=2
    if len(claims)<len(buys):
     receipt=json.loads(protect((run.out/('receipt-'+str(buys[-1]['id'])+'.dpapi')).read_bytes(),decrypt=True));old=role
     role=await run.write('mail_claimattachment',{'mailId':receipt['mailId']},role,lambda r:reward_delta(old,r,receipt['rewards']));continue
    if len(buys)==2:break
    query,balance=await shop.context();items=(await shop.http('/xy-pay-center/api/shop'+query))['items']
    choices=[x for x in items if x['goodsId']==931003 and x['price']==288 and x.get('paymentMode')=='points' and not x.get('soldOut') and not x.get('disabled') and x.get('enabled',True)]
    assert len(choices)==1 and balance['balance']>=288
    item=choices[0];assert not item.get('limitCount',0) or item.get('leftBuyNum',0)>0
    role=await run.write('point_shop_buy',{'shopId':item['id'],'goodsId':931003,'price':288,'reserve':0,'orderKey':'batch23-'+uuid.uuid4().hex},role,lambda r:True,receipt_verify=lambda r,receipt:receipt['balanceBefore']-receipt['balanceAfter']==288)
  elif phase!='read':raise ValueError('unknown phase')
  self.publish(power=role['power'],currentLevelId=role['levelId'],lordLevel=role['lord']['level'])

async def run_flow_action(runner,job_id,account_id,client,credentials,role_params,summary,phase):
 run=FlowRun(runner,job_id,account_id,client,credentials,role_params,summary,phase=phase)
 return await execute_feature(run,run.work,{'done':'本阶段已完成并核对角色进度','bootstrap_transition':'回执变化待核实，本号暂缓'})
