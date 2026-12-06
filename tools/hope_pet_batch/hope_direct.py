"""Normal Hope web login and a read of the signed-in role.

The game prefix comes from this client's public server list. This adapter never
forwards credentials to the separate authority in that list or follows redirects.
"""
from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import re
import secrets
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
import uuid

ROOT = Path(__file__).resolve().parents[2]
if not (ROOT / 'game_client.py').is_file():
    ROOT = Path('C:/Services/XianyuAssistant')
sys.path.insert(0, str(ROOT))

import aiohttp
from account_onboarding import select_existing_role
from game_client import GameClient, GameError, PublicResolver
from protocol import ProtocolError, decode, packet, wire_decode, wire_encode

ORIGIN = 'http://43.249.194.189:30002'
GATEWAY = ORIGIN + '/__proxy/28080'
AUTH_ORIGIN = 'http://43.249.194.189:28082'
ZONE = 1102
RETIREMENTS_PATH = Path(__file__).with_name('account-retirements.json')


def read_retirements(path):
    if not path.is_file():
        return None
    value = json.loads(path.read_text(encoding='utf-8'))
    if (not isinstance(value, dict)
            or any(not isinstance(value.get(key), list)
                   or any(not isinstance(name, str) for name in value[key])
                   for key in ('sold', 'personal'))):
        raise ValueError('invalid local account exclusions')
    return {key: tuple(value[key]) for key in ('sold', 'personal')}


RETIREMENTS = read_retirements(RETIREMENTS_PATH)
SOLD_ACCOUNTS = frozenset(RETIREMENTS['sold'] if RETIREMENTS else ())
EXCLUDED_ACCOUNTS = SOLD_ACCOUNTS | frozenset(RETIREMENTS['personal'] if RETIREMENTS else ())
BLOCKED_LOGIN_ACCOUNTS = EXCLUDED_ACCOUNTS
# These are the defaults of the reachable web login page.
WEB_CODE_VERSION = '2.36.15'
WEB_VERSION = '2.36.15-web'
MAX_HTTP_BYTES = 2_000_000


class DirectError(Exception):
    pass


def require_private_retirements():
    current = read_retirements(RETIREMENTS_PATH)
    if current is None:
        raise DirectError('missing_local_account_exclusions')
    if current != RETIREMENTS:
        raise DirectError('account_exclusions_changed_restart')


def number(value):
    return int(value) if type(value) in (str, int) and str(value).isascii() and str(value).isdigit() else 0


def report(stage, **summary):
    print(json.dumps({'stage': stage, **summary}, ensure_ascii=True), flush=True)


async def response(session, method, url, *, binary=False, **kwargs):
    parts = urlsplit(url)
    if parts.netloc != urlsplit(ORIGIN).netloc or parts.scheme != 'http' or parts.username:
        raise DirectError('endpoint_mismatch')
    try:
        async with session.request(method, url, allow_redirects=False, **kwargs) as reply:
            if reply.status != 200:
                raise DirectError('http_' + str(reply.status))
            data = bytearray()
            async for block in reply.content.iter_chunked(32768):
                data.extend(block)
                if len(data) > MAX_HTTP_BYTES:
                    raise DirectError('response_too_large')
        return wire_decode(bytes(data)) if binary else json.loads(data)
    except (aiohttp.ClientError, OSError, asyncio.TimeoutError):
        raise DirectError('transport') from None
    except (ValueError, ProtocolError):
        raise DirectError('unexpected_response') from None


async def official_gateway(session):
    raw = await response(session, 'GET', ORIGIN + '/serverlist.json')
    rows = [raw] if isinstance(raw, dict) else raw
    if not isinstance(rows, list):
        raise DirectError('invalid_discovery')
    choices = [x for x in rows if isinstance(x, dict) and number(x.get('server_id')) == ZONE]
    if len(choices) != 1 or choices[0].get('server_addr') != GATEWAY:
        raise DirectError('game_gateway_changed')
    for attempt in range(4):
        regions = await response(session, 'GET', GATEWAY + '/player-auth/api/regions')
        if isinstance(regions, dict) and regions.get('success') is True:
            break
        if attempt < 3:
            await asyncio.sleep(attempt + 1)
    else:
        raise DirectError('region_list')
    matches = [x for x in regions.get('list', []) if isinstance(x, dict) and number(x.get('regionId')) == ZONE]
    if len(matches) != 1 or number(matches[0].get('serverId')) != ZONE or matches[0].get('serverUrl', '').rstrip('/') != AUTH_ORIGIN:
        raise DirectError('server_mismatch')
    return matches[0]


async def web_login(session, name, password, region):
    require_private_retirements()
    if name in BLOCKED_LOGIN_ACCOUNTS:
        raise DirectError('account_excluded')
    reply = await response(session, 'POST', GATEWAY + '/login',
        headers={'Origin': ORIGIN, 'Referer': GATEWAY + '/login', 'Accept': '*/*'},
        json={'account': name, 'password': password, 'securityCode': '',
              'serverId': ZONE, 'codeVersion': WEB_CODE_VERSION, 'version': WEB_VERSION})
    if not isinstance(reply, dict) or reply.get('success') is not True:
        raise DirectError('web_login_rejected')
    if (number(reply.get('serverId')) != ZONE or reply.get('account', name) != name
            or str(reply.get('serverUrl') or '').rstrip('/') != region['serverUrl'].rstrip('/')):
        raise DirectError('login_identity_mismatch')
    ticket = reply.get('authTicket')
    if not isinstance(ticket, str) or not 0 < len(ticket) <= 16000:
        raise DirectError('no_auth_ticket')
    report('web_login', server=ZONE, role_id=number(reply.get('roleId')), game_token_present=bool(reply.get('roleToken')))
    return reply


async def rpc(session, path, args):
    return await response(session, 'POST', GATEWAY + path, binary=True,
        data=wire_encode(args, 'lx'),
        headers={'Content-Type': 'application/octet-stream', 'O4e-Encoding': 'lx'})


def rpc_body(reply):
    if not isinstance(reply, dict):
        raise DirectError('rpc_shape')
    if reply.get('code', 0) != 0:
        raise DirectError('rpc_rejected_' + str(number(reply.get('code'))))
    body = reply.get('body')
    if isinstance(body, bytes):
        try:
            body = decode(body)
        except ProtocolError:
            raise DirectError('rpc_body') from None
    if not isinstance(body, dict):
        raise DirectError('rpc_body')
    return body


async def get_game_token(session, login, name, *, exchange=False):
    role_id = number(login.get('roleId'))
    token = login.get('roleToken')
    if not exchange and role_id and isinstance(token, str) and 0 < len(token) <= 16000:
        return role_id, token
    info = {key: login[key] for key in ('account', 'authTicket', 'serverId', 'serverUrl', 'region', 'ip', 'port')
            if key in login}
    info['account'] = name
    common = {'platform':'hortor', 'oriPlatform':'', 'platformExt':'mix',
              'info':json.dumps(info, separators=(',', ':'), ensure_ascii=False)}
    reply = await rpc(session, '/login/serverlist', {**common, 'areaId': 0})
    checked = select_existing_role(reply, ZONE, server_id=ZONE, role_id=role_id or None)
    role_id = number(checked['roleId'])
    if not role_id:
        raise DirectError('no_existing_role')
    report('role_list_verified', role_id=role_id, server=ZONE)
    result = rpc_body(await rpc(session, '/login/authuser', {**common, 'serverId': ZONE,
             'scene': 0, 'referrerInfo': '', 'deviceUniqueId': uuid.uuid4().hex}))
    if number(result.get('roleId')) not in (0,role_id):
        raise DirectError('game_token_identity_mismatch')
    token = result.get('roleToken')
    if not isinstance(token, str) or not 0 < len(token) <= 16000:
        raise DirectError('no_game_token')
    return role_id, token


class HopeRoleClient(GameClient):
    allowed_commands = frozenset({'role_getroleinfo'})


def game_credentials(token, wire_format='lx'):
    require_private_retirements()
    url = urlsplit(GATEWAY)
    return {'url':urlunsplit(('ws', url.netloc, url.path + '/agent', '', '')),
        'roleToken':token,'version':WEB_VERSION,'encoding':wire_format,'connVer':0,
        'frameSize':0,'extras':{'lang':'chinese'},'signing':False}


ROLE_ARGS = {'platform':'hortor','platformExt':'mix','inviteUid':0,'clientVersion':WEB_VERSION,'scene':''}


async def wire_check(session, token, wire_format):
    credentials=game_credentials(token,wire_format)
    stamp=int(time.time()*1000)
    conn={'roleToken':token,'version':WEB_VERSION,'sessId':stamp*100+secrets.randbelow(100),
          'connId':stamp,'isRestore':0}
    query={'p':json.dumps(conn,separators=(',',':')),'e':wire_format,'cv':'0','perMessageDeflate':'0',
           'lang':'chinese'}
    async with session.ws_connect(credentials['url'],params=query,max_msg_size=MAX_HTTP_BYTES) as ws:
        report('socket_upgraded')
        await ws.send_bytes(wire_encode(packet('role_getroleinfo',ROLE_ARGS,1,stamp,token), wire_format))
        dictionary=[]
        for _ in range(3):
            try:
                frame = await ws.receive(timeout=5)
            except asyncio.TimeoutError:
                break
            kind=frame.type.name
            if kind=='BINARY':
                raw=frame.data
                mode='lx' if raw.startswith(b'pl') else 'x' if raw.startswith(b'px') else 'other'
                try:
                    obj=wire_decode(raw,dictionary)
                except ProtocolError as e:
                    cause=str(e.__cause__) if isinstance(e.__cause__,RuntimeError) else ''
                    report('frame',kind=kind,bytes=len(raw),wire=mode,decode_error=str(e),
                           native_error=re.findall(r'\bERROR_[A-Za-z0-9_]+',cause))
                    continue
                cmd=obj.get('cmd') if isinstance(obj,dict) else None
                body=obj.get('body') if isinstance(obj,dict) else None
                body_error=None
                if isinstance(body,bytes):
                    try:
                        body=decode(body,dictionary)
                    except ProtocolError as e:
                        body_error=str(e)
                if str(cmd)=='1' and isinstance(body,list) and all(isinstance(x,str) for x in body):
                    dictionary.extend(body)
                report('frame',kind=kind,bytes=len(raw),wire=mode,
                       command=str(cmd) if cmd is not None and re.fullmatch(r'[\w/]{1,80}',str(cmd),re.ASCII) else None,
                       keys=sorted(set(obj)&{'ack','body','cmd','code','error','resp','seq','time','headers','type'}) if isinstance(obj,dict) else [],
                       counters={k:obj[k] for k in ('ack','code','resp','seq') if isinstance(obj,dict) and type(obj.get(k)) is int},
                       body_type=type(body).__name__,body_error=body_error,dictionary_size=len(dictionary))
            elif kind=='TEXT':
                try:
                    obj=json.loads(frame.data)
                except ValueError:
                    obj={}
                report('frame',kind=kind,characters=len(frame.data),
                       code=obj.get('code') if isinstance(obj,dict) and type(obj.get('code')) is int else None,
                       json_object=bool(obj and isinstance(obj,dict)))
            else:
                report('frame',kind=kind,close_code=frame.data if type(frame.data) is int else None)
                break


async def game_snapshot(role_id, token, wire_format):
    async with HopeRoleClient(game_credentials(token,wire_format)) as game:
        value = await game.request('role_getroleinfo', ROLE_ARGS)
    role = value.get('role',value) if isinstance(value,dict) else None
    if not isinstance(role,dict) or number(role.get('roleId',role.get('id'))) != role_id:
        raise DirectError('role_read_identity_mismatch')
    items = role.get('items',{})
    if not isinstance(items,dict):
        raise DirectError('no_inventory')
    compact = {str(i):number(q.get('quantity')) for i,q in items.items()
               if 37000 <= number(i) < 40000 and isinstance(q,dict) and q.get('quantity')}
    report('role_read',role_id=role_id,server=ZONE,pet_material_items=compact,
        pets=len(role.get('petData',{}).get('pets',{})))


async def verify(name,password,*,check_wire=False,exchange=False,wire_format='lx'):
    trace=aiohttp.TraceConfig()
    async def reject_redirect(*_):
        raise DirectError('endpoint_redirect')
    trace.on_request_redirect.append(reject_redirect)
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(resolver=PublicResolver()),
            timeout=aiohttp.ClientTimeout(total=12), trust_env=False, trace_configs=[trace]) as session:
        region=await official_gateway(session)
        login=await web_login(session,name,password,region)
        role_id,token=await get_game_token(session,login,name,exchange=exchange)
        report('role_binding',role_id=role_id,server=ZONE)
        if check_wire:
            await wire_check(session,token,wire_format)
            return
    await game_snapshot(role_id,token,wire_format)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('account')
    parser.add_argument('--password-stdin',action='store_true')
    parser.add_argument('--wire-check',action='store_true')
    parser.add_argument('--exchange',action='store_true')
    parser.add_argument('--wire-format',choices=('lx','x'),default='lx')
    args=parser.parse_args()
    if not args.account or len(args.account)>64:
        parser.error('invalid account')
    secret = sys.stdin.readline().rstrip('\r\n') if args.password_stdin else getpass.getpass('Hope password: ')
    if not secret or len(secret)>128:
        parser.error('invalid password')
    try:
        asyncio.run(verify(args.account, secret, check_wire=args.wire_check, exchange=args.exchange, wire_format=args.wire_format))
    except DirectError as e:
        report('blocked',reason=str(e))
    except GameError as e:
        report('blocked',reason=e.kind,code=e.code)
    except aiohttp.WSServerHandshakeError as e:
        report('blocked',reason='websocket_upgrade',status=e.status)
    except Exception as e:
        # Network libraries may include a credential-bearing WebSocket URL in
        # their exceptions. Emit only the class here.
        report('blocked',reason=type(e).__name__)
    else:
        return 0
    return 1


if __name__=='__main__':
    raise SystemExit(main())
