import asyncio,json,tempfile,unittest,uuid
from unittest.mock import Mock,patch,AsyncMock
from storage import Store,verified_identity
from dream_farm import configure,save_login,load_login,step_account,public_flow,STEPS,DRAW_OPTIONS
from dream_farm_registration import create_batch,public_batch
from task_catalog import lookup_task

class FarmTests(unittest.IsolatedAsyncioTestCase):
 def test_native_region_selection_matches_exact_region_not_default(self):
  from dream_native_runner import region_position
  xml='<hierarchy><node class="android.widget.CheckedTextView" text="3战区 · 梦想9区" bounds="[54,55][489,151]"/><node class="android.widget.CheckedTextView" text="1战区互通区 · 梦想1区" bounds="[54,831][489,906]"/></hierarchy>'
  self.assertEqual(region_position(xml,'梦想1区'),(271,868))
  self.assertIsNone(region_position(xml,'梦想10区'))
 async def asyncSetUp(self):
  self.temp=tempfile.TemporaryDirectory();self.store=Store(self.temp.name)
  creds={'url':'ws://fixture.invalid/agent','roleToken':'offline','sessionProvider':'dream','serverId':26501}
  self.aid=self.store.save_verified_account('test','梦想','default',creds,{'roleId':'42','serverId':26501,'sessionProvider':'dream'})
  self.runner=Mock();self.runner.store=self.store;self.runner.locks={};self.runner.control=Mock()
  def create(action,ids,options,**kwargs):
   jid=uuid.uuid4().hex;self.store.execute("INSERT INTO jobs(id,action,state,created_at) VALUES(?,?,'queued','test')",(jid,action))
   self.store.execute("INSERT INTO items(job_id,account_id,state) VALUES(?,?,'queued')",(jid,ids[0]));return jid
  self.runner.create=Mock(side_effect=create)
  save_login(self.store,self.aid,'offlineuser','offlinepass',26501)
 async def asyncTearDown(self):
  self.store.db.close();self.temp.cleanup()
 def record(self):return self.store.setting('dreamFarm:'+self.aid)
 def stage(self,index,*,state='done',result=None):
  configure(self.runner,[self.aid],'start');r=self.record();jid=uuid.uuid4().hex
  self.store.execute("INSERT INTO jobs(id,action,state,created_at) VALUES(?,?,?,'test')",(jid,STEPS[index],state))
  self.store.execute('INSERT INTO items(job_id,account_id,state) VALUES(?,?,?)',(jid,self.aid,state))
  r.update(step=index,jobId=jid);self.store.set_setting('dreamFarm:'+self.aid,r)
  key={'bootstrap_cycle':'bootstrap','dream_native_mainline':'dreamNative','cultivation_draw':'cultivation'}.get(STEPS[index],'dreamFlowAction')
  self.store.set_setting(key+':'+self.aid,result or {})
 async def test_start_twice_does_not_duplicate_active_step(self):
  configure(self.runner,[self.aid],'start');await step_account(self.runner,self.aid)
  configure(self.runner,[self.aid],'start');await step_account(self.runner,self.aid)
  self.assertEqual(self.runner.create.call_count,1);self.assertEqual(self.record()['step'],0)
 async def test_gifts_done_advance_to_rare_only_without_rebuy(self):
  self.stage(7);await step_account(self.runner,self.aid)
  self.assertEqual(self.runner.create.call_args.args,('cultivation_draw',[self.aid],DRAW_OPTIONS))
  self.assertEqual(self.record()['step'],8)
 async def test_requested_continuation_does_not_stop_at_existing_rare(self):
  self.stage(8,result={'bestQuality':7})
  r=self.record();r['drawUntilExhausted']=True;self.store.set_setting('dreamFarm:'+self.aid,r)
  await step_account(self.runner,self.aid)
  self.assertTrue(self.record()['enabled']);self.assertIsNone(self.record()['jobId'])
  await step_account(self.runner,self.aid)
  self.assertFalse(self.runner.create.call_args.args[2]['stopOnRare'])
  self.assertTrue(self.runner.create.call_args.args[2]['keepOnlyRare'])
 async def test_exhausted_account_with_rare_keeps_success(self):
  self.stage(8,state='partial',result={'bestQuality':7,'stopReason':'insufficient_dust'})
  await step_account(self.runner,self.aid)
  self.assertEqual(self.record()['state'],'complete');self.assertFalse(self.record()['enabled'])
 async def test_rare_and_exhaustion_are_distinct_terminal_outcomes(self):
  self.stage(8,result={'bestQuality':7});await step_account(self.runner,self.aid)
  self.assertEqual(self.record()['state'],'complete')
  self.store.set_setting('dreamFarm:'+self.aid,None)
  self.stage(8,state='partial',result={'stopReason':'insufficient_dust'});await step_account(self.runner,self.aid)
  self.assertEqual(self.record()['state'],'materials_exhausted');self.runner.create.assert_not_called()
 async def test_uncertain_receipt_cannot_advance_to_next_stage(self):
  self.stage(2,state='uncertain',result={'note':'pending'})
  with patch('dream_farm.reconcile_inventory',new=AsyncMock(return_value=False)):
   await step_account(self.runner,self.aid)
  self.assertEqual(self.record()['state'],'held');self.runner.create.assert_not_called()
 async def test_internal_bug_does_not_loop_even_when_old_receipt_is_confirmed(self):
  self.stage(2,state='failed',result={'stopReason':'internal_error','errorType':'KeyError'})
  with patch('dream_farm.reconcile_inventory',new=AsyncMock(return_value=True)) as reconcile:
   await step_account(self.runner,self.aid)
  self.assertEqual(self.record()['state'],'held');self.assertFalse(self.record()['enabled'])
  reconcile.assert_not_awaited();self.runner.create.assert_not_called()
  configure(self.runner,[self.aid],'resume')
  self.assertIsNone(self.record()['jobId']);self.assertTrue(self.record()['enabled'])
 async def test_tick_starts_advanced_stage_before_fresh_growth(self):
  from dream_farm import tick
  self.runner.farm_tasks={}
  self.store.set_setting('dreamFarm:early',{'accountId':'early','step':2,'enabled':True})
  self.store.set_setting('dreamFarm:later',{'accountId':'later','step':5,'enabled':True})
  with patch('dream_farm.step_account',new=AsyncMock()) as advance:
   tick(self.runner);await asyncio.gather(*list(self.runner.farm_tasks.values()))
  self.assertEqual([c.args[1] for c in advance.await_args_list],['later','early'])
 async def test_confirmed_lost_receipt_replans_same_stage(self):
  self.stage(2,state='uncertain')
  with patch('dream_farm.reconcile_inventory',new=AsyncMock(return_value=True)):
   await step_account(self.runner,self.aid)
  self.assertEqual(self.record()['step'],2);self.assertIsNone(self.record()['jobId'])
 async def test_native_unavailable_does_not_buy_gifts(self):
  self.stage(6,state='waiting',result={'state':'waiting','currentLevelId':8000})
  await step_account(self.runner,self.aid)
  self.assertEqual(self.record()['step'],6);self.assertEqual(self.record()['nativeAttempts'],0);self.runner.create.assert_not_called()
 async def test_native_failure_twice_needs_growth(self):
  self.stage(6,state='partial',result={'currentLevelId':8000})
  r=self.record();r['nativeAttempts']=1;self.store.set_setting('dreamFarm:'+self.aid,r)
  await step_account(self.runner,self.aid)
  self.assertEqual(self.record()['state'],'needs_growth');self.runner.create.assert_not_called()
 async def test_native_login_unavailable_without_level_retries_same_stage(self):
  self.stage(6,state='waiting',result={'currentLevelId':None,'note':'login unavailable'})
  await step_account(self.runner,self.aid)
  self.assertEqual(self.record()['step'],6);self.assertIsNone(self.record()['jobId'])
  self.assertEqual(self.record()['nativeAttempts'],0);self.runner.create.assert_not_called()
 async def test_paused_flow_does_not_restart_after_tick(self):
  configure(self.runner,[self.aid],'start');configure(self.runner,[self.aid],'pause');await step_account(self.runner,self.aid)
  self.runner.create.assert_not_called();self.assertFalse(self.record()['enabled'])
 async def test_secrets_are_encrypted_and_not_in_public_flow(self):
  configure(self.runner,[self.aid],'start')
  self.assertEqual(load_login(self.store,self.aid)['username'],'offlineuser')
  raw=self.store.db.execute('select secret from dream_farm_secrets').fetchone()[0]
  self.assertNotIn(b'offlinepass',raw);self.assertNotIn('identity',public_flow(self.record()))
 async def test_registration_request_id_is_idempotent(self):
  value={'count':20,'regionId':26501,'group':'test','requestId':'a'*32}
  first=create_batch(self.runner,value);second=create_batch(self.runner,value)
  self.assertEqual(first,second)
  rows=self.store.rows('select * from dream_farm_batch_secrets');self.assertEqual(len(rows),1)
  self.assertNotIn('password',json.dumps(public_batch(first)));self.assertEqual(first['count'],20)
 async def test_registration_rotation_chooses_least_recent_region_and_honors_global_cooldown(self):
  from dream_farm_registration import tick
  import time
  self.runner.farm_registration_tasks={}
  a=create_batch(self.runner,{'count':20,'regionId':26501,'group':'one','requestId':'1'*32,'drawUntilExhausted':True})
  b=create_batch(self.runner,{'count':20,'regionId':27001,'group':'two','requestId':'2'*32})
  self.store.set_setting('dreamFarmBatch:'+a['id'],{**a,'lastAttemptAt':time.time()})
  with patch('dream_farm_registration.advance',new=AsyncMock()) as advance:
   tick(self.runner);await asyncio.sleep(0);await asyncio.sleep(0)
   self.assertEqual(advance.call_args.args[1],b['id'])
   self.store.set_setting('dreamFarmRegistrationCooldown',time.time()+100)
   tick(self.runner);await asyncio.sleep(0);self.assertEqual(advance.call_count,1)
 def test_draw_and_native_have_independent_concurrency(self):
  self.assertEqual(lookup_task('cultivation_draw').concurrency_group,'cultivation')
  self.assertEqual(lookup_task('dream_native_mainline').concurrency_group,'native')
  self.assertEqual(lookup_task('bootstrap_cycle').concurrency_group,'normal')

if __name__=='__main__':unittest.main()
