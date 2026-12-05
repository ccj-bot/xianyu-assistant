"""Resolve arena protocol metadata from public, provider-specific sources.

No account field is sent over the network. CS uses its public native manifest
and independently audited ticket identity; WS follows its Android-native bundle
descriptor. This resolver supplies no prices, budgets, or activity time rules.
"""
from __future__ import annotations

import asyncio
import base64
from copy import deepcopy
import hashlib
import json
import re
import time
from urllib.parse import urlsplit

import aiohttp

from game_client import GameError, PublicResolver
from login import BASE as CS_BASE
from wushuang_login import CONFIG_URL as WS_CONFIG_URL, VERSION as CLIENT_VERSION, _http_url

MAX_METADATA = 1_000_000
MAX_ASSET = 24 * 1024 * 1024
CACHE_SECONDS = 30
CS_TICKET_ITEM_ID = 1007  # CS APK ItemConf, assets_reference.json:460-465.
_CACHE = {}


def _version(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,120}', value):
        raise GameError('arena_runtime')
    return value


def _positive(value):
    if type(value) is not int or not 0 < value <= 2 ** 53 - 1:
        raise GameError('arena_runtime')
    return value


async def _read_json(session, url, limit, *, method='GET', headers=None):
    url = _http_url(url)
    async with session.request(method, url, headers=headers, allow_redirects=False) as response:
        if response.status != 200:
            raise GameError('arena_runtime')
        raw = bytearray()
        async for part in response.content.iter_chunked(65536):
            raw.extend(part)
            if len(raw) > limit:
                raise GameError('arena_runtime')
        try:
            return json.loads(raw), hashlib.sha256(raw).hexdigest()
        except (ValueError, UnicodeError, RecursionError):
            raise GameError('arena_runtime') from None


def _decode_uuid(value):
    if not isinstance(value, str):
        raise GameError('arena_runtime')
    if re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', value):
        return value
    if not re.fullmatch(r'[0-9a-f]{2}[A-Za-z0-9+/]{20}', value):
        raise GameError('arena_runtime')
    alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/'
    digits = value[:2]
    for offset in range(2, 22, 2):
        first, second = alphabet.index(value[offset]), alphabet.index(value[offset + 1])
        digits += f'{first >> 2:x}{((first & 3) << 2) | (second >> 4):x}{second & 15:x}'
    return '-'.join((digits[:8], digits[8:12], digits[12:16], digits[16:20], digits[20:]))


def _declared_asset(descriptor, bundle_root):
    if (type(descriptor) is not dict or descriptor.get('name') != 'config'
            or descriptor.get('importBase') != 'import' or descriptor.get('packs')):
        raise GameError('arena_runtime')
    paths, types, uuids = descriptor.get('paths'), descriptor.get('types'), descriptor.get('uuids')
    if type(paths) is not dict or not isinstance(types, list) or not isinstance(uuids, list):
        raise GameError('arena_runtime')
    matches = [(key, row) for key, row in paths.items()
               if isinstance(row, list) and len(row) >= 2 and row[0] == 'config']
    if len(matches) != 1:
        raise GameError('arena_runtime')
    key, row = matches[0]
    if (not isinstance(key, str) or not key.isascii() or not key.isdigit()
            or len(key) > 5 or type(row[1]) is not int or not 0 <= row[1] < len(types)
            or types[row[1]] != 'cc.JsonAsset' or not 0 <= int(key) < len(uuids)):
        raise GameError('arena_runtime')
    raw_versions = descriptor.get('versions', {}).get('import')
    if not isinstance(raw_versions, list) or len(raw_versions) % 2:
        raise GameError('arena_runtime')
    versions = {}
    for index in range(0, len(raw_versions), 2):
        raw_key = raw_versions[index]
        if type(raw_key) not in (str, int) or str(raw_key) in versions:
            raise GameError('arena_runtime')
        versions[str(raw_key)] = raw_versions[index + 1]
    asset_id = _decode_uuid(uuids[int(key)])
    version = _version(versions.get(key))
    return bundle_root + '/import/' + asset_id[:2] + '/' + asset_id + '.' + version + '.json'


def _tables(asset):
    pending, candidates, visited = [(asset, 0)], [], 0
    while pending:
        node, depth = pending.pop()
        visited += 1
        if depth > 32 or visited > 100000:
            raise GameError('arena_runtime')
        if type(node) is dict:
            if 'ConstantConf' in node and 'VersionConf' in node:
                candidates.append(node)
            else:
                pending.extend((value, depth + 1) for value in node.values()
                               if isinstance(value, (dict, list)))
        elif isinstance(node, list):
            pending.extend((value, depth + 1) for value in node if isinstance(value, (dict, list)))
    if len(candidates) != 1:
        raise GameError('arena_runtime')
    constants, versions = candidates[0]['ConstantConf'], candidates[0]['VersionConf']
    if type(constants) is not dict or type(versions) is not dict:
        raise GameError('arena_runtime')
    return _positive(versions.get('battleVersion')), _positive(constants.get('arenaEnergy'))


def _cached(key):
    # Every request has already re-read its public metadata. A new advertised
    # version invalidates all older asset candidates for this provider.
    for old_key in list(_CACHE):
        if old_key[0] == key[0] and old_key != key:
            del _CACHE[old_key]
    entry = _CACHE.get(key)
    if entry and time.monotonic() - entry[0] < CACHE_SECONDS:
        return deepcopy(entry[1])
    return None


async def _wushuang(session):
    metadata, _ = await _read_json(session, WS_CONFIG_URL, MAX_METADATA)
    node = metadata.get('androidNative') if type(metadata) is dict else None
    if type(node) is not dict or type(node.get('bundleVers')) is not dict:
        raise GameError('arena_runtime')
    version = _version(node['bundleVers'].get('config'))
    root = _http_url(node.get('cdn'), base=True) + '/remote/config'
    key = ('wushuang', CLIENT_VERSION, version, root)
    value = _cached(key)
    if value is not None:
        return value
    descriptor_url = root + '/config.' + version + '.json'
    descriptor, _ = await _read_json(session, descriptor_url, MAX_METADATA)
    source = _declared_asset(descriptor, root)
    asset, digest = await _read_json(session, source, MAX_ASSET)
    battle_version, ticket_id = _tables(asset)
    value = {'provider': 'wushuang', 'platform': 'androidNative', 'clientVersion': CLIENT_VERSION,
             'battleVersion': battle_version, 'ticketItemId': ticket_id,
             'sourceVersion': version, 'source': source, 'assetSha256': digest,
             'metadataSource': WS_CONFIG_URL, 'descriptorSource': descriptor_url,
             'signatureVerified': False, 'sourceKind': 'public_native_bundle',
             'observedAt': int(time.time())}
    _CACHE[key] = (time.monotonic(), deepcopy(value))
    return value


def _manifest_payload(envelope):
    if (type(envelope) is not dict or not isinstance(envelope.get('payload'), str)
            or not isinstance(envelope.get('signature'), str) or not envelope['signature']):
        raise GameError('arena_runtime')
    payload = envelope['payload']
    if len(payload) > MAX_METADATA:
        raise GameError('arena_runtime')
    try:
        value = json.loads(payload)
    except ValueError:
        try:
            value = json.loads(base64.b64decode(payload, validate=True))
        except (ValueError, UnicodeError):
            raise GameError('arena_runtime') from None
    if type(value) is not dict or type(value.get('bundleVers')) is not dict:
        raise GameError('arena_runtime')
    now_ms = int(time.time() * 1000)
    issued, expires = value.get('issuedAt'), value.get('expiresAt')
    if (type(issued) is not int or type(expires) is not int or issued <= 0
            or issued > now_ms + 60000 or expires <= now_ms or expires <= issued
            or value['bundleVers'].get('codeVersion') != CLIENT_VERSION.removesuffix('-native')):
        raise GameError('arena_runtime')
    return value


async def _chuangshi(session):
    source = CS_BASE + '/login/manifest?_bootstrap=' + str(int(time.time() * 1000))
    envelope, digest = await _read_json(session, source, MAX_METADATA, method='POST',
                                       headers={'X-Native-Manifest': '1'})
    payload = _manifest_payload(envelope)
    battle_version = _positive(payload.get('battleVersion'))
    version = _version(payload.get('dataBundleVer'))
    key = ('cs', CLIENT_VERSION, version, battle_version)
    value = {'provider': 'cs', 'platform': 'native', 'clientVersion': CLIENT_VERSION,
             'battleVersion': battle_version, 'ticketItemId': CS_TICKET_ITEM_ID,
             'ticketSource': 'assets_reference.json:providers.cs.items.1007 (CS APK ItemConf)',
             'sourceVersion': version, 'source': source, 'metadataSource': CS_BASE + '/login/manifest',
             'manifestSha256': digest, 'signatureVerified': False,
             'sourceKind': 'public_native_manifest_and_static_item_identity',
             'observedAt': int(time.time())}
    _cached(key)
    _CACHE[key] = (time.monotonic(), deepcopy(value))
    return value


async def resolve_arena_runtime(credentials, provider):
    """Resolve public metadata; credentials are inspected locally, never sent."""
    if (type(credentials) is not dict or provider not in ('cs', 'wushuang')
            or (credentials.get('sessionProvider') or 'cs') != provider
            or credentials.get('version') != CLIENT_VERSION):
        raise GameError('arena_runtime')
    if provider == 'cs' and credentials.get('url'):
        if (not isinstance(credentials['url'], str)
                or urlsplit(credentials['url']).hostname != urlsplit(CS_BASE).hostname):
            raise GameError('arena_runtime')
    try:
        connector = aiohttp.TCPConnector(resolver=PublicResolver(), use_dns_cache=False)
        async with aiohttp.ClientSession(connector=connector, trust_env=False,
                cookie_jar=aiohttp.DummyCookieJar(), timeout=aiohttp.ClientTimeout(total=20)) as session:
            async with asyncio.timeout(30):
                return await (_chuangshi(session) if provider == 'cs' else _wushuang(session))
    except (aiohttp.ClientError, OSError, asyncio.TimeoutError, ValueError, TypeError, KeyError,
            IndexError, AttributeError, RecursionError, GameError):
        raise GameError('arena_runtime') from None
