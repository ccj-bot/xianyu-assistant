"""Normal 创世 login flow, with CAPTCHA entered by the user in the panel."""
from __future__ import annotations
import base64
import asyncio
import json
import secrets
import time
import uuid
from urllib.parse import urlsplit,parse_qs
import aiohttp
from game_client import GameError, PublicResolver
from protocol import ProtocolError, wire_encode,wire_decode
from account_onboarding import (parse_existing_roles, response_body,
                                select_existing_role, verify_selected_role)

BASE='http://game.xyzw.rest'


class Login:
    def __init__(self, *, base=BASE, connector_factory=None):
        self.captchas = {}
        self.base = base.rstrip('/')
        self.connector_factory = connector_factory

    def _session(self):
        connector = (self.connector_factory() if self.connector_factory else
                     aiohttp.TCPConnector(resolver=PublicResolver(), use_dns_cache=False))
        return aiohttp.ClientSession(connector=connector, trust_env=False,
                                     timeout=aiohttp.ClientTimeout(total=18))

    async def _request(self, session, method, path, *, binary=False, image=False, **kwargs):
        try:
            async with session.request(method, self.base + path, allow_redirects=False, **kwargs) as response:
                if response.status != 200:
                    raise GameError('network')
                chunks, size = [], 0
                async for chunk in response.content.iter_chunked(65536):
                    size += len(chunk)
                    if size > 1_000_000:
                        raise GameError('protocol')
                    chunks.append(chunk)
                raw = b''.join(chunks)
                if image:
                    return raw
                try:
                    return wire_decode(raw) if binary else json.loads(raw)
                except (ValueError, UnicodeError, ProtocolError):
                    raise GameError('protocol') from None
        except (aiohttp.ClientError, OSError, asyncio.TimeoutError):
            raise GameError('network') from None

    async def _json(self,session,path,data):
        result = await self._request(session, 'POST', path, json=data)
        if not isinstance(result, dict) or not isinstance(result.get('meta'), dict):
            raise GameError('protocol')
        if result['meta'].get('errCode') != 0:
            raise GameError('login_rejected')
        body = result.get('data')
        if not isinstance(body, dict):
            raise GameError('protocol')
        return body

    async def _rpc(self, session, path, params):
        return await self._request(session, 'POST', path, binary=True,
                    data=wire_encode(params, 'lx'),
                    headers={'Content-Type': 'application/octet-stream', 'O4e-Encoding': 'lx'})

    async def captcha(self):
        stamp=time.monotonic()
        self.captchas={k:v for k,v in self.captchas.items() if stamp-v['time']<240}
        if len(self.captchas)>=20: raise ValueError('验证码请求较多，请稍后重试')
        async with self._session() as session:
            body=await self._json(session,'/gc/publisherapp/generate_numeric_captcha',{})
            image_url=body.get('image_url','')
            if image_url.startswith('http://127.0.0.1:18080/'):
                image_url=self.base+image_url[len('http://127.0.0.1:18080'):]
            elif image_url.startswith('/'):
                image_url=self.base+image_url
            parts=urlsplit(image_url)
            origin = urlsplit(self.base)
            if (parts.scheme != origin.scheme or parts.netloc != origin.netloc or parts.query or parts.fragment
                    or not parts.path.startswith('/gc/publisherapp/numeric_captcha_image/')):
                raise GameError('protocol')
            image = await self._request(session, 'GET', parts.path, image=True)
            if len(image) > 128000 or not image.startswith(b'\x89PNG\r\n\x1a\n'):
                raise GameError('protocol')
            if not isinstance(body.get('captcha_token'), str) or not body['captcha_token']:
                raise GameError('protocol')
            ticket=secrets.token_urlsafe(24)
            self.captchas[ticket]={'token':body['captcha_token'],'time':stamp}
            return {'ticket':ticket,'image':'data:image/png;base64,'+base64.b64encode(image).decode()}

    async def _begin_login(self,session,username,password,ticket,code):
        challenge=self.captchas.pop(ticket,None)
        if not challenge or time.monotonic()-challenge['time']>240:
            raise ValueError('验证码已失效，请刷新')
        if (not isinstance(username, str) or not username or len(username)>64
                or not isinstance(password, str) or not password or len(password)>128
                or not isinstance(code, str) or not code.isdecimal() or not 4<=len(code)<=6):
            raise ValueError('请填写账号、密码和图片验证码')
        verified=await self._json(session,'/gc/publisherapp/verify_numeric_captcha',{
            'captcha_token':challenge['token'],'captcha_code':code})
        if verified.get('verified') is not True: raise GameError('login_rejected')
        body=await self._json(session,'/gc/publisherapp/wx/login',{
            'username':username,'password':password,'captcha_token':challenge['token'],'gameId':'xyzwprod'})
        # Password is not kept. Persist only the normal game's session result.
        auth={}
        entry=body.get('entryUrl','')
        if entry:
            if not isinstance(entry, str) or len(entry) > 24000:
                raise GameError('protocol')
            allowed = {'uniqueId', 'sign', 'time', 'channel', 'captcha_token', 'gameId'}
            auth={k:v[0] for k,v in parse_qs(urlsplit(entry).query).items() if k in allowed}
        for key in ('uniqueId','sign','time','channel','captcha_token'):
            if key in body: auth[key]=body[key]
        auth.update({'gameId':auth.get('gameId','xyzwprod'),'name':username,
                     'platform':'android','authed':True})
        auth['id']=str(auth.get('uniqueId',''));auth['userId']=auth['id']
        auth['time']=str(auth.get('time',int(time.time()*1000)))
        auth['timestamp']=auth['time']
        if not auth['id'] or not auth.get('sign'): raise GameError('protocol')
        credentials={'url':self.base.replace('http', 'ws', 1)+'/agent','roleToken':'','encoding':'x',
          'version':'2.50.3-native','connVer':0,'frameSize':0,'extras':{'lang':'chinese'},'signing':False,
          'auth':auth,'serverId':None,'deviceId':uuid.uuid4().hex}
        return credentials

    async def _roles(self, session, credentials):
        return await self._rpc(session, '/login/serverlist', {
            'platform': 'hortor', 'oriPlatform': '', 'platformExt': 'mix',
            'info': json.dumps(credentials['auth'], ensure_ascii=False, separators=(',', ':')), 'areaId': 0})

    async def discover_roles(self, username, password, ticket, code):
        async with self._session() as session:
            credentials = await self._begin_login(session, username, password, ticket, code)
            reply = await self._roles(session, credentials)
            return {'roles': parse_existing_roles(reply),
                    'defaultServerId': response_body(reply).get('recommendId')}

    async def login(self, username, password, ticket, code, server_id=None, *, role_id=None):
        async with self._session() as session:
            credentials = await self._begin_login(session, username, password, ticket, code)
            reply = await self._roles(session, credentials)
            selected = select_existing_role(reply, response_body(reply).get('recommendId'),
                                            server_id=server_id, role_id=role_id)
            credentials.update(serverId=selected['serverId'], expectedRoleId=selected['roleId'])
            return await self._refresh(session, credentials)

    async def _refresh(self,session,credentials):
        params={'platform':'hortor','oriPlatform':'','platformExt':'mix',
                'info':json.dumps(credentials['auth'],separators=(',',':'),ensure_ascii=False),
                'serverId':credentials.get('serverId'),'scene':0,'referrerInfo':'',
                'deviceUniqueId':credentials['deviceId']}
        body=response_body(await self._rpc(session, '/login/authuser', params))
        if not isinstance(body,dict) or not isinstance(body.get('roleToken'),str): raise GameError('protocol')
        if not body['roleToken'] or len(body['roleToken']) > 16000: raise GameError('protocol')
        verify_selected_role(body, credentials)
        return {**credentials,'roleToken':body['roleToken']}

    async def refresh(self,credentials):
        async with self._session() as session:
            selected = select_existing_role(await self._roles(session, credentials),
                        server_id=credentials.get('serverId'), role_id=credentials.get('expectedRoleId'))
            credentials = {**credentials, 'serverId': selected['serverId'], 'expectedRoleId': selected['roleId']}
            return await self._refresh(session, credentials)
