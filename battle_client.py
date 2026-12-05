"""Read-only client for the inspected arena/tower commands.

The normal game client deliberately exposes only the basic role probe.  Battle
state gets its own narrow client so adding the read path cannot accidentally
make battle or purchase commands reachable from a generic task.
"""
from __future__ import annotations

from game_client import GameClient, GameError


READ_COMMANDS = frozenset({
    'role_getroleinfo', 'tower_getinfo', 'arena_getbattlerecord',
    'arena_getarearank', 'team_getallteam',
})


class BattleReadClient(GameClient):
    allowed_commands = READ_COMMANDS

    async def request(self, command, params=None):
        if command not in self.allowed_commands:
            raise GameError('unsupported')
        expected = (self.credentials.get('roleParams') if command == 'role_getroleinfo'
                    else {'rankType': 2, 'minRank': 0, 'maxRank': 0}
                    if command == 'arena_getarearank' else {})
        if (type(params) is not dict or type(expected) is not dict or params != expected
                or any(type(params[key]) is not type(value) for key, value in expected.items())):
            raise GameError('unsupported_parameters')
        return await GameClient.request(self, command, dict(params))


def battle_client(credentials):
    provider = credentials.get('sessionProvider') or 'cs'
    if provider not in ('cs', 'wushuang'):
        raise GameError('unsupported')
    return BattleReadClient(credentials)
