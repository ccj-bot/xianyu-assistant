"""Current Beijing-day summaries built from recorded receipts, never old badges."""
import datetime as dt
BJ=dt.timezone(dt.timedelta(hours=8))

def load_basic_daily(store,accounts):
    result={a['id']:value for a in accounts if (value:=store.setting('basicDaily:'+a['id']))}
    if not accounts:return result
    start=dt.datetime.combine(dt.datetime.now(BJ).date(),dt.time(),BJ).astimezone(dt.timezone.utc).isoformat(timespec='seconds')
    ids=[a['id'] for a in accounts]
    rows=store.rows("SELECT i.account_id,i.state,j.id,j.created_at,j.finished_at FROM items i JOIN jobs j ON j.id=i.job_id WHERE j.action='daily' AND j.finished_at>=? AND i.account_id IN ("+','.join('?' for _ in ids)+") ORDER BY j.finished_at DESC",(start,*ids))
    for row in rows:
        aid=row['account_id']
        if result.get(aid,{}).get('observedAt') and day(result[aid]['observedAt'])==day():continue
        if day(row['created_at'])!=day() or day(row['finished_at'])!=day():continue
        result[aid]={'jobId':row['id'],'state':row['state'],'observedAt':dt.datetime.fromisoformat(row['finished_at']).timestamp(),'items':[],'source':'job_history'}
    return result

def day(stamp=None):
    if stamp is None:return dt.datetime.now(BJ).date().isoformat()
    try:
        value=dt.datetime.fromtimestamp(stamp,BJ) if isinstance(stamp,(float,int)) else dt.datetime.fromisoformat(stamp).astimezone(BJ)
        return value.date().isoformat()
    except (ValueError,TypeError,OverflowError):return None

def today_summaries(accounts,payload):
    current=day();result={}
    for account in accounts:
        aid=account['id'];basic=payload.get('basicDaily',{}).get(aid,{})
        status=payload.get('accountStatus',{}).get(aid,{})
        reward=payload.get('rewards',{}).get(aid,{})
        observations=[(value.get('checkedAt',value.get('observedAt',0)),value.get('signin',{})) for value in (status,reward)]
        observations=[(stamp,signin) for stamp,signin in observations if stamp and day(stamp)==current]
        signin=max(observations,key=lambda p:p[0])[1] if observations else {}
        sign_state={'claimed':'done','confirmed':'done','available':'pending','read_failed':'failed','unsupported':'unsupported','unavailable':'skipped'}.get(signin.get('status'),'unknown')
        basic_state=basic.get('state','unknown') if basic.get('observedAt') and day(basic['observedAt'])==current else 'pending'
        runs=[r for r in payload.get('workflowRuns',{}).get(aid,[]) if r.get('createdAt') and day(r['createdAt'])==current]
        latest=max(runs,key=lambda r:r.get('createdAt','')) if runs else None
        configured=payload.get('dailyWorkflows',{}).get(aid,{}).get('configured',False)
        workflow_state=latest.get('state','pending') if latest else 'pending' if configured else 'unconfigured'
        tasks=[]
        for job in payload.get('jobs',[]):
            if job.get('state') not in ('queued','running','paused'):continue
            for item in job.get('items',[]):
                if item.get('account_id')==aid and item.get('state') in ('queued','running','paused'):
                    tasks.append({'id':job['id'],'action':job['action'],'state':item['state'],'step':item.get('step','')})
        result[aid]={'date':current,'signin':sign_state,'daily':basic_state,'workflow':workflow_state,'tasks':tasks,
                     'dailyItems':basic.get('items',[]) if basic.get('observedAt') and day(basic['observedAt'])==current else []}
    return result
