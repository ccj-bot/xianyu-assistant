"""Workflow integration through per-step client factories, without game/network I/O."""
import asyncio
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import jobs
from daily_workflow import save_policies,load_runs
from game_client import GameError
from jobs import Runner
from storage import Store
import test_rewards_queue as base


class Scenario(base.Scenario):
    def __init__(self):
        super().__init__()
        self.trace=[];self.active=0;self.max_active=0;self.fail=None
        self.entered=asyncio.Event();self.release=asyncio.Event();self.hang=False
        self.swap_before_rewards=False

    async def request(self,command,params):
        if command in ('mail_claimallattachment','system_claimhangupreward','legion_signin'):
            self.calls.append((command,dict(params)))
            if self.hang and command=='mail_claimallattachment':
                self.entered.set();await self.release.wait()
            if self.fail==command:raise GameError('rejected',10000)
            if self.fail=='unknown':raise GameError('uncertain')
            return {}
        return await super().request(command,params)


class Factory:
    def __init__(self,scenario,kind):self.scenario=scenario;self.kind=kind

    def __call__(self,credentials):
        scenario=self.scenario;kind=self.kind
        class Client:
            @property
            def server_time_ms(self):return scenario.server_time_ms
            async def __aenter__(self):
                scenario.active+=1;scenario.connections+=1
                scenario.max_active=max(scenario.max_active,scenario.active)
                if kind=='rewards' and scenario.swap_before_rewards:
                    scenario.body['role']['roleId']+=100
                return self
            async def __aexit__(self,*_):
                scenario.active-=1;scenario.closed+=1
            async def request(self,command,params):
                scenario.trace.append((kind,command))
                return await scenario.request(command,params)
        return Client()


class WorkflowRunnerTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory();self.store=Store(self.temp.name)
        self.scenario=Scenario()
        self.runner=Runner(self.store,client_factory=Factory(self.scenario,'normal'),
            daily_factory=Factory(self.scenario,'daily'),rewards_factory=Factory(self.scenario,'rewards'))
        self.pacing=patch.object(jobs,'asyncio',base.FastPacing());self.pacing.start()
        credentials={'url':'ws://offline.invalid/agent','roleToken':'fixture-only',
            'sessionProvider':'cs','serverId':1,'version':'fixture'}
        self.account=self.store.save_verified_account('workflow fixture','创世','group',credentials,
            {'roleId':'42','serverId':1,'sessionProvider':'cs'})
        self.store.set_setting('dailyConfig:cs:1',base.checked_config())

    async def asyncTearDown(self):
        await self.runner.close();self.pacing.stop()
        self.store.db.close();self.temp.cleanup()

    def save(self,steps=None):
        save_policies(self.store,[self.account],{'steps':steps or ['daily','daily_rewards']})

    async def run_workflow(self):
        job=self.runner.create('daily_workflow',[self.account])
        task=self.runner.tasks.get(job)
        if task:await asyncio.wait_for(asyncio.shield(task),10)
        item=self.store.rows('SELECT * FROM items WHERE job_id=?',(job,))[0]
        return job,item,load_runs(self.store,self.account)[-1]

    async def test_rejected_basic_claim_continues_to_rewards_with_serial_restricted_clients(self):
        self.save();self.scenario.fail='legion_signin'
        _,item,run=await self.run_workflow()
        self.assertEqual(item['state'],'partial')
        self.assertEqual([row['step'] for row in run['steps']],['daily','daily_rewards'])
        self.assertEqual(run['steps'][0]['status'],'partial')
        self.assertIn(('rewards','system_signinreward'),self.scenario.trace)
        self.assertNotIn(('daily','system_signinreward'),self.scenario.trace)
        self.assertNotIn(('rewards','legion_signin'),self.scenario.trace)
        self.assertEqual(self.scenario.max_active,1)
        self.assertEqual(self.scenario.connections,self.scenario.closed)

    async def test_unknown_basic_claim_stops_before_next_step(self):
        self.save();self.scenario.fail='unknown'
        _,item,run=await self.run_workflow()
        self.assertEqual(item['state'],'uncertain')
        self.assertEqual(run['state'],'uncertain')
        self.assertEqual([row['status'] for row in run['steps']],['uncertain','pending'])
        self.assertFalse(any(kind=='rewards' for kind,_ in self.scenario.trace))
        self.assertEqual(sum(command=='mail_claimallattachment' for _,command in self.scenario.trace),1)

    async def test_queue_freezes_policy_even_when_saved_template_changes(self):
        self.save()
        job=self.runner.create('daily_workflow',[self.account])
        self.save(['daily'])
        await asyncio.wait_for(asyncio.shield(self.runner.tasks[job]),10)
        run=load_runs(self.store,self.account)[-1]
        self.assertEqual([row['step'] for row in run['steps']],['daily','daily_rewards'])
        self.assertIn(('rewards','system_signinreward'),self.scenario.trace)

    async def test_identity_swap_before_second_step_prevents_its_claims(self):
        self.save();self.scenario.swap_before_rewards=True
        _,item,run=await self.run_workflow()
        self.assertEqual(item['state'],'failed')
        self.assertEqual(run['steps'][1]['status'],'failed')
        self.assertNotIn(('rewards','system_signinreward'),self.scenario.trace)

    async def test_cancellation_persists_interrupted_and_never_starts_rewards(self):
        self.save();self.scenario.hang=True
        job=self.runner.create('daily_workflow',[self.account])
        await asyncio.wait_for(self.scenario.entered.wait(),2)
        task=self.runner.tasks[job];task.cancel()
        with self.assertRaises(asyncio.CancelledError):await task
        run=load_runs(self.store,self.account)[-1]
        self.assertEqual(run['state'],'interrupted')
        self.assertEqual(run['steps'][0]['status'],'interrupted')
        self.assertEqual(run['steps'][1]['status'],'pending')
        self.assertFalse(any(kind=='rewards' for kind,_ in self.scenario.trace))

    async def test_unsaved_and_browser_injected_steps_never_connect(self):
        with self.assertRaises(ValueError):self.runner.create('daily_workflow',[self.account])
        self.save()
        for options in ({'steps':['weekly_run']},{'command':'store_purchase'}):
            with self.assertRaises(ValueError):self.runner.create('daily_workflow',[self.account],options)
        self.assertEqual(self.scenario.trace,[])


if __name__=='__main__':unittest.main()
