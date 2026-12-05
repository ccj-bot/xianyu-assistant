"""Pinned Dream22703 inventory-growth tables and live version binding."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path

from game_client import GameError


CONFIG_PATH = Path(__file__).with_name('bootstrap_config22703.json')
CONFIG_SHA256 = '572e9ed01d57a6e3c70f06103881a5f8afee239793416d7940ff52ad57059e48'


def packaged_bootstrap_config():
    raw = CONFIG_PATH.read_bytes()
    if hashlib.sha256(raw).hexdigest() != CONFIG_SHA256:
        raise GameError('bootstrap_config')
    value = json.loads(raw.decode('utf8'))
    config = value.get('config')
    if (value.get('provider') != 'dream' or value.get('version') != '22703'
            or type(config) is not dict or config.get('provider') != 'dream'
            or config.get('version') != '22703'
            or len(config.get('lordCosts', [])) != 6001
            or len(config.get('heroCosts', [])) != 6001
            or type(config.get('heroCostPerLevelAdjustment')) is not int
            or config.get('heroCostPerLevelAdjustment') != 128
            or len(config.get('equipmentCosts', [])) != 4001):
        raise GameError('bootstrap_config')
    return deepcopy(config)


async def verified_bootstrap_config(client):
    """No candidate table is executable until this connection reports 22703."""
    if getattr(client, 'credentials', {}).get('sessionProvider') != 'dream':
        raise GameError('bootstrap_config')
    config = packaged_bootstrap_config()
    reply = await client.request('system_getdatabundlever', {'isAudit': False})
    if type(reply) is not dict or reply.get('dataBundleVer') != config['version']:
        raise GameError('bootstrap_config')
    return config
