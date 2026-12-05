"""Bounded game connection. Import a normal, user-authorized session first.

Target compatibility is established per account by a real read-only role query.
No commands are replayed after a timeout. No arbitrary-command HTTP endpoint.
"""
from __future__ import annotations
import asyncio
import contextlib
import hashlib
import ipaddress
import json
import secrets
import socket
import struct
import time
from urllib.parse import urlsplit, parse_qs, urlencode, urlunsplit

import aiohttp
from protocol import MAX_BYTES, MAX_ITEMS, ProtocolError, packet, encode, decode, wire_encode, wire_decode

DAILY = [('mail_claimallattachment', '邮件附件'),
         ('system_claimhangupreward', '挂机奖励'),
         ('legion_signin', '俱乐部签到')]
COMMANDS = {'role_getroleinfo', *(command for command, _ in DAILY)}


class GameError(Exception):
    def __init__(self, kind, code=None):
        self.kind = kind
        self.code = code if isinstance(code,int) and not isinstance(code,bool) else None
        super().__init__(kind)


def normalize_session(data):
    text = str(data.get('url','')).strip()
    if len(text) > 24000:
        raise ValueError('连接信息过长')
    try:
        url = urlsplit(text)
        if url.scheme not in ('ws','wss') or not url.hostname or url.username or url.password or url.fragment:
            raise ValueError()
        if url.path not in ('/agent','/agent1','/agent2') or not 1 <= (url.port or 80) <= 65535:
            raise ValueError()
        query=parse_qs(url.query)
        params=json.loads(query.get('p',['{}'])[0])
        token=str(params.get('roleToken') or data.get('roleToken') or '').strip()
        version=str(params.get('version') or data.get('version') or '2.50.3-native')
        encoding=query.get('e',[data.get('encoding','lx')])[0]
        cv=int(query.get('cv',[data.get('connVer',0)])[0])
        frame_size=int(query.get('fs',[data.get('frameSize',0)])[0])
    except (ValueError,TypeError,KeyError):
        raise ValueError('请输入有效的游戏 WebSocket 连接信息') from None
    if not token or len(token)>16000 or len(version)>120 or encoding not in ('','lx','x') or cv not in (0,1,2,3):
        raise ValueError('会话缺少凭据，或此连接格式尚未支持')
    if not 0 <= frame_size <= 1024*1024:
        raise ValueError('分片大小不支持')
    extras={k:query[k][0] for k in ('sid','sid2','lang','ck') if k in query}
    if any(len(v)>160 for v in extras.values()):
        raise ValueError('连接参数过长')
    base=urlunsplit((url.scheme,url.netloc,url.path,'',''))
    credentials={'url':base,'roleToken':token,'version':version,'encoding':encoding,
                 'connVer':cv,'frameSize':frame_size,'extras':extras,
                 'signing':data.get('signing')=='dream-v1'}
    # Rotating a role token should normally update the same account entry.
    identity=token
    try:
        import base64
        role_id=json.loads(base64.b64decode(token+'===' )).get('roleId')
        if role_id: identity='role:'+str(role_id)
    except (ValueError,TypeError,AttributeError,UnicodeError):
        pass
    fingerprint=hashlib.sha256((base+'|'+identity).encode()).hexdigest()
    return credentials,fingerprint


class PublicResolver(aiohttp.abc.AbstractResolver):
    """Resolve once for each connection; reject local/metadata/service addresses."""
    async def resolve(self, host, port=0, family=socket.AF_INET):
        try:
            infos=await asyncio.get_running_loop().getaddrinfo(host,port,type=socket.SOCK_STREAM)
        except OSError:
            raise GameError('network') from None
        result=[]
        for fam,_,proto,_,address in infos:
            ip=ipaddress.ip_address(address[0])
            if not ip.is_global:
                raise GameError('endpoint')
            result.append({'hostname':host,'host':str(ip),'port':port,'family':fam,'proto':proto,'flags':0})
        if not result: raise GameError('network')
        return result
    async def close(self):
        pass


class GameClient:
    allowed_commands = frozenset(COMMANDS)

    def __init__(self, credentials, *, connector=None):
        self.credentials=credentials
        self.connector=connector
        self.seq=0; self.ack=0; self.received_seq=0
        self.dictionary=[]; self.pending={}; self.tasks=[]
        self.merge=None; self.merge_size=0
        self.ws=None; self.session=None
        self.server_time_ms=None

    async def __aenter__(self):
        creds=self.credentials
        # Numeric URLs bypass aiohttp's DNS resolver; validate them explicitly.
        host=urlsplit(creds['url']).hostname
        try: ip=ipaddress.ip_address(host)
        except ValueError: ip=None
        if ip is not None and not ip.is_global and self.connector is None:
            raise GameError('endpoint')
        connector=self.connector or aiohttp.TCPConnector(resolver=PublicResolver(),use_dns_cache=False)
        trace=aiohttp.TraceConfig()
        async def reject_redirect(*_): raise GameError('endpoint')
        trace.on_request_redirect.append(reject_redirect)
        self.session=aiohttp.ClientSession(connector=connector,timeout=aiohttp.ClientTimeout(total=20),trace_configs=[trace])
        stamp=int(time.time()*1000)
        conn={'roleToken':creds['roleToken'],'version':creds['version'],
              'sessId':stamp*100+secrets.randbelow(100),'connId':stamp,'isRestore':0}
        query={'p':json.dumps(conn,separators=(',',':'),ensure_ascii=False),'e':creds['encoding'],
               'cv':str(creds['connVer']),'perMessageDeflate':'0',**creds.get('extras',{})}
        if creds.get('frameSize'): query['fs']=str(creds['frameSize'])
        try:
            # Redirects must never forward a game token to another origin.
            self.ws=await self.session.ws_connect(creds['url']+'?'+urlencode(query),
                 max_msg_size=MAX_BYTES,compress=0,autoping=True,
                 timeout=aiohttp.ClientWSTimeout(ws_close=5,ws_receive=18))
            # Trace rejection prevents redirect follow; verify the final origin too.
            final=self.ws._response.url
            initial=urlsplit(creds['url'])
            if final.host!=initial.hostname or final.port!=(initial.port or (443 if initial.scheme=='wss' else 80)):
                raise GameError('endpoint')
            if creds['connVer']>=3:
                await self.ws.send_bytes(b'\x03')
                msg=await self.ws.receive(timeout=10)
                if msg.type!=aiohttp.WSMsgType.BINARY or msg.data!=b'\x03':
                    raise GameError('handshake')
            elif creds['connVer']==2:
                await self.ws.send_bytes(b'\x03')
            self.tasks=[asyncio.create_task(self._reader()),asyncio.create_task(self._heartbeat())]
            return self
        except BaseException:
            await self.__aexit__(None,None,None)
            raise

    async def __aexit__(self,*_):
        for task in self.tasks: task.cancel()
        for task in self.tasks:
            with contextlib.suppress(asyncio.CancelledError,Exception): await task
        for future in self.pending.values():
            if not future.done(): future.set_exception(GameError('disconnected'))
        if self.ws: await self.ws.close()
        if self.session: await self.session.close()

    async def _send(self,value):
        data=wire_encode(value,self.credentials['encoding'])
        size=self.credentials.get('frameSize',0)
        if size and len(data)>size:
            await self.ws.send_bytes(struct.pack('<II',1836213824,len(data)))
            for offset in range(0,len(data),size): await self.ws.send_bytes(data[offset:offset+size])
        else: await self.ws.send_bytes(data)

    def _join(self,data):
        if self.merge is None and len(data)>=8 and struct.unpack_from('<I',data)[0]==1836213824:
            self.merge_size=struct.unpack_from('<I',data,4)[0]
            if not 1<=self.merge_size<=MAX_BYTES: raise ProtocolError('Invalid multipart length')
            self.merge=bytearray();data=data[8:]
        if self.merge is None: return data
        self.merge.extend(data)
        if len(self.merge)>self.merge_size: raise ProtocolError('Multipart overflow')
        if len(self.merge)<self.merge_size: return None
        result=bytes(self.merge);self.merge=None
        return result

    async def _reader(self):
        failure='disconnected'
        try:
            async for msg in self.ws:
                if msg.type!=aiohttp.WSMsgType.BINARY:
                    raise GameError('protocol')
                data=self._join(msg.data)
                if not data or len(data)<=1: continue
                outer=wire_decode(data,self.dictionary)
                if not isinstance(outer,dict): raise GameError('protocol')
                if type(outer.get('time')) is int and outer['time']>0:
                    self.server_time_ms=outer['time']
                seq=outer.get('seq',0)
                if not isinstance(seq,int): raise GameError('protocol')
                if seq>0:
                    if seq<=self.received_seq: continue
                    if seq!=self.received_seq+1: raise GameError('sequence')
                    self.received_seq=seq; self.ack=seq
                body=outer.get('body')
                if isinstance(body,bytes): body=decode(body,self.dictionary)
                cmd=str(outer.get('cmd','')).lower()
                if cmd=='1':
                    if not isinstance(body,list) or not all(isinstance(x,str) for x in body) or len(self.dictionary)+len(body)>MAX_ITEMS:
                        raise GameError('protocol')
                    self.dictionary.extend(body)
                elif cmd in ('_sys/error','_sys/fatal'):
                    raise GameError('authentication')
                response=outer.get('resp')
                future=self.pending.get(response)
                if future and not future.done():
                    future.set_result({'code':outer.get('code',0),'body':body,'cmd':cmd})
                self.on_message(cmd,body,outer)
        except ProtocolError:
            failure='protocol'
        except GameError as exc:
            failure=exc.kind
        except (aiohttp.ClientError,OSError,ValueError):
            failure='network'
        finally:
            for future in self.pending.values():
                if not future.done(): future.set_exception(GameError(failure))

    async def _heartbeat(self):
        try:
            while True:
                await asyncio.sleep(5)
                if self.ack:
                    ack=self.ack; self.ack=0
                    await self._send({'ack':ack,'cmd':'_sys/ack','time':int(time.time()*1000)})
                else: await self.ws.send_bytes(b'\0')
        except (aiohttp.ClientError,OSError):
            await self.ws.close()

    def on_message(self,command,body,envelope):
        pass

    async def request(self,command,params=None):
        if command not in self.allowed_commands: raise GameError('unsupported')
        if self.ws.closed or self.tasks[0].done(): raise GameError('disconnected')
        self.seq+=1;ack=self.ack;self.ack=0
        request_seq=self.seq
        future=asyncio.get_running_loop().create_future()
        self.pending[self.seq]=future
        try:
            await self._send(packet(command,params or {},self.seq,int(time.time()*1000),
                     self.credentials['roleToken'],ack,signing=self.credentials.get('signing',False)))
            result=await asyncio.wait_for(future,15)
            # Like the observed client, correlate by resp/seq. The game can use
            # a shared reply name (e.g. SyncRewardResp) for errors or rewards.
            if result['code']!=0: raise GameError('rejected',result['code'])
            return result['body']
        except asyncio.TimeoutError:
            raise GameError('uncertain') from None
        finally:
            self.pending.pop(request_seq,None)


def role_summary(body, credentials=None):
    if not isinstance(body,dict): raise GameError('role_shape')
    role=body.get('role',body)
    if not isinstance(role,dict): raise GameError('role_shape')
    rid=role.get('roleId',role.get('id'))
    if not isinstance(rid,(int,str)) or not str(rid).isdigit() or int(rid)<=0:
        raise GameError('role_shape')
    name=role.get('name',role.get('nickName',''))
    summary={'roleId':str(rid),'name':str(name)[:80],
             'level':role.get('level') if isinstance(role.get('level'),int) else None}
    if credentials is not None:
        expected_role = credentials.get('expectedRoleId')
        if expected_role is not None:
            if (isinstance(expected_role, bool) or not isinstance(expected_role, (int, str))
                    or not str(expected_role).isascii() or not str(expected_role).isdigit()
                    or int(expected_role) <= 0 or int(expected_role) != int(rid)):
                raise GameError('role_shape')
        summary.update({key:credentials[key] for key in
            ('sessionProvider','serverId','zoneId','regionId','zoneName','regionName')
            if credentials.get(key) is not None})
        summary.setdefault('sessionProvider','cs')
        server_id=role.get('serverId')
        if server_id is not None:
            if (isinstance(server_id,bool) or not isinstance(server_id,(int,str))
                    or not str(server_id).isascii() or not str(server_id).isdigit() or int(server_id)<=0):
                raise GameError('role_shape')
            expected=credentials.get('serverId')
            if expected is not None and str(expected)!=str(server_id):raise GameError('role_shape')
            summary['serverId']=int(server_id)
    return summary
