"""Dedicated CS/WS arena transport with exact, bounded parameter shapes.

Sparring and formal challenges are separate native commands. No purchase,
opponent refresh, team change or unrelated battle command is exposed here.
Runtime configuration belongs to the task's resolver, not this transport.
"""
from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy

from game_client import GameClient, GameError


COMMANDS = frozenset({
    'role_getroleinfo', 'arena_getarearank', 'arena_getbattlerecord',
    'team_getallteam', 'arena_startarea', 'arena_getareatarget',
    'fight_startpvp', 'fight_startareaarena', 'role_gettargetteam',
})
FIGHT_COMMANDS = frozenset({'fight_startpvp', 'fight_startareaarena'})
EMPTY_COMMANDS = frozenset({'arena_getbattlerecord', 'team_getallteam', 'arena_startarea'})


def _provider(credentials):
    if not isinstance(credentials, Mapping):
        raise GameError('unsupported')
    provider = credentials.get('sessionProvider')
    if type(provider) is not str or provider not in ('cs', 'wushuang'):
        raise GameError('unsupported')
    return provider


def _same_value(actual, expected):
    """JSON equality that cannot equate a boolean with a number, at any depth."""
    if type(actual) is not type(expected):
        return False
    if type(expected) is dict:
        return (set(actual) == set(expected)
                and all(_same_value(actual[key], value) for key, value in expected.items()))
    if type(expected) is list:
        return (len(actual) == len(expected)
                and all(_same_value(left, right) for left, right in zip(actual, expected)))
    return actual == expected


class ArenaClient(GameClient):
    allowed_commands = COMMANDS

    def __init__(self, credentials, *, connector=None):
        _provider(credentials)
        super().__init__(credentials, connector=connector)

    async def request(self, command, params=None):
        _provider(self.credentials)
        if type(command) is not str or command not in self.allowed_commands:
            raise GameError('unsupported')
        if type(params) is not dict:
            raise GameError('unsupported_parameters')
        if command in FIGHT_COMMANDS:
            if (set(params) != {'targetId', 'battleVersion'}
                    or type(params['targetId']) is not int
                    or not 1 <= params['targetId'] < 2 ** 64
                    or type(params['battleVersion']) is not int
                    or not 0 <= params['battleVersion'] <= 2 ** 31 - 1):
                raise GameError('unsupported_parameters')
        elif command == 'role_gettargetteam':
            if (set(params) != {'targetId', 'teamType', 'cCMonsterId'}
                    or type(params['targetId']) is not int
                    or not 1 <= params['targetId'] < 2 ** 64
                    or type(params['teamType']) is not int or params['teamType'] != 1
                    or type(params['cCMonsterId']) is not int or params['cCMonsterId'] != 0):
                raise GameError('unsupported_parameters')
        else:
            if command == 'role_getroleinfo':
                expected = self.credentials.get('roleParams')
                if type(expected) is not dict:
                    raise GameError('unsupported_parameters')
            elif command == 'arena_getarearank':
                expected = {'rankType': 2, 'minRank': 0, 'maxRank': 0}
            elif command == 'arena_getareatarget':
                expected = {'refresh': False}
            elif command in EMPTY_COMMANDS:
                expected = {}
            else:
                raise GameError('unsupported')
            if not _same_value(params, expected):
                raise GameError('unsupported_parameters')
        return await GameClient.request(self, command, deepcopy(params))


def arena_client(credentials):
    """Create an unconnected arena client; explicit unsupported ends fail."""
    return ArenaClient(credentials)
