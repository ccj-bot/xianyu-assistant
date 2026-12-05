"""Provider-scoped region progress and observed rare inventories; no game calls."""
import json,time
from legacy_draw_config import packaged_legacy_config

def region_stats(store,accounts):
    names={key:value.get('name',key) for key,value in packaged_legacy_config()['config']['LegacyConf'].items()}
    settings={r['key']:json.loads(r['value']) for r in store.rows("SELECT key,value FROM settings WHERE key LIKE 'dreamFarm:%' OR key LIKE 'cultivation:%' OR key LIKE 'dreamNative:%'")}
    item_states={(r['job_id'],r['account_id']):r['state'] for r in store.rows("SELECT job_id,account_id,state FROM items WHERE state IN ('queued','running','paused')")}
    regions={r['regionId']:r for r in store.setting('dreamFarmRegions',[])}
    batches=[json.loads(r['value']) for r in store.rows("SELECT value FROM settings WHERE key LIKE 'dreamFarmBatch:%'")]
    groups={}
    def group(rid):
        return groups.setdefault(rid,{'regionId':rid,'name':regions.get(rid,{}).get('serverName','梦想区服'+str(rid)),
            'planned':0,'registered':0,'pendingRegistration':0,'existing':0,'total':0,'passed':0,'rareTotal':0,
            'states':{},'accounts':[],'batches':[]})
    batch_accounts=set()
    for b in batches:
        g=group(b['regionId']);g['planned']+=b['count'];g['registered']+=b.get('registered',0)
        g['pendingRegistration']+=max(0,b['count']-b.get('registered',0))
        g['batches'].append({k:b[k] for k in ('id','count','registered','state','note','nextAttemptAt') if k in b})
        batch_accounts.update(s['accountId'] for s in b.get('slots',[]) if s.get('accountId'))
    for account in accounts:
        if account['game']!='梦想':continue
        aid=account['id'];flow=settings.get('dreamFarm:'+aid)
        if not flow:continue
        summary=account['summary'];rid=flow.get('requestedRegionId') or summary.get('regionId') or summary.get('serverId')
        if not rid:continue
        g=group(int(rid));draw=settings.get('cultivation:'+aid,{})
        native=settings.get('dreamNative:'+aid,{})
        active=item_states.get((flow.get('jobId'),aid))
        status=active if flow.get('enabled') and active else flow['state']
        passed=flow.get('step',0)>=7 or (native.get('currentLevelId') or 0)>=8001
        rare_count=draw.get('keptRareCount');known=type(rare_count) is int
        rare_list=draw.get('keptRares')
        if not isinstance(rare_list,list):rare_list=[{'name':names.get(name,name),'count':rare_count if len(draw.get('keptRareNames',[]))==1 else None} for name in draw.get('keptRareNames',[])]
        entry={'accountId':aid,'label':account['label'],'roleId':summary.get('roleId'),'state':status,'stage':flow.get('step',0),
            'passed':passed,'rareCount':rare_count if known else None,'rares':rare_list,'inventoryObservedAt':draw.get('observedAt'),
            'draws':draw.get('draws'),'dust':draw.get('dust'),'note':flow.get('note',''),'batchId':flow.get('batchId')}
        g['accounts'].append(entry);g['total']+=1;g['passed']+=int(passed);g['rareTotal']+=rare_count if known else 0
        g['existing']+=int(aid not in batch_accounts);g['states'][status]=g['states'].get(status,0)+1
    for g in groups.values():g['accounts'].sort(key=lambda a:a['label'])
    return {'observedAt':int(time.time()),'registrationCooldownUntil':store.setting('dreamFarmRegistrationCooldown',0),
            'regions':[groups[k] for k in sorted(groups)]}
