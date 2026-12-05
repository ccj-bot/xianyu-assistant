"""Dream-only, inventory-only growth transport; no combat or purchasing API."""
from copy import deepcopy

from dream_session import DreamClient, role_params
from game_client import GameClient, GameError


TANKS = (111, 113, 115, 117, 204)
COMMANDS = frozenset({
    'role_getroleinfo', 'system_getdatabundlever', 'lordweapon_get',
    'item_openpack', 'hero_lordupgradelevel', 'hero_lordupgradeorder',
    'hero_synthetic', 'hero_heroupgradestar', 'hero_gointobattle',
    'hero_heroupgradelevel', 'hero_heroupgradeorder',
    'lordweapon_unlock', 'lordweapon_changedefaultweapon',
    'lordweapon_upgradeactiveskilllevel', 'lordweapon_upgradepassiveskilllevel',
    'equipment_batchupgradelevel',
})


def _same(actual, expected):
    if type(actual) is not type(expected):
        return False
    if type(expected) is dict:
        return set(actual) == set(expected) and all(_same(actual[k], v) for k, v in expected.items())
    return actual == expected


def validate_growth_command(command, params):
    """Validate the complete native body before any transport call."""
    if type(command) is not str or command not in COMMANDS:
        raise GameError('unsupported')
    if type(params) is not dict:
        raise GameError('unsupported_parameters')
    valid = False
    if command == 'role_getroleinfo':
        return  # The owning client's exact provider-specific body is checked below.
    if command == 'system_getdatabundlever':
        valid = _same(params, {'isAudit': False})
    elif command in ('lordweapon_get', 'hero_lordupgradeorder'):
        valid = params == {}
    elif command == 'item_openpack':
        pack, count, index = (params.get(k) for k in ('itemId', 'number', 'index'))
        choices = {3001: (0,), 3008: (0,), 3009: (0,),
                   3201: (10, 12, 14, 16), 3302: (3,)}
        valid = (set(params) == {'itemId', 'number', 'index'}
                 and all(type(v) is int for v in params.values())
                 and pack in choices and index in choices[pack]
                 and 1 <= count <= 999)
    elif command == 'hero_lordupgradelevel':
        valid = (set(params) == {'upgradeNum'} and type(params['upgradeNum']) is int
                 and 1 <= params['upgradeNum'] <= 50)
    elif command == 'hero_synthetic':
        valid = (set(params) == {'itemId'} and type(params['itemId']) is int
                 and params['itemId'] in TANKS)
    elif command == 'hero_gointobattle':
        slot, hero = params.get('slot'), params.get('heroId')
        valid = (set(params) == {'slot', 'heroId'} and type(slot) is int
                 and 0 <= slot < 5 and type(hero) is int and hero == TANKS[slot])
    elif command in ('hero_heroupgradestar', 'hero_heroupgradeorder',
                     'equipment_batchupgradelevel', 'hero_heroupgradelevel'):
        keys = {'heroId', 'upgradeNum'} if command.endswith('upgradelevel') and command.startswith('hero_') else {'heroId'}
        valid = (set(params) == keys and type(params.get('heroId')) is int
                 and params['heroId'] in TANKS
                 and ('upgradeNum' not in keys or (type(params['upgradeNum']) is int
                                                   and 1 <= params['upgradeNum'] <= 50)))
    elif command.startswith('lordweapon_'):
        keys = {'weaponId', 'skillId'} if command.endswith('passiveskilllevel') else {'weaponId'}
        valid = (set(params) == keys and type(params.get('weaponId')) is int
                 and params['weaponId'] == 1
                 and ('skillId' not in keys or (type(params['skillId']) is int
                                               and 1 <= params['skillId'] <= 4)))
    if not valid:
        raise GameError('unsupported_parameters')


class DreamBootstrapClient(DreamClient):
    allowed_commands = COMMANDS

    async def request(self, command, params=None):
        if self.credentials.get('sessionProvider') != 'dream':
            raise GameError('unsupported')
        validate_growth_command(command, params)
        if command == 'role_getroleinfo' and not _same(params, role_params(self.credentials)):
            raise GameError('unsupported_parameters')
        if command == 'role_getroleinfo':
            # Preserve DreamClient's independent selected-role identity check.
            return await super().request(command, deepcopy(params))
        return await GameClient.request(self, command, deepcopy(params))


def bootstrap_client(credentials):
    if type(credentials) is not dict or credentials.get('sessionProvider') != 'dream':
        raise GameError('unsupported')
    return DreamBootstrapClient(credentials)
