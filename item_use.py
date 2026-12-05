"""Per-account bounded material use with durable, non-replayed uncertain writes.

Inventory is a fresh available lower bound, never an assumed complete zero.
Every public material quantity is a decimal string. Operation counts and
bounded native request parameters remain integers. A command receipt can
acknowledge execution without proving net assets: rewards may refund material
and a native single recruit may use an available free attempt.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
import hashlib
import json
import math
import re
import time
import uuid

from game_client import GameError, role_summary
from item_use_client import BOX_IDS, _validate_action
from task_control import WorkflowStopRequested
from weekly_events import MAX_COUNT, MAX_INT, _Invalid, _inventory


PROVIDERS = ('cs', 'wushuang', 'dream','dianfeng')
SUPPORTED_IDS = frozenset({1001, *BOX_IDS})
ITEMS = (
    (1001, '招募令'), (2001, '木箱'), (2002, '青铜宝箱'),
    (2003, '黄金宝箱'), (2004, '铂金宝箱'), (2005, '钻石宝箱'),
    (1011, '普通鱼竿'), (1012, '高级鱼竿'), (1021, '扫荡魔毯'),
    (1008, '木材火把'), (1009, '青铜火把'), (1010, '咸神火把'),
    (6001, '金锤'), (3005, '随机紫将碎片'), (3006, '随机橙将碎片'),
    (3007, '随机红将碎片'),
)
ITEM_IDS = frozenset(item_id for item_id, _ in ITEMS)
HOLD_STATUSES = frozenset({'in_flight', 'uncertain', 'interrupted'})
ENTRY_STATUSES = HOLD_STATUSES | {'confirmed', 'rejected'}
MAX_ACTIONS = 5000
DEFAULT_MAX_ACTIONS = 100
MAX_HISTORY_ENTRIES = 10000
_DECIMAL = re.compile(r'[0-9]+\Z', flags=re.ASCII)


def _quantity(value):
    if type(value) is str:
        if not 1 <= len(value) <= len(str(MAX_COUNT)) or not _DECIMAL.fullmatch(value):
            raise ValueError('道具数量需为非负整数或十进制整数字符串')
        value = int(value)
    if type(value) is not int or not 0 <= value <= MAX_COUNT:
        raise ValueError('道具数量需为非负整数或十进制整数字符串')
    return value


def item_use_options(options, *, execute=True):
    """Normalize JSON options without boolean/float/string coercions."""
    if type(options) is not dict:
        raise ValueError('批量道具选项无效')
    if not execute:
        if options:
            raise ValueError('读取背包不接受消耗选项')
        return {}
    if set(options) - {'quantities', 'maxActions'}:
        raise ValueError('批量道具选项无效')
    raw = options.get('quantities', {})
    maximum = options.get('maxActions', DEFAULT_MAX_ACTIONS)
    if type(raw) is not dict or len(raw) > len(ITEMS):
        raise ValueError('请选择已核实的道具并填写使用上限')
    if type(maximum) is not int or not 1 <= maximum <= MAX_ACTIONS:
        raise ValueError('操作批次上限需为1到5000的整数')
    quantities = {}
    for key, value in raw.items():
        if type(key) is not str or key not in {str(item_id) for item_id in ITEM_IDS}:
            raise ValueError('道具编号未核实')
        number = _quantity(value)
        if int(key) not in SUPPORTED_IDS and number:
            raise ValueError('该道具尚未开放自动使用')
        quantities[key] = str(number)
    return {'quantities': quantities, 'maxActions': maximum}


def _clock(value):
    return type(value) is int and 0 < value <= MAX_INT


def _inventory_view(role, item_id, now):
    supported = item_id in SUPPORTED_IDS
    reason = None if supported else ('box_type_unverified' if item_id == 2005
                                      else 'native_contract_unverified')
    if not _clock(now):
        inventory = {'available': 0, 'complete': False, 'regularQuantity': None,
                     'knownExpiringQuantity': 0, 'regularState': 'unknown',
                     'expireItemsState': 'unknown'}
        inventory_reason = 'server_time_missing'
    else:
        try:
            inventory = _inventory(role, item_id, now)
            inventory_reason = None if inventory['complete'] else 'inventory_incomplete'
        except _Invalid:
            inventory = {'available': 0, 'complete': False, 'regularQuantity': None,
                         'knownExpiringQuantity': 0, 'regularState': 'invalid',
                         'expireItemsState': 'invalid'}
            inventory_reason = 'inventory_invalid'
    available = inventory['available']
    return {'itemId': item_id, 'supported': supported, 'reason': reason,
            'quantity': str(available),
            'known': inventory['complete'] or available > 0,
            'complete': inventory['complete'], 'lowerBound': not inventory['complete'],
            'regularQuantity': (None if inventory['regularQuantity'] is None
                                else str(inventory['regularQuantity'])),
            'knownExpiringQuantity': str(inventory['knownExpiringQuantity']),
            'regularState': inventory['regularState'],
            'expireItemsState': inventory['expireItemsState'],
            'inventoryReason': inventory_reason}


def item_use_view(role_body, *, provider='cs', server_time_ms=None,
                  expected_role_id=None, expected_server_id=None):
    if provider not in PROVIDERS:
        raise GameError('unsupported')
    credentials = {'sessionProvider': provider}
    if expected_server_id is not None:
        if type(expected_server_id) is not int or expected_server_id <= 0:
            raise GameError('role_shape')
        credentials['serverId'] = expected_server_id
    actual = role_summary(role_body, credentials)
    if (expected_role_id is not None and actual['roleId'] != str(expected_role_id)):
        raise GameError('role_shape')
    role = role_body.get('role', role_body)
    items = [dict(_inventory_view(role, item_id, server_time_ms), name=name)
             for item_id, name in ITEMS]
    return {'provider': provider, 'roleId': actual['roleId'],
            'serverId': actual.get('serverId'), 'items': items}


def _receipt_rows(rows, *, exact_length=None, recruit=False):
    if (type(rows) is not list or not rows or len(rows) > 1000
            or (exact_length is not None and len(rows) != exact_length)):
        return None
    normalized = []
    for row in rows:
        if type(row) is not dict:
            return None
        kind, item_id, value = row.get('type'), row.get('itemId'), row.get('value')
        if (type(kind) is not int or not 0 <= kind <= MAX_INT
                or type(item_id) is not int or not (1 if recruit else 0) <= item_id <= MAX_INT
                or type(value) is not int or not 0 < value <= MAX_COUNT):
            return None
        normalized.append({'type': kind, 'itemId': item_id, 'value': str(value)})
    digest = hashlib.sha256(json.dumps(normalized, sort_keys=True,
                                      separators=(',', ':')).encode()).hexdigest()
    return {'rowCount': len(rows), 'digest': digest}


def verify_item_use(action, response, before_inventory, after_inventory):
    """Require native result evidence; a net inventory decrease is insufficient.

    The caller must obtain the response from the seq-correlated strict client
    and refresh the same account identity/inventory before calling this helper.
    Confirmation means the bounded request has a native execution receipt;
    it does not assert exact gross asset cost from a potentially refunded net.
    """
    result = {'confirmed': False, 'reason': 'execution_receipt_missing',
              'assetVerified': False}
    if type(action) is not dict or type(response) is not dict:
        return result
    try:
        _validate_action(action.get('command'), action.get('params'))
    except GameError:
        result['reason'] = 'action_invalid'
        return result
    item_id, number = action.get('itemId'), action.get('number')
    if type(item_id) is not int or type(number) is not int or number <= 0:
        result['reason'] = 'action_invalid'
        return result
    command, params = action['command'], action['params']
    if ((command == 'hero_recruit' and (item_id != 1001 or params['recruitNumber'] != number))
            or (command == 'item_openbox' and (params['itemId'] != item_id or params['number'] != number))):
        result['reason'] = 'action_invalid'
        return result
    if 'code' in response and (type(response['code']) is not int or response['code'] != 0):
        result['reason'] = 'execution_receipt_invalid'
        return result
    # The native recruit UIs consume Hero_RecruitResp.reward. RecruitModule
    # passes that array to the dialog as its local model field `result`;
    # the protocol also declares a legacy result[] but the current client
    # does not use it for these rewards. Do not accept UI/legacy result data
    # as a substitute for an actual command reward receipt.
    receipt = _receipt_rows(response.get('reward'),
                            exact_length=number if command == 'hero_recruit' else None,
                            recruit=command == 'hero_recruit')
    if receipt is None:
        return result
    result.update(confirmed=True, reason='native_execution_receipt',
                  evidenceSource='recruit_reward_receipt' if command == 'hero_recruit'
                  else 'openbox_reward_receipt', receipt=receipt)
    if (type(before_inventory) is dict and type(after_inventory) is dict
            and before_inventory.get('itemId') == item_id
            and after_inventory.get('itemId') == item_id):
        try:
            before, after = (_quantity(before_inventory['quantity']),
                             _quantity(after_inventory['quantity']))
        except (ValueError, KeyError):
            return result
        if before_inventory.get('complete') is True and after_inventory.get('complete') is True:
            result['inventoryDelta'] = str(after - before)
            result['assetVerified'] = after - before == -number
        else:
            result['inventoryKnownDelta'] = str(after - before)
            result['inventoryObservation'] = 'available_lower_bounds_only'
    return result


async def _checkpoint(runner, job_id, account_id):
    checkpoint = getattr(runner, 'workflow_checkpoint', runner.checkpoint)
    await checkpoint(job_id, account_id)


async def _snapshot(runner, job_id, account_id, client, credentials, role_params, expected):
    while True:
        await _checkpoint(runner, job_id, account_id)
        revision = runner.control_versions.get(job_id, 0)
        body = await client.request('role_getroleinfo', role_params)
        actual = role_summary(body, credentials)
        if (actual['roleId'] != expected['roleId']
                or actual.get('serverId') != expected.get('serverId')):
            raise GameError('role_shape')
        await _checkpoint(runner, job_id, account_id)
        if revision == runner.control_versions.get(job_id, 0):
            return body, actual, revision


def _origin_digest(credentials, provider, summary):
    from storage import account_origin
    try:
        origin = account_origin(credentials.get('url'))
    except ValueError:
        raise GameError('endpoint') from None
    binding = [provider, *origin, summary['serverId'], summary['roleId']]
    return hashlib.sha256(json.dumps(binding, separators=(',', ':')).encode()).hexdigest()


def _load_history(store, account_id, provider, summary, origin_digest):
    value = store.setting('itemUseHistory:' + account_id)
    scope = {'version': 1, 'provider': provider, 'roleId': summary['roleId'],
             'serverId': summary['serverId'], 'originDigest': origin_digest}
    if value is None:
        return dict(scope, entries=[])
    if (type(value) is not dict or any(type(value.get(key)) is not type(expected)
            or value[key] != expected for key, expected in scope.items())
            or type(value.get('entries')) is not list
            or len(value['entries']) > MAX_HISTORY_ENTRIES):
        raise ValueError('history_invalid')
    seen = set()
    for row in value['entries']:
        if (type(row) is not dict or type(row.get('id')) is not str or not row['id']
                or row['id'] in seen or type(row.get('jobId')) is not str
                or type(row.get('status')) is not str or row['status'] not in ENTRY_STATUSES
                or type(row.get('itemId')) is not int or row['itemId'] not in SUPPORTED_IDS):
            raise ValueError('history_invalid')
        try:
            number = _quantity(row.get('number'))
            _validate_action(row.get('command'), row.get('params'))
        except (ValueError, GameError):
            raise ValueError('history_invalid') from None
        if (not 1 <= number <= 10
                or (row['command'] == 'hero_recruit' and (row['itemId'] != 1001
                    or number != row['params']['recruitNumber']))
                or (row['command'] == 'item_openbox' and (row['itemId'] != row['params']['itemId']
                    or number != row['params']['number']))):
            raise ValueError('history_invalid')
        until = row.get('cooldownUntil', 0)
        if type(until) not in (int, float) or not math.isfinite(until) or until < 0:
            raise ValueError('history_invalid')
        seen.add(row['id'])
    return deepcopy(value)


def _public_entry(row):
    """Expose receipt facts only; never serialize an internal ledger row."""
    result = {key: row[key] for key in ('id', 'itemId', 'number', 'command', 'status',
              'requestedAt', 'observedAt', 'reason', 'errorCode', 'assetVerified',
              'evidenceSource', 'cooldownSeconds', 'cooldownSource', 'inventoryDelta',
              'inventoryKnownDelta', 'inventoryObservation') if key in row}
    receipt = row.get('receipt')
    if type(receipt) is dict:
        result['receipt'] = {key: receipt[key] for key in ('rowCount', 'digest') if key in receipt}
    for field, label in (('beforeInventory', 'inventoryBefore'), ('afterInventory', 'inventoryAfter')):
        inventory = row.get(field)
        if type(inventory) is dict:
            try:
                result[label] = str(_quantity(inventory.get('quantity')))
            except ValueError:
                pass
    return result


def mark_items_interrupted(store, account_id):
    """Startup recovery without credentials, decryption, requests, or replay."""
    history = store.setting('itemUseHistory:' + account_id)
    changed = set()
    history_changed = False
    if type(history) is dict and type(history.get('entries')) is list:
        history = deepcopy(history)
        for row in history['entries']:
            if type(row) is dict and row.get('status') == 'in_flight':
                row.update(status='interrupted', reason='service_restarted', observedAt=int(time.time()))
                history_changed = True
                if type(row.get('id')) is str:
                    changed.add(row['id'])
        if history_changed:
            store.set_setting('itemUseHistory:' + account_id, history)
    view = store.setting('itemUse:' + account_id)
    if type(view) is dict and view.get('status') == 'running':
        view = deepcopy(view)
        view.update(status='interrupted', observedAt=int(time.time()))
        if type(view.get('lastAction')) is dict:
            last = view['lastAction']
            if ((type(last.get('id')) is str and last['id'] in changed)
                    or last.get('status') == 'in_flight'):
                last.update(status='interrupted', reason='service_restarted')
            view['lastAction'] = _public_entry(last)
        store.set_setting('itemUse:' + account_id, view)


def _totals(history, job_id):
    rows = [row for row in history['entries'] if row['jobId'] == job_id]
    submitted, confirmed = {}, {}
    for row in rows:
        key, number = str(row['itemId']), _quantity(row['number'])
        submitted[key] = submitted.get(key, 0) + number
        if row['status'] == 'confirmed':
            confirmed[key] = confirmed.get(key, 0) + number
    return rows, submitted, confirmed


def _compact_history(history, job_id):
    # Preserve every unresolved request and every action in this job. Only
    # terminal records in older jobs can be compacted, never uncertainty.
    entries = history['entries']
    if len(entries) >= MAX_HISTORY_ENTRIES:
        retained = [row for row in entries
                    if row['status'] in HOLD_STATUSES or row['jobId'] == job_id]
        older = [row for row in entries
                 if row['status'] not in HOLD_STATUSES and row['jobId'] != job_id]
        history['entries'] = older[-1000:] + retained
    if len(history['entries']) >= MAX_HISTORY_ENTRIES:
        raise GameError('protocol')


def _plan(view, quantities, submitted):
    lookup = {row['itemId']: row for row in view['items']}
    blocked = []
    action = None
    for item_id, name in ITEMS:
        key = str(item_id)
        remaining = _quantity(quantities.get(key, '0')) - submitted.get(key, 0)
        if remaining <= 0:
            continue
        inventory = lookup[item_id]
        if not inventory['supported']:
            blocked.append({'itemId': item_id, 'reason': inventory['reason']})
            continue
        available = _quantity(inventory['quantity'])
        if not inventory['known'] or available < 1:
            blocked.append({'itemId': item_id,
                            'reason': 'materials_exhausted' if inventory['complete']
                            else inventory.get('inventoryReason') or 'inventory_incomplete'})
            continue
        if action is not None:
            continue
        maximum = min(available, remaining)
        number = 10 if item_id == 1001 and maximum >= 10 else 1 if item_id == 1001 else min(10, maximum)
        command = 'hero_recruit' if item_id == 1001 else 'item_openbox'
        params = ({'recruitNumber': number, 'recruitType': 1, 'byClub': False}
                  if item_id == 1001 else {'itemId': item_id, 'number': number})
        action = {'itemId': item_id, 'name': name, 'number': number,
                  'command': command, 'params': params}
    return action, blocked


async def run_items(runner, job_id, account_id, client, credentials, role_params, summary,
                    *, execute, options, initial_snapshot=None):
    """The runner must serialize this account, including other task types."""
    options = item_use_options(options, execute=execute)
    provider = runner.hub.provider(credentials)
    if provider not in PROVIDERS:
        raise GameError('unsupported')
    origin_digest = _origin_digest(credentials, provider, summary)
    history_invalid = False
    try:
        history = _load_history(runner.store, account_id, provider, summary, origin_digest)
    except ValueError:
        history_invalid = True
        history = {'entries': []}
    quantities = options.get('quantities', {})
    maximum = options.get('maxActions', DEFAULT_MAX_ACTIONS)
    view = None
    started_at=time.time()
    cached_snapshot = initial_snapshot
    if not hasattr(runner, '_item_cooldowns'):
        runner._item_cooldowns = {}

    def publish(status, blocked=None):
        if view is None:
            return
        rows, submitted, confirmed = _totals(history, job_id)
        value = dict(view, observedAt=int(time.time()), status=status,jobId=job_id,
                     startedAt=started_at,updatedAt=time.time(),
                     requestedQuantities=dict(quantities),
                     submittedQuantities={key: str(value) for key, value in submitted.items()},
                     confirmedQuantities={key: str(value) for key, value in confirmed.items()},
                     attemptedActions=len(rows),
                     completedActions=sum(row['status'] == 'confirmed' for row in rows),
                     maxActions=maximum,
                     lastAction=_public_entry(rows[-1]) if rows else None,
                     blocked=blocked or [])
        # No raw role body, credentials, or raw response is persisted here.
        runner.store.set_setting('itemUse:' + account_id, value)

    def save_history():
        runner.store.set_setting('itemUseHistory:' + account_id, history)

    def record(row, status, reason=None):
        row.update(status=status, observedAt=int(time.time()))
        if reason is not None:
            row['reason'] = reason
        save_history()

    while True:
        if cached_snapshot is not None:
            await _checkpoint(runner, job_id, account_id)
        if (cached_snapshot is None
                or cached_snapshot[2] != runner.control_versions.get(job_id, 0)):
            cached_snapshot = await _snapshot(runner, job_id, account_id, client,
                                               credentials, role_params, summary)
        body, actual, revision = cached_snapshot
        cached_snapshot = None
        view = item_use_view(body, provider=provider, server_time_ms=client.server_time_ms,
                             expected_role_id=summary['roleId'],
                             expected_server_id=summary['serverId'])
        held = [row for row in history['entries'] if row['status'] in HOLD_STATUSES]
        blocked = ([{'reason': 'history_invalid'}] if history_invalid else
                   [{'reason': 'previous_attempt_unresolved', 'requestId': row['id'],
                     'itemId': row['itemId'], 'number': row['number'], 'status': row['status']}
                    for row in held])
        if not execute or blocked:
            publish('uncertain' if blocked else 'read', blocked)
            runner.store.mark_account(account_id, 'verified', actual)
            runner.item(job_id, account_id, 'uncertain' if blocked else 'done', '批量道具',
                        '已有道具请求结果待核实，未发起新的使用请求' if blocked
                        else '背包已同步；未使用道具')
            return
        rows, submitted, _ = _totals(history, job_id)
        action, blocked = _plan(view, quantities, submitted)
        limited = len(rows) >= maximum and action is not None
        if action is None or limited:
            if limited:
                blocked.append({'reason': 'max_actions_reached'})
            status = 'partial' if blocked else 'done'
            publish(status, blocked)
            runner.store.mark_account(account_id, 'verified', actual)
            runner.item(job_id, account_id, status, '批量道具',
                        f'已复核 {sum(row["status"] == "confirmed" for row in rows)} 次；'
                        + ('部分材料或操作上限需处理' if blocked else '本次上限已完成'))
            return
        until = max((row.get('cooldownUntil', 0) for row in history['entries']
                     if row['command'] == action['command'] and row['status'] == 'confirmed'), default=0)
        # Windows wall-clock ticks are coarse. Use a monotonic deadline during
        # this process; the persisted wall deadline also survives restarts.
        deadline = max(runner._item_cooldowns.get((account_id, action['command']), 0),
                       time.monotonic() + max(0, until - time.time()))
        if time.monotonic() < deadline:
            publish('running', [{'itemId': action['itemId'], 'reason': 'cooldown'}])
            while time.monotonic() < deadline:
                await _checkpoint(runner, job_id, account_id)
                await asyncio.sleep(min(.3, max(0, deadline - time.monotonic())))
            continue
        await _checkpoint(runner, job_id, account_id)
        if revision != runner.control_versions.get(job_id, 0):
            continue
        before = next(row for row in view['items'] if row['itemId'] == action['itemId'])
        _compact_history(history, job_id)
        entry = {'id': uuid.uuid4().hex, 'jobId': job_id, 'itemId': action['itemId'],
                 'number': str(action['number']), 'command': action['command'],
                 'params': dict(action['params']), 'status': 'in_flight',
                 'requestedAt': int(time.time()), 'beforeInventory': deepcopy(before)}
        history['entries'].append(entry)
        # Commit the unresolved intent BEFORE any network dispatch.
        save_history()
        publish('running', blocked)
        runner.item(job_id, account_id, 'running', action['name'],
                    f'本批最多使用 {action["number"]} 个；等待回执与背包复核')
        try:
            response = await client.request(action['command'], action['params'])
        except WorkflowStopRequested:
            record(entry, 'interrupted', 'stopped_during_request')
            publish('interrupted')
            raise
        except asyncio.CancelledError:
            record(entry, 'interrupted', 'cancelled_during_request')
            publish('interrupted')
            raise
        except GameError as exc:
            if exc.kind == 'rejected':
                if exc.code is not None:
                    entry['errorCode'] = exc.code
                record(entry, 'rejected', 'game_rejected')
                publish('partial', [{'itemId': action['itemId'], 'reason': 'game_rejected'}])
                runner.item(job_id, account_id, 'partial', action['name'], '游戏拒绝请求，已停止本号；未自动重发')
                return
            record(entry, 'uncertain', 'request_result_unknown')
            publish('uncertain')
            raise GameError('uncertain') from None
        except Exception:
            record(entry, 'uncertain', 'request_result_unknown')
            publish('uncertain')
            raise GameError('uncertain') from None
        try:
            after_body, actual, after_revision = await _snapshot(runner, job_id, account_id, client,
                                                                credentials, role_params, summary)
        except WorkflowStopRequested:
            record(entry, 'interrupted', 'stopped_before_verification')
            publish('interrupted')
            raise
        except asyncio.CancelledError:
            record(entry, 'interrupted', 'cancelled_before_verification')
            publish('interrupted')
            raise
        except Exception:
            record(entry, 'uncertain', 'after_state_unavailable')
            publish('uncertain')
            raise GameError('uncertain') from None
        view = item_use_view(after_body, provider=provider, server_time_ms=client.server_time_ms,
                             expected_role_id=summary['roleId'],
                             expected_server_id=summary['serverId'])
        # This same-connection snapshot is also the next batch's starting
        # inventory. Pause/resume invalidates it through control_versions.
        cached_snapshot = (after_body, actual, after_revision)
        after = next(row for row in view['items'] if row['itemId'] == action['itemId'])
        entry['afterInventory'] = deepcopy(after)
        verified = verify_item_use(action, response, before, after)
        cooldown_field = 'cDTime' if action['command'] == 'hero_recruit' else 'openCDTime'
        cooldown = response.get(cooldown_field, 0) if type(response) is dict else None
        if type(cooldown) not in (int, float) or not math.isfinite(cooldown) or not 0 <= cooldown <= 3600:
            record(entry, 'uncertain', 'cooldown_invalid')
            publish('uncertain')
            raise GameError('uncertain')
        if not verified['confirmed']:
            record(entry, 'uncertain', verified['reason'])
            publish('uncertain')
            raise GameError('uncertain')
        entry.update(verified, cooldownSeconds=cooldown,
                     cooldownSource='response' if cooldown_field in response else 'audited_schema_default',
                     cooldownUntil=time.time() + cooldown)
        runner._item_cooldowns[account_id, action['command']] = time.monotonic() + cooldown
        record(entry, 'confirmed', verified['reason'])
        runner.store.mark_account(account_id, 'verified', actual)
        publish('running')
        rows, _, _ = _totals(history, job_id)
        if len(rows) == 1 or len(rows) % 10 == 0:
            runner.store.log(job_id, account_id,
                             action['name'] + f'：已复核 {len(rows)} 次；返还材料不增加本次使用上限')
