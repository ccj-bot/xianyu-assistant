"""Dedicated transport for asset inspection: a role query is the only command."""
from dream_session import DreamClient
from dianfeng_login import DianfengClient
from game_client import GameClient,GameError


async def _read(client, command, params):
    if command != 'role_getroleinfo':
        raise GameError('unsupported')
    expected=client.credentials.get('roleParams')
    if (type(params) is not dict or type(expected) is not dict or params != expected
            or any(type(params[key]) is not type(value) for key,value in expected.items())):
        raise GameError('unsupported_parameters')
    if client.credentials.get('sessionProvider')=='dianfeng':
        return await DianfengClient.request(client,command,params)
    if client.credentials.get('sessionProvider')=='dream':
        return await DreamClient.request(client,command,params)
    return await GameClient.request(client,command,params)


class AssetsReadClient(GameClient):
    allowed_commands=frozenset({'role_getroleinfo'})
    async def request(self,command,params=None):return await _read(self,command,params)


class DreamAssetsReadClient(DreamClient):
    allowed_commands=frozenset({'role_getroleinfo'})
    async def request(self,command,params=None):return await _read(self,command,params)


class DianfengAssetsReadClient(DianfengClient):
    allowed_commands=frozenset({'role_getroleinfo'})
    async def request(self,command,params=None):return await _read(self,command,params)


def assets_client(credentials):
    provider=credentials.get('sessionProvider') or 'cs'
    if provider not in ('cs','wushuang','dream','dianfeng'):raise GameError('unsupported')
    return (DianfengAssetsReadClient if provider=='dianfeng' else DreamAssetsReadClient if provider=='dream' else AssetsReadClient)(credentials)
