"""Account queue, group policy and day summary acceptance with fake transports."""
import asyncio
from copy import deepcopy
import datetime as dt
import tempfile
import time
import unittest
from unittest.mock import AsyncMock,patch
from jobs import Runner
from storage import Store
from game_client import GameError,GameClient
from daily_client import daily_client,DianfengDailyClient
from item_use_client import item_use_client,DianfengItemUseClient
from rewards_client import rewards_client,DianfengTaskRewardsClient
from account_status import signin_state
from salt_group_settings import configure_salt_group
from today_summary import today_summaries,load_basic_daily,day,BJ
from test_dianfeng_integration import credentials
from test_item_use import receipt


class OverallTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory();self.store=Store(self.temp.name)
        self.calls=[];self.bodies={};self.block_role=None;self.waiting=asyncio.Event();self.release=asyncio.Event();self.blocked=False
        owner=self
        class Client:
            server_time_ms=int(time.time()*1000)
            def __init__(self,creds):self.credentials=deepcopy(creds);self.rid=str(creds['expectedRoleId'])
            async def __aenter__(self):owner.calls.append((self.rid,'open'));return self
            async def __aexit__(self,*_):owner.calls.append((self.rid,'close'))
            async def request(self,command,params):
                owner.calls.append((self.rid,command));body=owner.bodies[self.rid]
                if command=='role_getroleinfo':
                    if self.rid==owner.block_role and not owner.blocked:
                        owner.blocked=True;owner.waiting.set();await owner.release.wait()
                    return deepcopy(body)
                if command=='hero_recruit':
                    body['role']['items']['1001']['quantity']-=params['recruitNumber'];return receipt(command,params['recruitNumber'])
                if command=='system_signinreward':body['role']['signInReward']={'1':int(time.time())}
                return {}
        self.runner=Runner(self.store,client_factory=Client,items_factory=Client,daily_factory=Client,rewards_factory=Client,refresh=AsyncMock(side_effect=lambda c:c))
        self.a=self.account(101);self.b=self.account(102)

    async def asyncTearDown(self):
        self.release.set();await self.runner.close();self.store.db.close();self.temp.cleanup()

    def account(self,rid,provider='cs',group='一号俱乐部'):
        creds={**credentials(provider,auth=False),'expectedRoleId':rid}
        game={'cs':'创世','dianfeng':'巅峰'}[provider]
        aid=self.store.save_verified_account('号'+str(rid),game,group,creds,{'roleId':str(rid),'serverId':101,'sessionProvider':provider})
        self.bodies[str(rid)]={'role':{'roleId':rid,'serverId':101,'name':'号'+str(rid),'items':{'1001':{'quantity':1000}},'expireItems':{},'signInReward':{'1':-1},'cardTime':{},'dailyTask':{}}}
        members=[{'roleId':str(n),'name':'成员'+str(n),'job':999,'online':True,'onlineAt':0} for n in (101,102,999)]
        self.store.set_setting('club:'+aid,{'accountId':aid,'ownRoleId':str(rid),'legionId':'10','name':'一号俱乐部','fetchedAt':time.time(),'members':members})
        return aid

    async def wait_for(self,predicate):
        async def wait():
            while not predicate():await asyncio.sleep(.01)
        await asyncio.wait_for(wait(),4)

    async def test_queue_is_fifo_and_does_not_occupy_peers_slot(self):
        self.block_role='101'
        first=self.runner.create('items_use',[self.a],{'quantities':{'1001':'10'}})
        await asyncio.wait_for(self.waiting.wait(),3)
        second=self.runner.create('daily',[self.a],enqueue=True)
        third=self.runner.create('items_use',[self.a],{'quantities':{'1001':'20'}},enqueue=True)
        peer=self.runner.create('probe',[self.b]);await self.runner.tasks[peer]
        self.assertTrue(any(r['state']=='queued' for r in self.store.rows('SELECT state FROM items WHERE job_id=?',(second,))))
        self.assertEqual(self.calls.count(('101','open')),1)
        self.release.set();await asyncio.gather(*(self.runner.tasks[j] for j in (first,second,third)))
        self.assertEqual(self.store.setting('itemUse:'+self.a)['confirmedQuantities'],{'1001':'20'})
        self.assertEqual(self.store.setting('basicDaily:'+self.a)['state'],'done')
        commands=[c for rid,c in self.calls if rid=='101']
        self.assertLess(commands.index('mail_claimallattachment'),len(commands)-1-commands[::-1].index('hero_recruit'))

    async def test_cancel_queued_job_never_touches_running_job(self):
        self.block_role='101'
        first=self.runner.create('items_use',[self.a],{'quantities':{'1001':'10'}});await self.waiting.wait()
        queued=self.runner.create('daily',[self.a],enqueue=True)
        await self.wait_for(lambda:self.store.rows('SELECT step FROM items WHERE job_id=?',(queued,))[0]['step']=='等待本号前序任务')
        self.runner.control(queued,'stop');await asyncio.wait_for(self.runner.tasks[queued],2)
        self.assertFalse(any(cmd=='mail_claimallattachment' for _,cmd in self.calls))
        self.assertFalse(self.runner.tasks[first].done())
        self.release.set();await self.runner.tasks[first]

    async def test_busy_default_still_requires_explicit_enqueue(self):
        self.block_role='101';first=self.runner.create('probe',[self.a]);await self.waiting.wait()
        with self.assertRaises(ValueError):self.runner.create('daily',[self.a])
        self.release.set();await self.runner.tasks[first]

    async def test_group_direct_settings_apply_to_all_and_while_active(self):
        self.store.execute("INSERT INTO jobs(id,action,state,created_at) VALUES('salt','salt_follow','running','fixture')")
        self.store.execute("INSERT INTO items(job_id,account_id,state) VALUES('salt',?,'running')",(self.a,))
        data=await configure_salt_group(self.runner,'cs','一号俱乐部',{'mode':'direct','destination':'34,10','attackMode':'none','speed':False})
        self.assertEqual(set(data['savedAccountIds']),{self.a,self.b})
        self.assertEqual(self.store.setting('follow:'+self.a)['ownRoleId'],'101')
        self.assertEqual(self.store.setting('follow:'+self.b)['ownRoleId'],'102')
        self.assertEqual(self.calls,[])

    async def test_mixed_clubs_are_rejected_without_saving_any_policy(self):
        roster=self.store.setting('club:'+self.b);roster['legionId']='20';self.store.set_setting('club:'+self.b,roster)
        with self.assertRaisesRegex(ValueError,'多个俱乐部'):
            await configure_salt_group(self.runner,'cs','一号俱乐部',{'mode':'direct','destination':'34,10','speed':False})
        self.assertIsNone(self.store.setting('follow:'+self.a))

    async def test_group_follow_skips_the_target_account(self):
        result=await configure_salt_group(self.runner,'cs','一号俱乐部',{'mode':'follow','leaderRoleId':'101','speed':False})
        self.assertEqual(result['savedAccountIds'],[self.b]);self.assertEqual(result['skipped'][0]['accountId'],self.a)

    async def test_dianfeng_daily_and_items_use_existing_signed_transports(self):
        aid=self.account(33,'dianfeng','巅峰队')
        daily=self.runner.create('daily',[aid]);await self.runner.tasks[daily]
        self.assertEqual(self.store.setting('basicDaily:'+aid)['state'],'done')
        use=self.runner.create('items_use',[aid],{'quantities':{'1001':'10'}});await self.runner.tasks[use]
        self.assertEqual(self.store.setting('itemUse:'+aid)['confirmedQuantities'],{'1001':'10'})
        rewards=self.runner.create('daily_rewards',[aid]);await self.runner.tasks[rewards]
        self.assertEqual(self.store.setting('rewards:'+aid)['signin']['status'],'confirmed')

    async def test_retry_basic_daily_only_retries_failed_steps(self):
        job=self.runner.create('daily',[self.a]);await self.runner.tasks[job]
        record=self.store.setting('basicDaily:'+self.a);record['items'][1]['state']='failed';record['state']='partial';self.store.set_setting('basicDaily:'+self.a,record)
        self.calls.clear()
        retry=self.runner.create('daily',[self.a],{'onlyFailed':True});await self.runner.tasks[retry]
        mutations=[c for _,c in self.calls if c not in ('open','close','role_getroleinfo')]
        self.assertEqual(mutations,['system_claimhangupreward'])

    async def test_previous_version_completed_daily_job_counts_for_today(self):
        from storage import now
        stamp=now()
        self.store.execute("INSERT INTO jobs(id,action,state,created_at,finished_at) VALUES('old-daily','daily','done',?,?)",(stamp,stamp))
        self.store.execute("INSERT INTO items(job_id,account_id,state) VALUES('old-daily',?,'done')",(self.a,))
        loaded=load_basic_daily(self.store,self.store.accounts())
        self.assertEqual(loaded[self.a]['source'],'job_history')
        result=today_summaries(self.store.accounts(),{'basicDaily':loaded})
        self.assertEqual(result[self.a]['daily'],'done');self.assertEqual(result[self.b]['daily'],'pending')


class SummaryTests(unittest.TestCase):
    def test_new_day_clears_old_completion_and_keeps_current_receipts(self):
        now=time.time();yesterday=now-86400;a={'id':'a'}
        payload={'basicDaily':{'a':{'state':'done','observedAt':yesterday}},'rewards':{'a':{'observedAt':yesterday,'signin':{'status':'confirmed'}}},'accountStatus':{'a':{'checkedAt':now,'signin':{'status':'available'}}},'dailyWorkflows':{'a':{'configured':True}},'workflowRuns':{'a':[{'state':'done','createdAt':dt.datetime.fromtimestamp(yesterday,dt.timezone.utc).isoformat()}]}}
        result=today_summaries([a],payload)['a'];self.assertEqual(result['daily'],'pending');self.assertEqual(result['signin'],'pending');self.assertEqual(result['workflow'],'pending')
        payload['basicDaily']['a']['observedAt']=now;payload['rewards']['a']['observedAt']=now+1
        result=today_summaries([a],payload)['a'];self.assertEqual(result['signin'],'done');self.assertEqual(result['daily'],'done')


class DianfengClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_adapted_commands_are_enabled_on_dianfeng(self):
        creds=credentials('dianfeng',auth=False)
        self.assertIsInstance(daily_client(creds),DianfengDailyClient)
        self.assertIsInstance(item_use_client(creds),DianfengItemUseClient)
        self.assertIsInstance(rewards_client(creds),DianfengTaskRewardsClient)
        with patch.object(GameClient,'request',new=AsyncMock(return_value={})) as request:
            await daily_client(creds).request('mail_claimallattachment',{'category':0})
            await item_use_client(creds).request('hero_recruit',{'recruitNumber':10,'recruitType':1,'byClub':False})
            await rewards_client(creds).request('system_signinreward',{})
            self.assertEqual(request.await_count,3)
            await rewards_client(creds).request('card_claimreward',{'cardId':4001})
            with self.assertRaises(GameError):await rewards_client(creds).request('card_buy',{'cardId':4001})
            with self.assertRaises(GameError):await item_use_client(creds).request('hero_recruit',{'recruitNumber':100,'recruitType':1,'byClub':False})
