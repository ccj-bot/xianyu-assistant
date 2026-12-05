"""Mainline state reads and cancellable server-calculated, serial progression."""
from __future__ import annotations

import asyncio
import time

from feature_run import FeatureRun, FeatureStop, execute_feature, mark_feature_interrupted
from game_client import GameError
from mainline_state import (PROVIDERS, mainline_transition, parse_mainline_result,
                            parse_mainline_state, parse_mainline_time)


NOTES = {
    'read_done': '已读取主线当前关卡与已通关数',
    'mainline_target_reached': '已达到目标通关数',
    'mainline_changed': '等待期间主线进度发生变化，已停止并丢弃旧战斗时间',
    'mainline_role_shape': '主线关卡或章节字段不完整，已停止',
    'mainline_time_shape': '服务器战斗时间或对应关卡未核实，已停止',
    'mainline_result_shape': '主线结算回执不完整，未自动重发',
    'mainline_lost': '本关挑战失败，已停止',
    'mainline_no_progress': '结算后未确认关卡推进，已停止并保留待核实记录',
    'mainline_rollback': '主线进度发生回退，已停止并保留待核实记录',
    'mainline_progress_unconfirmed': '结算回执与实际关卡进度不一致，未继续挑战',
    'mainline_timeout': '服务器返回战斗超时，已停止',
}


def mainline_options(options, *, execute=False):
    """Use completed levels in the UI; current native level is one greater."""
    if type(execute) is not bool or type(options) is not dict:
        raise ValueError('主线任务选项无效')
    if not execute:
        if options:
            raise ValueError('主线状态读取不接受额外选项')
        return {}
    if (set(options) - {'targetCompleted'} or 'targetCompleted' not in options
            or type(options['targetCompleted']) is not int
            or not 1 <= options['targetCompleted'] <= 1_000_000):
        raise ValueError('请设置有效的目标通关数')
    return {'targetCompleted': options['targetCompleted']}


def mark_mainline_interrupted(store, account_id):
    mark_feature_interrupted(store, account_id, 'mainline')


async def wait_mainline(run, seconds):
    """One-second control boundaries keep long native battle waits cancellable."""
    deadline = time.monotonic() + seconds
    while True:
        await run.checkpoint()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        run.publish(phase='waiting', waitRemaining=round(remaining, 2))
        await asyncio.sleep(min(1, remaining))


class _MainlineRun(FeatureRun):
    def __init__(self, runner, job_id, account_id, client, credentials, role_params,
                 summary, options, execute):
        self.options, self.execute = options, execute
        super().__init__(runner, job_id, account_id, client, credentials, role_params,
                         summary, key='mainline', title='主线推关' if execute else '主线状态',
                         initial={'currentLevelId': None, 'completedLevels': None, 'chapter': None,
                                  'targetCompleted': options.get('targetCompleted'), 'battles': 0,
                                  'wins': 0, 'waitRemaining': None})

    async def snapshot(self):
        body = await self.role()
        state = parse_mainline_state(body, provider=self.provider,
                    own_role_id=self.summary['roleId'], own_server_id=self.summary.get('serverId'))
        self.publish(currentLevelId=state.current_level_id,
                     completedLevels=state.completed_levels, chapter=state.chapter)
        return state

    def check_target(self, state):
        if state.completed_levels >= self.options['targetCompleted']:
            raise FeatureStop('mainline_target_reached', 'done')

    async def work(self):
        if self.provider not in PROVIDERS:
            raise GameError('unsupported')
        if self.execute:
            self.ensure_clear()
        current = await self.snapshot()
        if not self.execute:
            if self.held():
                raise FeatureStop('unresolved', 'uncertain')
            raise FeatureStop('read_done', 'done')
        while True:
            self.check_target(current)
            self.publish(phase='calculating', waitRemaining=None)
            seconds = await self.write('fight_calcleveltime', {},
                lambda body: parse_mainline_time(body, current_level_id=current.current_level_id))
            await wait_mainline(self, seconds)
            fresh = await self.snapshot()
            self.check_target(fresh)
            if fresh != current:
                reason = ('mainline_rollback' if fresh.current_level_id < current.current_level_id
                          or fresh.chapter < current.chapter else 'mainline_changed')
                raise FeatureStop(reason)
            self.publish(phase='settling', waitRemaining=None)

            async def verify(body):
                result = parse_mainline_result(body)
                after = await self.snapshot()
                reason = mainline_transition(fresh, after, result)
                # A refused battle is known. Contradictory progress, success
                # without progress and rollbacks keep the write unresolved.
                if reason not in (None, 'mainline_lost', 'mainline_timeout'):
                    raise FeatureStop(reason)
                return after, reason

            current, reason = await self.write('fight_level', {}, verify)
            self.publish(battles=self.view['battles'] + 1,
                         wins=self.view['wins'] + int(reason is None))
            if reason:
                raise FeatureStop(reason)
            # Recalculate each next battle from the newly confirmed role. The
            # previous nextTime is validated but never added as a second wait.


async def run_mainline(runner, job_id, account_id, client, credentials, role_params,
                       summary, options, *, execute=False):
    canonical = mainline_options(options, execute=execute)
    run = _MainlineRun(runner, job_id, account_id, client, credentials, role_params,
                       summary, canonical, execute)
    return await execute_feature(run, run.work, NOTES)
