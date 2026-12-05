"""巅峰 (Dianfeng) normal login and read-only role session.

The Android client published by ``df.ququ.im`` uses a small public login page
at ``http://103.192.208.136:29999``.  The page checks the client version,
submits the normal account form, then prepares an LX encoded
``login_authuser`` request.  The game WebSocket uses the client's ``x``
encoding and the same bounded packet codec as the other Xianyu builds.

This module deliberately does not register accounts, solve CAPTCHAs, replay a
password after the form request, or enable activity writes.  ``DianfengClient``
only exposes ``role_getroleinfo`` so a caller can verify a user-authorized role
session before any future task adapter is considered.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import secrets
import time
import uuid
from urllib.parse import urlsplit, urlunsplit

import aiohttp

from game_client import GameClient, GameError, PublicResolver, normalize_session
from protocol import MAX_BYTES, ProtocolError, decode, wire_decode, wire_encode


AUTH_BASE = "http://103.192.208.136:29999"
CLIENT_VERSION = "2.50.3-202610190930-1eb1967216629ed1-wx"
PLATFORM = "hortor"
PLATFORM_EXT = "mix"
MAX_HTTP_BYTES = 2_000_000

# These are the frontend's fallback display values.  The login response is
# authoritative; the page does not expose an unauthenticated region list.
DEFAULT_REGION = {
    "region": "一区",
    "ip": "47.114.112.149",
    "port": 28080,
    "source": "public-login-frontend-default",
}


def _id(value, *, allow_zero: bool = False) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise GameError("protocol")
    text = str(value)
    if not text.isascii() or not text.isdecimal():
        raise GameError("protocol")
    result = int(text)
    if (result < 0 if allow_zero else result <= 0) or result >= 2**53:
        raise GameError("protocol")
    return result


def _base(value: str) -> str:
    """Validate an HTTP(S) origin without accepting credential-bearing URLs."""
    if not isinstance(value, str) or not value or len(value) > 2048:
        raise GameError("endpoint")
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
            or not 0 < (parsed.port or (443 if parsed.scheme == "https" else 80)) < 65536
            or any(char.isspace() or ord(char) < 32 for char in value)
        ):
            raise ValueError()
        try:
            address = ipaddress.ip_address(parsed.hostname)
        except ValueError:
            address = None
        if address is not None and not address.is_global:
            raise ValueError()
        if parsed.hostname.lower() == "localhost" or parsed.hostname.lower().endswith(".localhost"):
            raise ValueError()
    except (TypeError, ValueError):
        raise GameError("endpoint") from None
    return value.rstrip("/")


def _text(value, *, default: str = "", limit: int = 160) -> str:
    if value is None:
        return default
    if not isinstance(value, str) or len(value) > limit:
        raise GameError("protocol")
    return value


def _endpoint(value: str) -> str:
    """Validate a fixed HTTP URL while preserving its path."""
    if not isinstance(value, str) or len(value) > 4096:
        raise GameError("endpoint")
    try:
        parsed = urlsplit(value)
        _base(urlunsplit((parsed.scheme, parsed.netloc, "", "", "")))
        if parsed.query or parsed.fragment or any(c.isspace() or ord(c) < 32 for c in value):
            raise ValueError()
    except (TypeError, ValueError):
        raise GameError("endpoint") from None
    return value


def role_params(credentials: dict | None = None) -> dict:
    """Exact read-only role query parameters from the native LoginManager."""
    return {
        "platform": PLATFORM,
        "platformExt": PLATFORM_EXT,
        "inviteUid": 0,
        "clientVersion": (credentials or {}).get("clientVersion", CLIENT_VERSION),
        "scene": "",
    }


def _body(response):
    if not isinstance(response, dict) or response.get("code", 0) != 0:
        code = response.get("code") if isinstance(response, dict) else None
        raise GameError("authentication", code)
    body = response.get("body")
    if isinstance(body, bytes):
        try:
            body = decode(body)
        except ProtocolError:
            raise GameError("protocol") from None
    if not isinstance(body, dict):
        raise GameError("protocol")
    return body


def parse_existing_roles(response) -> list[dict]:
    """Return only safe GDServerRole fields, keyed by the complete slot ID.

    The native UI uses serverId % 1_000_000 to group merged role slots for
    display. Authentication keeps the complete roles-map key unchanged.
    """
    roles = _body(response).get("roles")
    if not isinstance(roles, dict) or len(roles) > 1000:
        raise GameError("protocol")
    result = {}
    for key, role in roles.items():
        if not isinstance(role, dict):
            continue
        try:
            server_id, role_id = _id(key), _id(role.get("roleId"))
        except GameError:
            continue
        if role.get("serverId") is not None and _id(role["serverId"]) != server_id:
            raise GameError("server_mismatch")
        if server_id in result:
            raise GameError("server_selection")
        name = role.get("name", "")
        if not isinstance(name, str):
            raise GameError("protocol")
        public = {"serverId": server_id, "roleId": role_id, "name": name[:80]}
        if type(role.get("level")) is int and role["level"] >= 0:
            public["level"] = role["level"]
        result[server_id] = public
    return list(result.values())


def select_existing_role(response, default_server_id, *, server_id=None, role_id=None) -> dict:
    """Select an exact server key or a unique role ID; never infer or create."""
    roles = parse_existing_roles(response)
    wanted_server = None if server_id is None else _id(server_id)
    wanted_role = None if role_id is None else _id(role_id)
    if wanted_server is not None:
        matches = [row for row in roles if row["serverId"] == wanted_server]
        if len(matches) != 1:
            raise GameError("existing_role_required")
        if wanted_role is not None and matches[0]["roleId"] != wanted_role:
            raise GameError("server_mismatch")
        return matches[0]
    if wanted_role is not None:
        matches = [row for row in roles if row["roleId"] == wanted_role]
        if len(matches) > 1:
            raise GameError("server_selection")
        if matches:
            return matches[0]
        raise GameError("existing_role_required")
    wanted_server = _id(default_server_id)
    matches = [row for row in roles if row["serverId"] == wanted_server]
    if not matches:
        raise GameError("existing_role_required")
    return matches[0]


def _verify_selected_role(role, credentials):
    """Bind both authuser and the read-only WS reply to the selected role."""
    expected = credentials.get("expectedRoleId")
    if expected is None:
        return
    try:
        if not isinstance(role, dict) or _id(role.get("roleId", role.get("id"))) != _id(expected):
            raise GameError("role_shape")
        if role.get("serverId") is not None and _id(role["serverId"]) != _id(credentials.get("serverId")):
            raise GameError("role_shape")
    except GameError:
        raise GameError("role_shape") from None


def _validated_auth(auth, base: str, default_server_id: int) -> dict:
    """Preserve the original bridge's default ID independently of the target."""
    if not isinstance(auth, dict):
        raise GameError("protocol")
    account = _text(auth.get("account"), limit=64)
    ticket = auth.get("authTicket")
    if not account or not isinstance(ticket, str) or not ticket or len(ticket) > 16000:
        raise GameError("protocol")
    if _base(auth.get("serverUrl")) != base or _id(auth.get("serverId")) != default_server_id:
        raise GameError("server_mismatch")
    endpoint = urlsplit(base)
    port = endpoint.port or (443 if endpoint.scheme == "https" else 80)
    if auth.get("ip") != endpoint.hostname or _id(auth.get("port")) != port:
        raise GameError("server_mismatch")
    return {"account": account, "authTicket": ticket, "serverId": default_server_id,
            "serverUrl": base, "region": _text(auth.get("region")),
            "ip": endpoint.hostname, "port": str(port)}


def normalize_dianfeng_session(data: dict):
    """Return sanitized credentials and fingerprint for a signed x/agent session."""
    if not isinstance(data, dict):
        raise ValueError("请输入有效的巅峰会话")
    if data.get("sessionProvider") not in (None, "dianfeng"):
        raise GameError("unsupported")
    if (data.get("encoding") not in (None, "x")
            or (data.get("signing") is not None and data.get("signing") is not True
                and data.get("signing") != "dianfeng-v1")
            or data.get("clientVersion") not in (None, CLIENT_VERSION)):
        raise GameError("unsupported")
    prepared = {
        **data,
        "encoding": "x",
        # Generic normalize_session only recognizes another provider's marker.
        # Set Dianfeng's validated internal signing flag below, independently.
        "signing": None,
        "version": CLIENT_VERSION,
    }
    credentials, fingerprint = normalize_session(prepared)
    if credentials["encoding"] != "x" or credentials["connVer"] != 0 or credentials["frameSize"] != 0:
        raise GameError("unsupported")
    if any(key not in ("lang",) for key in credentials.get("extras", {})):
        raise GameError("unsupported")
    endpoint = urlsplit(credentials["url"])
    if endpoint.path != "/agent":
        raise GameError("unsupported")
    base = _base(urlunsplit(("https" if endpoint.scheme == "wss" else "http",
                            endpoint.netloc, "", "", "")))
    if data.get("baseUrl") is not None and _base(data["baseUrl"]) != base:
        raise GameError("server_mismatch")
    credentials["extras"] = {"lang": "chinese"}
    if data.get("serverId") is not None:
        credentials["serverId"] = _id(data["serverId"])
    if data.get("expectedRoleId") is not None:
        credentials["expectedRoleId"] = _id(data["expectedRoleId"])
    if data.get("auth") is not None:
        if "serverId" not in credentials:
            raise GameError("protocol")
        auth_default = _id(data.get("authDefaultServerId", data["auth"].get("serverId"))
                           if isinstance(data["auth"], dict) else None)
        credentials["auth"] = _validated_auth(data["auth"], base, auth_default)
        credentials["authDefaultServerId"] = auth_default
        if auth_default != credentials["serverId"] and "expectedRoleId" not in credentials:
            raise GameError("role_shape")
        credentials["authBase"] = _base(data.get("authBase", AUTH_BASE))
    elif data.get("authDefaultServerId") is not None:
        raise GameError("protocol")
    if data.get("deviceId") is not None:
        value = data["deviceId"]
        if (not isinstance(value, str) or len(value) != 32
                or any(c not in "0123456789abcdef" for c in value)):
            raise GameError("protocol")
        credentials["deviceId"] = value
    for key in ("regionName", "serverName", "region"):
        if data.get(key) is not None:
            credentials[key] = _text(data[key])
    if data.get("areaId") is not None:
        credentials["areaId"] = _id(data["areaId"], allow_zero=True)
    credentials.update(
        {
            "sessionProvider": "dianfeng",
            "clientVersion": CLIENT_VERSION,
            "version": CLIENT_VERSION,
            "roleParams": role_params(),
            "signing": True,
            "baseUrl": base,
        }
    )
    return credentials, fingerprint


def _server_from_login(reply: dict) -> dict:
    if not isinstance(reply, dict) or reply.get("success") is not True:
        raise GameError("login_rejected")
    server_id = _id(reply.get("serverId"))
    ticket = reply.get("authTicket") or reply.get("loginTicket")
    if not isinstance(ticket, str) or not ticket or len(ticket) > 16000:
        raise GameError("protocol")

    raw_url = reply.get("serverUrl")
    ip_value = reply.get("ip")
    port_value = reply.get("port")
    if raw_url:
        server_url = _base(raw_url)
        parsed = urlsplit(server_url)
        url_ip = parsed.hostname
        url_port = parsed.port or (443 if parsed.scheme == "https" else 80)
        if ip_value is not None and str(ip_value) != url_ip:
            raise GameError("server_mismatch")
        if port_value is not None and _id(port_value) != url_port:
            raise GameError("server_mismatch")
        ip_value, port_value = url_ip, url_port
    else:
        # Do not forward a ticket to the frontend's stale implicit fallback.
        if not isinstance(ip_value, str) or not ip_value or port_value is None:
            raise GameError("protocol")
        port_value = _id(port_value)
        host = f"[{ip_value}]" if ":" in ip_value else ip_value
        server_url = _base(f"http://{host}:{port_value}")
    if not isinstance(ip_value, str) or len(ip_value) > 255:
        raise GameError("protocol")
    port = _id(port_value)
    region = _text(reply.get("region"), default=DEFAULT_REGION["region"])
    server_name = _text(reply.get("serverName"), default="")
    area_id = None if reply.get("areaId") is None else _id(reply["areaId"], allow_zero=True)
    return {
        "serverId": server_id,
        "areaId": area_id,
        "serverUrl": server_url,
        "ip": ip_value,
        "port": port,
        "region": region,
        "serverName": server_name,
        "authTicket": ticket,
    }


class DianfengLogin:
    """Normal public login for an existing user account.

    ``discover`` only checks the public client-version route.  The shipped
    frontend has no unauthenticated region-list API; server and region values
    become authoritative only in the normal login response.
    """

    def __init__(self, *, auth_base: str = AUTH_BASE, connector_factory=None):
        self.auth_base = _base(auth_base)
        self.client_version = CLIENT_VERSION
        self.connector_factory = connector_factory

    def _session(self):
        connector = (
            self.connector_factory()
            if self.connector_factory
            else aiohttp.TCPConnector(resolver=PublicResolver(), use_dns_cache=False)
        )
        return aiohttp.ClientSession(
            connector=connector,
            timeout=aiohttp.ClientTimeout(total=18),
            trust_env=False,
        )

    async def _request(self, session, method, url, *, rpc=False, **kwargs):
        _endpoint(url)
        try:
            async with session.request(method, url, allow_redirects=False, **kwargs) as response:
                if response.status != 200:
                    raise GameError("network")
                chunks, size = [], 0
                async for chunk in response.content.iter_chunked(65536):
                    size += len(chunk)
                    if size > MAX_HTTP_BYTES:
                        raise GameError("protocol")
                    chunks.append(chunk)
                raw = b"".join(chunks)
                try:
                    return wire_decode(raw) if rpc else json.loads(raw)
                except (ProtocolError, ValueError, UnicodeError):
                    raise GameError("protocol") from None
        except (aiohttp.ClientError, OSError, asyncio.TimeoutError):
            raise GameError("network") from None

    async def _rpc(self, session, base, command, params):
        return await self._request(session, "POST", _base(base) + "/" + command.replace("_", "/").lower(),
            rpc=True, data=wire_encode(params, "lx"),
            headers={"Content-Type": "application/octet-stream", "O4e-Encoding": "lx"})

    async def _discover(self, session):
        reply = await self._request(
            session,
            "GET",
            self.auth_base + "/player-auth/api/client-version",
            params={"clientVersion": self.client_version},
        )
        if not isinstance(reply, dict) or reply.get("accepted") is not True:
            raise GameError("client_version")
        return {
            "authBase": self.auth_base,
            "clientVersion": self.client_version,
            "accepted": True,
            "required": reply.get("required") is True,
            "message": _text(reply.get("message"), default="", limit=500),
            "regions": [],
            "automaticRegion": True,
            "regionMode": "login_response",
            "defaultRegion": dict(DEFAULT_REGION),
            "authenticatedCompatibility": "unverified",
        }

    async def discover(self):
        async with self._session() as session:
            return await self._discover(session)

    @staticmethod
    def _login_values(username, password):
        if (
            not isinstance(username, str)
            or not username
            or len(username) > 64
            or not isinstance(password, str)
            or not password
            or len(password) > 128
        ):
            raise ValueError("请填写巅峰账号和密码")
        # Match the public form's trim behaviour, including password input.
        username, password = username.strip(), password.strip()
        if not username or not password:
            raise ValueError("请填写巅峰账号和密码")
        return username, password

    async def _begin_login(self, session, username, password):
        await self._discover(session)
        reply = await self._request(session, "POST", self.auth_base + "/player-auth/api/login",
            json={"username": username, "password": password, "clientVersion": self.client_version})
        selected = _server_from_login(reply)
        auth = {"account": username, "authTicket": selected["authTicket"],
                "serverId": selected["serverId"], "serverUrl": selected["serverUrl"],
                "region": selected["region"], "ip": selected["ip"], "port": str(selected["port"])}
        endpoint = urlsplit(selected["serverUrl"])
        return {
                "sessionProvider": "dianfeng",
                "auth": auth,
                "authBase": self.auth_base,
                "baseUrl": selected["serverUrl"],
                "url": urlunsplit(("wss" if endpoint.scheme == "https" else "ws", endpoint.netloc, "/agent", "", "")),
                "roleToken": "",
                "encoding": "x",
                "version": self.client_version,
                "clientVersion": self.client_version,
                "connVer": 0,
                "frameSize": 0,
                "extras": {"lang": "chinese"},
                "signing": True,
                "serverId": selected["serverId"],
                "authDefaultServerId": selected["serverId"],
                "areaId": selected["areaId"],
                "region": selected["region"],
                "regionName": selected["serverName"] or selected["region"],
                "serverName": selected["serverName"],
                "deviceId": uuid.uuid4().hex,
                "roleParams": role_params({"clientVersion": self.client_version}),
                "authenticatedCompatibility": "unverified",
            }

    async def login(self, username: str, password: str, server_id: int | str | None = None,
                    *, role_id: int | str | None = None):
        """Authenticate one existing full server slot or uniquely selected role.

        No selector keeps the login service's original default. A server ID is
        never reinterpreted as a role ID; both supplied selectors must agree.
        """
        username, password = self._login_values(username, password)
        wanted_server = None if server_id is None else _id(server_id)
        wanted_role = None if role_id is None else _id(role_id)
        async with self._session() as session:
            credentials = await self._begin_login(session, username, password)
            selected = select_existing_role(await self._roles(session, credentials),
                credentials["authDefaultServerId"], server_id=wanted_server, role_id=wanted_role)
            credentials.update(serverId=selected["serverId"], expectedRoleId=selected["roleId"])
            if selected["serverId"] != credentials["authDefaultServerId"]:
                # The form's serverName describes the default slot, not this
                # merged-account target. Do not label it as the wrong region.
                credentials.update(regionName=f'角色服 {selected["serverId"]}',serverName='')
            return await self._refresh(session, credentials)

    async def discover_roles(self, username: str, password: str):
        """Normal login + role list only; no authuser, WS or reusable secret output."""
        username, password = self._login_values(username, password)
        async with self._session() as session:
            context = await self._begin_login(session, username, password)
            roles = parse_existing_roles(await self._roles(session, context))
        return {"roles": [{**row, "isDefault": row["serverId"] == context["authDefaultServerId"]} for row in roles],
                "defaultServerId": context["authDefaultServerId"], "clientVersion": self.client_version}

    async def _roles(self, session, credentials):
        return await self._rpc(session, credentials["baseUrl"], "login_serverlist", {
            "platform": PLATFORM, "oriPlatform": "", "platformExt": PLATFORM_EXT,
            "info": json.dumps(credentials["auth"], ensure_ascii=False, separators=(",", ":")), "areaId": 0})

    async def _refresh(self, session, credentials):
        if credentials.get("expectedRoleId") is None:
            raise GameError("role_shape")
        result = _body(await self._rpc(session, credentials["baseUrl"], "login_authuser", {
            "platform": PLATFORM, "oriPlatform": "", "platformExt": PLATFORM_EXT,
            "info": json.dumps(credentials["auth"], ensure_ascii=False, separators=(",", ":")),
            "serverId": credentials["serverId"], "scene": 0, "referrerInfo": "",
            "deviceUniqueId": credentials["deviceId"]}))
        token = result.get("roleToken")
        if not isinstance(token, str) or not token or len(token) > 16000:
            raise GameError("protocol")
        if result.get("serverUrl") is not None and _base(result["serverUrl"]) != credentials["baseUrl"]:
            raise GameError("server_mismatch")
        if result.get("serverId") is not None and _id(result["serverId"]) != credentials["serverId"]:
            raise GameError("server_mismatch")
        _verify_selected_role(result, credentials)
        normalized, _ = normalize_dianfeng_session({**credentials, "roleToken": token})
        return normalized

    async def refresh(self, credentials: dict):
        if not isinstance(credentials, dict) or credentials.get("sessionProvider") != "dianfeng":
            raise GameError("unsupported")
        normalized, _ = normalize_dianfeng_session(credentials)
        auth = normalized.get("auth")
        if not isinstance(auth, dict):
            raise GameError("protocol")
        if normalized.get("authBase") != self.auth_base:
            raise GameError("zone_changed")
        if not normalized.get("deviceId"):
            raise GameError("protocol")
        if normalized.get("expectedRoleId") is None:
            raise GameError("role_shape")
        async with self._session() as session:
            await self._discover(session)
            select_existing_role(await self._roles(session, normalized), normalized["authDefaultServerId"],
                                 server_id=normalized["serverId"], role_id=normalized["expectedRoleId"])
            return await self._refresh(session, normalized)


class DianfengClient(GameClient):
    """Read-only x/agent client; only the role query is enabled."""

    allowed_commands = frozenset({"role_getroleinfo"})

    async def config_manifest(self):
        """Use the same public manifest as this native session's login host."""
        endpoint = urlsplit(self.credentials['url'])
        origin = _base(urlunsplit(('https' if endpoint.scheme == 'wss' else 'http',
                                  endpoint.netloc, '', '', '')))
        async with self.session.get(origin + '/login/manifest', allow_redirects=False,
                                    timeout=aiohttp.ClientTimeout(total=8)) as response:
            if response.status != 200:
                raise GameError('protocol')
            raw = await response.content.read(MAX_HTTP_BYTES + 1)
            if len(raw) > MAX_HTTP_BYTES:
                raise GameError('protocol')
            try:
                manifest = json.loads(raw)
            except (ValueError, UnicodeError):
                raise GameError('protocol') from None
            if not isinstance(manifest, dict):
                raise GameError('protocol')
            return manifest

    async def __aenter__(self):
        creds = self.credentials
        if (
            creds.get("sessionProvider") != "dianfeng"
            or creds.get("encoding") != "x"
            or creds.get("signing") is not True
            or creds.get("connVer") != 0
            or creds.get("frameSize") != 0
        ):
            raise GameError("unsupported")
        self.credentials, _ = normalize_dianfeng_session(creds)
        creds = self.credentials
        endpoint = urlsplit(creds["url"])
        if (
            endpoint.scheme not in ("ws", "wss")
            or not endpoint.hostname
            or endpoint.path != "/agent"
            or endpoint.query
            or endpoint.fragment
            or endpoint.username
            or endpoint.password
        ):
            raise GameError("endpoint")
        try:
            address = ipaddress.ip_address(endpoint.hostname)
        except ValueError:
            address = None
        if address is not None and not address.is_global and self.connector is None:
            raise GameError("endpoint")
        connector = self.connector or aiohttp.TCPConnector(resolver=PublicResolver(), use_dns_cache=False)
        trace = aiohttp.TraceConfig()

        async def reject_redirect(*_):
            raise GameError("endpoint")

        trace.on_request_redirect.append(reject_redirect)
        self.session = aiohttp.ClientSession(
            connector=connector,
            timeout=aiohttp.ClientTimeout(total=20),
            trace_configs=[trace],
            trust_env=False,
        )
        stamp = int(time.time() * 1000)
        connection = {
            "roleToken": creds["roleToken"],
            "sessId": stamp * 100 + secrets.randbelow(100),
            "connId": stamp,
            "isRestore": 0,
        }
        query = {
            "p": json.dumps(connection, separators=(",", ":"), ensure_ascii=False),
            "e": "x",
            "perMessageDeflate": "0",
            "lang": creds.get("extras", {}).get("lang", "chinese"),
        }
        try:
            self.ws = await self.session.ws_connect(
                creds["url"],
                params=query,
                max_msg_size=MAX_BYTES,
                compress=0,
                autoping=True,
                timeout=aiohttp.ClientWSTimeout(ws_close=5, ws_receive=18),
            )
            final = self.ws._response.url
            if final.host != endpoint.hostname or final.port != (endpoint.port or (443 if endpoint.scheme == "wss" else 80)):
                raise GameError("endpoint")
            self.tasks = [asyncio.create_task(self._reader()), asyncio.create_task(self._heartbeat())]
            return self
        except aiohttp.WSServerHandshakeError as error:
            await self.__aexit__(None,None,None)
            if error.status in (401,403):raise GameError('authentication') from None
            raise
        except BaseException:
            await self.__aexit__(None, None, None)
            raise

    async def request(self, command, params=None):
        if command != "role_getroleinfo":
            raise GameError("unsupported")
        expected = role_params(self.credentials)
        if params is not None and params != expected:
            raise GameError("unsupported_parameters")
        body = await super().request(command, expected)
        if self.credentials.get("expectedRoleId") is not None:
            role = body.get("role", body) if isinstance(body, dict) else body
            _verify_selected_role(role, self.credentials)
        return body

