"""Native growth outcomes, bounded consumption, queue ownership and lost replies."""
import asyncio
from copy import deepcopy
from pathlib import Path
import sys,tempfile,unittest
from types import SimpleNamespace
from unittest.mock import patch
from unittest.mock import AsyncMock
import aiohttp
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from game_client import GameClient,GameError
from growth_client import growth_client,validate,COMMANDS
from growth_state import growth_options,inspect_growth,action_plan,target_node
from growth_task import run_growth,mark_growth_interrupted
from jobs import Runner
from storage import Store
from provider_scope import project_state
from task_catalog import lookup_task

def fixture():
    return {'role':{'roleId':42,'serverId':1,'gold':100000,'diamond':5000,
        'items':{'1022':{'quantity':20000},'1023':{'quantity':20000},'15001':{'quantity':20000},'15002':{'quantity':20000},'101':{'quantity':2000},'11011':{'quantity':5}},
        'heroes':{'101':{'heroId':101,'star':1,'level':6000,'artifactId':11011,'pearlId':1,
            'equipment':{'1':{'curQuenchId':0,'quenchTimes':12,'seed':-8077473322240410233,
                'quenches':{'1':{'attrId':5,'attrNum':99,'allAttrNum':0,'colorId':6,'isLocked':True},
                            '2':{'attrId':8,'attrNum':10,'allAttrNum':0,'colorId':2,'isLocked':False}},
                'quenches2':{},'quenchTimes2':0,'level':4000}}}},
        'petData':{'pets':{'0':{'uId':'pet-actual-uid','petId':604,'level':63,'exp':0,'starId':0,'quenchId':0,'seed':0,
            'quenches':{'0':{'color':2,'locked':False,'hp':100,'attrs':[{'attrId':301,'attrNum':500,'newAttrNum':500}]}}}}},
        'lordWeapon':{'1':{'weaponId':1,'level':3,'passiveSkill':{'1':{'skillId':1,'level':2}}}},
        'pearlMap':{'1':{'pearlId':1,'artifactId':11011,'locked':False,'seed':0,'logTimes':2,
            'slotMap':{'1':{'colorId':1,'attrId':5,'attrNum':3}},'tmpSlot':{'colorId':0,'attrId':0,'attrNum':0}}}}}

class MemoryStore:
    def __init__(self):self.values={};self.logs=[]
    def setting(self,k,default=None):return deepcopy(self.values.get(k,default))
    def set_setting(self,k,v):self.values[k]=deepcopy(v)
    def log(self,*args):self.logs.append(args)

class NativeScenario:
    def __init__(self,runner,*,provider='cs'):
        self.runner=runner;self.body=fixture();self.credentials={'sessionProvider':provider,'serverId':1,'roleParams':{}}
        self.calls=[];self.unknown=False;self.reject=False;self.bad_identity=False;self.no_progress=False;self.corrupt_lock=False
    async def request(self,command,params):
        self.calls.append((command,deepcopy(params)))
        if command=='role_getroleinfo':
            result=deepcopy(self.body)
            if self.bad_identity:result['role']['roleId']=99
            return result
        assert self.runner.store.setting('growthAttempt:a')['status']=='in_flight'
        assert command in COMMANDS
        validate(command,params,self.credentials)
        if self.reject:raise GameError('rejected')
        r=self.body['role'];h=r['heroes']['101'];pet=next(iter(r['petData']['pets'].values()));p=r['pearlMap']['1']
        if not self.no_progress:
            if command=='hero_heroupgradestar':h['star']+=1;r['items']['101']['quantity']-=8
            elif command=='equipment_quench':
                e=h['equipment']['1'];face='quenches2' if e['curQuenchId'] else 'quenches';counter='quenchTimes2' if e['curQuenchId'] else 'quenchTimes'
                e[counter]+=1
                for k,row in e[face].items():
                    if row and row['isLocked'] and not self.corrupt_lock:continue
                    e[face][k]={'attrId':8,'attrNum':99,'allAttrNum':0,'colorId':6,'isLocked':False}
                r['items']['1022']['quantity']-=100
            elif command=='equipment_confirm':h['equipment']['1']['seed']+=1
            elif command=='equipment_updatequenchlock':
                e=h['equipment']['1'];e['quenches2' if e['curQuenchId'] else 'quenches'][str(params['slot'])]['isLocked']=params['isLocked']
            elif command=='pet_quench':
                pet['seed']+=1
                for k,q in pet['quenches'].items():
                    if not q['locked']:pet['quenches'][k]={'color':6,'locked':False,'hp':200,'attrs':[{'attrId':301,'attrNum':5500,'newAttrNum':5500}]}
                r['items']['15002']['quantity']-=15
            elif command=='pet_quenchconfirm':pet['seed']+=1
            elif command=='pet_lockquench':pet['quenches'][str(params['slot'])]['locked']=params['isLocked']
            elif command=='pet_useexpitem':pet['exp']+=100;r['items']['15001']['quantity']-=100
            elif command=='pet_upgradestar':pet['starId']+=1
            elif command=='pet_load':r['petData']['pets']={'-1':pet}
            elif command=='lordweapon_upgradeactiveskilllevel':r['lordWeapon']['1']['level']+=1
            elif command=='lordweapon_upgradepassiveskilllevel':r['lordWeapon']['1']['passiveSkill']['1']['level']+=1
            elif command=='artifact_upgradestar':
                if params['heroId']>0:h['artifactId']+=1;r['pearlMap']['1']['artifactId']+=1
                else:r['items']['11011']['quantity']-=1;r['items']['11012']={'quantity':1}
            elif command=='artifact_unload':h['artifactId']=-1;h['pearlId']=0
            elif command=='artifact_load':h['artifactId']=params['itemId'] if params['itemId']>0 else 11011
            elif command=='pearl_quench':p['logTimes']+=1;p['tmpSlot']={'colorId':6,'attrId':6,'attrNum':90}
            elif command=='pearl_confirm':p['seed']+=1
            elif command=='pearl_replace':p['slotMap']['1']=p['tmpSlot'];p['tmpSlot']={'colorId':0,'attrId':0,'attrNum':0}
            else:raise AssertionError(command)
        if self.unknown:self.unknown=False;raise GameError('uncertain')
        return {'role':deepcopy(r)}

class GrowthTaskTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.records=[];self.checkpoints=0;self.stop_at=None
        async def checkpoint(*args):
            self.checkpoints+=1
            if self.stop_at and self.checkpoints>=self.stop_at:
                from task_control import WorkflowStopRequested
                raise WorkflowStopRequested()
        self.runner=SimpleNamespace(store=MemoryStore(),control_versions={},hub=SimpleNamespace(provider=lambda c:c['sessionProvider']),
            checkpoint=checkpoint,item=lambda *args:self.records.append(args))
        self.client=NativeScenario(self.runner)
    async def run_action(self,module='heroes',operation='star',target='101',execute=True,**extra):
        options={'module':module,'operation':operation,'target':target,**extra} if execute else {}
        return await run_growth(self.runner,'j','a',self.client,self.client.credentials,{},
            {'roleId':'42','serverId':1},options,body=deepcopy(self.client.body),execute=execute)
    def writes(self):return [(c,p) for c,p in self.client.calls if c!='role_getroleinfo']
    async def test_read_seven_modules_without_writes_or_extra_role_read(self):
        result=await self.run_action(execute=False)
        self.assertEqual(result['state'],'done');self.assertEqual(self.client.calls,[])
        self.assertEqual(len(self.runner.store.setting('growthState:a')['modules']),7)
    async def test_all_three_provider_reads(self):
        for provider in ('cs','wushuang','dianfeng'):
            self.client.credentials['sessionProvider']=provider
            self.assertEqual((await self.run_action(execute=False))['state'],'done')
    async def test_manual_steps_spending_and_refresh_preserves_last_result(self):
        r=await self.run_action(maxSteps=3)
        self.assertEqual((r['state'],r['steps'],r['spent']),('done',3,{'101':'24'}))
        await self.run_action(execute=False)
        self.assertEqual(self.runner.store.setting('growth:a')['spent'],{'101':'24'})
    async def test_equipment_goal_preserves_locks_and_stops_before_limit(self):
        r=await self.run_action('equipment','roll','101:1',maxSteps=20,targetAttrs=[8],minColor=6,minValue=90,autoLock=True)
        self.assertEqual((r['state'],r['steps'],r['stopReason']),('done',1,'target_done'))
        self.assertEqual([c for c,_ in self.writes()],['equipment_quench','equipment_updatequenchlock'])
        e=self.client.body['role']['heroes']['101']['equipment']['1']
        self.assertEqual(e['quenches']['1']['attrId'],5);self.assertTrue(e['quenches']['2']['isLocked'])
        self.assertEqual(self.writes()[0][1]['seed'],-8077473322240410233)
    async def test_equipment_reverse_face_only(self):
        e=self.client.body['role']['heroes']['101']['equipment']['1'];e['curQuenchId']=1
        e['quenches2']={'1':{'attrId':8,'attrNum':1,'allAttrNum':0,'colorId':1,'isLocked':False}}
        original=deepcopy(e['quenches'])
        r=await self.run_action('equipment','roll','101:1')
        self.assertEqual(r['state'],'done');self.assertEqual(e['quenches'],original)
        self.assertEqual(e['quenchTimes2'],1);self.assertEqual(self.writes()[0][1]['quenchId'],1)
    async def test_high_attributes_require_explicit_overwrite(self):
        self.client.body['role']['heroes']['101']['equipment']['1']['quenches']['2']['colorId']=5
        r=await self.run_action('equipment','roll','101:1')
        self.assertEqual(r['stopReason'],'growth_high');self.assertEqual(self.writes(),[])
    async def test_confirmation_seed_then_one_roll(self):
        self.client.body['role']['heroes']['101']['equipment']['1']['quenches']['2']['colorId']=5
        r=await self.run_action('equipment','roll','101:1',overwriteHigh=True)
        self.assertEqual(r['state'],'done');self.assertEqual([c for c,_ in self.writes()],['equipment_confirm','equipment_quench'])
        self.assertEqual(self.writes()[-1][1]['seed'],-8077473322240410232)
    async def test_pet_refine_uses_slot_uid_and_native_attribute_units(self):
        r=await self.run_action('petRefine','roll','pet-actual-uid',maxSteps=5,targetAttrs=[301],minValue=5000,autoLock=True)
        self.assertEqual((r['state'],r['steps']),('done',1));self.assertEqual(self.writes()[0][1]['slotUId'],{'slot':0,'uId':'pet-actual-uid'})
        self.assertTrue(next(iter(self.client.body['role']['petData']['pets'].values()))['quenches']['0']['locked'])
    async def test_pet_feed_is_one_item_packet_and_star_and_equip_are_separate(self):
        for op in ('feed','star','equip'):
            r=await self.run_action('pets',op,'pet-actual-uid');self.assertEqual(r['state'],'done')
        self.assertFalse(next(p['isOneClick'] for c,p in self.writes() if c=='pet_useexpitem'))
        self.assertEqual(len(self.writes()),3)
    async def test_toy_active_and_selected_passive(self):
        for op,extra in [('active',{}),('passive',{'skillId':1})]:
            r=await self.run_action('toys',op,'1',maxSteps=2,**extra);self.assertEqual((r['state'],r['steps']),('done',2))
    async def test_fish_star_tracks_actual_new_id(self):
        r=await self.run_action('fish','star','101:11011',maxSteps=2)
        self.assertEqual((r['state'],r['steps'],r['target']),('done',2,'101:11013'))
    async def test_fish_unload(self):
        self.assertEqual((await self.run_action('fish','unequip','101:11011'))['state'],'done')
    async def test_fish_equip_from_inventory(self):
        self.assertEqual((await self.run_action('fish','equip','-1:11011',heroId=101))['state'],'done')
    async def test_fish_roll_stops_on_candidate_without_applying(self):
        r=await self.run_action('fishRefine','roll','101',maxSteps=100,targetAttrs=[6],minValue=80)
        self.assertEqual((r['state'],r['steps']),('done',1))
        self.assertEqual([c for c,_ in self.writes()],['pearl_quench'])
        self.assertEqual(self.client.body['role']['pearlMap']['1']['slotMap']['1']['attrId'],5)
        self.assertEqual((await self.run_action('fishRefine','apply','101'))['state'],'done')
        self.assertEqual(self.client.body['role']['pearlMap']['1']['slotMap']['1']['attrId'],6)
    async def test_fish_cannot_apply_missing_candidate(self):
        self.assertEqual((await self.run_action('fishRefine','apply','101'))['stopReason'],'growth_no_candidate')
        self.assertEqual(self.writes(),[])
    async def test_fish_high_candidate_is_not_overwritten_silently(self):
        self.client.body['role']['pearlMap']['1']['tmpSlot']={'colorId':6,'attrId':6,'attrNum':90}
        r=await self.run_action('fishRefine','roll','101')
        self.assertEqual(r['stopReason'],'growth_high');self.assertEqual(self.writes(),[])
    async def test_fish_skill_candidate_never_applied_or_overwritten(self):
        self.client.body['role']['pearlMap']['1']['tmpSlot']={'colorId':7,'attrId':777,'attrNum':1}
        for op in ('apply','roll'):
            r=await self.run_action('fishRefine',op,'101',overwriteHigh=True)
            self.assertEqual(r['stopReason'],'growth_skill_candidate')
        self.assertEqual(self.writes(),[])
    async def test_rejection_stops_batch_after_one_request(self):
        self.client.reject=True;r=await self.run_action(maxSteps=100)
        self.assertEqual((r['state'],r['steps']),('rejected',0));self.assertEqual(len(self.writes()),1)
    async def test_lost_reply_held_then_exact_refresh_reconciles_without_replay(self):
        self.client.unknown=True;r=await self.run_action(maxSteps=10)
        self.assertEqual(r['state'],'uncertain');self.assertEqual(len(self.writes()),1)
        self.assertEqual((await self.run_action())['state'],'uncertain');self.assertEqual(len(self.writes()),1)
        await self.run_action(execute=False)
        self.assertEqual(self.runner.store.setting('growthAttempt:a')['status'],'observed_after_refresh')
        self.assertEqual(self.runner.store.setting('growth:a')['state'],'partial');self.assertEqual(len(self.writes()),1)
    async def test_wrong_role_after_dispatch_does_not_continue(self):
        self.client.bad_identity=True;r=await self.run_action(maxSteps=10)
        self.assertEqual(r['state'],'uncertain');self.assertEqual(len(self.writes()),1)
    async def test_unchanged_successful_reply_is_not_a_confirmed_upgrade(self):
        self.client.no_progress=True;r=await self.run_action(maxSteps=10)
        self.assertEqual((r['state'],r['steps']),('uncertain',0));self.assertEqual(len(self.writes()),1)
    async def test_changed_locked_attribute_stops_refining(self):
        self.client.corrupt_lock=True;r=await self.run_action('equipment','roll','101:1',maxSteps=10)
        self.assertEqual(r['state'],'uncertain');self.assertEqual(len(self.writes()),1)
    async def test_restart_marks_inflight_without_sending(self):
        self.runner.store.set_setting('growthAttempt:a',{'status':'in_flight'})
        self.runner.store.set_setting('growth:a',{'state':'running'})
        mark_growth_interrupted(self.runner.store,'a')
        self.assertEqual(self.runner.store.setting('growth:a')['state'],'uncertain');self.assertEqual(self.writes(),[])
    async def test_user_stop_checks_between_packets(self):
        self.stop_at=5
        from task_control import WorkflowStopRequested
        with self.assertRaises(WorkflowStopRequested):await self.run_action(maxSteps=100)
        self.assertLessEqual(len(self.writes()),1)
    async def test_initial_wrong_role_blocks_dispatch(self):
        self.client.body['role']['roleId']=99
        self.assertEqual((await self.run_action())['stopReason'],'role_shape');self.assertEqual(self.writes(),[])
    async def test_unknown_pet_roll_read_does_not_claim_confirmation_user_review_never_replays(self):
        self.client.unknown=True
        self.assertEqual((await self.run_action('petRefine','roll','pet-actual-uid'))['state'],'uncertain')
        await self.run_action(execute=False)
        self.assertEqual(self.runner.store.setting('growthAttempt:a')['status'],'uncertain')
        await run_growth(self.runner,'read','a',self.client,self.client.credentials,{},
            {'roleId':'42','serverId':1},{'reviewed':True},body=deepcopy(self.client.body),execute=False)
        self.assertEqual(self.runner.store.setting('growthAttempt:a')['status'],'user_reviewed')
        self.assertEqual(self.runner.store.setting('growth:a')['state'],'stopped')
        self.assertEqual(len(self.writes()),1)

class GrowthContractTest(unittest.TestCase):
    def test_dream_excluded_and_no_shop_or_pearl_skill_surface(self):
        with self.assertRaises(GameError):growth_client({'sessionProvider':'dream'})
        for command in ('pet_buy','pet_merge','pearl_buyskill','pearl_replaceskill','equipment_buyquenchlockitem'):
            self.assertNotIn(command,COMMANDS)
        self.assertNotIn('dream',lookup_task('growth_run').providers)
    def test_options_reject_arbitrary_params_bool_and_foreign_target(self):
        for bad in ({'command':'pet_buy'},{'module':'toys','operation':'reset','target':'1'},
            {'module':'heroes','operation':'star','target':'101','maxSteps':True},
            {'module':'equipment','operation':'roll','target':'101:1','autoLock':True}):
            with self.assertRaises(ValueError):growth_options(bad,execute=True)
        with self.assertRaises(GameError):action_plan(fixture(),growth_options({'module':'pets','operation':'feed','target':'0'},execute=True))
    def test_projection_does_not_publish_seed_logs_or_credentials_and_big_stock_is_exact(self):
        f=fixture();f['role']['items']['1022']['quantity']=10**30;f['role']['roleToken']='SECRET'
        result=inspect_growth(f,'cs');serialized=str(result)
        self.assertNotIn('seed',serialized);self.assertNotIn('SECRET',serialized)
        self.assertEqual(result['inventory']['1022'],str(10**30))
    def test_provider_and_single_account_projection_includes_only_bound_growth(self):
        state={'accounts':[{'id':'a','game':'创世'},{'id':'b','game':'巅峰'}],'jobs':[],'events':[],
            'growthStates':{'a':{'modules':{}},'b':{'modules':{}}},'growthRuns':{'a':{},'b':{}}}
        s=project_state(state,'cs','a');self.assertEqual(set(s['growthStates']),{'a'});self.assertEqual(set(s['growthRuns']),{'a'})
    def test_native_params_preserve_signed_seed(self):
        opts=growth_options({'module':'equipment','operation':'roll','target':'101:1'},execute=True)
        command,params,_=action_plan(fixture(),opts);validate(command,params,{'sessionProvider':'cs'})
        self.assertEqual(params['seed'],-8077473322240410233)

class GrowthQueueTest(unittest.IsolatedAsyncioTestCase):
    async def test_expired_session_refreshes_once_before_any_write(self):
        from session_hub import SessionHub
        with tempfile.TemporaryDirectory() as folder:
            store=Store(folder);body=fixture();opens=0;refreshes=0;writes=0
            class Client:
                async def __aenter__(self):
                    nonlocal opens;opens+=1
                    if opens==1:raise GameError('authentication')
                    return self
                async def __aexit__(self,*args):pass
                async def request(self,c,p):
                    nonlocal writes
                    if c=='role_getroleinfo':return deepcopy(body)
                    writes+=1;body['role']['heroes']['101']['star']+=1
                    return deepcopy(body)
            async def refresh(credentials):
                nonlocal refreshes;refreshes+=1
                return {**credentials,'roleToken':'REFRESHED-OFFLINE-TOKEN'}
            creds={'url':'wss://growth.invalid/agent','roleToken':'EXPIRED-OFFLINE','sessionProvider':'cs','serverId':1,'version':'2.50.3-native','auth':{'provider':'cs'}}
            aid=store.save_verified_account('养成重连测试','创世','默认分组',creds,{'roleId':'42','serverId':1,'sessionProvider':'cs'})
            runner=Runner(store,client_factory=lambda c:Client(),refresh=refresh,session_hub=SessionHub())
            try:
                job=runner.create('growth_run',[aid],{'module':'heroes','operation':'star','target':'101'})
                await asyncio.wait_for(runner.tasks[job],3)
                self.assertEqual((refreshes,opens,writes),(1,2,1))
                self.assertEqual(store.rows('SELECT state FROM jobs'),[{'state':'done'}])
            finally:await runner.close();store.db.close()
    async def test_401_transport_becomes_authentication_without_url_in_exception(self):
        client=growth_client({'sessionProvider':'cs'})
        error=aiohttp.WSServerHandshakeError(None,(),status=401,message='no token echo')
        with patch.object(GameClient,'__aenter__',AsyncMock(side_effect=error)):
            with self.assertRaises(GameError) as caught:await client.__aenter__()
        self.assertEqual(caught.exception.kind,'authentication')
    async def test_same_account_queued_tasks_refresh_once_and_never_overlap(self):
        from session_hub import SessionHub
        with tempfile.TemporaryDirectory() as folder:
            store=Store(folder);hub=SessionHub();runner=None;current=0;maximum=0;opens=0
            body=fixture();entered=asyncio.Event();release=asyncio.Event()
            class Client:
                credentials={}
                async def __aenter__(self):
                    nonlocal opens;opens+=1;return self
                async def __aexit__(self,*args):pass
                async def request(self,command,params):
                    nonlocal current,maximum
                    if command=='role_getroleinfo':return deepcopy(body)
                    current+=1;maximum=max(maximum,current);entered.set();await release.wait()
                    body['role']['heroes']['101']['star']+=1;current-=1
                    return {'role':deepcopy(body['role'])}
            def factory(credentials):c=Client();c.credentials=credentials;return c
            creds={'url':'wss://growth.invalid/agent','roleToken':'OFFLINE','sessionProvider':'cs','serverId':1,'version':'2.50.3-native'}
            aid=store.save_verified_account('养成测试','创世','默认分组',creds,{'roleId':'42','serverId':1,'sessionProvider':'cs'})
            async def refresh(c):raise AssertionError('saved session should be tried first')
            runner=Runner(store,client_factory=factory,refresh=refresh,session_hub=hub)
            try:
                opts={'module':'heroes','operation':'star','target':'101'}
                first=runner.create('growth_run',[aid],opts);await asyncio.wait_for(entered.wait(),2)
                second=runner.create('growth_run',[aid],opts,enqueue=True)
                await asyncio.sleep(.05);self.assertEqual(body['role']['heroes']['101']['star'],1)
                release.set();await asyncio.wait_for(asyncio.gather(runner.tasks[first],runner.tasks[second]),5)
                self.assertEqual(maximum,1);self.assertEqual(opens,1)
                self.assertEqual(body['role']['heroes']['101']['star'],3)
                self.assertEqual(store.rows('SELECT state FROM jobs'),[{'state':'done'},{'state':'done'}])
            finally:await runner.close();store.db.close()

if __name__=='__main__':unittest.main()
