"""Native DF round choices, CDKs and read-only assets; no network or live use."""
import asyncio
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock,patch

sys.path[:0]=[str(Path(__file__).resolve().parent),str(Path(__file__).resolve().parents[1])]
from assets_client import DianfengAssetsReadClient
from assets_task import inspect_assets
from dianfeng_login import DianfengClient
from game_client import GameClient,GameError,role_summary
from jobs import Runner
from redeem_client import DianfengRedeemClient
from redeem_codes import default_codes
from round_reward_client import DianfengRoundRewardClient
from session_hub import SessionHub
from storage import Store
from weekly_round_rewards import (round_reward_view,plan_round_reward_claim,verify_round_reward_claim,
    CONFIG_KEY,run_round_reward_read,run_round_reward_claim)
from test_dianfeng_integration import credentials
from test_assets_integration import snapshot,SECRETS
from test_weekly_client import OfflineSocket
from test_rewards_queue import Scenario,FakeFactory,DEFAULT
import test_weekly_round_rewards as rounds


class TransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_native_factories_preserve_signed_x_packets_for_claims(self):
        hub=SessionHub();creds=credentials('dianfeng',auth=False)
        for factory,kind,command,params in [
            (hub.round_rewards_client,DianfengRoundRewardClient,'activity_claimweekactreward',{'typ':1,'selectRewardsMap':{'0':1}}),
            (hub.redeem_client,DianfengRedeemClient,'system_claimcdkreward',{'key':'OFFLINE','platformType':'android'})]:
            client=factory(creds);self.assertIsInstance(client,kind)
            socket=OfflineSocket(client);client.ws=socket;client.tasks=[SimpleNamespace(done=lambda:False)]
            await client.request(command,params)
            envelope=socket.envelopes[0];digest=hashlib.md5(envelope['body']).hexdigest()
            text='|'.join([creds['roleToken'],command,str(envelope['seq']),str(envelope['time']),digest,'xianyu-ws-packet-sign-v1'])
            self.assertEqual(envelope['sign'],hashlib.md5(text.encode()).hexdigest())
            self.assertTrue(socket.frames[0].startswith(b'px'))
            with self.assertRaises(GameError):await client.request('shop_buy',{})

    async def test_asset_factory_only_queries_and_validates_own_role(self):
        hub=SessionHub();creds=credentials('dianfeng',auth=False);client=hub.assets_client(creds)
        self.assertIsInstance(client,DianfengAssetsReadClient)
        with patch.object(DianfengClient,'request',new=AsyncMock(return_value={})) as read:
            await client.request('role_getroleinfo',hub.role_params(creds));read.assert_awaited_once()
            for command in ('hero_recruit','item_openbox','equipment_quench','card_claimreward'):
                with self.assertRaises(GameError):await client.request(command,{})
            with self.assertRaises(GameError):await client.request('role_getroleinfo',{})


class AssetAndChoiceTests(unittest.TestCase):
    def test_native_empty_pearl_marker_does_not_hide_other_fish_or_fabricate_a_binding(self):
        body=snapshot();body['role']['heroes']['101'].update(artifactId=0,pearlId=-1)
        result=inspect_assets(body,provider='dianfeng',summary={'roleId':'42','serverId':1,'sessionProvider':'dianfeng'})
        self.assertEqual(result['partialSections'],[])
        self.assertEqual(result['fish']['equipment'][0]['pearl_id'],'-1')
        self.assertFalse(result['fish']['equipment'][0]['has_fish'])
        self.assertFalse(any(w=='equipped_pearl_missing_from_map' for w in result['fish']['warnings']))
    def test_native_asset_fields_are_bounded_named_and_preserve_large_quantities(self):
        body=snapshot(quantity=2**60);body['role'].update(pets={},battleTeam={'0':101})
        body['role']['items']['1001']={'itemId':1001,'quantity':123}
        summary=role_summary(body,{'sessionProvider':'dianfeng'})
        result=inspect_assets(body,provider='dianfeng',summary=summary)
        self.assertEqual(result['provider'],'dianfeng')
        self.assertEqual(next(i for i in result['items']['items'] if i['itemId']==1101)['quantity'],str(2**60))
        self.assertEqual(next(i for i in result['items']['items'] if i['itemId']==1001)['displayName'],'招募令')
        self.assertEqual(result['lineup']['slots'][0]['heroId'],'101')
        text=json.dumps(result)
        for secret in SECRETS:self.assertNotIn(secret,text)

    def test_missing_native_asset_maps_remain_unknown(self):
        body={'role':{'roleId':42,'serverId':1}}
        result=inspect_assets(body,provider='dianfeng',summary={'roleId':'42','serverId':1,'sessionProvider':'dianfeng'})
        self.assertNotEqual(result['items']['sources']['items']['state'],'ok')
        self.assertEqual(result['lineup']['status'],'unknown')

    def test_df_choices_bind_period_counter_and_explicit_selected_reward(self):
        cfg=rounds.config('dianfeng');body=rounds.role();act=rounds.activity('dianfeng')
        scope=rounds.scope(provider='dianfeng')
        view=round_reward_view(body,act,cfg,**scope);event=view['events'][0]
        plan=plan_round_reward_claim(body,act,cfg,rounds.selected(event,{'1':2}),**scope)
        action=plan['actions'][0]
        self.assertEqual(action['params'],{'typ':1,'selectRewardsMap':{'1':2}})
        rounds.mark_claim(body,1,2)
        self.assertTrue(verify_round_reward_claim(action,body,act,cfg,**scope)['confirmed'])
        # Reusing the old browser choice cannot spend a second entitlement.
        retry=plan_round_reward_claim(body,act,cfg,rounds.selected(event,{'1':2}),**scope)
        self.assertFalse(retry['actions'])

    def test_df_codebank_starts_empty_and_never_imports_other_provider_codes(self):
        self.assertEqual(default_codes('dianfeng'),[])
        self.assertNotEqual(default_codes('cs'),[])


class RunnerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory();self.store=Store(self.temp.name)

    async def asyncTearDown(self):
        self.store.db.close();self.temp.cleanup()

    async def test_df_round_read_and_claim_reuse_existing_counter_verification(self):
        runner=rounds.FixtureRunner(self.store);client=rounds.FixtureClient('dianfeng')
        creds=credentials('dianfeng',auth=False)
        creds.update(serverId=rounds.base.SID,expectedRoleId=int(rounds.base.RID))
        summary=role_summary(client.body,creds)
        aid=self.store.save_verified_account('DF','巅峰','默认分组',creds,summary)
        self.store.set_setting(CONFIG_KEY+'dianfeng:'+str(rounds.base.SID),rounds.config('dianfeng'))
        view=await run_round_reward_read(runner,'job',aid,client,creds,{},summary)
        self.assertEqual(client.writes(),[])
        self.assertEqual(view['events'][0]['options'][0]['displayName'],'万能红将碎片')
        policy=rounds.selected(view['events'][0])
        result=await run_round_reward_claim(runner,'job',aid,client,creds,{},summary,policy)
        self.assertEqual(result['status'],'done');self.assertEqual(len(client.writes()),1)
        await run_round_reward_claim(runner,'job',aid,client,creds,{},summary,policy)
        self.assertEqual(len(client.writes()),1)

    async def test_df_code_queue_uses_two_codes_once_and_reuses_confirmed_readback(self):
        s=Scenario();s.body['role']['statistics']={}
        factory=FakeFactory({'1':s});runner=Runner(self.store,client_factory=factory,redeem_factory=factory)
        creds=credentials('dianfeng',auth=False);creds.update(fixtureId='1',serverId=1,expectedRoleId=42)
        aid=self.store.save_verified_account('DF','巅峰','默认分组',creds,{'roleId':'42','serverId':1,'sessionProvider':'dianfeng'})
        self.store.set_setting('redeemCodes:dianfeng',['OFFLINE_A','OFFLINE_B'])
        async def redeem(command,params):
            if command=='system_claimcdkreward':
                s.body['role']['statistics']['cdk:'+params['key']+'_0']=1
                return {}
            return DEFAULT
        s.handler=redeem
        try:
            job=runner.create('redeem_codes',[aid]);await asyncio.wait_for(runner.tasks[job],5)
            self.assertEqual(self.store.rows('SELECT state FROM items WHERE job_id=?',(job,))[0]['state'],'done')
            self.assertEqual([p['key'] for c,p in s.writes()],['OFFLINE_A','OFFLINE_B'])
            self.assertEqual(s.role_reads,4)
            job=runner.create('redeem_codes',[aid]);await asyncio.wait_for(runner.tasks[job],5)
            self.assertEqual(len(s.writes()),2)
        finally:await runner.close()


if __name__=='__main__':unittest.main()
