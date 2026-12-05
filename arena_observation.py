"""Shared native Fighter projection for CS/WS sparring and arena snapshots.

Missing optional observations stay None and therefore affect the digest.
No GDHero conversion, replay payload or private fields enter this comparison.
"""
from __future__ import annotations

import hashlib
import json
import math

from game_client import GameError


MAX_ID = 2 ** 64 - 1
MAX_ATTRIBUTES = 512


def _bad():
    raise GameError('arena_battle_shape')


def _map(value):
    if type(value) is not dict:
        _bad()
    return value


def _uint(value):
    if type(value) is not int or not 0 <= value <= MAX_ID:
        _bad()
    return value


def _id(value, *, zero=False):
    if type(value) is int:
        number = _uint(value)
    elif (type(value) is str and 1 <= len(value) <= 20 and value.isascii()
          and value.isdecimal()):
        number = _uint(int(value))
    else:
        _bad()
    if not zero and number == 0:
        _bad()
    return str(number)


def _uid(value):
    if (type(value) is not str or len(value) > 128 or not value.isascii()
            or any(not (char.isalnum() or char in '-_:.') for char in value)):
        _bad()
    return value


def _number(value):
    if type(value) is int and abs(value) <= MAX_ID:
        return value if abs(value) <= 2 ** 53 - 1 else str(value)
    if type(value) is float and math.isfinite(value):
        # Native combat stats are doubles and can exceed integer precision.
        # Preserve the reported double; normalize exact int/double equivalents.
        if value.is_integer() and abs(value) <= MAX_ID:
            return _number(int(value))
        return value
    _bad()


def _attributes(value):
    value = _map(value)
    if len(value) > MAX_ATTRIBUTES:
        _bad()
    result = {}
    for key, number in value.items():
        identity = _id(key, zero=True)
        if identity in result:
            _bad()
        result[identity] = _number(number)
    return result


def _optional(row, key, parser):
    # Native serializers emit null for unequipped/absent optional fields.
    # It carries the same absence as an omitted field, not malformed stats.
    return parser(row[key]) if row.get(key) is not None else None


def _skin(value):
    # The native Fighter samples use -1 for an unequipped skin.
    if type(value) is not int or not -1 <= value <= MAX_ID:
        _bad()
    return value


def _skills(value):
    if type(value) is not list or len(value) > MAX_ATTRIBUTES:
        _bad()
    return [_uint(item) for item in value]


def _slots(value):
    table = _map(value)
    if not 1 <= len(table) <= 5:
        _bad()
    rows = {}
    for key, row in table.items():
        slot = _uint(key) if type(key) is int else None
        if type(key) is str and key in ('0', '1', '2', '3', '4'):
            slot = int(key)
        if slot is None or slot > 4 or slot in rows:
            _bad()
        rows[slot] = _map(row)
    return sorted(rows.items())


def _fighter_team(raw, expected_role_id):
    raw = _map(raw)
    role_id = _id(raw.get('roleId'))
    if role_id != expected_role_id:
        _bad()
    roster, indices = [], set()
    for slot, fighter in _slots(raw.get('team')):
        index = _uint(fighter.get('index'))
        if index in indices:
            _bad()
        indices.add(index)
        row = {'slot': slot, 'id': _id(fighter.get('id')), 'index': index}
        for key in ('type', 'level', 'star', 'order', 'color', 'activeSkill',
                    'redQuenchCnt', 'enchantGroupCnt'):
            row[key] = _optional(fighter, key, _uint)
        row['skin'] = _optional(fighter, 'skin', _skin)
        for key in ('attack', 'defense', 'curHp', 'hp', 'curEnergy', 'speed'):
            row[key] = _optional(fighter, key, _number)
        for key in ('attribute', 'enchantMap'):
            row[key] = _optional(fighter, key, _attributes)
        row['skill'] = _optional(fighter, 'skill', _skills)
        roster.append(row)
    result = {
        'roleId': role_id, 'roster': roster,
        'power': _optional(raw, 'power', _number),
        'weaponId': _optional(raw, 'weaponId', lambda value: _id(value, zero=True)),
        'petUId': _optional(raw, 'petUId', _uid),
        'petId': _optional(raw, 'petId', lambda value: _id(value, zero=True)),
        'lordSkinId': _optional(raw, 'lordSkinId', lambda value: _id(value, zero=True)),
    }
    for key in ('weaponActiveLevelId', 'petEvo', 'petActiveSkillId'):
        result[key] = _optional(raw, key, _uint)
    for key in ('lordSkill', 'levelWeaponSkillId', 'petPassiveSkillIds'):
        result[key] = _optional(raw, key, _skills)
    result['tapAttack'] = _optional(raw, 'tapAttack', _number)
    result['attributeBonus'] = _optional(raw, 'attributeBonus', _attributes)
    return result


def _digest(value):
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=True,
                         separators=(',', ':'), allow_nan=False).encode('ascii')
    return hashlib.sha256(encoded).hexdigest()


def _formation(team):
    """Stable selection only: combat adds buffs and rolls enchantments anew.

    Live CS/WS replies change attribute/enchantMap between viewing and fighting.
    Those generated stats, HP and energy cannot establish a formation change.
    """
    keys = ('slot', 'id', 'index', 'type', 'level', 'star', 'order', 'color',
            'skin', 'activeSkill', 'skill', 'redQuenchCnt', 'enchantGroupCnt')
    return {**{key: value for key, value in team.items()
               if key not in ('roster', 'power', 'tapAttack', 'attributeBonus')},
            'roster': [{key: row[key] for key in keys} for row in team['roster']]}


def parse_arena_outcome(body, *, provider, own_role_id, target_role_id):
    """Bind both teams and accept only battleData.result as server outcome.

    The fingerprint excludes the result, seed, replay and arbitrary fields.
    Optional roster fields that were omitted remain None, never invented zeros.
    """
    if type(provider) is not str or provider not in ('cs', 'wushuang'):
        raise GameError('unsupported')
    own, target = _id(own_role_id), _id(target_role_id)
    if own == target:
        _bad()
    battle = _map(_map(body).get('battleData'))
    result = _map(battle.get('result'))
    # Native sparse replies omit the default false value on a defeat. This
    # default can only add a loss, never invent a qualifying win.
    is_win = result.get('isWin', False)
    if type(is_win) is not bool:
        _bad()
    timeout = result.get('isTimeout')
    if timeout is not None and (type(timeout) is not int or timeout not in (0, 1)):
        _bad()
    left = _fighter_team(battle.get('leftTeam'), own)
    right = _fighter_team(battle.get('rightTeam'), target)
    # Native isWin is the sponsor's result. Sparse replies may omit both
    # summaries, but a returned summary must never contradict the bound teams.
    if 'sponsor' in result or 'accept' in result:
        if (_id(_map(result.get('sponsor')).get('roleId')) != own
                or _id(_map(result.get('accept')).get('roleId')) != target):
            _bad()
    return {'isWin': is_win, 'timedOut': None if timeout is None else bool(timeout),
            'fingerprint': _digest({'provider': provider, 'left': left, 'right': right}),
            'leftFingerprint': _digest(left), 'rightFingerprint': _digest(right),
            'leftFormationFingerprint': _digest(_formation(left)),
            'rightFormationFingerprint': _digest(_formation(right)),
            'left': left, 'right': right}


def parse_arena_combat_team(body, *, role_id):
    """Read teamType=1 role_gettargetteam using the same BattleTeam projection."""
    team = _fighter_team(_map(body).get('teamInfo'), _id(role_id))
    return {'team': team, 'fingerprint': _digest(team),
            'formationFingerprint': _digest(_formation(team))}
