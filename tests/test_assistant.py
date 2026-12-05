"""Offline checks only. Fake game responses never count as live compatibility."""
from __future__ import annotations
import asyncio
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer,TestClient
import protocol
from game_client import GameClient,GameError,normalize_session,role_summary
from storage import Store,protect
from jobs import Runner
from app import make_app


class CodecTest(unittest.TestCase):
    def test_real_client_oracles(self):
        data=json.loads(Path(__file__).with_name('codec_vectors.json').read_text(encoding='utf8'))
        for vector in data['ordinary']:
            with self.subTest(value=vector['value']):
                self.assertEqual(protocol.encode(vector['value']).hex(),vector['hex'])
                self.assertEqual(protocol.decode(bytes.fromhex(vector['hex'])),vector['value'])
        vector=data['dictionary']
        self.assertEqual(protocol.encode(vector['value'],vector['dictionary']).hex(),vector['hex'])
        self.assertEqual(protocol.decode(bytes.fromhex(vector['hex']),vector['dictionary']),vector['value'])

    def test_encodings_and_binary(self):
        value={'repeated':['重复','重复'],'binary':bytes(range(256)),'long':1700000000000}
        for encoding in ('','x','lx'):
            for key in (2,17,131,249):
                self.assertEqual(protocol.wire_decode(protocol.wire_encode(value,encoding,key=key)),value)

    def test_reject_malformed(self):
        for data in (b'',b'\x63\x01',b'\x05\x02x',b'\x09\xff\xff\xff\xff\x7f',b'pl00',b'px00',b'\x00\x00',b'\x05\x01\xff'):
            with self.subTest(data=data):
                with self.assertRaises(protocol.ProtocolError):protocol.wire_decode(data)
        with self.assertRaises(protocol.ProtocolError):protocol.decode(protocol.encode(0)+b'\0')
        with self.assertRaises(protocol.ProtocolError):protocol.encode(float('nan'))

    def test_target_unsigned_and_optional_dream_signature(self):
        self.assertNotIn('sign',protocol.packet('role_getroleinfo',{},1,123))
        self.assertEqual(len(protocol.packet('role_getroleinfo',{},1,123,'test',signing=True)['sign']),32)

    def test_role_requires_identity(self):
        for value in ({},{'code':0},{'role':{}},None):
            with self.assertRaises(GameError):role_summary(value)
        self.assertEqual(role_summary({'role':{'roleId':42,'name':'测试'}})['roleId'],'42')

    def test_session_import(self):
        creds,fingerprint=normalize_session({'url':'ws://game.xyzw.rest/agent','roleToken':'fixture','encoding':'x'})
        self.assertEqual(creds['encoding'],'x');self.assertEqual(len(fingerprint),64)
        for url in ('file:///agent','ws://user:password@game.xyzw.rest/agent','ws://game.xyzw.rest/admin'):
            with self.assertRaises(ValueError):normalize_session({'url':url,'roleToken':'fixture'})


class StorageTest(unittest.TestCase):
    def test_dpapi_and_restart(self):
        secret=b'fixture-only-not-a-game-credential'
        encrypted=protect(secret)
        self.assertNotIn(secret,encrypted)
        self.assertEqual(protect(encrypted,decrypt=True),secret)
        with tempfile.TemporaryDirectory() as tmp:
            store=Store(tmp)
            account=store.save_account('测试','创世','测试组',{'roleToken':secret.decode()},'fixture')
            self.assertEqual(store.account(account)['credentials']['roleToken'],secret.decode())
            self.assertNotIn('secret',store.accounts()[0]);self.assertNotIn('credentials',store.accounts()[0])
            store.execute("INSERT INTO jobs(id,action,state,created_at) VALUES('restart','daily','running','fixture')")
            store.execute("INSERT INTO items(job_id,account_id,state) VALUES('restart',?,'running')",(account,))
            store.db.close();store=Store(tmp)
            self.assertEqual(store.rows('SELECT state FROM jobs')[0]['state'],'interrupted')
            self.assertEqual(store.rows('SELECT state FROM items')[0]['state'],'interrupted')
            store.db.close()


class ConnectionTest(unittest.IsolatedAsyncioTestCase):
    async def test_handshake_dictionary_and_response_correlation(self):
        observed=[];dictionary=['body','role','roleId','name','cmd','seq','resp','code']
        async def game(request):
            ws=web.WebSocketResponse();await ws.prepare(request)
            message=await ws.receive();self.assertEqual(message.data,b'\x03');await ws.send_bytes(b'\x03')
            await ws.send_bytes(protocol.encode({'cmd':'1','seq':1,'body':protocol.encode(dictionary)}))
            async for message in ws:
                if message.type!=aiohttp.WSMsgType.BINARY or len(message.data)<=1:continue
                packet=protocol.wire_decode(message.data);observed.append(packet['cmd'])
                body=protocol.encode({'role':{'roleId':42,'name':'离线测试'}},dictionary)
                # Actual 创世 may use a shared reply name; resp links the request.
                response=protocol.encode({'cmd':'syncrewardresp','resp':packet['seq'],'seq':2,'code':0,'body':body},dictionary)
                await ws.send_bytes(struct.pack('<II',1836213824,len(response)))
                await ws.send_bytes(response[:7]);await ws.send_bytes(response[7:])
            return ws
        app=web.Application();app.router.add_get('/agent',game)
        async with TestServer(app) as server:
            creds={'url':str(server.make_url('/agent')).replace('http://','ws://'),'roleToken':'offline',
                   'version':'test','encoding':'x','connVer':3,'frameSize':0,'extras':{}}
            async with GameClient(creds,connector=aiohttp.TCPConnector()) as client:
                result=await client.request('role_getroleinfo')
                self.assertEqual(role_summary(result)['roleId'],'42')
        self.assertEqual(observed,['role_getroleinfo'])

    async def test_private_destination_blocked(self):
        creds={'url':'ws://127.0.0.1:1/agent','roleToken':'offline','version':'test','encoding':'','connVer':0}
        with self.assertRaises(GameError):
            async with GameClient(creds):pass


class QueueTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory();self.store=Store(self.temp.name)
        self.runner=None
    async def asyncTearDown(self):
        if self.runner:await self.runner.close()
        self.store.db.close();self.temp.cleanup()

    def account(self,i,verified=True):
        account=self.store.save_account('测试'+str(i),'创世','测试组',{'roleToken':'fixture'+str(i)},str(i))
        if verified:self.store.mark_account(account,'verified',{'roleId':'42'})
        return account

    async def test_bounded_concurrency_and_no_duplicate_account(self):
        live=0;peak=0;requests=[];gate=asyncio.Event();admitted=asyncio.Event()
        class Fake:
            def __init__(self,credentials):pass
            async def __aenter__(self):
                nonlocal live,peak
                live+=1;peak=max(peak,live)
                if live==3:admitted.set()
                await gate.wait();return self
            async def __aexit__(self,*_):
                nonlocal live
                live-=1
            async def request(self,command,params):
                requests.append(command);return {'role':{'roleId':42,'name':'fixture'}}
        self.runner=Runner(self.store,client_factory=Fake)
        accounts=[self.account(i) for i in range(7)]
        job=self.runner.create('probe',accounts)
        with self.assertRaises(ValueError):self.runner.create('probe',[accounts[0]])
        await asyncio.wait_for(admitted.wait(),2);self.assertEqual(peak,3);gate.set()
        await asyncio.gather(*list(self.runner.tasks.values()))
        self.assertEqual(len(requests),7)
        self.assertEqual(self.store.rows('SELECT state FROM jobs WHERE id=?',(job,))[0]['state'],'done')

    async def test_failure_never_counts_as_done_and_blocks_daily(self):
        calls=[]
        class Fake:
            def __init__(self,credentials):pass
            async def __aenter__(self):return self
            async def __aexit__(self,*_):pass
            async def request(self,command,params):calls.append(command);raise GameError('uncertain')
        self.runner=Runner(self.store,client_factory=Fake)
        account=self.account(1,verified=False)
        with self.assertRaises(ValueError):self.runner.create('daily',[account])
        job=self.runner.create('probe',[account]);await asyncio.gather(*list(self.runner.tasks.values()))
        self.assertEqual(calls,['role_getroleinfo'])
        self.assertEqual(self.store.rows('SELECT state FROM items WHERE job_id=?',(job,))[0]['state'],'uncertain')

    async def test_pause_then_stop_issues_no_requests(self):
        calls=[]
        class Fake:
            def __init__(self,credentials):calls.append('connected')
            async def __aenter__(self):return self
            async def __aexit__(self,*_):pass
        self.runner=Runner(self.store,client_factory=Fake)
        job=self.runner.create('probe',[self.account(1)])
        self.runner.control(job,'pause');await asyncio.sleep(.1)
        self.assertEqual(calls,[])
        self.runner.control(job,'stop');await asyncio.gather(*list(self.runner.tasks.values()))
        self.assertEqual(calls,[])
        self.assertEqual(self.store.rows('SELECT state FROM items')[0]['state'],'stopped')


class ApiTest(unittest.IsolatedAsyncioTestCase):
    async def test_access_control_and_no_credential_leak(self):
        with tempfile.TemporaryDirectory() as tmp:
            store=Store(tmp)
            store.save_account('offline','创世','组',{'roleToken':'NEVER_RETURN_THIS_VALUE'},'fixture')
            hosts=set();app=make_app(tmp,{'127.0.0.1'},hosts,store=store)
            async with TestClient(TestServer(app)) as client:
                hosts.add(client.server.host+':'+str(client.server.port))
                response=await client.get('/api/state');self.assertEqual(response.status,200)
                self.assertNotIn('NEVER_RETURN_THIS_VALUE',await response.text())
                response=await client.post('/api/jobs',json={'action':'salt','accounts':[]})
                self.assertEqual(response.status,400)
                response=await client.post('/api/schedule',json={'enabled':False,'time':'08:05','group':'全部'},headers={'Origin':'https://external.invalid'})
                self.assertEqual(response.status,403)
                response=await client.get('/api/health',headers={'Host':'external.invalid'})
                self.assertEqual(response.status,403)


if __name__=='__main__':unittest.main(verbosity=2)
