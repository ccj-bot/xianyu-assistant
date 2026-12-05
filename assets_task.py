"""Inspect assets through an existing account connection; no game writes."""
from copy import deepcopy
from functools import lru_cache
import json
from pathlib import Path
import time

from game_client import GameError,role_summary
from refine_state import inspect_refining
from fish_state import inspect_fish,FishDataError
from pearl_state import inspect_pearls
from item_state import inspect_items
from lineup_state import inspect_lineup
from pet_state import inspect_pets


@lru_cache(maxsize=1)
def display_reference():
    path=Path(__file__).resolve().with_name('assets_reference.json')
    if not path.exists():return {}
    try:
        raw=json.loads(path.read_text(encoding='utf8'))
    except (OSError,ValueError):return {}
    if (type(raw) is not dict or raw.get('metadataOnly') is not True
            or raw.get('current') is not False or type(raw.get('providers')) is not dict):return {}
    return raw['providers']


def _safe_numbers(value):
    # Large private-server quantities must not lose precision in JavaScript.
    if type(value) is int and abs(value)>2**53-1:return str(value)
    if isinstance(value,dict):return {key:_safe_numbers(item) for key,item in value.items()}
    if isinstance(value,list):return [_safe_numbers(item) for item in value]
    return value


def _name(row,index,key,field='displayName'):
    value=index.get(str(row.get(key)),{})
    if not isinstance(value,dict) or not value:return
    name=value.get('name')
    if isinstance(name,str) and name.strip():row[field]=name[:100]
    quality=value.get('quality')
    if type(quality) is int:row['referenceQuality']=quality
    row['displayNameSource']='client_reference'


def inspect_assets(body,*,provider,summary,server_time_ms=None,reference=None):
    """Only the parsers' explicit fields leave this function, never raw role."""
    current=role_summary(body)
    if current['roleId']!=summary['roleId']:raise GameError('role_shape')
    items=inspect_items(body,provider=provider)
    partial=[]
    try:
        fish=inspect_fish(body,provider=provider)
    except FishDataError:
        partial.append('fish')
        fish={'provider':provider,'role_id':summary['roleId'],'read_only':True,
            'source_fields':{},'missing_fields':[],
            'books':None,'equipment':None,'pearls':None,'inventory':None,'legacy_book':None,
            'warnings':['鱼灵字段格式待适配，其他资产仍可查看'],
            'inventory_scope':'referenced_item_ids_only','fish_inventory_complete':False}
    refining=inspect_refining(body,provider=provider)
    pearls=inspect_pearls(body,provider=provider)
    pets=inspect_pets(body,provider=provider)
    if pets['status']=='partial' or any(issue['reason']!='missing' for issue in pets['issues']):
        partial.append('pets')
    catalogs=display_reference() if reference is None else reference
    entry=catalogs.get(provider,{}) if isinstance(catalogs,dict) else {}
    metadata=(entry if isinstance(entry,dict) and entry.get('metadataOnly') is True
              and entry.get('current') is False and entry.get('provider',provider)==provider else {})
    item_names=metadata.get('items',{})
    artifact_names=metadata.get('artifacts',{})
    if not isinstance(item_names,dict):item_names={}
    if not isinstance(artifact_names,dict):artifact_names={}
    for key in ('items','expiringItems'):
        for row in items.get(key) or []:_name(row,item_names,'itemId')
    for row in fish.get('inventory') or []:_name(row,item_names,'item_id')
    for row in fish.get('equipment') or []:_name(row,artifact_names,'artifact_item_id')
    for row in pearls.get('pearls') or []:_name(row,artifact_names,'artifactId')
    hero_names=metadata.get('heroes',{})
    attributes=metadata.get('quenchAttributes',{})
    if not isinstance(attributes,dict):attributes={}
    if isinstance(hero_names,dict):
        for row in fish.get('equipment') or []:_name(row,hero_names,'hero_id','heroDisplayName')
        for row in refining.get('rows') or []:_name(row,hero_names,'heroId','heroDisplayName')
    result={'provider':provider,'readOnly':True,'observedAt':int(time.time()),
        'serverTimeMs':server_time_ms,'role':deepcopy(summary),
        'items':items,'fish':fish,'refining':refining,'pearlRefining':pearls,'pets':pets,
        'lineup':inspect_lineup(body,provider=provider,summary=summary),
        'partialSections':partial,
        'attributeReference':{str(key):value['name'][:100] for key,value in attributes.items()
                              if isinstance(value,dict) and isinstance(value.get('name'),str)},
        'nameReferenceAvailable':bool(metadata),'nameReferenceCurrent':False,
        'scope':'角色当前返回状态；物品名称仅为同端客户端参考；本次没有消耗物品或材料'}
    return _safe_numbers(result)


async def read_assets(runner,job_id,account_id,client,credentials,role_params,summary):
    while True:
        await runner.checkpoint(job_id,account_id)
        version=runner.control_versions.get(job_id,0)
        body=await client.request('role_getroleinfo',role_params)
        await runner.checkpoint(job_id,account_id)
        if version==runner.control_versions.get(job_id,0):break
    current=role_summary(body,credentials)
    if current['roleId']!=summary['roleId']:raise GameError('role_shape')
    result=inspect_assets(body,provider=runner.hub.provider(credentials),summary=current,
                          server_time_ms=getattr(client,'server_time_ms',None))
    runner.store.set_setting('assets:'+account_id,result)
    runner.store.mark_account(account_id,'verified',current)
    runner.store.log(job_id,account_id,'已读取背包、鱼灵、宠物与装备洗练状态；未消耗物品或材料')
    runner.item(job_id,account_id,'partial' if result['partialSections'] else 'done','装备与背包',
        '读取完成；部分资产字段格式待适配，其他资产仍可查看' if result['partialSections']
        else '读取完成；未提供的字段保留未知，名称来自客户端参考')
