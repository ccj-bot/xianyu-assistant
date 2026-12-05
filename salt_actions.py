"""Salt action policy: destination -> repeated speedups -> guard or player.

The same transport and state machine serve explicit destinations and following.
No item resurrection, purchase, reward claim or arbitrary protocol input.
"""
import asyncio
import math
import re
import time
import aiohttp
from game_client import GameError
from salt import Follower, point, key,server_now
from salt_random import RandomDigSelector,home_protected,attacking,threatened

# Native LegionWarCityConf (map 8 / map-type 13), checked against the live grid.
NAMED_CITIES={'高山06':{'x':31,'y':8},'高山12':{'x':34,'y':10},'高山13':{'x':32,'y':11}}


def policy(data):
    mode=data.get('mode','follow');attack=data.get('attackMode','auto')
    if mode not in ('follow','direct','random','avoid') or attack not in ('none','building','player','auto'):
        raise ValueError('请选择跟随、随机刨地、避战刨地或指定地块，以及到达后的行动')
    if mode in ('random','avoid'):attack='building'
    destination=data.get('destination','')
    if type(destination) is not str or len(destination)>40:
        raise ValueError('目标地块格式无效')
    destination=destination.strip()
    if mode=='direct' and destination not in NAMED_CITIES:
        match=re.fullmatch(r'(\d{1,3})\s*[,，_]\s*(\d{1,3})',destination)
        if not match or point({'x':int(match[1]),'y':int(match[2])}) is None:
            raise ValueError('填写地块坐标，例如 34,10；也可使用高山06、12、13的完整名称')
        destination=f'{int(match[1])},{int(match[2])}'
    return {'mode':mode,'attackMode':attack,'destination':destination if mode=='direct' else ''}


def destination(field,value):
    if value in NAMED_CITIES:
        if field.data.get('mapId')!=8 or field.data.get('legionWarMap') not in (8,13):
            raise GameError('salt_destination')
        target=dict(NAMED_CITIES[value])
    else:
        match=re.fullmatch(r'(\d{1,3}),(\d{1,3})',value)
        if not match:raise GameError('salt_destination')
        target={'x':int(match[1]),'y':int(match[2])}
    if point(target) is None or key(target) not in field.buildings:raise GameError('salt_destination')
    return target


class ActionFollower(Follower):
    def __init__(self,*args,policy=None,**kwargs):
        super().__init__(*args,**kwargs)
        self.policy=globals()['policy'](policy or {})
        self.interval=0.5
        self.random_dig=RandomDigSelector(avoid=self.policy['mode']=='avoid') if self.policy['mode'] in ('random','avoid') else None
        self._redirect_pending=None;self._redirect_rejected=None
        self._redirect_target=None;self._pending_action=None

    @staticmethod
    def _movement_state(field):
        march=field.march(field.me)
        return repr((field.me.get('state'),field.me.get('position'),
                     (march.get('id'),march.get('to')) if march else None))

    def _waiting_action(self,field):
        if not self._pending_action:return None
        command,params,before,when=self._pending_action
        state=field.me.get('state');march=field.march(field.me)
        changed=state in ('die','over','resurrect','watching')
        if command=='war_startmarch':
            changed=changed or (state=='march' and march and point(march.get('to'))==params['target']) or self._arrived(field,params['target'])
        elif command=='war_speedup':
            changed=changed or state!='march' or (march and march.get('id')==params['marchId'] and march.get('endTime',before)<before)
        else:
            building=field.buildings.get(before['buildingId'],{})
            changed=changed or state!='idle' or point(field.me.get('position'))!=before['position']
            changed=changed or attacking(field,before['buildingId'],field.code)
            changed=changed or field.me.get('dC')!=before['digCount'] or field.me.get('aB')!=before['attackCount']
            changed=changed or building.get('belongsLegionId')!=before['owner']
            if command=='war_startbattle':
                enemy=field.roles.get(str(params['targetCodeId']),{})
                changed=changed or enemy.get('state')!='idle'
        if changed:self._pending_action=None;return None
        if time.monotonic()-when>15:
            self._pending_action=(command,params,before,time.monotonic())
            raise GameError('salt_disconnected')
        return '等待上一操作的战场状态同步'

    async def step(self,field):
        if self._uncertain:raise GameError('uncertain')
        action,note=self.decision(field)
        if not action:return note
        if time.monotonic()-self.last_action<self.interval:return '等待操作冷却'
        command,params=action
        redirect=command=='war_startmarch' and field.me.get('state') in ('march','combat')
        self.last_action=time.monotonic()
        if command=='war_speedup':self.last_speed=self.last_action
        try:await self.client.request(command,params)
        except GameError as error:
            if error.kind=='rejected' and command=='war_speedup':
                self.speed=False
                return '金砖加速未成功，已改为普通行军，继续执行盐场行动'
            if self.random_dig and error.kind=='rejected' and command in ('war_startmarch','war_startattackbuilding'):
                if redirect:self._redirect_rejected=(self._movement_state(field),time.monotonic()+5)
                else:self.random_dig.reject()
                return '游戏暂未接受撤离，等待状态更新后重选' if redirect else '此目标暂不可刨，已跳过并寻找附近目标'
            if error.kind in ('uncertain','disconnected','network'):
                self._uncertain=True
                raise GameError('uncertain') from None
            raise
        except (aiohttp.ClientError,OSError,asyncio.TimeoutError):
            self._uncertain=True
            raise GameError('uncertain') from None
        if redirect:
            self._redirect_pending=(self._movement_state(field),time.monotonic());self._redirect_target=params['target']
        else:
            if command=='war_speedup':before=field.march(field.me)['endTime']
            elif command=='war_startmarch':before=None
            else:
                position=point(field.me.get('position'));identifier=key(position);building=field.buildings.get(identifier,{})
                before={'position':position,'buildingId':identifier,'digCount':field.me.get('dC'),'attackCount':field.me.get('aB'),'owner':building.get('belongsLegionId')}
            self._pending_action=(command,params,before,time.monotonic())
        return note+('：请求已响应，等待位置更新' if redirect else '：游戏已响应')

    def destination(self,field):
        if self.random_dig:return self.random_dig.select(field,getattr(self,'_decision_time',None))
        if self.policy['mode']=='direct':return destination(field,self.policy['destination'])
        return super().destination(field)

    def decision(self,field,now=None):
        self._decision_time=server_now(self.client) if now is None else now
        now=self._decision_time
        if field.data.get('state')=='started' and field.data.get('endTime',0)>now:
            pending=self._waiting_action(field)
            if pending:return None,pending
        if self.random_dig and self.random_dig.avoid and field.data.get('state')=='started' and field.data.get('endTime',0)>self._decision_time:
            signature=self._movement_state(field)
            if self._redirect_pending:
                previous,when=self._redirect_pending
                actual=field.march(field.me)
                confirmed=(actual and point(actual.get('to'))==self._redirect_target) or self._arrived(field,self._redirect_target)
                if not confirmed and field.me.get('state') in ('idle','march','combat'):
                    if time.monotonic()-when>15:
                        self._redirect_pending=(previous,time.monotonic())
                        raise GameError('salt_disconnected')
                    return None,'等待撤离行军状态同步'
                self._redirect_pending=None
            if self._redirect_rejected:
                previous,until=self._redirect_rejected
                if signature==previous:return None,'游戏暂未接受撤离，等待角色状态更新'
                self._redirect_rejected=None
            target=self.destination(field);state=field.me.get('state')
            here=point(field.me.get('position'))
            if state=='combat' or (here and attacking(field,key(here),field.code)):
                if here and threatened(field,here):return None,'发现来敌，完成本轮刨地后立即换安全目标，不再续刨'
                return None,'本轮刨地进行中，完成后继续检查安全目标'
            march=field.march(field.me) if state=='march' else None
            actual=point(march.get('to')) if march else point(field.me.get('position'))
            if state in ('march','combat') and target and actual!=target and not home_protected(field,target,self._decision_time):
                return ('war_startmarch',{'battlefieldId':field.id,'target':target}),('避战：无安全刨点，返回本方大本营' if self.random_dig.returning else '避战：离开当前目标，前往安全刨点')
        action,note=super().decision(field,now)
        if self.random_dig and field.data.get('state')=='started' and field.data.get('endTime',0)>self._decision_time:
            if action and action[0]=='war_startmarch':return action,('避战：无安全刨点，返回本方大本营' if self.random_dig.returning else '避战刨地：前往安全目标' if self.random_dig.avoid else '随机刨地：前往附近目标')
            if self.random_dig.returning and not action and field.me.get('state')=='idle':return None,'本方大本营待命，等待安全刨点'
            if not action and field.me.get('state')=='idle' and self.random_dig.target is None:
                return None,'附近暂无可刨目标，等待刷新'
        if action or field.me.get('state')!='idle':return action,note
        now=time.time() if now is None else now
        if field.data.get('state')!='started' or field.data['endTime']<=now:return None,note
        target=self.destination(field)
        if target is None or point(field.me.get('position'))!=target:return None,note
        if home_protected(field,target,now):return None,note
        if attacking(field,key(target),field.code):return None,'已在刨地战斗队列，等待战斗结果'
        if self.policy['attackMode'] in ('building','auto'):
            building=field.buildings[key(target)]
            if (building.get('belongsLegionId')!=field.me.get('legionID')
                    and type(building.get('hP')) is int and building['hP']>0
                    and building.get('protectTime',0)<=now):
                return ('war_startattackbuilding',{'battlefieldId':field.id,'buildingId':key(target)}),'刨地'
        if self.policy['attackMode'] in ('player','auto'):
            enemies=[r for r in field.roles.values() if r.get('state')=='idle'
                and r.get('legionID')!=field.me.get('legionID') and point(r.get('position'))==target
                and type(r.get('codeIdV2')) is int and r.get('type','player')=='player'
                and (field.me.get('group') is None or r.get('group')!=field.me['group'])]
            def order(role):
                value=role.get('power')
                return (value if type(value) in (int,float) and math.isfinite(value) and value>=0 else math.inf,role['codeIdV2'])
            if enemies:
                enemy=min(enemies,key=order)
                return ('war_startbattle',{'battlefieldId':field.id,'targetCodeId':enemy['codeIdV2']}),'点人：'+field.name(enemy)
            return None,'等待此地块的敌方玩家'
        return None,note
