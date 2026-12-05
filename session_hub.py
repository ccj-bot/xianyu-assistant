"""Dispatch normal sessions without mixing providers or their role parameters.

Construction and client selection are local only. Imported role-token sessions
without normal auth are not refreshed. A client opens a connection only when
its async context manager is entered by the caller.
"""
from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
import json
from urllib.parse import parse_qs, urlsplit, urlunsplit

from daily_client import daily_client as make_daily_client
from rewards_client import rewards_client as make_rewards_client
from weekly_client import weekly_client as make_weekly_client
from redeem_client import redeem_client as make_redeem_client
from assets_client import assets_client as make_assets_client
from dream_session import CLIENT_VERSION as DREAM_VERSION, DreamClient, DreamLogin
from game_client import GameClient, GameError, normalize_session
from login import Login
from wushuang_login import VERSION as WUSHUANG_VERSION, WushuangLogin
from dianfeng_login import (DianfengClient,DianfengLogin,
    role_params as dianfeng_role_params,normalize_dianfeng_session)
from round_reward_client import round_reward_client
from item_use_client import item_use_client
from battle_client import battle_client as make_battle_client
from arena_client import arena_client as make_arena_client
from mainline_client import mainline_client as make_mainline_client
from cultivation_client import cultivation_client as make_cultivation_client
from cultivation_client import legacy_draw_client as make_legacy_draw_client
from bootstrap_client import bootstrap_client as make_bootstrap_client


CS_VERSION = '2.50.3-native'
PROVIDERS = frozenset({'cs', 'wushuang', 'dream','dianfeng'})


def _selection_id(value, *, allow_none=True):
    if value is None and allow_none:
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError('角色选择信息无效')
    text = str(value)
    if not text.isascii() or not text.isdecimal() or not 0 < int(text) < 2 ** 53:
        raise ValueError('角色选择信息无效')
    return int(text)


def account_session(credentials, summary):
    """Restore selection fields only from the account's verified identity.

    Older accounts stored serverId=None. Keep new imports strict and never
    choose a recommended or default role while refreshing an existing account.
    """
    working = dict(credentials)
    if working.get('sessionProvider') == 'dream' and working.get('serverId') is not None and summary.get('roleId') and summary.get('serverId') is not None:
        try:
            server = _selection_id(summary['serverId'], allow_none=False)
            role = _selection_id(summary['roleId'], allow_none=False)
            if _selection_id(working.get('serverId'), allow_none=False) != server:
                raise ValueError('Dream server differs from verified identity')
            if working.get('expectedRoleId') is not None and _selection_id(working['expectedRoleId'], allow_none=False) != role:
                raise ValueError('Dream role differs from verified identity')
        except ValueError:
            raise GameError('role_shape') from None
        working['expectedRoleId'] = role
        return working
    if (working.get('sessionProvider') not in (None, '', 'cs')
            or working.get('serverId') is not None
            or not summary.get('roleId') or summary.get('serverId') is None):
        return working
    try:
        server = _selection_id(summary['serverId'], allow_none=False)
        role = _selection_id(summary['roleId'], allow_none=False)
        if working.get('expectedRoleId') is not None and _selection_id(
                working['expectedRoleId'], allow_none=False) != role:
            raise ValueError('Stored role selection differs from verified identity')
    except (KeyError, ValueError):
        raise GameError('role_shape') from None
    working.update(serverId=server, expectedRoleId=role)
    return working


def _validate_selection(credentials, provider):
    for key in ('serverId', 'zoneId', 'regionId', 'expectedRoleId', 'authDefaultServerId'):
        if key in credentials:
            credentials[key] = _selection_id(credentials[key], allow_none=False)
    if credentials.get('expectedRoleId') is not None and credentials.get('serverId') is None:
        raise ValueError('已选角色缺少区服 ID')
    default = credentials.get('authDefaultServerId')
    auth = credentials.get('auth')
    if default is not None:
        if not isinstance(auth, Mapping) or not auth:
            raise ValueError('默认认证区服缺少普通登录授权')
        source = auth.get('serverId') if provider == 'dream' else credentials.get('zoneId') if provider == 'wushuang' else default
        if _selection_id(source, allow_none=False) != default:
            raise ValueError('默认认证区服与普通登录授权不一致')
        if default != credentials.get('serverId') and credentials.get('expectedRoleId') is None:
            raise ValueError('跨服角色选择缺少角色 ID')


class SessionHub:
    def __init__(self, *, cs_login=None, wushuang_login=None, dream_login=None,dianfeng_login=None,
                 game_client_factory=None, dream_client_factory=None,dianfeng_client_factory=None):
        # Reuse these instances for normal-login endpoints, in particular the
        # 创世 CAPTCHA ticket state. DI also keeps the tests off public servers.
        self.cs_login = Login() if cs_login is None else cs_login
        self.wushuang_login = WushuangLogin() if wushuang_login is None else wushuang_login
        self.dream_login = DreamLogin() if dream_login is None else dream_login
        self.dianfeng_login = DianfengLogin() if dianfeng_login is None else dianfeng_login
        self.game_client_factory = GameClient if game_client_factory is None else game_client_factory
        self.dream_client_factory = DreamClient if dream_client_factory is None else dream_client_factory
        self._daily_dream_client_factory = dream_client_factory
        self.dianfeng_client_factory = DianfengClient if dianfeng_client_factory is None else dianfeng_client_factory

    @staticmethod
    def provider(credentials):
        if not isinstance(credentials, Mapping):
            raise GameError('protocol')
        # Existing 创世 accounts predate the provider field.
        value = credentials.get('sessionProvider')
        if value in (None, ''):
            return 'cs'
        if not isinstance(value, str) or value not in PROVIDERS:
            raise GameError('unsupported')
        return value

    def role_params(self, credentials):
        provider = self.provider(credentials)
        if provider=='dianfeng':
            normalized,_=normalize_dianfeng_session(dict(credentials))
            return dianfeng_role_params(normalized)
        platform_ext = 'h5' if provider == 'wushuang' else 'mix'
        version = (credentials.get('clientVersion') or DREAM_VERSION) if provider == 'dream' else (
            credentials.get('version') or (WUSHUANG_VERSION if provider == 'wushuang' else CS_VERSION))
        stored = credentials.get('roleParams')
        if stored is not None:
            if not isinstance(stored, Mapping):
                raise GameError('protocol')
            expected = {'platform': 'hortor', 'platformExt': platform_ext, 'inviteUid': 0, 'scene': ''}
            for key, value in expected.items():
                if key in stored and (stored[key] != value or type(stored[key]) is not type(value)):
                    raise GameError('protocol')
            if 'clientVersion' in stored:
                version = stored['clientVersion']
        if not isinstance(version, str) or not version or len(version) > 120:
            raise GameError('protocol')
        return {'platform': 'hortor', 'platformExt': platform_ext, 'inviteUid': 0,
                'clientVersion': version, 'scene': ''}

    def prepare_session(self, data, provider):
        """Pure local normalization for both normal login and session import.

        Explicit provider choice is required. Preserve normal refresh metadata,
        without retaining a login form's password or its unrelated UI fields.
        """
        if not isinstance(data, Mapping) or not isinstance(provider, str) or provider not in PROVIDERS:
            raise ValueError('请选择已支持的游戏类型')
        if provider=='dianfeng':return normalize_dianfeng_session(dict(data))
        declared = data.get('sessionProvider')
        if declared not in (None, '', provider):
            raise ValueError('所选游戏与会话类型不一致')
        if provider != 'dream' and data.get('signing') in (True, 'dream-v1'):
            raise ValueError('梦想签名会话与所选游戏不一致')
        if ((provider == 'cs' and any(key in data for key in ('zoneId', 'regionId')))
                or (provider == 'wushuang' and 'regionId' in data)
                or (provider == 'dream' and 'zoneId' in data)):
            raise ValueError('区服信息与所选游戏不一致')
        text = data.get('url')
        if not isinstance(text, str) or not text or len(text) > 24000:
            raise ValueError('请输入有效的游戏 WebSocket 连接信息')
        try:
            endpoint = urlsplit(text.strip())
            query = parse_qs(endpoint.query, keep_blank_values=True)
            for key in ('p', 'cv', 'fs', 'sid', 'sid2', 'lang', 'ck'):
                if len(query.get(key, [])) > 1:
                    raise ValueError()
            connection = json.loads(query['p'][0]) if 'p' in query else {}
            if not isinstance(connection, dict):
                raise ValueError()
            query_token = connection.get('roleToken')
            explicit_token = data.get('roleToken')
            if query_token and explicit_token and query_token != explicit_token:
                raise ValueError()
            token = query_token or explicit_token
            if not isinstance(token, str):
                raise ValueError()
            if (connection.get('version') and data.get('version')
                    and str(connection['version']) != str(data['version'])):
                raise ValueError()
            version = connection.get('version') or data.get('version') or (
                       DREAM_VERSION if provider == 'dream' else WUSHUANG_VERSION if provider == 'wushuang' else CS_VERSION)
            cv = query.get('cv', [data.get('connVer', 0)])[0]
            frame = query.get('fs', [data.get('frameSize', 0)])[0]
            for key, value in (('connVer', cv), ('frameSize', frame)):
                if key in data and int(data[key]) != int(value):
                    raise ValueError()
            extras = data.get('extras', {})
            if not isinstance(extras, Mapping) or any(key not in ('sid', 'sid2', 'lang', 'ck') for key in extras):
                raise ValueError()
            extras = dict(extras)
            for key in ('sid', 'sid2', 'lang', 'ck'):
                if key in query:
                    if key in extras and extras[key] != query[key][0]:
                        raise ValueError()
                    extras[key] = query[key][0]
            if any(not isinstance(value, str) or len(value) > 160 for value in extras.values()):
                raise ValueError()
            if provider == 'dream' and (int(cv) != 0 or int(frame) != 0 or any(key != 'lang' for key in extras)):
                raise ValueError()
            if provider == 'dream' and endpoint.path != '/agent':
                raise ValueError()
            clean_url = urlunsplit((endpoint.scheme, endpoint.netloc, endpoint.path, '', endpoint.fragment))
        except (TypeError, ValueError, KeyError):
            raise ValueError('会话连接信息存在冲突或格式不受支持') from None

        metadata = {key: deepcopy(data[key]) for key in
                    ('auth', 'serverId', 'baseUrl', 'zoneId', 'zoneName', 'regionId', 'regionName',
                     'deviceId', 'clientVersion', 'roleParams', 'expectedRoleId',
                     'authDefaultServerId')
                    if key in data}
        _validate_selection(metadata, provider)
        auth = metadata.get('auth')
        if auth is not None and not isinstance(auth, Mapping):
            raise ValueError('普通登录授权信息格式无效')
        if auth:
            if any(str(key).lower() in ('password', 'passwd', 'pwd') for key in auth):
                raise ValueError('普通登录授权信息不应包含原始密码')
            if 'authTicket' in auth or 'loginTicket' in auth:
                auth_provider = 'dream'
            elif any(key in auth for key in ('gameId', 'id', 'userId', 'timestamp', 'authed', 'platform')):
                auth_provider = 'cs'
            elif {'captcha_token', 'time', 'uniqueId', 'sign'}.issubset(auth):
                auth_provider = 'wushuang'
            else:
                raise ValueError('普通登录授权信息不完整')
            if auth_provider != provider:
                raise ValueError('普通登录票据与所选游戏不一致')
            if provider == 'cs' and endpoint.hostname != 'game.xyzw.rest':
                raise ValueError('创世普通登录票据与连接地址不一致')
            if provider in ('wushuang', 'dream') and not metadata.get('baseUrl'):
                raise ValueError('普通登录缺少已选择的区服地址')
        if metadata.get('baseUrl'):
            try:
                base = urlsplit(metadata['baseUrl'])
                if (base.scheme not in ('http', 'https') or not base.hostname
                        or base.username or base.password or base.query or base.fragment
                        or base.path not in ('', '/')):
                    raise ValueError()
                expected_scheme = 'wss' if base.scheme == 'https' else 'ws'
                expected_port = base.port or (443 if base.scheme == 'https' else 80)
                actual_port = endpoint.port or (443 if endpoint.scheme == 'wss' else 80)
                if endpoint.scheme != expected_scheme or endpoint.hostname != base.hostname or actual_port != expected_port:
                    raise ValueError()
            except (TypeError, ValueError):
                raise ValueError('普通登录区服地址与游戏连接不一致') from None
        normalized, fingerprint = normalize_session({'url': clean_url, 'roleToken': token,
                'version': version, 'encoding': 'lx' if provider == 'wushuang' else 'x',
                'connVer': cv, 'frameSize': frame, 'signing': 'dream-v1' if provider == 'dream' else False})
        normalized['extras'] = extras or {'lang': 'chinese'}
        result = {**metadata, **normalized, 'sessionProvider': provider}
        return self._client_credentials(result), fingerprint

    def _client_credentials(self, credentials):
        provider = self.provider(credentials)
        if provider=='dianfeng':return normalize_dianfeng_session(dict(credentials))[0]
        params = self.role_params(credentials)
        working = dict(credentials)
        _validate_selection(working, provider)
        working.update({'sessionProvider': provider,
                        'encoding': 'lx' if provider == 'wushuang' else 'x',
                        'signing': provider == 'dream', 'roleParams': params})
        working.setdefault('connVer', 0)
        working.setdefault('frameSize', 0)
        working.setdefault('extras', {'lang': 'chinese'})
        extras = working['extras']
        if (not isinstance(extras, Mapping) or any(key not in ('sid', 'sid2', 'lang', 'ck') for key in extras)
                or any(not isinstance(value, str) or len(value) > 160 for value in extras.values())):
            raise GameError('protocol')
        working['extras'] = dict(extras)
        working.setdefault('version', params['clientVersion'])
        if provider == 'dream':
            # DreamClient compares role parameters to this dedicated version
            # field and omits the unrelated p.version field on its handshake.
            working['clientVersion'] = params['clientVersion']
        return working

    def client(self, credentials):
        working = self._client_credentials(credentials)
        if working['sessionProvider']=='dianfeng':return self.dianfeng_client_factory(working)
        factory = self.dream_client_factory if working['sessionProvider'] == 'dream' else self.game_client_factory
        return factory(working)

    def daily_client(self, credentials):
        """Select the tested claim client without expanding ordinary probes."""
        return make_daily_client(self._client_credentials(credentials),
                                 game_client_factory=self.game_client_factory,
                                 dream_client_factory=self._daily_dream_client_factory)

    def rewards_client(self, credentials):
        """Use the dedicated claim whitelist after normalizing this provider."""
        return make_rewards_client(self._client_credentials(credentials))

    def weekly_client(self, credentials):
        return make_weekly_client(self._client_credentials(credentials))

    def round_rewards_client(self,credentials):
        return round_reward_client(self._client_credentials(credentials))

    def items_client(self,credentials):
        return item_use_client(self._client_credentials(credentials))

    def redeem_client(self, credentials):
        return make_redeem_client(self._client_credentials(credentials))

    def growth_client(self, credentials):
        from growth_client import growth_client
        return growth_client(self._client_credentials(credentials))

    def assets_client(self, credentials):
        return make_assets_client(self._client_credentials(credentials))

    def salt_client(self, credentials):
        from salt import SaltClient
        from salt_native import NativeSaltClient
        provider=self.provider(credentials)
        if provider not in ('cs','dream','dianfeng'):raise GameError('unsupported')
        # Routed field URLs intentionally differ from normal-login origins.
        # salt_credentials validates them from this provider's fresh response.
        working=dict(credentials)
        if 'roleParams' not in working:working['roleParams']=self.role_params(credentials)
        return (SaltClient if provider=='cs' else NativeSaltClient)(working)

    def battle_client(self, credentials):
        """Return the narrow CS/WS battle state reader."""
        return make_battle_client(self._client_credentials(credentials))

    def arena_client(self, credentials):
        return make_arena_client(self._client_credentials(credentials))

    def mainline_client(self, credentials):
        return make_mainline_client(self._client_credentials(credentials))

    def bootstrap_client(self, credentials):
        return make_bootstrap_client(self._client_credentials(credentials))

    def cultivation_client(self, credentials):
        return make_cultivation_client(self._client_credentials(credentials))

    def legacy_draw_client(self, credentials):
        return make_legacy_draw_client(self._client_credentials(credentials))

    async def refresh(self, credentials):
        if not isinstance(credentials, Mapping):
            raise GameError('protocol')
        # An imported WebSocket session has no normal auth to exchange. Do not
        # infer credentials, request a CAPTCHA, or send it to the 创世 endpoint.
        if not credentials.get('auth'):
            return dict(credentials)
        if not isinstance(credentials['auth'], Mapping):
            raise GameError('protocol')
        provider = self.provider(credentials)
        working = self._client_credentials(credentials)
        adapter = {'cs': self.cs_login, 'wushuang': self.wushuang_login,
                   'dream': self.dream_login,'dianfeng':self.dianfeng_login}[provider]
        refreshed = await adapter.refresh(working)
        if not isinstance(refreshed, Mapping):
            raise GameError('protocol')
        result = {**working, **refreshed}
        if self.provider(result) != provider:
            raise GameError('protocol')
        if not isinstance(result.get('roleToken'), str) or not result['roleToken']:
            raise GameError('protocol')
        return self._client_credentials(result)
