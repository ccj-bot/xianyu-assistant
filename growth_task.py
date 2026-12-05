"""Manual bounded native growth tasks, sharing account locks and controls."""
from copy import deepcopy
import hashlib
import json

from feature_run import FeatureRun, FeatureStop, execute_feature, mark_feature_interrupted
from game_client import GameError, role_summary
from growth_state import (PROVIDERS, action_plan, attributes, goal_hit, growth_options,
                          inspect_growth, matches, progress_marker, resource_stock,
                          role_data, slots, target_node)

NOTES = {
    'done':'本次养成已完成，当前状态和实际材料变化已更新',
    'read_done':'已更新七个养成模块；未消耗材料',
    'target_done':'当前属性已达到目标，已停止洗练',
    'growth_shape':'当前模块字段尚未完整返回，已保留其他模块状态',
    'growth_target':'目标已变化或不属于当前账号，请刷新后重新选择',
    'growth_locked':'当前目标已锁定或可洗槽位已全部锁定',
    'growth_high':'存在未锁定的橙色或以上属性；锁定要保留的属性，或勾选允许覆盖后继续',
    'growth_no_candidate':'当前没有可应用的候选属性',
    'growth_skill_candidate':'当前为技能候选，已保留；此模块只处理鱼灵属性，不应用或覆盖技能候选',
    'growth_unconfirmed':'本次请求的进度尚未确认，已停止后续操作；请刷新核对',
    'growth_locked_changed':'已锁定属性发生变化，已停止后续操作',
    'rejected':'服务器未接受本次操作，可能材料不足、已满级或未解锁；已停止后续操作',
}


def mark_growth_interrupted(store,account_id):
    mark_feature_interrupted(store,account_id,'growth')
    mark_feature_interrupted(store,account_id,'growthRead')


def fingerprint(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=True).encode()).hexdigest()


class GrowthRun(FeatureRun):
    def __init__(self,runner,job_id,account_id,client,credentials,role_params,summary,options,body,execute):
        self.options=deepcopy(options);self.body=body;self.execute=execute
        super().__init__(runner,job_id,account_id,client,credentials,role_params,summary,
            key='growth' if execute else 'growthRead',title='战斗养成' if execute else '养成状态',initial={
                'module':options.get('module'),'operation':options.get('operation'),
                'target':options.get('target'),'steps':0,'maxSteps':options.get('maxSteps',0),
                'spent':{},'results':[],'readOnly':not execute})

    def save_state(self):
        state=inspect_growth(self.body,self.provider)
        self.runner.store.set_setting('growthState:'+self.account_id,{
            **state,'provider':self.provider,'roleId':self.summary['roleId'],
            'serverId':self.summary.get('serverId'),'observedAt':self.view.get('observedAt')})
        if self.execute:
            n=target_node(self.body,self.options['module'],self.options['target'])
            m=self.options['module']
            self.publish(current={'attributes':attributes(n,m)} if m in ('equipment','petRefine','fishRefine') else
                         {k:n.get(k) for k in ('level','star','starId','exp','artifactId','pearlId') if k in n},
                         candidate=({k:(n.get('tmpSlot') or {}).get(k,0) for k in ('colorId','attrId','attrNum')}
                                    if m=='fishRefine' else None))

    async def update(self):
        self.body=await self.role()
        self.save_state()

    async def native_write(self,command,params,*,confirm=False):
        before=self.body;o=self.options;m=o['module'];op=o['operation']
        marker=progress_marker(before,o);stock=resource_stock(before)
        old_node=target_node(before,m,o['target'])
        self.runner.store.set_setting('growthBefore:'+self.account_id,{
            'provider':self.provider,'roleId':self.summary['roleId'],'serverId':self.summary.get('serverId'),
            'options':o,'command':command,'marker':fingerprint(marker),
            'scalar':marker if type(marker) is int else None,
            'counter':marker[0] if m=='equipment' else None,
            'locked':fingerprint({str(r['slot']):r for r in attributes(old_node,m) if r.get('locked')})
                if m in ('equipment','petRefine') else None})
        old_locked={str(r['slot']):r for r in attributes(old_node,m) if r.get('locked')} if m in ('equipment','petRefine') else {}
        self.publish(phase='confirming' if confirm else 'operating')

        async def verify(receipt):
            if type(receipt) is not dict:raise GameError('growth_unconfirmed')
            after=await self.role()
            if not confirm:
                if m=='fish' and op=='star':
                    hero,item=o['target'].split(':');new_item=None
                    if int(hero)>0:
                        new_item=(role_data(after).get('heroes') or {}).get(hero,{}).get('artifactId')
                        if type(new_item) is not int or new_item<=0 or new_item==int(item):raise GameError('growth_unconfirmed')
                    else:
                        # Use receipt's actual newly awarded inventory item, not ID arithmetic.
                        old_items=resource_stock(before);new_items=resource_stock(after)
                        catalog=inspect_growth(after,self.provider)['modules']['fish']
                        gains=[r['artifactId'] for r in catalog if r['heroId']==-1 and new_items.get(str(r['artifactId']),0)>old_items.get(str(r['artifactId']),0)]
                        if len(set(gains))!=1 or new_items.get(item,0)>=old_items.get(item,0):raise GameError('growth_unconfirmed')
                        new_item=gains[0]
                    o['target']=hero+':'+str(new_item)
                elif m=='fish' and op=='unequip':
                    hero=o['target'].split(':')[0]
                    h=(role_data(after).get('heroes') or {}).get(hero,{})
                    if h.get('artifactId',0)>0:raise GameError('growth_unconfirmed')
                    # No further target projection for an unequipped original item.
                elif m=='fish' and op=='equip':
                    h=(role_data(after).get('heroes') or {}).get(str(o['heroId']),{})
                    if h.get('artifactId')!=old_node['artifactId']:raise GameError('growth_unconfirmed')
                    o['target']=str(o['heroId'])+':'+str(old_node['artifactId'])
                else:
                    changed=progress_marker(after,o)!=marker
                    # Identical random rolls can still be proven by material use.
                    paid=any(value>resource_stock(after).get(k,value) for k,value in stock.items())
                    if not changed and not (op=='roll' and paid):raise GameError('growth_unconfirmed')
                    if m=='heroes' and progress_marker(after,o)!=marker+1:raise GameError('growth_unconfirmed')
                    if m=='toys' and (type(marker) is not int or progress_marker(after,o)!=marker+1):raise GameError('growth_unconfirmed')
                    if m=='equipment' and op=='roll' and progress_marker(after,o)[0]!=marker[0]+1:raise GameError('growth_unconfirmed')
                    if m=='pets' and op=='equip' and target_node(after,m,o['target'])['_slot']!=-1:raise GameError('growth_unconfirmed')
                    if op in ('lock','unlock'):
                        n=target_node(after,m,o['target']);r=slots(n,m).get(str(o['slot']),{})
                        if r.get('locked' if m=='petRefine' else 'isLocked')!=(op=='lock'):raise GameError('growth_unconfirmed')
                    if m=='fishRefine' and op=='apply':
                        candidate=old_node.get('tmpSlot') or {}
                        now=target_node(after,m,o['target'])
                        found=any(all(r.get(k)==candidate.get(k) for k in ('attrId','attrNum','colorId'))
                            for r in (now.get('slotMap') or {}).values() if type(r) is dict)
                        if not found:raise GameError('growth_unconfirmed')
                    if op=='roll' and old_locked:
                        now={str(r['slot']):r for r in attributes(target_node(after,m,o['target']),m)}
                        if any(now.get(k)!=v for k,v in old_locked.items()):raise GameError('growth_locked_changed')
            self.body=after
            spent=dict(self.view['spent']);current=resource_stock(after)
            for k,v in stock.items():
                amount=max(0,v-current.get(k,0))
                if amount:spent[k]=str(int(spent.get(k,0))+amount)
            self.publish(spent=spent,target=o['target'])
            return receipt

        await self.write(command,params,verify)
        return self.body

    async def confirm_high(self):
        o=self.options;m=o['module'];n=target_node(self.body,m,o['target'])
        if m=='fishRefine':
            if (n.get('tmpSlot') or {}).get('colorId')==7:raise FeatureStop('growth_skill_candidate')
            high=(n.get('tmpSlot') or {}).get('colorId',0)>=5
        else:
            high=any(r['color']>=5 and not r['locked'] for r in attributes(n,m))
        if not high:return
        if not o['overwriteHigh']:raise FeatureStop('growth_high')
        command,params,_=action_plan(self.body,o)
        if m=='fishRefine':
            params={k:v for k,v in params.items() if k in ('artifactId','pearlId','tmpSlot')};command='pearl_confirm'
        else:
            params={k:v for k,v in params.items() if k not in ('skipOrange','seed')}
            command='pet_quenchconfirm' if m=='petRefine' else 'equipment_confirm'
        await self.native_write(command,params,confirm=True)

    async def auto_lock(self):
        o=self.options;m=o['module']
        if not o['autoLock'] or m not in ('equipment','petRefine'):return
        node=target_node(self.body,m,o['target'])
        rows=attributes(node,m);selected=[r for r in rows if matches(r,o)]
        locked=sum(r['locked'] for r in selected)
        for row in sorted(selected,key=lambda r:(not r['locked'],-r['color'],r['slot'])):
            if row['locked'] or locked>=o['targetCount']:continue
            lock_options={**o,'operation':'lock','slot':row['slot']}
            command,params,_=action_plan(self.body,lock_options)
            original=o['operation'],o['slot']
            o.update(operation='lock',slot=row['slot'])
            try:await self.native_write(command,params)
            finally:o['operation'],o['slot']=original
            locked+=1

    async def work(self):
        if self.provider not in PROVIDERS:raise GameError('unsupported')
        await self.checkpoint()
        actual=role_summary(self.body,self.credentials)
        if actual['roleId']!=self.summary['roleId'] or actual.get('serverId')!=self.summary.get('serverId'):raise GameError('role_shape')
        self.publish()
        self.save_state()
        if not self.execute:
            self.reconcile_read()
            if self.options.get('reviewed'):
                self.review_uncertain()
            raise FeatureStop('read_done','done')
        self.ensure_clear()
        o=self.options;m=o['module']
        for _ in range(o['maxSteps']):
            await self.checkpoint()
            if o['operation']=='roll':
                await self.auto_lock()
                if goal_hit(target_node(self.body,m,o['target']),m,o):raise FeatureStop('target_done','done')
                await self.confirm_high()
            command,params,_=action_plan(self.body,o)
            await self.native_write(command,params)
            steps=self.view['steps']+1
            rows=[*self.view['results'],{'step':steps,'command':command,'confirmed':True}][-20:]
            self.publish(steps=steps,results=rows)
            # Unload deliberately invalidates the equipped target.
            if m=='fish' and o['operation']=='unequip':
                state=inspect_growth(self.body,self.provider)
                self.runner.store.set_setting('growthState:'+self.account_id,{**state,'provider':self.provider,
                    'roleId':self.summary['roleId'],'serverId':self.summary.get('serverId'),'observedAt':self.view['observedAt']})
            else:self.save_state()
        if o['operation']=='roll':
            await self.auto_lock();self.save_state()
            if m=='fishRefine' and (target_node(self.body,m,o['target']).get('tmpSlot') or {}).get('colorId')==7:raise FeatureStop('growth_skill_candidate')
            if goal_hit(target_node(self.body,m,o['target']),m,o):raise FeatureStop('target_done','done')

    def reconcile_read(self):
        """An exact fresh increment may release a lost reply, never replay it."""
        store=self.runner.store;attempt=store.setting('growthAttempt:'+self.account_id)
        before=store.setting('growthBefore:'+self.account_id)
        if not isinstance(attempt,dict) or attempt.get('status') not in ('uncertain','interrupted','in_flight') or not isinstance(before,dict):return
        for key,value in (('provider',self.provider),('roleId',self.summary['roleId']),('serverId',self.summary.get('serverId'))):
            if before.get(key)!=value or attempt.get(key)!=value:return
        if attempt.get('command')!=before.get('command'):return
        try:
            o=before['options'];marker=progress_marker(self.body,o);command=before['command'];confirmed=False
            if command in ('hero_heroupgradestar','lordweapon_upgradeactiveskilllevel','lordweapon_upgradepassiveskilllevel'):
                confirmed=type(before.get('scalar')) is int and marker==before['scalar']+1
            elif command=='equipment_quench':
                n=target_node(self.body,'equipment',o['target'])
                locked={str(r['slot']):r for r in attributes(n,'equipment') if r.get('locked')}
                confirmed=marker[0]==before['counter']+1 and fingerprint(locked)==before.get('locked')
            elif command in ('pet_lockquench','equipment_updatequenchlock'):
                n=target_node(self.body,o['module'],o['target']);r=slots(n,o['module']).get(str(o['slot']),{})
                confirmed=r.get('locked' if o['module']=='petRefine' else 'isLocked')==(o['operation']=='lock')
            if not confirmed:return
        except (GameError,KeyError,TypeError,ValueError):return
        store.set_setting('growthAttempt:'+self.account_id,{**attempt,'status':'observed_after_refresh'})
        previous=store.setting('growth:'+self.account_id)
        if isinstance(previous,dict):
            store.set_setting('growth:'+self.account_id,{**previous,'state':'partial','phase':'finished',
                'note':'刷新已确认上次操作的进度；未续跑剩余次数，可重新设置次数执行',
                'stopReason':'refreshed'})

    def review_uncertain(self):
        """Record the user's review separately from a verified game receipt."""
        store=self.runner.store;attempt=store.setting('growthAttempt:'+self.account_id)
        if not isinstance(attempt,dict) or attempt.get('status') not in ('in_flight','uncertain','interrupted'):return
        for key,value in (('provider',self.provider),('roleId',self.summary['roleId']),('serverId',self.summary.get('serverId'))):
            if attempt.get(key)!=value:raise GameError('role_shape')
        store.set_setting('growthAttempt:'+self.account_id,{**attempt,'status':'user_reviewed'})
        previous=store.setting('growth:'+self.account_id)
        if isinstance(previous,dict):store.set_setting('growth:'+self.account_id,{**previous,'state':'stopped',
            'phase':'finished','stopReason':'user_reviewed','note':'你已核对当前结果并结束上次操作；未补发请求，未续跑剩余次数'})


async def run_growth(runner,job_id,account_id,client,credentials,role_params,summary,options=None,*,body,execute=False):
    opts=growth_options({} if options is None else options,execute=execute)
    run=GrowthRun(runner,job_id,account_id,client,credentials,role_params,summary,opts,body,execute)
    return await execute_feature(run,run.work,NOTES)
