"""Per-account daily workflow policy, scheduling and serialized execution.

This module only orchestrates already-registered task entry points. It never
opens a game connection and never constructs an arbitrary command. A saved
policy is bound to the verified provider, origin, server and role identity.
Unknown, interrupted or malformed step outcomes stop the run; independent
``partial``/``rejected`` outcomes are recorded and allow later steps to run.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
import datetime as dt
import hashlib
import inspect
import json
import re
import uuid
from collections.abc import Mapping

from storage import verified_identity
from weekly_task import weekly_options
from task_control import WorkflowStopRequested
from task_catalog import lookup_task

POLICY_KEY = 'dailyWorkflow:'
RUNS_KEY = 'workflowRuns:'
RUN_CLAIM_KEY = 'workflowRunClaim:'
SCHEDULE_KEY = 'workflowSchedule:'
SCHEDULE_DAY_KEY = 'workflowScheduleDay:'
MAX_ACCOUNTS = 200
MAX_RUNS = 100
WORKFLOW_PROVIDERS = frozenset({'cs', 'wushuang', 'dream','dianfeng'})
ALLOWED_STEPS = ('daily', 'daily_rewards', 'assets_read', 'items_read',
                 'battle_read', 'weekly_read', 'weekly_run')
CONTINUE_STATUSES = frozenset({'done', 'partial', 'rejected', 'skipped'})
STOP_STATUSES = frozenset({'uncertain', 'interrupted', 'failed', 'stopped'})
STEP_STATUSES = CONTINUE_STATUSES | STOP_STATUSES | {'pending', 'in_flight'}
BINDING_KEYS = ('accountId', 'provider', 'roleId', 'serverId', 'originDigest')
BJ = dt.timezone(dt.timedelta(hours=8))
STATUS_NOTES = {
    'pending': '', 'in_flight': '步骤正在执行', 'done': '步骤已完成',
    'partial': '步骤部分完成，请查看任务详情', 'rejected': '步骤未执行，请查看任务详情',
    'skipped': '步骤已跳过', 'uncertain': '结果待核实；未自动重发',
    'interrupted': '请求已中断，结果待核实；未自动重发',
    'failed': '步骤失败，已停止后续步骤', 'stopped': '已停止后续步骤',
}


def _safe_note(status):
    # Arbitrary callback text may contain response bodies or session secrets.
    # Job-specific trusted summaries belong in the registered helper's log.
    return STATUS_NOTES.get(status, STATUS_NOTES['uncertain'])


def _now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')


def _origin_digest(identity):
    raw = json.dumps(identity[1], ensure_ascii=True, separators=(',', ':')).encode()
    return hashlib.sha256(raw).hexdigest()


def _binding(store, account_id):
    if not isinstance(account_id, str) or not account_id:
        raise ValueError('账号不存在')
    account = store.account(account_id)
    if account.get('state') != 'verified':
        raise ValueError('账号尚未完成连接验证')
    identity = verified_identity(account['game'], account['credentials'], account['summary'])
    provider, _, server_id, role_id = identity
    if provider not in WORKFLOW_PROVIDERS:
        raise ValueError('此游戏端尚未开放工作流')
    if server_id is None:
        raise ValueError('工作流需要已验证的区服身份')
    return {
        'accountId': account_id, 'provider': provider, 'roleId': role_id,
        'serverId': server_id, 'originDigest': _origin_digest(identity),
    }


def _validate_provider_steps(policy, provider):
    for action in policy['steps']:
        task = lookup_task(action)
        if provider not in task.providers:
            raise ValueError('当前游戏端尚未开放此清单步骤：' + task.title)


def _default_policy():
    return {
        'steps': ['daily', 'daily_rewards'],
        'weekly': {'eventTypes': [1, 2], 'targetRounds': None},
        'schedule': {'enabled': False, 'time': '08:05'},
    }


def normalize_policy(raw=None):
    """Validate and deep-copy the small workflow policy schema.

    ``weekly_read``/``weekly_run`` require an explicitly supplied ``weekly``
    object. Weekly execution is therefore opt-in and never enabled by the
    default policy. Unknown keys, duplicate steps, booleans as numbers and
    malformed times are rejected before any storage write.
    """
    if raw is None:
        return _default_policy()
    if not isinstance(raw, Mapping) or set(raw) - {'steps', 'weekly', 'schedule'}:
        raise ValueError('工作流策略字段无效')
    if 'steps' not in raw or not isinstance(raw['steps'], list) or not raw['steps']:
        raise ValueError('工作流至少需要一个步骤')
    steps = []
    for step in raw['steps']:
        if not isinstance(step, str) or step not in ALLOWED_STEPS:
            raise ValueError('工作流步骤尚未开放')
        if step in steps:
            raise ValueError('工作流步骤不能重复')
        steps.append(step)
    if len(steps) > len(ALLOWED_STEPS):
        raise ValueError('工作流步骤过多')
    if 'weekly_read' in steps and 'weekly_run' in steps:
        raise ValueError('周活动只读与执行不能同时选择')
    weekly_supplied = 'weekly' in raw
    if any(step.startswith('weekly_') for step in steps) and not weekly_supplied:
        raise ValueError('选择周活动步骤时必须提供 weekly 策略')
    if weekly_supplied:
        weekly_raw = raw['weekly']
        if not isinstance(weekly_raw, Mapping) or set(weekly_raw) - {'eventTypes', 'targetRounds'}:
            raise ValueError('weekly 策略字段无效')
        try:
            weekly = weekly_options({
                'eventTypes': weekly_raw.get('eventTypes', [1, 2]),
                'targetRounds': weekly_raw.get('targetRounds'),
                'maxActions': 5000,
            })
        except ValueError as exc:
            raise ValueError('weekly 策略无效') from exc
        weekly.pop('maxActions', None)
    else:
        weekly = _default_policy()['weekly']
    schedule_raw = raw.get('schedule', _default_policy()['schedule'])
    if not isinstance(schedule_raw, Mapping) or set(schedule_raw) != {'enabled', 'time'}:
        raise ValueError('schedule 策略字段无效')
    if type(schedule_raw['enabled']) is not bool or not isinstance(schedule_raw['time'], str):
        raise ValueError('schedule 策略无效')
    if not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', schedule_raw['time']):
        raise ValueError('schedule 时间必须为 HH:MM')
    return {'steps': list(steps), 'weekly': deepcopy(weekly),
            'schedule': {'enabled': schedule_raw['enabled'], 'time': schedule_raw['time']}}


def public_policy(record):
    """Project an internal bound record for API output, omitting the origin."""
    if not isinstance(record, Mapping):
        raise ValueError('工作流记录无效')
    if not isinstance(record.get('policy'), Mapping):
        raise ValueError('工作流记录缺少策略')
    result = {key: deepcopy(record[key]) for key in
              ('accountId', 'provider', 'roleId', 'serverId') if key in record}
    result['policy'] = normalize_policy(record['policy'])
    result['configured'] = record.get('configured') is True
    return result


# Compatibility for callers of the first draft. Public callers should use the
# explicitly named helper; load_policy itself returns the internal binding.
_public_record = public_policy


def load_policy(store, account_id):
    """Load an INTERNAL policy record after checking its current identity.

    The returned originDigest is required when freezing queued work. Call
    public_policy before returning a record through a public endpoint.
    """
    binding = _binding(store, account_id)
    saved = store.setting(POLICY_KEY + account_id)
    if saved is None:
        return {**binding, 'policy': _default_policy(), 'configured': False}
    if (not isinstance(saved, Mapping) or not isinstance(saved.get('policy'), Mapping)
            or type(saved.get('configured')) is not bool):
        raise ValueError('已保存的工作流策略损坏')
    policy = normalize_policy(saved['policy'])
    _validate_provider_steps(policy, binding['provider'])
    for key in BINDING_KEYS:
        if saved.get(key) != binding[key]:
            raise ValueError('工作流策略与当前角色身份不一致')
    return {**binding, 'policy': policy, 'configured': saved.get('configured') is True}


def save_policies(store, account_ids, policy):
    """Atomically validate and save one policy for several verified accounts."""
    if (not isinstance(account_ids, list) or not account_ids or len(account_ids) > MAX_ACCOUNTS
            or any(not isinstance(value, str) or not value for value in account_ids)):
        raise ValueError('请选择 1–200 个不同账号')
    if len(set(account_ids)) != len(account_ids):
        raise ValueError('请选择 1–200 个不同账号')
    if not isinstance(policy, Mapping):
        raise ValueError('工作流策略字段无效')
    normalized = normalize_policy(policy)
    records = []
    with store.db:
        store.db.execute('BEGIN IMMEDIATE')
        bindings = [_binding(store, account_id) for account_id in account_ids]
        identities = {(row['provider'], row['originDigest'], row['serverId'], row['roleId'])
                      for row in bindings}
        if len(identities) != len(bindings):
            raise ValueError('所选记录包含同一角色，请只保留一个账号记录')
        for binding in bindings:
            _validate_provider_steps(normalized, binding['provider'])
        records = [{**binding, 'policy': deepcopy(normalized), 'configured': True}
                   for binding in bindings]
        store.db.executemany(
            'INSERT INTO settings(key,value) VALUES(?,?) '
            'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
            [(POLICY_KEY + record['accountId'], json.dumps(record, ensure_ascii=False))
             for record in records])
    return [public_policy(record) for record in records]


def _runs(store, account_id):
    value = store.setting(RUNS_KEY + account_id, [])
    if not isinstance(value, list):
        raise ValueError('工作流运行记录损坏')
    return deepcopy(value)


def load_runs(store, account_id):
    """Return bounded, whitelisted summaries without private frozen bindings."""
    return [_public_run(run) for run in _runs(store, account_id)[-MAX_RUNS:]
            if isinstance(run, Mapping)]


def _put_run(store, account_id, run):
    rows = _runs(store, account_id)
    found = False
    for index, row in enumerate(rows):
        if isinstance(row, Mapping) and row.get('id') == run['id']:
            rows[index] = deepcopy(run); found = True; break
    if not found:
        rows.append(deepcopy(run))
    store.set_setting(RUNS_KEY + account_id, rows[-MAX_RUNS:])


def _find_run(store, account_id, run_id):
    for row in _runs(store, account_id):
        if isinstance(row, Mapping) and row.get('id') == run_id:
            return deepcopy(row)
    return None


def _step_options(policy, step):
    return deepcopy(policy['weekly']) if step.startswith('weekly_') else {}


def _status(value):
    if not isinstance(value, Mapping) or not isinstance(value.get('status'), str):
        return 'uncertain', '步骤未返回受支持的状态'
    status = value['status']
    if status not in CONTINUE_STATUSES | STOP_STATUSES:
        return 'uncertain', '步骤未返回受支持的状态'
    return status, _safe_note(status)


def _public_ticket(ticket):
    if not isinstance(ticket, Mapping):
        return None
    return {key: ticket[key] for key in ('id', 'accountId', 'slot', 'state', 'createdAt')
            if isinstance(ticket.get(key), str)}


def _validate_ticket(ticket, binding, record):
    if ticket is None:
        return
    if (not isinstance(ticket, Mapping) or not isinstance(ticket.get('id'), str)
            or not ticket['id'] or ticket.get('accountId') != binding['accountId']
            or ticket.get('state') != 'queued' or not isinstance(ticket.get('slot'), str)
            or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2} (?:[01][0-9]|2[0-3]):[0-5][0-9]',
                                ticket['slot'])):
        raise ValueError('工作流调度票据无效')
    frozen = ticket.get('policyRecord')
    if (not isinstance(frozen, Mapping) or frozen.get('configured') is not True
            or any(frozen.get(key) != binding[key] for key in BINDING_KEYS)
            or not isinstance(frozen.get('policy'), Mapping)
            or normalize_policy(frozen['policy']) != normalize_policy(record['policy'])):
        raise ValueError('工作流调度票据与策略不一致')


def _claim_run(store, binding, run):
    """Commit the initial in-memory run and a permanent run-ID tombstone."""
    with store.db:
        store.db.execute('BEGIN IMMEDIATE')
        claim_key = RUN_CLAIM_KEY + binding['accountId'] + ':' + run['id']
        if store.db.execute('SELECT 1 FROM settings WHERE key=?', (claim_key,)).fetchone():
            raise ValueError('此运行 ID 已使用；未自动重发')
        existing = _find_run(store, binding['accountId'], run['id'])
        if existing is not None:
            if any(existing.get(key) != binding[key] for key in BINDING_KEYS):
                raise ValueError('工作流运行记录与当前角色身份不一致')
            return _public_run(existing)
        rows = _runs(store, binding['accountId'])
        rows.append(deepcopy(run))
        store.db.executemany('INSERT INTO settings(key,value) VALUES(?,?) '
                             'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                             [(claim_key, json.dumps({'runId': run['id'], 'claimedAt': _now()},
                                                     ensure_ascii=False)),
                              (RUNS_KEY + binding['accountId'], json.dumps(rows[-MAX_RUNS:],
                                                                          ensure_ascii=False))])
    return None


def _new_run(binding, policy, run_id, schedule_ticket=None):
    now = _now()
    return {'id': run_id, **deepcopy(binding),
            'policy': deepcopy(policy), 'state': 'queued', 'createdAt': now, 'updatedAt': now,
            'currentIndex': None, 'scheduleTicket': _public_ticket(schedule_ticket),
            'steps': [{'index': index, 'step': step, 'status': 'pending', 'note': ''}
                      for index, step in enumerate(policy['steps'])]}


def mark_interrupted(store, account_id, run_id=None, note='请求已中断，结果待核实；未自动重发'):
    """Persist interruption for active runs and every current in-flight step."""
    changed = []
    rows = _runs(store, account_id)
    for run in rows:
        if not isinstance(run, Mapping) or (run_id is not None and run.get('id') != run_id):
            continue
        if run.get('state') not in ('queued', 'running'):
            continue
        for step in run.get('steps', []):
            if isinstance(step, dict) and step.get('status') == 'in_flight':
                step.update(status='interrupted', note=_safe_note('interrupted'), updatedAt=_now())
        run['state'] = 'interrupted'; run['updatedAt'] = _now(); changed.append(_public_run(run))
    if changed:
        store.set_setting(RUNS_KEY + account_id, rows[-MAX_RUNS:])
    return changed


def stop_run(store, account_id, run_id=None, note='已停止后续步骤'):
    """Persist an intentional stop; an in-flight request is never replayed."""
    changed = []
    rows = _runs(store, account_id)
    for run in rows:
        if not isinstance(run, Mapping) or (run_id is not None and run.get('id') != run_id):
            continue
        if run.get('state') not in ('queued', 'running'):
            continue
        for step in run.get('steps', []):
            if isinstance(step, dict) and step.get('status') == 'in_flight':
                step.update(status='stopped', note=_safe_note('stopped'), updatedAt=_now())
        run['state'] = 'stopped'; run['updatedAt'] = _now(); changed.append(_public_run(run))
    if changed:
        store.set_setting(RUNS_KEY + account_id, rows[-MAX_RUNS:])
    return changed


def _public_run(run):
    result = {key: run[key] for key in
            ('id', 'accountId', 'provider', 'roleId', 'serverId', 'state',
             'createdAt', 'updatedAt') if isinstance(run.get(key), str)}
    current = run.get('currentIndex')
    result['currentIndex'] = current if type(current) is int and current >= 0 else None
    result['scheduleTicket'] = _public_ticket(run.get('scheduleTicket'))
    result['steps'] = []
    for index, step in enumerate(run.get('steps', []) if isinstance(run.get('steps'), list) else []):
        if not isinstance(step, Mapping) or step.get('step') not in ALLOWED_STEPS:
            continue
        status = step.get('status')
        if not isinstance(status, str) or status not in STEP_STATUSES:
            status = 'uncertain'
        row = {'index': index, 'step': step['step'], 'status': status, 'note': _safe_note(status)}
        row.update({key: step[key] for key in ('startedAt', 'finishedAt', 'updatedAt')
                    if isinstance(step.get(key), str)})
        result['steps'].append(row)
    return result


async def execute_workflow(store, account_id, *, run_id, execute_step, checkpoint=None,
                           policy_record=None, schedule_ticket=None):
    """Run one frozen policy serially; repeated run IDs are idempotent."""
    if not isinstance(run_id, str) or not run_id or len(run_id) > 120:
        raise ValueError('工作流运行 ID 无效')
    if not callable(execute_step):
        raise ValueError('缺少工作流步骤执行器')
    if checkpoint is not None and not callable(checkpoint):
        raise ValueError('工作流控制器无效')
    binding = _binding(store, account_id)
    existing = _find_run(store, account_id, run_id)
    if existing is not None:
        if any(existing.get(key) != binding[key] for key in BINDING_KEYS):
            raise ValueError('工作流运行记录与当前角色身份不一致')
        return _public_run(existing)
    record = load_policy(store, account_id) if policy_record is None else deepcopy(policy_record)
    if not isinstance(record, Mapping) or record.get('configured') is not True:
        raise ValueError('此账号尚未保存工作流策略')
    for key in BINDING_KEYS:
        if record.get(key) != binding[key]:
            raise ValueError('工作流策略与当前角色身份不一致')
    if not isinstance(record.get('policy'), Mapping):
        raise ValueError('工作流策略损坏')
    policy = normalize_policy(record['policy'])
    _validate_provider_steps(policy, binding['provider'])
    _validate_ticket(schedule_ticket, binding, record)
    run = _new_run(binding, policy, run_id, schedule_ticket)
    run['state'] = 'running'; run['updatedAt'] = _now()
    concurrent_run = _claim_run(store, binding, run)
    if concurrent_run is not None:
        return concurrent_run
    original_checkpoint = checkpoint

    async def control_checkpoint():
        if original_checkpoint is not None:
            value = original_checkpoint()
            if inspect.isawaitable(value):
                await value

    try:
        for index, step in enumerate(run['steps']):
            await control_checkpoint()
            if step['status'] != 'pending':
                continue
            persisted = _find_run(store, account_id, run_id)
            if persisted is None:
                raise ValueError('工作流运行记录缺失；未自动重发')
            if persisted.get('state') not in ('queued', 'running'):
                return _public_run(persisted)
            current_binding = _binding(store, account_id)
            if current_binding != binding:
                raise ValueError('工作流策略与当前角色身份不一致')
            step.update(status='in_flight', startedAt=_now(), note='')
            run['currentIndex'] = index
            run['updatedAt'] = _now(); _put_run(store, account_id, run)
            try:
                outcome = execute_step(step['step'], _step_options(policy, step['step']))
                if inspect.isawaitable(outcome):
                    outcome = await outcome
                status, note = _status(outcome)
            except WorkflowStopRequested:
                raise
            except asyncio.CancelledError:
                raise
            except Exception:
                status, note = 'uncertain', _safe_note('uncertain')
            persisted = _find_run(store, account_id, run_id)
            if persisted is None:
                raise ValueError('工作流运行记录缺失；未自动重发')
            if persisted.get('state') not in ('queued', 'running'):
                return _public_run(persisted)
            step.update(status=status, note=note, finishedAt=_now(), updatedAt=_now())
            run['updatedAt'] = _now(); _put_run(store, account_id, run)
            if status in STOP_STATUSES:
                run['state'] = status; run['updatedAt'] = _now(); _put_run(store, account_id, run)
                return _public_run(run)
            await control_checkpoint()
        persisted = _find_run(store, account_id, run_id)
        if persisted is None:
            raise ValueError('工作流运行记录缺失；未自动重发')
        if persisted.get('state') not in ('queued', 'running'):
            return _public_run(persisted)
        statuses = [row['status'] for row in run['steps']]
        run['state'] = 'partial' if any(value in ('partial', 'rejected', 'skipped') for value in statuses) else 'done'
        run['currentIndex'] = None
        run['updatedAt'] = _now(); _put_run(store, account_id, run)
        return _public_run(run)
    except WorkflowStopRequested:
        stop_run(store, account_id, run_id)
        raise
    except asyncio.CancelledError:
        mark_interrupted(store, account_id, run_id, '服务停止，结果待核实；未自动重发')
        raise
    except Exception:
        mark_interrupted(store, account_id, run_id, '工作流暂停或停止，结果待核实；未自动重发')
        raise


def claim_due_workflows(store, now=None):
    """Atomically claim at most one scheduled workflow per account and date.

    Busy accounts receive a ``skipped_busy`` ticket. No earlier missed minute
    is replayed. Each ticket contains an INTERNAL frozen policyRecord, so an
    API must not return raw tickets. Naive timestamps mean fixed UTC+8.
    """
    if now is None:
        now = dt.datetime.now(dt.timezone.utc)
    if not isinstance(now, dt.datetime):
        raise ValueError('调度时间无效')
    local = now.astimezone(BJ) if now.tzinfo else now.replace(tzinfo=BJ)
    slot = local.strftime('%Y-%m-%d %H:%M')
    day = local.strftime('%Y-%m-%d')
    tickets = []
    with store.db:
        store.db.execute('BEGIN IMMEDIATE')
        for account in store.accounts():
            account_id = account.get('id')
            try:
                record = load_policy(store, account_id)
            except ValueError:
                continue
            schedule = record['policy']['schedule']
            if (record.get('configured') is not True or not schedule['enabled']
                    or schedule['time'] != local.strftime('%H:%M')):
                continue
            daily_key = SCHEDULE_DAY_KEY + account_id + ':' + day
            if store.db.execute('SELECT 1 FROM settings WHERE key=?', (daily_key,)).fetchone():
                continue
            # Recognize the initial slot-only draft without replaying it.
            try:
                previous = store.setting(SCHEDULE_KEY + account_id)
            except ValueError:
                continue
            if previous is not None:
                if not isinstance(previous, Mapping) or not isinstance(previous.get('slot'), str):
                    continue
                if previous['slot'].split(' ', 1)[0] == day:
                    continue
            state = 'skipped_busy' if store.busy(account_id) else 'queued'
            ticket = {'id': uuid.uuid4().hex, 'accountId': account_id, 'slot': slot, 'state': state,
                      'policyRecord': deepcopy(record), 'createdAt': _now()}
            encoded = json.dumps(ticket, ensure_ascii=False)
            store.db.executemany('INSERT INTO settings(key,value) VALUES(?,?) '
                                 'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                                 [(SCHEDULE_KEY + account_id, encoded), (daily_key, encoded)])
            tickets.append(deepcopy(ticket))
    return tickets

