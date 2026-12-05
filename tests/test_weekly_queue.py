"""Weekly Runner integration against mutable protocol fixtures; no sockets."""
import asyncio
from copy import deepcopy
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import jobs
import weekly_task
import test_rewards_queue as base
import test_weekly_events as fixture
from game_client import GameError
from jobs import Runner
from storage import Store


class Scenario(base.Scenario):
    def __init__(self,provider):
        super().__init__(fixture.role(),server_time_ms=fixture.NOW)
        self.activity=fixture.activity(provider)
        self.version_body={'dataBundleVer':'offline-v1'}
        self.body['role'].update(statistics={},statisticsTime={})
        for row in self.activity['activity']['activity']:
            row['data']['rounds']=2
            row['data']['rewards']=[{'num':10 if row['type']==1 else 50},
                                    {'num':20 if row['type']==1 else 100}]
        self.activity_reads=0
        self.activity_handler=None
        self.write_handler=None
        self.cooldown=0
        self.omit_cd=False

    def writes(self):
        return [(cmd,p) for cmd,p in self.calls if cmd not in
                ('role_getroleinfo','activity_get','system_getdatabundlever')]

    async def request(self,command,params):
        if command=='activity_get':
            self.calls.append((command,deepcopy(params)))
            self.activity_reads+=1
            if self.activity_handler:await self.activity_handler(self.activity_reads)
            return deepcopy(self.activity)
        if command in ('role_getroleinfo','system_getdatabundlever'):
            return await super().request(command,params)
        self.calls.append((command,deepcopy(params)))
        if self.write_handler:
            value=await self.write_handler(command,params)
            if value is not base.DEFAULT:return value
        typ=1 if command=='hero_recruit' else 2
        number=params['recruitNumber'] if typ==1 else params['number']
        item=1001 if typ==1 else params['itemId']
        increment=number*(1 if typ==1 or item==2001 else 50)
        entry=next(e for e in self.activity['activity']['activity'] if e['type']==typ)
        aid=entry['id'];state=self.activity['activity']['myTotalInfo'][str(aid)]
        limit=entry['data']['rewards'][-1]['num'];maximum=entry['data']['rounds']
        total=(state['rounds']-1)*limit+state['num']+increment
        round_number=min(total//limit+1,maximum)
        fixture.set_progress(self.activity,aid,round_number,total-(round_number-1)*limit)
        self.body['role']['items'][str(item)]['quantity']-=number
        return {} if self.omit_cd else {('cDTime' if typ==1 else 'openCDTime'):self.cooldown}


class WeeklyQueueTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory();self.store=Store(self.temp.name)
        self.scenarios={};factory=base.FakeFactory(self.scenarios)
        self.runner=Runner(self.store,client_factory=factory,weekly_factory=factory)
        self.patches=[patch.object(jobs,'asyncio',base.FastPacing()),
                      patch.object(weekly_task,'asyncio',base.FastPacing())]
        for p in self.patches:p.start()

    async def asyncTearDown(self):
        await self.runner.close()
        for p in self.patches:p.stop()
        self.store.db.close();self.temp.cleanup()

    def account(self,provider='dream',*,configured=True):
        key=str(len(self.scenarios)+1);s=Scenario(provider)
        s.body['role']['roleId']=int(fixture.RID)+len(self.scenarios)
        self.scenarios[key]=s
        credentials={'url':'ws://offline.invalid/agent','roleToken':'fixture-only',
            'sessionProvider':provider,'serverId':fixture.SID,'fixtureId':key,'version':'fixture'}
        a=self.store.save_account('fixture-'+key,{'cs':'创世','wushuang':'无双','dream':'梦想'}[provider],
            'fixture',credentials,'fixture:'+key)
        self.store.mark_account(a,'verified',{'roleId':str(s.body['role']['roleId']),
            'serverId':fixture.SID,'sessionProvider':provider})
        if configured:self.store.set_setting('weeklyConfig:'+provider+':'+str(fixture.SID),fixture.config(provider))
        return a,s

    def item(self,j,a):return self.store.rows('SELECT * FROM items WHERE job_id=? AND account_id=?',(j,a))[0]
    async def complete(self,j):
        task=self.runner.tasks.get(j)
        if task:await asyncio.wait_for(asyncio.shield(task),30)
    async def wait_until(self,predicate):
        async def wait():
            while not predicate():await asyncio.sleep(.001)
        await asyncio.wait_for(wait(),2)
    async def run_job(self,a,action='weekly_run',**options):
        j=self.runner.create(action,[a],options);await self.complete(j);return j

    async def test_read_never_writes_or_checks_material_version(self):
        a,s=self.account();j=await self.run_job(a,'weekly_read')
        self.assertEqual(s.writes(),[])
        self.assertFalse(any(c=='system_getdatabundlever' for c,_ in s.calls))
        self.assertEqual(len(self.store.setting('weekly:'+a)['events']),2)
        self.assertEqual(self.item(j,a)['state'],'done')

    async def test_recruit_all_providers_complete_dynamic_rounds_and_do_not_replay(self):
        for p in ('cs','wushuang','dream'):
            a,s=self.account(p);j=await self.run_job(a,eventTypes=[1])
            self.assertEqual(len(s.writes()),4)
            view=self.store.setting('weekly:'+a)
            self.assertTrue(view['events'][0]['allRoundsDone'])
            self.assertEqual(view['progressGained'],{'1':40})
            self.assertEqual(view['roundRewards'][0]['pendingChoiceRounds'],2)
            self.assertEqual(self.item(j,a)['state'],'partial')
            await self.run_job(a,eventTypes=[1]);self.assertEqual(len(s.writes()),4)
            self.assertTrue(all(cmd=='hero_recruit' for cmd,_ in s.writes()))

    async def test_absolute_first_round_stops_and_never_claims_choice(self):
        a,s=self.account();await self.run_job(a,eventTypes=[1],targetRounds=1)
        self.assertEqual(len(s.writes()),2)
        v=self.store.setting('weekly:'+a)
        self.assertTrue(v['events'][0]['targetDone']);self.assertFalse(v['events'][0]['allRoundsDone'])
        self.assertEqual(v['roundRewards'][0]['pendingChoiceRounds'],1)

    async def test_box_uses_confirmed_score_and_stops_at_target(self):
        a,s=self.account();await self.run_job(a,eventTypes=[2],targetRounds=1)
        self.assertEqual(s.writes(),[('item_openbox',{'itemId':2004,'number':2})])
        self.assertEqual(self.store.setting('weekly:'+a)['progressGained'],{'2':100})

    async def test_audited_missing_cd_uses_schema_default_after_verified_progress(self):
        for p in ('cs','wushuang','dream'):
            a,s=self.account(p);s.omit_cd=True
            await self.run_job(a,eventTypes=[1],maxActions=1)
            view=self.store.setting('weekly:'+a)
            self.assertEqual(view['completedActions'],1)
            self.assertEqual(view['lastAction']['cooldownSource'],'audited_schema_default')
            self.assertEqual(view['lastAction']['cooldownSeconds'],0)

    async def test_explicit_invalid_cd_does_not_receive_an_implicit_zero(self):
        for value in (None,True,-1,float('nan'),'0'):
            a,s=self.account();s.cooldown=value
            j=await self.run_job(a,eventTypes=[1])
            self.assertEqual(len(s.writes()),1);self.assertEqual(self.item(j,a)['state'],'uncertain')
            self.assertEqual(self.store.setting('weekly:'+a)['lastAction']['reason'],'cooldown_invalid')

    async def test_known_empty_inventory_is_partial_without_writes(self):
        a,s=self.account();s.body['role']['items']['1001']['quantity']=0
        j=await self.run_job(a,eventTypes=[1])
        self.assertEqual(s.writes(),[]);self.assertEqual(self.item(j,a)['state'],'partial')

    async def test_missing_candidate_never_invents_materials(self):
        a,s=self.account(configured=False);j=await self.run_job(a,eventTypes=[1])
        self.assertEqual(s.writes(),[]);self.assertEqual(self.item(j,a)['state'],'partial')

    async def test_timeout_stops_without_retry_and_retains_uncertain_material_request(self):
        a,s=self.account()
        async def fail(*_):raise GameError('uncertain')
        s.write_handler=fail;j=await self.run_job(a,eventTypes=[1])
        self.assertEqual(len(s.writes()),1);self.assertEqual(self.item(j,a)['state'],'uncertain')
        self.assertEqual(self.store.setting('weekly:'+a)['lastAction']['status'],'uncertain')
        self.assertEqual((s.connections,s.closed),(1,1))

    async def test_explicit_rejection_does_not_retry(self):
        a,s=self.account()
        async def fail(*_):raise GameError('rejected',400)
        s.write_handler=fail;j=await self.run_job(a,eventTypes=[1])
        self.assertEqual(len(s.writes()),1);self.assertEqual(self.item(j,a)['state'],'partial')

    async def test_network_and_protocol_failures_after_dispatch_are_uncertain(self):
        for kind in ('disconnected','network','protocol'):
            a,s=self.account()
            async def fail(*_):raise GameError(kind)
            s.write_handler=fail;j=await self.run_job(a,eventTypes=[1])
            self.assertEqual(len(s.writes()),1);self.assertEqual(self.item(j,a)['state'],'uncertain')
            self.assertEqual(self.store.setting('weekly:'+a)['status'],'uncertain')

    async def test_missing_cd_and_success_without_progress_are_uncertain(self):
        for response in ({},{'cDTime':0}):
            a,s=self.account()
            async def ignore(*_):return response
            s.write_handler=ignore;j=await self.run_job(a,eventTypes=[1])
            self.assertEqual(len(s.writes()),1);self.assertEqual(self.item(j,a)['state'],'uncertain')

    async def test_post_write_identity_change_is_uncertain_and_not_replayed(self):
        a,s=self.account()
        async def change(read,snapshot):
            if s.writes():snapshot['role']['roleId']+=99
        s.read_handler=change;j=await self.run_job(a,eventTypes=[1])
        self.assertEqual(len(s.writes()),1);self.assertEqual(self.item(j,a)['state'],'uncertain')
        self.assertEqual(self.store.setting('weekly:'+a)['status'],'uncertain')

    async def test_version_is_checked_again_before_every_material_batch(self):
        a,s=self.account()
        async def change(read):
            if s.writes():s.version_body={'dataBundleVer':'updated-v2'}
        s.activity_handler=change;j=await self.run_job(a,eventTypes=[1])
        self.assertEqual(len(s.writes()),1);self.assertEqual(self.item(j,a)['state'],'partial')
        self.assertIn('config_not_current',{r['code'] for r in self.store.setting('weekly:'+a)['blocked']})

    async def test_pause_during_snapshot_discards_plan_and_rechecks_version(self):
        a,s=self.account();entered=asyncio.Event();holder={}
        async def pause(read):
            if read==1:self.runner.control(holder['job'],'pause');entered.set()
        s.activity_handler=pause
        j=self.runner.create('weekly_run',[a],{'eventTypes':[1]});holder['job']=j
        await asyncio.wait_for(entered.wait(),2)
        self.assertEqual(s.writes(),[])
        s.version_body={'dataBundleVer':'updated-v2'};self.runner.control(j,'run')
        await self.complete(j);self.assertEqual(s.writes(),[])
        self.assertEqual(self.item(j,a)['state'],'partial')

    async def test_cooldown_expiry_replans_period_before_next_write(self):
        a,s=self.account();s.cooldown=10
        async def expire(*_):s.server_time_ms=fixture.END
        with patch.object(weekly_task,'wait_cooldown',side_effect=expire):
            await self.run_job(a,eventTypes=[1])
        self.assertEqual(len(s.writes()),1)
        self.assertIn('event_ended',{r['code'] for r in self.store.setting('weekly:'+a)['blocked']})

    async def test_batch_limit_keeps_verified_progress_without_extra_write(self):
        a,s=self.account();j=await self.run_job(a,eventTypes=[1],maxActions=1)
        self.assertEqual(len(s.writes()),1);self.assertEqual(self.item(j,a)['state'],'partial')
        self.assertEqual(self.store.setting('weekly:'+a)['completedActions'],1)

    async def test_one_failed_account_does_not_stop_other_account(self):
        a,s=self.account();b,t=self.account()
        async def fail(*_):raise GameError('uncertain')
        s.write_handler=fail
        j=self.runner.create('weekly_run',[a,b],{'eventTypes':[1],'targetRounds':1})
        await self.complete(j)
        self.assertEqual(len(s.writes()),1);self.assertEqual(len(t.writes()),2)
        self.assertEqual(self.item(j,a)['state'],'uncertain')
        self.assertTrue(self.store.setting('weekly:'+b)['events'][0]['targetDone'])

    async def test_invalid_options_never_create_job(self):
        a,_=self.account()
        for options in ({'eventTypes':[True]},{'eventTypes':[1,1]},
                        {'targetRounds':False},{'maxActions':0},{'command':'hero_recruit'}):
            with self.assertRaises(ValueError):self.runner.create('weekly_run',[a],options)
        self.assertEqual(self.store.rows('SELECT * FROM jobs'),[])


if __name__=='__main__':unittest.main()
