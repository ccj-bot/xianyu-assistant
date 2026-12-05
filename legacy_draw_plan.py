"""Pure, single-step Legacy draw planning. No I/O or state mutation.

Snapshots/materials must be fresh, bound reads. Progress contains only confirmed
receipts from this run; initial_uids is captured before its first write. The
executor owns persistence, refreshes, cancellation and receipt reconciliation.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass


MAX_INTEGER = 2 ** 53 - 1
MAX_DRAWS = 1_000_000


@dataclass(frozen=True, slots=True)
class LegacyDrawOptions:
    target_level: int = 10
    draw_count: int = 0
    stop_on_quality: int | None = 7
    max_preparation_draws: int = 0
    max_diamond_speedup: int = 0
    allow_exchange_exp: bool = False
    max_exchange_dust: int = 0
    allow_resolve_own_new_low_quality: bool = False
    max_resolve_quality: int = 4
    keep_only_rare: bool = False


@dataclass(frozen=True, slots=True)
class LegacyDrawProgress:
    provider: str
    role_id: str | int
    server_id: str | int
    schedule_id: int
    initial_uids: tuple[str, ...]
    created_uids: tuple[str, ...] = ()
    preparation_draws: int = 0
    target_draws: int = 0
    diamond_speedup_spent: int = 0
    exchange_dust_spent: int = 0
    best_quality: int = 0
    pending_upgrade_from_level: int | None = None
    receipt_unknown: bool = False


class _Invalid(ValueError):
    pass


def _uint(value, minimum=0, maximum=MAX_INTEGER):
    if type(value) is not int or not minimum <= value <= maximum:
        raise _Invalid('invalid_number')
    return value


def _mapping(value):
    if not isinstance(value, Mapping):
        raise _Invalid('missing_state')
    return value


def _identity(value):
    if type(value) is int:
        return str(_uint(value, 1))
    if (type(value) is str and 1 <= len(value) <= 16 and value.isascii()
            and value.isdecimal() and 0 < int(value) <= MAX_INTEGER):
        return str(int(value))
    raise _Invalid('identity_unknown')


def _uids(values):
    if (not isinstance(values, tuple) or len(values) > MAX_DRAWS
            or any(type(v) is not str or not 1 <= len(v) <= 128 for v in values)
            or len(set(values)) != len(values)):
        raise _Invalid('invalid_receipt_ledger')
    return set(values)


def _row(table, field, value):
    matches = [r for r in _mapping(table).values()
               if isinstance(r, Mapping) and type(r.get(field)) is int and r[field] == value]
    if len(matches) != 1:
        raise _Invalid('config_row_unknown')
    return matches[0]


def _result(status, phase, reason, **details):
    return {'status': status, 'phase': phase, 'reason': reason, **details}


def _action(phase, reason, command, params, costs=(), **details):
    return _result('action', phase, reason,
                   action={'command': command, 'params': params},
                   costs=list(costs), **details)


def _cost(resource, quantity, item_id=None):
    row = {'resource': resource, 'quantity': quantity}
    if item_id is not None:
        row['itemId'] = item_id
    return row


def _validate_options(options, progress):
    if not isinstance(options, LegacyDrawOptions) or not isinstance(progress, LegacyDrawProgress):
        raise _Invalid('invalid_options')
    _uint(options.target_level, 1, 10)
    _uint(options.draw_count, 0, MAX_DRAWS)
    _uint(options.max_preparation_draws, 0, MAX_DRAWS)
    _uint(options.max_resolve_quality, 1, 4)
    _uint(options.max_diamond_speedup)
    _uint(options.max_exchange_dust)
    if options.stop_on_quality is not None:
        _uint(options.stop_on_quality, 1, 7)
    for value in (options.keep_only_rare, options.allow_exchange_exp,
                  options.allow_resolve_own_new_low_quality, progress.receipt_unknown):
        if type(value) is not bool:
            raise _Invalid('invalid_options')
    for value in (progress.preparation_draws, progress.target_draws):
        _uint(value, 0, MAX_DRAWS)
    _uint(progress.diamond_speedup_spent)
    _uint(progress.exchange_dust_spent)
    _uint(progress.best_quality, 0, 7)
    if progress.pending_upgrade_from_level is not None:
        _uint(progress.pending_upgrade_from_level, 1, 9)


def _safe_cleanup(config, storage, used_uid, schedule, options, progress):
    """Only confirmed creations from this run; defaults protect uncertain rows."""
    if not options.keep_only_rare and not options.allow_resolve_own_new_low_quality:
        return None
    owned = set(storage) if options.keep_only_rare else _uids(progress.created_uids) - _uids(progress.initial_uids)
    eligible = []
    for uid in owned:
        row = storage.get(uid)
        if (not isinstance(row, Mapping) or row.get('uId') != uid
                or row.get('isLocked') is not False
                or (not options.keep_only_rare and row.get('max') is not False)
                or uid == used_uid or row.get('scheduleId') != schedule
                or row.get('fS') not in (None, False, 0)):
            continue
        legacy_id = _uint(row.get('legacyId'), 1)
        conf = _row(config.get('LegacyConf'), 'legacyId', legacy_id)
        color = _uint(conf.get('color'), 1, 7)
        if color <= (6 if options.keep_only_rare else options.max_resolve_quality):
            eligible.append((color, uid))
    if not eligible:
        return None
    # Rare-only authorization allows one bounded cleanup for five ten-draws.
    uids = [uid for _, uid in sorted(eligible)[:50 if options.keep_only_rare else 10]]
    return _action('cleanup', 'resolve_non_rare' if options.keep_only_rare else 'resolve_confirmed_own_new_low_quality',
                   'legacy_resolve', {'uIds': uids}, protectedInitialCount=len(progress.initial_uids))


def plan_legacy_draw(config, snapshot, materials, *, options, progress):
    """Return action/wait/stopped/complete, never execute it.

    snapshot: provider, roleId, serverId, serverTimeMs, moduleUnlocked,
      seasonActive, activeScheduleId, exchangeExpUnlocked (True/False/None),
      roleLegacy (native fields, including legacyStorage and usedUId).
    materials: same provider/roleId/serverId, diamond, items {itemId: quantity}.

    Preparation has its own draw budget. It reserves the material cost of all
    remaining requested target draws, so raising the furnace cannot spend that
    reserve. Costs are quotes; the executor must reconcile actual receipts.
    """
    try:
        _validate_options(options, progress)
        return _plan(_mapping(config), _mapping(snapshot), _mapping(materials), options, progress)
    except _Invalid as exc:
        return _result('stopped', 'validation', str(exc))


def _plan(config, snapshot, materials, options, progress):
    if snapshot.get('provider') != 'dream' or progress.provider != 'dream':
        raise _Invalid('provider_mismatch')
    if materials.get('provider') != snapshot['provider']:
        raise _Invalid('provider_mismatch')
    for key, expected in (('roleId', progress.role_id), ('serverId', progress.server_id)):
        if _identity(snapshot.get(key)) != _identity(expected) or _identity(materials.get(key)) != _identity(expected):
            raise _Invalid('identity_mismatch')
    initial, created = _uids(progress.initial_uids), _uids(progress.created_uids)
    if initial & created:
        raise _Invalid('invalid_receipt_ledger')
    if progress.receipt_unknown:
        return _result('stopped', 'receipt', 'previous_receipt_unknown')
    if snapshot.get('moduleUnlocked') is not True:
        return _result('stopped', 'unlock', 'module_not_confirmed_unlocked')
    if snapshot.get('seasonActive') is not True:
        return _result('stopped', 'season', 'season_not_confirmed_active')
    legacy = _mapping(snapshot.get('roleLegacy'))
    for key in ('roleId', 'serverId'):
        if key in legacy and _identity(legacy[key]) != _identity(snapshot[key]):
            raise _Invalid('identity_mismatch')
    schedule = _uint(progress.schedule_id, 1)
    if (_uint(legacy.get('scheduleId'), 1) != schedule
            or _uint(snapshot.get('activeScheduleId'), 1) != schedule):
        raise _Invalid('season_mismatch')
    now = _uint(snapshot.get('serverTimeMs'), 10 ** 11)
    level = _uint(legacy.get('createLevelId'), 1, 10)
    exp = _uint(legacy.get('exp'))
    end = _uint(legacy.get('createLevelEndTime'))
    if 0 < end < 10 ** 11:
        raise _Invalid('clock_unit_unknown')
    storage = _mapping(legacy.get('legacyStorage'))
    used_uid = legacy.get('usedUId')
    if type(used_uid) is not str or len(storage) > 10_000:
        raise _Invalid('inventory_unknown')
    if progress.target_draws and level < options.target_level:
        raise _Invalid('state_regressed')
    # Explicit rare-only policy applies to the current bag, including previous
    # runs, and settles the final batch before stopping on a rare or budget.
    if options.keep_only_rare:
        cleanup = _safe_cleanup(config, storage, used_uid, schedule, options, progress)
        if cleanup:
            constants=_mapping(config.get('LegacyConstant'));consume=_mapping(constants.get('createLegacyConsume'))
            cap=_uint(constants.get('bagExtra' if level>=_uint(constants.get('bagMaxLevelNeed'),1) else 'bagMax'),1,10000)
            stock=_mapping(materials.get('items'));item_id=_uint(consume.get('itemId'),1)
            balances=[_uint(v) for k,v in stock.items() if _identity(k)==str(item_id)]
            if len(balances)!=1:raise _Invalid('material_balance_unknown')
            final=(progress.target_draws>=options.draw_count or
                   options.stop_on_quality is not None and progress.best_quality>=options.stop_on_quality)
            uids=cleanup['action']['params']['uIds']
            if (level<options.target_level or final or len(uids)>=50 or cap-len(storage)<10 or
                    balances[0]<_uint(consume.get('value'),1)*10 or set(uids)&_uids(progress.initial_uids)):
                return cleanup
    if level >= options.target_level:
        if options.stop_on_quality is not None and progress.best_quality >= options.stop_on_quality:
            return _result('complete', 'draw', 'target_quality_observed')
        if progress.target_draws >= options.draw_count:
            return _result('complete', 'draw', 'target_draw_budget_completed')
    current = _row(config.get('LegacyCreateLevelConf'), 'levelId', level)
    target = _row(config.get('LegacyCreateLevelConf'), 'levelId', options.target_level)
    if options.stop_on_quality is not None and options.draw_count:
        colors, weights = target.get('createLegacyColor'), target.get('createLegacyWeight')
        if (not isinstance(colors, list) or not isinstance(weights, list)
                or len(colors) != len(weights)
                or not any(c == options.stop_on_quality and _uint(w) > 0 for c, w in zip(colors, weights))):
            raise _Invalid('target_quality_unavailable')
    constants = _mapping(config.get('LegacyConstant'))
    pending = progress.pending_upgrade_from_level
    if pending is not None and level < pending:
        raise _Invalid('state_regressed')
    if end > now:
        rate = _uint(constants.get('speedUpConsume'))
        quote = _uint(((end - now + 59_999) // 60_000) * rate)
        budget = options.max_diamond_speedup - progress.diamond_speedup_spent
        diamond = _uint(materials.get('diamond'))
        if quote > 0 and quote <= budget and quote <= diamond:
            return _action('upgrade', 'bounded_speedup', 'legacy_speedcreatelevel',
                           {'diamond': quote}, [_cost('diamond', quote)], remainingMs=end - now)
        return _result('wait', 'upgrade', 'upgrade_in_progress', remainingMs=end - now,
                       speedupDiamond=quote, remainingDiamondBudget=max(0, budget))
    if pending is not None and level == pending:
        return _action('upgrade', 'confirm_finished_upgrade', 'legacy_getinfo', {})
    if level < options.target_level:
        required = _uint(current.get('levelUpConsume'), 1)
        if exp >= required:
            return _action('upgrade', 'experience_threshold_reached', 'legacy_upgradecreatelevel',
                           {}, requiredExperience=required, currentExperience=exp)

    consume = _mapping(constants.get('createLegacyConsume'))
    if consume.get('type') != 3:
        raise _Invalid('material_config_unknown')
    item_id, each = _uint(consume.get('itemId'), 1), _uint(consume.get('value'), 1)
    items = _mapping(materials.get('items'))
    # Inventory must explicitly include the balance, even when it is zero.
    keys = [key for key in items if _identity(key) == str(item_id)]
    if len(keys) != 1:
        raise _Invalid('material_balance_unknown')
    balance = _uint(items[keys[0]])
    remaining_target = max(0, options.draw_count - progress.target_draws)
    preparation = level < options.target_level
    reserve = _uint((min(10, remaining_target) if options.keep_only_rare else remaining_target) * each) if preparation else 0
    available = max(0, balance - reserve)
    phase = 'preparation' if preparation else 'draw'

    if preparation and options.allow_exchange_exp and snapshot.get('exchangeExpUnlocked') is True:
        rate = constants.get('exchangeExpRate')
        if not isinstance(rate, list) or len(rate) != 2:
            raise _Invalid('exchange_config_unknown')
        dust_group, exp_group = _uint(rate[0], 1), _uint(rate[1], 1)
        needed = ((required - exp + exp_group - 1) // exp_group) * dust_group
        budget = max(0, options.max_exchange_dust - progress.exchange_dust_spent)
        amount = min(needed, available // dust_group * dust_group, budget // dust_group * dust_group)
        if amount:
            return _action('preparation', 'qualified_bounded_experience_exchange', 'legacy_exchangeexp',
                           {'itemCnt': amount}, [_cost('item', amount, item_id)],
                           quotedExperience=amount // dust_group * exp_group, reservedDust=reserve)

    remaining = (options.max_preparation_draws - progress.preparation_draws
                 if preparation else remaining_target)
    if remaining <= 0:
        return _result('stopped', phase, 'preparation_draw_budget_exhausted')
    if preparation:
        each_exp = _uint(constants.get('createLegacyExp'), 1)
        remaining = min(remaining, (required - exp + each_exp - 1) // each_exp)
    if available < each:
        reason = 'preparation_material_reserve' if preparation and balance >= each else 'insufficient_dust'
        return _result('stopped', phase, reason, reservedDust=reserve, availableDust=available)
    cap_level = _uint(constants.get('bagMaxLevelNeed'), 1)
    cap = _uint(constants.get('bagExtra' if level >= cap_level else 'bagMax'), 1, 10_000)
    free = cap - len(storage)
    if free <= 0:
        cleanup = _safe_cleanup(config, storage, used_uid, schedule, options, progress)
        return cleanup or _result('stopped', phase, 'bag_full_no_safe_cleanup')
    count = min(remaining, available // each, free)
    batch = 10 if count >= 10 else 1
    return _action(phase, 'draw_for_experience' if preparation else 'draw_at_actual_target_level',
                   'legacy_create', {'num': batch}, [_cost('item', each * batch, item_id)],
                   reservedDust=reserve, actualLevel=level,
                   stopQualityAfterBatch=options.stop_on_quality)
