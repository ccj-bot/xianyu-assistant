"""Pure projections and receipt checks for native Legacy cultivation.

produceItemCnt is cumulative production-level progress, never claimable stock.
No cached prices, minimum durations, or season calendars are inferred here.
"""
from __future__ import annotations

from collections import Counter


PROVIDERS = frozenset({'cs', 'wushuang', 'dream'})
MAX_NUMBER = 2 ** 256 - 1
MAX_ROWS = 10000


class CultivationDataError(ValueError):
    def __init__(self, kind):
        self.kind = kind
        super().__init__(kind)


def uint(value, *, optional=False):
    if value is None and optional:
        return None
    if type(value) is not int or not 0 <= value <= MAX_NUMBER:
        raise CultivationDataError('cultivation_shape')
    return value


def _identity(node, role_id, server_id):
    if type(node) is not dict:
        raise CultivationDataError('cultivation_shape')
    for key, expected in (('roleId', role_id), ('serverId', server_id)):
        if key in node:
            value = node[key]
            if (type(value) not in (str, int) or not str(value).isascii()
                    or not str(value).isdigit() or expected is None
                    or str(int(value)) != str(int(expected))):
                raise CultivationDataError('role_shape')


def legacy_snapshot(body, *, provider, role_id, server_id, server_time_ms=None):
    """Read only explicit server fields, retaining missing values as unknown."""
    if provider not in PROVIDERS:
        raise CultivationDataError('unsupported')
    _identity(body, role_id, server_id)
    legacy = body.get('roleLegacy')
    _identity(legacy, role_id, server_id)
    if 'role' in body:
        _identity(body['role'], role_id, server_id)
    fields = ('scheduleId', 'exp', 'createLevelId', 'createLevelEndTime',
              'produceLevelId', 'produceItemCnt', 'hangUpBeginTime')
    result = {key: uint(legacy.get(key), optional=True) for key in fields}
    schedule, begin = result['scheduleId'], result['hangUpBeginTime']
    established = schedule is not None and schedule > 0
    active = begin is not None and begin > 0
    clock = uint(server_time_ms, optional=True)
    if clock is not None and clock < 10 ** 11:
        raise CultivationDataError('cultivation_clock')
    if active and clock is not None and begin > clock:
        raise CultivationDataError('cultivation_clock')
    result.update({
        'status': 'known' if established else 'unknown',
        'unlockEvidence': 'server_role_legacy' if established else None,
        'seasonSource': 'legacy_getinfo.roleLegacy.scheduleId' if established else None,
        'activeHangUp': active if begin is not None else None,
        'elapsedMs': clock - begin if active and clock is not None else None,
        'claimable': None,
        'claimableSource': 'server_check',
        'minimumCollectSeconds': None,
        'maximumProduceSeconds': None,
        'durationSource': None,
        'productionProgress': result.pop('produceItemCnt'),
    })
    # Positive fresh season and running production establish that a user may
    # submit this bounded claim. The server still owns minimum-time/season rules.
    result['canSubmitClaim'] = established and active
    result['missingFields'] = [key for key in fields if legacy.get(key) is None]
    return result


def inventory(body):
    """Private transient inventory for exact post-claim reconciliation."""
    role = body.get('role', body) if type(body) is dict else None
    items = role.get('items') if type(role) is dict else None
    if type(items) is not dict or len(items) > MAX_ROWS:
        raise CultivationDataError('cultivation_inventory')
    result = {}
    for key, row in items.items():
        if (type(key) not in (int, str) or not str(key).isascii() or not str(key).isdigit()
                or not 0 < int(key) <= 2 ** 53 - 1 or type(row) is not dict):
            raise CultivationDataError('cultivation_inventory')
        item_id = int(key)
        if item_id in result or ('itemId' in row and uint(row['itemId']) != item_id):
            raise CultivationDataError('cultivation_inventory')
        result[item_id] = uint(row.get('quantity'))
    return result


def claim_rewards(body):
    """Claims of fragments must include actual positive item rewards."""
    rows = body.get('reward') if type(body) is dict else None
    if type(rows) is not list or not 0 < len(rows) <= 100:
        raise CultivationDataError('cultivation_receipt')
    totals = Counter()
    for row in rows:
        if type(row) is not dict or type(row.get('type')) is not int or row['type'] != 3:
            raise CultivationDataError('cultivation_receipt')
        item_id, quantity = uint(row.get('itemId')), uint(row.get('value'))
        if not 0 < item_id <= 2 ** 53 - 1 or quantity <= 0:
            raise CultivationDataError('cultivation_receipt')
        totals[item_id] += quantity
        uint(totals[item_id])
    return [{'itemId': item_id, 'quantity': quantity} for item_id, quantity in sorted(totals.items())]


def reconcile_claim(before, receipt, after, before_items, after_items):
    """Confirm reward credit and consumption of this exact production interval."""
    if (before['scheduleId'] != after['scheduleId']
            or (receipt.get('scheduleId') is not None
                and before['scheduleId'] != receipt['scheduleId'])):
        raise CultivationDataError('cultivation_season_changed')
    old_begin = before['hangUpBeginTime']
    for current in (receipt, after):
        begin = current.get('hangUpBeginTime')
        if (begin is None and current is after) or (begin is not None and (
                begin == old_begin or (begin != 0 and begin < old_begin))):
            raise CultivationDataError('cultivation_unconfirmed')
        progress = current.get('productionProgress')
        old_level, new_level = before.get('produceLevelId'), current.get('produceLevelId')
        if old_level is not None and new_level is not None and new_level < old_level:
            raise CultivationDataError('cultivation_unconfirmed')
        leveled_up = old_level is not None and new_level is not None and new_level > old_level
        # Production-level advancement may reset its own progress counter. It
        # never resets the independently verified material inventory credit.
        if (before['productionProgress'] is not None
                and ((progress is None and current is after)
                     or (progress is not None and progress < before['productionProgress']
                         and not leveled_up))):
            raise CultivationDataError('cultivation_unconfirmed')
    rewards = receipt.get('rewards')
    if not rewards:
        raise CultivationDataError('cultivation_receipt')
    for row in rewards:
        item_id, value = row['itemId'], row['quantity']
        # Missing entries in complete role.items mean an unowned item, not an
        # absent inventory snapshot. No server-specific material ID is assumed.
        if after_items.get(item_id, 0) - before_items.get(item_id, 0) != value:
            raise CultivationDataError('cultivation_inventory_mismatch')
    return rewards


def public_numbers(value):
    if type(value) is int and value > 2 ** 53 - 1:
        return str(value)
    if type(value) is dict:
        return {key: public_numbers(item) for key, item in value.items()}
    if type(value) is list:
        return [public_numbers(item) for item in value]
    return value
