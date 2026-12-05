"""Save the next salt policy for a provider's single-club account group."""
import asyncio
from storage import now
from club import validate_target
from salt_actions import policy


async def configure_salt_group(runner,provider,group,data):
    games={'cs':'创世','dream':'梦想','dianfeng':'巅峰'}
    if provider not in games or not isinstance(group,str) or not group.strip():raise ValueError('请选择一个盐场俱乐部分组')
    accounts=[a for a in runner.store.accounts() if a['game']==games[provider] and a['group_name']==group]
    if not accounts:raise ValueError('这个分组没有账号')
    refresh_only=data.get('refreshOnly',False)
    if type(refresh_only) is not bool:raise ValueError('读取选项无效')
    behavior=None if refresh_only else policy(data)
    if not refresh_only and type(data.get('speed')) is not bool:raise ValueError('请选择加速设置')
    failures=[];rosters={}
    async def read(account):
        aid=account['id'];cached=runner.store.setting('club:'+aid)
        if cached and (not refresh_only or runner.store.busy(aid)):rosters[aid]=cached;return
        try:rosters[aid]=await runner.read_club(aid)
        except Exception:failures.append({'accountId':aid,'label':account['label'],'note':'名单读取失败，请检查连接或俱乐部'})
    await asyncio.gather(*(read(a) for a in accounts))
    legion_ids={str(r.get('legionId')) for r in rosters.values() if r.get('legionId')}
    if len(legion_ids)>1:raise ValueError('本组包含多个俱乐部，请先将同一俱乐部的账号放到同一个组')
    if refresh_only:return {'clubs':rosters,'savedAccountIds':[],'failed':failures,'skipped':[]}
    saved={};skipped=[]
    for account in accounts:
        aid=account['id'];roster=rosters.get(aid)
        if not roster:continue
        own=account.get('summary',{}).get('roleId');direct=behavior['mode'] in ('direct','random','avoid')
        target=own if direct else data.get('leaderRoleId')
        if not direct and str(target)==str(own):
            skipped.append({'accountId':aid,'label':account['label'],'note':'该号是跟随目标，保留它原来的配置'});continue
        try:
            member=validate_target(roster,target,account_id=aid,own_role_id=own,legion_id=roster['legionId'],allow_self=direct,max_age=None)
            saved[aid]={'accountId':aid,'ownRoleId':own,'legionId':roster['legionId'],
                        'leaderRoleId':member['roleId'],'leaderName':member['name'],'speed':data['speed'],'savedAt':now(),**behavior}
        except Exception:failures.append({'accountId':aid,'label':account['label'],'note':'目标成员或本号俱乐部信息需要更新'})
    with runner.store.db:
        for aid,follow in saved.items():runner.store.set_setting('follow:'+aid,follow)
    return {'clubs':rosters,'follows':saved,'savedAccountIds':list(saved),'failed':failures,'skipped':skipped}
