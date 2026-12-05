"""Narrow native Legacy transport: role reads, status reads, one claim command."""
from __future__ import annotations

from copy import deepcopy

from dream_session import DreamClient, role_params
from game_client import GameClient, GameError


COMMANDS = frozenset({'role_getroleinfo', 'legacy_getinfo', 'legacy_claimhangup'})


def _same(actual, expected):
    if type(actual) is not type(expected):
        return False
    if type(expected) is dict:
        return set(actual) == set(expected) and all(_same(actual[k], v) for k, v in expected.items())
    if type(expected) is list:
        return len(actual) == len(expected) and all(_same(a, b) for a, b in zip(actual, expected))
    return actual == expected


class CultivationClient(GameClient):
    allowed_commands = COMMANDS

    async def request(self, command, params=None):
        if self.credentials.get('sessionProvider') not in ('cs', 'wushuang'):
            raise GameError('unsupported')
        return await _request(self, command, params)


class DreamCultivationClient(DreamClient):
    allowed_commands = COMMANDS

    async def request(self, command, params=None):
        if self.credentials.get('sessionProvider') != 'dream':
            raise GameError('unsupported')
        return await _request(self, command, params)


async def _request(client, command, params):
    if type(command) is not str or command not in COMMANDS:
        raise GameError('unsupported')
    expected = {}
    if command == 'role_getroleinfo':
        expected = (role_params(client.credentials)
                    if client.credentials.get('sessionProvider') == 'dream'
                    else client.credentials.get('roleParams'))
    if type(params) is not dict or type(expected) is not dict or not _same(params, expected):
        raise GameError('unsupported_parameters')
    # DreamClient supplies its native signed connection; dispatch here retains
    # GameClient's sequence ownership and deliberately bypasses its role-only API.
    return await GameClient.request(client, command, deepcopy(params))


def cultivation_client(credentials):
    if type(credentials) is not dict:
        raise GameError('unsupported')
    provider = credentials.get('sessionProvider')
    if provider == 'dream':
        return DreamCultivationClient(credentials)
    if provider in ('cs', 'wushuang'):
        return CultivationClient(credentials)
    raise GameError('unsupported')


DRAW_COMMANDS = frozenset({'role_getroleinfo', 'system_getdatabundlever',
    'legacy_getinfo', 'legacy_create', 'legacy_upgradecreatelevel',
    'legacy_speedcreatelevel', 'legacy_exchangeexp', 'legacy_resolve'})


class DreamLegacyDrawClient(DreamClient):
    """Separate audited write surface; the hangup clients remain read/claim only."""
    allowed_commands = DRAW_COMMANDS

    async def request(self, command, params=None):
        if (self.credentials.get('sessionProvider') != 'dream'
                or type(command) is not str or command not in DRAW_COMMANDS):
            raise GameError('unsupported')
        if type(params) is not dict:
            raise GameError('unsupported_parameters')
        valid = False
        if command == 'role_getroleinfo':
            valid = _same(params, role_params(self.credentials))
        elif command == 'system_getdatabundlever':
            valid = _same(params, {'isAudit': False})
        elif command in ('legacy_getinfo', 'legacy_upgradecreatelevel'):
            valid = params == {}
        elif command == 'legacy_create':
            valid = set(params) == {'num'} and type(params['num']) is int and params['num'] in (1, 10)
        elif command in ('legacy_speedcreatelevel', 'legacy_exchangeexp'):
            field = 'diamond' if command == 'legacy_speedcreatelevel' else 'itemCnt'
            amount = params.get(field)
            valid = (set(params) == {field} and type(amount) is int
                     and 0 < amount <= 2 ** 53 - 1 and amount % 10 == 0)
        elif command == 'legacy_resolve':
            uids = params.get('uIds')
            valid = (set(params) == {'uIds'} and type(uids) is list and 0 < len(uids) <= 50
                     and all(type(uid) is str and 1 <= len(uid) <= 128 for uid in uids)
                     and len(set(uids)) == len(uids))
        if not valid:
            raise GameError('unsupported_parameters')
        return await GameClient.request(self, command, deepcopy(params))


def legacy_draw_client(credentials):
    if type(credentials) is not dict or credentials.get('sessionProvider') != 'dream':
        raise GameError('unsupported')
    return DreamLegacyDrawClient(credentials)
