"""CS release rehearsal: delayed snapshots, native sentinel positions and failures."""
import copy
import asyncio
import time
import unittest
from unittest.mock import AsyncMock,patch
from salt import Field
from salt_actions import ActionFollower
from salt_random import diggable,RandomDigSelector
from game_client import GameError
from test_salt_random import body,enemy,bot
import test_follow_integration as integration


class Clock:
    def __init__(self):self.value=1_792_900_000.;self.opened=self.value-1190
    def time(self):return self.value
    def monotonic(self):return self.value


class World:
    """Independent little server: march, battle, delayed snapshots, enemy events."""
    def __init__(self,clock,mode='avoid',speed=False,*,dig_seconds=1,march_seconds=2):
        self.clock=clock;self.body=body();self.data=self.body['battlefield']
        self.data.update(openTime=int(clock.opened),endTime=int(clock.value)+100)
        self.data['roles']['1'].update(position={'x':-1,'y':-1},dC=0)
        self.data['buildingData']['3_3']['hP']=3;self.data['buildingData']['4_4']['hP']=3
        self.events=[];self.trace=[];self.counter=100;self.rejected=0;self.finished=[]
        self.dig_seconds=dig_seconds;self.march_seconds=march_seconds
        self.controller=ActionFollower(self,'test','100','副团长',speed=speed,policy={'mode':mode,'attackMode':'building'})
        self.server_time_ms=int(clock.value*1000)

    def later(self,delay,operation):self.events.append((self.clock.value+delay,operation))

    def snapshot(self):
        while True:
            ready=[e for e in self.events if e[0]<=self.clock.value]
            if not ready:break
            for e in ready:self.events.remove(e);e[1]()
        self.server_time_ms=int(self.clock.value*1000)
        return Field(copy.deepcopy(self.body),'100')

    async def request(self,command,params):
        me=self.data['roles']['1'];self.counter+=1;ticket=self.counter
        row={'second':round(self.clock.value-self.clock.opened,1),'command':command,'state':me['state'],'params':copy.deepcopy(params)}
        self.trace.append(row)
        if command=='war_startmarch':
            if me['state']!='idle':
                self.rejected+=1;row['result']='busy_rejected';raise GameError('rejected')
            target=params['target']
            if target=={'x':9,'y':9} and self.clock.value<=self.clock.opened+1200:raise AssertionError('entered protected home')
            def start():
                me['state']='march'
                self.data['marches'][str(ticket)]={'id':ticket,'codeId':1,'to':dict(target),'endTime':self.clock.value+self.march_seconds}
            def arrive():
                march=self.data['marches'].pop(str(ticket),None)
                if march:me.update(state='idle',position=dict(target))
            self.later(1,start);self.later(1+self.march_seconds,arrive)
        elif command=='war_speedup':
            march=self.data['marches'].get(str(params['marchId']))
            if not march:raise GameError('rejected')
            march['endTime']-=1
        elif command=='war_startattackbuilding':
            if me['state']!='idle':raise AssertionError('duplicate/busy attack')
            identifier=params['buildingId'];building=self.data['buildingData'][identifier]
            if building['hP']<=0:raise AssertionError('attacked empty target')
            def fight():
                me['state']='combat';building.setdefault('battleQueue',{})[str(ticket)]=True
                self.data.setdefault('battles',{})[str(ticket)]={'battleType':'pVB','leftCodeId':1,'rightCodeId':-7}
            def finish():
                me['state']='idle';me['dC']+=1;building['hP']-=1
                building['battleQueue'].pop(str(ticket),None);self.data['battles'].pop(str(ticket),None)
                self.finished.append(identifier)
            self.later(1,fight);self.later(1+self.dig_seconds,finish)
        else:raise AssertionError(command)
        row['result']='accepted';return {}


async def timeline(mode='avoid',speed=False):
    clock=Clock();world=World(clock,mode,speed)
    with patch('salt.time',clock),patch('salt_actions.time',clock),patch('salt_random.time',clock):
        for tick in range(70):
            if tick==11:
                # Enemy approaches the current site while our account is digging.
                enemy(world.body,'march',{'x':3,'y':3})
            if tick==22:
                # All ordinary sites are dangerous: the account must head home.
                enemy(world.body,'idle',{'x':4,'y':4})
                world.data['roles']['4']={'codeIdV2':4,'legionID':20,'group':2,'state':'idle','position':{'x':3,'y':3}}
                world.data['buildingData']['9_9']['hP']=0
            if tick==34:
                # Safe site becomes available while returning / waiting at home.
                world.data['roles']['3']['state']='die'
                world.data['roles']['4']['state']='die'
            field=world.snapshot()
            note=await world.controller.step(field)
            world.trace.append({'second':round(clock.value-clock.opened,1),'stateAfter':field.me['state'],'note':note})
            clock.value+=.5
    return world


def live_body():
    b=body();b['battlefield'].update(openTime=int(time.time())-100,endTime=int(time.time())+3600)
    return b


class CsRehearsal(unittest.IsolatedAsyncioTestCase):
    async def test_continuous_35_second_enemy_return_resume_rehearsal(self):
        world=await timeline()
        targets=[r['params']['target'] for r in world.trace if r.get('command')=='war_startmarch' and r.get('result')=='accepted']
        self.assertIn({'x':1,'y':1},targets)
        home=targets.index({'x':1,'y':1});self.assertGreater(len(targets),home+1)
        self.assertTrue(world.finished)
        self.assertFalse(any(r.get('command')=='war_startbattle' for r in world.trace))

    async def test_continuous_random_rehearsal_does_not_enter_home_early(self):
        world=await timeline('random')
        for r in world.trace:
            if r.get('command')=='war_startmarch' and r['params']['target']=={'x':9,'y':9}:self.assertGreater(r['second'],1200)

    def test_native_spawn_sentinel_leaves_home(self):
        b=body();b['battlefield']['roles']['1']['position']={'x':-1,'y':-1}
        action,_=bot().decision(Field(b,'100'),1100)
        self.assertEqual(action,('war_startmarch',{'battlefieldId':'test','target':{'x':3,'y':3}}))
        self.assertEqual(b['battlefield']['roles']['1']['position'],{'x':-1,'y':-1})

    def test_available_defender_blocks_dig_and_engaged_defender_does_not(self):
        b=body();enemy(b);b['battlefield']['buildingData']['3_3']['memberV2']={'3':True}
        self.assertFalse(diggable(Field(b,'100'),'3_3',2201))
        b['battlefield']['roles']['3']['state']='combat'
        b['battlefield']['battles']={'77':{'battleType':'pVB','leftCodeId':4,'rightCodeId':3}}
        b['battlefield']['buildingData']['3_3']['battleQueue']={'77':True}
        self.assertTrue(diggable(Field(b,'100'),'3_3',2201))

    def test_corpse_in_members_does_not_block_safe_site(self):
        b=body();enemy(b,'die');b['battlefield']['roles']['3']['legionID']=30
        b['battlefield']['buildingData']['3_3']['memberV2']={'3':True}
        self.assertEqual(RandomDigSelector(avoid=True).select(Field(b,'100'),1100),{'x':3,'y':3})

    async def test_success_with_two_delayed_snapshots_does_not_duplicate_march(self):
        b=live_body();client=type('Client',(),{'request':AsyncMock(return_value={})})();c=bot(client=client)
        for _ in range(3):
            c.last_action=0;await c.step(Field(copy.deepcopy(b),'100'))
        self.assertEqual(client.request.await_count,1)

    async def test_success_with_delayed_battle_snapshot_does_not_duplicate_dig(self):
        b=live_body();b['battlefield']['roles']['1']['position']={'x':3,'y':3}
        client=type('Client',(),{'request':AsyncMock(return_value={})})();c=bot(client=client)
        for _ in range(3):
            c.last_action=0;await c.step(Field(copy.deepcopy(b),'100'))
        self.assertEqual(client.request.await_count,1)

    async def test_other_accounts_hp_change_is_not_our_attack_confirmation(self):
        b=live_body();b['battlefield']['roles']['1']['position']={'x':3,'y':3}
        client=type('Client',(),{'request':AsyncMock(return_value={})})();c=bot(client=client)
        await c.step(Field(b,'100'));c.last_action=0
        b['battlefield']['buildingData']['3_3']['hP']-=1
        await c.step(Field(b,'100'));self.assertEqual(client.request.await_count,1)

    async def test_rejected_speedup_continues_ordinary_march(self):
        b=live_body();b['battlefield']['roles']['1']['state']='march'
        b['battlefield']['marches']['7']={'id':7,'codeId':1,'to':{'x':3,'y':3},'endTime':time.time()+100}
        client=type('Client',(),{'request':AsyncMock(side_effect=GameError('rejected'))})();c=bot(client=client);c.speed=True
        note=await c.step(Field(b,'100'));self.assertIn('普通行军',note)
        c.last_action=c.last_speed=0;await c.step(Field(b,'100'))
        self.assertEqual(client.request.await_count,1)

    async def test_server_time_controls_home_unlock_despite_local_clock_ahead(self):
        b=live_body();b['battlefield']['openTime']=int(time.time())-1300
        client=type('Client',(),{'server_time_ms':(b['battlefield']['openTime']+1199)*1000})()
        c=bot('direct',client=client)
        self.assertIsNone(c.decision(Field(b,'100'))[0])

    async def test_redirect_end_time_change_is_not_confirmation(self):
        b=live_body();b['battlefield']['roles']['1']['state']='march'
        b['battlefield']['marches']['7']={'id':7,'codeId':1,'to':{'x':3,'y':3},'endTime':time.time()+100}
        enemy(b,'march');client=type('Client',(),{'request':AsyncMock(return_value={})})();c=bot(client=client)
        await c.step(Field(b,'100'));c.last_action=0
        b['battlefield']['marches']['7']['endTime']-=10
        await c.step(Field(b,'100'));self.assertEqual(client.request.await_count,1)

    async def test_combat_waits_without_sending_forced_redirect(self):
        b=live_body();b['battlefield']['roles']['1'].update(state='combat',position={'x':3,'y':3});enemy(b)
        client=type('Client',(),{'request':AsyncMock(side_effect=GameError('rejected'))})();c=bot(client=client)
        await c.step(Field(b,'100'));c.last_action=0
        with patch('salt_actions.time.monotonic',return_value=time.monotonic()+20):await c.step(Field(b,'100'))
        self.assertEqual(client.request.await_count,0)

    async def test_busy_redirect_rejection_keeps_safe_destination_for_when_idle(self):
        b=live_body();b['battlefield']['roles']['1'].update(state='combat',position={'x':3,'y':3});enemy(b)
        client=type('Client',(),{'request':AsyncMock(side_effect=GameError('rejected'))})();c=bot(client=client)
        await c.step(Field(b,'100'));b['battlefield']['roles']['1']['state']='idle'
        self.assertEqual(c.decision(Field(b,'100'))[0][1]['target'],{'x':4,'y':4})

    def test_last_hp_reserved_by_our_safe_battle_does_not_trigger_retreat(self):
        b=body();b['battlefield']['roles']['1'].update(state='combat',position={'x':3,'y':3})
        b['battlefield']['buildingData']['3_3'].update(hP=1,battleQueue={'77':True})
        b['battlefield']['battles']={'77':{'battleType':'pVB','leftCodeId':1,'rightCodeId':-4}}
        self.assertIsNone(bot().decision(Field(b,'100'),1100)[0])

    def test_avoid_pending_attack_cannot_trigger_speed_into_new_threat(self):
        # The arrived actor is idle but still referenced in a running building battle.
        b=body();b['battlefield']['roles']['1'].update(position={'x':3,'y':3},aB=1)
        b['battlefield']['battles']={'77':{'battleType':'pVB','leftCodeId':1,'rightCodeId':-4}}
        b['battlefield']['buildingData']['3_3']['battleQueue']={'77':True}
        self.assertIsNone(bot().decision(Field(b,'100'),1100)[0])


class CsMultiAccountRehearsal(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=integration.FollowApiIntegrationTest.asyncSetUp
    asyncTearDown=integration.FollowApiIntegrationTest.asyncTearDown
    account=integration.FollowApiIntegrationTest.account
    refresh=integration.FollowApiIntegrationTest.refresh

    async def test_read_reconnect_preserves_acknowledged_pending_march(self):
        from test_salt_resilience import DEFAULT
        aid,scenario=await self.account(8100,10,999)
        scenario.body['battlefield']['buildingData']['3_3']['belongsLegionId']=20
        r=await self.client.post('/api/salt/settings?provider=cs',json={'accountId':aid,'mode':'random','speed':False})
        self.assertEqual(r.status,200,await r.json())
        original=scenario.handler;pending=False;disconnected=False;reads=0
        async def late_ack(command,params):
            nonlocal pending,disconnected,reads
            if command=='war_startmarch':pending=True;return {}
            if command=='war_getbattlefieldinfo' and pending:
                if not disconnected:disconnected=True;raise GameError('disconnected')
                reads+=1
                if reads>=4:scenario.body['battlefield']['state']='ended'
            return await original(command,params)
        scenario.handler=late_ack
        r=await self.client.post('/api/tasks?provider=cs',json={'kind':'salt_follow','accountIds':[aid]})
        self.assertEqual(r.status,200,await r.text());jid=(await r.json())['id']
        task=self.runner.tasks.get(jid)
        if task:await asyncio.wait_for(asyncio.shield(task),5)
        self.assertEqual(scenario.commands(mutations_only=True),['war_startmarch'])
        self.assertGreater(scenario.connections.count('salt'),1)

    async def test_32_cs_accounts_with_one_read_disconnect_keep_separate_actions(self):
        accounts=[];recovered=None
        for index in range(32):
            aid,scenario=await self.account(7000+index,10,999)
            scenario.body['battlefield']['buildingData']['3_3']['belongsLegionId']=20
            r=await self.client.post('/api/salt/settings?provider=cs',json={'accountId':aid,'mode':'avoid' if index%2 else 'random','speed':False})
            self.assertEqual(r.status,200,await r.json());accounts.append(aid)
            if index==0:
                recovered=scenario;original=scenario.handler;failed=False
                async def disconnect_once(command,params):
                    nonlocal failed
                    if command=='war_getbattlefieldinfo' and not failed:
                        failed=True;raise GameError('disconnected')
                    return await original(command,params)
                scenario.handler=disconnect_once
        r=await self.client.post('/api/tasks?provider=cs',json={'kind':'salt_follow','accountIds':accounts})
        self.assertEqual(r.status,200,await r.text());jid=(await r.json())['id']
        task=self.runner.tasks.get(jid)
        if task:await asyncio.wait_for(asyncio.shield(task),8)
        rows=self.store.rows('SELECT * FROM items WHERE job_id=?',(jid,))
        self.assertEqual(len(rows),32);self.assertTrue(all(r['state']=='done' for r in rows),[(r['state'],r['note']) for r in rows])
        self.assertGreater(recovered.connections.count('salt'),1)
        for scenario in self.scenarios.values():
            self.assertEqual(scenario.commands(mutations_only=True),['war_startmarch'])
