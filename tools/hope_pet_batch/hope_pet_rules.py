"""Validate the public configuration used by the Hope starter and first pack."""
import asyncio
import hashlib
import json
import re

import aiohttp

from hope_direct import DirectError, ORIGIN, report, response

VERSION_URL = ORIGIN + '/__proxy/30001/data/version.json'
RULES_VERSION = 'salt_1796181361'
RULES_DIGEST = 'f702103e1c4f90da2c891e93aacc863ffb7d0db3e60acee6f6931e385f69ff59'
_ROWS = dict(ItemConf=(39001, 37022, 37013, 20020, 20024, 20025, 20026, 20027, 20028),
             PackConf=(212, 218, 224, 225), PetLevelConf=(1,), MerchandiseConf=(6,))
_colors = {}


def rule_digest(config):
    selected = {table: {str(key): config[table][str(key)] for key in keys}
                for table, keys in _ROWS.items()}
    selected.update({table: config[table] for table in ('PetConf', 'PetColorConf', 'PetConstant')})
    selected['MerchandiseConf']['6'] = {
        key: value for key, value in selected['MerchandiseConf']['6'].items() if key != 'rank'
    }
    canonical = json.dumps(selected, sort_keys=True, separators=(',', ':'), ensure_ascii=True)
    return hashlib.sha256(canonical.encode('ascii')).hexdigest()


async def check_rules(session, *, need_colors=False):
    manifest = await response(session, 'GET', VERSION_URL)
    version = manifest.get('version') if isinstance(manifest, dict) else None
    if not isinstance(version, str) or not re.fullmatch(r'salt_[0-9]{10}', version):
        raise DirectError('pet_rules_need_refresh')
    if version == RULES_VERSION and not need_colors:
        return version, None
    if version not in _colors:
        url = f'{ORIGIN}/__proxy/30001/data/{version}/config.json'
        raw = bytearray()
        try:
            async with session.get(url, allow_redirects=False,
                                   timeout=aiohttp.ClientTimeout(total=65)) as reply:
                if reply.status != 200:
                    raise DirectError('config_http')
                async for part in reply.content.iter_chunked(262144):
                    raw.extend(part)
                    if len(raw) > 50_000_000:
                        raise DirectError('config_too_large')
        except (aiohttp.ClientError, OSError, asyncio.TimeoutError):
            raise DirectError('config_transport') from None
        try:
            config = json.loads(raw)
            config = config.get('data', config)
            if rule_digest(config) != RULES_DIGEST:
                report('pet_rules_changed', version=version)
                raise DirectError('pet_rules_need_refresh')
            colors = {int(key): int(row['color']) for key, row in config['PetConf'].items()}
        except (ValueError, KeyError, TypeError, AttributeError):
            raise DirectError('config_shape') from None
        _colors[version] = colors
        report('pet_rules_verified', version=version)
    return version, _colors[version] if need_colors else None
