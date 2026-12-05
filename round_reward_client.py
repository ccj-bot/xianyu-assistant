"""Transport for weekly whole-round reward reads and explicit choices only."""
from copy import deepcopy
import re

from dream_session import DreamClient
from dianfeng_login import DianfengClient
from game_client import GameClient, GameError

COMMANDS = frozenset({'role_getroleinfo', 'activity_get', 'system_getdatabundlever',
                      'activity_claimweekactreward'})


def _claim_params(params):
    if (type(params) is not dict or set(params) != {'typ', 'selectRewardsMap'}
            or type(params['typ']) is not int or params['typ'] not in (1, 2)):
        raise GameError('unsupported_parameters')
    selection = params['selectRewardsMap']
    if type(selection) is not dict or not 1 <= len(selection) <= 100:
        raise GameError('unsupported_parameters')
    seen = set()
    for index, count in selection.items():
        if (not isinstance(index, str) or not re.fullmatch(r'(?:0|[1-9][0-9]?)', index)
                or index in seen or type(count) is not int or not 1 <= count <= 1000):
            raise GameError('unsupported_parameters')
        seen.add(index)
    if sum(selection.values()) > 1000:
        raise GameError('unsupported_parameters')
    return deepcopy(params)


async def _request(client, command, params):
    if command not in COMMANDS:
        raise GameError('unsupported')
    if command == 'role_getroleinfo':
        from session_hub import SessionHub
        expected = SessionHub().role_params(client.credentials)
        if params is not None and (type(params) is not dict or set(params) != set(expected)
                                   or any(type(params[key]) is not type(value) or params[key] != value
                                          for key, value in expected.items())):
            raise GameError('unsupported_parameters')
        base = (DianfengClient if client.credentials.get('sessionProvider')=='dianfeng' else
                DreamClient if client.credentials.get('sessionProvider') == 'dream' else GameClient)
        return await base.request(client, command, expected)
    if type(params) is not dict:
        raise GameError('unsupported_parameters')
    if command == 'activity_get' and params:
        raise GameError('unsupported_parameters')
    if command == 'system_getdatabundlever' and (set(params) != {'isAudit'} or params['isAudit'] is not False):
        raise GameError('unsupported_parameters')
    if command == 'activity_claimweekactreward':
        params = _claim_params(params)
    return await GameClient.request(client, command, params)


class RoundRewardClient(GameClient):
    allowed_commands = COMMANDS

    async def request(self, command, params=None):
        return await _request(self, command, params)


class DreamRoundRewardClient(DreamClient):
    allowed_commands = COMMANDS

    async def request(self, command, params=None):
        return await _request(self, command, params)


class DianfengRoundRewardClient(DianfengClient):
    allowed_commands = COMMANDS

    async def request(self, command, params=None):
        return await _request(self, command, params)


def round_reward_client(credentials):
    provider = credentials.get('sessionProvider')
    if provider is None or provider == '':
        provider = 'cs'
    if not isinstance(provider, str) or provider not in ('cs', 'wushuang', 'dream', 'dianfeng'):
        raise GameError('unsupported')
    return (DianfengRoundRewardClient if provider=='dianfeng' else DreamRoundRewardClient if provider == 'dream' else RoundRewardClient)(credentials)
