"""Three-provider transport restricted to the native server mainline flow."""
from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy

from dream_session import DreamClient
from game_client import GameClient, GameError
from mainline_state import PROVIDERS


COMMANDS = frozenset({'role_getroleinfo', 'fight_calcleveltime', 'fight_level'})


def _provider(credentials):
    if not isinstance(credentials, Mapping):
        raise GameError('unsupported')
    value = credentials.get('sessionProvider')
    if value in (None, ''):
        return 'cs'
    if type(value) is not str or value not in PROVIDERS:
        raise GameError('unsupported')
    return value


def _same(actual, expected):
    if type(actual) is not type(expected):
        return False
    if type(expected) is dict:
        return (set(actual) == set(expected)
                and all(_same(actual[key], value) for key, value in expected.items()))
    if type(expected) is list:
        return (len(actual) == len(expected)
                and all(_same(left, right) for left, right in zip(actual, expected)))
    return actual == expected


async def _request(client, command, params, *, dream):
    provider = _provider(client.credentials)
    if (provider == 'dream') != dream:
        raise GameError('unsupported')
    if type(command) is not str or command not in COMMANDS:
        raise GameError('unsupported')
    if command == 'role_getroleinfo':
        expected = client.credentials.get('roleParams')
        if type(expected) is not dict:
            raise GameError('unsupported_parameters')
        if params is None:
            params = expected
    else:
        expected = {}
    if type(params) is not dict or not _same(params, expected):
        raise GameError('unsupported_parameters')
    # DreamClient's normal request method intentionally accepts only the role
    # probe. This separate subclass keeps its handshake/signing, and invokes
    # the shared wire implementation only after our narrow command validation.
    return await GameClient.request(client, command, deepcopy(params))


class MainlineClient(GameClient):
    allowed_commands = COMMANDS

    def __init__(self, credentials, *, connector=None):
        if _provider(credentials) == 'dream':
            raise GameError('unsupported')
        super().__init__(credentials, connector=connector)

    async def request(self, command, params=None):
        return await _request(self, command, params, dream=False)


class DreamMainlineClient(DreamClient):
    allowed_commands = COMMANDS

    def __init__(self, credentials, *, connector=None):
        if _provider(credentials) != 'dream':
            raise GameError('unsupported')
        super().__init__(credentials, connector=connector)

    async def request(self, command, params=None):
        return await _request(self, command, params, dream=True)


def mainline_client(credentials):
    cls = DreamMainlineClient if _provider(credentials) == 'dream' else MainlineClient
    return cls(credentials)
