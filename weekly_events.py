"""Pure plans for active recruit/box weeks, with bounded material actions.

Supply fresh role_getroleinfo and activity_get bodies from the same connection.
Activity windows are milliseconds. Existing progress openTime is milliseconds
on CS and seconds on Dream. WS may omit it: the fresh activity response binds
its myTotalInfo by activity ID/type/window; a missing map or entry is unknown.

Current provider/server/version config may be a checked public table or an
explicit runtime observation. Recruit needs ConstantConf.recruitTicketId.
Boxes additionally need current ItemConf and confirmedBoxScores: local
params[0] alone does not prove server scoring. Only IDs 2001..2004, positive
confirmed scores, and at most ten boxes are eligible. Zero-score 2005 stays out.

No network, scheduler, gold spending, purchase, or reward-choice claim is here.
Execute one action, honor the response's cDTime/openCDTime, read new role AND
activity, verify, then replan. An unknown result is never a retry instruction.
Stage rewards are automatic in the audited UI; complete[index] records their
awarded round. Optional round-choice rewards require separate explicit policy.
"""
from __future__ import annotations

from collections.abc import Mapping
import json
import re

PROVIDERS = frozenset({'cs', 'wushuang', 'dream', 'dianfeng'})
EVENT_TYPES = frozenset({1, 2})
MATERIAL_COMMANDS = frozenset({'hero_recruit', 'item_openbox'})
MAX_INT = 2 ** 53 - 1
MAX_COUNT = 2 ** 256 - 1
MAX_MAP = 10000
MAX_ITEM_EXT_CHARS = 65536
BOX_IDS = frozenset({2001, 2002, 2003, 2004})
CLOCK_SKEW_MS = 5000


class _Invalid(Exception):
    def __init__(self, reason):
        self.reason = reason


def _uint(value, *, minimum=0, reason='state_invalid'):
    if type(value) is not int or not minimum <= value <= MAX_INT:
        raise _Invalid(reason)
    return value


def _id(value, *, zero=False):
    if type(value) is int:
        _uint(value, minimum=0 if zero else 1, reason='identity_invalid')
        return value
    pattern = r'(?:0|[1-9][0-9]*)' if zero else r'[1-9][0-9]*'
    if (not isinstance(value, str) or len(value) > 16 or not re.fullmatch(pattern, value)
            or int(value) > MAX_INT):
        raise _Invalid('identity_invalid')
    return int(value)


def _map(value, *, zero=False):
    if not isinstance(value, Mapping) or len(value) > MAX_MAP:
        raise _Invalid('state_missing' if value is None else 'state_invalid')
    result = {}
    for key, row in value.items():
        number = _id(key, zero=zero)
        if number in result:
            raise _Invalid('state_invalid')
        result[number] = row
    return result


def _clock(value):
    if type(value) is not int or not 10 ** 11 <= value <= MAX_INT:
        raise _Invalid('server_time_missing')
    return value


def _scope(role_body, activity_body, provider, expected_role_id, expected_server_id):
    if not isinstance(provider, str) or provider not in PROVIDERS:
        raise _Invalid('provider_unsupported')
    if expected_role_id is None or expected_server_id is None:
        raise _Invalid('expected_identity_missing')
    rid, sid = _id(expected_role_id), _id(expected_server_id)
    if not isinstance(role_body, Mapping) or not isinstance(activity_body, Mapping):
        raise _Invalid('state_missing')
    role = role_body.get('role', role_body)
    nested_activity = activity_body.get('activity')
    activity = nested_activity if isinstance(nested_activity, Mapping) else activity_body
    if not isinstance(role, Mapping) or not isinstance(activity, Mapping):
        raise _Invalid('state_missing')
    for node in (role_body, role, activity_body, activity):
        if 'provider' in node and node['provider'] != provider:
            raise _Invalid('provider_mismatch')
    if _id(role.get('roleId')) != rid:
        raise _Invalid('role_changed')
    if _id(role.get('serverId')) != sid:
        raise _Invalid('server_changed')
    # Optional caller-added scope markers may only narrow, never override, role.
    for node in (activity_body, activity):
        if 'roleId' in node and _id(node['roleId']) != rid:
            raise _Invalid('role_changed')
        if 'serverId' in node and _id(node['serverId']) != sid:
            raise _Invalid('server_changed')
    return role, activity, str(rid), sid


def _rules(config, provider, sid):
    if not isinstance(config, Mapping):
        raise _Invalid('config_missing')
    if config.get('provider') != provider:
        raise _Invalid('config_provider_mismatch')
    if config.get('current') is not True:
        raise _Invalid('config_not_current')
    if 'serverId' not in config or _id(config['serverId']) != sid:
        raise _Invalid('config_server_mismatch')
    for field in ('version', 'source'):
        if not isinstance(config.get(field), str) or not config[field].strip():
            raise _Invalid('config_' + field + '_missing')
    if not isinstance(config.get('tables'), Mapping):
        raise _Invalid('config_table_missing')
    return config['tables']


def _count(value):
    if type(value) is not int or not 0 <= value <= MAX_COUNT:
        raise _Invalid('inventory_state_invalid')
    return value


def _ext_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate_ext_key')
        result[key] = value
    return result


def _ext_constant(value):
    raise ValueError('invalid_ext_constant')


def _regular_item_ext(ext):
    # GDItem.ext is any_t on the audited client. Empty wire strings carry no
    # expiry extension; JSON objects must still have their expiry checked.
    if ext is None or ext == '':
        return None
    if isinstance(ext, str):
        if len(ext) > MAX_ITEM_EXT_CHARS:
            raise _Invalid('inventory_state_invalid')
        try:
            ext = json.loads(ext, object_pairs_hook=_ext_object, parse_constant=_ext_constant)
        except (ValueError, RecursionError):
            raise _Invalid('inventory_state_invalid') from None
    if not isinstance(ext, Mapping) or len(ext) > MAX_MAP:
        raise _Invalid('inventory_state_invalid')
    # Decoder recursion limits differ between Python versions. Enforce our
    # own bounded traversal for both decoded JSON and direct wire mappings.
    pending=[(ext,0)];visited=0
    while pending:
        node,depth=pending.pop();visited+=1
        if depth>32 or visited>4096:
            raise _Invalid('inventory_state_invalid')
        if isinstance(node,Mapping):pending.extend((value,depth+1) for value in node.values())
        elif isinstance(node,list):pending.extend((value,depth+1) for value in node)
    return ext


def _inventory(role, item_id, now):
    """A proven available lower bound, plus explicit source completeness.

    Missing/invalid sources are never filled with empty maps. Known regular
    stock can still establish a safe small batch when expireItems is omitted.
    Excluding expired rows follows RoleDataView.getItemQuantity's clock units.
    """
    regular = None
    regular_state = 'missing' if 'items' not in role else 'invalid'
    try:
        items = _map(role.get('items'))
        if item_id not in items:
            regular = 0
        else:
            item = items[item_id]
            if not isinstance(item, Mapping) or 'quantity' not in item:
                raise _Invalid('inventory_state_missing')
            if 'itemId' in item and _id(item['itemId']) != item_id:
                raise _Invalid('inventory_identity_mismatch')
            regular = _count(item['quantity'])
            ext = _regular_item_ext(item.get('ext'))
            if isinstance(ext, Mapping) and 'expireTime' in ext:
                expiry = ext['expireTime']
                if type(expiry) is not int or not -1 <= expiry <= MAX_INT:
                    raise _Invalid('inventory_state_invalid')
                if expiry > 0 and now >= expiry * 1000:
                    regular = 0
        regular_state = 'known'
    except _Invalid:
        regular = None
    expiring = 0
    expiry_state = 'missing' if 'expireItems' not in role else 'invalid'
    try:
        rows = _map(role.get('expireItems'))
        expiry_state = 'known'
        for instance_id, row in rows.items():
            try:
                if not isinstance(row, Mapping):
                    raise _Invalid('inventory_state_invalid')
                cid = _id(row.get('itemId'))
                if cid != item_id:
                    continue
                if 'id' in row and _id(row['id']) != instance_id:
                    raise _Invalid('inventory_identity_mismatch')
                expiry = _uint(row.get('expire'))
                quantity = _count(row.get('quantity'))
                if not expiry or now < expiry * 1000:
                    expiring = _count(expiring + quantity)
            except _Invalid:
                expiry_state = 'partial'
    except _Invalid:
        pass
    available = _count((regular if regular is not None else 0) + expiring)
    return {'available': available,
            'complete': regular_state == 'known' and expiry_state == 'known',
            'regularQuantity': regular, 'knownExpiringQuantity': expiring,
            'regularState': regular_state, 'expireItemsState': expiry_state}


def weekly_events_view(value):
    """Copy a plan/verification for a JS boundary, preserving huge counts.

    Call after selecting the display fields to publish. This is a numeric
    representation helper, not a filter for arbitrary role bodies or secrets.
    """
    if type(value) is int and abs(value) > MAX_INT:
        return str(value)
    if isinstance(value, Mapping):
        return {key: weekly_events_view(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [weekly_events_view(item) for item in value]
    return value


def _table_row(tables, name, item_id):
    raw = tables.get(name)
    if isinstance(raw, Mapping):
        rows = _map(raw)
        row = rows.get(item_id)
    elif isinstance(raw, list) and len(raw) <= MAX_MAP:
        rows = {}
        for row in raw:
            if not isinstance(row, Mapping):
                raise _Invalid('config_invalid')
            cid = _id(row.get('id'))
            if cid in rows:
                raise _Invalid('config_invalid')
            rows[cid] = row
        row = rows.get(item_id)
    else:
        raise _Invalid('config_table_missing')
    if not isinstance(row, Mapping) or _id(row.get('id')) != item_id:
        raise _Invalid('config_item_missing')
    return row


def _event(entry, state, provider, now, target_rounds):
    if not isinstance(entry, Mapping) or not isinstance(state, Mapping):
        raise _Invalid('progress_missing')
    aid = _id(entry.get('id'))
    typ = _uint(entry.get('type'), minimum=1)
    begin, end = _clock(entry.get('openTime')), _clock(entry.get('endTime'))
    if begin >= end:
        raise _Invalid('period_invalid')
    if now < begin:
        raise _Invalid('event_not_open')
    if now >= end:
        raise _Invalid('event_ended')
    if 'openTime' in state:
        marker = _uint(state['openTime'], minimum=1, reason='progress_period_mismatch')
        if provider == 'dream':
            if marker >= 10 ** 11 or marker != begin // 1000:
                raise _Invalid('progress_period_mismatch')
            marker_unit = 'seconds'
        elif provider == 'cs':
            if marker != begin:
                raise _Invalid('progress_period_mismatch')
            marker_unit = 'milliseconds'
        else:
            # Actual WS samples omit the field. If present, accept only a
            # unit-unambiguous exact match to this activity's opening time.
            if marker == begin:
                marker_unit = 'milliseconds'
            elif marker < 10 ** 11 and marker == begin // 1000:
                marker_unit = 'seconds'
            else:
                raise _Invalid('progress_period_mismatch')
    elif provider == 'wushuang':
        marker_unit = 'omitted_same_activity_response'
    else:
        raise _Invalid('progress_period_missing')
    data = entry.get('data')
    if not isinstance(data, Mapping):
        raise _Invalid('activity_rules_missing')
    maximum = _uint(data.get('rounds'), minimum=1)
    if maximum > 1000:
        raise _Invalid('activity_rules_invalid')
    rewards = data.get('rewards')
    if not isinstance(rewards, list) or not 1 <= len(rewards) <= 1000:
        raise _Invalid('activity_rules_invalid')
    thresholds = []
    for row in rewards:
        if not isinstance(row, Mapping):
            raise _Invalid('activity_rules_invalid')
        threshold = _uint(row.get('num'), minimum=1)
        if thresholds and threshold <= thresholds[-1]:
            raise _Invalid('activity_rules_invalid')
        thresholds.append(threshold)
    round_target = thresholds[-1]
    current_round = _uint(state.get('rounds'), minimum=1)
    current_num = _uint(state.get('num'))
    if current_round > maximum:
        raise _Invalid('progress_invalid')
    counts = _map(state.get('complete'), zero=True)
    for index, count in counts.items():
        _uint(count)
        if index >= len(thresholds) or count > maximum:
            raise _Invalid('progress_invalid')
    goal_rounds = maximum if target_rounds is None else _uint(target_rounds, minimum=1)
    if goal_rounds > maximum:
        raise _Invalid('target_rounds_invalid')
    progress = (current_round - 1) * round_target + current_num
    goal = goal_rounds * round_target
    _uint(progress)
    _uint(goal)
    all_done = current_round >= maximum and current_num >= round_target
    completed = max(current_round - (0 if all_done else 1), 0)
    expected_counts = [min(maximum, current_round - 1 + int(current_num >= n)) for n in thresholds]
    awarded = [counts.get(i, 0) for i in range(len(thresholds))]
    if any(a > e for a, e in zip(awarded, expected_counts)):
        raise _Invalid('progress_invalid')
    return {'activityId': aid, 'type': typ, 'period': {'start': begin, 'end': end},
            'currentRound': current_round, 'maxRounds': maximum, 'currentNum': current_num,
            'roundTarget': round_target, 'targetRounds': goal_rounds, 'thresholds': thresholds,
            'awardedRounds': awarded, 'expectedAwardedRounds': expected_counts,
            'progress': progress, 'targetProgress': goal, 'remainingTotal': max(0, goal - progress),
            'allRoundsDone': all_done, 'targetDone': progress >= goal,
            'completedRounds': completed, 'progressPeriodBinding': marker_unit,
            'stageRewardsSynchronized': awarded == expected_counts}


def _events(activity, event_types, provider, now, target_rounds):
    entries = activity.get('activity')
    if not isinstance(entries, list) or len(entries) > 10000:
        raise _Invalid('activities_missing')
    progress = _map(activity.get('myTotalInfo'))
    found = {}
    for entry in entries:
        if not isinstance(entry, Mapping):
            raise _Invalid('activity_state_invalid')
        typ = entry.get('type')
        if type(typ) is not int or typ not in event_types:
            continue
        if typ in found:
            raise _Invalid('activity_ambiguous')
        aid = _id(entry.get('id'))
        found[typ] = (entry, progress.get(aid))
    return found


def plan_weekly_events(role_body, activity_body, config=None, *, provider='cs',
                       server_time_ms=None, expected_role_id=None, expected_server_id=None,
                       event_types=(1, 2), target_rounds=None):
    """Plan at most one bounded material action per active event, no I/O.

    target_rounds is a positive absolute number of completed rounds, or None
    for all rounds advertised by this live event. Missing inventory rows mean
    zero only in a complete explicit items map. Refunded materials are never
    added to progress; only new activity state determines the next action.
    """
    result = {'provider': provider, 'roleId': None, 'serverId': None,
              'serverTimeMs': server_time_ms, 'configVersion': None,
              'events': [], 'actions': [], 'blocked': [], 'skipped': []}

    def issue(where, reason, typ=None, aid=None):
        row = {'feature': 'weekly_event', 'reason': reason}
        if typ is not None: row['type'] = typ
        if aid is not None: row['activityId'] = aid
        result[where].append(row)

    try:
        if (not isinstance(event_types, (list, tuple)) or not event_types
                or any(type(t) is not int or t not in EVENT_TYPES for t in event_types)
                or len(set(event_types)) != len(event_types)):
            raise _Invalid('event_types_invalid')
        if target_rounds is not None:
            _uint(target_rounds, minimum=1, reason='target_rounds_invalid')
        role, activity, rid, sid = _scope(role_body, activity_body, provider,
                                         expected_role_id, expected_server_id)
        result.update(roleId=rid, serverId=sid)
        now = _clock(server_time_ms)
        found = _events(activity, event_types, provider, now, target_rounds)
    except _Invalid as exc:
        issue('blocked', exc.reason)
        return result
    try:
        tables = _rules(config, provider, sid)
        result['configVersion'] = config['version']
        config_error = None
    except _Invalid as exc:
        tables, config_error = {}, exc.reason
    for typ in event_types:
        if typ not in found:
            issue('skipped', 'event_absent', typ)
            continue
        entry, state = found[typ]
        aid = _id(entry['id'])
        try:
            event = _event(entry, state, provider, now, target_rounds)
            result['events'].append(event)
            if not event['stageRewardsSynchronized']:
                raise _Invalid('stage_rewards_sync_required')
            if event['targetDone']:
                issue('skipped', 'target_complete', typ, aid)
                continue
            if event['currentNum'] >= event['roundTarget']:
                raise _Invalid('round_transition_sync_required')
            if config_error:
                raise _Invalid(config_error)
            remaining = min(event['remainingTotal'], event['roundTarget'] - event['currentNum'])
            if typ == 1:
                constants = tables.get('ConstantConf')
                if not isinstance(constants, Mapping):
                    raise _Invalid('config_table_missing')
                item_id = _id(constants.get('recruitTicketId'))
                inventory = _inventory(role, item_id, now)
                quantity = inventory['available']
                if not quantity:
                    if not inventory['complete']:
                        raise _Invalid('inventory_incomplete')
                    issue('skipped', 'materials_exhausted', typ, aid)
                    continue
                number = 10 if min(quantity, remaining) >= 10 else 1
                score = 1
                command = 'hero_recruit'
                params = {'recruitNumber': number, 'recruitType': 1, 'byClub': False}
            else:
                box_scope = config.get('boxScorePeriod')
                if box_scope is not None:
                    if (not isinstance(box_scope, Mapping)
                            or _id(box_scope.get('activityId')) != aid
                            or _clock(box_scope.get('openTime')) != event['period']['start']):
                        raise _Invalid('box_score_period_mismatch')
                raw_scores = config.get('confirmedBoxScores')
                if not isinstance(raw_scores, Mapping):
                    raise _Invalid('box_score_unverified')
                scores = _map(raw_scores)
                if not scores:
                    raise _Invalid('box_score_unverified')
                candidates = []
                unknown_inventory = False
                for item_id, score in scores.items():
                    if item_id not in BOX_IDS:
                        raise _Invalid('box_score_unverified')
                    score = _uint(score, minimum=1, reason='box_score_unverified')
                    row = _table_row(tables, 'ItemConf', item_id)
                    params_raw = row.get('params')
                    if (type(row.get('type')) is not int or row['type'] != 3
                            or not isinstance(params_raw, list) or not params_raw
                            or type(params_raw[0]) is not int or params_raw[0] != score):
                        raise _Invalid('box_score_config_mismatch')
                    inventory = _inventory(role, item_id, now)
                    quantity = inventory['available']
                    unknown_inventory = unknown_inventory or not inventory['complete']
                    if quantity:
                        # Highest confirmed positive score, then lower item ID.
                        candidates.append((score, -item_id, item_id, quantity, inventory))
                if not candidates:
                    if unknown_inventory:
                        raise _Invalid('inventory_incomplete')
                    issue('skipped', 'materials_exhausted', typ, aid)
                    continue
                score, _, item_id, quantity, inventory = max(candidates, key=lambda row: row[:2])
                number = min(10, quantity, max(1, (remaining + score - 1) // score))
                command, params = 'item_openbox', {'itemId': item_id, 'number': number}
            result['actions'].append({'feature': 'weekly_event', 'provider': provider,
                'roleId': rid, 'serverId': sid, 'type': typ, 'activityId': aid,
                'command': command, 'params': params, 'period': dict(event['period']),
                'serverTimeMs': server_time_ms, 'configVersion': result['configVersion'],
                'before': {'event': dict(event), 'itemId': item_id, 'quantity': quantity,
                           'inventory': inventory},
                'number': number, 'scorePerItem': score, 'expectedProgressDelta': number * score,
                'cooldownField': 'cDTime' if typ == 1 else 'openCDTime',
                'requiresFreshRoleAfter': True, 'requiresFreshActivityAfter': True})
        except _Invalid as exc:
            issue('blocked', exc.reason, typ, aid)
    return result


def verify_weekly_action(action, role_body, activity_body, *, provider='cs', server_time_ms=None,
                         expected_role_id=None, expected_server_id=None):
    """Verify exact activity movement; report inventory net change as observation.

    Returned inventoryDelta may be positive because an automatically granted
    stage reward can refund boxes/tickets. No refunded quantity is counted as
    new event progress or permission to repeat the request.
    """
    result = {'confirmed': False, 'reason': 'progress_not_confirmed',
              'inventoryVerified': False, 'assetVerified': False}
    try:
        role, activity, rid, sid = _scope(role_body, activity_body, provider,
                                         expected_role_id, expected_server_id)
        now = _clock(server_time_ms)
        if (not isinstance(action, Mapping) or not isinstance(action.get('command'), str)
                or action['command'] not in MATERIAL_COMMANDS):
            raise _Invalid('action_unsupported')
        if action.get('provider') != provider:
            raise _Invalid('action_provider_mismatch')
        if _id(action.get('roleId')) != _id(rid):
            raise _Invalid('role_changed')
        if _id(action.get('serverId')) != sid:
            raise _Invalid('server_changed')
        planned_time = _clock(action.get('serverTimeMs'))
        if now < planned_time - CLOCK_SKEW_MS:
            raise _Invalid('clock_mismatch')
        before = action.get('before')
        previous = before.get('event') if isinstance(before, Mapping) else None
        if not isinstance(previous, Mapping) or action.get('feature') != 'weekly_event':
            raise _Invalid('action_invalid')
        typ, aid = _uint(action.get('type'), minimum=1), _id(action.get('activityId'))
        if typ not in EVENT_TYPES or previous.get('type') != typ or previous.get('activityId') != aid:
            raise _Invalid('action_invalid')
        number = _uint(action.get('number'), minimum=1)
        score = _uint(action.get('scorePerItem'), minimum=1)
        item_id = _id(before.get('itemId'))
        old_quantity = _count(before.get('quantity'))
        old_awarded = previous.get('awardedRounds')
        if (not isinstance(old_awarded, list) or not old_awarded or len(old_awarded) > 1000
                or any(type(value) is not int or value < 0 or value > MAX_INT for value in old_awarded)):
            raise _Invalid('action_invalid')
        params = action.get('params')
        if not isinstance(params, Mapping):
            raise _Invalid('action_invalid')
        if typ == 1:
            if (action['command'] != 'hero_recruit' or number not in (1, 10) or score != 1
                    or set(params) != {'recruitNumber', 'recruitType', 'byClub'}
                    or type(params.get('recruitNumber')) is not int or params['recruitNumber'] != number
                    or type(params.get('recruitType')) is not int or params['recruitType'] != 1
                    or params.get('byClub') is not False):
                raise _Invalid('action_invalid')
        elif (action['command'] != 'item_openbox' or item_id not in BOX_IDS or number > 10
                or set(params) != {'itemId', 'number'}
                or type(params.get('itemId')) is not int or params['itemId'] != item_id
                or type(params.get('number')) is not int or params['number'] != number):
            raise _Invalid('action_invalid')
        if (old_quantity < number or type(action.get('expectedProgressDelta')) is not int
                or action['expectedProgressDelta'] != number * score):
            raise _Invalid('action_invalid')
        found = _events(activity, (typ,), provider, now, previous.get('targetRounds'))
        if typ not in found:
            raise _Invalid('period_changed')
        entry, state = found[typ]
        after = _event(entry, state, provider, now, previous.get('targetRounds'))
        if after['activityId'] != aid or after['period'] != previous.get('period') or action.get('period') != after['period']:
            raise _Invalid('period_changed')
        if after['maxRounds'] != previous.get('maxRounds') or after['thresholds'] != previous.get('thresholds'):
            raise _Invalid('activity_rules_changed')
        progress_before = _uint(previous.get('progress'))
        delta = after['progress'] - progress_before
        if delta < 0:
            raise _Invalid('progress_reversed')
        result.update(progressBefore=progress_before, progressAfter=after['progress'], progressDelta=delta,
                      allRoundsDone=after['allRoundsDone'], targetDone=after['targetDone'])
        try:
            inventory = _inventory(role, item_id, now)
            quantity = inventory['available']
            old_inventory = before.get('inventory')
            exact = (isinstance(old_inventory, Mapping) and old_inventory.get('complete') is True
                     and inventory['complete'])
            result.update(inventoryBefore=old_quantity, inventoryAfter=quantity,
                          inventoryVerified=exact, inventoryLowerBound=not exact)
            if exact:
                result['inventoryDelta'] = quantity - old_quantity
            else:
                result.update(inventoryObservation='available_lower_bounds_only',
                              inventoryKnownDelta=quantity - old_quantity)
        except _Invalid:
            result['inventoryObservation'] = 'unavailable'
        if not delta:
            return result
        # Final round can clamp at its cap; a bounded high-score box may
        # legitimately overshoot the remaining one or two points.
        full_goal = after['maxRounds'] * after['roundTarget']
        expected = number * score
        if delta != expected and not (after['allRoundsDone'] and delta == full_goal - progress_before
                                       and 0 < delta < expected):
            raise _Invalid('progress_mismatch')
        if len(old_awarded) != len(after['awardedRounds']):
            raise _Invalid('action_invalid')
        if any(new < old for new, old in zip(after['awardedRounds'], old_awarded)):
            raise _Invalid('reward_state_reversed')
        if not after['stageRewardsSynchronized']:
            raise _Invalid('stage_rewards_not_confirmed')
        result.update(confirmed=True, reason='event_progress_confirmed',
                      stageRewardsVerified=True, crossedRound=after['currentRound'] != previous.get('currentRound'))
    except _Invalid as exc:
        result['reason'] = exc.reason
    return result
