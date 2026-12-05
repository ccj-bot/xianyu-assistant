"""Native account cultivation commands for CS, WS and DF.

No store, purchase, merge, reset, pearl skill or Dream commands are exposed.
"""
from copy import deepcopy
import aiohttp
from game_client import GameClient, GameError
from dianfeng_login import DianfengClient

READS = {'role_getroleinfo', 'system_getdatabundlever'}
FIELDS = {
    'equipment_quench': {'heroId', 'part', 'quenches', 'quenchId', 'skipOrange', 'seed'},
    'equipment_confirm': {'heroId', 'part', 'quenches', 'quenchId'},
    'equipment_updatequenchlock': {'heroId', 'part', 'slot', 'isLocked'},
    'pet_useexpitem': {'slotUId', 'isOneClick'},
    'pet_upgradestar': {'slotUId'},
    'pet_load': {'slotUId'},
    'pet_quench': {'slotUId', 'quenches', 'skipOrange', 'seed', 'quenchId'},
    'pet_quenchconfirm': {'slotUId', 'quenches', 'quenchId'},
    'pet_lockquench': {'slotUId', 'slot', 'isLocked'},
    'hero_heroupgradestar': {'heroId'},
    'lordweapon_upgradeactiveskilllevel': {'weaponId'},
    'lordweapon_upgradepassiveskilllevel': {'weaponId', 'skillId'},
    'artifact_upgradestar': {'heroId', 'itemId'},
    'artifact_load': {'heroId', 'itemId', 'targetHeroId', 'pearlId'},
    'artifact_unload': {'heroId'},
    'pearl_quench': {'heroId', 'artifactId', 'pearlId', 'tmpSlot', 'seed'},
    'pearl_confirm': {'artifactId', 'pearlId', 'tmpSlot'},
    'pearl_replace': {'pearlId'},
}
COMMANDS = frozenset(READS | FIELDS.keys())


def validate(command, params, credentials):
    if command not in COMMANDS:
        raise GameError('unsupported')
    if type(params) is not dict:
        raise GameError('unsupported_parameters')
    if command == 'role_getroleinfo':
        expected = credentials.get('roleParams')
        valid = type(expected) is dict and params == expected and all(type(params[k]) is type(v) for k,v in expected.items())
    elif command == 'system_getdatabundlever':
        valid = params == {'isAudit': False} and params['isAudit'] is False
    else:
        valid = set(params) == FIELDS[command]
        for key, value in params.items():
            if key in ('isOneClick', 'isLocked', 'skipOrange'):
                valid = valid and type(value) is bool
            elif key == 'slotUId':
                valid = (valid and type(value) is dict and set(value) == {'slot','uId'}
                    and type(value['slot']) is int and -1 <= value['slot'] <= 255
                    and type(value['uId']) is str and 0 < len(value['uId']) <= 128)
            elif key in ('quenches', 'tmpSlot'):
                valid = valid and type(value) is dict and len(value) <= 32
            else:
                valid = valid and type(value) is int and -(2**63) <= value < 2**64
    if not valid:
        raise GameError('unsupported_parameters')


async def _request(client, command, params):
    validate(command, params, client.credentials)
    if command == 'role_getroleinfo' and client.credentials['sessionProvider'] == 'dianfeng':
        return await DianfengClient.request(client, command, params)
    return await GameClient.request(client, command, deepcopy(params))


class GrowthSession:
    async def __aenter__(self):
        try:return await super().__aenter__()
        except aiohttp.WSServerHandshakeError as exc:
            # Normalize an expired saved token before any game write; the
            # Runner can refresh normal login once without leaking the URL.
            raise GameError('authentication' if exc.status in (401,403) else 'handshake') from None


class GrowthClient(GrowthSession,GameClient):
    allowed_commands = COMMANDS
    async def request(self, command, params=None):
        return await _request(self, command, params)


class DianfengGrowthClient(GrowthSession,DianfengClient):
    allowed_commands = COMMANDS
    async def request(self, command, params=None):
        return await _request(self, command, params)


def growth_client(credentials):
    provider = credentials.get('sessionProvider')
    if provider not in ('cs', 'wushuang', 'dianfeng'):
        raise GameError('unsupported')
    return (DianfengGrowthClient if provider == 'dianfeng' else GrowthClient)(credentials)
