"""Prepared 梦想 normal login and read-only sessions; not live-account verified.

Sources: public player-auth frontend, hot-update 607's advertised main bundle,
and the installed client's LoginManager. Never imports or executes mx.js.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import secrets
import time
from urllib.parse import urlsplit, urlunsplit
import uuid

import aiohttp

from game_client import GameClient, GameError, PublicResolver, normalize_session
from protocol import MAX_BYTES, ProtocolError, decode, wire_decode, wire_encode
from account_onboarding import parse_existing_roles, select_existing_role, verify_selected_role

AUTH_BASE = 'http://202.189.8.250:29999'
APK_VERSION = '1.11.0'
# GAME_VERSION fallback in the main bundle advertised by hot-update 607.
# It is not the APK version, CODE_VERSION, or hot-update manifest version.
CLIENT_VERSION = '202607141130'
MAX_HTTP_BYTES = 2_000_000


def _id(value):
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise GameError('protocol')
    value = str(value)
    if not value.isascii() or not value.isdecimal() or not 0 < int(value) < 2 ** 53:
        raise GameError('protocol')
    return int(value)


def _base(value):
    if not isinstance(value, str) or not value or len(value) > 2048:
        raise GameError('endpoint')
    try:
        u = urlsplit(value)
        if (u.scheme not in ('http', 'https') or not u.hostname or u.username or u.password
                or u.path not in ('', '/') or u.query or u.fragment
                or not 0 < (u.port or (443 if u.scheme == 'https' else 80)) < 65536
                or any(c.isspace() or ord(c) < 32 for c in value)):
            raise ValueError()
        try:
            ip = ipaddress.ip_address(u.hostname)
        except ValueError:
            ip = None
        if ip is not None and not ip.is_global:
            raise ValueError()
        if u.hostname.lower() == 'localhost' or u.hostname.lower().endswith('.localhost'):
            raise ValueError()
    except (TypeError, ValueError):
        raise GameError('endpoint') from None
    return value.rstrip('/')


def parse_regions(response):
    if (not isinstance(response, dict) or response.get('success') is not True
            or not isinstance(response.get('list'), list) or len(response['list']) > 1000):
        raise GameError('protocol')
    regions = {}
    for row in response['list']:
        if not isinstance(row, dict):
            continue
        try:
            sid, rid = _id(row['serverId']), _id(row['regionId'])
            base = _base(row['serverUrl'])
            parts = urlsplit(base)
            port = parts.port or (443 if parts.scheme == 'https' else 80)
            # Current public rows include these; mismatches must not silently
            # redirect a selected region to a different server.
            if str(row['ip']) != parts.hostname or _id(row['port']) != port:
                raise GameError('protocol')
            region = {'serverId': sid, 'regionId': rid, 'serverUrl': base,
                      'ip': parts.hostname, 'port': port,
                      'region': str(row.get('region') or row.get('serverName') or sid)[:160],
                      'serverName': str(row.get('serverName') or sid)[:160],
                      'groupName': str(row.get('groupName') or '')[:160],
                      'status': str(row.get('status') or ''), 'isLatest': row.get('isLatest') is True}
        except (KeyError, GameError):
            continue
        if rid in regions and regions[rid] != region:
            raise GameError('zone_conflict')
        regions[rid] = region
    if not regions:
        raise GameError('zones_unavailable')
    return list(regions.values())


def role_params(credentials=None):
    return {'platform': 'hortor', 'platformExt': 'mix', 'inviteUid': 0,
            'clientVersion': (credentials or {}).get('clientVersion', CLIENT_VERSION), 'scene': ''}


def prepare_session(data):
    """Normalize a user-authorized session without losing the dream signature.

    The main app's generic normalize_session only recognizes the input string
    'dream-v1'. Returned game credentials hold the internal boolean True.
    """
    credentials, fingerprint = normalize_session({**data, 'encoding': 'x', 'signing': 'dream-v1',
                                      'version': data.get('version') or CLIENT_VERSION})
    if (credentials['encoding'] != 'x' or credentials['connVer'] != 0
            or credentials['frameSize'] != 0
            or any(key != 'lang' for key in credentials.get('extras', {}))):
        raise GameError('unsupported')
    credentials.update({'sessionProvider': 'dream', 'clientVersion': data.get('clientVersion') or CLIENT_VERSION,
                        'roleParams': role_params(data), 'signing': True})
    return credentials, fingerprint


def _body(response):
    if not isinstance(response, dict):
        raise GameError('protocol')
    if response.get('code', 0) != 0:
        raise GameError('authentication')
    body = response.get('body')
    if isinstance(body, bytes):
        try:
            body = decode(body)
        except ProtocolError:
            raise GameError('protocol') from None
    if not isinstance(body, dict):
        raise GameError('protocol')
    return body


class DreamLogin:
    def __init__(self, *, auth_base=AUTH_BASE, connector_factory=None):
        self.auth_base = _base(auth_base)
        self.connector_factory = connector_factory

    def _session(self):
        connector = (self.connector_factory() if self.connector_factory else
                     aiohttp.TCPConnector(resolver=PublicResolver(), use_dns_cache=False))
        return aiohttp.ClientSession(connector=connector,
                    timeout=aiohttp.ClientTimeout(total=18), trust_env=False)

    async def _request(self, session, method, url, *, rpc=False, **kwargs):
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
                    return wire_decode(raw) if rpc else json.loads(raw)
                except (ValueError, UnicodeError, ProtocolError):
                    raise GameError('protocol') from None
        except (aiohttp.ClientError, OSError, asyncio.TimeoutError):
            # Never expose request content or credential-bearing exceptions.
            raise GameError('network') from None

    async def _rpc(self, session, base, path, params):
        return await self._request(session, 'POST', _base(base) + path, rpc=True,
                    data=wire_encode(params, 'lx'),
                    headers={'Content-Type': 'application/octet-stream', 'O4e-Encoding': 'lx'})

    async def _discover(self, session):
        version = await self._request(session, 'GET', self.auth_base + '/player-auth/api/version',
                                      params={'apkVersion': APK_VERSION})
        if not isinstance(version, dict) or version.get('success') is not True:
            raise GameError('client_version')
        regions = parse_regions(await self._request(session, 'GET',
                                      self.auth_base + '/player-auth/api/regions'))
        return {'authBase': self.auth_base, 'apkVersion': APK_VERSION,
                'minimumApkVersion': version.get('minimumApkVersion'), 'regions': regions,
                'authenticatedCompatibility': 'unverified'}

    async def discover(self):
        """Public routes/version only; no account, CAPTCHA, or game connection."""
        async with self._session() as session:
            return await self._discover(session)

    async def _roles(self, session, credentials):
        return await self._rpc(session, credentials['baseUrl'], '/login/serverlist', {
            'platform': 'hortor', 'oriPlatform': '', 'platformExt': 'mix',
            'info': json.dumps(credentials['auth'], ensure_ascii=False, separators=(',', ':')), 'areaId': 0})

    async def _begin_login(self, session, username, password, region_id):
        """Prepare transient normal auth; callers must check existing roles."""
        if (not isinstance(username, str) or not username or len(username) > 64
                or not isinstance(password, str) or not password or len(password) > 128):
            raise ValueError('请填写梦想账号和密码')
        rid = _id(region_id)
        discovery = await self._discover(session)
        region = next((row for row in discovery['regions'] if row['regionId'] == rid), None)
        if region is None or region['status'] == 'maintenance':
            raise GameError('zone_unavailable')
        reply = await self._request(session, 'POST', self.auth_base + '/player-auth/api/login',
                    json={'username': username, 'password': password, 'regionId': rid,
                          'serverId': region['serverId'], 'apkVersion': APK_VERSION})
        if not isinstance(reply, dict) or reply.get('success') is not True:
            raise GameError('login_rejected')
        sid = _id(reply.get('serverId'))
        if sid != region['serverId']:
            raise GameError('server_mismatch')
        ticket = reply.get('authTicket') or reply.get('loginTicket')
        if not isinstance(ticket, str) or not ticket or len(ticket) > 16000:
            raise GameError('protocol')
        base = _base(reply.get('serverUrl') or region['serverUrl'])
        if base != region['serverUrl']:
            raise GameError('server_mismatch')
        endpoint = urlsplit(base)
        info = {'account': username, 'authTicket': ticket, 'serverId': sid,
                'serverUrl': base, 'region': str(reply.get('region') or region['region']),
                'ip': str(reply.get('ip') or region['ip']),
                'port': str(reply.get('port') or region['port'])}
        if info['ip'] != endpoint.hostname or _id(info['port']) != region['port']:
            raise GameError('server_mismatch')
        credentials = {'sessionProvider': 'dream', 'auth': info, 'baseUrl': base,
             'regionId': rid, 'serverId': sid, 'deviceId': uuid.uuid4().hex,
             'regionName': ' · '.join(part for part in (region.get('groupName'), region.get('serverName')) if part),
             'url': urlunsplit(('wss' if endpoint.scheme == 'https' else 'ws',
                               endpoint.netloc, '/agent', '', '')),
             'clientVersion': CLIENT_VERSION}
        credentials['authDefaultServerId'] = sid
        return credentials

    async def discover_roles(self, username, password, region_id):
        """Authenticate and list existing slots without exchanging a game token."""
        async with self._session() as session:
            credentials = await self._begin_login(session, username, password, region_id)
            return {'roles': parse_existing_roles(await self._roles(session, credentials)),
                    'defaultServerId': credentials['authDefaultServerId'],
                    'regionId': credentials['regionId']}

    async def login(self, username, password, region_id, server_id=None, *, role_id=None):
        async with self._session() as session:
            credentials = await self._begin_login(session, username, password, region_id)
            selected = select_existing_role(await self._roles(session, credentials),
                        credentials['authDefaultServerId'], server_id=server_id, role_id=role_id)
            credentials.update(serverId=selected['serverId'], expectedRoleId=selected['roleId'])
            return await self._refresh(session, credentials, {credentials['baseUrl']})

    async def _refresh(self, session, credentials, allowed_bases):
        result = await self._rpc(session, credentials['baseUrl'], '/login/authuser', {
            'platform': 'hortor', 'oriPlatform': '', 'platformExt': 'mix',
            'info': json.dumps(credentials['auth'], ensure_ascii=False, separators=(',', ':')),
            'serverId': credentials['serverId'], 'scene': 0, 'referrerInfo': '',
            'deviceUniqueId': credentials['deviceId']})
        body = _body(result)
        verify_selected_role(body, credentials)
        token = body.get('roleToken')
        if not isinstance(token, str) or not token or len(token) > 16000:
            raise GameError('protocol')
        base = _base(body.get('serverUrl') or credentials['baseUrl'])
        if base not in allowed_bases:
            raise GameError('server_mismatch')
        if body.get('serverId') is not None and _id(body['serverId']) != credentials['serverId']:
            raise GameError('server_mismatch')
        endpoint = urlsplit(base)
        raw = {**credentials, 'baseUrl': base, 'roleToken': token,
               'url': urlunsplit(('wss' if endpoint.scheme == 'https' else 'ws',
                                 endpoint.netloc, '/agent', '', ''))}
        normalized, _ = prepare_session(raw)
        return {**raw, **normalized}

    async def refresh(self, credentials):
        if credentials.get('sessionProvider') != 'dream':
            raise GameError('unsupported')
        async with self._session() as session:
            discovery = await self._discover(session)
            region = next((row for row in discovery['regions']
                           if row['regionId'] == credentials.get('regionId')), None)
            if region is None or region['serverUrl'] != credentials.get('baseUrl'):
                raise GameError('zone_changed')
            selected = select_existing_role(await self._roles(session, credentials),
                        credentials.get('authDefaultServerId', credentials['serverId']),
                        server_id=credentials['serverId'], role_id=credentials.get('expectedRoleId'))
            credentials = {**credentials, 'expectedRoleId': selected['roleId']}
            return await self._refresh(session, credentials, {region['serverUrl']})


class DreamClient(GameClient):
    """Read-only role probe. Unknown-version daily/activity writes stay disabled."""
    allowed_commands = frozenset({'role_getroleinfo'})

    async def __aenter__(self):
        creds = self.credentials
        if (creds.get('sessionProvider') != 'dream' or creds.get('signing') is not True
                or creds.get('encoding') != 'x' or creds.get('connVer') != 0):
            raise GameError('unsupported')
        endpoint = urlsplit(creds['url'])
        if (endpoint.scheme not in ('ws', 'wss') or not endpoint.hostname or endpoint.path != '/agent'
                or endpoint.query or endpoint.fragment or endpoint.username or endpoint.password):
            raise GameError('endpoint')
        try:
            address = ipaddress.ip_address(endpoint.hostname)
        except ValueError:
            address = None
        if address is not None and not address.is_global and self.connector is None:
            raise GameError('endpoint')
        connector = self.connector or aiohttp.TCPConnector(resolver=PublicResolver(), use_dns_cache=False)
        trace = aiohttp.TraceConfig()
        async def reject_redirect(*_):
            raise GameError('endpoint')
        trace.on_request_redirect.append(reject_redirect)
        self.session = aiohttp.ClientSession(connector=connector,
                 timeout=aiohttp.ClientTimeout(total=20), trace_configs=[trace], trust_env=False)
        stamp = int(time.time() * 1000)
        # The inspected dream caller does not provide connectOptions.version,
        # so native JSON.stringify omits that field. Do the same here.
        connection = {'roleToken': creds['roleToken'], 'sessId': stamp * 100 + secrets.randbelow(100),
                      'connId': stamp, 'isRestore': 0}
        query = {'p': json.dumps(connection, separators=(',', ':')), 'e': 'x',
                 'perMessageDeflate': '0', 'lang': creds.get('extras', {}).get('lang', 'chinese')}
        try:
            self.ws = await self.session.ws_connect(creds['url'], params=query, max_msg_size=MAX_BYTES,
                      compress=0, autoping=True,
                      timeout=aiohttp.ClientWSTimeout(ws_close=5, ws_receive=18))
            final = self.ws._response.url
            if (final.host != endpoint.hostname or
                    final.port != (endpoint.port or (443 if endpoint.scheme == 'wss' else 80))):
                raise GameError('endpoint')
            self.tasks = [asyncio.create_task(self._reader()), asyncio.create_task(self._heartbeat())]
            return self
        except aiohttp.WSServerHandshakeError as error:
            await self.__aexit__(None, None, None)
            if error.status in (401,403):
                raise GameError('authentication') from None
            raise
        except BaseException:
            await self.__aexit__(None, None, None)
            raise

    async def request(self, command, params=None):
        if command != 'role_getroleinfo':
            raise GameError('unsupported')
        expected = role_params(self.credentials)
        if params is not None and params != expected:
            raise GameError('unsupported_parameters')
        body = await super().request(command, expected)
        verify_selected_role(body, self.credentials, required=True)
        return body
