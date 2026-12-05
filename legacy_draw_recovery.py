"""Reconcile a lost ten-draw response from actual new instances and balances."""
import asyncio,json,time
from workload import recovery_limit
from pathlib import Path
from storage import protect,verified_identity
from dream_session import role_params
from cultivation_client import DreamLegacyDrawClient
from legacy_draw_state import legacy_state,quality,require
from legacy_draw_config import verified_legacy_config
from game_client import role_summary

def verify_lost_draw(config,ledger,state,role):
    require(ledger.get('command')=='legacy_create','legacy_receipt')
    count=ledger['params']['num'];before=ledger['before'];progress=ledger['progress']
    require(type(count) is int and count in (1,10),'legacy_receipt')
    known=set(progress['initial_uids'])|set(progress['created_uids'])
    added=set(state['legacyStorage'])-known
    dust=role['items'].get('37007',{}).get('quantity',0)
    require(len(added)==count and state['createLevelId']==before['level']==10,'legacy_receipt')
    require(state['scheduleId']==progress['schedule_id'] and
            state['exp']==before['exp']+count*config['LegacyConstant']['createLegacyExp'],'legacy_receipt')
    require(dust==before['dust']-count*config['LegacyConstant']['createLegacyConsume']['value'] and
            role['diamond']==before['diamond'],'legacy_receipt')
    require(all(state['legacyStorage'][uid]['scheduleId']==progress['schedule_id'] for uid in added),'legacy_receipt')
    best=max(progress['best_quality'],*(quality(config,state['legacyStorage'][uid]) for uid in added))
    return {**progress,'target_draws':progress['target_draws']+count,
            'created_uids':sorted(set(progress['created_uids'])|added),'best_quality':best}

async def recover_pending_draw(runner,aid):
    async with recovery_limit(runner):
        async with runner.locks.setdefault(aid,asyncio.Lock()):
            if runner.store.busy(aid):return False
            return await _recover_pending_draw(runner,aid)

async def _recover_pending_draw(runner,aid):
    from dream_farm import load_login
    store=runner.store;attempt=store.setting('cultivationAttempt:'+aid,{})
    ledger=store.setting('legacyDrawLedger:'+aid,{})
    if (attempt.get('status') not in ('uncertain','interrupted','in_flight') or
            attempt.get('command')!='legacy_create' or attempt.get('jobId')!=ledger.get('jobId')):return False
    try:
        account=store.account(aid);summary=account['summary'];login=load_login(store,aid)
        creds=await runner.hub.dream_login.login(login['username'],login['password'],login['regionId'],
                    server_id=summary['serverId'],role_id=summary['roleId'])
        async with DreamLegacyDrawClient(creds) as client:
            config=await verified_legacy_config(client)
            state=legacy_state(await client.request('legacy_getinfo',{}),summary['roleId'],summary['serverId'])
            body=await client.request('role_getroleinfo',role_params(creds));observed=role_summary(body,creds)
        require(verified_identity(account['game'],account['credentials'],summary)==
                verified_identity(account['game'],creds,observed),'role_shape')
        require(body['role']['levelId']>=8001 and body['role']['lord']['level']>=6000,'legacy_locked')
        progress=verify_lost_draw(config,ledger,state,body['role'])
        folder=Path(store.db.execute('PRAGMA database_list').fetchone()[2]).parent/'draw-recovery';folder.mkdir(exist_ok=True)
        evidence={'attempt':attempt,'ledger':ledger,'legacy':state,'dust':body['role']['items']['37007']['quantity'],'diamond':body['role']['diamond']}
        (folder/(aid+'-'+attempt['id']+'.dpapi')).write_bytes(protect(json.dumps(evidence).encode()))
        store.set_setting('cultivationAttempt:'+aid,{**attempt,'status':'confirmed','reconciledAt':int(time.time()),'source':'new_uids_exp_and_materials'})
        store.set_setting('legacyDrawLedger:'+aid,{**ledger,'status':'confirmed','progress':progress,'reconciledAt':int(time.time())})
        view=store.setting('cultivation:'+aid,{})
        rare=[config['LegacyConf'][str(r['legacyId'])]['name'] for r in state['legacyStorage'].values() if quality(config,r)==7]
        store.set_setting('cultivation:'+aid,{**view,'draws':progress['target_draws'],'bestQuality':progress['best_quality'],
            'keptRareNames':rare,'keptRareCount':len(rare),'dust':evidence['dust'],'furnaceExp':state['exp'],
            'state':'partial','stopReason':'restarted','note':'超时抽取已到账，已核对并接续','observedAt':int(time.time())})
        store.update_session(aid,creds);store.mark_account(aid,'verified',observed)
        return True
    except Exception:return False
