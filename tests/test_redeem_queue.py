"""CDK queue persistence, per-provider isolation and no unknown replay."""
import asyncio
from copy import deepcopy
import unittest
from unittest.mock import patch
import test_weekly_queue as weekly
import test_rewards_queue as base
import redeem_task
from game_client import GameError


class RedeemQueueTest(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=weekly.WeeklyQueueTest.asyncSetUp
    asyncTearDown=weekly.WeeklyQueueTest.asyncTearDown
    account=weekly.WeeklyQueueTest.account
    item=weekly.WeeklyQueueTest.item
    complete=weekly.WeeklyQueueTest.complete
    wait_until=weekly.WeeklyQueueTest.wait_until

    def setup_codes(self,provider='dream',codes=None):
        a,s=self.account(provider)
        self.store.set_setting('redeemCodes:'+provider,codes if codes is not None else ['A','B'])
        async def claim(command,params):
            self.assertEqual(command,'system_claimcdkreward')
            persisted=self.store.setting('redeemHistory:'+a)
            self.assertEqual(next(r for r in persisted if r['code']==params['key'])['status'],'in_flight')
            s.body['role']['statistics']['cdk:'+params['key']+'_0']=1
            return {}
        s.write_handler=claim
        return a,s

    async def run_redeem(self,a):
        with patch.object(redeem_task,'asyncio',base.FastPacing()):
            j=self.runner.create('redeem_codes',[a]);await self.complete(j)
        return j

    async def test_three_providers_use_own_saved_codes_and_profile(self):
        for p,platform in [('cs','android'),('wushuang','h5'),('dream','android')]:
            a,s=self.setup_codes(p,[p+'中文，码！'])
            j=await self.run_redeem(a)
            self.assertEqual(s.writes(),[('system_claimcdkreward',{'key':p+'中文，码！','platformType':platform})])
            self.assertEqual(self.item(j,a)['state'],'done')
            self.assertEqual(self.store.setting('redemptions:'+a)['results'][0]['status'],'confirmed')
            await self.run_redeem(a);self.assertEqual(len(s.writes()),1)

    async def test_role_marker_skips_already_redeemed_without_request(self):
        a,s=self.setup_codes(codes=['A']);s.body['role']['statistics']['cdk:A_0']=1
        await self.run_redeem(a)
        self.assertEqual(s.writes(),[])
        self.assertEqual(self.store.setting('redemptions:'+a)['results'][0]['status'],'already_redeemed')

    async def test_known_rejects_continue_and_are_not_retried(self):
        a,s=self.setup_codes(codes=['USED','INVALID','EXPIRED','OK'])
        normal=s.write_handler
        async def reject(command,params):
            error={'USED':200130,'INVALID':200150,'EXPIRED':200230}.get(params['key'])
            if error:raise GameError('rejected',error)
            return await normal(command,params)
        s.write_handler=reject;j=await self.run_redeem(a)
        self.assertEqual(len(s.writes()),4);self.assertEqual(self.item(j,a)['state'],'done')
        self.assertEqual([r['status'] for r in self.store.setting('redemptions:'+a)['results']],
                         ['already_redeemed','invalid','expired','confirmed'])
        await self.run_redeem(a);self.assertEqual(len(s.writes()),4)

    async def test_unclassified_reject_skips_and_runs_entire_bank(self):
        a,s=self.setup_codes()
        async def reject(*_):raise GameError('rejected',200140)
        s.write_handler=reject;j=await self.run_redeem(a)
        self.assertEqual(len(s.writes()),2);self.assertEqual(self.item(j,a)['state'],'done')
        await self.run_redeem(a)
        self.assertEqual([p['key'] for _,p in s.writes()],['A','B'])
        await self.run_redeem(a);self.assertEqual(len(s.writes()),2)

    async def test_timeout_and_disconnection_stop_and_persist_unknown(self):
        for kind in ('uncertain','disconnected','network','protocol'):
            a,s=self.setup_codes()
            async def fail(*_):raise GameError(kind)
            s.write_handler=fail;j=await self.run_redeem(a)
            self.assertEqual(len(s.writes()),1);self.assertEqual(self.item(j,a)['state'],'uncertain')
            self.assertEqual(self.store.setting('redeemHistory:'+a)[0]['status'],'uncertain')

    async def test_unknown_does_not_replay_even_after_code_removed(self):
        a,s=self.setup_codes()
        async def fail(*_):raise GameError('uncertain')
        s.write_handler=fail;await self.run_redeem(a)
        self.store.mark_account(a,'verified',{'roleId':str(s.body['role']['roleId']),
            'serverId':s.body['role']['serverId'],'sessionProvider':'dream'})
        self.store.set_setting('redeemCodes:dream',['B'])
        j=await self.run_redeem(a)
        self.assertEqual([p['key'] for _,p in s.writes()],['A','B'])
        self.assertEqual(self.item(j,a)['state'],'uncertain')
        self.assertIn('A',[r['code'] for r in self.store.setting('redemptions:'+a)['results']])

    async def test_custom_dream_already_response_needs_no_standard_marker(self):
        a,s=self.setup_codes()
        async def already(*_):return {'code':0,'status':'done','msg':'该兑换码已领取，奖励已到账','reward':[]}
        s.write_handler=already;j=await self.run_redeem(a)
        self.assertEqual(len(s.writes()),2);self.assertEqual(self.item(j,a)['state'],'done')
        results=self.store.setting('redemptions:'+a)['results']
        self.assertEqual([r['status'] for r in results],['already_redeemed','already_redeemed'])
        self.assertTrue(all(r['assetVerified'] is False for r in results))

    async def test_exact_cs_rejection_message_continues_remaining_codes(self):
        a,s=self.setup_codes('cs')
        async def already(*_):
            error=GameError('rejected',10000);error.redeem_message='该礼包码已兑换过';raise error
        s.write_handler=already;j=await self.run_redeem(a)
        self.assertEqual(len(s.writes()),2);self.assertEqual(self.item(j,a)['state'],'done')
        self.assertEqual([r['status'] for r in self.store.setting('redemptions:'+a)['results']],['already_redeemed']*2)

    async def test_reward_receipt_is_distinct_from_independent_asset_verification(self):
        a,s=self.setup_codes()
        async def receipt(*_):return {'reward':[{'type':1,'itemId':1001,'value':5,'ext':0}]}
        s.write_handler=receipt;j=await self.run_redeem(a)
        self.assertEqual(len(s.writes()),2);self.assertEqual(self.item(j,a)['state'],'done')
        result=self.store.setting('redemptions:'+a)['results'][0]
        self.assertEqual(result['status'],'acknowledged');self.assertFalse(result['assetVerified'])
        self.assertIn('未独立复核',result['note'])

    async def test_custom_rejection_requires_fresh_same_identity_before_terminal_record(self):
        a,s=self.setup_codes('cs')
        async def already(*_):
            error=GameError('rejected',10000);error.redeem_message='该礼包码已兑换过';raise error
        async def swap(read,snapshot):
            if s.writes():snapshot['role']['roleId']+=10
        s.write_handler=already;s.read_handler=swap;j=await self.run_redeem(a)
        self.assertEqual(len(s.writes()),1);self.assertEqual(self.item(j,a)['state'],'uncertain')
        self.assertEqual(self.store.setting('redeemHistory:'+a)[0]['status'],'uncertain')

    async def test_fresh_positive_marker_resolves_unknown_without_resending(self):
        a,s=self.setup_codes()
        normal=s.write_handler
        async def accepted_but_timeout(command,params):
            await normal(command,params);raise GameError('uncertain')
        s.write_handler=accepted_but_timeout;await self.run_redeem(a)
        self.store.mark_account(a,'verified',{'roleId':str(s.body['role']['roleId']),
            'serverId':s.body['role']['serverId'],'sessionProvider':'dream'})
        s.write_handler=normal;j=await self.run_redeem(a)
        self.assertEqual([p['key'] for _,p in s.writes()],['A','B'])
        self.assertEqual(self.item(j,a)['state'],'done')
        self.assertEqual([r['status'] for r in self.store.setting('redemptions:'+a)['results']],['confirmed','confirmed'])

    async def test_empty_ack_without_new_marker_stops_uncertain(self):
        a,s=self.setup_codes()
        async def empty(*_):return {}
        s.write_handler=empty;j=await self.run_redeem(a)
        self.assertEqual(len(s.writes()),1);self.assertEqual(self.item(j,a)['state'],'uncertain')

    async def test_post_dispatch_role_change_is_uncertain(self):
        a,s=self.setup_codes()
        async def swap(read,snapshot):
            if s.writes():snapshot['role']['roleId']+=10
        s.read_handler=swap;j=await self.run_redeem(a)
        self.assertEqual(len(s.writes()),1);self.assertEqual(self.item(j,a)['state'],'uncertain')

    async def test_codebook_is_frozen_when_job_is_queued(self):
        a,s=self.setup_codes(codes=['BEFORE'])
        j=self.runner.create('redeem_codes',[a]);self.store.set_setting('redeemCodes:dream',['AFTER'])
        with patch.object(redeem_task,'asyncio',base.FastPacing()):await self.complete(j)
        self.assertEqual([p['key'] for _,p in s.writes()],['BEFORE'])

    async def test_empty_bank_has_explicit_zero_write_result(self):
        a,s=self.setup_codes('wushuang',[]);j=await self.run_redeem(a)
        self.assertEqual(s.writes(),[]);self.assertEqual(self.item(j,a)['state'],'done')
        self.assertIn('为空',self.item(j,a)['note'])

    async def test_history_cannot_be_reused_after_identity_change(self):
        a,s=self.setup_codes(codes=['A']);await self.run_redeem(a)
        s.body['role']['roleId']+=100
        self.store.mark_account(a,'verified',{'roleId':str(s.body['role']['roleId']),
            'serverId':s.body['role']['serverId'],'sessionProvider':'dream'})
        await self.run_redeem(a);self.assertEqual(len(s.writes()),1)

    async def test_browser_cannot_inject_a_redeem_command_or_override_codebank(self):
        a,s=self.setup_codes()
        for opts in ({'codes':['INJECT']},{'command':'system_claimcdkreward'},{'platformType':'h5'}):
            with self.assertRaises(ValueError):self.runner.create('redeem_codes',[a],opts)
        self.assertEqual(s.calls,[])

    async def test_cancelling_in_flight_marks_public_and_private_states_interrupted(self):
        a,s=self.setup_codes();entered=asyncio.Event()
        async def hang(*_):entered.set();await asyncio.Event().wait()
        s.write_handler=hang;j=self.runner.create('redeem_codes',[a])
        await asyncio.wait_for(entered.wait(),2)
        task=self.runner.tasks[j];task.cancel()
        with self.assertRaises(asyncio.CancelledError):await task
        self.assertEqual(self.item(j,a)['state'],'interrupted')
        self.assertEqual(self.store.setting('redemptions:'+a)['status'],'interrupted')
        self.assertEqual(self.store.setting('redeemHistory:'+a)[0]['status'],'interrupted')

    async def test_new_explicit_job_after_in_flight_cancel_skips_old_code_and_handles_other_code(self):
        a,s=self.setup_codes(codes=['A','B'])
        normal=s.write_handler;entered=asyncio.Event()
        async def hang(command,params):
            self.assertEqual(params['key'],'A')
            persisted=self.store.setting('redeemHistory:'+a)
            self.assertEqual(persisted[0]['status'],'in_flight')
            entered.set()
            await asyncio.Event().wait()
        s.write_handler=hang
        first=self.runner.create('redeem_codes',[a])
        await asyncio.wait_for(entered.wait(),2)
        task=self.runner.tasks[first];task.cancel()
        with self.assertRaises(asyncio.CancelledError):await task
        self.assertEqual([p['key'] for _,p in s.writes()],['A'])
        self.assertNotIn('cdk:A_0',s.body['role']['statistics'])
        self.assertEqual(self.store.setting('redeemHistory:'+a)[0]['status'],'interrupted')

        # Keep A in the bank and its marker absent: only the persisted held
        # attempt can prevent replay while the explicit second job handles B.
        s.write_handler=normal
        second=await self.run_redeem(a)
        self.assertNotEqual(first,second)
        self.assertEqual([p['key'] for _,p in s.writes()],['A','B'])
        history={r['code']:r for r in self.store.setting('redeemHistory:'+a)}
        self.assertEqual(history['A']['status'],'interrupted')
        self.assertEqual(history['B']['status'],'confirmed')
        self.assertEqual(self.item(first,a)['state'],'interrupted')
        self.assertEqual(self.item(second,a)['state'],'partial')
        self.assertIn('其余兑换码已处理',self.item(second,a)['note'])

    async def test_pause_during_code_interval_resumes_next_code_without_replaying_acknowledged_code(self):
        a,s=self.setup_codes(codes=['A','B'])
        interval_entered,release_interval=asyncio.Event(),asyncio.Event()
        async def receipt(command,params):
            persisted=self.store.setting('redeemHistory:'+a)
            self.assertEqual(next(r for r in persisted if r['code']==params['key'])['status'],'in_flight')
            self.assertEqual(sum(p['key']==params['key'] for _,p in s.writes()),1)
            return {'reward':[{'type':1,'value':5}]}
        s.write_handler=receipt

        class IntervalGate(base.FastPacing):
            async def sleep(self,delay):
                if not interval_entered.is_set():
                    interval_entered.set()
                    await release_interval.wait()
                else:
                    await asyncio.sleep(0)

        with patch.object(redeem_task,'asyncio',IntervalGate()):
            job=self.runner.create('redeem_codes',[a])
            await asyncio.wait_for(interval_entered.wait(),2)
            self.assertEqual([p['key'] for _,p in s.writes()],['A'])
            self.assertEqual(self.store.setting('redeemHistory:'+a)[0]['status'],'acknowledged')
            self.assertNotIn('cdk:A_0',s.body['role']['statistics'])
            self.runner.control(job,'pause')
            release_interval.set()
            await self.wait_until(lambda:self.item(job,a)['state']=='paused')
            self.assertEqual([p['key'] for _,p in s.writes()],['A'])
            reads_before_resume=s.role_reads
            self.runner.control(job,'run')
            await self.complete(job)

        self.assertGreater(s.role_reads,reads_before_resume)
        self.assertEqual([p['key'] for _,p in s.writes()],['A','B'])
        self.assertEqual([r['status'] for r in self.store.setting('redeemHistory:'+a)],
                         ['acknowledged','acknowledged'])
        self.assertEqual(self.item(job,a)['state'],'done')

    async def test_refresh_cannot_switch_verified_server_or_origin_before_connect(self):
        for changed in ({'serverId':26502},{'url':'ws://different.invalid/agent'}):
            a,s=self.setup_codes('cs')
            original=self.store.account
            def authed(aid):
                value=original(aid);value['credentials']['auth']={'fixture':True};return value
            async def refresh(credentials):return {**credentials,**changed}
            with patch.object(self.store,'account',side_effect=authed),patch.object(self.runner,'refresh',side_effect=refresh):
                j=await self.run_redeem(a)
            self.assertEqual(s.connections,0);self.assertEqual(s.writes(),[])
            self.assertEqual(self.item(j,a)['state'],'failed')


if __name__=='__main__':unittest.main()
