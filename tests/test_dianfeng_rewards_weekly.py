"""DF manifest authority, earned rewards and native weekly transport fixtures."""
import asyncio
from copy import deepcopy
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

sys.path[:0]=[str(Path(__file__).resolve().parent),str(Path(__file__).resolve().parents[1])]
from daily_rewards import plan_daily_rewards, verify_claim, DAY
from card_rewards import plan_card_rewards
from dianfeng_login import DianfengClient
from game_client import GameClient, GameError
from rewards_client import rewards_client
from rewards_config import packaged_daily_candidate, verify_runtime_config
from rewards_task import run_rewards
from session_hub import SessionHub
from storage import Store
from jobs import Runner
from weekly_client import weekly_client, DianfengWeeklyClient
from weekly_events import plan_weekly_events
from weekly_task import candidate_config
import test_daily_rewards as daily
import test_weekly_events as weekly
from test_dianfeng_integration import credentials
from test_rewards_queue import Scenario, FakeFactory, role_body, DEFAULT
from test_weekly_queue import Scenario as WeeklyScenario


class ManifestTests(unittest.IsolatedAsyncioTestCase):
    def client(self,manifest):
        return SimpleNamespace(credentials={'sessionProvider':'dianfeng'},
            config_manifest=AsyncMock(return_value=manifest),request=AsyncMock())

    def config(self):
        return packaged_daily_candidate('dianfeng',1026501)

    async def test_native_manifest_validates_exact_table_source_not_stale_ws_version(self):
        cfg=self.config();client=self.client({'dataBundleVer':cfg['version'],
            'config':{'dataBundleVer':cfg['version']},'cdnUrl':'http://newcdn.hfqynn.top'})
        result=await verify_runtime_config(cfg,'dianfeng',1026501,client)
        self.assertTrue(result['current']);client.request.assert_not_awaited()
        self.assertEqual(cfg['tables']['CardConf']['1']['cardSpend'],0)

    async def test_changed_version_cdn_or_conflicting_manifest_invalidates_rules(self):
        cfg=self.config()
        for manifest in [
            {'dataBundleVer':'new-version','cdnUrl':'http://newcdn.hfqynn.top'},
            {'dataBundleVer':cfg['version'],'cdnUrl':'http://another.example'},
            {'dataBundleVer':cfg['version'],'cdnUrl':'http://newcdn.hfqynn.top','config':{'dataBundleVer':'other'}},
        ]:
            with self.subTest(manifest=manifest):
                self.assertFalse((await verify_runtime_config(cfg,'dianfeng',1026501,self.client(manifest)))['current'])

    async def test_other_providers_cannot_use_df_manifest_authority(self):
        cfg=self.config();cfg['provider']='cs';client=self.client({})
        self.assertFalse((await verify_runtime_config(cfg,'cs',1,client))['current'])
        client.config_manifest.assert_not_awaited()

    async def test_failed_manifest_read_does_not_turn_candidates_current(self):
        client=self.client({});client.config_manifest.side_effect=GameError('network')
        self.assertFalse((await verify_runtime_config(self.config(),'dianfeng',1026501,client))['current'])

    async def test_provider_weekly_factory_uses_df_role_validation(self):
        creds=credentials('dianfeng',auth=False);client=weekly_client(creds)
        self.assertIsInstance(client,DianfengWeeklyClient)
        with patch.object(DianfengClient,'request',new=AsyncMock(return_value={})) as role, patch.object(GameClient,'request',new=AsyncMock(return_value={})) as wire:
            await client.request('role_getroleinfo',SessionHub().role_params(creds))
            role.assert_awaited_once()
            await client.request('activity_get',{})
            await client.request('hero_recruit',{'recruitNumber':10,'recruitType':1,'byClub':False})
            self.assertEqual(wire.await_count,2)
            with self.assertRaises(GameError):await client.request('hero_recruit',{'recruitNumber':100,'recruitType':1,'byClub':False})
            with self.assertRaises(GameError):await client.request('shop_buy',{})

    async def test_weekly_packets_use_native_signed_x_framing(self):
        import hashlib
        from test_weekly_client import OfflineSocket
        client=SessionHub().weekly_client(credentials('dianfeng',auth=False))
        socket=OfflineSocket(client);client.ws=socket
        client.tasks=[SimpleNamespace(done=lambda:False)]
        command='hero_recruit'
        params={'recruitNumber':10,'recruitType':1,'byClub':False}
        await client.request(command,params)
        frame=socket.frames[0];envelope=socket.envelopes[0]
        self.assertTrue(frame.startswith(b'px'))
        digest=hashlib.md5(envelope['body']).hexdigest()
        text='|'.join([client.credentials['roleToken'],command,str(envelope['seq']),str(envelope['time']),digest,'xianyu-ws-packet-sign-v1'])
        self.assertEqual(envelope['sign'],hashlib.md5(text.encode()).hexdigest())


class PlanningTests(unittest.TestCase):
    def test_packaged_df_weekly_rules_bind_to_the_selected_realm_before_planning(self):
        cfg=candidate_config(SimpleNamespace(setting=lambda key:None),'dianfeng',weekly.SID)
        self.assertEqual(cfg['serverId'],weekly.SID)
        result=weekly.plan(cfg=cfg,provider='dianfeng',event_types=[1])
        self.assertEqual(result['actions'][0]['command'],'hero_recruit')
        other=candidate_config(SimpleNamespace(setting=lambda key:None),'dianfeng',weekly.SID+1)
        self.assertEqual(other['serverId'],weekly.SID+1)
        self.assertEqual(cfg['serverId'],weekly.SID)

    def test_df_next_reset_markers_allow_earned_points_and_threshold_claims(self):
        body=daily.role();task=body['role']['dailyTask'];task.update(dailyTime=daily.TODAY+DAY,
            weekTime=daily.MONDAY+7*DAY,dailyPoint=100,weekPoint=500)
        plan=plan_daily_rewards(body,daily.config('dianfeng'),provider='dianfeng',
            expected_role_id=421361,server_time_ms=daily.NOW_MS)
        action=next(a for a in plan['actions'] if a['command']=='task_claimdailypoint')
        self.assertTrue(action['period']['nextReset'])
        self.assertEqual({a['command'] for a in plan['actions']} & {'task_claimdailyreward','task_claimweekreward'},
                         {'task_claimdailyreward','task_claimweekreward'})
        task['complete']['34']=-3
        self.assertTrue(verify_claim(action,body)['confirmed'])
        task['dailyTime']+=DAY
        self.assertFalse(verify_claim(action,body)['confirmed'])
        # The same future marker never changes CS/WS conventions.
        result=plan_daily_rewards(body,daily.config('cs'),provider='cs',expected_role_id=421361,server_time_ms=daily.NOW_MS)
        self.assertFalse(any(a['command'].startswith('task_') for a in result['actions']))

    def test_packaged_cards_use_live_ownership_and_claim_time(self):
        body={'role':{'roleId':42,'serverId':1026501,'cardTime':{'1':{'lastClaimTime':0},
              '4001':{'lastClaimTime':0,'expireTime':daily.NOW+100},
              '4002':{'lastClaimTime':0,'expireTime':daily.NOW-1}}}}
        cfg=packaged_daily_candidate('dianfeng',1026501)
        plan=plan_card_rewards(body,cfg,provider='dianfeng',expected_role_id=42,server_time_ms=daily.NOW_MS)
        self.assertEqual([a['params']['cardId'] for a in plan['actions']],[1,4001])

    def test_df_recruit_plan_binds_second_timestamp_to_current_event(self):
        act=weekly.activity('dianfeng')
        for state in act['activity']['myTotalInfo'].values():state['openTime']=weekly.START//1000
        plan=weekly.plan(act=act,provider='dianfeng',event_types=[1],target_rounds=1)
        self.assertEqual(plan['actions'][0]['command'],'hero_recruit')
        act['activity']['myTotalInfo']['1']['openTime']-=604800
        plan=weekly.plan(act=act,provider='dianfeng',event_types=[1])
        self.assertFalse(plan['actions'])


class RunnerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory();self.store=Store(self.temp.name)
        self.scenarios={};factory=FakeFactory(self.scenarios)
        self.runner=Runner(self.store,client_factory=factory,rewards_factory=factory,weekly_factory=factory)

    async def asyncTearDown(self):
        await self.runner.close();self.store.db.close();self.temp.cleanup()

    def account(self,scenario,provider='dianfeng'):
        self.scenarios['1']=scenario;creds=credentials(provider,auth=False)
        rid=scenario.body['role']['roleId'];sid=scenario.body['role']['serverId']
        creds.update(fixtureId='1',serverId=sid,expectedRoleId=rid)
        return self.store.save_verified_account('offline','巅峰' if provider=='dianfeng' else '创世','默认分组',creds,
            {'roleId':str(rid),'serverId':sid,'sessionProvider':provider})

    async def complete(self,job):
        await asyncio.wait_for(self.runner.tasks[job],5)
        return self.store.rows('SELECT state FROM items WHERE job_id=?',(job,))[0]['state']

    async def test_welfare_read_collects_pending_sign_cards_and_tasks_without_claims(self):
        s=Scenario(daily.role(),server_time_ms=daily.NOW_MS);s.body['role']['cardTime']={}
        aid=self.account(s,provider='cs');self.store.set_setting('dailyConfig:cs:26501',daily.config())
        s.version_body={'dataBundleVer':'fixture-current-v1'}
        job=self.runner.create('daily_rewards_read',[aid]);self.assertEqual(await self.complete(job),'done')
        self.assertEqual(s.writes(),[])
        view=self.store.setting('rewards:'+aid)
        self.assertEqual(view['cards'][0]['status'],'available')
        self.assertEqual(len(view['tasks']),3)

    async def test_df_rewards_claims_only_pending_sign_and_owned_card_with_one_manifest_read(self):
        s=Scenario(role_body(tasks=True));s.body['role']['cardTime']['1']['lastClaimTime']=0
        s.body['role']['dailyTask'].update(complete={},dailyPoint=0,weekPoint=0)
        aid=self.account(s)
        async def sync(command,params):return {} if command=='task_checkdailytask' else DEFAULT
        s.handler=sync
        original=self.runner.rewards_factory
        manifest=AsyncMock(return_value={'dataBundleVer':'22736','cdnUrl':'http://newcdn.hfqynn.top'})
        def factory(creds):
            client=original(creds);client.credentials=creds;client.config_manifest=manifest;return client
        self.runner.rewards_factory=factory
        job=self.runner.create('daily_rewards',[aid]);self.assertEqual(await self.complete(job),'done')
        self.assertEqual([c for c,p in s.writes() if c!='task_checkdailytask'],['system_signinreward','card_claimreward'])
        manifest.assert_awaited_once()
        self.assertEqual(s.role_reads,4)
        self.assertEqual(self.store.setting('rewards:'+aid)['completed'],2)

    async def test_recruit_fill_stops_after_one_current_round(self):
        s=WeeklyScenario('dianfeng');aid=self.account(s)
        self.store.set_setting('weeklyConfig:dianfeng:'+str(weekly.SID),weekly.config('dianfeng'))
        job=self.runner.create('weekly_fill',[aid],{'eventTypes':[1]})
        state=await self.complete(job)
        self.assertIn(state,('done','partial'))
        self.assertEqual(sum(p['recruitNumber'] for cmd,p in s.writes() if cmd=='hero_recruit'),20)
        self.assertEqual(s.activity['activity']['myTotalInfo']['1']['rounds'],2)
        # Each confirmed readback is the next plan's input, avoiding a duplicate
        # full role/activity pair between two batches.
        self.assertEqual(s.activity_reads,4)  # fill read, execution read, two readbacks


if __name__=='__main__':unittest.main()
