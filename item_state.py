"""Pure, bounded inventory summaries. Never expose ext, role bodies or secrets.

Only decoded full-role fields whose schemas were inspected independently for
CS/WS/Dream are read. Missing maps and quantities remain unknown, never zero.
Names and types require a separate provider-specific display catalogue.
"""
from collections.abc import Mapping

PROVIDERS = frozenset({'cs', 'wushuang', 'dream', 'dianfeng'})
MAX_INT = 2 ** 53 - 1
MAX_COUNT = 2 ** 256 - 1
MAX_ROWS = 5000
MAX_ISSUES = 1000


def _uint(value, *, positive=False):
    return value if type(value) is int and (1 if positive else 0) <= value <= MAX_INT else None


def _count(value, *, positive=False):
    # Private-server stocks can exceed JavaScript's safe integer range.
    # Preserve Python integers here; the HTTP boundary must stringify them
    # before a JavaScript consumer can lose precision.
    return value if type(value) is int and (1 if positive else 0) <= value <= MAX_COUNT else None


def _key(value, *, zero=False):
    if type(value) is int:
        return _uint(value, positive=not zero)
    if (isinstance(value, str) and len(value) <= 16 and value.isascii()
            and value.isdigit() and str(int(value)) == value):
        return _uint(int(value), positive=not zero)
    return None


def inspect_items(role_body, *, provider):
    """Return JSON-safe item/expiry/pack rows without inventing absent data.

    Map keys supply an ID only if canonical and not contradictory with an
    explicitly returned row ID. Unknown or malformed quantities become null.
    No config, filesystem, clock or network dependency is consulted.
    """
    if not isinstance(provider, str) or provider not in PROVIDERS:
        raise ValueError('unsupported_provider')
    result = {'provider': provider, 'roleId': None, 'readOnly': True,
              'status': 'unavailable', 'items': [], 'expiringItems': [], 'pack': [],
              'sources': {}, 'issues': []}

    def issue(source, reason, index=None):
        if len(result['issues']) < MAX_ISSUES:
            value = {'source': source, 'reason': reason}
            if index is not None:
                value['entryIndex'] = index
            result['issues'].append(value)

    role = role_body.get('role', role_body) if isinstance(role_body, Mapping) else None
    if not isinstance(role, Mapping):
        role = {}
        issue('role', 'role_missing_or_invalid')
    identity = _key(role.get('roleId'))
    if identity is not None:
        result['roleId'] = str(identity)
    else:
        issue('role', 'role_identity_unverified')

    def source_map(name):
        if name not in role:
            result['sources'][name] = {'state': 'missing', 'entryCount': None}
            issue(name, 'source_missing')
            return None
        raw = role[name]
        if not isinstance(raw, Mapping):
            result['sources'][name] = {'state': 'invalid', 'entryCount': None}
            issue(name, 'source_invalid')
            return None
        state = 'truncated' if len(raw) > MAX_ROWS else 'ok'
        result['sources'][name] = {'state': state, 'entryCount': len(raw)}
        if state == 'truncated':
            issue(name, 'source_truncated')
        return raw

    def quantity(row, source, index):
        if 'quantity' not in row:
            issue(source, 'quantity_missing', index)
            return None, 'missing'
        value = _count(row['quantity'])
        if value is None:
            issue(source, 'quantity_invalid', index)
            return None, 'invalid'
        return value, 'known'

    def entries(raw, source, *, zero=False):
        # Integer and string versions of one map key are ambiguous; neither is
        # silently selected or summed. Invalid raw keys are never echoed.
        ids = [_key(k, zero=zero) for k in raw]
        counts = {}
        for number in ids:
            if number is not None:
                counts[number] = counts.get(number, 0) + 1
        for index, ((_, row), number) in enumerate(zip(raw.items(), ids)):
            if index >= MAX_ROWS:
                break
            if number is None or counts[number] != 1:
                issue(source, 'entry_key_invalid_or_ambiguous', index)
                continue
            yield index, number, row

    for source, output in [('items', 'items'), ('expireItems', 'expiringItems')]:
        raw = source_map(source)
        if raw is None:
            continue
        for index, number, row in entries(raw, source):
            if not isinstance(row, Mapping):
                issue(source, 'entry_invalid', index)
                continue
            quantity_value, quantity_state = quantity(row, source, index)
            item_id = _key(row.get('itemId')) if 'itemId' in row else (number if source == 'items' else None)
            partial = quantity_state != 'known'
            if item_id is None or (source == 'items' and item_id != number):
                item_id = None
                partial = True
                issue(source, 'item_identity_unverified', index)
            entry = {'source': source, 'itemId': item_id, 'quantity': quantity_value,
                     'quantityState': quantity_state, 'status': 'partial' if partial else 'ok'}
            if source == 'expireItems':
                instance_id = _key(row['id']) if 'id' in row else number
                if instance_id != number:
                    instance_id = None
                    entry['status'] = 'partial'
                    issue(source, 'instance_identity_unverified', index)
                expiry = _uint(row.get('expire'))
                if expiry is None:
                    entry['status'] = 'partial'
                    issue(source, 'expiry_unverified', index)
                entry.update(instanceId=instance_id, expireAt=expiry)
            result[output].append(entry)

    raw = source_map('pack')
    if raw is not None:
        result['sources']['pack']['kind'] = 'draw_history'
        for index, pack_id, resources in entries(raw, 'pack', zero=True):
            if len(result['pack']) >= MAX_ROWS:
                result['sources']['pack']['state'] = 'truncated'
                issue('pack', 'source_truncated')
                break
            if not isinstance(resources, Mapping):
                issue('pack', 'resource_map_invalid', index)
                continue
            if len(resources) > MAX_ROWS:
                result['sources']['pack']['state'] = 'truncated'
                issue('pack', 'source_truncated')
            for item_index, entry_id, count in entries(resources, 'pack', zero=True):
                if len(result['pack']) >= MAX_ROWS:
                    result['sources']['pack']['state'] = 'truncated'
                    issue('pack', 'source_truncated')
                    break
                value = _count(count)
                if value is None:
                    issue('pack', 'counter_invalid', item_index)
                result['pack'].append({'source': 'pack', 'packId': pack_id,
                    'entryId': entry_id, 'count': value,
                    'countState': 'known' if value is not None else 'invalid',
                    'status': 'ok' if value is not None else 'partial'})
    known_source = any(v['state'] in ('ok', 'truncated') for v in result['sources'].values())
    result['status'] = ('partial' if result['issues'] else 'ok') if known_source else 'unavailable'
    return result


def plan_item_use(role_body, *, provider, item_id, quantity=1):
    """Read-only blocked preview until a particular use route is verified.

    Inventory possession alone cannot identify boxes, choices, synthesis,
    exchanges or activity consumption. No generic item_use action is emitted.
    """
    summary = inspect_items(role_body, provider=provider)
    identity = _uint(item_id, positive=True)
    requested = _count(quantity, positive=True)
    result = {'provider': provider, 'readOnly': True, 'previewOnly': True,
              'executable': False, 'itemId': identity, 'quantity': requested,
              'availableQuantity': None, 'actions': [], 'blocked': []}
    if identity is None or requested is None:
        result['blocked'].append('request_invalid')
        return result
    matches = [row for row in summary['items'] if row['itemId'] == identity]
    if not matches:
        result['blocked'].append('item_not_observed')
    elif len(matches) != 1 or matches[0]['quantityState'] != 'known':
        result['blocked'].append('quantity_unverified')
    else:
        result['availableQuantity'] = matches[0]['quantity']
        if requested > matches[0]['quantity']:
            result['blocked'].append('quantity_insufficient')
    result['blocked'].append('configuration_and_use_route_unverified')
    return result
