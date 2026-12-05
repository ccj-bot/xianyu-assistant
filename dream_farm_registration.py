"""Persistent requested account slots, registration backoff and automatic onboarding."""
import asyncio,base64,json,secrets,time,uuid
from pathlib import Path
from storage import protect,validate_account_metadata
from dream_farm import save_login,configure
from dream_session import DreamClient,role_params
from game_client import role_summary
from game_client import GameError
from account_onboarding import parse_existing_roles
from dream_farm_reuse import prepare_reuse,next_slot,can_advance_during_cooldown

PREFIX='dreamFarmBatch:'

def public_batch(value):
    return {k:v for k,v in value.items() if k not in ('private',)}

def create_batch(runner,data):
    required={'count','regionId','group','requestId'}
    if not isinstance(data,dict) or not required<=set(data) or set(data)-required-{'drawUntilExhausted'}:raise ValueError('请填写新增数量、梦想区服和分组')
    if type(data.get('drawUntilExhausted',False)) is not bool:raise ValueError('连续抽取选项无效')
    count=data['count'];region=data['regionId'];rid=data['requestId']
    if type(count) is not int or not 1<=count<=50 or type(region) is not int or region<=0:raise ValueError('每批可新增1到50个账号，请选择区服')
    if not isinstance(rid,str) or len(rid)!=32 or any(c not in '0123456789abcdef' for c in rid):raise ValueError('批次编号无效')
    _,group=validate_account_metadata('功法号',data['group'])
    previous=runner.store.setting(PREFIX+rid)
    if previous:return public_batch(previous)
    slots=[];stamp=time.strftime('%m%d%H%M')
    regions=runner.store.setting('dreamFarmRegions',[])
    region_name=next((r['serverName'] for r in regions if r['regionId']==region),'梦想区服'+str(region))
    for i in range(count):
        slots.append({'slot':i+1,'username':'mxf'+stamp+secrets.token_hex(4),'password':secrets.token_hex(12),'phase':'prepared','label':region_name+'·功法'+stamp+'-'+str(i+1).zfill(2)})
    value={'id':rid,'count':count,'regionId':region,'group':group,'createdAt':int(time.time()),'enabled':True,'state':'registering','registered':0,'nextAttemptAt':0,'backoff':1800,'slots':[],'drawUntilExhausted':data.get('drawUntilExhausted',False)}
    runner.store.execute('CREATE TABLE IF NOT EXISTS dream_farm_batch_secrets(id TEXT PRIMARY KEY,secret BLOB NOT NULL)')
    runner.store.execute('INSERT INTO dream_farm_batch_secrets VALUES(?,?)',(rid,protect(json.dumps(slots).encode())))
    runner.store.set_setting(PREFIX+rid,value)
    return public_batch(value)

def read_digits(raw):
    import cv2,numpy as np
    im=cv2.imdecode(np.frombuffer(raw,dtype=np.uint8),cv2.IMREAD_COLOR)
    if im is None or im.shape[1]!=180:return None
    mask=(np.max(im,axis=2)<170).astype(np.uint8)*255
    mask=cv2.morphologyEx(mask,cv2.MORPH_OPEN,np.ones((3,3),np.uint8))
    samples=json.loads(Path(__file__).with_name('dream_captcha_templates.json').read_text())
    samples=[(s['digit'],np.frombuffer(base64.b64decode(s['data']),dtype=np.uint8).reshape(35,25)/255) for s in samples]
    code=''
    for start,end in ((0,45),(45,85),(85,125),(125,180)):
        g=mask[:,start:end];n,labels,stats,_=cv2.connectedComponentsWithStats(g);keep=np.zeros_like(g)
        for label in range(1,n):
            if stats[label,cv2.CC_STAT_AREA]>=6:keep[labels==label]=255
        ys,xs=np.where(keep>0)
        if len(xs)<10:return None
        crop=keep[ys.min():ys.max()+1,xs.min():xs.max()+1];glyph=cv2.resize(crop,(25,35),interpolation=cv2.INTER_AREA)/255
        ranks=sorted((min(float(np.mean(np.abs(glyph-x))) for d,x in samples if d==digit),digit) for digit in set(d for d,_ in samples))
        if ranks[0][0]>=.24 or ranks[1][0]-ranks[0][0]<=.035:return None
        code+=ranks[0][1]
    return code

async def advance(runner,rid):
    store=runner.store;batch=store.setting(PREFIX+rid)
    if not batch or not batch.get('enabled') or batch.get('nextAttemptAt',0)>time.time():return
    row=store.db.execute('SELECT secret FROM dream_farm_batch_secrets WHERE id=?',(rid,)).fetchone()
    slots=json.loads(protect(row[0],decrypt=True))
    def save():
        batch['slots']=[{k:v for k,v in s.items() if k in ('slot','label','phase','accountId','roleId','reuseSourceId')} for s in slots]
        batch['registered']=sum(bool(s.get('accountId')) for s in slots);batch['updatedAt']=int(time.time())
        store.execute('UPDATE dream_farm_batch_secrets SET secret=? WHERE id=?',(protect(json.dumps(slots).encode()),rid))
        store.set_setting(PREFIX+rid,batch)
    try:
        slot=next_slot(slots)
        if slot and slot['phase'] not in ('registered','onboarded') and prepare_reuse(store,batch,slots):
            save();slot=next_slot(slots)
        if slot is None:batch.update(state='queued',enabled=False,note='全部新号已接入全流程');save();return
        if slot['phase'] in ('prepared','register_submitted') and store.setting('dreamFarmRegistrationCooldown',0)>time.time():return
        adapter=runner.hub.dream_login
        if slot['phase']=='register_submitted':
            # A missing registration response never creates a replacement identity.
            # A successful normal login proves that this chosen identity exists.
            try:
                async with adapter._session() as session:
                    await adapter._begin_login(session,slot['username'],slot['password'],batch['regionId'])
            except GameError as exc:
                if exc.kind!='login_rejected':raise
                # Reuse the exact identity: an already-created username cannot
                # create another account, while rejected signup can be retried.
                slot['phase']='prepared';save()
            else:slot['phase']='registered';save()
        if slot['phase']=='prepared':
            async with adapter._session() as session:
                captcha=await adapter._request(session,'GET',adapter.auth_base+'/player-auth/api/captcha')
                raw=base64.b64decode(captcha['imageData'].split(',',1)[1]);code=await asyncio.to_thread(read_digits,raw)
                if code is None:
                    batch.update(nextAttemptAt=time.time()+60,note='验证码暂不清晰，稍后自动重试');save();return
                slot['phase']='register_submitted';save()
                async with session.post(adapter.auth_base+'/player-auth/api/register',json={'username':slot['username'],'password':slot['password'],'agentCode':'8888','captchaId':captcha['captchaId'],'captchaValue':code},allow_redirects=False) as response:
                    raw=await response.content.read(20001)
                    if len(raw)>20000:raise GameError('protocol')
                    try:reply=json.loads(raw)
                    except (ValueError,UnicodeError):raise GameError('protocol') from None
            if not isinstance(reply,dict) or type(reply.get('success')) is not bool:
                batch.update(nextAttemptAt=time.time()+120,note='注册回执未确认，稍后用同一身份登录核对');save();return
            if reply['success'] is False:
                slot['phase']='prepared';message=str(reply.get('message',''))
                batch['lastRegistrationMessage']=message[:160]
                limited='过多' in message or '频繁' in message
                delay=batch['backoff'] if limited else 120
                batch.update(nextAttemptAt=time.time()+delay,note='注册限流，稍后接续' if limited else '注册未成功，稍后重试')
                if limited:batch['backoff']=min(delay*2,21600)
                if limited:store.set_setting('dreamFarmRegistrationCooldown',time.time()+delay)
                save();return
            slot['phase']='registered';batch['backoff']=1800;save()
        if slot['phase']=='registered':
            async with adapter._session() as session:
                creds=await adapter._begin_login(session,slot['username'],slot['password'],batch['regionId'])
                if creds['serverId']!=batch['regionId']:raise ValueError('server_changed')
                if slot.get('reuseSourceId'):
                    roles=parse_existing_roles(await adapter._roles(session,creds))
                    existing=next((r for r in roles if r['serverId']==batch['regionId']),None)
                    if existing:
                        if not slot.get('roleCreateSubmitted') and str(slot.get('adoptRoleId'))!=str(existing['roleId']):
                            batch.update(enabled=False,state='held',note='目标区已有未分配角色，需核对后接续');save();return
                        creds['expectedRoleId']=existing['roleId']
                    slot['roleCreateSubmitted']=True;save()
                creds=await adapter._refresh(session,creds,{creds['baseUrl']})
            async with DreamClient(creds) as client:body=await client.request('role_getroleinfo',role_params(creds))
            summary=role_summary(body,creds)
            if summary['serverId']!=batch['regionId']:raise ValueError('server_changed')
            creds['expectedRoleId']=int(summary['roleId'])
            if slot.get('reuseSourceId'):
                for account in store.accounts():
                    if account['game']=='梦想' and str(account['summary'].get('serverId'))==str(batch['regionId']) and str(account['summary'].get('roleId'))==str(summary['roleId']):
                        batch.update(enabled=False,state='held',note='目标角色已接入，未重复计入新增名额');save();return
            aid=store.save_verified_account(slot['label'],'梦想',batch['group'],creds,summary)
            save_login(store,aid,slot['username'],slot['password'],batch['regionId'])
            slot.update(phase='onboarded',accountId=aid,roleId=summary['roleId']);save()
        if slot['phase']=='onboarded':
            configure(runner,[slot['accountId']],'start')
            flow=store.setting('dreamFarm:'+slot['accountId'])
            flow.update(batchId=rid,requestedRegionId=batch['regionId'],drawUntilExhausted=bool(batch.get('drawUntilExhausted',False)))
            if slot.get('reuseSourceId'):flow['reuseSourceId']=slot['reuseSourceId']
            store.set_setting('dreamFarm:'+slot['accountId'],flow)
            slot['phase']='managed';batch['nextAttemptAt']=time.time()+15
            batch['note']='已接入独立区服角色，继续处理下一名额' if slot.get('reuseSourceId') else '已接入全流程'
            save()
    except asyncio.CancelledError:raise
    except Exception as exc:
        batch.update(nextAttemptAt=time.time()+120,note='连接未完成，保留进度自动接续',errorType=type(exc).__name__,errorKind=getattr(exc,'kind',None));save()

def tick(runner):
    if not hasattr(runner,'farm_registration_tasks'):runner.farm_registration_tasks={}
    # Registration has one shared lane to respect the game's rate limit.
    if runner.farm_registration_tasks:return
    cooling=runner.store.setting('dreamFarmRegistrationCooldown',0)>time.time()
    rows=[json.loads(row['value']) for row in runner.store.rows('SELECT value FROM settings WHERE key LIKE ?',(PREFIX+'%',))]
    for record in sorted(rows,key=lambda r:(r.get('lastAttemptAt',0),r.get('createdAt',0),r['id'])):
        rid=record['id']
        if not record.get('enabled') or record.get('nextAttemptAt',0)>time.time():continue
        if cooling and not can_advance_during_cooldown(record):continue
        record['lastAttemptAt']=time.time();runner.store.set_setting(PREFIX+rid,record)
        task=asyncio.create_task(advance(runner,rid));runner.farm_registration_tasks[rid]=task
        task.add_done_callback(lambda _,key=rid:runner.farm_registration_tasks.pop(key,None));break
