"""Persistent Dream farming coordinator; all game operations use account jobs."""
import asyncio,json,time,uuid
from storage import protect,verified_identity

PREFIX='dreamFarm:'
ACTIVE={'queued','running','paused'}
TERMINAL={'complete','materials_exhausted','needs_growth','held','stopped'}
STEPS=('redeem_codes','daily','bootstrap_cycle','dream_research','bootstrap_cycle',
       'dream_support','dream_native_mainline','dream_legacy_gifts','cultivation_draw')
DRAW_OPTIONS={'drawCount':100000,'keepOnlyRare':True,'stopOnRare':True,
              'autoPrepareFurnace':True,'maxDiamondSpeedup':70000,
              'allowExchangeExp':True,'maxExchangeDust':2400000}

def public_flow(value):
    if not isinstance(value,dict):return None
    return {k:v for k,v in value.items() if k!='identity'}

def ensure_tables(store):
    store.execute('CREATE TABLE IF NOT EXISTS dream_farm_secrets(account_id TEXT PRIMARY KEY, secret BLOB NOT NULL)')

def save_login(store,aid,username,password,region_id):
    ensure_tables(store)
    if not all(isinstance(x,str) and 1<=len(x)<=128 for x in (username,password)):
        raise ValueError('请填写普通登录账号和密码')
    value={'username':username,'password':password,'regionId':int(region_id)}
    store.execute('INSERT INTO dream_farm_secrets VALUES(?,?) ON CONFLICT(account_id) DO UPDATE SET secret=excluded.secret',
                  (aid,protect(json.dumps(value).encode())))

def load_login(store,aid):
    ensure_tables(store)
    row=store.db.execute('SELECT secret FROM dream_farm_secrets WHERE account_id=?',(aid,)).fetchone()
    if not row:raise ValueError('本号需要重新登录一次，以保存服务器推关登录信息')
    return json.loads(protect(row[0],decrypt=True))

def configure(runner,ids,action):
    if action not in ('start','pause','resume','stop'):raise ValueError('请选择启动、暂停、继续或停止')
    if not isinstance(ids,list) or not 1<=len(ids)<=200 or len(set(ids))!=len(ids):raise ValueError('请选择1到200个不同账号')
    records=[]
    for aid in ids:
        account=runner.store.account(aid)
        if account['game']!='梦想':raise ValueError('全流程当前支持梦想账号')
        identity=json.loads(json.dumps(verified_identity(account['game'],account['credentials'],account['summary'])))
        record=runner.store.setting(PREFIX+aid)
        if record and record.get('identity')!=identity:raise ValueError('账号角色发生变化，请重新接入')
        if action in ('start','resume'):
            load_login(runner.store,aid)
            if record and record.get('state')=='held' and record.get('jobId'):
                result=_result(runner.store,STEPS[record['step']],aid)
                if result.get('stopReason')=='internal_error':record['jobId']=None
            record=record or {'accountId':aid,'identity':identity,'step':0,'nativeAttempts':0,'jobId':None,'createdAt':int(time.time())}
            if record.get('state') in ('complete','materials_exhausted'):
                records.append((aid,record));continue
            record.update(enabled=True,state='waiting',note='服务器自动接续中',nextCheckAt=0)
        elif record:
            record.update(enabled=False,state='paused' if action=='pause' else 'stopped',note='已暂停' if action=='pause' else '已停止')
        if record:records.append((aid,record))
    for aid,record in records:
        record['revision']=uuid.uuid4().hex;runner.store.set_setting(PREFIX+aid,record)
        jid=record.get('jobId')
        rows=runner.store.rows('SELECT state FROM jobs WHERE id=?',(jid,)) if jid else []
        if rows and rows[0]['state'] in ACTIVE:
            runner.control(jid,'run' if action in ('start','resume') else 'pause' if action=='pause' else 'stop')
    return {aid:public_flow(record) for aid,record in records}

def publish(runner,aid,**changes):
    value=runner.store.setting(PREFIX+aid)
    if value is None:return
    value.update(changes,updatedAt=int(time.time()));runner.store.set_setting(PREFIX+aid,value)

def _result(store,action,aid):
    key={'bootstrap_cycle':'bootstrap','dream_research':'dreamFlowAction','dream_support':'dreamFlowAction',
         'dream_legacy_gifts':'dreamFlowAction','dream_native_mainline':'dreamNative','cultivation_draw':'cultivation'}.get(action)
    return store.setting(key+':'+aid,{}) if key else {}

async def reconcile_inventory(runner,aid):
    """Only acknowledge a held inventory operation when its saved plan proves it."""
    from pathlib import Path
    from bootstrap_inventory_cycle import inventory_plan
    from dream_session import DreamClient,role_params
    from session_hub import account_session
    import inspect
    key='bootstrapAttempt:'+aid;attempt=runner.store.setting(key,{})
    if attempt.get('status') not in ('uncertain','interrupted','in_flight'):return True
    folder=Path(runner.store.db.execute('PRAGMA database_list').fetchone()[2]).parent
    path=folder/'cycle-evidence'/(aid+'.dpapi')
    if not path.exists():return False
    evidence=json.loads(protect(path.read_bytes(),decrypt=True))
    if evidence.get('jobId')!=attempt.get('jobId') or evidence.get('command')!=attempt.get('command'):return False
    tables=json.loads(Path(__file__).with_name('bootstrap_inventory_config22703.json').read_text(encoding='utf8'))
    plan=await inventory_plan(evidence['before'],tables)
    if not plan or plan.command!=attempt['command'] or plan.params!=evidence['params']:return False
    from workload import recovery_limit
    async with recovery_limit(runner),runner.locks.setdefault(aid,asyncio.Lock()):
        if runner.store.busy(aid):return False
        account=runner.store.account(aid);creds=account_session(account['credentials'],account['summary'])
        async with DreamClient(creds) as client:role=(await client.request('role_getroleinfo',role_params(creds)))['role']
        if str(role['roleId'])!=str(attempt['roleId']) or role['serverId']!=attempt['serverId']:return False
        ok=plan.verify(role);ok=await ok if inspect.isawaitable(ok) else ok
        if plan.receipt_verify:
            if 'receipt' not in evidence:return False
            other=plan.receipt_verify(role,evidence['receipt']);other=await other if inspect.isawaitable(other) else other
            ok=ok and other
        if not ok:return False
        if runner.store.setting(key)!=attempt:return False
        runner.store.set_setting(key,{**attempt,'status':'confirmed','reconciledAt':int(time.time()),'source':'saved_plan_and_fresh_role'})
        return True

async def step_account(runner,aid):
    store=runner.store;record=store.setting(PREFIX+aid)
    if not record or not record.get('enabled') or record.get('nextCheckAt',0)>time.time():return
    try:
        account=store.account(aid)
        identity=json.loads(json.dumps(verified_identity(account['game'],account['credentials'],account['summary'])))
        if account['game']!='梦想' or record.get('identity')!=identity:
            publish(runner,aid,enabled=False,state='held',note='账号角色发生变化');return
        if store.busy(aid):return
        step=record.get('step',0);action=STEPS[step]
        jid=record.get('jobId')
        if jid:
            rows=store.rows('SELECT state FROM items WHERE job_id=? AND account_id=?',(jid,aid))
            result=_result(store,action,aid)
            state=rows[0]['state'] if rows else 'interrupted'
            if state in ACTIVE:return
            if result.get('stopReason') in ('controls_changed','restarted','stopped'):
                publish(runner,aid,jobId=None,state='waiting',nextCheckAt=0,note='从当前阶段继续');return
            if action=='cultivation_draw':
                if result.get('stopReason')=='insufficient_dust' and result.get('bestQuality',0)>=7:
                    publish(runner,aid,enabled=False,state='complete',note='残卷已用尽，珍功法已保留',bestQuality=7);return
                if state=='done' and result.get('bestQuality',0)>=7:
                    if record.get('drawUntilExhausted'):
                        publish(runner,aid,jobId=None,state='waiting',nextCheckAt=0,note='珍功法已保留，继续使用剩余残卷');return
                    publish(runner,aid,enabled=False,state='complete',note='已保留珍功法',bestQuality=7);return
                if result.get('stopReason')=='insufficient_dust':
                    publish(runner,aid,enabled=False,state='materials_exhausted',note='残卷已用尽，本号未出珍');return
            if action=='dream_native_mainline' and (result.get('currentLevelId') or 0)<8001:
                attempts=record.get('nativeAttempts',0)+int(state not in ('interrupted','stopped','waiting'))
                if attempts>=2:
                    publish(runner,aid,enabled=False,state='needs_growth',nativeAttempts=attempts,note='两轮原生战斗未过8000关，需要补强');return
                publish(runner,aid,jobId=None,nativeAttempts=attempts,nextCheckAt=time.time()+30,state='waiting',note=result.get('note','等待服务器推关'));return
            if state in ('uncertain','failed','rejected','interrupted','stopped'):
                if result.get('stopReason')=='internal_error':
                    publish(runner,aid,enabled=False,state='held',note='程序异常：'+str(result.get('errorType','unknown'))+'，等待修复');return
                recovered=action=='bootstrap_cycle' and await reconcile_inventory(runner,aid)
                if action=='cultivation_draw':
                    from legacy_draw_recovery import recover_pending_draw
                    recovered=await recover_pending_draw(runner,aid)
                current=store.setting(PREFIX+aid)
                if not current.get('enabled') or current.get('revision')!=record.get('revision'):return
                if recovered or state=='interrupted':
                    retries=record.get('retryCount',0)+1
                    publish(runner,aid,jobId=None,retryCount=retries,nextCheckAt=time.time()+min(600,30*2**min(retries-1,5)),state='waiting',note='已恢复当前状态，等待接续');return
                publish(runner,aid,enabled=False,state='held',note=result.get('note') or '本号结果需核实，其余账号继续');return
            if action=='bootstrap_cycle' and result.get('lordLevel',0)<6000:
                publish(runner,aid,enabled=False,state='needs_growth',note='主公尚未达到6000级，需要补充资源');return
            if state not in ('done','partial'):
                publish(runner,aid,jobId=None,state='waiting',nextCheckAt=time.time()+60,note='等待本号接续');return
            step+=1
            if step>=len(STEPS):
                publish(runner,aid,enabled=False,state='held',note='本轮抽取已结束，请查看功法结果');return
            publish(runner,aid,step=step,jobId=None,retryCount=0)
            action=STEPS[step]
        if action=='dream_native_mainline':
            from dream_native_runner import native_available
            if not native_available(store):
                publish(runner,aid,state='waiting_native',nextCheckAt=time.time()+30,note='等待服务器原生推关设备');return
        options={**DRAW_OPTIONS,'stopOnRare':not record.get('drawUntilExhausted',False)} if action=='cultivation_draw' else {}
        # create() inserts the job and items synchronously before its task can run.
        with store.db:
            job=runner.create(action,[aid],options,enqueue=True,background=True)
            publish(runner,aid,step=step,jobId=job,state='running',note='已接续：'+action,nextCheckAt=0)
    except asyncio.CancelledError:raise
    except Exception as exc:
        publish(runner,aid,state='waiting',nextCheckAt=time.time()+60,note='连接暂未就绪，稍后自动接续',errorType=type(exc).__name__)

def tick(runner):
    if not hasattr(runner,'farm_tasks'):runner.farm_tasks={}
    records=[json.loads(row['value']) for row in runner.store.rows('SELECT key,value FROM settings WHERE key LIKE ?', (PREFIX+'%',))]
    for record in sorted(records,key=lambda r:(-r.get('step',0),r.get('createdAt',0),r['accountId'])):
        aid=record['accountId']
        if not record.get('enabled') or aid in runner.farm_tasks:continue
        task=asyncio.create_task(step_account(runner,aid));runner.farm_tasks[aid]=task
        task.add_done_callback(lambda _,key=aid:runner.farm_tasks.pop(key,None))
