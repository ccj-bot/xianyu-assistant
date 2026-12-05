"""Offline HTTP regressions for account-bound local lineup previews."""
import asyncio
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from aiohttp.test_utils import TestClient,TestServer
from app import make_app
from jobs import Runner
from lineup_state import inspect_lineup
from session_hub import SessionHub
from storage import Store


class NoGameHub:
    cs_login=object()
    provider=staticmethod(SessionHub.provider)
    role_params=SessionHub.role_params
    def refuse(self,*args,**kwargs): raise AssertionError('No game transport')
    refresh=prepare_session=client=daily_client=rewards_client=assets_client=weekly_client=redeem_client=refuse


class OfflineRunner(Runner):
    def __init__(self,store,*,session_hub):
        super().__init__(store,session_hub=session_hub,client_factory=session_hub.refuse,
                         salt_factory=session_hub.refuse,club_factory=session_hub.refuse)
    async def scheduler(self): await asyncio.Event().wait()


class LineupApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='lineup-api-')
        self.store=Store(self.temp.name); self.ids={}
        for n,(provider,game) in enumerate((('cs','创世'),('dream','梦想'))):
            summary={'roleId':str(42+n),'serverId':7,'sessionProvider':provider}
            account=self.store.save_verified_account('离线'+game,game,'离线',
                {'url':'ws://offline.invalid/agent','roleToken':'private-fixture',
                 'sessionProvider':provider,'serverId':7},summary)
            self.ids[provider]=account
            lineup=inspect_lineup({'role':{'roleId':42+n,'battleTeam':{'0':101},
                'heroes':{'101':{'heroId':101,'artifactId':1101,'pearlId':5001}}}},
                provider=provider,summary=summary)
            self.store.set_setting('assets:'+account,{'lineup':lineup})
        self.hosts=set();self.hub=NoGameHub()
        self.app=make_app(self.temp.name,{'127.0.0.1'},self.hosts,store=self.store,
                          runner_factory=OfflineRunner,session_hub=self.hub)
        self.client=TestClient(TestServer(self.app));await self.client.start_server()
        self.hosts.add(self.client.server.host+':'+str(self.client.server.port))

    async def asyncTearDown(self):
        await self.client.close();self.store.db.close();self.temp.cleanup()

    async def save(self,index=1,provider='cs'):
        return await self.client.post('/api/lineups/preview?provider='+provider,
            json={'accountId':self.ids['cs'],'index':index,'name':'队'+str(index)})

    async def test_scoped_get_and_post_refuse_other_provider_without_decrypting(self):
        with patch.object(self.store,'account',side_effect=AssertionError('Must not decrypt')):
            response=await self.client.get('/api/lineups?provider=cs&accountId='+self.ids['cs'])
            self.assertEqual(response.status,200,await response.text())
            response=await self.save();self.assertEqual(response.status,200,await response.text())
            response=await self.client.get('/api/lineups?provider=dream&accountId='+self.ids['cs'])
            self.assertEqual(response.status,400)
            response=await self.save(provider='dream');self.assertEqual(response.status,400)

    async def test_multiple_presets_and_identity_change_blocks_and_hides(self):
        for index in (1,2):
            response=await self.save(index);self.assertEqual(response.status,200,await response.text())
        response=await self.client.get('/api/lineups?provider=cs&accountId='+self.ids['cs'])
        self.assertEqual(set((await response.json())['previews']),{'1','2'})
        self.store.mark_account(self.ids['cs'],'verified',{'roleId':'999','serverId':7,'sessionProvider':'cs'})
        response=await self.client.get('/api/lineups?provider=cs&accountId='+self.ids['cs'])
        self.assertEqual(response.status,400)
        response=await self.save();self.assertEqual(response.status,400)
        response=await self.client.get('/api/state?provider=cs&view=full')
        self.assertEqual(response.status,200,await response.text())
        self.assertNotIn(self.ids['cs'],(await response.json())['lineups'])

    async def test_compact_omits_previews_and_delete_clears_snapshot(self):
        response=await self.save();self.assertEqual(response.status,200)
        original=self.store.setting
        def guarded(key,*args):
            if key.startswith('lineupPreview:'):raise AssertionError('Compact read heavy previews')
            return original(key,*args)
        with patch.object(self.store,'setting',side_effect=guarded):
            response=await self.client.get('/api/state?provider=cs&view=compact')
            self.assertEqual(response.status,200,await response.text())
            self.assertNotIn('lineups',await response.json())
        response=await self.client.delete('/api/accounts/'+self.ids['cs']+'?provider=cs',json={})
        self.assertEqual(response.status,200,await response.text())
        self.assertIsNone(self.store.setting('assets:'+self.ids['cs']))
        self.assertIsNone(self.store.setting('lineupPreview:'+self.ids['cs']))

    async def test_compare_and_delete_are_bound_local_operations_without_decrypting(self):
        for index in (1,2):
            response=await self.save(index);self.assertEqual(response.status,200)
        account_id=self.ids['cs']
        with patch.object(self.store,'account',side_effect=AssertionError('Must not decrypt')):
            response=await self.client.get('/api/lineups/compare?provider=cs&accountId='+account_id+'&index=2')
            self.assertEqual(response.status,200,await response.text())
            value=await response.json();self.assertEqual(value['preview']['index'],2)
            self.assertEqual(len(value['comparison']['slots']),5)
            response=await self.client.delete('/api/lineups/preview?provider=cs',json={'accountId':account_id,'index':2})
            self.assertEqual(response.status,200,await response.text())
            self.assertEqual(set(self.store.setting('lineupPreview:'+account_id)),{'1'})

    async def test_cross_provider_compare_and_delete_are_rejected(self):
        response=await self.save();self.assertEqual(response.status,200)
        account_id=self.ids['cs'];before=self.store.setting('lineupPreview:'+account_id)
        response=await self.client.get('/api/lineups/compare?provider=dream&accountId='+account_id+'&index=1')
        self.assertEqual(response.status,400)
        response=await self.client.delete('/api/lineups/preview?provider=dream',json={'accountId':account_id,'index':1})
        self.assertEqual(response.status,400)
        self.assertEqual(self.store.setting('lineupPreview:'+account_id),before)

    async def test_delete_refuses_changed_role_server_provider_or_unknown_binding(self):
        response=await self.save();self.assertEqual(response.status,200)
        account_id=self.ids['cs'];original=next(a['summary'] for a in self.store.accounts() if a['id']==account_id)
        before=self.store.setting('lineupPreview:'+account_id)
        for field,value in (('roleId','999'),('serverId',8),('serverId',None),('sessionProvider','dream')):
            summary={**original,field:value};self.store.mark_account(account_id,'verified',summary)
            response=await self.client.delete('/api/lineups/preview?provider=cs',json={'accountId':account_id,'index':1})
            self.assertEqual(response.status,400,await response.text())
            self.assertEqual(self.store.setting('lineupPreview:'+account_id),before)
        self.store.mark_account(account_id,'verified',original)
        for index in (True,1.0,'1',0,6):
            response=await self.client.delete('/api/lineups/preview?provider=cs',json={'accountId':account_id,'index':index})
            self.assertEqual(response.status,400,await response.text())
        response=await self.client.delete('/api/lineups/preview?provider=cs',json={'accountId':account_id,'index':5})
        self.assertEqual(response.status,400)


if __name__=='__main__':unittest.main()
