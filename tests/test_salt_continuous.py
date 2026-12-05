"""A full synthetic match: five-second digs, delayed enemies and read recovery."""
import asyncio
import copy
import contextlib
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock,patch
from game_client import GameError
from salt import Field
from test_salt_random import body,enemy,bot
import test_salt_simulation as rehearsal
import test_follow_integration as integration


async def full_match():
    clock=rehearsal.Clock();started=clock.value
    world=rehearsal.World(clock,dig_seconds=5,march_seconds=12)
    world.data['endTime']=int(started+7200)
    world.data['buildingData']['9_9']['hP']=0
    incoming=set();departures=[];polls=0
    with patch('salt.time',clock),patch('salt_actions.time',clock),patch('salt_random.time',clock):
        for tick in range(14401):
            elapsed=clock.value-started
            if tick%1200==0:
                for tile in ('3_3','4_4'):world.data['buildingData'][tile]['hP']=10
            f=world.snapshot();me=world.data['roles']['1'];round_id=int(elapsed//300)
            if me['state']=='combat' and round_id not in incoming:
                incoming.add(round_id);target=copy.deepcopy(me['position'])
                enemy(world.body,'march',target);world.data['marches']['9']['endTime']=clock.value+12
                def arrive(target=target):
                    actor=world.data['roles']['1']
                    departed=actor['state']=='march' or actor.get('position')!=target
                    departures.append(departed)
                    world.data['roles']['3']['state']='die';world.data['marches'].pop('9',None)
                world.later(12,arrive)
                f=world.snapshot()
            if tick==14400:
                world.data['state']='ended';f=world.snapshot()
            note=await world.controller.step(f);polls+=1
            if tick==14400:
                assert '结束' in note
                break
            clock.value+=.5
    return {'world':world,'polls':polls,'simulatedSeconds':7200,'incomingRounds':len(incoming),
            'leftBeforeEnemyArrived':sum(departures),'allDepartedInTime':all(departures)}


class ContinuousDecisions(unittest.IsolatedAsyncioTestCase):
    def test_finish_five_second_dig_then_leave_without_starting_next_dig(self):
        b=body();d=b['battlefield'];me=d['roles']['1'];me.update(state='combat',position={'x':3,'y':3})
        d['buildingData']['3_3']['battleQueue']={'77':True}
        d['battles']={'77':{'battleType':'pVB','leftCodeId':1,'rightCodeId':-7,'endTime':1105}}
        enemy(b,'march',{'x':3,'y':3});d['marches']['9']['endTime']=1112
        c=bot()
        for tick in range(10):
            action,note=c.decision(Field(b,'100'),1100+tick*.5)
            self.assertIsNone(action);self.assertIn('本轮',note)
        me['state']='idle';d['battles']={};d['buildingData']['3_3']['battleQueue']={}
        action,note=c.decision(Field(b,'100'),1105)
        self.assertEqual(action,('war_startmarch',{'battlefieldId':'test','target':{'x':4,'y':4}}))

    async def test_full_two_hour_match_stays_active_and_leaves_before_enemy_arrives(self):
        result=await full_match()
        self.assertEqual(result['polls'],14401)
        self.assertTrue(result['allDepartedInTime']);self.assertGreater(result['incomingRounds'],3)
        self.assertEqual(result['world'].rejected,0)
        self.assertGreater(len(result['world'].finished),30)

    async def test_success_ack_six_second_delay_waits_and_long_delay_resyncs_reads(self):
        b=body();d=b['battlefield'];d.update(openTime=int(time.time())-100,endTime=int(time.time())+3600)
        client=SimpleNamespace(request=AsyncMock(return_value={}));c=bot(client=client)
        await c.step(Field(b,'100'));c.last_action=0
        command,params,before,when=c._pending_action
        c._pending_action=(command,params,before,when-6)
        self.assertIn('同步',await c.step(Field(b,'100')))
        c._pending_action=(command,params,before,when-16)
        with self.assertRaises(GameError) as caught:await c.step(Field(b,'100'))
        self.assertEqual(caught.exception.kind,'salt_disconnected')
        self.assertFalse(c._uncertain);self.assertEqual(client.request.await_count,1)


class ContinuousRunner(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=integration.FollowApiIntegrationTest.asyncSetUp
    asyncTearDown=integration.FollowApiIntegrationTest.asyncTearDown
    account=integration.FollowApiIntegrationTest.account
    refresh=integration.FollowApiIntegrationTest.refresh

    async def prepare(self,rid):
        aid,scenario=await self.account(rid,10,999)
        d=scenario.body['battlefield'];d['legions']={'10':{'position':{'x':1,'y':1}}}
        r=await self.client.post('/api/salt/settings?provider=cs',json={'accountId':aid,'mode':'avoid','speed':False})
        self.assertEqual(r.status,200,await r.json());return aid,scenario

    async def submit(self,aid):
        r=await self.client.post('/api/tasks?provider=cs',json={'kind':'salt_follow','accountIds':[aid]})
        self.assertEqual(r.status,200,await r.text());return (await r.json())['id']

    async def test_no_targets_keeps_polling_at_home_until_match_end(self):
        aid,s=await self.prepare(9100);original=s.handler;reads=0;states=[];jid=None
        async def handler(command,params):
            nonlocal reads
            if command=='war_getbattlefieldinfo':
                reads+=1
                if jid:states.append(self.store.rows('SELECT state FROM items WHERE job_id=?',(jid,))[0]['state'])
                if reads==100:s.body['battlefield']['state']='ended'
            return await original(command,params)
        s.handler=handler;jid=await self.submit(aid)
        if task:=self.runner.tasks.get(jid):await asyncio.wait_for(asyncio.shield(task),5)
        self.assertEqual(reads,100);self.assertTrue(all(state=='running' for state in states))
        self.assertEqual(s.commands(mutations_only=True),[])
        self.assertEqual(self.store.rows('SELECT state FROM items WHERE job_id=?',(jid,))[0]['state'],'done')

    async def accelerated(self,operation):
        # Advance only the injected pacing clock; asyncio timeout uses real time.
        scheduler=self.app.get('scheduler')
        if scheduler:
            scheduler.cancel()
            with contextlib.suppress(asyncio.CancelledError):await scheduler
        base=time.time();elapsed=[0.];mono=time.monotonic()
        fake=SimpleNamespace(time=lambda:base+elapsed[0],monotonic=lambda:mono+elapsed[0])
        class Pacing:
            def __getattr__(self,name):return getattr(asyncio,name)
            async def sleep(self,delay):elapsed[0]+=delay;await asyncio.sleep(0)
        with patch('jobs.time',fake),patch('salt.time',fake),patch('jobs.asyncio',Pacing()):
            return await operation()

    async def test_more_than_eight_read_failures_reconnects_and_continues_same_match(self):
        aid,s=await self.prepare(9101);d=s.body['battlefield'];d['buildingData']['3_3']['belongsLegionId']=20
        original=s.handler;failures=0
        async def handler(command,params):
            nonlocal failures
            if command=='war_getbattlefieldinfo' and failures<11:
                failures+=1;raise GameError('disconnected')
            return await original(command,params)
        s.handler=handler
        async def run():
            jid=await self.submit(aid)
            if task:=self.runner.tasks.get(jid):await asyncio.wait_for(asyncio.shield(task),5)
            self.assertEqual(self.store.rows('SELECT state FROM items WHERE job_id=?',(jid,))[0]['state'],'done')
        await self.accelerated(run)
        self.assertEqual(failures,11);self.assertGreater(s.connections.count('salt'),8)
        self.assertEqual(s.commands(mutations_only=True),['war_startmarch'])

    async def test_offline_retry_ends_at_known_match_end(self):
        aid,s=await self.prepare(9102);s.body['battlefield']['endTime']=int(time.time())+30
        original=s.handler;reads=0
        async def handler(command,params):
            nonlocal reads
            if command=='war_getbattlefieldinfo':
                reads+=1
                if reads>3:raise GameError('disconnected')
            return await original(command,params)
        s.handler=handler
        async def run():
            jid=await self.submit(aid)
            if task:=self.runner.tasks.get(jid):await asyncio.wait_for(asyncio.shield(task),5)
            self.assertEqual(self.store.rows('SELECT state FROM items WHERE job_id=?',(jid,))[0]['state'],'done')
        await self.accelerated(run)
        self.assertGreater(reads,3);self.assertEqual(s.commands(mutations_only=True),[])
        self.assertEqual(self.store.setting('saltConnection:'+aid)['state'],'finished')
