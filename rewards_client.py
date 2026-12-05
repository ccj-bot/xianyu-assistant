"""Earned task, sign-in and owned-card claims on each provider's transport."""
from dream_session import DreamClient
from dianfeng_login import DianfengClient
from game_client import GameClient,GameError
from daily_rewards import CLAIM_COMMANDS

REWARD_COMMANDS = CLAIM_COMMANDS | {'card_claimreward'}
SYNC_COMMANDS = frozenset({'task_checkdailytask'})


async def _request(client,command,params):
    if command=='role_getroleinfo':
        if client.credentials.get('sessionProvider')=='dream':
            return await DreamClient.request(client,command,params)
        return await GameClient.request(client,command,params)
    if command=='system_getdatabundlever':
        if type(params) is not dict or set(params)!={'isAudit'} or params['isAudit'] is not False:
            raise GameError('unsupported_parameters')
        return await GameClient.request(client,command,params)
    if command not in REWARD_COMMANDS | SYNC_COMMANDS:raise GameError('unsupported')
    if type(params) is not dict:raise GameError('unsupported_parameters')
    if command=='system_signinreward' or command in SYNC_COMMANDS:
        if params:raise GameError('unsupported_parameters')
    else:
        key=('cardId' if command=='card_claimreward' else
             'taskId' if command=='task_claimdailypoint' else 'rewardId')
        if set(params)!={key} or type(params[key]) is not int or not 0<params[key]<2**53:
            raise GameError('unsupported_parameters')
    return await GameClient.request(client,command,params)


class TaskRewardsClient(GameClient):
    allowed_commands=frozenset({'role_getroleinfo','system_getdatabundlever',*REWARD_COMMANDS})
    async def request(self,command,params=None):return await _request(self,command,params)


class DreamTaskRewardsClient(DreamClient):
    allowed_commands=frozenset({'role_getroleinfo','system_getdatabundlever',*REWARD_COMMANDS})
    async def request(self,command,params=None):return await _request(self,command,params)


class DianfengTaskRewardsClient(DianfengClient):
    allowed_commands=frozenset({'role_getroleinfo','system_getdatabundlever',*REWARD_COMMANDS,*SYNC_COMMANDS})
    async def request(self,command,params=None):
        if command=='role_getroleinfo':return await DianfengClient.request(self,command,params)
        if command not in self.allowed_commands:raise GameError('unsupported')
        return await _request(self,command,params)


def rewards_client(credentials):
    provider=credentials.get('sessionProvider') or 'cs'
    if provider not in ('cs','wushuang','dream','dianfeng'):raise GameError('unsupported')
    return (DianfengTaskRewardsClient if provider=='dianfeng' else DreamTaskRewardsClient if provider=='dream' else TaskRewardsClient)(credentials)
