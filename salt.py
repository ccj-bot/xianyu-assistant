"""Salt field data adapter and follower. No image/OCR/emulator dependency.

Uses authoritative state before decisions; never retries an uncertain mutation.
Revival consumables are excluded; directed player actions stay on the chosen tile.
"""
from __future__ import annotations
import asyncio
import math
import time
import aiohttp
from collections import deque
from urllib.parse import urlsplit, urlunsplit
from game_client import GameClient, GameError

SALT_READ = frozenset({'legion_getinfo','legion_getbattlefield','war_getbattlefieldinfo',
                       'war_enterbattlefield','war_ping'})
SALT_WRITE = frozenset({'war_setbattleteam','war_startmarch','war_speedup',
                        'war_startattackbuilding','war_startbattle'})


class SaltClient(GameClient):
    allowed_commands = GameClient.allowed_commands | SALT_READ | SALT_WRITE

    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        self.trace=deque(maxlen=30)
        self.broadcast_pending={};self.self_code=None
        self.mutation_lock=asyncio.Lock()

    def on_message(self,command,body,envelope):
        if command.startswith('war_'):
            self.trace.append({'cmd':command,'resp':envelope.get('resp'),'seq':envelope.get('seq'),
                'code':envelope.get('code',0),'keys':list(body)[:20] if isinstance(body,dict) else [],
                'roleCodeId':body.get('roleCodeId') if isinstance(body,dict) else None})
        if not isinstance(body,dict):return
        if command in ('war_getbattlefieldinforesp','war_enterbattlefieldresp') and envelope.get('resp'):
            self.self_code=body.get('roleCodeId')
        # Salt mutations are also broadcast to the battlefield. These packets
        # can omit resp. Only a named response for this role and battlefield
        # can satisfy the single matching mutation; other players cannot.
        if envelope.get('resp') not in (None,0) or self.self_code is None:return
        for sequence,(expected,field_id) in list(self.broadcast_pending.items()):
            if command==expected+'resp' and body.get('roleCodeId')==self.self_code and body.get('battlefieldId')==field_id:
                future=self.pending.get(sequence)
                if future and not future.done():future.set_result({'cmd':command,'code':envelope.get('code',0),'body':body})

    async def request(self,command,params=None):
        if command not in SALT_WRITE:return await super().request(command,params)
        async with self.mutation_lock:
            sequence=self.seq+1
            self.broadcast_pending[sequence]=(command,(params or {}).get('battlefieldId'))
            try:return await super().request(command,params)
            finally:self.broadcast_pending.pop(sequence,None)


def salt_credentials(credentials, info):
    if not isinstance(info,dict) or not info.get('battlefieldId'):
        raise GameError('salt_absent')
    result={**credentials,'extras':dict(credentials.get('extras',{}))}
    if info.get('sid'):
        result['extras']['sid2']=str(info['sid'])
    destination=info.get('domainName')
    if destination:
        if not isinstance(destination,str) or len(destination)>2048:
            raise GameError('endpoint')
        if not destination.startswith(('ws://','wss://')):destination='ws://'+destination
        parts=urlsplit(destination)
        if parts.username or parts.password or parts.fragment or parts.query:
            raise GameError('endpoint')
        if parts.hostname in ('127.0.0.1','localhost') and parts.port==18081:
            if credentials.get('sessionProvider') in ('dream','dianfeng'):raise GameError('endpoint')
            destination='ws://yc.xyzw.rest/agent'
        elif not parts.path or parts.path=='/':
            destination=urlunsplit((parts.scheme,parts.netloc,'/agent','',''))
        paths=('/agent','/agent1','/agent2') if credentials.get('sessionProvider') in ('dream','dianfeng') else ('/agent',)
        if urlsplit(destination).path not in paths:raise GameError('endpoint')
        result['url']=destination
    return result


def point(value):
    if not isinstance(value,dict):return None
    x,y=value.get('x'),value.get('y')
    if type(x) is not int or type(y) is not int or not 0<=x<=1000 or not 0<=y<=1000:return None
    return {'x':x,'y':y}


def key(position):
    return f"{position['x']}_{position['y']}"


def server_now(client):
    value=getattr(client,'server_time_ms',None)
    return value/1000 if type(value) in (int,float) and math.isfinite(value) and value>0 else time.time()


class Field:
    def __init__(self,body,role_id):
        if not isinstance(body,dict) or not isinstance(body.get('battlefield'),dict):
            raise GameError('salt_shape')
        self.body=body;self.data=body['battlefield']
        self.id=self.data.get('id')
        if not self.id or self.id!=body.get('battlefieldId'):raise GameError('salt_shape')
        if type(self.data.get('endTime')) is not int or self.data['endTime']<=0:raise GameError('salt_shape')
        if not all(isinstance(self.data.get(k,{}),dict) for k in ('roles','buildingData','marches','constant')) or not isinstance(body.get('roleMap',{}),dict):
            raise GameError('salt_shape')
        self.roles={str(k):v for k,v in self.data.get('roles',{}).items() if isinstance(v,dict)}
        # Native svrPosition maps the -1 spawn sentinel to the legion's home.
        for code,role in list(self.roles.items()):
            raw=role.get('position')
            if isinstance(raw,dict) and raw.get('x')==-1:
                lid=role.get('legionID');legions=self.data.get('legions') or {}
                home=point(legions.get(str(lid),legions.get(lid,{})).get('position'))
                if home:self.roles[code]={**role,'position':home}
        self.buildings={str(k):v for k,v in self.data.get('buildingData',{}).items() if isinstance(v,dict)}
        self.marches=[v for v in self.data.get('marches',{}).values() if isinstance(v,dict)]
        self.role_map=body.get('roleMap',{})
        self.by_code={str(v.get('cId')):v for v in self.role_map.values() if isinstance(v,dict)}
        identity=self.role_map.get(role_id,self.role_map.get(str(role_id),{}))
        if not isinstance(identity,dict):raise GameError('salt_shape')
        self.code=identity.get('cId')
        if self.code is None:raise GameError('salt_shape')
        if body.get('roleCodeId')!=self.code:raise GameError('salt_shape')
        if str(self.code) not in self.roles:raise GameError('salt_shape')
        self.me=self.roles[str(self.code)]
        if self.me.get('codeIdV2')!=self.code:raise GameError('salt_shape')
        self.constants=self.data.get('constant',{})
        self.received=time.monotonic()

    def name(self,role):
        identity=self.by_code.get(str(role.get('codeIdV2')), {})
        return str(identity.get('n',role.get('name','')))

    def leader(self,name,*,role_id=None,legion_id=None):
        if legion_id is not None and str(self.me.get('legionID'))!=str(legion_id):
            raise GameError('salt_leader')
        if role_id is not None:
            # Persist a real role ID; the anonymous cId is valid only in this field.
            identities=[value for key,value in self.role_map.items()
                        if str(key)==str(role_id) and isinstance(value,dict)]
            if len(identities)!=1:raise GameError('salt_leader')
            identity=identities[0]
            if identity.get('rId') is not None and str(identity['rId'])!=str(role_id):
                raise GameError('salt_leader')
            code=identity.get('cId')
            matches=[r for r in self.roles.values() if r.get('codeIdV2')==code
                     and r.get('legionID')==self.me.get('legionID')]
        else:
            matches=[r for r in self.roles.values() if self.name(r)==name and r.get('legionID')==self.me.get('legionID')]
        if len(matches)!=1 or matches[0].get('codeIdV2')==self.code:raise GameError('salt_leader')
        return matches[0]

    def march(self,role):
        values=[m for m in self.marches if m.get('codeId')==role.get('codeIdV2')]
        if len(values)>1:raise GameError('salt_shape')
        return values[0] if values else None

    def target(self,leader):
        if leader.get('state') not in ('idle','march','combat'):return None
        if leader.get('state')=='march':
            march=self.march(leader)
            return point(march.get('to')) if march else None
        return point(leader.get('position'))

    def summary(self,leader_name,*,leader_role_id=None,legion_id=None):
        leader=self.leader(leader_name,role_id=leader_role_id,legion_id=legion_id)
        return {'battlefieldId':self.id,'fieldState':self.data.get('state'),
                'roleCount':len(self.roles),'buildingCount':len(self.buildings),
                'self':{'name':self.name(self.me),'code':self.code,'state':self.me.get('state'),
                        'position':point(self.me.get('position'))},
                'leader':{'name':self.name(leader),'roleId':leader_role_id,'code':leader.get('codeIdV2'),
                          'state':leader.get('state'),'position':point(leader.get('position')),
                          'target':self.target(leader)},'observedAt':int(time.time())}


def formation(role_body,own=None):
    role=role_body.get('role',role_body)
    source=(own or {}).get('battleTeam') or role.get('battleTeam',{})
    if not isinstance(source,dict):raise GameError('salt_formation')
    team={}
    for slot,hero in source.items():
        hero_id=hero.get('heroId') if isinstance(hero,dict) else hero
        if str(slot) in ('0','1','2','3','4') and type(hero_id) is int and hero_id>0:team[str(slot)]=hero_id
    if not team:raise GameError('salt_formation')
    weapon=(own or {}).get('lordWeaponId',role.get('lordWeaponId',0))
    pet=(own or {}).get('petUId') or role.get('petUId') or ''
    if type(weapon) is not int or weapon<0 or type(pet) is not str:raise GameError('salt_formation')
    return {'battleTeam':team,'lordWeaponId':weapon,'petUId':pet}


class Follower:
    def __init__(self,client,field_id,role_id,leader_name,*,speed=True,attack=False,
                 leader_role_id=None,legion_id=None):
        self.client=client;self.field_id=field_id;self.role_id=role_id;self.leader_name=leader_name
        self.speed=speed;self.attack=attack;self.last_action=0;self.last_speed=0
        self.interval=2.1
        self.leader_role_id=leader_role_id;self.legion_id=legion_id
        self._uncertain=False

    async def snapshot(self):
        body=await self.client.request('war_getbattlefieldinfo',{'battlefieldId':self.field_id})
        field=Field(body,self.role_id)
        if field.id!=self.field_id:raise GameError('salt_shape')
        return field

    def destination(self,field):
        leader=field.leader(self.leader_name,role_id=self.leader_role_id,legion_id=self.legion_id)
        return field.target(leader)

    def decision(self,field,now=None):
        now=server_now(self.client) if now is None else now
        if field.data.get('state')!='started' or field.data.get('endTime',0)<=now:return None,'本场已结束或尚未开场'
        target=self.destination(field)
        state=field.me.get('state')
        from salt_random import home_protected
        actual=field.march(field.me) if state=='march' else None
        if home_protected(field,target,now) or (actual and home_protected(field,point(actual.get('to')),now)):
            return None,'其他俱乐部大本营仍在开场20分钟保护期，等待解禁或目标变化'
        if state=='march':
            march=field.march(field.me)
            if not march:return None,'等待行军状态同步'
            if point(march.get('to')) is None:return None,'等待行军目标同步'
            lower=field.constants.get('MoveTimeLowerLimit',10)
            if self.speed and target is not None and march.get('endTime',0)-now>lower and time.monotonic()-self.last_speed>=self.interval:
                return ('war_speedup',{'battlefieldId':field.id,'marchId':march['id']}),'金砖加速'
            return None,'行军中'
        if state!='idle':return None,{'watching':'等待布阵进场','combat':'战斗中','die':'死亡冷却中，待重新布阵','over':'本角色暂不能行动','resurrect':'待重新布阵'}.get(state,'等待角色状态')
        if target is None:return None,'等待跟随目标恢复行动'
        building=field.buildings.get(key(target))
        if not building:return None,'目标地块数据缺失'
        if point(field.me.get('position'))!=target:
            return ('war_startmarch',{'battlefieldId':field.id,'target':target}),'跟随目标行军'
        if self.attack and building.get('belongsLegionId')!=field.me.get('legionID') and building.get('hP',0)>0:
            return ('war_startattackbuilding',{'battlefieldId':field.id,'buildingId':key(target)}),'协助攻打守卫'
        return None,'已与目标会合'

    @staticmethod
    def _arrived(field,destination):
        # Position can remain the departure tile while marching. A matching
        # coordinate alone must never acknowledge an older or different march.
        return (destination is not None and field.me.get('state') in ('idle','combat')
                and field.march(field.me) is None
                and point(field.me.get('position'))==destination)

    def _confirmed(self,command,params,before,fresh):
        if before.code!=fresh.code:return False
        after=fresh.march(fresh.me)
        if command=='war_startmarch':
            destination=params['target']
            return (fresh.me.get('state')=='march' and after is not None
                    and point(after.get('to'))==destination) or self._arrived(fresh,destination)
        previous=before.march(before.me)
        if previous is None or previous.get('id')!=params['marchId']:return False
        destination=point(previous.get('to'))
        if self._arrived(fresh,destination):return True
        if (fresh.me.get('state')!='march' or after is None
                or after.get('id')!=params['marchId'] or destination is None
                or point(after.get('to'))!=destination):return False
        old_end,new_end=previous.get('endTime'),after.get('endTime')
        return (type(old_end) in (int,float) and type(new_end) in (int,float)
                and math.isfinite(old_end) and math.isfinite(new_end) and new_end<old_end)

    async def step(self,field):
        if self._uncertain:raise GameError('uncertain')
        action,note=self.decision(field)
        if not action:return note
        command,params=action
        if time.monotonic()-self.last_action<self.interval:return '等待操作冷却'
        self.last_action=time.monotonic()
        if command=='war_speedup':self.last_speed=self.last_action
        timed_out=False
        try:
            await self.client.request(command,params)
        except GameError as exc:
            if exc.kind!='uncertain':raise
            timed_out=True
        except (aiohttp.ClientError,OSError,asyncio.TimeoutError):
            self._uncertain=True
            raise GameError('uncertain') from None
        if command in ('war_startmarch','war_speedup'):
            try:confirmed=self._confirmed(command,params,field,await self.snapshot())
            except Exception:
                self._uncertain=True
                raise GameError('uncertain') from None
            if not confirmed:
                self._uncertain=True
                raise GameError('uncertain')
            detail='目标状态已复核' if command=='war_startmarch' else '加速后状态已复核'
            return note+'：'+detail+('，未重发' if timed_out else '')
        if timed_out:
            self._uncertain=True
            raise GameError('uncertain')
        return note+'：游戏已响应'
