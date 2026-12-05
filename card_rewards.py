"""Pure planning and readback for existing privilege-card daily rewards.

This module imports no transport, opens no accounts, and can emit only
``card_claimreward``. Purchases, activation, renewal and immediate purchase
rewards are outside its interface. Supply a fresh, complete role_getroleinfo
body, its provider, expected role ID and that connection's server clock in
milliseconds. A role delta with a missing cardTime map is never an empty map.

Optional config follows daily_rewards' contract: provider, current=True,
nonempty version/source, optional serverId, and tables.CardConf. A supplied
invalid or mismatched config blocks planning; it never falls back silently.
Without config, independently audited CS/WS IDs are usable together with live
role entitlement. Dream IDs require current scoped config; its gameplay logic
has historical evidence and its 607 generated declarations confirm the wire
schema, but this module makes no live Dream compatibility claim.

Execute one action, read a new complete role, verify, then replan. An uncertain
request must not be retried from this plan. Confirmation covers the card's
claim timestamp; reward receipt and inventory reconciliation remain separate.
"""
from __future__ import annotations

from collections.abc import Mapping
import copy
import json
import re


PROVIDERS = frozenset({'cs', 'wushuang', 'dream','dianfeng'})
CLAIM_COMMANDS = frozenset({'card_claimreward'})
DAY = 86400
OFFSET = 8 * 3600
CLOCK_SKEW = 5
MAX_INT = 2 ** 53 - 1
MAX_CARDS = 1000
# IDs and the sole free-card flag were checked separately in both packages.
# Prices/durations are deliberately not embedded as current server authority.
CONFIRMED_CARDS = {
    'cs': {1: True, 4001: False, 4002: False, 4003: False},
    'wushuang': {1: True, 4001: False, 4002: False, 4003: False},
    'dream': {},
    'dianfeng': {},
}


class _Invalid(Exception):
    def __init__(self, reason):
        self.reason = reason


def extract_card_tables(payload):
    """Extract CardConf from decoded JSON or a Cocos JsonAsset JSON wrapper.

    This does not execute scripts, decode binary config, combine ambiguous
    copies, or mark a packaged/historical table current.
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
            if 'CardConf' in node:
                if not isinstance(node['CardConf'], (Mapping, list)):
                    raise ValueError('config_table_invalid')
                candidates.append({'CardConf': copy.deepcopy(node['CardConf'])})
                continue
            pending.extend((value, depth + 1) for value in node.values()
                           if isinstance(value, (Mapping, list)))
        else:
            pending.extend((value, depth + 1) for value in node
                           if isinstance(value, (Mapping, list)))
    if len(candidates) != 1:
        raise ValueError('config_tables_missing' if not candidates else 'config_tables_ambiguous')
    return candidates[0]


def _integer(value, *, minimum=0, reason='state_invalid'):
    if type(value) is not int or not minimum <= value <= MAX_INT:
        raise _Invalid(reason)
    return value


def _id(value):
    if type(value) is int:
        if not 1 <= value <= MAX_INT:
            raise _Invalid('identity_invalid')
        value = str(value)
    if (not isinstance(value, str) or len(value) > 16
            or not re.fullmatch(r'[1-9][0-9]*', value) or int(value) > MAX_INT):
        raise _Invalid('identity_invalid')
    return int(value)


def _provider(provider, body):
    if not isinstance(provider, str) or provider not in PROVIDERS:
        raise _Invalid('provider_unsupported')
    # Bare role_getroleinfo bodies normally do not contain provider metadata.
    # If the caller adds it, reject a mismatch rather than silently stripping it.
    if isinstance(body, Mapping):
        for node in (body, body.get('role')):
            if isinstance(node, Mapping) and 'provider' in node and node['provider'] != provider:
                raise _Invalid('role_provider_mismatch')


def _role(body, expected_role_id):
    if expected_role_id is None:
        raise _Invalid('expected_role_id_missing')
    expected = _id(expected_role_id)
    if not isinstance(body, Mapping):
        raise _Invalid('state_missing')
    role = body.get('role', body)
    if not isinstance(role, Mapping):
        raise _Invalid('state_missing')
    rid = _id(role.get('roleId'))
    if rid != expected:
        raise _Invalid('role_changed')
    sid = _id(role['serverId']) if 'serverId' in role else None
    return role, str(rid), sid


def _clock(server_time_ms):
    if type(server_time_ms) is not int or not 10 ** 11 <= server_time_ms <= MAX_INT:
        raise _Invalid('server_time_missing')
    now = server_time_ms // 1000
    today = (now + OFFSET) // DAY * DAY - OFFSET
    return now, today


def _cards(value):
    if not isinstance(value, Mapping) or len(value) > MAX_CARDS:
        raise _Invalid('state_missing' if value is None else 'state_invalid')
    result = {}
    for key, state in value.items():
        cid = _id(key)
        if cid in result:
            raise _Invalid('state_invalid')
        result[cid] = state
    return result


def _state(value, *, free=False):
    if not isinstance(value, Mapping):
        raise _Invalid('state_missing' if value is None else 'state_invalid')
    # Missing fields are unknown, even though generated GDCard defaults to zero.
    if 'lastClaimTime' not in value or (not free and 'expireTime' not in value):
        raise _Invalid('state_missing')
    # Free-card eligibility does not use expiration. An omitted free expiry
    # stays unknown; it is never filled with zero or borrowed from another ID.
    expiry = value.get('expireTime')
    if expiry is not None or not free:
        expiry = _integer(expiry)
    return expiry, _integer(value['lastClaimTime'])


def _card_config(config, provider, server_id):
    if config is None:
        return dict(CONFIRMED_CARDS[provider]), None, 'audited_ids_with_live_role'
    if not isinstance(config, Mapping):
        raise _Invalid('config_invalid')
    if config.get('provider') != provider:
        raise _Invalid('config_provider_mismatch')
    if config.get('current') is not True:
        raise _Invalid('config_not_current')
    for key in ('version', 'source'):
        if not isinstance(config.get(key), str) or not config[key].strip():
            raise _Invalid('config_' + key + '_missing')
    if 'serverId' in config and (server_id is None or _id(config['serverId']) != server_id):
        raise _Invalid('config_server_mismatch')
    tables = config.get('tables')
    raw = tables.get('CardConf') if isinstance(tables, Mapping) else None
    if not isinstance(raw, (list, Mapping)):
        raise _Invalid('config_table_missing')
    if len(raw) > MAX_CARDS:
        raise _Invalid('config_invalid')
    result = {}
    for key, row in (raw.items() if isinstance(raw, Mapping) else enumerate(raw)):
        try:
            if not isinstance(row, Mapping):
                raise _Invalid('config_invalid')
            cid = _id(row.get('id'))
            if isinstance(raw, Mapping) and _id(key) != cid:
                raise _Invalid('config_invalid')
            spend = _integer(row.get('cardSpend'), reason='config_invalid')
            if cid in result:
                raise _Invalid('config_invalid')
            result[cid] = spend == 0
        except _Invalid:
            raise _Invalid('config_invalid') from None
    return result, config['version'], 'current_config_with_live_role'


def plan_card_rewards(role_body, config=None, *, provider='cs', server_time_ms=None,
                      expected_role_id=None):
    """Return account-scoped claim actions, skipped cards and blocked cards.

    Paid/lifetime cards need an explicit cardTime entry with expireTime > now.
    cardDay=-1 never makes an expired/unowned lifetime card eligible. The only
    absent-entry default is confirmed free card 1, matching VipModule's branch.
    A current config may confirm other IDs, but does not establish ownership.
    """
    result = {'provider': provider, 'roleId': None, 'configVersion': None,
              'serverTimeMs': server_time_ms, 'actions': [], 'blocked': [], 'skipped': []}

    def issue(where, reason, card_id=None):
        item = {'feature': 'card_reward', 'reason': reason}
        if card_id is not None:
            item['cardId'] = card_id
        result[where].append(item)

    try:
        _provider(provider, role_body)
        role, rid, sid = _role(role_body, expected_role_id)
        result['roleId'] = rid
        now, today = _clock(server_time_ms)
        states = _cards(role.get('cardTime'))
        known, version, evidence = _card_config(config, provider, sid)
        result['configVersion'] = version
    except _Invalid as exc:
        issue('blocked', exc.reason)
        return result
    if not known:
        issue('blocked', 'card_ids_unverified')
        return result
    for cid in sorted(set(known) | set(states)):
        if cid not in known:
            issue('blocked', 'card_id_unverified', cid)
            continue
        free = known[cid]
        present = cid in states
        try:
            if present:
                expiry, last = _state(states[cid], free=free)
                if last > now + CLOCK_SKEW or last >= today + DAY:
                    raise _Invalid('clock_mismatch')
                if not free and expiry <= now:
                    issue('skipped', 'expired', cid)
                    continue
                if last >= today:
                    issue('skipped', 'already_claimed', cid)
                    continue
            elif cid == 1 and free:
                # Explicit source rule: no GDCard for free ID 1 => state 1.
                expiry = last = None
            else:
                issue('skipped', 'not_owned', cid)
                continue
            action = {'feature': 'card_reward', 'provider': provider, 'roleId': rid,
                      'serverId': sid, 'command': 'card_claimreward', 'params': {'cardId': cid},
                      'before': {'entryPresent': present, 'expireTime': expiry,
                                 'lastClaimTime': last, 'free': free},
                      'period': {'start': today, 'end': today + DAY},
                      'serverTimeMs': server_time_ms, 'configVersion': version,
                      'evidence': evidence, 'requiresFreshRoleAfter': True}
            result['actions'].append(action)
        except _Invalid as exc:
            issue('blocked', exc.reason, cid)
    return result


def verify_card_reward(action, role_body, *, provider='cs', server_time_ms=None,
                       expected_role_id=None):
    """Confirm a card's claim timestamp using a NEW complete scoped role.

    False/unknown confirmation is never permission to retry an uncertain claim.
    This checks state change for this server day, not reward inventory credit.
    """
    result = {'confirmed': False, 'reason': 'state_not_confirmed', 'assetVerified': False}
    try:
        _provider(provider, role_body)
        role, rid, sid = _role(role_body, expected_role_id)
        now, today = _clock(server_time_ms)
        if (not isinstance(action, Mapping) or not isinstance(action.get('command'), str)
                or action['command'] not in CLAIM_COMMANDS):
            raise _Invalid('action_unsupported')
        if action.get('feature') != 'card_reward':
            raise _Invalid('action_invalid')
        if action.get('provider') != provider:
            raise _Invalid('action_provider_mismatch')
        if _id(action.get('roleId')) != _id(rid):
            raise _Invalid('role_changed')
        action_sid = action.get('serverId')
        if action_sid is not None and (sid is None or _id(action_sid) != sid):
            raise _Invalid('server_changed')
        planned_now, planned_day = _clock(action.get('serverTimeMs'))
        period = action.get('period')
        if (not isinstance(period, Mapping) or type(period.get('start')) is not int
                or type(period.get('end')) is not int
                or period['start'] != planned_day or period['end'] != planned_day + DAY):
            raise _Invalid('action_invalid')
        if today != planned_day:
            raise _Invalid('period_changed')
        if now < planned_now - CLOCK_SKEW:
            raise _Invalid('clock_mismatch')
        params, before = action.get('params'), action.get('before')
        if (not isinstance(params, Mapping) or set(params) != {'cardId'}
                or type(params['cardId']) is not int or not isinstance(before, Mapping)
                or type(before.get('entryPresent')) is not bool or type(before.get('free')) is not bool):
            raise _Invalid('action_invalid')
        cid = _id(params['cardId'])
        if before['entryPresent']:
            expiry, last = _state(before, free=before['free'])
            if last >= planned_day or (not before['free'] and expiry <= planned_now):
                raise _Invalid('action_invalid')
        elif (cid != 1 or not before['free'] or before.get('expireTime') is not None
              or before.get('lastClaimTime') is not None):
            raise _Invalid('action_invalid')
        cards = _cards(role.get('cardTime'))
        if cid not in cards:
            return result
        _, claimed = _state(cards[cid], free=before['free'])
        if claimed > now + CLOCK_SKEW or claimed >= today + DAY:
            raise _Invalid('clock_mismatch')
        if claimed >= today and claimed >= planned_now - CLOCK_SKEW:
            result.update(confirmed=True, reason='claim_state_confirmed')
    except _Invalid as exc:
        result['reason'] = exc.reason
    return result
