"""Check reward tables against this connection's actual game data version."""
from copy import deepcopy
import json
from pathlib import Path
from urllib.parse import urlsplit
import asyncio
import aiohttp
from game_client import GameError

CARD_CONFIG_FILE=Path(__file__).resolve().with_name('card_reward_configs.json')
DAILY_CONFIG_FILE=Path(__file__).resolve().with_name('daily_reward_configs.json')


def packaged_card_candidate(provider, server_id):
    """A public versioned table candidate still needs live version validation."""
    return packaged_candidate(CARD_CONFIG_FILE, provider, server_id)


def packaged_daily_candidate(provider, server_id):
    return packaged_candidate(DAILY_CONFIG_FILE, provider, server_id)


def packaged_candidate(path, provider, server_id):
    if not isinstance(provider,str) or type(server_id) is not int:return None
    try:
        if path.stat().st_size>1024*1024:return None
        value=json.loads(path.read_text(encoding='utf8'))
        configs=value.get('configurations') if isinstance(value,dict) else None
        if not isinstance(configs,list):return None
        matches=[row for row in configs if isinstance(row,dict) and row.get('provider')==provider
                 and type(row.get('serverId')) is int and row['serverId']==server_id]
        if not matches and provider == 'dianfeng':
            matches=[row for row in configs if isinstance(row,dict) and row.get('provider')==provider
                     and 'serverId' not in row and row.get('versionAuthority')=='login_manifest']
        if len(matches)!=1:return None
        result=deepcopy(matches[0])
        if provider=='dianfeng' and 'serverId' not in result:
            result['serverId']=server_id
        return result
    except (OSError,ValueError):
        return None


async def _verify_manifest(config, provider, client):
    """DF's native RemoteConfigs resolves the login manifest before WS data ver.

    Some DF realms still return an older system_getdatabundlever. Require the
    selected connection's own public manifest and the exact table CDN/version.
    Other providers keep their existing WS version validation.
    """
    credentials=getattr(client,'credentials',{})
    if (provider!='dianfeng' or credentials.get('sessionProvider')!='dianfeng'
            or not callable(getattr(client,'config_manifest',None))):
        return False
    try:
        manifest=await client.config_manifest()
        if not isinstance(manifest,dict):return False
        version=manifest.get('dataBundleVer')
        nested=manifest.get('config',{})
        if not isinstance(nested,dict):return False
        nested_version=nested.get('dataBundleVer')
        if nested_version is not None and version!=nested_version:return False
        cdn=manifest.get('cdnUrl')
        if not isinstance(cdn,str):return False
        source=urlsplit(config['source'])
        origin=urlsplit(cdn)
        if (origin.scheme not in ('http','https') or not origin.hostname or origin.username
                or origin.password or origin.query or origin.fragment):return False
        return (version==config['version'] and source.scheme==origin.scheme
                and source.netloc==origin.netloc
                and source.path==origin.path.rstrip('/')+'/data/'+version+'/config.json'
                and not source.query and not source.fragment and not source.username and not source.password)
    except (GameError,aiohttp.ClientError,OSError,asyncio.TimeoutError,ValueError,TypeError):
        return False


async def verify_runtime_config(candidate, provider, server_id, client):
    if not isinstance(candidate, dict):
        return None
    config = deepcopy(candidate)
    if config.get('current') is not True:
        return config
    version = config.get('version')
    if (config.get('provider') != provider or not isinstance(version, str)
            or not version or len(version) > 128
            or not isinstance(config.get('source'), str) or not config['source'].strip()
            or ('serverId' in config and (type(config['serverId']) is not int
                                         or config['serverId'] != server_id))):
        config['current'] = False
        return config
    authority=config.get('versionAuthority','system_getdatabundlever')
    if authority=='login_manifest':
        config['current']=await _verify_manifest(config,provider,client)
        return config
    if authority!='system_getdatabundlever':
        config['current']=False
        return config
    try:
        body = await client.request('system_getdatabundlever', {'isAudit': False})
    except GameError as error:
        if error.kind not in ('rejected', 'unsupported'):
            raise
        config['current'] = False
        return config
    if not isinstance(body, dict) or body.get('dataBundleVer') != version:
        config['current'] = False
    return config
