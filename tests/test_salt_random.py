"""Synthetic battlefield decisions and API persistence; no live game traffic."""
import time
import unittest
from unittest.mock import AsyncMock,patch
from salt import Field,Follower
from salt_actions import ActionFollower,policy
from salt_random import RandomDigSelector,diggable,home_protected,threatened
from game_client import GameError
from test_salt import snapshot
import test_follow_integration as integration


def body():
    b=snapshot();d=b['battlefield'];d.update(openTime=1000,endTime=10000)
    d['legions']={'10':{'position':{'x':1,'y':1},'group':1},'20':{'position':{'x':9,'y':9},'group':2}}
    d['roles']['1']['group']=1
    d['buildingData']={'1_1':{'hP':30,'belongsLegionId':10},'3_3':{'hP':30,'belongsLegionId':20},
        '4_4':{'hP':30,'belongsLegionId':20},'9_9':{'hP':30,'belongsLegionId':20}}
    return b


def bot(mode='avoid',client=None):
    return ActionFollower(client,'test','100','副团长',speed=False,
        policy={'mode':mode,'destination':'9,9','attackMode':'building'})


def enemy(b,state='idle',target=None,group=2):
    b['battlefield']['roles']['3']={'codeIdV2':3,'legionID':20,'group':group,'state':state,'position':target or {'x':3,'y':3}}
    if state=='march':b['battlefield']['marches']['9']={'id':9,'codeId':3,'to':target or {'x':3,'y':3},'endTime':2500}


class RandomDecisions(unittest.IsolatedAsyncioTestCase):
    def test_protection_boundaries_and_units(self):
        b=body();f=Field(b,'100');home={'x':9,'y':9}
        for now,expected in ((2199,True),(2200,True),(2201,False)):
            self.assertEqual(home_protected(f,home,now),expected)
        self.assertFalse(home_protected(f,{'x':1,'y':1},1100))
        self.assertFalse(home_protected(f,{'x':3,'y':3},1100))
        b['battlefield'].pop('openTime');self.assertTrue(home_protected(Field(b,'100'),home,9000))
        b['battlefield']['openTime']=1_790_000_000_000
        self.assertTrue(home_protected(Field(b,'100'),home,1_790_001_199))
        self.assertFalse(home_protected(Field(b,'100'),home,1_790_001_201))

    def test_all_modes_and_legacy_follow_respect_home_protection(self):
        b=body();b['battlefield']['marches']['8']['to']={'x':9,'y':9}
        for mode in ('direct','follow'):
            c=bot(mode);self.assertIsNone(c.decision(Field(b,'100'),2199)[0])
            self.assertEqual(c.decision(Field(b,'100'),2201)[0][0],'war_startmarch')
        legacy=Follower(None,'test','100','副团长')
        self.assertIsNone(legacy.decision(Field(b,'100'),2199)[0])
        b['battlefield']['roles']['1']['state']='march'
        b['battlefield']['marches']['7']={'id':7,'codeId':1,'to':{'x':9,'y':9},'endTime':2400}
        c=bot('direct');c.speed=True
        self.assertIsNone(c.decision(Field(b,'100'),2199)[0])
        b['battlefield']['roles']['1'].update(state='idle',position={'x':9,'y':9})
        del b['battlefield']['marches']['7']
        self.assertIsNone(c.decision(Field(b,'100'),2199)[0])

    def test_nearest_stable_reselect_and_no_score_filter(self):
        b=body();s=RandomDigSelector();f=Field(b,'100')
        self.assertEqual(s.select(f,2199),{'x':3,'y':3})
        b['battlefield']['roles']['1']['position']={'x':5,'y':5}
        self.assertEqual(s.select(Field(b,'100'),2199),{'x':3,'y':3})
        b['battlefield']['buildingData']['3_3']['hP']=0
        self.assertEqual(s.select(Field(b,'100'),2199),{'x':4,'y':4})
        for identifier in ('3_3','4_4'):b['battlefield']['buildingData'][identifier]['hP']=0
        self.assertIsNone(s.select(Field(b,'100'),2199))
        self.assertEqual(s.select(Field(b,'100'),2201),{'x':9,'y':9})

    def test_threats_arrivals_allies_dead_npcs_and_members(self):
        for state in ('idle','combat','march'):
            b=body();enemy(b,state);self.assertTrue(threatened(Field(b,'100'),{'x':3,'y':3}))
        for state,group in (('die',2),('watching',2),('resurrect',2),('idle',1),('march',1)):
            b=body();enemy(b,state,group=group);self.assertFalse(threatened(Field(b,'100'),{'x':3,'y':3}))
        b=body();enemy(b,target={'x':8,'y':8});b['battlefield']['buildingData']['3_3']['memberV2']={'3':True}
        self.assertTrue(threatened(Field(b,'100'),{'x':3,'y':3}))
        b['battlefield']['roles']['3']['codeIdV2']=-3
        self.assertFalse(threatened(Field(b,'100'),{'x':3,'y':3}))

    def test_avoid_retargets_during_digging_and_march(self):
        for state in ('combat','march'):
            b=body();b['battlefield']['roles']['1'].update(state=state,position={'x':3,'y':3})
            if state=='march':b['battlefield']['marches']['7']={'id':7,'codeId':1,'to':{'x':3,'y':3},'endTime':2500}
            c=bot();self.assertIsNone(c.decision(Field(b,'100'),2201)[0])
            enemy(b,'march');action,note=c.decision(Field(b,'100'),2201)
            if state=='combat':
                self.assertIsNone(action)
                b['battlefield']['roles']['1']['state']='idle'
                action,note=c.decision(Field(b,'100'),2201)
            self.assertEqual(action,('war_startmarch',{'battlefieldId':'test','target':{'x':4,'y':4}}))
            self.assertNotIn('war_startbattle',str(action))

    def test_return_home_and_resume_when_safe(self):
        b=body();enemy(b);b['battlefield']['roles']['1'].update(state='combat',position={'x':3,'y':3})
        b['battlefield']['buildingData']['4_4']['hP']=0
        c=bot();self.assertIsNone(c.decision(Field(b,'100'),2199)[0])
        b['battlefield']['roles']['1']['state']='idle'
        a,_=c.decision(Field(b,'100'),2199)
        self.assertEqual(a[1]['target'],{'x':1,'y':1});self.assertTrue(c.random_dig.returning)
        b['battlefield']['roles']['1'].update(state='idle',position={'x':1,'y':1})
        self.assertIsNone(c.decision(Field(b,'100'),2199)[0])
        b['battlefield']['roles']['3']['state']='die'
        self.assertEqual(c.decision(Field(b,'100'),2199)[0][1]['target'],{'x':3,'y':3})

    def test_random_keeps_actual_march_and_avoid_rechecks_locked_target(self):
        b=body();b['battlefield']['roles']['1']['state']='march'
        b['battlefield']['marches']['7']={'id':7,'codeId':1,'to':{'x':4,'y':4},'endTime':2500}
        self.assertEqual(RandomDigSelector().select(Field(b,'100'),2199),{'x':4,'y':4})
        s=RandomDigSelector(avoid=True);self.assertEqual(s.select(Field(b,'100'),2199),{'x':4,'y':4})
        enemy(b,'march',{'x':4,'y':4});self.assertEqual(s.select(Field(b,'100'),2199),{'x':3,'y':3})

    def test_diggability_and_end_states(self):
        for changes in ({'hP':0},{'belongsLegionId':10},{'protectTime':2300}):
            b=body();b['battlefield']['buildingData']['3_3'].update(changes)
            self.assertFalse(diggable(Field(b,'100'),'3_3',2201))
        for state in ('ended','waiting'):
            b=body();b['battlefield']['state']=state
            self.assertIsNone(bot().decision(Field(b,'100'),2201)[0])
        for state in ('die','watching','resurrect'):
            b=body();b['battlefield']['roles']['1']['state']=state
            self.assertIsNone(bot().decision(Field(b,'100'),2201)[0])

    async def test_unknown_never_resends_and_rejected_target_changes(self):
        b=body();b['battlefield'].update(openTime=int(time.time())-1300,endTime=int(time.time())+3600)
        for failure in ('uncertain','rejected'):
            client=type('Client',(),{'request':AsyncMock(side_effect=GameError(failure))})()
            c=bot(client=client)
            if failure=='uncertain':
                for _ in range(2):
                    with self.assertRaises(GameError):await c.step(Field(b,'100'))
                self.assertEqual(client.request.await_count,1)
            else:
                await c.step(Field(b,'100'));c.last_action=0
                self.assertEqual(c.destination(Field(b,'100')),{'x':4,'y':4})

    async def test_redirect_waits_for_state_then_read_resync_without_resending(self):
        b=body();b['battlefield'].update(openTime=int(time.time())-100,endTime=int(time.time())+3600)
        b['battlefield']['roles']['1'].update(state='march',position={'x':3,'y':3});enemy(b,'march')
        b['battlefield']['marches']['7']={'id':7,'codeId':1,'to':{'x':3,'y':3},'endTime':time.time()+100}
        client=type('Client',(),{'request':AsyncMock(return_value={})})();c=bot(client=client)
        await c.step(Field(b,'100'));c.last_action=0
        self.assertIn('同步',await c.step(Field(b,'100')))
        signature,when=c._redirect_pending;c._redirect_pending=(signature,when-16)
        with self.assertRaises(GameError) as caught:await c.step(Field(b,'100'))
        self.assertEqual(caught.exception.kind,'salt_disconnected');self.assertFalse(c._uncertain)
        self.assertEqual(client.request.await_count,1)

    async def test_rejected_redirect_has_state_cooldown(self):
        b=body();b['battlefield'].update(openTime=int(time.time())-100,endTime=int(time.time())+3600)
        b['battlefield']['roles']['1'].update(state='march',position={'x':3,'y':3});enemy(b)
        b['battlefield']['marches']['7']={'id':7,'codeId':1,'to':{'x':3,'y':3},'endTime':time.time()+100}
        client=type('Client',(),{'request':AsyncMock(side_effect=GameError('rejected'))})();c=bot(client=client)
        await c.step(Field(b,'100'));c.last_action=0;await c.step(Field(b,'100'))
        self.assertEqual(client.request.await_count,1)


class RandomSettings(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=integration.FollowApiIntegrationTest.asyncSetUp
    asyncTearDown=integration.FollowApiIntegrationTest.asyncTearDown
    account=integration.FollowApiIntegrationTest.account
    refresh=integration.FollowApiIntegrationTest.refresh

    async def test_single_and_group_no_leader_three_providers(self):
        for n,provider in enumerate(('cs','dream','dianfeng')):
            aid,_=await self.account(610+n,10,999,provider=provider)
            for mode in ('random','avoid'):
                self.store.db.execute('DELETE FROM settings WHERE key=?',('club:'+aid,));self.store.db.commit()
                r=await self.client.post('/api/salt/settings?provider='+provider,json={'accountId':aid,'mode':mode,'speed':False})
                self.assertEqual(r.status,200,await r.json())
                self.assertEqual(self.runner._follow_options(aid,self.store.account(aid))['mode'],mode)
                r=await self.client.post('/api/salt/group-settings?provider='+provider,json={'group':'离线测试组','mode':mode,'speed':False})
                self.assertEqual(r.status,200,await r.json())
                self.assertEqual(self.store.setting('follow:'+aid)['attackMode'],'building')
