"""Bounded observations from complete native role snapshots; no pet actions.

CS, WS and current Dream declarations were inspected separately. Pets are
keyed by slot, with equipped slot -1; the key is never a pet instance ID.
Names, quality and display-unit conversions require current provider config.
"""
from __future__ import annotations

from collections.abc import Mapping
from itertools import islice
import math


PROVIDERS = frozenset({'cs', 'wushuang', 'dream', 'dianfeng'})
MAX_PETS = 256
MAX_QUENCHES = 32
MAX_ATTRIBUTES = 16
MAX_ISSUES = 512
MAX_SAFE_INTEGER = 2 ** 53 - 1


def _identifier(value):
    if type(value) is int:
        return str(value) if 0 < value < 2 ** 64 else None
    if (type(value) is str and 1 <= len(value) <= 20 and value.isascii()
            and value.isdecimal() and str(int(value)) == value
            and 0 < int(value) < 2 ** 64):
        return value
    return None


def _uid(value):
    if (type(value) is str and 1 <= len(value) <= 128 and value.isascii()
            and all(char.isalnum() or char in '-_:.' for char in value)):
        return value
    return None


def _index(value, *, equipped=False):
    minimum = -1 if equipped else 0
    if type(value) is int:
        return value if minimum <= value <= 2 ** 31 - 1 else None
    if type(value) is str and 1 <= len(value) <= 11:
        if value == '-1' and equipped:
            return -1
        if value.isascii() and value.isdecimal() and str(int(value)) == value:
            number = int(value)
            return number if number <= 2 ** 31 - 1 else None
    return None


def _number(value):
    if type(value) is int and abs(value) < 2 ** 64:
        return str(value) if abs(value) > MAX_SAFE_INTEGER else value
    if type(value) is float and math.isfinite(value) and abs(value) <= MAX_SAFE_INTEGER:
        return value
    return None


def inspect_pets(body, *, provider):
    """Project allowlisted fields; missing maps differ from known empty maps.

    ``quenches`` is the snapshot's current quench map. ``attrNum`` and
    ``newAttrNum`` retain their native names and units; no temporary field or
    alternative quench plan is promoted to an effective attribute.
    """
    if type(provider) is not str or provider not in PROVIDERS:
        raise ValueError('provider_unsupported')
    result = {
        'provider': provider, 'readOnly': True, 'roleId': None, 'status': 'unknown',
        'pets': None, 'currentPetUId': None, 'slotState': 'unknown',
        'issues': [],
        'limits': {'maxPets': MAX_PETS, 'maxQuenches': MAX_QUENCHES,
                   'maxAttributes': MAX_ATTRIBUTES, 'truncated': False},
        'qualityReason': 'current_provider_config_required',
        'evidence': {'source': 'independently_inspected_native_declarations',
                     'liveVerified': False, 'executionSupported': False},
    }

    def issue(path, reason):
        if len(result['issues']) < MAX_ISSUES:
            result['issues'].append({'path': path, 'reason': reason})
        else:
            result['limits']['truncated'] = True

    def field(parent, key, path, parser):
        value = parser(parent.get(key))
        if value is None:
            issue(path + '.' + key, 'missing' if key not in parent else 'invalid')
        return value

    def uint(value):
        return value if type(value) is int and 0 <= value <= MAX_SAFE_INTEGER else None

    def boolean(value):
        return value if type(value) is bool else None

    def bounded_map(raw, path, limit, *, equipped=False):
        if not isinstance(raw, Mapping):
            issue(path, 'missing' if raw is None else 'invalid')
            return None
        if len(raw) > limit:
            result['limits']['truncated'] = True
            issue(path, 'limit_exceeded')
        entries = list(islice(raw.items(), limit))
        indices = [_index(key, equipped=equipped) for key, _ in entries]
        duplicated = {key for key in indices if key is not None and indices.count(key) > 1}
        rows = []
        for position, ((_, value), key) in enumerate(zip(entries, indices)):
            if key is None or key in duplicated:
                issue(path + '[' + str(position) + ']', 'invalid_or_duplicate_key')
            elif not isinstance(value, Mapping):
                issue(path + '[' + str(position) + ']', 'invalid_row')
            else:
                rows.append((key, value))
        return sorted(rows, key=lambda row: row[0])

    def quenches(raw, path):
        rows = bounded_map(raw, path, MAX_QUENCHES)
        if rows is None:
            return None
        result_rows = []
        for slot, row in rows:
            item_path = path + '[' + str(slot) + ']'
            attributes = row.get('attrs')
            attrs = None
            if type(attributes) is not list:
                issue(item_path + '.attrs', 'missing' if 'attrs' not in row else 'invalid')
            else:
                attrs = []
                if len(attributes) > MAX_ATTRIBUTES:
                    result['limits']['truncated'] = True
                    issue(item_path + '.attrs', 'limit_exceeded')
                for index, attr in enumerate(attributes[:MAX_ATTRIBUTES]):
                    attr_path = item_path + '.attrs[' + str(index) + ']'
                    if not isinstance(attr, Mapping):
                        issue(attr_path, 'invalid_row')
                        continue
                    attrs.append({
                        'attrId': field(attr, 'attrId', attr_path, _identifier),
                        'attrNum': field(attr, 'attrNum', attr_path, _number),
                        'newAttrNum': field(attr, 'newAttrNum', attr_path, _number),
                    })
            result_rows.append({
                'slot': str(slot), 'hp': field(row, 'hp', item_path, _number),
                'color': field(row, 'color', item_path, uint),
                'locked': field(row, 'locked', item_path, boolean), 'attrs': attrs,
            })
        return result_rows

    role = body.get('role', body) if isinstance(body, Mapping) else None
    if not isinstance(role, Mapping):
        issue('role', 'invalid')
        return result
    result['roleId'] = field(role, 'roleId', 'role', _identifier)
    if result['roleId'] is None:
        return result
    data = role.get('petData')
    if not isinstance(data, Mapping):
        issue('role.petData', 'missing' if 'petData' not in role else 'invalid')
        return result
    rows = bounded_map(data.get('pets'), 'role.petData.pets', MAX_PETS, equipped=True)
    if rows is None:
        return result
    result['pets'] = []
    for slot, row in rows:
        path = 'role.petData.pets[' + str(slot) + ']'
        if slot == -1 and row.get('uId') == '' and type(row.get('petId')) is int and row['petId'] == 0:
            result['slotState'] = 'none'
            continue
        item = {
            'slot': str(slot), 'uId': field(row, 'uId', path, _uid),
            'petId': field(row, 'petId', path, _identifier),
            'level': field(row, 'level', path, uint),
            'starId': field(row, 'starId', path, uint),
            'quality': None, 'isLocked': field(row, 'isLocked', path, boolean),
            'quenchId': field(row, 'quenchId', path, uint),
            'quenches': quenches(row.get('quenches'), path + '.quenches'),
        }
        result['pets'].append(item)
        if slot == -1:
            result['currentPetUId'] = item['uId']
            result['slotState'] = 'known' if item['uId'] is not None else 'unknown'
    if not result['issues'] and not any(slot == -1 for slot, _ in rows):
        result['slotState'] = 'none'
    result['status'] = 'partial' if result['issues'] else 'known'
    return result
