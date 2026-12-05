"""Explicit, period-bound choices for the client's weekly whole-round rewards.

Audited CS/WS/Dream ActivityTimeRoundRewardDialog builds selectRewardsMap from
zero-based ConstantConf.recruitWeekRoundReward / boxWeekRoundReward indexes.
ActivityTimeModule sends activity_claimweekactreward({typ,selectRewardsMap}).
Ordinary progress milestones are automatic; this module never sends a material
command or invents an activity_reward claim.

Source copies: work/recurring_activity_audit/cs_ws/{cs,wushuang}/ and
work/recurring_activity_audit/dream/ActivityTime{Module,RoundRewardDialog}.txt.
Saved client tables are candidates until this connection verifies their version.
"""
from __future__ import annotations

import asyncio
from collections.abc import Mapping
from copy import deepcopy
import hashlib
import json
import re
import time
import uuid

from game_client import GameError, role_summary
from rewards_config import verify_runtime_config
from storage import verified_identity
from task_control import WorkflowStopRequested
from weekly_events import (_Invalid, _clock, _event, _events, _id, _rules,
                           _scope, _uint)
from weekly_task import candidate_config

COMMAND = 'activity_claimweekactreward'
PUBLIC_KEY = 'roundRewards:'
HISTORY_KEY = 'roundRewardHistory:'
CONFIG_KEY = 'roundRewardConfig:'
PROVIDERS = frozenset({'cs', 'wushuang', 'dream', 'dianfeng'})
NAMES = {1: '招募周', 2: '宝箱周'}
TABLES = {1: 'recruitWeekRoundReward', 2: 'boxWeekRoundReward'}
UNRESOLVED = frozenset({'in_flight', 'uncertain', 'interrupted'})
NOTES = {
    'in_flight': '请求已发起，等待领取次数复核',
    'confirmed': '领取次数已复核；物品到账未独立验证',
    'rejected': '游戏拒绝了本次领取；未自动重发',
    'uncertain': '领取结果待核实；未自动重发',
    'interrupted': '请求已中断，领取结果待核实；未自动重发',
}


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True,
                                     separators=(',', ':')).encode()).hexdigest()


def _event_types(value):
    if (not isinstance(value, (list, tuple)) or not value or len(value) > 2
            or any(type(item) is not int or item not in TABLES for item in value)
            or len(set(value)) != len(value)):
        raise ValueError('请选择招募周或宝箱周')
    return list(value)


def round_read_options(raw=None):
    if raw is None:
        return {'eventTypes': [1, 2]}
    if type(raw) is not dict or set(raw) - {'eventTypes'}:
        raise ValueError('轮次奖励读取参数无效')
    return {'eventTypes': _event_types(raw.get('eventTypes', [1, 2]))}


def _selection(raw):
    if type(raw) is not dict or not raw or len(raw) > 100:
        raise ValueError('请明确选择奖励及领取轮数')
    result = {}
    for index, count in raw.items():
        if type(index) is int:
            number = index
        elif isinstance(index, str) and re.fullmatch(r'(?:0|[1-9][0-9]{0,2})', index):
            number = int(index)
        else:
            raise ValueError('奖励选项索引无效')
        if (not 0 <= number < 100 or str(number) in result or type(count) is not int
                or not 1 <= count <= 1000):
            raise ValueError('奖励选项或领取轮数无效')
        result[str(number)] = count
    if sum(result.values()) > 1000:
        raise ValueError('本次领取轮数过多')
    return dict(sorted(result.items(), key=lambda row: int(row[0])))


def round_claim_options(raw):
    """Validate one explicitly selected account's current activity and view token."""
    fields = {'type', 'activityId', 'period', 'configVersion', 'optionsDigest', 'selectRewardsMap'}
    if type(raw) is not dict or set(raw) != fields or type(raw['type']) is not int or raw['type'] not in TABLES:
        raise ValueError('轮次奖励领取参数无效')
    period = raw['period']
    if type(period) is not dict or set(period) != {'start', 'end'}:
        raise ValueError('请刷新本期轮次奖励后重选')
    try:
        aid = _id(raw['activityId'])
        start, end = _clock(period['start']), _clock(period['end'])
    except _Invalid:
        raise ValueError('本期活动身份或时间无效') from None
    if start >= end:
        raise ValueError('本期活动时间无效')
    version, digest = raw['configVersion'], raw['optionsDigest']
    if (not isinstance(version, str) or not 1 <= len(version) <= 128
            or not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest)):
        raise ValueError('请刷新本期奖励配置后重选')
    return {'type': raw['type'], 'activityId': aid, 'period': {'start': start, 'end': end},
            'configVersion': version, 'optionsDigest': digest,
            'selectRewardsMap': _selection(raw['selectRewardsMap'])}


def _choice_rows(tables, typ):
    constants = tables.get('ConstantConf')
    rows = constants.get(TABLES[typ]) if isinstance(constants, Mapping) else None
    if not isinstance(rows, list) or not 1 <= len(rows) <= 100:
        raise _Invalid('round_options_missing')
    choices = []
    for index, row in enumerate(rows):
        if not isinstance(row, Mapping):
            raise _Invalid('round_options_invalid')
        choices.append({'index': index, 'type': _uint(row.get('type'), minimum=1),
                        'itemId': _id(row.get('itemId'), zero=True),
                        'value': _uint(row.get('value'), minimum=1)})
    return choices


def _claim_state(role, event, now):
    counts, stamps = role.get('statistics'), role.get('statisticsTime')
    if not isinstance(counts, Mapping) or not isinstance(stamps, Mapping):
        raise _Invalid('round_claim_state_missing')
    key = 'week:act:cr:cnt:' + str(event['type'])
    if key not in counts and key not in stamps:
        return 0, None
    if key not in counts or key not in stamps:
        raise _Invalid('round_claim_state_incomplete')
    count = _uint(counts[key], reason='round_claim_state_invalid')
    stamp = _uint(stamps[key], reason='round_claim_state_invalid')
    if not stamp and count:
        raise _Invalid('round_claim_state_incomplete')
    start, end = event['period']['start'] // 1000, event['period']['end'] // 1000
    if start <= stamp <= end:
        if stamp > now // 1000 + 5 or count > event['completedRounds']:
            raise _Invalid('round_claim_state_invalid')
        return count, stamp
    # A valid prior-period count does not spend this period's entitlement.
    if stamp > end:
        raise _Invalid('round_claim_period_mismatch')
    return 0, None


def _token(event):
    return _digest({key: event[key] for key in ('provider', 'roleId', 'serverId', 'type',
                   'activityId', 'period', 'completedRounds', 'claimedRounds',
                   'pendingChoiceRounds', 'configVersion', 'options')})


def round_reward_view(role_body, activity_body, config=None, *, provider='cs', server_time_ms=None,
                      expected_role_id=None, expected_server_id=None, event_types=(1, 2)):
    """Pure public options and current round entitlements; never select a reward.

    optionsDigest also binds the claim count and completed rounds. A stale
    browser form therefore cannot claim a second batch after an earlier success.
    Missing statistics maps are unknown; an explicitly empty pair means zero.
    """
    result = {'provider': provider if isinstance(provider, str) and provider in PROVIDERS else None,
              'roleId': None, 'serverId': None,
              'serverTimeMs': server_time_ms if type(server_time_ms) is int else None,
              'events': [], 'blocked': [], 'skipped': []}

    def issue(where, reason, typ=None, aid=None):
        row = {'feature': 'weekly_round_reward', 'reason': reason}
        if typ is not None:
            row['type'] = typ
        if aid is not None:
            row['activityId'] = aid
        result[where].append(row)

    try:
        types = _event_types(event_types)
        role, activity, rid, sid = _scope(role_body, activity_body, provider,
                                         expected_role_id, expected_server_id)
        now = _clock(server_time_ms)
        found = _events(activity, types, provider, now, None)
        result.update(roleId=rid, serverId=sid)
    except (ValueError, _Invalid) as exc:
        issue('blocked', exc.reason if isinstance(exc, _Invalid) else 'event_types_invalid')
        return result
    try:
        tables = _rules(config, provider, sid)
        config_error = None
    except _Invalid as exc:
        tables, config_error = {}, exc.reason
    for typ in types:
        if typ not in found:
            issue('skipped', 'event_absent', typ)
            continue
        entry, state = found[typ]
        aid = entry['id']
        try:
            progress = _event(entry, state, provider, now, None)
            event = {key: deepcopy(progress[key]) for key in
                     ('type', 'activityId', 'period', 'completedRounds', 'maxRounds',
                      'currentRound', 'currentNum', 'stageRewardsSynchronized')}
            event.update(provider=provider, roleId=rid, serverId=sid, name=NAMES[typ],
                         claimedRounds=None, pendingChoiceRounds=None, claimStateKnown=False,
                         claimTimestamp=None, configVersion=None, optionsDigest=None, options=[],
                         canClaim=False, status='blocked')
            result['events'].append(event)
            claimed, stamp = _claim_state(role, progress, now)
            event.update(claimedRounds=claimed, pendingChoiceRounds=progress['completedRounds'] - claimed,
                         claimStateKnown=True, claimTimestamp=stamp)
            if config_error:
                raise _Invalid(config_error)
            event.update(configVersion=config['version'], options=_choice_rows(tables, typ))
            event['optionsDigest'] = _token(event)
            if not progress['stageRewardsSynchronized']:
                raise _Invalid('stage_rewards_sync_required')
            event['canClaim'] = event['pendingChoiceRounds'] > 0
            event['status'] = 'choice_required' if event['canClaim'] else 'claimed' if claimed else 'no_completed_rounds'
        except _Invalid as exc:
            issue('blocked', exc.reason, typ, aid)
    return result


def plan_round_reward_claim(role_body, activity_body, config, options, **scope):
    """Return at most the caller's one explicit, current-period choice action."""
    selection = round_claim_options(options)
    view = round_reward_view(role_body, activity_body, config, event_types=(selection['type'],), **scope)
    result = {**view, 'actions': []}
    event = next((event for event in view['events'] if event['type'] == selection['type']), None)
    reason = None
    if not event or view['blocked']:
        return result
    if event['activityId'] != selection['activityId'] or event['period'] != selection['period']:
        reason = 'selected_period_changed'
    elif event['configVersion'] != selection['configVersion'] or event['optionsDigest'] != selection['optionsDigest']:
        reason = 'selected_options_changed'
    elif not event['canClaim']:
        reason = 'no_pending_rounds'
    elif any(int(index) >= len(event['options']) for index in selection['selectRewardsMap']):
        reason = 'selected_option_invalid'
    elif sum(selection['selectRewardsMap'].values()) > event['pendingChoiceRounds']:
        reason = 'selected_count_exceeds_pending'
    if reason:
        result['blocked'].append({'feature': 'weekly_round_reward', 'type': selection['type'], 'reason': reason})
        return result
    result['actions'] = [{'feature': 'weekly_round_reward', 'command': COMMAND,
                          'params': {'typ': selection['type'], 'selectRewardsMap': deepcopy(selection['selectRewardsMap'])},
                          **{key: deepcopy(event[key]) for key in ('provider', 'roleId', 'serverId', 'type',
                              'activityId', 'period', 'configVersion', 'optionsDigest', 'options')},
                          'beforeClaimed': event['claimedRounds'], 'beforeCompleted': event['completedRounds'],
                          'selectedRounds': sum(selection['selectRewardsMap'].values()),
                          'serverTimeMs': scope.get('server_time_ms')}]
    return result


def verify_round_reward_claim(action, role_body, activity_body, config, **scope):
    """Verify this period's exact claim-counter movement, not item ownership."""
    result = {'confirmed': False, 'reason': 'claim_counter_not_confirmed',
              'assetVerified': False, 'evidenceSource': 'role_round_claim_counter'}
    try:
        _validate_action(action)
    except (ValueError, _Invalid):
        result['reason'] = 'action_invalid'
        return result
    view = round_reward_view(role_body, activity_body, config, event_types=(action.get('type'),), **scope)
    if view['blocked'] or len(view['events']) != 1:
        result['reason'] = view['blocked'][0]['reason'] if view['blocked'] else 'event_absent'
        return result
    event = view['events'][0]
    if any(event.get(key) != action.get(key) for key in ('provider', 'roleId', 'serverId', 'type',
                                                       'activityId', 'period', 'configVersion', 'options')):
        result['reason'] = 'claim_scope_changed'
        return result
    expected = action['beforeClaimed'] + action['selectedRounds']
    if (event['claimedRounds'] != expected or event['completedRounds'] != action['beforeCompleted']
            or event['claimTimestamp'] is None
            or event['claimTimestamp'] < action['serverTimeMs'] // 1000):
        return result
    result.update(confirmed=True, reason='claim_counter_confirmed', claimedRounds=expected)
    return result


def round_reward_candidate(store, provider, server_id):
    saved = store.setting(CONFIG_KEY + provider + ':' + str(server_id))
    return deepcopy(saved) if saved is not None else candidate_config(store, provider, server_id)


def _validate_action(action):
    if (type(action) is not dict or action.get('command') != COMMAND
            or type(action.get('params')) is not dict
            or set(action['params']) != {'typ', 'selectRewardsMap'}
            or action['params'].get('typ') != action.get('type')
            or not isinstance(action.get('provider'), str) or action['provider'] not in PROVIDERS):
        raise ValueError('领取记录格式无效')
    normalized = round_claim_options({key: action.get(key) for key in
        ('type', 'activityId', 'period', 'configVersion', 'optionsDigest')} | {
        'selectRewardsMap': action['params']['selectRewardsMap']})
    _id(action.get('roleId'))
    _id(action.get('serverId'))
    before, completed, chosen = (_uint(action.get('beforeClaimed')), _uint(action.get('beforeCompleted')),
                                 _uint(action.get('selectedRounds'), minimum=1))
    _clock(action.get('serverTimeMs'))
    if (chosen != sum(normalized['selectRewardsMap'].values()) or not before + chosen <= completed <= 1000
            or not isinstance(action.get('options'), list) or not 1 <= len(action['options']) <= 100):
        raise ValueError('领取记录状态无效')
    for index, choice in enumerate(action['options']):
        if type(choice) is not dict or set(choice) != {'index', 'type', 'itemId', 'value'} or choice['index'] != index:
            raise ValueError('领取记录选项无效')
        _uint(choice['type'], minimum=1)
        _id(choice['itemId'], zero=True)
        _uint(choice['value'], minimum=1)
    if any(int(index) >= len(action['options']) for index in normalized['selectRewardsMap']):
        raise ValueError('领取记录选项无效')
    event = {**action, 'completedRounds': completed, 'claimedRounds': before,
             'pendingChoiceRounds': completed - before}
    if _token(event) != action['optionsDigest']:
        raise ValueError('领取记录绑定无效')
    return normalized


def _binding(runner, account_id, credentials, summary):
    account = runner.store.account(account_id)
    current = verified_identity(account['game'], account['credentials'], account['summary'])
    intended = verified_identity(account['game'], credentials, summary)
    if account.get('state') != 'verified' or intended[0] not in PROVIDERS or current != intended or intended[2] is None:
        raise GameError('role_shape')
    return {'provider': intended[0], 'originDigest': _digest(intended[1]),
            'serverId': int(intended[2]), 'roleId': intended[3]}


def _history(store, account_id, binding):
    rows = store.setting(HISTORY_KEY + account_id, [])
    if not isinstance(rows, list) or len(rows) > 10000:
        raise GameError('protocol')
    for row in rows:
        if (not isinstance(row, dict) or any(row.get(key) != value for key, value in binding.items())
                or not isinstance(row.get('status'), str) or row['status'] not in NOTES
                or not isinstance(row.get('id'), str) or not row['id']
                or type(row.get('observedAt')) is not int):
            raise GameError('role_shape')
        try:
            _validate_action(row.get('action'))
        except (ValueError, _Invalid):
            raise GameError('protocol') from None
        if any(row['action'].get(key) != binding[key] for key in ('provider', 'roleId', 'serverId')):
            raise GameError('role_shape')
    return deepcopy(rows)


def _same_period(row, action):
    return all(row['action'].get(key) == action.get(key) for key in ('type', 'activityId', 'period'))


def _held(rows, action):
    return any(_same_period(row, action) and (row['status'] in UNRESOLVED
               or row['action'].get('optionsDigest') == action['optionsDigest']) for row in rows)


def _update_attempt(store, account_id, binding, attempt_id, status):
    rows = _history(store, account_id, binding)
    row = next((row for row in rows if row['id'] == attempt_id), None)
    if row is None:
        raise GameError('protocol')
    row.update(status=status, observedAt=int(time.time()))
    store.set_setting(HISTORY_KEY + account_id, rows)


def _reserve(store, account_id, binding, action):
    with store.db:
        store.db.execute('BEGIN IMMEDIATE')
        rows = _history(store, account_id, binding)
        if _held(rows, action):
            return None
        attempt_id = uuid.uuid4().hex
        rows.append({'id': attempt_id, **binding, 'status': 'in_flight',
                     'observedAt': int(time.time()), 'action': deepcopy(action)})
        store.db.execute('INSERT INTO settings(key,value) VALUES(?,?) '
                         'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                         (HISTORY_KEY + account_id, json.dumps(rows, ensure_ascii=False)))
    return attempt_id


def _publish(runner, account_id, binding, view, status):
    rows = _history(runner.store, account_id, binding)
    public = {key: deepcopy(view[key]) for key in ('provider', 'roleId', 'serverId', 'serverTimeMs',
                                                   'events', 'blocked', 'skipped') if key in view}
    from assets_task import display_reference
    names=display_reference().get(binding['provider'],{}).get('items',{})
    for event in public.get('events', []):
        for option in event.get('options',[]):
            name=names.get(str(option.get('itemId')),{}).get('name')
            if isinstance(name,str) and name.strip():
                option['displayName']=name[:100]
        if _held(rows, event):
            event.update(canClaim=False, status='previous_attempt_held')
            public['blocked'].append({'feature': 'weekly_round_reward', 'type': event['type'],
                                      'reason': 'previous_attempt_held'})
    public.update(status=status, observedAt=int(time.time()), results=[
        {'id': row['id'], 'type': row['action']['type'], 'activityId': row['action']['activityId'],
         'period': deepcopy(row['action']['period']), 'status': row['status'],
         'selectedRounds': row['action']['selectedRounds'], 'observedAt': row['observedAt'],
         'note': NOTES[row['status']], 'assetVerified': False,
         'evidenceSource': 'role_round_claim_counter'} for row in rows[-100:]])
    runner.store.set_setting(PUBLIC_KEY + account_id, public)
    return public


def mark_round_rewards_interrupted(store, account_id):
    """Startup/shutdown projection only; never query or replay a saved action."""
    rows = store.setting(HISTORY_KEY + account_id, [])
    if not isinstance(rows, list):
        return False
    changed = set()
    for row in rows:
        if isinstance(row, dict) and row.get('status') == 'in_flight' and isinstance(row.get('id'), str):
            row.update(status='interrupted', observedAt=int(time.time()))
            changed.add(row['id'])
    if changed:
        store.set_setting(HISTORY_KEY + account_id, rows)
    public = store.setting(PUBLIC_KEY + account_id)
    if isinstance(public, dict) and public.get('status') == 'running':
        public.update(status='interrupted', observedAt=int(time.time()))
        for row in public.get('results', []):
            if isinstance(row, dict) and row.get('id') in changed:
                row.update(status='interrupted', note=NOTES['interrupted'])
        store.set_setting(PUBLIC_KEY + account_id, public)
        return True
    return bool(changed)


async def _fresh(runner, job_id, account_id, client, credentials, role_params, summary, binding):
    while True:
        await runner.checkpoint(job_id, account_id)
        revision = runner.control_versions.get(job_id, 0)
        if _binding(runner, account_id, credentials, summary) != binding:
            raise GameError('role_shape')
        body = await client.request('role_getroleinfo', role_params)
        actual = role_summary(body, credentials)
        account = runner.store.account(account_id)
        identity = verified_identity(account['game'], credentials, actual)
        if {'provider': identity[0], 'originDigest': _digest(identity[1]),
            'serverId': int(identity[2]) if identity[2] is not None else None, 'roleId': identity[3]} != binding:
            raise GameError('role_shape')
        activity = await client.request('activity_get', {})
        config = await verify_runtime_config(round_reward_candidate(runner.store, binding['provider'], binding['serverId']),
                                             binding['provider'], binding['serverId'], client)
        await runner.checkpoint(job_id, account_id)
        if revision == runner.control_versions.get(job_id, 0):
            return body, activity, config, actual, revision


def _scope_args(binding, client):
    return {'provider': binding['provider'], 'expected_role_id': binding['roleId'],
            'expected_server_id': binding['serverId'], 'server_time_ms': client.server_time_ms}


async def run_round_reward_read(runner, job_id, account_id, client, credentials, role_params, summary, options=None):
    options = round_read_options(options)
    binding = _binding(runner, account_id, credentials, summary)
    body, activity, config, actual, _ = await _fresh(runner, job_id, account_id, client, credentials, role_params, summary, binding)
    view = round_reward_view(body, activity, config, event_types=options['eventTypes'], **_scope_args(binding, client))
    # A positive fresh marker may resolve an earlier unknown request. It never
    # authorizes a resend and does not prove delivery of a particular choice.
    rows = _history(runner.store, account_id, binding)
    for row in rows:
        if row['status'] in UNRESOLVED:
            checked = verify_round_reward_claim(row['action'], body, activity, config, **_scope_args(binding, client))
            if checked['confirmed']:
                _update_attempt(runner.store, account_id, binding, row['id'], 'confirmed')
    pending_unknown = any(row['status'] in UNRESOLVED and any(_same_period(row, event)
                          for event in view['events']) for row in _history(runner.store, account_id, binding))
    state = 'partial' if view['blocked'] or pending_unknown else 'done'
    public = _publish(runner, account_id, binding, view, state)
    runner.store.mark_account(account_id, 'verified', actual)
    runner.item(job_id, account_id, state, '轮次奖励', '已读取本期轮次奖励；请明确选择奖励后领取')
    return public


async def run_round_reward_claim(runner, job_id, account_id, client, credentials, role_params, summary, options):
    options = round_claim_options(options)
    binding = _binding(runner, account_id, credentials, summary)
    while True:
        body, activity, config, actual, revision = await _fresh(
            runner, job_id, account_id, client, credentials, role_params, summary, binding)
        plan = plan_round_reward_claim(body, activity, config, options, **_scope_args(binding, client))
        if not plan['actions']:
            public = _publish(runner, account_id, binding, plan, 'partial')
            runner.item(job_id, account_id, 'partial', '轮次奖励', '本期状态或奖励选项已变化，请刷新后重选')
            return public
        await runner.checkpoint(job_id, account_id)
        if revision != runner.control_versions.get(job_id, 0):
            continue
        if _binding(runner, account_id, credentials, summary) != binding:
            raise GameError('role_shape')
        action = plan['actions'][0]
        attempt_id = _reserve(runner.store, account_id, binding, action)
        if attempt_id is None:
            plan['blocked'].append({'feature': 'weekly_round_reward', 'type': options['type'],
                                    'reason': 'previous_attempt_held'})
            public = _publish(runner, account_id, binding, plan, 'partial')
            runner.item(job_id, account_id, 'partial', '轮次奖励', '已有领取记录需核实，未自动重发')
            return public
        _publish(runner, account_id, binding, plan, 'running')
        runner.item(job_id, account_id, 'running', '轮次奖励', '正在领取明确选择的整轮奖励')
        try:
            try:
                await client.request(COMMAND, deepcopy(action['params']))
            except GameError as exc:
                if exc.kind == 'rejected':
                    _update_attempt(runner.store, account_id, binding, attempt_id, 'rejected')
                    public = _publish(runner, account_id, binding, plan, 'partial')
                    runner.item(job_id, account_id, 'partial', '轮次奖励', NOTES['rejected'])
                    return public
                raise
            after, activity_after, config_after, actual, _ = await _fresh(
                runner, job_id, account_id, client, credentials, role_params, summary, binding)
            checked = verify_round_reward_claim(action, after, activity_after, config_after, **_scope_args(binding, client))
            if not checked['confirmed']:
                raise GameError('uncertain')
            _update_attempt(runner.store, account_id, binding, attempt_id, 'confirmed')
            view = round_reward_view(after, activity_after, config_after, **_scope_args(binding, client))
            public = _publish(runner, account_id, binding, view, 'done')
            runner.store.mark_account(account_id, 'verified', actual)
            runner.item(job_id, account_id, 'done', '轮次奖励', NOTES['confirmed'])
            return public
        except WorkflowStopRequested:
            _update_attempt(runner.store, account_id, binding, attempt_id, 'interrupted')
            _publish(runner, account_id, binding, plan, 'stopped')
            raise
        except asyncio.CancelledError:
            _update_attempt(runner.store, account_id, binding, attempt_id, 'interrupted')
            _publish(runner, account_id, binding, plan, 'interrupted')
            raise
        except Exception:
            _update_attempt(runner.store, account_id, binding, attempt_id, 'uncertain')
            _publish(runner, account_id, binding, plan, 'uncertain')
            raise GameError('uncertain') from None
