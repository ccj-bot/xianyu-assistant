"""Pure planning for already-earned daily rewards; no transport or scheduler.

Input must be a fresh, complete role_getroleinfo body, not a role delta. Config
is explicitly current and provider-scoped; packaged tables are not current by
default. Execute at most one action, read a fresh role, then plan again. Never
retry an uncertain claim merely because it still appears in an older plan.

Config contract::

    {"provider": "cs", "version": "observed-data-version", "current": True,
     "source": "checked source", "serverId": 1,  # serverId is optional
     "tables": {"DailyTaskConf": [{"id": 42, "completeCondition": 7,
                                  "completeValue": 3, "rewardPoints": 5}],
                "DayLimitConf": [{"id": 9, "limit": 30}],
                "WeekLimitConf": [{"id": 17, "limit": 100}],
                "SignConf": [{"id": 1}, {"id": 2}]}}

Table mappings keyed by their real IDs are also accepted. The caller, rather
than this offline module, verifies that version/source are current. CS and WS
calls are verified in installed/runtime source; Dream calls retain historical
293 gameplay evidence plus 607 generated declarations, not a live claim test.
"""
from __future__ import annotations

from collections.abc import Mapping
import copy
import json
import re

PROVIDERS = frozenset({'cs', 'wushuang', 'dream','dianfeng'})
FEATURES = ('signin', 'daily_points', 'daily_reward', 'weekly_reward')
CLAIM_COMMANDS = frozenset({'system_signinreward', 'task_claimdailypoint',
                            'task_claimdailyreward', 'task_claimweekreward'})
TABLE_NAMES = frozenset({'DailyTaskConf', 'DayLimitConf', 'WeekLimitConf', 'SignConf'})
DAY = 86400
OFFSET = 8 * 3600
MAX_INT = 2 ** 53 - 1
CLOCK_SKEW = 5


class _Invalid(Exception):
    def __init__(self, reason):
        self.reason = reason


def extract_daily_tables(payload):
    """Extract JSON table payloads, including Cocos JsonAsset import wrappers.

    Accept decoded JSON, UTF-8 text or bytes. Does not execute JS, interpret
    configc.bin, mark packaged data current, or merge ambiguous config copies.
    Raw BON must be decoded by an explicitly chosen BON adapter first.
    """
    if isinstance(payload, bytes):
        if len(payload) > 64 * 1024 * 1024:
            raise ValueError('config_payload_too_large')
        try:
            payload = payload.decode('utf-8-sig')
        except UnicodeDecodeError:
            raise ValueError('config_binary_requires_explicit_decoder') from None
    if isinstance(payload, str):
        if len(payload) > 64 * 1024 * 1024:
            raise ValueError('config_payload_too_large')
        try:
            payload = json.loads(payload.lstrip('\ufeff'))
        except (ValueError, RecursionError):
            raise ValueError('config_json_invalid') from None
    if not isinstance(payload, (Mapping, list)):
        raise ValueError('config_json_invalid')
    candidates = []
    pending = [(payload, 0)]
    visited = 0
    while pending:
        node, depth = pending.pop()
        visited += 1
        if depth > 32 or visited > 100000:
            raise ValueError('config_structure_too_large')
        if isinstance(node, Mapping):
            names = TABLE_NAMES.intersection(node)
            if names:
                if any(not isinstance(node[name], (Mapping, list)) for name in names):
                    raise ValueError('config_table_invalid')
                candidates.append({name: copy.deepcopy(node[name]) for name in names})
                continue
            pending.extend((value, depth + 1) for value in node.values()
                           if isinstance(value, (Mapping, list)))
        elif isinstance(node, list):
            pending.extend((value, depth + 1) for value in node
                           if isinstance(value, (Mapping, list)))
    if len(candidates) != 1:
        raise ValueError('config_tables_missing' if not candidates else 'config_tables_ambiguous')
    return candidates[0]


def _integer(value, *, minimum=-MAX_INT):
    if type(value) is not int or not minimum <= value <= MAX_INT:
        raise _Invalid('state_invalid')
    return value


def _id(value, *, zero=False):
    if type(value) is int:
        value = str(value)
    pattern = r'(?:0|[1-9][0-9]*)' if zero else r'[1-9][0-9]*'
    if not isinstance(value, str) or not re.fullmatch(pattern, value) or int(value) > MAX_INT:
        raise _Invalid('identity_invalid')
    return int(value)


def _mapping(value, *, zero=False):
    if not isinstance(value, Mapping) or len(value) > 10000:
        raise _Invalid('state_missing' if value is None else 'state_invalid')
    result = {}
    for key, item in value.items():
        number = _id(key, zero=zero)
        if number in result:
            raise _Invalid('state_invalid')
        result[number] = item
    return result


def _role(body, expected_role_id=None):
    if not isinstance(body, Mapping):
        raise _Invalid('state_missing')
    role = body.get('role', body)
    if not isinstance(role, Mapping):
        raise _Invalid('state_missing')
    rid = _id(role.get('roleId'))
    if expected_role_id is not None and rid != _id(expected_role_id):
        raise _Invalid('role_changed')
    return role, str(rid)


def _clock(server_time_ms):
    # This unit check prevents a Unix-seconds value being read as milliseconds.
    if type(server_time_ms) is not int or not 10 ** 11 <= server_time_ms <= MAX_INT:
        raise _Invalid('server_time_missing')
    seconds = server_time_ms // 1000
    day_number = (seconds + OFFSET) // DAY
    today = day_number * DAY - OFFSET
    monday = (day_number - (day_number + 3) % 7) * DAY - OFFSET
    return seconds, today, monday


def _config(config, provider, role):
    if not isinstance(config, Mapping):
        raise _Invalid('config_missing')
    if config.get('current') is not True:
        raise _Invalid('config_not_current')
    if config.get('provider') != provider:
        raise _Invalid('config_provider_mismatch')
    if not isinstance(config.get('version'), str) or not config['version'].strip():
        raise _Invalid('config_version_missing')
    if not isinstance(config.get('source'), str) or not config['source'].strip():
        raise _Invalid('config_source_missing')
    if 'serverId' in config:
        if _id(config['serverId']) != _id(role.get('serverId')):
            raise _Invalid('config_server_mismatch')
    if not isinstance(config.get('tables'), Mapping):
        raise _Invalid('config_table_missing')
    return config['tables']


def _table(tables, name):
    raw = tables.get(name)
    if not isinstance(raw, (list, Mapping)):
        raise _Invalid('config_table_missing')
    if len(raw) > 10000:
        raise _Invalid('config_invalid')
    rows = []
    seen = set()
    for key, row in (raw.items() if isinstance(raw, Mapping) else enumerate(raw)):
        if not isinstance(row, Mapping):
            raise _Invalid('config_invalid')
        try:
            rid = _id(row.get('id'))
            if isinstance(raw, Mapping) and _id(key) != rid:
                raise _Invalid('config_invalid')
        except _Invalid:
            raise _Invalid('config_invalid') from None
        if rid in seen:
            raise _Invalid('config_invalid')
        seen.add(rid)
        rows.append(dict(row, id=rid))
    return sorted(rows, key=lambda r: r['id'])


def _period(task, field, now, start, duration, *, allow_next_reset=False):
    stamp = _integer(task.get(field), minimum=0)
    # DF exposes the next reset boundary in a fresh role on some realms.
    if allow_next_reset and stamp==start+duration:
        return {'field':field,'start':start,'end':start+duration,'nextReset':True}
    if stamp > now + CLOCK_SKEW:
        raise _Invalid('clock_mismatch')
    if stamp < start:
        raise _Invalid('period_sync_required')
    if stamp >= start + duration:
        raise _Invalid('clock_mismatch')
    return {'field': field, 'start': start, 'end': start + duration}


def _claimed(value):
    if type(value) is bool:
        return value
    if type(value) is int and value in (0, 1):
        return bool(value)
    raise _Invalid('state_invalid')


def plan_daily_rewards(role_body, config=None, *, provider='cs', server_time_ms=None,
                       expected_role_id=None):
    """Return account-scoped actions/blocked/skipped without sending anything.

    Negative signInReward entries explicitly identify pending claims. Absolute
    values are day cursors and may be tomorrow's midnight, not unlock times.
    A valid server clock is required for every action. Task points are never
    projected into daily/weekly threshold eligibility in the same snapshot.
    """
    result = {'provider': provider, 'roleId': None, 'configVersion': None,
              'serverTimeMs': server_time_ms, 'actions': [], 'blocked': [], 'skipped': []}

    def issue(where, feature, reason, **details):
        result[where].append({'feature': feature, 'reason': reason, **details})

    if not isinstance(provider, str) or provider not in PROVIDERS:
        for feature in FEATURES:
            issue('blocked', feature, 'provider_unsupported')
        return result
    try:
        role, rid = _role(role_body, expected_role_id)
        result['roleId'] = rid
    except _Invalid as exc:
        for feature in FEATURES:
            issue('blocked', feature, exc.reason)
        return result
    try:
        now, today, monday = _clock(server_time_ms)
        clock_error = None
    except _Invalid as exc:
        now = today = monday = None
        clock_error = exc.reason
    try:
        tables = _config(config, provider, role)
        config_error = None
        result['configVersion'] = config['version']
    except _Invalid as exc:
        tables, config_error = {}, exc.reason

    def action(feature, command, params, before, period=None):
        result['actions'].append({'feature': feature, 'provider': provider, 'roleId': rid,
                                  'command': command, 'params': params, 'before': before,
                                  'period': period, 'requiresFreshRoleAfter': True})

    try:
        sign = _mapping(role.get('signInReward'))
        for value in sign.values():
            _integer(value)
        if clock_error:
            raise _Invalid(clock_error)
        pending = sorted(day for day, value in sign.items() if value < 0)
        if pending:
            action('signin', 'system_signinreward', {}, {'pendingDays': pending,
                   'signInReward': {str(k): v for k, v in sign.items()}, 'inferredNextDay': False})
        elif not sign or not any(sign.values()):
            issue('skipped', 'signin', 'no_pending_signin')
        elif max(sign.values()) > today:
            issue('skipped', 'signin', 'already_claimed_current_day')
        else:
            if config_error:
                raise _Invalid(config_error)
            sign_rows = _table(tables, 'SignConf')
            configured = {r['id'] for r in sign_rows}
            if (configured != set(range(1, len(sign_rows) + 1)) or
                    set(sign) != set(range(1, len(sign) + 1))):
                raise _Invalid('signin_sequence_unverified')
            if len(sign) >= len(sign_rows):
                issue('skipped', 'signin', 'signin_cycle_complete')
            else:
                # UI checks isAcrossDay(maxAbs*1000 - DAY_MS), which is
                # maxAbs <= today's start; equality already opens the next day.
                next_day = len(sign) + 1
                action('signin', 'system_signinreward', {}, {'pendingDays': [next_day],
                       'signInReward': {str(k): v for k, v in sign.items()},
                       'inferredNextDay': True, 'dayStart': today})
    except _Invalid as exc:
        issue('blocked', 'signin', exc.reason)

    task = role.get('dailyTask')
    for feature, table_name in (('daily_points', 'DailyTaskConf'),
                                ('daily_reward', 'DayLimitConf'),
                                ('weekly_reward', 'WeekLimitConf')):
        try:
            if not isinstance(task, Mapping):
                raise _Invalid('state_missing')
            if config_error:
                raise _Invalid(config_error)
            if clock_error:
                raise _Invalid(clock_error)
            rows = _table(tables, table_name)
            weekly = feature == 'weekly_reward'
            period = _period(task, 'weekTime' if weekly else 'dailyTime', now,
                             monday if weekly else today, DAY * 7 if weekly else DAY,
                             allow_next_reset=provider=='dianfeng')
            if feature == 'daily_points':
                complete = _mapping(task.get('complete'), zero=True)
                for value in complete.values():
                    _integer(value)
                checked = []
                conditions = set()
                for row in rows:
                    try:
                        condition = _id(row.get('completeCondition'), zero=True)
                        threshold = _integer(row.get('completeValue'), minimum=0)
                    except _Invalid:
                        raise _Invalid('config_invalid') from None
                    if condition in conditions:
                        raise _Invalid('config_duplicate_condition')
                    conditions.add(condition)
                    checked.append((row, condition, threshold))
                for row, condition, threshold in checked:
                    value = complete.get(condition)
                    if value is None:
                        issue('skipped', feature, 'progress_not_observed', taskId=row['id'])
                    elif value < 0:
                        issue('skipped', feature, 'already_claimed', taskId=row['id'])
                    elif value < threshold:
                        issue('skipped', feature, 'threshold_not_met', taskId=row['id'])
                    else:
                        action(feature, 'task_claimdailypoint', {'taskId': row['id']},
                               {'completeCondition': condition, 'value': value,
                                'requiredValue': threshold}, period)
            else:
                points_key = 'weekPoint' if weekly else 'dailyPoint'
                reward_key = 'weekReward' if weekly else 'dailyReward'
                points = _integer(task.get(points_key), minimum=0)
                claimed = _mapping(task.get(reward_key))
                for value in claimed.values():
                    _claimed(value)
                checked = []
                for row in rows:
                    try:
                        threshold = _integer(row.get('limit'), minimum=0)
                    except _Invalid:
                        raise _Invalid('config_invalid') from None
                    checked.append((row, threshold))
                for row, threshold in checked:
                    if _claimed(claimed.get(row['id'], False)):
                        issue('skipped', feature, 'already_claimed', rewardId=row['id'])
                    elif points < threshold:
                        issue('skipped', feature, 'threshold_not_met', rewardId=row['id'])
                    else:
                        action(feature, 'task_claimweekreward' if weekly else 'task_claimdailyreward',
                               {'rewardId': row['id']}, {'points': points, 'requiredPoints': threshold,
                                'rewardMap': reward_key}, period)
        except _Invalid as exc:
            issue('blocked', feature, exc.reason)
    return result


def verify_claim(action, role_body):
    """Confirm a planned claim's state in a NEW complete role, not asset credit.

    Receipt rewards and inventory/wallet reconciliation remain the caller's job.
    Returned confirmed=False is not permission to retry an uncertain request.
    """
    result = {'confirmed': False, 'reason': 'state_not_confirmed', 'assetVerified': False}
    try:
        if not isinstance(action, Mapping) or action.get('command') not in CLAIM_COMMANDS:
            raise _Invalid('action_unsupported')
        if action.get('roleId') is None:
            raise _Invalid('action_invalid')
        role, _ = _role(role_body, action.get('roleId'))
        before = action.get('before')
        if not isinstance(before, Mapping):
            raise _Invalid('action_invalid')
        command = action['command']
        if command == 'system_signinreward':
            sign = _mapping(role.get('signInReward'))
            days = before.get('pendingDays')
            if not isinstance(days, list) or not days:
                raise _Invalid('action_invalid')
            values = [_integer(sign.get(_id(day))) for day in days]
            confirmed = all(value > 0 for value in values)
            if before.get('inferredNextDay'):
                confirmed = confirmed and all(value >= before['dayStart'] for value in values)
        else:
            task = role.get('dailyTask')
            period = action.get('period')
            if not isinstance(task, Mapping) or not isinstance(period, Mapping):
                raise _Invalid('state_missing')
            stamp = _integer(task.get(period['field']), minimum=0)
            if period.get('nextReset'):
                valid=action.get('provider')=='dianfeng' and stamp==period['end']
            else:
                valid=period['start'] <= stamp < period['end']
            if not valid:
                raise _Invalid('period_changed')
            if command == 'task_claimdailypoint':
                complete = _mapping(task.get('complete'), zero=True)
                confirmed = _integer(complete.get(before['completeCondition'])) < 0
            else:
                reward_id = _id(action['params']['rewardId'])
                claimed = _mapping(task.get(before['rewardMap']))
                confirmed = _claimed(claimed.get(reward_id, False))
        if confirmed:
            result.update(confirmed=True, reason='claim_state_confirmed')
    except (_Invalid, KeyError, TypeError) as exc:
        result['reason'] = exc.reason if isinstance(exc, _Invalid) else 'state_invalid'
    return result
