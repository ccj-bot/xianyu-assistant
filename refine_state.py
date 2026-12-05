"""Allowlisted, bounded equipment-refining inspection; no transport or writes.

Only a complete role_getroleinfo response is suitable input. Missing fields
remain unknown instead of receiving generated-client defaults. quenches2 is
the reverse refining face, never a pending replacement roll. Config-dependent
costs, display-stat conversion and overwrite eligibility are not inferred.
"""
from __future__ import annotations

from collections.abc import Mapping
from itertools import islice
import math


PROVIDERS = frozenset({'cs', 'wushuang', 'dream', 'dianfeng'})
PART_NAMES = {1: '武器', 2: '铠甲', 3: '头盔', 4: '坐骑'}
COLOR_NAMES = {0: '空', 1: '白', 2: '绿', 3: '蓝', 4: '紫', 5: '橙', 6: '红'}
MAX_HEROES = 256
MAX_EQUIPMENT = MAX_HEROES * len(PART_NAMES)
MAX_SLOTS = 5
MAX_ISSUES = 2048
MAX_NUMBER = 2 ** 53 - 1
_MISSING = object()


def _integer(value, minimum=0, maximum=MAX_NUMBER):
    return type(value) is int and minimum <= value <= maximum


def _key(value):
    if _integer(value, minimum=1):
        return value
    if (isinstance(value, str) and 0 < len(value) <= 16
            and value.isascii() and value.isdecimal()):
        number = int(value)
        if 0 < number <= MAX_NUMBER:
            return number
    return None


def inspect_refining(role_body, *, provider):
    """Return JSON-safe state only, without copying a role or secret fields.

    Rows correspond to role.heroes[heroId].equipment[part]. Counts with an
    unknown map or lock state are null, rather than a false empty/zero value.
    The caller binds provider/account identity and supplies a fresh full role;
    this pure parser cannot establish freshness or live protocol compatibility.
    """
    valid_provider = isinstance(provider, str) and provider in PROVIDERS
    result = {'provider': provider if valid_provider else None,
        'readOnly': True, 'status': 'unknown', 'roleId': None, 'rows': [],
        'counts': {'heroes': None, 'equipment': 0, 'slots': None, 'locked': None},
        'unknown': [],
        'limits': {'maxHeroes': MAX_HEROES, 'maxEquipment': MAX_EQUIPMENT,
                   'maxSlotsPerFace': MAX_SLOTS, 'truncated': False},
        'costs': {'status': 'unknown', 'reason': 'current_provider_config_required',
                  'baseItemId': None, 'baseItemNum': None,
                  'lockItemId': None, 'lockItemNumPerLockedSlot': None,
                  'freeUses': None, 'canAfford': None,
                  'configKeys': ['ConstantConf.quenchCostId', 'ConstantConf.quenchCostNum',
                      'ConstantConf.quenchLockCostId', 'ConstantConf.quenchLockCostNum',
                      'ConstantConf.QuenchPunchCostDiamond', 'QuenchConf.unlockTimes']},
        'evidence': {'schema': 'current_static_declarations', 'liveVerified': False,
                     'executionSupported': False,
                     'gameplayLogic': 'historical_only' if provider == 'dream' else 'current_static'}}

    def issue(path, reason):
        if len(result['unknown']) < MAX_ISSUES:
            result['unknown'].append({'path': path, 'reason': reason})
        else:
            result['limits']['truncated'] = True

    def numeric_map(value, path, maximum, allowed=None):
        if not isinstance(value, Mapping):
            issue(path, 'field_missing' if value is _MISSING else 'field_invalid')
            return None, False
        complete = len(value) <= maximum
        if not complete:
            result['limits']['truncated'] = True
            issue(path, 'limit_exceeded')
        entries, duplicates = {}, set()
        for key, item in islice(value.items(), maximum):
            number = _key(key)
            if number is None or (allowed is not None and number not in allowed):
                complete = False
                issue(path + '[?]', 'key_invalid')
                continue
            if number in entries or number in duplicates:
                complete = False
                entries.pop(number, None)
                duplicates.add(number)
                issue(path + '[' + str(number) + ']', 'duplicate_key')
                continue
            entries[number] = item
        return sorted(entries.items()), complete

    if not valid_provider:
        issue('provider', 'provider_unsupported')
        return result
    if not isinstance(role_body, Mapping):
        issue('role', 'field_missing' if role_body is None else 'field_invalid')
        return result
    role = role_body.get('role', role_body)
    if not isinstance(role, Mapping):
        issue('role', 'field_invalid')
        return result
    role_id = _key(role.get('roleId'))
    if role_id is None:
        issue('role.roleId', 'field_invalid' if 'roleId' in role else 'field_missing')
        return result
    result['roleId'] = str(role_id)
    heroes, heroes_complete = numeric_map(role.get('heroes', _MISSING), 'role.heroes', MAX_HEROES)
    if heroes is None:
        return result
    result['counts']['heroes'] = len(heroes) if heroes_complete else None
    if heroes_complete:
        result['counts'].update(slots=0, locked=0)

    def equipment_row(hero_id, part, equip, path):
        row = {'heroId': str(hero_id), 'part': part, 'partName': PART_NAMES[part],
               'equipId': None, 'level': None, 'curQuenchId': None,
               'quenchTimes': None, 'quenchTimes2': None,
               'slotCount': None, 'lockedCount': None,
               'reverseSlotCount': None, 'reverseLockedCount': None,
               'quenchesStatus': 'unknown', 'quenches2Status': 'unknown',
               'quenches': [], 'quenches2': [], 'hasConfirmationSeed': None,
               'unknownFields': [], 'status': 'unknown'}

        def unknown(field, reason):
            row['unknownFields'].append(field)
            issue(path + '.' + field, reason)

        def field(obj, name, predicate, prefix=''):
            value = obj.get(name, _MISSING)
            if value is _MISSING:
                unknown(prefix + name, 'field_missing')
            elif not predicate(value):
                unknown(prefix + name, 'field_invalid')
            else:
                return value
            return None

        for name in ('equipId', 'level', 'quenchTimes', 'quenchTimes2'):
            row[name] = field(equip, name, _integer)
        row['curQuenchId'] = field(equip, 'curQuenchId', lambda v: _integer(v, maximum=1))
        seed = field(equip, 'seed', _integer)
        row['hasConfirmationSeed'] = seed > 0 if seed is not None else None

        for face, count_key, lock_key in (('quenches', 'slotCount', 'lockedCount'),
                                         ('quenches2', 'reverseSlotCount', 'reverseLockedCount')):
            before = len(row['unknownFields'])
            values, complete = numeric_map(equip.get(face, _MISSING), path + '.' + face,
                                           MAX_SLOTS, range(1, MAX_SLOTS + 1))
            if values is None:
                row['unknownFields'].append(face)
                continue
            if not complete:
                row['unknownFields'].append(face)
            for slot, attribute in values:
                prefix = face + '[' + str(slot) + '].'
                if not isinstance(attribute, Mapping):
                    unknown(prefix[:-1], 'field_invalid')
                    complete = False
                    continue
                number = lambda v: (type(v) in (int, float) and 0 <= v <= MAX_NUMBER
                                    and math.isfinite(v))
                parsed = {'slot': slot,
                    'colorId': field(attribute, 'colorId', lambda v: _integer(v, maximum=6), prefix),
                    'attrId': field(attribute, 'attrId', _integer, prefix),
                    'attrNum': field(attribute, 'attrNum', number, prefix),
                    'allAttrNum': field(attribute, 'allAttrNum', _integer, prefix),
                    'isLocked': field(attribute, 'isLocked', lambda v: type(v) is bool, prefix)}
                parsed['colorName'] = COLOR_NAMES.get(parsed['colorId'])
                row[face].append(parsed)
            row[count_key] = len(row[face]) if complete else None
            if complete and all(a['isLocked'] is not None for a in row[face]):
                row[lock_key] = sum(a['isLocked'] for a in row[face])
            row[face + 'Status'] = 'known' if complete and len(row['unknownFields']) == before else 'partial'
        observed = any(row[name] is not None for name in
                       ('equipId', 'level', 'curQuenchId', 'quenchTimes', 'slotCount', 'reverseSlotCount'))
        row['status'] = ('partial' if row['unknownFields'] else 'known') if observed else 'unknown'
        return row

    for hero_id, hero in heroes:
        path = 'role.heroes[' + str(hero_id) + ']'
        if not isinstance(hero, Mapping):
            issue(path, 'field_invalid')
            result['counts'].update(slots=None, locked=None)
            continue
        if 'heroId' in hero and _key(hero['heroId']) != hero_id:
            issue(path + '.heroId', 'identity_conflict')
            result['counts'].update(slots=None, locked=None)
            continue
        equipment, equipment_complete = numeric_map(hero.get('equipment', _MISSING), path + '.equipment',
                                                     len(PART_NAMES), PART_NAMES)
        if not equipment_complete:
            result['counts'].update(slots=None, locked=None)
        if equipment is None:
            continue
        for part, equip in equipment:
            item_path = path + '.equipment[' + str(part) + ']'
            if not isinstance(equip, Mapping):
                issue(item_path, 'field_invalid')
                result['counts'].update(slots=None, locked=None)
                continue
            if len(result['rows']) >= MAX_EQUIPMENT:
                result['limits']['truncated'] = True
                issue('role.heroes.equipment', 'limit_exceeded')
                break
            row = equipment_row(hero_id, part, equip, item_path)
            result['rows'].append(row)
            for key in ('slotCount', 'reverseSlotCount'):
                if result['counts']['slots'] is not None:
                    result['counts']['slots'] = (result['counts']['slots'] + row[key]
                                                  if row[key] is not None else None)
            for key in ('lockedCount', 'reverseLockedCount'):
                if result['counts']['locked'] is not None:
                    result['counts']['locked'] = (result['counts']['locked'] + row[key]
                                                   if row[key] is not None else None)
    result['counts']['equipment'] = len(result['rows'])
    result['status'] = 'partial' if result['unknown'] or result['limits']['truncated'] else 'known'
    return result
