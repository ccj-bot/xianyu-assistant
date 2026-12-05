"""Read-only lineup extraction and local preview validation.

The game has not been given a lineup write command here. This module only
turns fields already present in ``role_getroleinfo`` into a small, account
bound view. Unavailable supported fields remain null; private or unrecognized
fields never leave the parser.
"""
from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
import unicodedata


PROVIDERS = frozenset({'cs', 'wushuang', 'dream', 'dianfeng'})
HERO_FIELDS = ('artifactId', 'pearlId', 'toyId', 'skillBallId')


def _id(value):
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    text = str(value)
    if not 1 <= len(text) <= 20 or not text.isascii() or not text.isdecimal():
        return None
    number = int(text)
    return str(number) if 0 < number < 2 ** 63 else None


def _slot_rows(team):
    if not isinstance(team, Mapping) or len(team) > 5:
        return None
    rows, positions, heroes = [], set(), set()
    for key, raw in team.items():
        if type(key) not in (int, str) or str(key) not in ('0', '1', '2', '3', '4'):
            return None
        position = int(key)
        if position in positions or isinstance(raw, bool):
            return None
        if raw is not None and type(raw) not in (int, str) and not isinstance(raw, Mapping):
            return None
        positions.add(position)
        if raw is None:
            hero = None
        elif isinstance(raw, Mapping):
            hero = _id(raw.get('heroId'))
        else:
            hero = _id(raw)
        if (raw is not None and raw != 0 and hero is None) or hero in heroes:
            return None
        if hero is not None:
            heroes.add(hero)
        # Current game snapshots use zero based battleTeam keys.
        rows.append({'position': position + 1, 'positionKey': str(key), 'heroId': hero,
                     'slotState': 'empty' if hero is None else 'occupied'})
    return sorted(rows, key=lambda row: row['position'])


def _equipment_ids(equipment):
    if not isinstance(equipment, Mapping) or len(equipment) > 4:
        return None
    result = []
    for item in equipment.values():
        if not isinstance(item, Mapping):
            return None
        identity = _id(item.get('equipId', item.get('itemId')))
        if identity is None:
            return None
        result.append(identity)
    return result


def inspect_lineup(body, *, provider, summary):
    """Extract the currently equipped lineup from a complete role snapshot."""
    if not isinstance(provider, str) or provider not in PROVIDERS:
        raise ValueError('provider_unsupported')
    role = body.get('role', body) if isinstance(body, Mapping) else None
    if not isinstance(role, Mapping):
        return {'provider': provider, 'readOnly': True, 'status': 'unknown',
                'binding': {'roleId': str(summary.get('roleId'))}, 'slots': [],
                'sourceFields': [], 'reason': 'role_shape'}
    rid = _id(role.get('roleId', role.get('id')))
    if rid is None or rid != _id(summary.get('roleId')):
        raise ValueError('role_shape')
    team_key = 'battleTeam' if 'battleTeam' in role else None
    rows = _slot_rows(role.get(team_key)) if team_key else None
    heroes = role.get('heroes')
    hero_map = heroes if isinstance(heroes, Mapping) else {}
    slots = []
    for row in rows or []:
        row.update({field: None for field in HERO_FIELDS})
        row['equipmentIds'] = None
        hero = hero_map.get(str(row['heroId'])) if row['heroId'] is not None else None
        if not isinstance(hero, Mapping) and row['heroId'] is not None:
            hero = hero_map.get(int(row['heroId']))
        if isinstance(hero, Mapping) and 'heroId' in hero and _id(hero['heroId']) != row['heroId']:
            hero = None
        if isinstance(hero, Mapping):
            row.update({field: _id(hero.get(field)) for field in HERO_FIELDS})
            row['equipmentIds'] = _equipment_ids(hero.get('equipment'))
        slots.append(row)
    return {
        'provider': provider,
        'readOnly': True,
        'status': 'known' if rows is not None else 'unknown',
        'binding': {'roleId': rid,
                    'serverId': summary.get('serverId'),
                    'sessionProvider': provider},
        'sourceFields': [team_key] if team_key else [],
        'slots': slots,
        'slotCount': len(slots) if rows is not None else None,
        'preset': None,
        'scope': '当前 role_getroleinfo 返回的已装备阵容；未执行切换或写入',
    }


def preview_from_lineup(lineup, *, account_id, name, index):
    """Create a local, non-game preview from an observed lineup."""
    if not isinstance(lineup, Mapping) or lineup.get('status') != 'known':
        raise ValueError('当前阵容未知，不能保存预览')
    if type(index) is not int:
        raise ValueError('阵容编号需为1到5')
    if not 1 <= index <= 5:
        raise ValueError('阵容编号需为1到5')
    if (not isinstance(name, str) or not 1 <= len(name.strip()) <= 3
            or any(unicodedata.category(char).startswith('C') for char in name)):
        raise ValueError('阵容名称需为1到3个字符')
    slots = []
    for row in lineup.get('slots') or []:
        if not isinstance(row, Mapping):
            continue
        slots.append({key: deepcopy(row.get(key)) for key in
                      ('position', 'slotState', 'heroId', 'artifactId', 'pearlId', 'toyId', 'skillBallId', 'equipmentIds')})
    return {'schemaVersion': 1, 'readOnly': True, 'accountId': account_id,
            'binding': deepcopy(lineup.get('binding', {})), 'index': index,
            'name': name.strip(), 'slots': slots,
            'source': 'role_getroleinfo',
            'scope': '本地预览；不会调用游戏阵容保存或切换接口'}
