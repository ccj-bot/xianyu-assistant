"""Provider-bound onboarding with one-shot, in-memory registration challenges.

Registration never invokes normal login, game authuser, role creation or local
account storage. A missing/ambiguous server receipt is deliberately unknown.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
from dataclasses import dataclass
import hashlib
import hmac
import json
import re
import secrets
import time
import xml.etree.ElementTree as ET

from dream_session import APK_VERSION
from game_client import GameError


PROVIDERS = frozenset({'cs', 'wushuang', 'dream', 'dianfeng'})
REGISTRATION_PROVIDERS = frozenset({'dream', 'dianfeng'})
CAPTCHA_TTL = 240
RECEIPT_TTL = 900
MAX_CHALLENGES = 100


def _captcha_image(value):
    """Allow bounded PNG or passive SVG returned by the native auth servers."""
    if not isinstance(value, str) or len(value) > 180_000:
        raise GameError('protocol')
    match = re.fullmatch(r'data:image/(png|svg\+xml);base64,([A-Za-z0-9+/=\r\n]+)', value)
    if not match:
        raise GameError('protocol')
    try:
        raw = base64.b64decode(match[2].replace('\r', '').replace('\n', ''), validate=True)
    except (ValueError, binascii.Error):
        raise GameError('protocol') from None
    if not raw or len(raw) > 128_000:
        raise GameError('protocol')
    if match[1] == 'png':
        if not raw.startswith(b'\x89PNG\r\n\x1a\n'):
            raise GameError('protocol')
    else:
        if any(term in raw.lower() for term in (b'<!doctype', b'<!entity', b'<?xml-stylesheet')):
            raise GameError('protocol')
        try:
            root = ET.fromstring(raw)
        except (ET.ParseError, ValueError):
            raise GameError('protocol') from None
        elements = {'svg', 'g', 'path', 'rect', 'circle', 'ellipse', 'line',
                    'polyline', 'polygon', 'text', 'tspan'}
        for element in root.iter():
            tag = element.tag.removeprefix('{http://www.w3.org/2000/svg}')
            if tag not in elements:
                raise GameError('protocol')
            for key, attr in element.attrib.items():
                key, attr = key.lower(), attr.lower()
                if (key.startswith('on') or key in ('style', 'href') or '}' in key or ':' in key
                        or any(term in attr for term in ('url(', 'javascript:', 'http:', 'https:', 'data:'))):
                    raise GameError('protocol')
        if root.tag not in ('svg', '{http://www.w3.org/2000/svg}svg'):
            raise GameError('protocol')
    return value


@dataclass
class _Challenge:
    provider: str
    captcha_id: str
    created: float
    request_id: str
    future: asyncio.Future | None = None
    fingerprint: str | None = None
    receipt: dict | None = None


class OnboardingService:
    def __init__(self, hub, *, clock=time.monotonic):
        self.hub = hub
        self.clock = clock
        self._challenges: dict[str, _Challenge] = {}
        self._requests: dict[str, str] = {}
        self._fingerprint_key = secrets.token_bytes(32)
        self._captcha_pending = 0

    @staticmethod
    def capabilities(provider):
        if not isinstance(provider, str) or provider not in PROVIDERS:
            raise ValueError('请选择已支持的游戏类型')
        enabled = provider in REGISTRATION_PROVIDERS
        return {'provider': provider, 'roleDiscovery': True, 'registration': enabled,
                'agentCodeRequired': enabled, 'automaticLogin': False,
                'registrationReason': '' if enabled else '尚未核实本端原生注册协议'}

    def _adapter(self, provider):
        self.capabilities(provider)
        return getattr(self.hub, 'cs_login' if provider == 'cs' else provider + '_login')

    def _registration_adapter(self, provider):
        if not self.capabilities(provider)['registration']:
            raise GameError('unsupported')
        return self._adapter(provider)

    def _prune(self):
        stamp = self.clock()
        self._challenges = {ticket: row for ticket, row in self._challenges.items()
                            if (row.future is not None and not row.future.done())
                            or stamp - row.created < (RECEIPT_TTL if row.future is not None else CAPTCHA_TTL)}
        self._requests = {key: ticket for key, ticket in self._requests.items() if ticket in self._challenges}

    async def _version(self, provider, adapter, session):
        if provider == 'dianfeng':
            await adapter._discover(session)
        else:
            reply = await adapter._request(session, 'GET', adapter.auth_base + '/player-auth/api/version',
                                           params={'apkVersion': APK_VERSION})
            if not isinstance(reply, dict) or reply.get('success') is not True:
                raise GameError('client_version')

    async def captcha(self, provider):
        adapter = self._registration_adapter(provider)
        self._prune()
        if len(self._challenges) + self._captcha_pending >= MAX_CHALLENGES:
            raise ValueError('验证码请求较多，请稍后重试')
        self._captcha_pending += 1
        try:
            async with adapter._session() as session:
                await self._version(provider, adapter, session)
                reply = await adapter._request(session, 'GET', adapter.auth_base + '/player-auth/api/captcha')
            if not isinstance(reply, dict):
                raise GameError('protocol')
            captcha_id = reply.get('captchaId')
            if not isinstance(captcha_id, str) or not 1 <= len(captcha_id) <= 256:
                raise GameError('protocol')
            image = _captcha_image(reply.get('imageData'))
            ticket, request_id = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
            self._challenges[ticket] = _Challenge(provider, captcha_id, self.clock(), request_id)
            return {'provider': provider, 'ticket': ticket, 'image': image,
                    'expiresIn': CAPTCHA_TTL, 'requestId': request_id}
        finally:
            self._captcha_pending -= 1

    @staticmethod
    def _validate_registration(provider, username, password, confirm_password, code, agent_code):
        if (not isinstance(username, str) or not username.strip() or len(username) > 64
                or any(ord(c) < 32 for c in username)):
            raise ValueError('请输入有效的游戏账号')
        if not isinstance(password, str) or not password or len(password) > 128:
            raise ValueError('请输入有效的密码')
        if not isinstance(confirm_password, str) or not hmac.compare_digest(password.encode(), confirm_password.encode()):
            raise ValueError('两次输入的密码不一致')
        if not isinstance(code, str) or not code.strip() or len(code) > 32 or not code.isascii() or not code.isalnum():
            raise ValueError('请输入图片验证码')
        if (not isinstance(agent_code, str) or not agent_code.strip() or len(agent_code) > 64
                or any(ord(c) < 32 for c in agent_code)):
            raise ValueError('请明确填写本端代理码')
        agent_code = re.sub(r'\s+', '', agent_code).upper() if provider == 'dianfeng' else agent_code.strip()
        return {'username': username.strip(), 'password': password,
                'agentCode': agent_code, 'captchaValue': code.strip()}

    async def register(self, provider, username, password, confirmPassword, ticket, code, agentCode, requestId=None):
        """Submit exactly once; repeated identical submissions return the receipt."""
        adapter = self._registration_adapter(provider)
        fields = self._validate_registration(provider, username, password, confirmPassword, code, agentCode)
        if not isinstance(ticket, str) or len(ticket) > 128:
            raise ValueError('验证码已失效，请刷新')
        self._prune()
        challenge = self._challenges.get(ticket)
        if challenge is None or challenge.provider != provider:
            raise ValueError('验证码已失效或与所选游戏不一致，请刷新')
        request_id = challenge.request_id if requestId is None else requestId
        if not isinstance(request_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', request_id):
            raise ValueError('无效的注册请求标识')
        prior_ticket = self._requests.get(request_id)
        if prior_ticket is not None and prior_ticket != ticket:
            raise ValueError('此请求标识已使用，请核实之前的注册结果')
        fingerprint = hmac.new(self._fingerprint_key, json.dumps(fields, sort_keys=True,
                               ensure_ascii=False).encode(), hashlib.sha256).hexdigest()
        if challenge.future is not None:
            if challenge.fingerprint != fingerprint or challenge.request_id != request_id:
                raise ValueError('此验证码已提交，请核实之前的注册结果')
            fields.clear()
            return dict(await asyncio.shield(challenge.future))
        if self.clock() - challenge.created >= CAPTCHA_TTL:
            raise ValueError('验证码已失效，请刷新')
        # Spend before the first await. Parallel clicks cannot issue a second POST.
        challenge.request_id, challenge.fingerprint = request_id, fingerprint
        challenge.future = asyncio.get_running_loop().create_future()
        self._requests[request_id] = ticket
        fields['captchaId'] = challenge.captcha_id
        status = 'unknown'
        cancelled = False
        try:
            async with adapter._session() as session:
                reply = await adapter._request(session, 'POST', adapter.auth_base + '/player-auth/api/register', json=fields)
            if isinstance(reply, dict):
                if reply.get('success') is True:
                    status = 'registered'
                elif reply.get('success') is False:
                    status = 'rejected'
        except asyncio.CancelledError:
            cancelled = True
        except (GameError, OSError, asyncio.TimeoutError):
            pass
        finally:
            fields.clear()
            receipt = {'provider': provider, 'requestId': request_id, 'status': status,
                       'registered': status == 'registered', 'roleVerified': False, 'automaticLogin': False,
                       'note': {'registered': '游戏账号注册成功；尚未验证游戏角色，请自行继续登录。',
                                'rejected': '注册被拒绝，请核对表单并刷新验证码。',
                                'unknown': '未取得明确注册结果，请先核实账号状态；本请求不会自动重发。'}[status]}
            challenge.receipt = receipt
            challenge.future.set_result(receipt)
        if cancelled:
            raise asyncio.CancelledError()
        return dict(receipt)

    async def discover_roles(self, provider, username, password, **selection):
        adapter = self._adapter(provider)
        if provider == 'cs':
            return await adapter.discover_roles(username, password, selection.get('ticket'), selection.get('code'))
        if provider == 'wushuang':
            return await adapter.discover_roles(username, password, selection.get('zone_id'))
        if provider == 'dream':
            return await adapter.discover_roles(username, password, selection.get('region_id'))
        return await adapter.discover_roles(username, password)

    async def login(self, provider, username, password, **selection):
        adapter = self._adapter(provider)
        role = {'server_id': selection.get('server_id'), 'role_id': selection.get('role_id')}
        if provider == 'cs':
            return await adapter.login(username, password, selection.get('ticket'), selection.get('code'), **role)
        if provider == 'wushuang':
            return await adapter.login(username, password, selection.get('zone_id'), **role)
        if provider == 'dream':
            return await adapter.login(username, password, selection.get('region_id'), **role)
        return await adapter.login(username, password, **role)
