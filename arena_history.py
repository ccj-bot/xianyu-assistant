"""Latest personal arena results, bound to this session rather than another account."""
from __future__ import annotations

from arena_state import (ArenaDataError, MAX_RESPONSE_RECORDS, _context, _integer,
                         _map, _record)


def latest_arena_results(body, *, provider, own_role_id, own_server_id):
    """Keep all returned opponents, including defense wins, without a sample quota.

    Native records are returned newest first. When both rows carry `created`,
    compare those timestamps directly; their absolute time unit is immaterial.
    A later loss supersedes an older win. No replay payload is retained.
    """
    own, _ = _context(provider, own_role_id, own_server_id)
    rows = _map(body, 'arena_records').get('list')
    if not isinstance(rows, list) or len(rows) > MAX_RESPONSE_RECORDS:
        raise ArenaDataError('arena_records')
    latest, seen = {}, set()
    for row in rows:
        record = _record(row, own)
        if record['id'] in seen:
            raise ArenaDataError('arena_record_duplicate')
        seen.add(record['id'])
        record['created'] = _integer(row['created'], 'arena_record') if 'created' in row else None
        opponent = record['opponentRoleId']
        previous = latest.get(opponent)
        if previous is None:
            latest[opponent] = record
        elif record['created'] is not None and previous['created'] is not None:
            if (record['created'] > previous['created']
                    or (record['created'] == previous['created'] and not record['isWin'])):
                latest[opponent] = record
    return latest
