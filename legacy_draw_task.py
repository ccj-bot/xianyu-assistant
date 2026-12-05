"""Bounded Dream furnace preparation and native draws with durable receipts."""
from dataclasses import asdict, replace
from collections import Counter

from feature_run import FeatureRun, FeatureStop, execute_feature
from game_client import GameError
from legacy_draw_config import verified_legacy_config
from legacy_draw_plan import LegacyDrawOptions, LegacyDrawProgress, plan_legacy_draw
from legacy_draw_state import (active_season, exchange_privilege, legacy_state,
    materials, number, quality, reconcile, require,project_draw_receipt)


DEFAULTS = {
    'drawCount': 100, 'maxPreparationDraws': 20000, 'maxDiamondSpeedup': 70000,
    'autoPrepareFurnace': True, 'stopOnRare': True, 'resolveOwnNewLowQuality': True,
    'allowExchangeExp': False, 'maxExchangeDust': 0,
    'keepOnlyRare': False,
}
NOTES = {
    'done': '本轮抽取完成，已核对功法实例、经验、材料和钻石',
    'legacy_shape': '功法字段不完整，已停止',
    'legacy_config': '游戏配置版本尚未匹配，未执行抽取',
    'legacy_locked': '需主公6000级且通关8000关，未执行抽取',
    'legacy_season': '当前服务赛季与已核验日历不一致，已停止',
    'legacy_inventory': '残卷或钻石库存未核实，已停止',
    'legacy_receipt': '回执与最新库存或功法状态不一致，已保留待核实记录且不重发',
    'legacy_waiting': '丹炉正在升级；本轮加速预算不足，稍后可重新启动继续',
    'legacy_prepare_disabled': '丹炉尚未达到10级，当前未开启自动准备',
    'legacy_options': '抽取选项不合法，未执行操作',
    'insufficient_dust': '残卷不足，本轮已停止',
    'preparation_material_reserve': '已保留目标抽取所需残卷，当前准备材料不足',
    'preparation_draw_budget_exhausted': '已达到本轮准备抽数上限',
    'bag_full_no_safe_cleanup': '功法背包已满，没有可安全分解的本轮新低品质功法',
}


def legacy_draw_options(options):
    if type(options) is not dict or set(options) - set(DEFAULTS):
        raise ValueError('功法抽取选项不合法')
    value = {**DEFAULTS, **options}
    for key in ('autoPrepareFurnace', 'stopOnRare', 'resolveOwnNewLowQuality', 'allowExchangeExp', 'keepOnlyRare'):
        if type(value[key]) is not bool:
            raise ValueError('功法抽取开关必须为布尔值')
    for key, maximum in (('drawCount', 100000), ('maxPreparationDraws', 100000),
                         ('maxDiamondSpeedup', 1000000), ('maxExchangeDust', 100000000)):
        if type(value[key]) is not int or not 0 <= value[key] <= maximum:
            raise ValueError('功法抽取预算超出范围')
    if value['drawCount'] < 1:
        raise ValueError('抽取数量至少为1')
    return value


class _LegacyDrawRun(FeatureRun):
    def __init__(self, *args, options):
        super().__init__(*args, key='cultivation', title='功法抽取',
                         initial={'readOnly': False, 'draws': 0, 'preparationDraws': 0,
                                  'diamondSpeedupSpent': 0, 'exchangeDustSpent': 0})
        self.options = options
        self.progress = None
        self.config = None

    @property
    def ledger_key(self):
        return 'legacyDrawLedger:' + self.account_id

    def gate(self, body):
        role = body.get('role')
        require(type(role) is dict)
        lord = role.get('lord')
        require(type(lord) is dict)
        if number(lord.get('level')) < 6000 or number(role.get('levelId'), 1) < 8001:
            raise FeatureStop('legacy_locked', 'locked')
        return role

    async def snapshot(self):
        # Gate entry once. The fresh role after getinfo verifies identity,
        # eligibility and materials for every subsequent receipt.
        if not getattr(self,'snapshot_started',False):
            self.gate(await self.role())
        body = await self.client.request('legacy_getinfo', {})
        state = legacy_state(body, self.summary['roleId'], self.summary.get('serverId'))
        fresh = await self.role()
        role = self.gate(fresh)
        now = getattr(self.client, 'server_time_ms', None)
        season = active_season(self.config, state, role, now)
        snapshot = {'provider': self.provider, 'roleId': self.summary['roleId'],
            'serverId': self.summary.get('serverId'), 'serverTimeMs': now,
            'moduleUnlocked': True, 'seasonActive': True, 'activeScheduleId': season['id'],
            'exchangeExpUnlocked': exchange_privilege(self.config, season, role), 'roleLegacy': state}
        stock = materials(fresh, self.provider, self.summary['roleId'], self.summary.get('serverId'))
        self.snapshot_started=True
        self.publish_snapshot(snapshot,stock)
        return snapshot, stock

    def publish_snapshot(self,snapshot,stock):
        state=snapshot['roleLegacy']
        rare=[row for row in state['legacyStorage'].values() if quality(self.config,row)==7]
        counts=Counter(row['legacyId'] for row in rare)
        self.publish(furnaceLevel=state['createLevelId'], furnaceExp=state['exp'],
                     furnaceEndTime=state['createLevelEndTime'], scheduleId=state['scheduleId'],
                     dust=stock['items'][37007], diamond=stock['diamond'],
                     exchangeExpUnlocked=snapshot['exchangeExpUnlocked'],keptRareCount=len(rare),
                     keptRareNames=sorted({self.config['LegacyConf'][str(row['legacyId'])].get('name',str(row['legacyId'])) for row in rare}),
                     keptRares=[{'legacyId':lid,'name':self.config['LegacyConf'][str(lid)].get('name',str(lid)),'count':count} for lid,count in sorted(counts.items())])

    def planner_options(self):
        value = self.options
        return LegacyDrawOptions(draw_count=value['drawCount'],
            max_preparation_draws=value['maxPreparationDraws'],
            max_diamond_speedup=value['maxDiamondSpeedup'],
            stop_on_quality=7 if value['stopOnRare'] else None,
            allow_exchange_exp=value['allowExchangeExp'], max_exchange_dust=value['maxExchangeDust'],
            allow_resolve_own_new_low_quality=value['resolveOwnNewLowQuality'],
            keep_only_rare=value['keepOnlyRare'])

    def record_progress(self, command, params, phase, before, after, added):
        progress = self.progress
        updates = {}
        if command == 'legacy_create':
            field = 'preparation_draws' if phase == 'preparation' else 'target_draws'
            updates[field] = getattr(progress, field) + params['num']
            updates['created_uids'] = progress.created_uids + added
            updates['best_quality'] = max(progress.best_quality,
                *(quality(self.config, after['legacyStorage'][uid]) for uid in added))
        elif command == 'legacy_speedcreatelevel':
            updates.update(diamond_speedup_spent=progress.diamond_speedup_spent + params['diamond'],
                           pending_upgrade_from_level=None)
        elif command == 'legacy_exchangeexp':
            updates['exchange_dust_spent'] = progress.exchange_dust_spent + params['itemCnt']
        elif command == 'legacy_upgradecreatelevel':
            updates['pending_upgrade_from_level'] = before['createLevelId']
        self.progress = replace(progress, **updates)
        self.publish(draws=self.progress.target_draws, preparationDraws=self.progress.preparation_draws,
            diamondSpeedupSpent=self.progress.diamond_speedup_spent,
            exchangeDustSpent=self.progress.exchange_dust_spent, bestQuality=self.progress.best_quality)

    async def dispatch(self, plan, snapshot, stock):
        action = plan['action']
        command, params = action['command'], action['params']
        before = snapshot['roleLegacy']
        # This sanitized ledger includes the exact intent and confirmed-only
        # progress. FeatureRun commits the shared in-flight barrier next.
        self.runner.store.set_setting(self.ledger_key, {
            'jobId': self.job_id, 'provider': self.provider,
            'roleId': self.summary['roleId'], 'serverId': self.summary.get('serverId'),
            'command': command, 'params': params, 'costs': plan.get('costs', []),
            'status': 'intent', 'progress': asdict(self.progress),
            'before': {'level': before['createLevelId'], 'exp': before['exp'],
                       'diamond': stock['diamond'], 'dust': stock['items'][37007]},
        })

        async def verify(receipt):
            projected=project_draw_receipt(self.config,command,params,before,stock,receipt,
                                          self.summary['roleId'],self.summary.get('serverId'))
            if projected is not None:
                self.fast_receipts=True
                state,after_stock,added=projected
                after_snapshot={**snapshot,'roleLegacy':state,'serverTimeMs':getattr(self.client,'server_time_ms',snapshot['serverTimeMs'])}
                # Refresh the complete role at each cleanup and after 50 draws.
                # A final read below also covers short tails and stop-on-rare.
                if command=='legacy_resolve' or (self.progress.target_draws+params['num'])%50==0:
                    observed,observed_stock=await self.snapshot()
                    require(observed['roleLegacy']==state and observed_stock==after_stock,'legacy_receipt')
                    after_snapshot,after_stock=observed,observed_stock
                else:self.publish_snapshot(after_snapshot,after_stock)
                return after_snapshot,after_stock,added
            after_snapshot, after_stock = await self.snapshot()
            added = reconcile(self.config, command, params, before, stock, receipt,
                after_snapshot['roleLegacy'], after_stock, self.summary['roleId'], self.summary.get('serverId'))
            return after_snapshot, after_stock, added

        after_snapshot, after_stock, added = await self.write(command, params, verify)
        self.record_progress(command, params, plan['phase'], before,
                             after_snapshot['roleLegacy'], added)
        ledger = self.runner.store.setting(self.ledger_key)
        self.runner.store.set_setting(self.ledger_key, {**ledger, 'status': 'confirmed',
            'progress': asdict(self.progress), 'after': {
                'level': after_snapshot['roleLegacy']['createLevelId'],
                'exp': after_snapshot['roleLegacy']['exp'],
                'diamond': after_stock['diamond'], 'dust': after_stock['items'][37007]}})
        return after_snapshot, after_stock

    async def work(self):
        if self.provider != 'dream':
            raise GameError('unsupported')
        self.ensure_clear()
        self.config = await verified_legacy_config(self.client)
        snapshot, stock = await self.snapshot()
        state = snapshot['roleLegacy']
        self.progress = LegacyDrawProgress(provider=self.provider,
            role_id=self.summary['roleId'], server_id=self.summary.get('serverId'),
            schedule_id=state['scheduleId'], initial_uids=tuple(sorted(state['legacyStorage'])),
            best_quality=max((quality(self.config,row) for row in state['legacyStorage'].values()),default=0)
                         if self.options['keepOnlyRare'] else 0)
        options = self.planner_options()
        while True:
            await self.checkpoint()
            state = snapshot['roleLegacy']
            if state['createLevelId'] < 10 and not self.options['autoPrepareFurnace']:
                raise FeatureStop('legacy_prepare_disabled')
            # Expired upgrades are settled only by getinfo. A stale deadline
            # must never submit the same upgrade again after a manual restart.
            if 0 < state['createLevelEndTime'] <= snapshot['serverTimeMs']:
                old_level = state['createLevelId']
                snapshot, stock = await self.snapshot()
                if snapshot['roleLegacy']['createLevelId'] <= old_level:
                    raise FeatureStop('legacy_waiting', 'waiting')
                self.progress = replace(self.progress, pending_upgrade_from_level=None)
            plan = plan_legacy_draw(self.config, snapshot, stock, options=options, progress=self.progress)
            self.publish(phase=plan['phase'], planReason=plan['reason'])
            if plan['status']!='action' and getattr(self,'fast_receipts',False):
                observed,observed_stock=await self.snapshot()
                require(observed['roleLegacy']==state and observed_stock==stock,'legacy_receipt')
            if plan['status'] == 'complete':
                return
            if plan['status'] == 'wait':
                self.publish(remainingMs=plan['remainingMs'], speedupDiamond=plan.get('speedupDiamond'))
                raise FeatureStop('legacy_waiting', 'waiting')
            if plan['status'] != 'action':
                raise FeatureStop(plan['reason'])
            if plan['action']['command'] == 'legacy_getinfo':
                old_level = snapshot['roleLegacy']['createLevelId']
                snapshot, stock = await self.snapshot()
                if snapshot['roleLegacy']['createLevelId'] <= old_level:
                    raise FeatureStop('legacy_waiting', 'waiting')
                self.progress = replace(self.progress, pending_upgrade_from_level=None)
                continue
            snapshot, stock = await self.dispatch(plan, snapshot, stock)


async def run_legacy_draw(runner, job_id, account_id, client, credentials, role_params,
                          summary, options=None):
    value = legacy_draw_options({} if options is None else options)
    run = _LegacyDrawRun(runner, job_id, account_id, client, credentials, role_params,
                         summary, options=value)
    return await execute_feature(run, run.work, NOTES)
