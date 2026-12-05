"""Signed Dream/DF salt connection, including provider-routed /agent1 fields.

Normal login clients retain their role-only allowlists. This transport is
selected only by the salt/club workflows and exposes no consumable revival.
"""
from __future__ import annotations
import asyncio
import ipaddress
import json
import secrets
import time
from urllib.parse import urlsplit
import aiohttp
from game_client import GameClient, GameError, PublicResolver, role_summary
from protocol import MAX_BYTES
from salt import SaltClient, SALT_READ, SALT_WRITE, point


class NativeSaltClient(SaltClient):
    allowed_commands = frozenset({'role_getroleinfo'}) | SALT_READ | SALT_WRITE

    async def __aenter__(self):
        creds = self.credentials
        if (creds.get('sessionProvider') not in ('dream', 'dianfeng')
                or creds.get('signing') is not True or creds.get('encoding') != 'x'
                or creds.get('connVer') != 0):
            raise GameError('unsupported')
        endpoint = urlsplit(creds['url'])
        if (endpoint.scheme not in ('ws', 'wss') or not endpoint.hostname
                or endpoint.path not in ('/agent', '/agent1', '/agent2')
                or endpoint.query or endpoint.fragment or endpoint.username or endpoint.password):
            raise GameError('endpoint')
        try:
            address = ipaddress.ip_address(endpoint.hostname)
        except ValueError:
            address = None
        if address is not None and not address.is_global and self.connector is None:
            raise GameError('endpoint')
        trace = aiohttp.TraceConfig()
        async def reject_redirect(*_):
            raise GameError('endpoint')
        trace.on_request_redirect.append(reject_redirect)
        self.session = aiohttp.ClientSession(
            connector=self.connector or aiohttp.TCPConnector(resolver=PublicResolver(), use_dns_cache=False),
            timeout=aiohttp.ClientTimeout(total=20), trace_configs=[trace], trust_env=False)
        stamp = int(time.time() * 1000)
        connection = {'roleToken': creds['roleToken'], 'sessId': stamp * 100 + secrets.randbelow(100),
                      'connId': stamp, 'isRestore': 0}
        extras = creds.get('extras', {})
        if (type(extras) is not dict or any(k not in ('sid','sid2','lang','ck')
                or type(v) is not str or len(v)>160 for k,v in extras.items())):
            await self.__aexit__(None,None,None)
            raise GameError('protocol')
        query = {'p': json.dumps(connection, separators=(',', ':')), 'e': 'x',
                 'perMessageDeflate': '0', **extras}
        try:
            self.ws = await self.session.ws_connect(creds['url'], params=query, max_msg_size=MAX_BYTES,
                compress=0, autoping=True, timeout=aiohttp.ClientWSTimeout(ws_close=5, ws_receive=18))
            final = self.ws._response.url
            if final.host != endpoint.hostname or final.port != (endpoint.port or (443 if endpoint.scheme == 'wss' else 80)):
                raise GameError('endpoint')
            self.tasks = [asyncio.create_task(self._reader()), asyncio.create_task(self._heartbeat())]
            return self
        except aiohttp.WSServerHandshakeError as error:
            await self.__aexit__(None,None,None)
            if error.status in (401,403):
                raise GameError('authentication') from None
            raise
        except BaseException:
            await self.__aexit__(None,None,None)
            raise

    async def request(self, command, params=None):
        if command not in self.allowed_commands:
            raise GameError('unsupported')
        if type(params) is not dict:
            raise GameError('unsupported_parameters')
        if command == 'role_getroleinfo':
            if params != self.credentials.get('roleParams'):
                raise GameError('unsupported_parameters')
            result = await GameClient.request(self, command, params)
            role_summary(result, self.credentials)
            return result
        if command in ('legion_getinfo','legion_getbattlefield'):
            valid = params == {}
        else:
            field_id = params.get('battlefieldId')
            valid = type(field_id) is str and 0 < len(field_id) <= 256
            expected = {'battlefieldId'}
            if command == 'war_enterbattlefield':
                expected.add('useGzip');valid = valid and params.get('useGzip') is False
            elif command == 'war_startmarch':
                expected.add('target');valid = valid and point(params.get('target')) is not None
            elif command == 'war_speedup':
                expected.add('marchId');valid = valid and type(params.get('marchId')) is int and params['marchId']>0
            elif command == 'war_startattackbuilding':
                expected.add('buildingId');valid = valid and type(params.get('buildingId')) is str and params['buildingId'].count('_')==1
            elif command == 'war_startbattle':
                expected.add('targetCodeId');valid = valid and type(params.get('targetCodeId')) is int and params['targetCodeId']>0
            elif command == 'war_setbattleteam':
                expected.update(('battleTeam','lordWeaponId','petUId'))
                team = params.get('battleTeam')
                valid = (valid and type(team) is dict and 0 < len(team) <= 5
                    and all(str(k) in ('0','1','2','3','4') and type(v) is int and v>0 for k,v in team.items())
                    and type(params.get('lordWeaponId')) is int and params['lordWeaponId']>=0
                    and type(params.get('petUId')) is str and len(params['petUId'])<=160)
            valid = valid and set(params)==expected
        if not valid:
            raise GameError('unsupported_parameters')
        return await SaltClient.request(self, command, params)
