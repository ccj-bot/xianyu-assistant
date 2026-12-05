import tempfile,unittest
from aiohttp.test_utils import TestClient,TestServer
from app import make_app
from storage import Store
from dream_farm import save_login
from tests.test_legacy_draw_integration import OfflineHub,OfflineRunner

class FarmApiTests(unittest.IsolatedAsyncioTestCase):
 async def asyncSetUp(self):
  self.temp=tempfile.TemporaryDirectory();self.store=Store(self.temp.name)
  self.aid=self.store.save_verified_account('account','梦想','group',{'url':'ws://fixture.invalid/agent','roleToken':'offline','sessionProvider':'dream','serverId':26501},{'roleId':'42','serverId':26501,'sessionProvider':'dream'})
  save_login(self.store,self.aid,'fixture','password',26501);hosts=set();hub=OfflineHub()
  self.app=make_app(self.temp.name,{'127.0.0.1'},hosts,store=self.store,runner_factory=lambda store,session_hub:OfflineRunner(store,session_hub=hub,client_factory=hub.refuse),session_hub=hub)
  self.client=TestClient(TestServer(self.app));await self.client.start_server();hosts.add(self.client.server.host+':'+str(self.client.server.port))
 async def asyncTearDown(self):await self.client.close();self.temp.cleanup()
 async def test_start_pause_and_projection_hide_identity_and_credentials(self):
  for action in ('start','pause','resume','stop'):
   r=await self.client.post('/api/dream-farm?provider=dream',json={'accounts':[self.aid],'action':action});self.assertEqual(r.status,200)
   view=(await r.json())['dreamFarms'][self.aid];self.assertNotIn('identity',view);self.assertNotIn('password',str(view))
  r=await self.client.get('/api/state?provider=dream&view=compact');self.assertIn(self.aid,(await r.json())['dreamFarms'])
  r=await self.client.get('/api/state?provider=cs&view=compact');self.assertEqual((await r.json())['dreamFarms'],{})
 async def test_other_provider_cannot_start_or_register_dream_accounts(self):
  r=await self.client.post('/api/dream-farm?provider=cs',json={'accounts':[self.aid],'action':'start'});self.assertEqual(r.status,400)
  r=await self.client.post('/api/dream-farm/batches?provider=cs',json={'count':1,'regionId':26501,'group':'test','requestId':'a'*32});self.assertEqual(r.status,400)
 async def test_registration_click_is_durable_and_duplicate_request_is_same_batch(self):
  data={'count':20,'regionId':26501,'group':'test','requestId':'a'*32}
  a=await self.client.post('/api/dream-farm/batches?provider=dream',json=data);b=await self.client.post('/api/dream-farm/batches?provider=dream',json=data)
  self.assertEqual(a.status,200);self.assertEqual(await a.json(),await b.json())
  r=await self.client.get('/api/dream-farm/batches?provider=dream');value=await r.json();self.assertEqual(len(value['batches']),1);self.assertNotIn('password',str(value))
 async def test_region_stats_only_on_dream_overview(self):
  await self.client.post('/api/dream-farm/batches?provider=dream',json={'count':20,'regionId':26501,'group':'test','requestId':'b'*32,'drawUntilExhausted':True})
  r=await self.client.get('/api/state?provider=dream&view=compact');data=await r.json()
  self.assertEqual(data['dreamFarmRegions']['regions'][0]['planned'],20)
  r=await self.client.get('/api/state?provider=cs&view=compact');self.assertNotIn('dreamFarmRegions',await r.json())
