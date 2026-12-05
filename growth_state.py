"""Sanitized module state and native action planning from a fresh role."""
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
import json
import math
from game_client import GameError
from assets_task import display_reference, _safe_numbers

PROVIDERS = ('cs', 'wushuang', 'dianfeng')
MODULES = ('equipment', 'pets', 'toys', 'heroes', 'fish', 'fishRefine', 'petRefine')
OPERATIONS = {
    'equipment': ('roll', 'lock', 'unlock'), 'pets': ('feed', 'star', 'equip'),
    'toys': ('active', 'passive'), 'heroes': ('star',),
    'fish': ('star', 'equip', 'unequip'), 'fishRefine': ('roll', 'apply'),
    'petRefine': ('roll', 'lock', 'unlock'),
}
PARTS = {1:'武器', 2:'铠甲', 3:'头盔', 4:'坐骑'}
COLORS = {0:'未生成',1:'白',2:'绿',3:'蓝',4:'紫',5:'橙',6:'红',7:'金'}


@lru_cache(maxsize=1)
def growth_reference():
    value=json.loads(Path(__file__).with_name('growth_reference.json').read_text(encoding='utf8'))
    return value['providers'] if value.get('metadataOnly') is True and value.get('current') is False else {}


def integer(value, minimum=0, maximum=2**53-1):
    if type(value) is not int or not minimum <= value <= maximum:
        raise GameError('growth_shape')
    return value


def mapping(value):
    if type(value) is not dict:
        raise GameError('growth_shape')
    return value


def role_data(body):
    return mapping(body.get('role',body))


def resource_stock(body):
    role = role_data(body); result = {}
    for key,row in mapping(role.get('items')).items():
        if type(row) is not dict:raise GameError('growth_shape')
        result[str(int(key))] = integer(row.get('quantity',0),maximum=2**256-1)
    for key in ('gold','diamond'):
        if key in role:result[key] = integer(role[key],maximum=2**256-1)
    return result


def target_node(body,module,target):
    role=role_data(body)
    try:
        if module=='equipment':
            hero,part=target.split(':');return mapping(role['heroes'][hero]['equipment'][part])
        if module in ('pets','petRefine'):
            rows=mapping(role['petData']['pets'])
            found=[(k,v) for k,v in rows.items() if type(v) is dict and v.get('uId')==target]
            if len(found)!=1:raise KeyError()
            slot,pet=found[0];return {**pet,'_slot':int(slot)}
        if module=='heroes':return mapping(role['heroes'][target])
        if module=='toys':return mapping(role['lordWeapon'][target])
        if module=='fish':
            hero_id,item_id=target.split(':')
            if int(hero_id)>0:
                hero=mapping(role['heroes'][hero_id])
                if hero.get('artifactId')!=int(item_id):raise KeyError()
                return {'heroId':int(hero_id),'artifactId':int(item_id),'pearlId':hero.get('pearlId',0)}
            item=mapping(role['items'][item_id])
            if integer(item.get('quantity',0),maximum=2**256-1)<1:raise KeyError()
            return {'heroId':-1,'artifactId':int(item_id),'pearlId':0,'quantity':item['quantity']}
        if module=='fishRefine':
            hero=mapping(role['heroes'][target]);artifact=integer(hero.get('artifactId'),1)
            pearl_id=integer(hero.get('pearlId',0),-1)
            pearl=(role.get('pearlMap') or {}).get(str(pearl_id),{})
            if pearl_id>0 and (not pearl or pearl.get('artifactId')!=artifact):raise KeyError()
            return {**pearl,'heroId':int(target),'artifactId':artifact,'pearlId':max(0,pearl_id)}
    except (KeyError,ValueError,TypeError):
        raise GameError('growth_target') from None
    raise GameError('growth_target')


def slots(node,module):
    if module=='equipment':
        face=integer(node.get('curQuenchId',0),0,1)
        return mapping(node.get('quenches2' if face else 'quenches') or {})
    return mapping(node.get('quenches') or {})


def attributes(node,module):
    if module=='fishRefine':raw=node.get('slotMap') or {}
    else:raw=slots(node,module)
    result=[]
    for k,v in sorted(raw.items(),key=lambda x:int(x[0])):
        if not v:continue
        attrs=(v.get('attrs') or []) if module=='petRefine' else [v]
        result.append({'slot':int(k),'color':v.get('color',v.get('colorId',0)),
            'locked':v.get('locked',v.get('isLocked',False)),
            'attributes':[{key:a.get(key) for key in ('attrId','attrNum','newAttrNum','allAttrNum') if key in a}
                          for a in attrs if type(a) is dict]})
    return _safe_numbers(result)


def matches(row,options):
    if row['color']<options['minColor']:return False
    for a in row['attributes']:
        if a.get('attrId') not in options['targetAttrs']:continue
        if 'newAttrNum' in a:value=a['newAttrNum']
        elif (a.get('allAttrNum') or 0)>0:value=a['allAttrNum']/1000
        else:value=a.get('attrNum',0)
        if type(value) in (int,float) and value>=options['minValue']:return True
    return False


def goal_hit(node,module,options):
    if not options['targetAttrs']:return False
    if module=='fishRefine':
        tmp=node.get('tmpSlot') or {}
        return matches({'color':tmp.get('colorId',0),'attributes':[tmp]},options)
    return sum(matches(r,options) for r in attributes(node,module))>=options['targetCount']


def growth_options(options,*,execute):
    if type(options) is not dict:raise ValueError('养成选项无效')
    if not execute:
        if set(options)-{'reviewed'} or type(options.get('reviewed',False)) is not bool:raise ValueError('读取养成状态选项无效')
        return {'reviewed':True} if options.get('reviewed') else {}
    allowed={'module','operation','target','maxSteps','targetAttrs','targetCount','minColor','minValue',
             'autoLock','overwriteHigh','slot','heroId','skillId'}
    if set(options)-allowed:raise ValueError('存在未支持的养成选项')
    module=options.get('module');operation=options.get('operation')
    if module not in OPERATIONS or operation not in OPERATIONS[module]:raise ValueError('请选择已适配的养成操作')
    target=options.get('target')
    if type(target) is not str or not 1<=len(target)<=128:raise ValueError('请选择本号养成目标')
    result={'module':module,'operation':operation,'target':target}
    for field,default,low,high in [('maxSteps',1,1,10000),('targetCount',1,1,5),('minColor',6,1,7),
                                  ('slot',0,0,32),('heroId',0,0,100000),('skillId',0,0,100000)]:
        value=options.get(field,default)
        if type(value) is not int or not low<=value<=high:raise ValueError('养成次数或目标数值无效')
        result[field]=value
    if operation!='roll' and result['maxSteps']>1 and operation not in ('feed','star','active','passive'):
        raise ValueError('此操作每次只执行一步')
    attrs=options.get('targetAttrs',[])
    if (type(attrs) is not list or len(attrs)>10 or any(type(x) is not int or not 1<=x<=100000 for x in attrs)
            or len(set(attrs))!=len(attrs)):raise ValueError('目标属性无效')
    result['targetAttrs']=attrs
    value=options.get('minValue',0)
    if type(value) not in (int,float) or not math.isfinite(value) or not 0<=value<=2**53-1:raise ValueError('属性数值下限无效')
    result['minValue']=value
    for field in ('autoLock','overwriteHigh'):
        if type(options.get(field,False)) is not bool:raise ValueError('洗练选项无效')
        result[field]=options.get(field,False)
    if result['autoLock'] and not attrs:raise ValueError('自动锁定需要先选择目标属性')
    return result


def action_plan(body,options):
    module,op,target=options['module'],options['operation'],options['target']
    node=target_node(body,module,target)
    if module=='heroes':return 'hero_heroupgradestar',{'heroId':int(target)},node
    if module=='toys':
        weapon=integer(node.get('weaponId'),1)
        params={'weaponId':weapon}
        if op=='passive':
            skill=options['skillId'];skills=mapping(node.get('passiveSkill'))
            if str(skill) not in skills:raise GameError('growth_target')
            params['skillId']=skill
        return 'lordweapon_upgrade'+('activeskilllevel' if op=='active' else 'passiveskilllevel'),params,node
    if module=='pets':
        uid={'slot':node['_slot'],'uId':target}
        params={'slotUId':uid}
        if op=='feed':params['isOneClick']=False
        return {'feed':'pet_useexpitem','star':'pet_upgradestar','equip':'pet_load'}[op],params,node
    if module=='fish':
        if op=='star':return 'artifact_upgradestar',{'heroId':node['heroId'],'itemId':node['artifactId']},node
        if op=='unequip':
            if node['heroId']<=0:raise GameError('growth_target')
            return 'artifact_unload',{'heroId':node['heroId']},node
        hero=options['heroId']
        if str(hero) not in mapping(role_data(body).get('heroes')):raise GameError('growth_target')
        return 'artifact_load',{'heroId':hero,'itemId':node['artifactId'] if node['heroId']<0 else -1,
            'targetHeroId':node['heroId'],'pearlId':node['pearlId'] if node['heroId']<0 else 0},node
    if module=='fishRefine':
        if op=='apply':
            if node['pearlId']<=0 or not (node.get('tmpSlot') or {}).get('attrId'):raise GameError('growth_no_candidate')
            if (node.get('tmpSlot') or {}).get('colorId') not in range(1,7):raise GameError('growth_skill_candidate')
            return 'pearl_replace',{'pearlId':node['pearlId']},node
        if node.get('locked') is True:raise GameError('growth_locked')
        return 'pearl_quench',{'heroId':int(target),'artifactId':node['artifactId'],'pearlId':node['pearlId'],
            'tmpSlot':deepcopy(node.get('tmpSlot') or {}),'seed':integer(node.get('seed',0),-(2**63),2**64-1)},node
    pet=module=='petRefine'
    base=({'slotUId':{'slot':node['_slot'],'uId':target}} if pet else
          {'heroId':int(target.split(':')[0]),'part':int(target.split(':')[1])})
    if not pet and base['part'] not in PARTS:raise GameError('growth_target')
    if op in ('lock','unlock'):
        slot=options['slot'];row=slots(node,module).get(str(slot))
        if not row:raise GameError('growth_target')
        return ('pet_lockquench' if pet else 'equipment_updatequenchlock'),{
            **base,'slot':slot,'isLocked':op=='lock'},node
    raw=slots(node,module)
    if raw and all(v and v.get('locked' if pet else 'isLocked') is True for v in raw.values()):
        raise GameError('growth_locked')
    return ('pet_quench' if pet else 'equipment_quench'),{**base,
        'quenches':deepcopy(raw),'quenchId':integer(node.get('quenchId' if pet else 'curQuenchId',0),0,10),
        'skipOrange':False,'seed':integer(node.get('seed',0),-(2**63),2**64-1)},node


def progress_marker(body,options):
    node=target_node(body,options['module'],options['target']);op=options['operation'];m=options['module']
    if m=='heroes':return node.get('star',0)
    if m=='toys':return node.get('level') if op=='active' else (node.get('passiveSkill') or {}).get(str(options['skillId']),{}).get('level')
    if m=='pets':
        if op=='feed':return (node.get('level',0),node.get('exp',0))
        if op=='star':return node.get('starId',0)
        return node['_slot']
    if m=='equipment':return (node.get('quenchTimes2' if node.get('curQuenchId') else 'quenchTimes',0),slots(node,m))
    if m=='petRefine':return (node.get('seed',0),slots(node,m))
    if m=='fishRefine':return (node.get('logTimes',0),node.get('tmpSlot'),node.get('slotMap'))
    return node


def inspect_growth(body,provider):
    if provider not in PROVIDERS:raise GameError('unsupported')
    role=role_data(body);reference=display_reference().get(provider,{})
    display=growth_reference().get(provider,{})
    names=lambda kind,key:reference.get(kind,{}).get(str(key),{}).get('name')
    result={m:[] for m in MODULES}
    def append(module,target,label,node,**extra):
        result[module].append({'target':target,'label':label,**extra})
    for hero_id,h in list((role.get('heroes') or {}).items())[:256]:
        if type(h) is not dict:continue
        name=names('heroes',hero_id) or ('武将 '+str(hero_id))
        append('heroes',str(hero_id),name,h,star=h.get('star',0),level=h.get('level',0))
        for part,e in list((h.get('equipment') or {}).items())[:4]:
            if type(e) is not dict or int(part) not in PARTS:continue
            append('equipment',str(hero_id)+':'+str(part),name+' · '+PARTS[int(part)],e,
                level=e.get('level',0),face=e.get('curQuenchId',0),attributes=attributes(e,'equipment'),
                times=e.get('quenchTimes2' if e.get('curQuenchId') else 'quenchTimes',0))
        artifact=h.get('artifactId',0)
        if type(artifact) is int and artifact>0:
            label=(names('artifacts',artifact) or ('鱼灵 '+str(artifact)))+' · '+name
            append('fish',str(hero_id)+':'+str(artifact),label,h,artifactId=artifact,heroId=int(hero_id),pearlId=h.get('pearlId',0))
            try:
                n=target_node(body,'fishRefine',str(hero_id))
                append('fishRefine',str(hero_id),label,n,attributes=attributes(n,'fishRefine'),
                    candidate={k:(n.get('tmpSlot') or {}).get(k,0) for k in ('attrId','colorId','attrNum')},locked=n.get('locked',False))
            except GameError:pass
    for slot,p in list(((role.get('petData') or {}).get('pets') or {}).items())[:256]:
        if type(p) is not dict or not p.get('uId') or not p.get('petId'):continue
        uid=p['uId'];label=('出战 · ' if str(slot)=='-1' else '')+(display.get('pets',{}).get(str(p['petId'])) or '宠物 '+str(p['petId']))+' · Lv.'+str(p.get('level',0))
        for m in ('pets','petRefine'):
            append(m,uid,label,p,level=p.get('level',0),starId=p.get('starId',0),equipped=str(slot)=='-1',
                   attributes=attributes(p,'petRefine'))
    for wid,w in list((role.get('lordWeapon') or {}).items())[:64]:
        if type(w) is not dict or not w.get('weaponId'):continue
        append('toys',str(wid),display.get('toys',{}).get(str(wid)) or '玩具 '+str(wid),w,level=w.get('level',0),
            skills=[{'skillId':s.get('skillId',int(k)),'level':s.get('level',0)} for k,s in (w.get('passiveSkill') or {}).items() if type(s) is dict])
    artifact_names=reference.get('artifacts',{})
    for item_id,item in list((role.get('items') or {}).items())[:10000]:
        if type(item) is dict and item_id in artifact_names and item.get('quantity',0)>0:
            append('fish','-1:'+str(item_id),(names('artifacts',item_id) or '鱼灵 '+str(item_id))+' · 背包',item,
                artifactId=int(item_id),heroId=-1,pearlId=0,quantity=item['quantity'])
    stock=resource_stock(body)
    return _safe_numbers({'modules':result,'attributeNames':{k:v['name'] for k,v in reference.get('quenchAttributes',{}).items() if 'name' in v},
        'petAttributeNames':display.get('petAttributes',{}),'absolutePetAttributes':display.get('absolutePetAttributes',[]),
        'itemNames':{k:names('items',k) for k in stock if names('items',k)},
        'inventory':stock,'observedRoleId':str(role.get('roleId'))})
