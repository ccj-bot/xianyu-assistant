"""Pure, bounded arena read summaries from the independently audited CS/WS clients.

See docs/ARENA_READ_ADAPTER.md. No transport, defaults, matching, or battle writes.
"""
from __future__ import annotations

import math

PROVIDERS = frozenset({'cs', 'wushuang'})
MAX_RECORDS = 20
MAX_RESPONSE_RECORDS = 100
MAX_NAME_LENGTH = 80
MAX_NUMBER = 2 ** 53 - 1
MAX_ID = 2 ** 64 - 1


class ArenaDataError(ValueError):
    def __init__(self, kind):
        self.kind = kind
        super().__init__(kind)


def _map(value, kind):
    if type(value) is not dict:
        raise ArenaDataError(kind)
    return value


def _id(value, kind):
    if type(value) is int and 0 < value <= MAX_ID:
        return str(value)
    if (isinstance(value, str) and 0 < len(value) <= 20 and value.isascii()
            and value.isdigit() and 0 < int(value) <= MAX_ID):
        return str(int(value))
    raise ArenaDataError(kind)


def _context(provider, role_id, server_id):
    if not isinstance(provider, str) or provider not in PROVIDERS:
        raise ArenaDataError('unsupported_provider')
    return _id(role_id, 'arena_identity'), _id(server_id, 'arena_identity')


def _integer(value, kind):
    if type(value) is not int or not 0 <= value <= MAX_NUMBER:
        raise ArenaDataError(kind)
    return value


def _score(value, kind, *, floor=True):
    if type(value) not in (int, float) or abs(value) > MAX_NUMBER or not math.isfinite(value):
        raise ArenaDataError(kind)
    return math.floor(value) if floor else value


def parse_arena_rank(body, *, provider, own_role_id, own_server_id):
    """Read only myRank; never substitute a top-list or last-season member.

    Missing rank/score remain None after both identity fields have been bound.
    Generated frontend constructor zeroes are not emulated for sparse responses.
    """
    own, server = _context(provider, own_role_id, own_server_id)
    member = _map(_map(body, 'arena_rank').get('myRank'), 'arena_rank')
    if (_id(member.get('roleId'), 'arena_identity') != own
            or _id(member.get('serverId'), 'arena_identity') != server):
        raise ArenaDataError('arena_identity')
    rank = None if 'rank' not in member else _integer(member['rank'], 'arena_rank')
    score = None if 'score' not in member else _score(member['score'], 'arena_score')
    return {'status': 'known' if rank is not None and score is not None else 'partial',
            'roleId': own, 'serverId': server, 'rank': rank, 'score': score}


def _record(row, own):
    row = _map(row, 'arena_record')
    if _id(row.get('roleId'), 'arena_record_identity') != own:
        raise ArenaDataError('arena_record_identity')
    opponent = _id(row.get('oppositeId'), 'arena_record_identity')
    if opponent == own:
        raise ArenaDataError('arena_record_identity')
    record_id = _id(row.get('id'), 'arena_record')
    if type(row.get('isWin')) is not bool or type(row.get('isAttack')) is not bool:
        raise ArenaDataError('arena_record')
    score = _score(row.get('score'), 'arena_record', floor=False)
    name = row.get('oppositeName')
    if name is not None and (not isinstance(name, str) or len(name) > MAX_NAME_LENGTH):
        raise ArenaDataError('arena_record')
    return {'id': record_id, 'opponentRoleId': opponent, 'opponentName': name,
            'isWin': row['isWin'], 'isAttack': row['isAttack'], 'score': score}


def parse_arena_records(body, *, provider, own_role_id, own_server_id):
    """Return at most 20 valid records, without sorting or decoding replay data.

    Records do not carry a server field in the audited schema. The supplied
    server belongs to the verified session before/after the read, while each
    record must additionally match the requested roleId. Unknown ownership is
    rejected rather than attributed to the current account.
    """
    own, server = _context(provider, own_role_id, own_server_id)
    rows = _map(body, 'arena_records').get('list')
    if not isinstance(rows, list) or len(rows) > MAX_RESPONSE_RECORDS:
        raise ArenaDataError('arena_records')
    result, seen = [], set()
    for row in rows:
        parsed = _record(row, own)
        if parsed['id'] in seen:
            raise ArenaDataError('arena_record_duplicate')
        seen.add(parsed['id'])
        if len(result) < MAX_RECORDS:
            result.append(parsed)
    return {'status': 'known', 'roleId': own, 'serverId': server,
            'records': result, 'total': len(rows), 'truncated': len(rows) > MAX_RECORDS}


def _team_entry(table):
    table = _map(table, 'arena_team')
    if any(type(key) is bool for key in table):
        raise ArenaDataError('arena_team')
    keys = [key for key in (1, '1') if key in table]
    if len(keys) != 1:
        raise ArenaDataError('arena_team')
    return table[keys[0]]


def _team_has_members(table):
    """Only an empty map or complete GDHero slot rows prove membership."""
    if type(table) is not dict or len(table) > 5:
        return None
    seen = set()
    for key, hero in table.items():
        if type(key) is int and 0 <= key < 5:
            slot = key
        elif isinstance(key, str) and key in ('0', '1', '2', '3', '4'):
            slot = int(key)
        else:
            return None
        if slot in seen or type(hero) is not dict:
            return None
        seen.add(slot)
        try:
            _id(hero.get('heroId'), 'arena_team')
        except ArenaDataError:
            return None
    return bool(seen)


def parse_arena_team(body, *, provider, own_role_id, own_server_id):
    """Read dedicated areaArena powerInfo[1], never ordinary role.power.

    Team age is reported, not treated as proof that the current week is valid.
    The audited roleTeam schema has no server field; the caller binds its session.
    """
    own, server = _context(provider, own_role_id, own_server_id)
    team = _map(_map(body, 'arena_team').get('roleTeam'), 'arena_team')
    if _id(team.get('roleId'), 'arena_identity') != own:
        raise ArenaDataError('arena_identity')
    power = _score(_team_entry(team.get('powerInfo')), 'arena_team_power', floor=False)
    if power < 0:
        raise ArenaDataError('arena_team_power')
    members, updated = None, None
    if 'battleTeamInfo' in team:
        try:
            members = _team_has_members(_team_entry(team['battleTeamInfo']))
        except ArenaDataError:
            pass
    if 'updateTimeInfo' in team:
        try:
            updated = _integer(_team_entry(team['updateTimeInfo']), 'arena_team_time')
        except ArenaDataError:
            pass
    return {'status': 'known', 'roleId': own, 'serverId': server, 'power': power,
            'hasTeam': members, 'updatedAt': updated, 'weekValidity': 'unverified'}
