"""Traceable public Legacy tables; a live version match is mandatory."""
from copy import deepcopy
import json
from pathlib import Path

from feature_run import FeatureStop


CONFIG_PATH = Path(__file__).with_name('legacy_draw_config22703.json')


def packaged_legacy_config():
    value = json.loads(CONFIG_PATH.read_text(encoding='utf8'))
    if value.get('provider') != 'dream' or value.get('version') != '22703':
        raise FeatureStop('legacy_config')
    return deepcopy(value)


async def verified_legacy_config(client):
    candidate = packaged_legacy_config()
    body = await client.request('system_getdatabundlever', {'isAudit': False})
    if type(body) is not dict or body.get('dataBundleVer') != candidate['version']:
        raise FeatureStop('legacy_config')
    return candidate['config']
