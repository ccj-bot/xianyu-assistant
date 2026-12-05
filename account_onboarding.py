"""Pure role-selection rules shared by normal-login provider adapters."""
from __future__ import annotations

from game_client import GameError
from protocol import ProtocolError, decode


def positive_id(value):
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise GameError('protocol')
    text = str(value)
    if not text.isascii() or not text.isdecimal() or not 0 < int(text) < 2 ** 53:
        raise GameError('protocol')
    return int(text)


def response_body(response):
    if not isinstance(response, dict):
        raise GameError('protocol')
    if response.get('code', 0) != 0:
        raise GameError('authentication')
    body = response.get('body')
    if isinstance(body, bytes):
        try:
            body = decode(body)
        except ProtocolError:
            raise GameError('protocol') from None
    if not isinstance(body, dict):
        raise GameError('protocol')
    return body


def parse_existing_roles(response):
    """Retain complete merged-server keys and only public identity fields."""
    roles = response_body(response).get('roles')
    if not isinstance(roles, dict) or len(roles) > 1000:
        raise GameError('protocol')
    result = {}
    for key, role in roles.items():
        if not isinstance(role, dict):
            continue
        try:
            sid, rid = positive_id(key), positive_id(role.get('roleId'))
        except GameError:
            continue
        if role.get('serverId') is not None and positive_id(role['serverId']) != sid:
            raise GameError('server_mismatch')
        if sid in result:
            raise GameError('server_selection')
        if not isinstance(role.get('name', ''), str):
            raise GameError('protocol')
        public = {'serverId': sid, 'roleId': rid, 'name': role.get('name', '')[:80]}
        if type(role.get('level')) is int and role['level'] >= 0:
            public['level'] = role['level']
        result[sid] = public
    return list(result.values())


def select_existing_role(response, default_server_id=None, *, server_id=None, role_id=None,
                         fallback_server_id=None):
    rows = parse_existing_roles(response)
    sid = None if server_id is None else positive_id(server_id)
    rid = None if role_id is None else positive_id(role_id)
    if sid is not None or rid is not None:
        matches = [row for row in rows if (sid is None or row['serverId'] == sid)
                   and (rid is None or row['roleId'] == rid)]
        if len(matches) > 1:
            raise GameError('server_selection')
        if not matches:
            raise GameError('existing_role_required')
        return matches[0]
    for default in (default_server_id, fallback_server_id):
        if default is None:
            continue
        try:
            wanted = positive_id(default)
        except GameError:
            continue
        matches = [row for row in rows if row['serverId'] == wanted]
        if matches:
            return matches[0]
    if len(rows) == 1:
        return rows[0]
    raise GameError('server_selection' if rows else 'existing_role_required')


def verify_selected_role(body, credentials, *, required=False):
    """Check any returned role identity; WS validation requires an identity."""
    expected = credentials.get('expectedRoleId')
    if expected is None:
        return
    role = body.get('role', body) if isinstance(body, dict) else body
    if not isinstance(role, dict):
        raise GameError('role_shape')
    actual = role.get('roleId', role.get('id'))
    try:
        for row in (body, role):
            if row.get('serverId') is not None and positive_id(row['serverId']) != positive_id(credentials['serverId']):
                raise GameError('role_shape')
        if actual is None and not required:
            return
        if positive_id(actual) != positive_id(expected):
            raise GameError('role_shape')
    except (GameError, KeyError):
        raise GameError('role_shape') from None
