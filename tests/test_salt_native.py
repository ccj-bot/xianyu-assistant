"""Local signed-wire tests; no live login or real game mutation."""
import copy
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
from game_client import GameError
from dream_session import DreamClient
from dianfeng_login import DianfengClient
from protocol import decode, wire_decode, wire_encode
from salt import Field, formation, salt_credentials
from salt_native import NativeSaltClient
from session_hub import SessionHub
from jobs import Runner
from test_salt import snapshot


def credentials(provider, url='ws://salt.example/agent1'):
    return {'sessionProvider':provider,'url':url,'roleToken':'offline-native-token',
        'signing':True,'encoding':'x','connVer':0,'frameSize':0,
        'roleParams':{'platform':'hortor'},'expectedRoleId':'100',
        'extras':{'lang':'chinese','sid2':'agent1'}}


class SaltNativeTest(unittest.IsolatedAsyncioTestCase):
    async def test_provider_routing_does_not_expand_normal_clients(self):
        hub=SessionHub()
        for provider in ('dream','dianfeng'):
            c=credentials(provider)
            routed=salt_credentials(c,{'battlefieldId':'test','domainName':'ws://salt.example/agent1','sid':'agent1'})
            self.assertIsInstance(hub.salt_client(routed),NativeSaltClient)
            self.assertEqual(routed['extras']['sid2'],'agent1')
        self.assertEqual(DreamClient.allowed_commands,{'role_getroleinfo'})
        self.assertEqual(DianfengClient.allowed_commands,{'role_getroleinfo'})
        for provider in ('cs','dream','dianfeng'):
            with self.assertRaises(GameError):
                salt_credentials(credentials(provider),{'battlefieldId':'test','domainName':'ws://salt.example/agent1?token=x'})
        with self.assertRaises(GameError):hub.salt_client({'sessionProvider':'wushuang'})

    async def test_native_agent1_keeps_sid2_and_signed_packets(self):
        calls=[]
        async def agent(request):
            self.assertEqual(request.query['sid2'],'agent1')
            self.assertNotIn('version',json.loads(request.query['p']))
            ws=web.WebSocketResponse();await ws.prepare(request)
            async for msg in ws:
                if len(msg.data)<=1:continue
                envelope=wire_decode(msg.data);calls.append(envelope)
                self.assertEqual(decode(envelope['body']),{'battlefieldId':'test'})
                self.assertIn('sign',envelope)
                await ws.send_bytes(wire_encode({'seq':len(calls),'resp':envelope['seq'],
                    'cmd':'war_getbattlefieldinforesp','code':0,'body':snapshot()},'x'))
            return ws
        app=web.Application();app.router.add_get('/agent1',agent)
        server=TestServer(app);await server.start_server()
        try:
            for provider in ('dream','dianfeng'):
                calls.clear()
                c=credentials(provider,str(server.make_url('/agent1')).replace('http:','ws:'))
                async with NativeSaltClient(c,connector=aiohttp.TCPConnector()) as client:
                    result=await client.request('war_getbattlefieldinfo',{'battlefieldId':'test'})
                    self.assertEqual(Field(result,'100').code,1)
            self.assertEqual(len(calls),1)
        finally:await server.close()

    async def test_401_reports_expired_login_for_native_and_normal_dream(self):
        async def denied(_):return web.Response(status=401)
        app=web.Application();app.router.add_get('/agent',denied)
        server=TestServer(app);await server.start_server()
        try:
            for cls,provider in ((NativeSaltClient,'dream'),(NativeSaltClient,'dianfeng'),(DreamClient,'dream')):
                c=credentials(provider,str(server.make_url('/agent')).replace('http:','ws:'))
                with self.assertRaises(GameError) as caught:
                    async with cls(c,connector=aiohttp.TCPConnector()):pass
                self.assertEqual(caught.exception.kind,'authentication')
        finally:await server.close()

    async def test_unrelated_writes_and_malformed_mutations_never_reach_wire(self):
        client=NativeSaltClient(credentials('dianfeng'))
        for cmd,args in [('war_resurrect',{'battlefieldId':'test'}),('mail_claimallattachment',{}),
            ('war_startmarch',{'battlefieldId':'test','target':{'x':True,'y':2}}),
            ('war_speedup',{'battlefieldId':'test','marchId':True}),
            ('war_setbattleteam',{'battlefieldId':'test','battleTeam':{'0':True},'lordWeaponId':9,'petUId':''})]:
            with self.subTest(command=cmd),self.assertRaises(GameError):await client.request(cmd,args)

    async def test_eliminated_legion_stops_even_with_remaining_free_revives(self):
        body=snapshot();body['battlefield']['endTime']=2**31
        body['battlefield']['legions']={'10':{'state':'eliminated'}}
        body['battlefield']['roles']['1'].update(state='over',reviveTimes=2)
        self.assertTrue(Runner._salt_ended(Field(body,'100')))
        with self.assertRaises(GameError):
            salt_credentials(credentials('dream'),{'battlefieldId':'test','domainName':'ws://127.0.0.1:18081/agent'})

    async def test_free_deploy_preserves_salt_weapon_pet_and_requires_confirmation(self):
        before=snapshot();before['battlefield']['endTime']=2**31
        own=before['battlefield']['roles']['1']
        own.update(state='watching',battleTeam={'0':110},lordWeaponId=9,petUId='pet-existing')
        expected=formation({'role':{'battleTeam':{'0':{'heroId':121}}}},own)
        self.assertEqual(expected,{'battleTeam':{'0':110},'lordWeaponId':9,'petUId':'pet-existing'})
        for good in (True,False):
            after=copy.deepcopy(before)
            after['battlefield']['roles']['1']['state']='idle' if good else 'watching'
            runner=object.__new__(Runner);runner.store=SimpleNamespace(log=Mock())
            runner.checkpoint=AsyncMock();runner._salt_snapshot=AsyncMock(return_value=Field(after,'100'))
            client=SimpleNamespace(request=AsyncMock(side_effect=GameError('uncertain')))
            if good:
                await runner._salt_deploy('j','a',client,None,Field(before,'100'),{})
            else:
                with self.assertRaises(GameError):await runner._salt_deploy('j','a',client,None,Field(before,'100'),{})
            self.assertEqual(client.request.await_count,1)
            self.assertEqual(client.request.call_args.args[0],'war_setbattleteam')
