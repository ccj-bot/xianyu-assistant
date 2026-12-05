"""无双 normal login, based on its public Android 2.50.3 client.

Public discovery was checked against the live CDN. Authenticated compatibility
has NOT been established by that check; the tests use a local HTTP fixture.
No game password or first-stage token is retained in returned credentials.
"""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict, dataclass
import ipaddress
import json
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, urlsplit, urlunsplit
import uuid

import aiohttp

from game_client import GameError, PublicResolver
from protocol import ProtocolError, decode, wire_decode, wire_encode
from account_onboarding import (parse_existing_roles, response_body,
                                select_existing_role)


CONFIG_URL = 'https://new-xy.oss-cn-shanghai.aliyuncs.com/server_config.json'
VERSION = '2.50.3-native'
MAX_HTTP_BYTES = 2_000_000


def _http_url(value, *, base=False):
    """Validate public HTTP endpoints before passing any credential to them."""
    if not isinstance(value, str) or not value or len(value) > 4096:
        raise GameError('endpoint')
    try:
        url = urlsplit(value)
        if (url.scheme not in ('http', 'https') or not url.hostname
                or url.username or url.password or url.fragment
                or not 1 <= (url.port or (443 if url.scheme == 'https' else 80)) <= 65535):
            raise ValueError()
        if any(c.isspace() or ord(c) < 32 for c in value):
            raise ValueError()
        try:
            address = ipaddress.ip_address(url.hostname)
        except ValueError:
            address = None
        if address is not None and not address.is_global:
            raise ValueError()
        if url.hostname.lower() == 'localhost' or url.hostname.lower().endswith('.localhost'):
            raise ValueError()
        if base and (url.path not in ('', '/') or url.query):
            raise ValueError()
        if any(k.lower() in ('account', 'password', 'token') for k in parse_qs(url.query)):
            raise ValueError()
    except (TypeError, ValueError):
        raise GameError('endpoint') from None
    return value.rstrip('/') if base else value


def _server_id(value):
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise GameError('protocol')
    text = str(value)
    if not text.isascii() or not text.isdecimal() or not 0 < int(text) < 2 ** 53:
        raise GameError('protocol')
    return int(text)


@dataclass(frozen=True)
class Zone:
    id: int
    name: str
    addr: str
    authUrl: str
    payUrl: str
    avatarCdn: str = ''

    def public(self):
        return asdict(self)


def parse_zones(payload):
    """Match the client's required per-zone fields; never use a global auth URL."""
    rows = payload if isinstance(payload, list) else payload.get('list') if isinstance(payload, dict) else None
    if not isinstance(rows, list) or len(rows) > 1000:
        raise GameError('protocol')
    result = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        if (row.get('server_id') is None or not row.get('server_addr')
                or not row.get('authUrl') or not row.get('payUrl')):
            continue
        try:
            sid = _server_id(row['server_id'])
            zone = Zone(sid, str(row.get('zone_name') or ('服务器 ' + str(sid)))[:160],
                        _http_url(row['server_addr'], base=True),
                        _http_url(row['authUrl']), _http_url(row['payUrl']),
                        _http_url(row['avatarCdn'], base=True) if row.get('avatarCdn') else '')
        except GameError:
            continue
        if sid in result and result[sid] != zone:
            raise GameError('zone_conflict')
        result[sid] = zone
    if not result:
        raise GameError('zones_unavailable')
    return list(result.values())


def signed_info(response):
    """Preserve the exact four-key signature dictionary returned by wx/login."""
    if not isinstance(response, dict):
        raise GameError('protocol')
    if not isinstance(response.get('meta'), dict):
        raise GameError('protocol')
    if response['meta'].get('errCode') != 0:
        raise GameError('login_rejected')
    body = response.get('data')
    if not isinstance(body, dict):
        raise GameError('protocol')
    if not isinstance(body.get('sign'), str) or not 1 <= len(body['sign']) <= 4096:
        raise GameError('protocol')
    for key in ('time', 'uniqueId'):
        if (isinstance(body.get(key), bool) or not isinstance(body.get(key), (str, int))
                or len(str(body[key])) > 256 or str(body[key]) == ''):
            raise GameError('protocol')
    captcha = body.get('captcha_token') or ''
    if not isinstance(captcha, str) or len(captcha) > 4096:
        raise GameError('protocol')
    return {'captcha_token': captcha, 'time': body['time'],
            'uniqueId': body['uniqueId'], 'sign': body['sign']}


def select_existing_server(response, zone_id, requested=None):
    """Compatibility wrapper using the same role validation as normal login."""
    body = response_body(response)
    return select_existing_role(response, body.get('recommendId') or zone_id,
                                server_id=requested, fallback_server_id=zone_id)['serverId']


def role_params(credentials=None):
    return {'platform': 'hortor', 'platformExt': 'h5', 'inviteUid': 0,
            'clientVersion': (credentials or {}).get('version', VERSION), 'scene': ''}


class WushuangLogin:
    def __init__(self, *, config_url=CONFIG_URL, connector_factory: Callable | None = None):
        self.config_url = _http_url(config_url)
        # A custom connector is for the isolated HTTP test fixture. Production
        # resolution rejects private/loopback addresses just like GameClient.
        self.connector_factory = connector_factory

    def _session(self):
        connector = (self.connector_factory() if self.connector_factory else
                     aiohttp.TCPConnector(resolver=PublicResolver(), use_dns_cache=False))
        return aiohttp.ClientSession(connector=connector,
                    timeout=aiohttp.ClientTimeout(total=18), trust_env=False)

    async def _request(self, session, method, url, *, binary=False, **kwargs):
        _http_url(url)
        try:
            async with session.request(method, url, allow_redirects=False, **kwargs) as response:
                if response.status != 200:
                    raise GameError('network')
                chunks, size = [], 0
                async for chunk in response.content.iter_chunked(65536):
                    size += len(chunk)
                    if size > MAX_HTTP_BYTES:
                        raise GameError('protocol')
                    chunks.append(chunk)
                raw = b''.join(chunks)
                try:
                    return wire_decode(raw) if binary else json.loads(raw)
                except (ValueError, UnicodeError, ProtocolError):
                    raise GameError('protocol') from None
        except (aiohttp.ClientError, OSError, asyncio.TimeoutError):
            # aiohttp exception text can contain a password-bearing GET URL.
            raise GameError('network') from None

    async def _discover(self, session):
        config = await self._request(session, 'GET', self.config_url)
        node = config.get('androidNative') if isinstance(config, dict) else None
        if not isinstance(node, dict) or not node.get('cdn'):
            raise GameError('protocol')
        candidates = [node['cdn']]
        if isinstance(node.get('cdnList'), list):
            candidates.extend(node['cdnList'])
        candidates = list(dict.fromkeys(_http_url(url, base=True) for url in candidates))
        if len(candidates) > 10:
            raise GameError('protocol')
        versions = node.get('bundleVers', {})
        if not isinstance(versions, dict):
            raise GameError('protocol')
        for cdn in candidates:
            try:
                zones = parse_zones(await self._request(session, 'GET', cdn + '/serverlist.json'))
            except GameError as exc:
                if exc.kind not in ('network', 'zones_unavailable'):
                    raise
            else:
                return {'configUrl': self.config_url, 'cdn': cdn,
                        'bundleVersions': {key: value for key, value in versions.items()
                                           if key in ('launcher', 'game', 'TEST_REMOTE_MODULE', 'codeVersion')},
                        'zones': zones}
        raise GameError('zones_unavailable')

    async def discover(self):
        """Public configuration only. Does not log in or connect to any account."""
        async with self._session() as session:
            discovery = await self._discover(session)
        return {**discovery, 'zones': [zone.public() for zone in discovery['zones']]}

    async def _roles(self, session, base, info):
        return await self._request(session, 'POST', base + '/login/serverlist',
                    json={'platform': 'hortor', 'platformExt': 'h5',
                          'info': json.dumps(info, ensure_ascii=False, separators=(',', ':'))})

    async def _begin_login(self, session, username, password, zone_id):
        """Authenticate against the chosen zone; never retain its password."""
        if (not isinstance(username, str) or not username or len(username) > 64
                or not isinstance(password, str) or not password or len(password) > 128):
            raise ValueError('请填写无双账号和密码')
        selected = _server_id(zone_id)
        discovery = await self._discover(session)
        zone = next((zone for zone in discovery['zones'] if zone.id == selected), None)
        if zone is None:
            raise GameError('zone_unavailable')
        external = await self._request(session, 'GET', zone.authUrl,
                     params={'account': username, 'password': password})
        if (not isinstance(external, dict) or type(external.get('status')) is not int
                or external['status'] != 1):
            raise GameError('login_rejected')
        token = external.get('token')
        uid = external.get('user_id')
        if (not isinstance(token, str) or not token or len(token) > 16000
                or isinstance(uid, bool) or not isinstance(uid, (str, int))
                or not str(uid) or len(str(uid)) > 256):
            raise GameError('protocol')
        info = signed_info(await self._request(session, 'POST',
                        zone.addr + '/gc/publisherapp/wx/login', json={
                            'username': username, 'password': '', 'channel': 'h5web',
                            'captcha_token': '', 'token': token, 'userId': str(uid)}))
        base = urlsplit(zone.addr)
        credentials = {'url': urlunsplit(('wss' if base.scheme == 'https' else 'ws',
                                        base.netloc, '/agent', '', '')),
            'roleToken': '', 'encoding': 'lx', 'version': VERSION,
            'connVer': 0, 'frameSize': 0, 'extras': {'lang': 'chinese'}, 'signing': False,
            'auth': info, 'serverId': zone.id, 'deviceId': uuid.uuid4().hex,
            'sessionProvider': 'wushuang', 'baseUrl': zone.addr, 'zoneId': zone.id, 'zoneName': zone.name,
            'roleParams': role_params()}
        return credentials

    async def discover_roles(self, username, password, zone_id):
        async with self._session() as session:
            credentials = await self._begin_login(session, username, password, zone_id)
            reply = await self._roles(session, credentials['baseUrl'], credentials['auth'])
            return {'roles': parse_existing_roles(reply), 'zoneId': credentials['zoneId'],
                    'defaultServerId': response_body(reply).get('recommendId') or credentials['zoneId']}

    async def login(self, username, password, zone_id, server_id=None, *, role_id=None):
        async with self._session() as session:
            credentials = await self._begin_login(session, username, password, zone_id)
            reply = await self._roles(session, credentials['baseUrl'], credentials['auth'])
            default = response_body(reply).get('recommendId') or credentials['zoneId']
            selected = select_existing_role(reply, default, server_id=server_id, role_id=role_id,
                                            fallback_server_id=credentials['zoneId'])
            credentials.update(serverId=selected['serverId'], expectedRoleId=selected['roleId'],
                               authDefaultServerId=credentials['zoneId'])
            return await self._refresh(session, credentials)

    async def _refresh(self, session, credentials):
        params = {'platform': 'hortor', 'oriPlatform': '', 'platformExt': 'h5',
                  'info': json.dumps(credentials['auth'], ensure_ascii=False, separators=(',', ':')),
                  'serverId': credentials['serverId'], 'scene': 0, 'referrerInfo': '',
                  'deviceUniqueId': credentials['deviceId']}
        result = await self._request(session, 'POST', credentials['baseUrl'] + '/login/authuser',
                        binary=True, data=wire_encode(params, 'lx'),
                        headers={'Content-Type': 'application/octet-stream', 'O4e-Encoding': 'lx'})
        if not isinstance(result, dict):
            raise GameError('protocol')
        if result.get('code', 0) != 0:
            raise GameError('authentication')
        body = result.get('body')
        if isinstance(body, bytes):
            try:
                body = decode(body)
            except ProtocolError:
                raise GameError('protocol') from None
        if (not isinstance(body, dict) or not isinstance(body.get('roleToken'), str)
                or not body['roleToken'] or len(body['roleToken']) > 16000):
            raise GameError('protocol')
        # This endpoint's roleId can differ from both serverlist and the actual
        # WS role. Preserve the selection and verify the WS role before marking
        # the account verified or proceeding with any game task.
        return {**credentials, 'roleToken': body['roleToken']}

    async def refresh(self, credentials):
        """Refresh signed normal auth without keeping or replaying a password."""
        if credentials.get('sessionProvider') != 'wushuang':
            raise GameError('unsupported')
        async with self._session() as session:
            discovery = await self._discover(session)
            zone = next((zone for zone in discovery['zones'] if zone.id == credentials.get('zoneId')), None)
            # Moving an existing signature to a newly advertised origin needs
            # a fresh normal login; never silently forward it after a route change.
            if zone is None or zone.addr != credentials.get('baseUrl'):
                raise GameError('zone_changed')
            selected = select_existing_role(await self._roles(session, zone.addr, credentials['auth']),
                        zone.id, server_id=credentials['serverId'], role_id=credentials.get('expectedRoleId'))
            credentials = {**credentials, 'expectedRoleId': selected['roleId']}
            return await self._refresh(session, credentials)


async def _main(args):
    result = await WushuangLogin().discover()
    if args.output:
        Path(args.output).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf8')
    # ASCII JSON also renders correctly in Windows consoles with a legacy code page.
    print(json.dumps(result, ensure_ascii=True, indent=2))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='无双公开区服查询，不连接游戏账号')
    parser.add_argument('--list-zones', action='store_true', required=True)
    parser.add_argument('--output', help='保存公开配置的 JSON 路径')
    asyncio.run(_main(parser.parse_args()))
