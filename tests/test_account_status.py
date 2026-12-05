"""Actual runner/store with injected game reads; no public network access."""
import asyncio
from copy import deepcopy
import tempfile
import time
import unittest
import aiohttp
from unittest.mock import AsyncMock
from account_status import read_account_status,signin_state
from game_client import GameError
from jobs import Runner
from storage import Store
from test_item_use import credentials,role,receipt,ROLE_ID,SERVER_ID


class AccountStatusTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory();self.store=Store(self.temp.name)
        self.saved={**credentials(),'auth':{'id':'offline-user'}}
        self.aid=self.store.save_account('fixture','创世','默认分组',self.saved,'offline-status')
        self.store.mark_account(self.aid,'verified',{'roleId':ROLE_ID,'serverId':SERVER_ID})
        self.calls=[];self.body=role(100);self.body['role']['signInReward']={'1':-1}
        self.failure=None;self.opens=0;self.closes=0;owner=self
        class Client:
            server_time_ms=int(time.time()*1000)
            def __init__(self,value):self.credentials=deepcopy(value)
            async def __aenter__(self):
                owner.opens+=1
                if owner.failure=='handshake401' and self.credentials['roleToken']!='NEW-OFFLINE-TOKEN':raise aiohttp.WSServerHandshakeError(None,(),status=401)
                return self
            async def __aexit__(self,*_):owner.closes+=1
            async def request(self,command,params):
                owner.calls.append(command)
                if command=='role_getroleinfo':
                    if owner.failure=='authentication' and self.credentials['roleToken']!='NEW-OFFLINE-TOKEN':raise GameError('authentication')
                    if owner.failure=='network':raise GameError('network')
                    return deepcopy(owner.body)
                if owner.failure=='write_auth':raise GameError('authentication')
                owner.body['role']['items']['1001']['quantity']-=params['recruitNumber']
                return receipt(command,params['recruitNumber'])
        self.factory=Client
        self.refresh=AsyncMock(return_value={**self.saved,'roleToken':'NEW-OFFLINE-TOKEN'})
        self.runner=Runner(self.store,client_factory=Client,items_factory=Client,refresh=self.refresh)

    async def asyncTearDown(self):
        await self.runner.close();self.store.db.close();self.temp.cleanup()

    async def run_items(self):
        job=self.runner.create('items_use',[self.aid],{'quantities':{'1001':'10'}})
        await self.runner.tasks[job]
        self.assertEqual(self.store.setting('itemUse:'+self.aid)['status'],'done')

    async def test_auto_status_is_read_only_fresh_and_cached(self):
        status=await read_account_status(self.runner,self.aid)
        self.assertEqual(status['state'],'connected');self.assertEqual(status['signin']['status'],'available')
        self.assertEqual(self.calls,['role_getroleinfo']);self.assertEqual(self.opens,1)
        await read_account_status(self.runner,self.aid)
        self.assertEqual(self.calls,['role_getroleinfo'])
        await read_account_status(self.runner,self.aid,force=True)
        self.assertEqual(self.calls,['role_getroleinfo']*2);self.assertEqual(self.opens,1)

    async def test_status_and_two_manual_recruits_share_one_connection(self):
        await read_account_status(self.runner,self.aid)
        await self.run_items();await self.run_items()
        self.assertEqual(self.opens,1);self.assertEqual(self.closes,0)
        self.assertEqual(self.calls.count('hero_recruit'),2)
        self.assertEqual(self.refresh.await_count,0)
        data=self.store.setting('itemUse:'+self.aid)
        self.assertEqual(data['confirmedQuantities'],{'1001':'10'})
        self.assertIn('jobId',data);self.assertGreater(data['updatedAt'],0)

    async def test_auth_recovery_is_saved_and_next_read_reuses_new_session(self):
        self.failure='authentication'
        first=await read_account_status(self.runner,self.aid)
        self.assertEqual(first['state'],'connected');self.assertEqual(self.refresh.await_count,1)
        self.assertEqual(self.store.account(self.aid)['credentials']['roleToken'],'NEW-OFFLINE-TOKEN')
        await read_account_status(self.runner,self.aid,force=True)
        self.assertEqual(self.opens,2);self.assertEqual(self.refresh.await_count,1)
        self.assertEqual(self.closes,1)

    async def test_active_task_skips_status_connection(self):
        self.store.execute("INSERT INTO jobs(id,action,state,created_at) VALUES('busy','salt_follow','running','fixture')")
        self.store.execute("INSERT INTO items(job_id,account_id,state) VALUES('busy',?,'running')",(self.aid,))
        self.assertEqual((await read_account_status(self.runner,self.aid,force=True))['state'],'busy')
        self.assertEqual(self.opens,0)

    async def test_native_401_handshake_recovers_with_refreshed_credentials(self):
        self.failure='handshake401'
        status=await read_account_status(self.runner,self.aid)
        self.assertEqual(status['state'],'connected');self.assertEqual(self.refresh.await_count,1)
        self.assertEqual(self.store.account(self.aid)['credentials']['roleToken'],'NEW-OFFLINE-TOKEN')
        await read_account_status(self.runner,self.aid,force=True)
        self.assertEqual(self.opens,2)

    async def test_another_task_closes_the_idle_item_connection_first(self):
        await read_account_status(self.runner,self.aid)
        job=self.runner.create('probe',[self.aid]);await self.runner.tasks[job]
        self.assertEqual(self.opens,2);self.assertEqual(self.closes,2)
        self.assertFalse(self.runner.warm_sessions.idle)

    async def test_network_error_is_visible_and_failed_connection_is_not_reused(self):
        self.failure='network';status=await read_account_status(self.runner,self.aid)
        self.assertEqual(status['state'],'error');self.assertEqual(status['signin']['status'],'read_failed')
        self.assertFalse(self.runner.warm_sessions.idle)
        self.assertEqual(self.opens,self.closes)
        self.failure=None
        self.assertEqual((await read_account_status(self.runner,self.aid,force=True))['state'],'connected')

    async def test_expired_idle_session_is_closed(self):
        self.runner.warm_sessions.ttl=.01
        await read_account_status(self.runner,self.aid)
        await asyncio.sleep(.05)
        self.assertEqual(self.closes,1)
        await read_account_status(self.runner,self.aid,force=True)
        self.assertEqual(self.opens,2)

    async def test_lease_failure_after_write_is_closed_and_never_replayed(self):
        await read_account_status(self.runner,self.aid)
        self.failure='write_auth'
        job=self.runner.create('items_use',[self.aid],{'quantities':{'1001':'10'}});await self.runner.tasks[job]
        self.assertEqual(self.calls.count('hero_recruit'),1)
        self.assertEqual(self.store.setting('itemUse:'+self.aid)['status'],'uncertain')
        self.assertEqual(self.closes,1);self.assertFalse(self.runner.warm_sessions.idle)


class SigninStateTests(unittest.TestCase):
    def test_today_claimed_pending_unknown_and_unsupported(self):
        now=int(time.time()*1000);summary={'roleId':ROLE_ID,'serverId':SERVER_ID}
        body=role();body['role']['signInReward']={'1':now//1000}
        self.assertEqual(signin_state(body,'cs',now,summary)['status'],'claimed')
        body['role']['signInReward']={'1':-1}
        self.assertEqual(signin_state(body,'cs',now,summary)['status'],'available')
        self.assertEqual(signin_state(body,'cs',None,summary)['status'],'unknown')
        self.assertEqual(signin_state(body,'dianfeng',now,summary)['status'],'available')

if __name__=='__main__':unittest.main()
