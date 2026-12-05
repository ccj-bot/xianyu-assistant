"""Account-serial growth to 80 yi, followed by a human mainline checkpoint.

The two tasks end their queue items and release the game connection. They do
not start battles, poll while a person is playing, or chain into Legacy draws.
"""
from __future__ import annotations

import asyncio

from bootstrap_config import verified_bootstrap_config
from bootstrap_growth import (TARGET_POWER, growth_stop_reason, next_growth_step,
                              verify_growth_step)
from feature_run import (FeatureRun, FeatureStop, execute_feature,
                         mark_feature_interrupted)
from game_client import GameError


NOTES = {
    'bootstrap_ready': '已通关8000关且主公6000级，可以继续一键抽功法',
    'bootstrap_manual': '已达到80亿，请打开游戏推过8000关，再刷新起号进度',
    'bootstrap_lord_needed': '主线已通关8000关，功法还需主公6000级；请补齐后刷新',
    'bootstrap_read': '已刷新当前战力与主线进度',
    'bootstrap_resources': '现有资源暂不足以继续养成，请查看本号缺项后再继续',
    'bootstrap_shape': '养成状态不完整，请重新读取角色',
    'bootstrap_config': '当前养成配置版本尚未核实，已停止消耗',
    'bootstrap_transition': '养成回执或实际变化尚未确认，未继续执行',
}


def bootstrap_options(options):
    if type(options) is not dict or options:
        raise ValueError('起号目标固定为80亿，请使用当前已有资源执行')
    return {}


def mark_bootstrap_interrupted(store, account_id):
    mark_feature_interrupted(store, account_id, 'bootstrap')


def bootstrap_snapshot(body):
    role = body.get('role', body) if isinstance(body, dict) else None
    if not isinstance(role, dict) or not isinstance(role.get('lord'), dict):
        raise FeatureStop('bootstrap_shape')
    power, level, lord = role.get('power'), role.get('levelId'), role['lord'].get('level')
    if (type(power) is not int or power < 0 or type(level) is not int or level < 1
            or type(lord) is not int or lord < 1):
        raise FeatureStop('bootstrap_shape')
    ready = level >= 8001 and lord >= 6000
    reached = power >= TARGET_POWER
    stage = 'ready_for_legacy' if ready else 'waiting_manual_mainline' if reached else 'growing'
    return role, {'power': power, 'targetPower': TARGET_POWER, 'currentLevelId': level,
        'completedLevels': level - 1, 'lordLevel': lord, 'targetReached': reached,
        'readyForLegacy': ready, 'stage': stage, 'resourceReason': None}


class _BootstrapRun(FeatureRun):
    def __init__(self, *args, execute):
        self.execute = execute
        super().__init__(*args, key='bootstrap', title='一键80亿' if execute else '起号进度',
            initial={'stage': 'growing', 'power': None, 'targetPower': TARGET_POWER,
                     'currentLevelId': None, 'completedLevels': None, 'lordLevel': None,
                     'actions': 0, 'targetReached': False, 'readyForLegacy': False})

    async def snapshot(self):
        role, view = bootstrap_snapshot(await self.role())
        self.publish(**view)
        return role

    def checkpoint_reason(self):
        if self.view['readyForLegacy']:
            return 'bootstrap_ready'
        if self.view['targetReached']:
            if self.view['completedLevels'] >= 8000 and self.view['lordLevel'] < 6000:
                return 'bootstrap_lord_needed'
            return 'bootstrap_manual'
        return None

    async def work(self):
        if self.provider != 'dream':
            raise GameError('unsupported')
        role = await self.snapshot()
        self.ensure_clear()  # Reads show progress but never erase a held write.
        reached = self.checkpoint_reason()
        if reached or not self.execute:
            raise FeatureStop(reached or 'bootstrap_read', 'done')
        config = await verified_bootstrap_config(self.client)
        while True:
            await self.checkpoint()
            step = next_growth_step(role, config)
            if step is None:
                self.publish(stage='resources_needed', resourceReason=growth_stop_reason(role, config))
                raise FeatureStop('bootstrap_resources')
            self.publish(phase='growing', actionLabel=step['label'])
            self.runner.item(self.job_id, self.account_id, 'running', '一键80亿', step['label'])
            before = role

            async def verify(receipt):
                after = await self.snapshot()
                if not verify_growth_step(step, before, after, receipt, config):
                    raise FeatureStop('bootstrap_transition')
                return after

            role = await self.write(step['command'], step['params'], verify)
            self.publish(actions=self.view['actions'] + 1)
            reached = self.checkpoint_reason()
            if reached:
                raise FeatureStop(reached, 'done')
            await asyncio.sleep(.15)


async def run_bootstrap(runner, job_id, account_id, client, credentials, role_params,
                        summary, options, *, execute=False):
    bootstrap_options(options)
    run = _BootstrapRun(runner, job_id, account_id, client, credentials, role_params,
                        summary, execute=execute)
    return await execute_feature(run, run.work, NOTES)
