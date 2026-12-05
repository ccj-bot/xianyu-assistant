"""Choose a nearby diggable building from this account's fresh battlefield."""
import math
import random
import re
import time
from salt import point,key


def home_position(field,legion_id):
    legions=field.data.get('legions') or {}
    legion=legions.get(str(legion_id),legions.get(legion_id,{}))
    return point(legion.get('position'))


def home_protected(field,target,now):
    if target is None:return False
    for lid,legion in (field.data.get('legions') or {}).items():
        if str(lid)==str(field.me.get('legionID')) or point(legion.get('position'))!=target:continue
        opened=field.data.get('openTime')
        if type(opened) not in (int,float) or not math.isfinite(opened) or opened<=0:return True
        # Native raw openTime is seconds; tolerate an explicitly millisecond timestamp.
        if opened>=100_000_000_000:opened/=1000
        return now<=opened+1200
    return False


def hostile(field,role):
    code=role.get('codeIdV2')
    if type(code) is not int or code<=0 or role.get('type','player')!='player':return False
    if role.get('state') not in ('idle','march','combat'):return False
    own=field.me.get('legionID');other=role.get('legionID')
    if other is None or str(own)==str(other):return False
    legions=field.data.get('legions') or {}
    ours=legions.get(str(own),{});theirs=legions.get(str(other),{})
    group=field.me.get('group',ours.get('group'));their_group=role.get('group',theirs.get('group'))
    return not (group not in (None,0,'0','') and str(group)==str(their_group))


def threat_points(field):
    """Index arrivals once per snapshot instead of scanning all marches per tile."""
    points=set();enemies={str(r['codeIdV2']):r for r in field.roles.values() if hostile(field,r)}
    marching={str(m.get('codeId')):point(m.get('to')) for m in field.marches}
    for code,role in enemies.items():
        target=marching.get(code) if role.get('state')=='march' else point(role.get('position'))
        if target:points.add(key(target))
    for identifier,building in field.buildings.items():
        members=building.get('memberV2') or {}
        if any(str(c) in enemies and enemies[str(c)].get('state')!='march' for c in members):points.add(identifier)
        if any(str(b.get(side)) in enemies for b in building_battles(field,identifier) for side in ('leftCodeId','rightCodeId')):points.add(identifier)
    return points


def threatened(field,target):
    return key(target) in threat_points(field)


def building_battles(field,identifier):
    battles=field.data.get('battles') or {}
    return [battles[str(bid)] for bid in (field.buildings.get(identifier,{}).get('battleQueue') or {})
            if isinstance(battles.get(str(bid)),dict)]


def attacking(field,identifier,code):
    return any(str(code) in (str(b.get('leftCodeId')),str(b.get('rightCodeId')))
               for b in building_battles(field,identifier))


def building_point(identifier):
    if type(identifier) is not str:return None
    m=re.fullmatch(r'(0|[1-9][0-9]{0,3})_(0|[1-9][0-9]{0,3})',identifier)
    if not m:return None
    return point({'x':int(m[1]),'y':int(m[2])})


def diggable(field,identifier,now):
    b=field.buildings.get(identifier);own=field.me.get('legionID')
    if not isinstance(b,dict) or own is None or building_point(identifier) is None:return False
    owner=b.get('belongsLegionId')
    if type(owner) not in (int,str) or not re.fullmatch(r'-?[0-9]+',str(owner)) or str(owner)==str(own):return False
    hp=b.get('hP');protect=b.get('protectTime',0)
    if type(hp) is not int or hp<=0:return False
    if home_protected(field,building_point(identifier),now):return False
    if type(protect) not in (int,float) or not math.isfinite(protect) or protect>now:return False
    legions=field.data.get('legions') or {}
    ours=legions.get(str(own),{});theirs=legions.get(str(owner),{})
    group=field.me.get('group',ours.get('group'))
    if group not in (None,0,'0','') and str(theirs.get('group'))==str(group):return False
    if theirs.get('state')=='eliminated':return False
    # Native LegionWarBuilding.canAttackBuilding excludes busy defenders and
    # simultaneous attackers from another legion. Missing optional queues do
    # not invent a positive/negative eligibility signal.
    queued=building_battles(field,identifier)
    engaged={str(b.get(side)) for b in queued for side in ('leftCodeId','rightCodeId')}
    for code in (b.get('memberV2') or {}):
        role=field.roles.get(str(code))
        if not role or str(code) in engaged or role.get('state') in ('die','over','resurrect'):continue
        try:npc=int(code)<0
        except (ValueError,TypeError):continue
        if npc or str(role.get('legionID'))==str(owner):
            if role.get('state') in ('idle','watching'):return False
        elif str(role.get('legionID'))!=str(own):return False
    reserved=sum(battle.get('battleType')=='pVB' for battle in queued)
    return hp>reserved


class RandomDigSelector:
    def __init__(self,avoid=False):
        self.avoid=avoid;self.returning=False
        self.target=None;self.skipped={};self.field_id=None;self.candidate_count=0

    def select(self,field,now=None):
        now=time.time() if now is None else now
        if self.field_id!=field.id:
            self.target=None;self.skipped={};self.field_id=field.id
        self.skipped={identifier:until for identifier,until in self.skipped.items() if until>now}
        threats=threat_points(field) if self.avoid else set()
        candidates={identifier:building_point(identifier) for identifier in field.buildings
                    if identifier not in self.skipped and diggable(field,identifier,now)
                    and identifier not in threats}
        self.candidate_count=len(candidates)
        self.returning=False
        here=point(field.me.get('position'))
        if (self.avoid and field.me.get('state')=='combat' and here and key(here) not in threats
                and attacking(field,key(here),field.code)):
            # Our own battle reservation can temporarily consume the last HP.
            # Finish this safe fight instead of treating that reservation as a threat.
            self.target=here;return self.target
        # Finish an existing march rather than submit competing destinations.
        if field.me.get('state')=='march' and not self.avoid:
            march=field.march(field.me);to=point(march.get('to')) if march else None
            self.target=to if to and key(to) in candidates else None
            return self.target
        if self.avoid and field.me.get('state')=='march':
            march=field.march(field.me);to=point(march.get('to')) if march else None
            if to and key(to) in candidates:self.target=to;return self.target
        if field.me.get('state') not in (('idle','march','combat') if self.avoid else ('idle',)):return self.target
        if not here:self.target=None;return None
        if key(here) in candidates:self.target=here;return self.target
        if self.target and key(self.target) in candidates:return self.target
        if not candidates:
            self.returning=self.avoid
            self.target=home_position(field,field.me.get('legionID')) if self.avoid else None
            return self.target
        distance=lambda p:(p['x']-here['x'])**2+(p['y']-here['y'])**2
        nearest=min(distance(p) for p in candidates.values())
        nearby=[p for identifier,p in sorted(candidates.items()) if distance(p)==nearest]
        self.target=dict(random.choice(nearby))
        return self.target

    def reject(self,now=None):
        if self.target:self.skipped[key(self.target)]=(time.time() if now is None else now)+30
        self.target=None
