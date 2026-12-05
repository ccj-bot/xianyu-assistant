"""Save per-equipment preferences and preview them without spending anything."""
import time
from refine_rules import normalize_refine_policy,preview_refine_policy
from storage import PROVIDERS


def _same_server(first,second):
    if first is None or second is None:return first is None and second is None
    return type(first) is not bool and type(second) is not bool and str(first)==str(second)


def _account_binding(account,assets):
    provider=PROVIDERS.get(account['game'])
    return (provider is not None and assets.get('provider')==provider
        and assets.get('role',{}).get('roleId')==account['summary'].get('roleId')
        and assets.get('role',{}).get('sessionProvider',provider)==provider
        and account['summary'].get('sessionProvider',provider)==provider
        and _same_server(assets.get('role',{}).get('serverId'),account['summary'].get('serverId')))


def refine_states(store,account_id):
    saved=store.setting('refineRules:'+account_id)
    if not isinstance(saved,dict):return {'rules':{},'previews':{}}
    assets=store.setting('assets:'+account_id) or {}
    account=next((row for row in store.accounts() if row['id']==account_id),None)
    rows=assets.get('refining',{}).get('rows',[])
    previews={}
    for key,rule in saved.get('rules',{}).items():
        bound=[row for row in rows if str(row.get('heroId'))==rule['policy']['heroId']
               and row.get('part')==rule['policy']['part']]
        matches=(len(bound)==1 and bound[0].get('equipId')==rule.get('equipId')
                and account is not None and _account_binding(account,assets)
                and _same_server(saved.get('serverId'),assets.get('role',{}).get('serverId'))
                and saved.get('ownRoleId')==assets.get('role',{}).get('roleId')
                and saved.get('provider')==assets.get('provider'))
        preview=preview_refine_policy(rule['policy'],assets.get('refining',{}) if matches else {},assets.get('items',{}) if matches else {})
        if not matches:
            preview['blocked'].append('equipment_binding_changed')
            preview['status']='blocked'
        if (type(assets.get('observedAt')) is not int or time.time()-assets['observedAt']>900
                or assets['observedAt']>time.time()+5):
            preview['blocked'].append('snapshot_stale')
            preview['status']='blocked'
        previews[key]=preview
    return {**saved,'previews':previews}


def save_refine_rule(store,account_id,policy):
    normalized=normalize_refine_policy(policy)
    account=next((row for row in store.accounts() if row['id']==account_id),None)
    if not account:raise ValueError('账号不存在')
    if account['state']!='verified':raise ValueError('请先验证账号连接')
    assets=store.setting('assets:'+account_id)
    if not assets or not _account_binding(account,assets):
        raise ValueError('请先读取此账号的装备与背包')
    rows=[row for row in assets.get('refining',{}).get('rows',[])
          if str(row.get('heroId'))==normalized['heroId'] and row.get('part')==normalized['part']]
    if len(rows)!=1 or type(rows[0].get('equipId')) is not int or rows[0]['equipId']<=0:
        raise ValueError('未找到唯一且已核实的对应装备，请重新读取')
    saved=store.setting('refineRules:'+account_id) or {}
    if saved and (saved.get('ownRoleId')!=account['summary']['roleId'] or saved.get('provider')!=assets['provider']
                  or not _same_server(saved.get('serverId'),account['summary'].get('serverId'))):
        raise ValueError('账号角色已变化，请核对原洗练规则')
    rules=dict(saved.get('rules',{}))
    key=normalized['heroId']+':'+str(normalized['part'])
    rules[key]={'policy':normalized,'equipId':rows[0]['equipId'],'savedAt':int(time.time())}
    store.set_setting('refineRules:'+account_id,{'ownRoleId':account['summary']['roleId'],
        'provider':assets['provider'],'serverId':account['summary'].get('serverId'),'rules':rules})
    store.log(None,account_id,'已保存此号装备的洗练目标与材料/次数上限；当前仅预览')
    return refine_states(store,account_id)
