"""Dedicated basic-claim client selection; ordinary Dream probes stay read-only."""
from __future__ import annotations

from collections.abc import Mapping

from dream_session import DreamClient
from dianfeng_login import DianfengClient
from game_client import GameClient, GameError


_EMPTY_PARAMETER_COMMANDS = frozenset({'system_claimhangupreward', 'legion_signin'})
_MAIL_COMMAND = 'mail_claimallattachment'


class DreamDailyClient(DreamClient):
    """Dream transport plus only the individually tested basic-claim shapes.

    The inherited Dream connection and role query retain their checks and
    signatures. Purchases, activities, unknown commands and extra parameters
    cannot reach GameClient.request through this interface.
    """
    allowed_commands = frozenset({
        'role_getroleinfo', _MAIL_COMMAND, *_EMPTY_PARAMETER_COMMANDS,
    })

    async def request(self, command, params=None):
        if command == 'role_getroleinfo':
            return await super().request(command, params)
        if command not in self.allowed_commands:
            raise GameError('unsupported')
        # Require an explicit plain dict; do not treat arbitrary false-y values
        # as {}, and do not let Python's False == 0 accept a category boolean.
        if type(params) is not dict:
            raise GameError('unsupported_parameters')
        if command == _MAIL_COMMAND:
            if (set(params) != {'category'} or type(params['category']) is not int
                    or params['category'] not in (0, 4)):
                raise GameError('unsupported_parameters')
        elif command in _EMPTY_PARAMETER_COMMANDS:
            if params:
                raise GameError('unsupported_parameters')
        else:
            raise GameError('unsupported')
        return await GameClient.request(self, command, dict(params))


class DianfengDailyClient(DianfengClient):
    allowed_commands=DreamDailyClient.allowed_commands
    async def request(self,command,params=None):
        if command=='role_getroleinfo':return await DianfengClient.request(self,command,params)
        return await DreamDailyClient.request(self,command,params)


def daily_client(credentials, *, game_client_factory=None, dream_client_factory=None):
    """Return an unconnected async client; optional factories support local DI.

    SessionHub supplies normalized credentials. A missing provider retains the
    established legacy-CS interpretation; unknown explicit providers fail.
    Custom factories are caller-controlled dependencies, never request fields.
    """
    if not isinstance(credentials, Mapping):
        raise GameError('protocol')
    provider = credentials.get('sessionProvider')
    if provider in (None, ''):
        provider = 'cs'
    if provider == 'dream':
        factory = DreamDailyClient if dream_client_factory is None else dream_client_factory
    elif provider=='dianfeng':
        factory=DianfengDailyClient
    elif provider in ('cs', 'wushuang'):
        factory = GameClient if game_client_factory is None else game_client_factory
    else:
        raise GameError('unsupported')
    return factory(dict(credentials))
