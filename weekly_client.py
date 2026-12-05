"""Provider transport restricted to weekly reads and bounded ticket/box use."""
from dream_session import DreamClient
from dianfeng_login import DianfengClient
from game_client import GameClient,GameError

COMMANDS=frozenset({'role_getroleinfo','activity_get','system_getdatabundlever','hero_recruit','item_openbox'})


async def _request(client,command,params):
    if command=='role_getroleinfo':
        from session_hub import SessionHub
        expected=SessionHub().role_params(client.credentials)
        if params is not None and (type(params) is not dict or set(params)!=set(expected)
                or any(type(params[key]) is not type(value) or params[key]!=value
                       for key,value in expected.items())):
            raise GameError('unsupported_parameters')
        base=(DianfengClient if client.credentials.get('sessionProvider')=='dianfeng' else
              DreamClient if client.credentials.get('sessionProvider')=='dream' else GameClient)
        return await base.request(client,command,expected)
    if command not in COMMANDS:raise GameError('unsupported')
    if type(params) is not dict:raise GameError('unsupported_parameters')
    if command=='activity_get':
        if params:raise GameError('unsupported_parameters')
    elif command=='system_getdatabundlever':
        if set(params)!={'isAudit'} or params['isAudit'] is not False:raise GameError('unsupported_parameters')
    elif command=='hero_recruit':
        if (set(params)!={'recruitNumber','recruitType','byClub'}
                or type(params['recruitNumber']) is not int or params['recruitNumber'] not in (1,10)
                or type(params['recruitType']) is not int or params['recruitType']!=1
                or params['byClub'] is not False):raise GameError('unsupported_parameters')
    elif command=='item_openbox':
        if (set(params)!={'itemId','number'} or type(params['itemId']) is not int
                or params['itemId'] not in (2001,2002,2003,2004)
                or type(params['number']) is not int or not 1<=params['number']<=10):raise GameError('unsupported_parameters')
    return await GameClient.request(client,command,params)


class WeeklyClient(GameClient):
    allowed_commands=COMMANDS
    async def request(self,command,params=None):return await _request(self,command,params)


class DreamWeeklyClient(DreamClient):
    allowed_commands=COMMANDS
    async def request(self,command,params=None):return await _request(self,command,params)


class DianfengWeeklyClient(DianfengClient):
    allowed_commands=COMMANDS
    async def request(self,command,params=None):return await _request(self,command,params)


def weekly_client(credentials):
    provider=credentials.get('sessionProvider')
    if provider is None or provider=='':provider='cs'
    if not isinstance(provider,str) or provider not in ('cs','wushuang','dream','dianfeng'):raise GameError('unsupported')
    return (DianfengWeeklyClient if provider=='dianfeng' else DreamWeeklyClient if provider=='dream' else WeeklyClient)(credentials)
