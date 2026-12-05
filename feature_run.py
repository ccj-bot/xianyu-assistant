"""Shared account task controls and durable single-request acknowledgments.

Feature modules own their state, eligibility and receipt verification. This
module owns identity checks, progress storage and the no-replay boundary.
"""
from __future__ import annotations

import asyncio
import inspect
import time
import uuid

from game_client import GameError, role_summary
from task_control import WorkflowStopRequested


HELD_STATUSES = frozenset({'in_flight', 'uncertain', 'interrupted'})
ACTIVE_STATES = frozenset({'queued', 'running', 'paused'})
COMMON_NOTES = {
    'controls_changed': '任务控制已变化，本轮已结束；再次启动将重新读取状态',
    'unresolved': '上次请求结果待核实，未自动重发或继续操作',
    'restarted': '服务已重启，旧任务已中断；再次启动将重新读取状态',
    'stopped': '已停止后续操作',
    'role_shape': '角色或区服身份发生变化，已停止',
    'rejected': '游戏拒绝了本次操作，已停止',
    'unsupported': '所选端尚未适配此项操作',
    'uncertain': '请求结果待核实，未自动重发',
    'internal_error': '程序执行异常，未发送新的游戏操作；请检查错误类型',
}


class FeatureStop(Exception):
    def __init__(self, reason, state='partial'):
        self.reason, self.state = reason, state
        super().__init__(reason)


def mark_feature_interrupted(store, account_id, key):
    attempt_key = key + 'Attempt:' + account_id
    attempt = store.setting(attempt_key)
    if isinstance(attempt, dict) and attempt.get('status') == 'in_flight':
        store.set_setting(attempt_key, {**attempt, 'status': 'interrupted'})
    value = store.setting(key + ':' + account_id)
    if isinstance(value, dict) and value.get('state') in ACTIVE_STATES:
        held = isinstance(attempt, dict) and attempt.get('status') in HELD_STATUSES
        reason = 'unresolved' if held else 'restarted'
        store.set_setting(key + ':' + account_id, {
            **value, 'state': 'uncertain' if held else 'interrupted',
            'phase': 'finished', 'stopReason': reason, 'note': COMMON_NOTES[reason],
        })


class FeatureRun:
    def __init__(self, runner, job_id, account_id, client, credentials, role_params,
                 summary, *, key, title, initial=None):
        self.runner, self.job_id, self.account_id = runner, job_id, account_id
        self.client, self.credentials = client, credentials
        self.role_params, self.summary = role_params, summary
        self.key, self.title = key, title
        self.provider = runner.hub.provider(credentials)
        self.revision = runner.control_versions.get(job_id, 0)
        self.view = {**(initial or {}), 'provider': self.provider,
                     'roleId': summary['roleId'], 'serverId': summary.get('serverId'),
                     'jobId': job_id, 'state': 'running', 'phase': 'reading',
                     'stopReason': None, 'note': ''}

    @property
    def attempt_key(self):
        return self.key + 'Attempt:' + self.account_id

    def held(self):
        entry = self.runner.store.setting(self.attempt_key)
        return entry is not None and (
            not isinstance(entry, dict) or entry.get('status') in HELD_STATUSES)

    def ensure_clear(self):
        if self.held():
            raise FeatureStop('unresolved', 'uncertain')

    async def checkpoint(self):
        await self.runner.checkpoint(self.job_id, self.account_id)
        if self.revision != self.runner.control_versions.get(self.job_id, 0):
            raise FeatureStop('controls_changed')

    async def role(self):
        await self.checkpoint()
        body = await self.client.request('role_getroleinfo', self.role_params)
        actual = role_summary(body, self.credentials)
        if (actual['roleId'] != self.summary['roleId']
                or actual.get('serverId') != self.summary.get('serverId')):
            raise GameError('role_shape')
        await self.checkpoint()
        return body

    def publish(self, **changes):
        self.view.update(changes, observedAt=int(time.time()))
        # Feature projectors must already exclude raw responses and secrets.
        self.runner.store.set_setting(self.key + ':' + self.account_id, self.view)
        return dict(self.view)

    def pending_status(self, status):
        entry = self.runner.store.setting(self.attempt_key)
        if isinstance(entry, dict) and entry.get('status') == 'in_flight':
            self.runner.store.set_setting(self.attempt_key, {**entry, 'status': status})

    async def write(self, command, params, verify):
        """Commit before dispatch and confirm only after feature verification.

        ``verify`` accepts the decoded receipt and may read fresh state. A
        refusal is known; every interrupted or unverified write remains held.
        """
        self.ensure_clear()
        await self.checkpoint()
        self.runner.store.set_setting(self.attempt_key, {
            'id': uuid.uuid4().hex, 'jobId': self.job_id, 'provider': self.provider,
            'roleId': self.summary['roleId'], 'serverId': self.summary.get('serverId'),
            'command': command, 'status': 'in_flight', 'requestedAt': int(time.time()),
        })
        try:
            response = await self.client.request(command, params)
            value = verify(response)
            if inspect.isawaitable(value):
                value = await value
            await self.checkpoint()
        except GameError as exc:
            self.pending_status('rejected' if exc.kind == 'rejected' else 'uncertain')
            raise
        except BaseException:
            self.pending_status('uncertain')
            raise
        self.pending_status('confirmed')
        return value

    def finish(self, state, note, reason=None):
        result = self.publish(state=state, phase='finished', stopReason=reason, note=note)
        self.runner.item(self.job_id, self.account_id, state, self.title, note)
        self.runner.store.log(self.job_id, self.account_id, note)
        return result


async def execute_feature(run, work, notes=None):
    """Finish a feature's coroutine without persisting arbitrary error text."""
    messages = {**COMMON_NOTES, **(notes or {})}
    try:
        await work()
    except FeatureStop as exc:
        state = 'uncertain' if run.held() else exc.state
        return run.finish(state, messages.get(exc.reason, '当前状态未核实，已停止'), exc.reason)
    except (WorkflowStopRequested, asyncio.CancelledError):
        run.pending_status('interrupted')
        reason = 'unresolved' if run.held() else 'stopped'
        run.finish('uncertain' if run.held() else 'stopped', messages[reason], reason)
        raise
    except Exception as exc:
        run.pending_status('uncertain')
        reason = exc.kind if isinstance(exc, GameError) else 'uncertain' if run.held() else 'internal_error'
        if not isinstance(exc, GameError):run.publish(errorType=type(exc).__name__)
        state = 'uncertain' if run.held() else 'rejected' if isinstance(exc, GameError) else 'failed'
        return run.finish(state, messages.get(reason, '当前状态未核实，已停止'), reason)
    return run.finish('done', messages.get('done', '本次任务已完成'))
