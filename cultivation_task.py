"""Account-bound cultivation reads and one explicitly requested fragment claim."""
from __future__ import annotations

from cultivation_state import (PROVIDERS, CultivationDataError, claim_rewards, inventory,
                               legacy_snapshot, public_numbers, reconcile_claim)
from feature_run import FeatureRun, FeatureStop, execute_feature, mark_feature_interrupted
from game_client import GameError
from mainline_state import parse_mainline_state


NOTES = {
    'read_done': '已读取功法赛季与挂机状态；领取资格由服务器最终判定',
    'done': '已领取挂机残卷，并核对同角色同赛季的产出状态与库存',
    'cultivation_locked': '主线尚未通关8000关，未请求功法服务',
    'cultivation_mainline_unknown': '主线通关数未核实，未请求功法服务',
    'cultivation_not_established': '服务器尚未返回已建立的功法赛季，未执行领取',
    'cultivation_not_running': '功法挂机尚未开始，未执行领取',
    'cultivation_shape': '功法字段格式未核实，已停止',
    'cultivation_clock': '功法挂机时间与服务器时间不一致，已停止',
    'cultivation_inventory': '材料库存字段不完整，未继续领取',
    'cultivation_receipt': '领取奖励回执不完整，保留待核实记录且不重发',
    'cultivation_season_changed': '功法赛季发生变化，保留待核实记录且不重发',
    'cultivation_unconfirmed': '尚未确认本次挂机进度变化，保留待核实记录且不重发',
    'cultivation_inventory_mismatch': '领取奖励与库存变化不一致，保留待核实记录且不重发',
    'rejected': '服务器未接受本次领取，可能尚未达到领取时长或当前赛季条件；未重试',
}


def cultivation_options(options, *, execute=False):
    if type(execute) is not bool or type(options) is not dict or options:
        raise ValueError('功法读取或单次领取不接受额外选项')
    return {}


def mark_cultivation_interrupted(store, account_id):
    mark_feature_interrupted(store, account_id, 'cultivation')


class _CultivationRun(FeatureRun):
    def __init__(self, runner, job_id, account_id, client, credentials, role_params,
                 summary, execute):
        self.execute = execute
        super().__init__(runner, job_id, account_id, client, credentials, role_params,
                         summary, key='cultivation',
                         title='领取挂机残卷' if execute else '功法状态',
                         initial={'mainlineCompleted': None, 'legacy': None,
                                  'rewards': [], 'claims': 0, 'readOnly': not execute})

    def parse(self, body):
        return legacy_snapshot(body, provider=self.provider,
                               role_id=self.summary['roleId'],
                               server_id=self.summary.get('serverId'),
                               server_time_ms=getattr(self.client, 'server_time_ms', None))

    def gate_body(self, body):
        try:
            state = parse_mainline_state(body, provider=self.provider,
                         own_role_id=self.summary['roleId'],
                         own_server_id=self.summary.get('serverId'))
        except GameError as exc:
            if exc.kind == 'role_shape':
                raise
            raise FeatureStop('cultivation_mainline_unknown') from None
        self.publish(mainlineCompleted=state.completed_levels)
        if state.completed_levels < 8000:
            raise FeatureStop('cultivation_locked', 'locked')

    async def snapshot(self):
        self.gate_body(await self.role())
        await self.checkpoint()
        body = await self.client.request('legacy_getinfo', {})
        state = self.parse(body)
        role = await self.role()
        # The second role read binds the account before publishing or writing.
        self.gate_body(role)
        self.publish(legacy=public_numbers(state))
        return state, role

    async def work(self):
        if self.provider not in PROVIDERS:
            raise GameError('unsupported')
        if self.execute:
            self.ensure_clear()
        before, role = await self.snapshot()
        if not self.execute:
            if self.held():
                raise FeatureStop('unresolved', 'uncertain')
            raise FeatureStop('read_done', 'done')
        if before['scheduleId'] is None or before['scheduleId'] <= 0:
            raise FeatureStop('cultivation_not_established', 'locked')
        if before['activeHangUp'] is not True:
            raise FeatureStop('cultivation_not_running')
        before_items = inventory(role)
        self.publish(phase='claiming')

        async def verify(body):
            # Reply ownership comes from the sequenced client request. Supplied
            # identity/season fields may only narrow it, never override it.
            rewards = claim_rewards(body)
            response = body
            receipt = (self.parse(response) if 'roleLegacy' in response else {})
            if 'roleLegacy' not in response:
                # Validate optional top-level and role identity even for a delta
                # reply whose complete Legacy state is only in the later read.
                self.parse({**response, 'roleLegacy': {}})
            receipt['rewards'] = rewards
            after, fresh_role = await self.snapshot()
            reconcile_claim(before, receipt, after, before_items, inventory(fresh_role))
            self.publish(rewards=public_numbers(rewards), claims=1)
            return after

        await self.write('legacy_claimhangup', {}, verify)


async def run_cultivation(runner, job_id, account_id, client, credentials, role_params,
                          summary, options=None, *, execute=False):
    cultivation_options({} if options is None else options, execute=execute)
    run = _CultivationRun(runner, job_id, account_id, client, credentials, role_params,
                          summary, execute)

    async def work():
        try:
            await run.work()
        except CultivationDataError as exc:
            raise FeatureStop(exc.kind) from None

    return await execute_feature(run, work, NOTES)
