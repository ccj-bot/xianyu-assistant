"""Native material-use transport, restricted to audited ticket/box commands.

No shop, currency purchase, arbitrary item use, or provider fallback is exposed.
"""
from dream_session import DreamClient
from dianfeng_login import DianfengClient
from game_client import GameClient, GameError


COMMANDS = frozenset({'role_getroleinfo', 'hero_recruit', 'item_openbox'})
BOX_IDS = frozenset({2001, 2002, 2003, 2004})


def _validate_action(command, params):
    if command not in ('hero_recruit', 'item_openbox'):
        raise GameError('unsupported')
    if type(params) is not dict:
        raise GameError('unsupported_parameters')
    if command == 'hero_recruit':
        if (set(params) != {'recruitNumber', 'recruitType', 'byClub'}
                or type(params['recruitNumber']) is not int
                or params['recruitNumber'] not in (1, 10)
                or type(params['recruitType']) is not int or params['recruitType'] != 1
                or params['byClub'] is not False):
            raise GameError('unsupported_parameters')
    elif (set(params) != {'itemId', 'number'}
            or type(params['itemId']) is not int or params['itemId'] not in BOX_IDS
            or type(params['number']) is not int or not 1 <= params['number'] <= 10):
        raise GameError('unsupported_parameters')


async def _request(client, command, params):
    if command == 'role_getroleinfo':
        from session_hub import SessionHub
        expected = SessionHub().role_params(client.credentials)
        if params is not None and (type(params) is not dict or set(params) != set(expected)
                or any(type(params[key]) is not type(value) or params[key] != value
                       for key, value in expected.items())):
            raise GameError('unsupported_parameters')
        base = DianfengClient if client.credentials.get('sessionProvider') == 'dianfeng' else DreamClient if client.credentials.get('sessionProvider') == 'dream' else GameClient
        return await base.request(client, command, expected)
    _validate_action(command, params)
    return await GameClient.request(client, command, params)


class ItemUseClient(GameClient):
    allowed_commands = COMMANDS

    async def request(self, command, params=None):
        return await _request(self, command, params)


class DreamItemUseClient(DreamClient):
    allowed_commands = COMMANDS

    async def request(self, command, params=None):
        return await _request(self, command, params)


class DianfengItemUseClient(DianfengClient):
    allowed_commands=COMMANDS
    async def request(self,command,params=None):return await _request(self,command,params)


def item_use_client(credentials):
    provider = credentials.get('sessionProvider')
    if provider is None or provider == '':
        provider = 'cs'
    if type(provider) is not str or provider not in ('cs', 'wushuang', 'dream','dianfeng'):
        raise GameError('unsupported')
    return (DianfengItemUseClient if provider=='dianfeng' else DreamItemUseClient if provider == 'dream' else ItemUseClient)(credentials)
