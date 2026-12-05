"""Persistent, one-day arena goals. All battles go through Runner.arena_run."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import time
import uuid

from arena_policy import BJ, normalize_arena_policy
from arena_state import parse_arena_rank
from arena_task import blocking_attempt
from game_client import GameError, role_summary
from session_hub import account_session
from storage import verified_identity

PREFIX = 'arenaGuard:'
ACTIVE = {'queued', 'running', 'paused'}
PROVIDERS = {'创世': 'cs', '无双': 'wushuang'}


def local_now():
    return dt.datetime.now(BJ)


def _binding(identity):
    return json.loads(json.dumps(identity))


def public_guard(record):
    return {k: v for k, v in record.items() if k != 'identity'} if isinstance(record, dict) else None


def _account(store, aid):
    account = store.account(aid)
    if account['game'] not in PROVIDERS or account['state'] != 'verified':
        raise ValueError('请选择已验证的创世或无双账号')
    identity = verified_identity(account['game'], account['credentials'], account['summary'])
    if identity[2] is None:
        raise ValueError('请先验证本号区服')
    return account, identity


def configure_guard(runner, ids, action, policy=None, *, clock=None):
    """Validate the whole batch before changing it. Start never arms tomorrow."""
    store = runner.store
    if (not isinstance(ids, list) or not 1 <= len(ids) <= 200
            or any(type(aid) is not str for aid in ids) or len(set(ids)) != len(ids)):
        raise ValueError('请选择不同账号')
    if action not in {'save', 'start', 'stop'}:
        raise ValueError('请选择保存目标、开启今日守榜或停止')
    if action == 'save':
        if not isinstance(policy, dict) or set(policy) - {'targetRank', 'floorRank'}:
            raise ValueError('请填写目标名次和保底名次')
        target = normalize_arena_policy({'targetRank': policy.get('targetRank')}).target_rank
        floor = policy.get('floorRank', target)
        if type(floor) is not int or not target <= floor <= 1_000_000:
            raise ValueError('保底名次不能优于冲榜目标')
    elif policy is not None:
        raise ValueError('请先单独保存目标')
    clock = (clock or local_now()).astimezone(BJ)
    records = []
    available = {a['id'] for a in store.accounts()}
    for aid in ids:
        if aid not in available:
            raise ValueError('账号不存在')
        record = store.setting(PREFIX + aid)
        if action == 'stop':
            records.append((aid, record))
            continue
        account, identity = _account(store, aid)
        if action == 'save':
            # Keep this day's activation only when the same role is still bound.
            same = isinstance(record, dict) and record.get('identity') == _binding(identity)
            record = {**(record if same else {}), 'accountId': aid,
                      'provider': identity[0], 'roleId': identity[3], 'serverId': identity[2],
                      'identity': _binding(identity), 'targetRank': target, 'floorRank': floor,
                      'enabled': record.get('enabled', False) if same else False}
            if not record['enabled']:
                record.update(state='saved', note='目标已保存，开启后自动冲榜并守榜')
            record['nextCheckAt'] = 0
        else:
            if not isinstance(record, dict) or record.get('identity') != _binding(identity):
                raise ValueError('请先为每个所选账号保存目标')
            if blocking_attempt(store.setting('arenaAttempt:' + aid)):
                raise ValueError('此账号上次正式挑战结果待核实，请先查看任务记录')
            if store.busy(aid):
                raise ValueError('此账号已有任务，请等待结束再开启守榜')
            record = {**record, 'enabled': clock.hour < 22, 'day': clock.date().isoformat(),
                      'state': 'waiting' if clock.hour < 22 else 'ended',
                      'note': '今日守榜已开启，22:00 自动结束' if clock.hour < 22 else '今日已过22:00，目标已保留',
                      'nextCheckAt': 0, 'lastJobId': None}
        records.append((aid, record))
    for aid, record in records:
        if action == 'stop':
            if not isinstance(record, dict):
                continue
            record = {**record, 'enabled': False, 'state': 'stopped', 'note': '已停止自动冲榜与守榜'}
        record={**record,'revision':uuid.uuid4().hex}
        store.set_setting(PREFIX + aid, record)
        if action == 'stop' and record.get('lastJobId'):
            job = store.rows('SELECT state FROM jobs WHERE id=?', (record['lastJobId'],))
            if job and job[0]['state'] in ACTIVE:
                runner.control(record['lastJobId'], 'stop')
    return {aid: public_guard(store.setting(PREFIX + aid)) for aid in ids}


def stop_guard_for_job(store, job_id):
    for item in store.rows('SELECT account_id FROM items WHERE job_id=?', (job_id,)):
        aid = item['account_id']
        record = store.setting(PREFIX + aid)
        if isinstance(record, dict) and record.get('enabled') and record.get('lastJobId') == job_id:
            store.set_setting(PREFIX + aid, {**record, 'enabled': False, 'state': 'stopped',
                'note': '任务已手动停止或暂停，自动守榜同步关闭'})


def _publish(runner, aid, **changes):
    record = runner.store.setting(PREFIX + aid)
    if not isinstance(record, dict):
        return None
    record = {**record, **changes}
    runner.store.set_setting(PREFIX + aid, record)
    return record


def guard_tick(runner, *, clock=None):
    """No network awaits in scheduler; each read has its own bounded task."""
    clock = (clock or local_now()).astimezone(BJ)
    for account in runner.store.accounts():
        aid = account['id']
        record = runner.store.setting(PREFIX + aid)
        if not isinstance(record, dict) or not record.get('enabled'):
            continue
        if record.get('day') != clock.date().isoformat() or clock.hour >= 22:
            _publish(runner, aid, enabled=False, state='ended', note='今日守榜已结束，目标已保留')
            jid = record.get('lastJobId')
            if jid:
                job = runner.store.rows('SELECT state FROM jobs WHERE id=?', (jid,))
                if job and job[0]['state'] in ACTIVE:
                    runner.control(jid, 'stop')
            continue
        if clock.hour < 6 or aid in runner.guard_tasks:
            continue
        if blocking_attempt(runner.store.setting('arenaAttempt:' + aid)):
            _publish(runner, aid, enabled=False, state='held', note='正式挑战结果待核实，已暂停自动任务')
            continue
        if account['state'] != 'verified':
            _publish(runner, aid, enabled=False, state='held', note='账号连接需要重新验证')
            continue
        jid = record.get('lastJobId')
        if jid:
            job = runner.store.rows('SELECT state,control FROM jobs WHERE id=?', (jid,))
            if job and job[0]['control'] in {'stop', 'pause'}:
                stop_guard_for_job(runner.store, jid)
                continue
            view = runner.store.setting('arenaRun:' + aid, {})
            if view.get('jobId') == jid and view.get('state') not in ACTIVE:
                reason = view.get('stopReason')
                if reason in {'arena_ticket_reserve', 'arena_tickets_low', 'arena_tickets_unknown',
                              'arena_unresolved', 'uncertain', 'role_shape', 'arena_rank_unknown',
                              'arena_clock_unknown', 'arena_runtime', 'arena_phase'}:
                    _publish(runner, aid, enabled=False, state='held', note=view.get('note', '请查看本号任务结果'))
                    continue
        if runner.store.busy(aid) or clock.timestamp() < record.get('nextCheckAt', 0):
            continue
        task = asyncio.create_task(_check_rank(runner, aid))
        runner.guard_tasks[aid] = task
        task.add_done_callback(lambda _, account_id=aid: runner.guard_tasks.pop(account_id, None))


async def _check_rank(runner, aid):
    """Only role and rank reads, under the shared account lock and connection cap."""
    try:
        async with runner.locks.setdefault(aid, asyncio.Lock()):
            async with runner.limit:
                record = runner.store.setting(PREFIX + aid)
                if not record or not record.get('enabled') or runner.store.busy(aid):
                    return
                account, identity = _account(runner.store, aid)
                if record.get('identity') != _binding(identity):
                    raise GameError('role_shape')
                credentials = account_session(account['credentials'], account['summary'])
                if credentials.get('auth'):
                    credentials = await runner.refresh(credentials)
                if _binding(verified_identity(account['game'], credentials, account['summary'])) != record['identity']:
                    raise GameError('role_shape')
                params = runner.hub.role_params(credentials)
                async with runner.arena_factory(credentials) as client:
                    before = role_summary(await client.request('role_getroleinfo', params), credentials)
                    rank_body = await client.request('arena_getarearank', {'rankType': 2, 'minRank': 0, 'maxRank': 0})
                    after = role_summary(await client.request('role_getroleinfo', params), credentials)
                    for summary in (before, after):
                        if _binding(verified_identity(account['game'], credentials, summary)) != record['identity']:
                            raise GameError('role_shape')
                    rank = parse_arena_rank(rank_body, provider=identity[0],
                        own_role_id=identity[3], own_server_id=identity[2])
        # A stop/delete/save during the read takes effect before any queue mutation.
        current = runner.store.setting(PREFIX + aid)
        if (not current or not current.get('enabled') or current.get('identity') != record['identity']
                or current.get('revision') != record.get('revision')):
            return
        clock = local_now()
        if current.get('day') != clock.date().isoformat() or not 6 <= clock.hour < 22:
            return
        value = rank['rank']
        if type(value) is not int or value <= 0:
            _publish(runner, aid, enabled=False, state='held', note='当前尚无可核实排名，请查看竞技场报名状态')
            return
        reached = value <= current['targetRank']
        _publish(runner, aid, currentRank=value, currentScore=rank['score'], observedAt=int(time.time()),
                 state='guarding' if reached else 'waiting', nextCheckAt=clock.timestamp() + 60,
                 note='已达目标，定时检查掉榜后补打' if reached else '继续寻找可战胜的对手')
        if reached or runner.store.busy(aid) or blocking_attempt(runner.store.setting('arenaAttempt:' + aid)):
            return
        jid = runner.create('arena_run', [aid], {'targetRank': current['targetRank']})
        _publish(runner, aid, lastJobId=jid, state='climbing', nextCheckAt=clock.timestamp() + 180,
                 note='自动冲榜中，达到目标后转入守榜')
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # No session details or raw server responses in persisted public status.
        current = runner.store.setting(PREFIX + aid)
        if (not current or not current.get('enabled')
                or current.get('revision') != (record or {}).get('revision')):
            return
        if isinstance(exc, ValueError) or getattr(exc, 'kind', None) in {'role_shape', 'authentication', 'arena_identity'}:
            _publish(runner, aid, enabled=False, state='held', note='账号身份或连接需要重新验证')
        else:
            _publish(runner, aid, state='waiting', nextCheckAt=local_now().timestamp() + 120,
                     note='本次排名读取未完成，两分钟后自动重查')
