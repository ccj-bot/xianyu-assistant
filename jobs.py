"""Per-account serial queues with a bounded global connection count."""
from __future__ import annotations
import asyncio
import contextlib
import datetime as dt
import uuid
import time
import aiohttp
from storage import now,verified_identity
from game_client import GameError, role_summary
from daily_plans import daily_plan,SUPPORTED_DAILY_PROVIDERS
from salt import SaltClient,Field,Follower,formation,salt_credentials,point,server_now
from club import ClubClient,parse_roster,validate_target
from session_hub import SessionHub,account_session
from rewards_task import read_fresh_role,run_rewards
from growth_task import growth_options,run_growth,mark_growth_interrupted
from assets_task import read_assets
from weekly_task import run_weekly,weekly_options
from redeem_task import run_redemptions,codebooks
from task_catalog import lookup_task,CONCURRENCY_LIMITS,PROVIDER_NAMES
from basic_daily_task import run_basic_daily
from daily_workflow import load_policy,claim_due_workflows,stop_run,mark_interrupted,WorkflowStopRequested
from workflow_runner import run_account_workflow
from weekly_round_rewards import (round_read_options,round_claim_options,
    run_round_reward_read,run_round_reward_claim,mark_round_rewards_interrupted)
from item_use import item_use_options,run_items,mark_items_interrupted
from weekly_fill import weekly_fill_options,run_weekly_fill
from battle_task import run_battle_read
from arena_task import arena_options,run_arena,mark_arena_interrupted
from arena_guard import guard_tick,stop_guard_for_job
from mainline_task import mainline_options,run_mainline,mark_mainline_interrupted
from cultivation_task import cultivation_options,run_cultivation,mark_cultivation_interrupted
from legacy_draw_task import legacy_draw_options,run_legacy_draw
from warm_sessions import WarmSessions
from bootstrap_task import bootstrap_options,run_bootstrap,mark_bootstrap_interrupted
from dream_cycle import cycle_options,run_cycle,DreamCycleClient
from dream_flow_actions import DreamFlowClient,run_flow_action
from dream_farm import tick as farm_tick
from dream_farm_registration import tick as registration_tick
from workload import execution_slot,BACKGROUND_LIMIT,PrioritySemaphore
from maintenance import backup_tick

ERRORS={'endpoint':'连接地址不允许或发生跳转', 'network':'网络连接失败',
    'handshake':'连接握手不匹配，需继续适配', 'authentication':'登录状态失效，请重新接入',
    'protocol':'响应格式不匹配，需继续适配', 'sequence':'响应顺序异常，已停止此账号',
    'disconnected':'连接已断开', 'uncertain':'请求超时，结果待核实；未自动重发',
    'role_shape':'未取得可核实的角色信息', 'unsupported':'此操作尚未支持',
    'salt_disconnected':'盐场掉线，自动重连暂未成功，可再次启动',
    'rejected':'游戏拒绝了此项请求','salt_absent':'当前没有可进入的盐场',
    'salt_shape':'盐场状态数据不完整，已停止操作','salt_leader':'未找到唯一的同俱乐部跟随目标',
    'salt_formation':'当前常用阵容为空，请先在游戏中设置阵容','salt_unavailable':'当前盐场尚不允许进场',
    'salt_destination':'当前战场找不到所填地块，请核对坐标或名称',
    'club_shape':'俱乐部名单数据不完整，请重新读取','club_identity':'俱乐部或角色发生变化，请重新设置跟随',
    'battle_shape':'竞技场或爬塔状态数据不完整，已停止读取',
    'club_target':'跟随成员已失效，请重新选择','club_stale':'名单已过期，请先重新读取',
    'club_absent':'当前角色未加入可读取的俱乐部','club_self':'跟随对象不能选择当前角色自己',
    'existing_role_required':'所选区服没有现有角色，请选择已有角色的区服',
    'server_selection':'此账号有多个角色，请填写已有角色的区服 ID',
    'zone_unavailable':'所选区服不可用，请重新读取区服列表',
    'zones_unavailable':'暂未取得区服列表，请稍后重试',
    'zone_changed':'区服连接地址已变化，请重新登录',
    'unsupported_parameters':'此端的请求参数尚未适配',
    'client_version':'游戏要求更新客户端，请核对当前安装包版本',
    'server_mismatch':'登录返回的区服与所选已有角色不一致'}


class StopRequested(WorkflowStopRequested): pass


class Runner:
    def __init__(self,store,client_factory=None,refresh=None,salt_factory=None,
                 session_hub=None,club_factory=None,daily_factory=None,rewards_factory=None,assets_factory=None,weekly_factory=None,redeem_factory=None,round_rewards_factory=None,items_factory=None,battle_factory=None,arena_factory=None,mainline_factory=None,cultivation_factory=None,legacy_draw_factory=None,bootstrap_factory=None):
        self.hub=session_hub or SessionHub()
        self.store=store;self.client_factory=client_factory or self.hub.client
        self.refresh=refresh or self.hub.refresh;self.club_factory=club_factory or getattr(self.hub,'salt_client',ClubClient)
        self.daily_factory=daily_factory or client_factory or self.hub.daily_client
        self.rewards_factory=rewards_factory or client_factory or self.hub.rewards_client
        self.growth_factory=client_factory or getattr(self.hub,'growth_client',None) or self.client_factory
        self.assets_factory=assets_factory or client_factory or self.hub.assets_client
        self.weekly_factory=weekly_factory or client_factory or self.hub.weekly_client
        self.redeem_factory=redeem_factory or client_factory or self.hub.redeem_client
        self.round_rewards_factory=round_rewards_factory or client_factory or self.hub.round_rewards_client
        self.items_factory=items_factory or client_factory or self.hub.items_client
        self.battle_factory=battle_factory or getattr(self.hub, 'battle_client', None) or self.client_factory
        self.arena_factory=arena_factory or getattr(self.hub,'arena_client',None) or self.client_factory
        self.mainline_factory=mainline_factory or getattr(self.hub,'mainline_client',None) or self.client_factory
        self.cultivation_factory=cultivation_factory or getattr(self.hub,'cultivation_client',None) or self.client_factory
        self.legacy_draw_factory=legacy_draw_factory or getattr(self.hub,'legacy_draw_client',None) or self.client_factory
        self.bootstrap_factory=bootstrap_factory or getattr(self.hub,'bootstrap_client',None) or self.client_factory
        self.salt_factory=salt_factory or getattr(self.hub,'salt_client',SaltClient);self.salt_limit=asyncio.Semaphore(CONCURRENCY_LIMITS['salt'])
        self.limit=asyncio.Semaphore(CONCURRENCY_LIMITS['normal']);self.tasks={};self.locks={};self.control_versions={};self.guard_tasks={}
        self.group_limits={'normal':self.limit,'salt':self.salt_limit,
            'cultivation':asyncio.Semaphore(CONCURRENCY_LIMITS['cultivation']),
            'native':asyncio.Semaphore(CONCURRENCY_LIMITS['native'])}
        self.farm_tasks={}
        self.farm_registration_tasks={}
        self.background_limit=PrioritySemaphore(BACKGROUND_LIMIT)
        self.maintenance_task=None
        self.warm_sessions=WarmSessions()
        for account in self.store.accounts() if self.store is not None else ():
            mark_interrupted(self.store,account['id'],note='服务已重启，旧清单未自动回放')
            mark_round_rewards_interrupted(self.store,account['id'])
            mark_items_interrupted(self.store,account['id'])
            mark_arena_interrupted(self.store,account['id'])
            mark_mainline_interrupted(self.store,account['id'])
            mark_cultivation_interrupted(self.store,account['id'])
            mark_growth_interrupted(self.store,account['id'])
            mark_bootstrap_interrupted(self.store,account['id'])

    def create(self,action,account_ids,options=None,*,schedule_ticket=None,enqueue=False,background=False):
        spec=lookup_task(action)
        if type(background) is not bool:raise ValueError('后台任务标记无效')
        options={} if options is None else options
        if not isinstance(options,dict):raise ValueError('任务选项无效')
        if action.startswith('salt_') and options:
            raise ValueError('盐场使用每个账号单独保存的跟随设置')
        if action=='daily' and (set(options)-{'onlyFailed'} or type(options.get('onlyFailed',False)) is not bool):raise ValueError('基础领奖选项无效')
        if action in ('daily_rewards','daily_rewards_read') and options:raise ValueError('日常福利只根据当前角色状态执行')
        if action in ('growth_read','growth_run'):options=growth_options(options,execute=action=='growth_run')
        if action=='assets_read' and options:raise ValueError('装备与背包读取不接受消耗操作或额外选项')
        if action=='battle_read' and options:raise ValueError('竞技场与爬塔只读任务不接受额外选项')
        if action=='arena_run':options=arena_options(options)
        if action=='mainline_read':options=mainline_options(options,execute=False)
        if action=='mainline_run':options=mainline_options(options,execute=True)
        if action=='cultivation_read':options=cultivation_options(options,execute=False)
        if action=='cultivation_claim':options=cultivation_options(options,execute=True)
        if action=='cultivation_draw':options=legacy_draw_options(options)
        if action in ('bootstrap_read','bootstrap_prepare'):options=bootstrap_options(options)
        if action=='bootstrap_cycle':options=cycle_options(options)
        if action in ('dream_research','dream_support','dream_legacy_gifts','dream_native_mainline') and options:
            raise ValueError('全流程步骤使用本号当前资源')
        if action in ('weekly_read','weekly_run'):options=weekly_options(options)
        if action=='weekly_fill':options=weekly_fill_options(options)
        if action=='round_rewards_read':options=round_read_options(options)
        if action in ('items_read','items_use'):options=item_use_options(options,execute=action=='items_use')
        if action=='redeem_codes':
            if options:raise ValueError('兑换码使用各端独立保存的码库，请先保存码库')
            options={'codebooks':codebooks(self.store)}
        if action=='daily_workflow' and options:
            raise ValueError('日常清单使用各账号保存的设置，请先保存清单')
        if not isinstance(account_ids,list) or not account_ids or len(account_ids)>200 or len(set(account_ids))!=len(account_ids):
            raise ValueError('请选择 1–200 个不同账号')
        available={row['id']:row for row in self.store.accounts()}
        if len(account_ids)>spec.max_accounts:raise ValueError(f'试运行每次最多选择 {spec.max_accounts} 个盐场账号')
        for account_id in account_ids:
            if account_id not in available: raise ValueError('选择中含有不存在的账号')
            if self.store.busy(account_id) and not enqueue: raise ValueError('选择中含有尚未结束任务的账号')
            if spec.requires_verified and available[account_id]['state']!='verified':
                raise ValueError('请先对所选账号完成连接验证')
            provider=next((key for key,value in PROVIDER_NAMES.items() if value==available[account_id]['game']),None)
            if provider not in spec.providers:
                raise ValueError('盐场支持创世、梦想和巅峰' if spec.client_kind=='salt' else '所选端的此项任务尚未开放')
        if action!='probe':
            chosen=[]
            for account_id in account_ids:
                account=self.store.account(account_id)
                identity=verified_identity(account['game'],account['credentials'],account['summary'])
                if any(self._same_identity(identity,other) for other in chosen):
                    raise ValueError('所选记录包含同一角色，请只保留一个账号记录执行')
                chosen.append(identity)
            for row in available.values():
                if row['id'] in account_ids or not row.get('summary',{}).get('roleId') or not self.store.busy(row['id']):continue
                other=self.store.account(row['id'])
                identity=verified_identity(other['game'],other['credentials'],other['summary'])
                if any(self._same_identity(identity,item) for item in chosen):
                    raise ValueError('同一角色的另一条账号记录正在任务中，请先停止')
        if action.startswith('salt_'):
            options={account_id:self._follow_options(account_id,available[account_id]) for account_id in account_ids}
        if action=='daily_workflow':
            records={account_id:load_policy(self.store,account_id) for account_id in account_ids}
            if any(not row.get('configured') for row in records.values()):
                raise ValueError('请先为每个所选账号保存日常清单')
            if schedule_ticket is not None:
                if (not isinstance(schedule_ticket,dict) or len(account_ids)!=1
                        or schedule_ticket.get('accountId')!=account_ids[0]
                        or schedule_ticket.get('state')!='queued'
                        or not isinstance(schedule_ticket.get('policyRecord'),dict)):
                    raise ValueError('日常清单调度记录无效')
                records={account_ids[0]:schedule_ticket['policyRecord']}
            options={'policies':records,'scheduleTicket':schedule_ticket}
        if action=='round_rewards_claim':
            if (set(options)!={'accountPolicies'} or not isinstance(options['accountPolicies'],dict)
                    or set(options['accountPolicies'])!=set(account_ids)):
                raise ValueError('请为每个所选账号明确选择轮次奖励')
            options={'accountPolicies':{account_id:round_claim_options(options['accountPolicies'][account_id]) for account_id in account_ids}}
        job_id=uuid.uuid4().hex
        with self.store.db:
            self.store.db.execute("INSERT INTO jobs(id,action,state,created_at,background) VALUES(?,?,'queued',?,?)",(job_id,action,now(),int(background)))
            self.store.db.executemany("INSERT INTO items(job_id,account_id,state) VALUES(?,?,'queued')",[(job_id,x) for x in account_ids])
        self.tasks[job_id]=asyncio.create_task(self._run(job_id,action,account_ids,options))
        self.tasks[job_id].add_done_callback(lambda _: self.tasks.pop(job_id,None))
        return job_id

    @staticmethod
    def _same_identity(first,second):
        return first[:2]==second[:2] and first[3]==second[3] and (first[2] is None or second[2] is None or first[2]==second[2])

    def _follow_options(self,account_id,account):
        follow=self.store.setting('follow:'+account_id)
        if (not isinstance(follow,dict) or follow.get('accountId')!=account_id
                or follow.get('ownRoleId')!=account.get('summary',{}).get('roleId')
                or type(follow.get('speed')) is not bool):
            raise ValueError('请先为每个所选账号读取俱乐部名单并保存跟随对象')
        from salt_actions import policy as salt_policy
        behavior=salt_policy(follow);direct=behavior['mode'] in ('direct','random','avoid')
        member=validate_target(self.store.setting('club:'+account_id),follow['ownRoleId'] if direct else follow.get('leaderRoleId'),
            account_id=account_id,own_role_id=follow['ownRoleId'],legion_id=follow.get('legionId'),max_age=None,allow_self=direct)
        return {**follow,**(behavior if 'mode' in follow else {}),'leaderName':member['name']}

    def record_probe(self,account_id):
        """Record the real role query already completed by normal login."""
        job_id=uuid.uuid4().hex;stamp=now()
        with self.store.db:
            self.store.db.execute("INSERT INTO jobs(id,action,state,created_at,finished_at) VALUES(?,'probe','done',?,?)",(job_id,stamp,stamp))
            self.store.db.execute("INSERT INTO items(job_id,account_id,state,step,note) VALUES(?,?,'done','连接验证','已取得真实角色响应')",(job_id,account_id))
        self.store.log(job_id,account_id,'已取得角色信息，连接验证通过')
        return job_id

    async def read_club(self,account_id):
        """Share the account lock with tasks, so a roster read cannot kick its job."""
        account=self.store.account(account_id)
        if account['game'] not in ('创世','梦想','巅峰'):raise ValueError('俱乐部跟随支持创世、梦想和巅峰')
        if account['state']!='verified':raise ValueError('请先验证此账号的角色连接')
        if self.store.busy(account_id):raise ValueError('请先暂停并停止此账号的任务，再读取名单')
        async with self.locks.setdefault(account_id,asyncio.Lock()):
            async with self.limit:
                if self.store.busy(account_id):raise ValueError('此账号已开始任务，请结束任务后读取名单')
                await self.warm_sessions.drop(account_id)
                account=self.store.account(account_id)
                credentials=account_session(account['credentials'],account['summary'])
                if PROVIDER_NAMES.get(self.hub.provider(credentials))!=account['game']:raise GameError('unsupported')
                if self.hub.provider(credentials)!='dream':credentials=await self.refresh(credentials)
                async with self.club_factory(credentials) as client:
                    body=await client.request('role_getroleinfo',self.hub.role_params(credentials))
                    summary=role_summary(body,credentials)
                    if summary['roleId']!=account['summary'].get('roleId'):raise GameError('role_shape')
                    role=body.get('role',body)
                    roster=parse_roster(await client.request('legion_getinfo',{}),account_id=account_id,
                        own_role_id=summary['roleId'],legion_id=role.get('legionId'))
                    self.store.set_setting('club:'+account_id,roster)
                    self.store.mark_account(account_id,'verified',summary)
                    self.store.log(None,account_id,'已读取本账号俱乐部名单，共 '+str(len(roster['members']))+' 位成员')
                    return roster

    def control(self,job_id,value):
        if value not in ('run','pause','stop'): raise ValueError('无效控制项')
        row=self.store.db.execute('SELECT state FROM jobs WHERE id=?',(job_id,)).fetchone()
        if not row: raise ValueError('任务不存在')
        if row['state'] not in ('queued','running','paused'): raise ValueError('此任务已结束')
        state='paused' if value=='pause' else 'running'
        self.store.execute('UPDATE jobs SET control=?,state=? WHERE id=?',(value,state,job_id))
        self.control_versions[job_id]=self.control_versions.get(job_id,0)+1
        if value in ('stop','pause'):stop_guard_for_job(self.store,job_id)
        if value in ('stop','pause'):
            for item in self.store.rows('SELECT account_id FROM items WHERE job_id=?',(job_id,)):
                key='dreamFarm:'+item['account_id'];farm=self.store.setting(key)
                if isinstance(farm,dict) and farm.get('jobId')==job_id:
                    self.store.set_setting(key,{**farm,'enabled':False,'state':'paused' if value=='pause' else 'stopped','note':'已停止自动接续'})
        self.store.log(job_id,None,{'run':'继续任务','pause':'已暂停后续操作；等待当前请求返回','stop':'停止后续操作；等待当前请求返回'}[value])

    async def checkpoint(self,job_id,account_id):
        while True:
            row=self.store.db.execute('SELECT control FROM jobs WHERE id=?',(job_id,)).fetchone()
            if not row or row['control']=='stop': raise StopRequested()
            if row['control']=='run': return
            self.item(job_id,account_id,'paused',note='已暂停')
            await asyncio.sleep(.3)

    def item(self,job_id,account_id,state,step=None,note=''):
        self.store.execute('UPDATE items SET state=?,step=COALESCE(?,step),note=? WHERE job_id=? AND account_id=?',
                           (state,step,note,job_id,account_id))

    async def workflow_checkpoint(self,job_id,account_id):
        try:await self.checkpoint(job_id,account_id)
        except StopRequested:raise WorkflowStopRequested() from None

    def _stop_view(self,action,account_id,status):
        if action=='daily_workflow':
            if status=='interrupted':mark_interrupted(self.store,account_id)
            else:stop_run(self.store,account_id)
            self._stop_view('weekly_run',account_id,status)
        prefix='weekly:' if action.startswith('weekly_') else 'redemptions:' if action=='redeem_codes' else None
        if prefix:
            value=self.store.setting(prefix+account_id)
            if isinstance(value,dict) and value.get('status')=='running':
                for row in value.get('results',[]):
                    if row.get('status')=='in_flight':row.update(status='interrupted',note='请求已中断，需核实结果')
                value['status']=status;self.store.set_setting(prefix+account_id,value)
        if action=='redeem_codes':
            rows=self.store.setting('redeemHistory:'+account_id,[])
            for row in rows:
                if row.get('status')=='in_flight':row.update(status='interrupted',note='请求已中断，需核实结果')
            self.store.set_setting('redeemHistory:'+account_id,rows)

    def _stop_item(self,job_id,action,account_id,status,note):
        self._stop_view(action,account_id,status)
        # FeatureRun may have already recorded an interrupted write. Queue
        # cancellation must not relabel its unknown result as a clean stop.
        key={'growth_read':'growth','growth_run':'growth','mainline_read':'mainline','mainline_run':'mainline',
             'cultivation_read':'cultivation','cultivation_claim':'cultivation','cultivation_draw':'cultivation',
             'bootstrap_read':'bootstrap','bootstrap_prepare':'bootstrap','bootstrap_cycle':'bootstrap'}.get(action)
        view=self.store.setting(key+':'+account_id) if key else None
        if isinstance(view,dict) and view.get('jobId')==job_id and view.get('state')=='uncertain':
            status,note='uncertain',view['note']
        self.item(job_id,account_id,status,note=note)

    @contextlib.asynccontextmanager
    async def _account_slot(self,job_id,account_id):
        lock=self.locks.setdefault(account_id,asyncio.Lock())
        waiter=asyncio.create_task(lock.acquire());acquired=False;announced=False
        try:
            try:
                while not waiter.done():
                    await self.checkpoint(job_id,account_id)
                    if not announced:
                        self.item(job_id,account_id,'queued','等待本号前序任务','当前任务结束后自动接续；可单独停止排队任务');announced=True
                    await asyncio.wait({waiter},timeout=.2)
                acquired=await waiter
                await self.checkpoint(job_id,account_id)
            except (StopRequested,WorkflowStopRequested):
                self.item(job_id,account_id,'stopped','已取消排队','未开始游戏操作')
                yield False
                return
            yield True
        finally:
            if acquired:lock.release()
            elif waiter.done() and not waiter.cancelled() and waiter.exception() is None:
                if waiter.result():lock.release()
            else:
                waiter.cancel()
                with contextlib.suppress(asyncio.CancelledError):await waiter

    async def _one(self,job_id,action,account_id,options=None):
        async with self._account_slot(job_id,account_id) as admitted:
            if not admitted:return
            # Paused accounts do not occupy a connection slot.
            try:
                await self.checkpoint(job_id,account_id)
                spec=lookup_task(action)
                self.item(job_id,account_id,'queued','等待任务名额','本号已就绪，等待同类任务释放执行名额')
                async with execution_slot(self,job_id,account_id,spec.concurrency_group):
                    await self.checkpoint(job_id,account_id)
                    self.store.execute("UPDATE jobs SET state='running' WHERE id=? AND control='run'",(job_id,))
                    self.item(job_id,account_id,'running','连接验证')
                    account=self.store.account(account_id)
                    credentials=account_session(account['credentials'],account.get('summary',{}))
                    bound=verified_identity(account['game'],credentials,account['summary']) if action!='probe' and account.get('summary',{}).get('roleId') else None
                    reuse_session=action in ('items_read','items_use','growth_read','growth_run')
                    if not reuse_session:await self.warm_sessions.drop(account_id)
                    if action=='dream_native_mainline':
                        from dream_native_runner import run_native
                        await run_native(self,job_id,account_id)
                        return
                    if self.refresh and credentials.get('auth') and self.hub.provider(credentials)!='dream' and not reuse_session:
                        credentials=await self.refresh(credentials)
                    if bound:
                        try:refreshed=verified_identity(account['game'],credentials,account['summary'])
                        except ValueError:raise GameError('role_shape') from None
                        if not self._same_identity(bound,refreshed):raise GameError('role_shape')
                    role_params=self.hub.role_params(credentials)
                    provider=self.hub.provider(credentials)
                    if PROVIDER_NAMES.get(provider)!=account['game']:raise GameError('unsupported')
                    if action=='daily_workflow':
                        await run_account_workflow(self,job_id,account_id,credentials,bound,options['policies'][account_id],
                                                   schedule_ticket=options.get('scheduleTicket'))
                        return
                    factory={'salt':self.salt_factory,'daily':self.daily_factory,
                             'rewards':self.rewards_factory,'normal':self.client_factory,
                             'assets':self.assets_factory,'growth':self.growth_factory,'weekly':self.weekly_factory,'redeem':self.redeem_factory,
                             'round_rewards':self.round_rewards_factory,'items':self.items_factory,
                             'battle':self.battle_factory,'arena':self.arena_factory,
                             'mainline':self.mainline_factory,'cultivation':self.cultivation_factory,
                             'legacy_draw':self.legacy_draw_factory,'bootstrap':self.bootstrap_factory,'dream_cycle':DreamCycleClient,
                             'dream_flow':DreamFlowClient}[spec.client_kind]
                    async with contextlib.AsyncExitStack() as connection:
                        try:
                            client=await connection.enter_async_context(self.warm_sessions.lease(account_id,credentials,factory) if reuse_session else factory(credentials))
                            role_revision=self.control_versions.get(job_id,0)
                            role_body=await client.request('role_getroleinfo',role_params)
                        except GameError as exc:
                            # Manual item use tries the saved token first. Only
                            # a failed login/read may refresh, before any write.
                            if not (reuse_session and exc.kind=='authentication' and self.refresh and credentials.get('auth')):
                                raise
                            self.warm_sessions.invalidate(account_id)
                            await connection.aclose()
                            credentials=await self.refresh(credentials)
                            if bound and not self._same_identity(bound,verified_identity(account['game'],credentials,account['summary'])):
                                raise GameError('role_shape')
                            role_params=self.hub.role_params(credentials)
                            client=await connection.enter_async_context(self.warm_sessions.lease(account_id,credentials,factory) if reuse_session else factory(credentials))
                            role_revision=self.control_versions.get(job_id,0)
                            role_body=await client.request('role_getroleinfo',role_params)
                        summary=role_summary(role_body,credentials)
                        previous=account.get('summary',{}).get('roleId')
                        if previous and summary['roleId']!=previous: raise GameError('role_shape')
                        if bound and not self._same_identity(bound,verified_identity(account['game'],credentials,summary)):
                            raise GameError('role_shape')
                        self.store.mark_account(account_id,'verified',summary)
                        if credentials!=account['credentials']:self.store.update_session(account_id,credentials)
                        self.store.log(job_id,account_id,'已取得角色信息，连接验证通过')
                        if action.startswith('salt_'):
                            await self._salt(job_id,action,account_id,options[account_id],client,credentials,summary,role_body,connection=connection)
                            return
                        if action=='probe':
                            self.item(job_id,account_id,'done','连接验证','已取得真实角色响应')
                            return
                        if action in ('daily_rewards','daily_rewards_read'):
                            if action=='daily_rewards':
                                await self._rewards(job_id,account_id,client,credentials,role_body,role_params,summary)
                            else:
                                await run_rewards(self,job_id,account_id,client,credentials,role_body,role_params,summary,execute=False)
                            return
                        if action in ('growth_read','growth_run'):
                            await run_growth(self,job_id,account_id,client,credentials,role_params,summary,options,body=role_body,execute=action=='growth_run')
                            return
                        if action=='assets_read':
                            await read_assets(self,job_id,account_id,client,credentials,role_params,summary)
                            return
                        if action=='battle_read':
                            await run_battle_read(self,job_id,account_id,client,credentials,role_params,summary)
                            return
                        if action=='arena_run':
                            await run_arena(self,job_id,account_id,client,credentials,role_params,summary,options)
                            return
                        if action=='bootstrap_cycle':
                            await run_cycle(self,job_id,account_id,client,credentials,role_params,summary,options)
                            return
                        if action in ('dream_research','dream_support','dream_legacy_gifts'):
                            await run_flow_action(self,job_id,account_id,client,credentials,role_params,summary,
                                {'dream_research':'research','dream_support':'support','dream_legacy_gifts':'legacy_points'}[action])
                            return
                        if action in ('bootstrap_read','bootstrap_prepare'):
                            await run_bootstrap(self,job_id,account_id,client,credentials,role_params,summary,options,
                                                execute=action=='bootstrap_prepare')
                            return
                        if action in ('mainline_read','mainline_run'):
                            await run_mainline(self,job_id,account_id,client,credentials,role_params,summary,options,
                                                execute=action=='mainline_run')
                            return
                        if action in ('cultivation_read','cultivation_claim'):
                            await run_cultivation(self,job_id,account_id,client,credentials,role_params,summary,options,
                                                  execute=action=='cultivation_claim')
                            return
                        if action=='cultivation_draw':
                            await run_legacy_draw(self,job_id,account_id,client,credentials,role_params,summary,options)
                            return
                        if action in ('weekly_read','weekly_run'):
                            await run_weekly(self,job_id,account_id,client,credentials,role_params,summary,
                                             execute=action=='weekly_run',options=options)
                            return
                        if action=='weekly_fill':
                            await run_weekly_fill(self,job_id,account_id,client,credentials,role_params,summary,options)
                            return
                        if action=='redeem_codes':
                            await run_redemptions(self,job_id,account_id,client,credentials,role_params,summary,options)
                            return
                        if action=='round_rewards_read':
                            await run_round_reward_read(self,job_id,account_id,client,credentials,role_params,summary,options)
                            return
                        if action=='round_rewards_claim':
                            await run_round_reward_claim(self,job_id,account_id,client,credentials,role_params,summary,options['accountPolicies'][account_id])
                            return
                        if action in ('items_read','items_use'):
                            await run_items(self,job_id,account_id,client,credentials,role_params,summary,
                                            execute=action=='items_use',options=options,
                                            initial_snapshot=(role_body,summary,role_revision))
                            return
                        await self._basic_daily(job_id,account_id,client,credentials,role_params,summary,only_failed=options.get('onlyFailed',False))
            except (StopRequested,WorkflowStopRequested):
                self._stop_item(job_id,action,account_id,'stopped','已停止后续操作')
            except asyncio.CancelledError:
                self._stop_item(job_id,action,account_id,'interrupted','服务停止，结果待核实；未自动重发')
                raise
            except Exception as exc:
                if action=='daily_workflow':self._stop_view(action,account_id,'interrupted')
                kind=exc.kind if isinstance(exc,GameError) else 'network' if isinstance(exc,(aiohttp.ClientError,OSError,asyncio.TimeoutError)) else 'protocol'
                if action=='daily':
                    previous=self.store.setting('basicDaily:'+account_id,{})
                    if previous.get('jobId')==job_id or previous.get('state')!='done':
                        self.store.set_setting('basicDaily:'+account_id,{**previous,'jobId':job_id,'observedAt':time.time(),'state':'uncertain' if kind=='uncertain' else 'failed'})
                note=ERRORS.get(kind,'执行失败，需核查')
                self.item(job_id,account_id,'uncertain' if kind=='uncertain' else 'failed',note=note)
                if not kind.startswith(('salt_','club_')) and kind!='rejected':
                    self.store.mark_account(account_id,'needs_login' if kind=='authentication' else 'failed')
                self.store.log(job_id,account_id,note,'error')

    async def _rewards_role(self,job_id,account_id,client,role_params):
        return await read_fresh_role(self,job_id,account_id,client,role_params)

    async def _basic_daily(self,job_id,account_id,client,credentials,role_params,summary,*,only_failed=False):
        return await run_basic_daily(self,job_id,account_id,client,credentials,role_params,summary,sleep=asyncio.sleep,only_failed=only_failed)

    async def _rewards(self,job_id,account_id,client,credentials,body,role_params,summary):
        return await run_rewards(self,job_id,account_id,client,credentials,body,role_params,summary)

    async def _salt_snapshot(self,job_id,account_id,follower):
        while True:
            await self.checkpoint(job_id,account_id)
            version=self.control_versions.get(job_id,0)
            try:field=await follower.snapshot()
            except GameError as exc:
                if exc.kind in ('disconnected','network','authentication','uncertain'):raise GameError('salt_disconnected') from None
                raise
            except (aiohttp.ClientError,OSError,asyncio.TimeoutError):raise GameError('salt_disconnected') from None
            await self.checkpoint(job_id,account_id)
            if version==self.control_versions.get(job_id,0) and time.monotonic()-field.received<=3:
                follower.field_deadline=time.monotonic()+max(0,field.data['endTime']-server_now(follower.client))
                prior=self.store.setting('saltConnection:'+account_id,{})
                self.store.set_setting('saltConnection:'+account_id,{**prior,'state':'connected','lastSeenAt':int(time.time())})
                return field

    @staticmethod
    def _salt_ended(field):
        legions=field.data.get('legions',{})
        legion=legions.get(str(field.me.get('legionID')),{}) if isinstance(legions,dict) else {}
        return (field.data.get('state')=='ended' or field.data['endTime']<=time.time()
                or isinstance(legion,dict) and legion.get('state')=='eliminated')

    def _salt_status(self,field,options,follower=None):
        if options.get('mode') in ('random','avoid'):
            selector=getattr(follower,'random_dig',None)
            target=selector.select(field) if selector else None
            return {'battlefieldId':field.id,'fieldState':field.data.get('state'),'mode':options['mode'],
                'roleCount':len(field.roles),'buildingCount':len(field.buildings),
                'self':{'name':field.name(field.me),'code':field.code,'state':field.me.get('state'),'position':point(field.me.get('position'))},
                'leader':{'name':'避战刨地' if options['mode']=='avoid' else '随机刨地','state':options['mode'],'target':target},
                'returning':selector.returning if selector else False,'candidateCount':selector.candidate_count if selector else None,'observedAt':int(time.time())}
        if options.get('mode')=='direct':
            from salt_actions import destination
            return {'battlefieldId':field.id,'fieldState':field.data.get('state'),
                'roleCount':len(field.roles),'buildingCount':len(field.buildings),
                'self':{'name':field.name(field.me),'code':field.code,'state':field.me.get('state'),'position':point(field.me.get('position'))},
                'leader':{'name':options['destination'],'state':'destination','target':destination(field,options['destination'])},
                'observedAt':int(time.time())}
        try:return field.summary(options['leaderName'],leader_role_id=options['leaderRoleId'],legion_id=options['legionId'])
        except GameError as exc:
            if exc.kind!='salt_leader' or not self._salt_ended(field):raise
            return {'battlefieldId':field.id,'fieldState':field.data.get('state'),
                    'roleCount':len(field.roles),'buildingCount':len(field.buildings),
                    'self':{'name':field.name(field.me),'code':field.code,'state':field.me.get('state'),
                            'position':field.me.get('position')},
                    'leader':{'name':options['leaderName'],'roleId':options['leaderRoleId'],'state':'unavailable','position':None,'target':None},
                    'observedAt':int(time.time())}

    def _salt_finish(self,job_id,account_id,status):
        self.store.set_setting('salt:'+account_id,{**status,'note':'本场已结束'})
        self.item(job_id,account_id,'done','盐场跟随','本场已结束')
        self.store.log(job_id,account_id,'盐场已结束，跟随任务完成')

    async def _salt_read(self,client,command,params):
        try:return await client.request(command,params)
        except GameError as exc:
            if exc.kind in ('disconnected','network','authentication','uncertain'):raise GameError('salt_disconnected') from None
            raise
        except (aiohttp.ClientError,OSError,asyncio.TimeoutError):raise GameError('salt_disconnected') from None

    async def _salt(self,job_id,action,account_id,options,main_client,credentials,summary,role_body,*,connection=None):
        original=verified_identity(self.store.account(account_id)['game'],credentials,summary)
        field_id=None;continuation={}
        async with contextlib.AsyncExitStack() as recovered:
            attempt=0
            while True:
                await self.checkpoint(job_id,account_id)
                follower=continuation.get('follower')
                field_deadline=getattr(follower,'field_deadline',None)
                if field_deadline is not None and time.monotonic()>=field_deadline:
                    status={**self.store.setting('salt:'+account_id,{}),'fieldState':'ended'}
                    self._salt_finish(job_id,account_id,status)
                    self.store.set_setting('saltConnection:'+account_id,{'state':'finished','lastSeenAt':int(time.time()),'note':'本场已结束'})
                    return
                try:
                    if attempt:
                        await recovered.aclose()
                        if connection:await connection.aclose()
                        try:
                            if self.refresh and credentials.get('auth'):credentials=await self.refresh(credentials)
                            main_client=await recovered.enter_async_context(self.salt_factory(credentials))
                        except GameError as exc:
                            if exc.kind in ('network','authentication','disconnected','uncertain'):raise GameError('salt_disconnected') from None
                            raise
                        role_body=await self._salt_read(main_client,'role_getroleinfo',self.hub.role_params(credentials))
                        fresh=role_summary(role_body,credentials)
                        if not self._same_identity(original,verified_identity(self.store.account(account_id)['game'],credentials,fresh)):
                            raise GameError('role_shape')
                        summary=fresh
                    await self._salt_session(job_id,action,account_id,options,main_client,credentials,summary,role_body,expected_field=field_id,continuation=continuation)
                    prior=self.store.setting('saltConnection:'+account_id,{})
                    self.store.set_setting('saltConnection:'+account_id,{**prior,'state':'finished','lastSeenAt':int(time.time())})
                    return
                except (GameError,aiohttp.ClientError,OSError,asyncio.TimeoutError) as exc:
                    if isinstance(exc,GameError) and exc.kind!='salt_disconnected':raise
                    prior=self.store.setting('salt:'+account_id,{})
                    field_id=field_id or prior.get('battlefieldId')
                    if action=='salt_probe' and attempt==8:raise GameError('salt_disconnected') from None
                    delay=min(2**min(attempt,4),15)
                    self.store.set_setting('saltConnection:'+account_id,{'state':'reconnecting','attempt':attempt+1,'retryAt':int(time.time())+delay,'note':'掉线后自动重连'})
                    self.item(job_id,account_id,'running','盐场重连',f'掉线，{delay} 秒后第 {attempt+1} 次重连')
                    self.store.log(job_id,account_id,'盐场连接中断，正在自动重连','warning')
                    deadline=time.monotonic()+delay
                    follower=continuation.get('follower')
                    field_deadline=getattr(follower,'field_deadline',None)
                    if field_deadline is not None:deadline=min(deadline,field_deadline)
                    attempt+=1
                    while time.monotonic()<deadline:
                        await self.checkpoint(job_id,account_id)
                        await asyncio.sleep(min(.25,max(0,deadline-time.monotonic())))

    async def _salt_session(self,job_id,action,account_id,options,main_client,credentials,summary,role_body,*,expected_field=None,continuation=None):
        await self.checkpoint(job_id,account_id)
        role=role_body.get('role',role_body)
        roster=parse_roster(await self._salt_read(main_client,'legion_getinfo',{}),account_id=account_id,
            own_role_id=summary['roleId'],legion_id=role.get('legionId'))
        self.store.set_setting('club:'+account_id,roster)
        direct=options.get('mode') in ('direct','random','avoid')
        member=validate_target(roster,summary['roleId'] if direct else options['leaderRoleId'],account_id=account_id,
            own_role_id=summary['roleId'],legion_id=options['legionId'],allow_self=direct)
        options={**options,'leaderName':member['name']}
        await self.checkpoint(job_id,account_id)
        info=(await self._salt_read(main_client,'legion_getbattlefield',{})).get('info')
        if expected_field and (not isinstance(info,dict) or info.get('battlefieldId')!=expected_field):raise GameError('salt_absent')
        async with self.salt_factory(salt_credentials(credentials,info)) as client:
            from salt_actions import ActionFollower
            controller=ActionFollower if 'mode' in options or self.hub.provider(credentials) in ('dream','dianfeng') else Follower
            kwargs={'policy':options} if controller is ActionFollower else {}
            follower=controller(client,info['battlefieldId'],summary['roleId'],options['leaderName'],speed=options['speed'],
                leader_role_id=options['leaderRoleId'],legion_id=options['legionId'],**kwargs)
            if continuation is not None:
                previous=continuation.get('follower')
                if previous is not None and type(previous) is controller and previous.field_id==info['battlefieldId']:
                    previous.client=client;follower=previous
                continuation['follower']=follower
            field=await self._salt_snapshot(job_id,account_id,follower)
            status=self._salt_status(field,options,follower)
            self.store.set_setting('salt:'+account_id,status)
            if action=='salt_probe':
                self.item(job_id,account_id,'done','盐场状态','已读取战场、成员位置和行军目标')
                return
            if self._salt_ended(field):
                self._salt_finish(job_id,account_id,status)
                return
            if info.get('canEnterWar') is not True:raise GameError('salt_unavailable')
            await self.checkpoint(job_id,account_id)
            await client.request('war_enterbattlefield',{'battlefieldId':field.id,'useGzip':False})
            field=await self._salt_snapshot(job_id,account_id,follower)
            if self._salt_ended(field):
                self._salt_finish(job_id,account_id,self._salt_status(field,options,follower))
                return
            if field.me.get('state')=='watching':
                field=await self._salt_deploy(job_id,account_id,client,follower,field,role_body)
            last_note=None
            while True:
                await self.checkpoint(job_id,account_id)
                field=await self._salt_snapshot(job_id,account_id,follower)
                status=self._salt_status(field,options,follower)
                if self._salt_ended(field):
                    self._salt_finish(job_id,account_id,status)
                    return
                if field.me.get('state')=='watching':
                    await self._salt_deploy(job_id,account_id,client,follower,field,role_body)
                    continue
                # A fresh checkpoint immediately precedes every consuming/move action.
                await self.checkpoint(job_id,account_id)
                if time.monotonic()-field.received>3:continue
                note=await follower.step(field)
                self.store.set_setting('salt:'+account_id,{**status,'note':note})
                self.item(job_id,account_id,'running',('避战刨地' if options.get('mode')=='avoid' else '随机刨地') if options.get('mode') in ('random','avoid') else '盐场跟随',note)
                if note!=last_note:self.store.log(job_id,account_id,note)
                last_note=note
                await asyncio.sleep(0.5 if controller is ActionFollower else 3)

    async def _salt_deploy(self,job_id,account_id,client,follower,field,role_body):
        """Deploy a ready/free-revived role; never issue war_resurrect."""
        await self.checkpoint(job_id,account_id)
        team=formation(role_body,field.me)
        uncertain=False
        try:
            await client.request('war_setbattleteam',{'battlefieldId':field.id,**team})
        except GameError as exc:
            if exc.kind!='uncertain':raise
            uncertain=True
        except (aiohttp.ClientError,OSError,asyncio.TimeoutError):uncertain=True
        try:fresh=await self._salt_snapshot(job_id,account_id,follower)
        except GameError as exc:
            if exc.kind=='salt_disconnected':raise GameError('uncertain') from None
            raise
        if self._salt_ended(fresh):return fresh
        if fresh.code!=field.code or fresh.me.get('state') not in ('idle','march','combat'):
            raise GameError('uncertain')
        # Native fields echo the actual equipped team. Older CS fields may
        # omit these keys; an explicit mismatch can never acknowledge deploy.
        for name,value in team.items():
            if name in fresh.me and fresh.me[name]!=value:raise GameError('uncertain')
        self.store.log(job_id,account_id,'免费复活/布阵后角色状态已复核'+('，未重复发送' if uncertain else ''))
        return fresh

    async def _run(self,job_id,action,account_ids,options=None):
        try:
            await asyncio.gather(*(self._one(job_id,action,x,options) for x in account_ids))
            items=self.store.rows('SELECT state FROM items WHERE job_id=?',(job_id,))
            states={x['state'] for x in items}
            final='done' if states=={'done'} else 'stopped' if states<={'done','stopped'} else 'partial'
            self.store.execute('UPDATE jobs SET state=?,finished_at=? WHERE id=?',(final,now(),job_id))
        except asyncio.CancelledError:
            self.store.execute("UPDATE jobs SET state='interrupted',finished_at=? WHERE id=?",(now(),job_id))
            raise

    def _workflow_scheduled(self,account_id):
        try:
            record=load_policy(self.store,account_id)
            return record.get('configured') is True and record['policy']['schedule']['enabled']
        except ValueError:
            return False

    def _daily_schedule_ids(self,setting,provider=None):
        mapping={'创世':'cs','无双':'wushuang','梦想':'dream','巅峰':'dianfeng'}
        return [a['id'] for a in self.store.accounts()
                if a['state']=='verified' and mapping.get(a['game']) in SUPPORTED_DAILY_PROVIDERS
                and (mapping.get(a['game'])==provider if provider else self.store.setting('schedule:'+mapping[a['game']]) is None)
                and not self.store.busy(a['id']) and not self._workflow_scheduled(a['id'])
                and (setting.get('group','全部')=='全部' or a['group_name']==setting['group'])]

    async def scheduler(self):
        while True:
            backup_tick(self)
            guard_tick(self)
            farm_tick(self)
            registration_tick(self)
            setting=self.store.setting('schedule',{'enabled':False,'time':'08:05','group':'全部'})
            clock=dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))
            today=clock.date().isoformat()
            if setting.get('enabled') and clock.strftime('%H:%M')==setting.get('time') and self.store.setting('last_scheduled_date')!=today:
                ids=self._daily_schedule_ids(setting)
                self.store.set_setting('last_scheduled_date',today)
                if ids: self.create('daily',ids)
            for provider in ('cs','wushuang','dream','dianfeng'):
                scoped=self.store.setting('schedule:'+provider)
                if isinstance(scoped,dict) and scoped.get('enabled') and clock.strftime('%H:%M')==scoped.get('time') and self.store.setting('last_scheduled_date:'+provider)!=today:
                    self.store.set_setting('last_scheduled_date:'+provider,today)
                    ids=self._daily_schedule_ids(scoped,provider)
                    if ids:self.create('daily',ids)
            for ticket in claim_due_workflows(self.store,now=clock):
                if ticket['state']!='queued':continue
                try:
                    self.create('daily_workflow',[ticket['accountId']],schedule_ticket=ticket)
                except ValueError:
                    self.store.log(None,ticket['accountId'],'日常清单定时未启动：账号当前状态不满足，未补跑','warning')
            await asyncio.sleep(15)

    async def close(self):
        tasks=list(self.guard_tasks.values())+list(self.farm_tasks.values())+list(self.farm_registration_tasks.values())+list(self.tasks.values())
        for task in tasks: task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError,Exception): await task
        if self.maintenance_task:
            await asyncio.shield(self.maintenance_task)
        await self.warm_sessions.close()
