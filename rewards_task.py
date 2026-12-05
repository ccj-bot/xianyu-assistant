"""Already-earned reward orchestration using the runner's existing connection.

The runner owns account admission, connection lifetime, concurrency and errors.
These helpers reuse its checkpoint, state store and control revisions; they do
not create a client, refresh a session, schedule work or introduce claim policy.
"""
from __future__ import annotations

import json
import time

from daily_rewards import plan_daily_rewards,verify_claim
from card_rewards import plan_card_rewards,verify_card_reward
from game_client import GameError,role_summary
from rewards_config import packaged_card_candidate,packaged_daily_candidate,verify_runtime_config


LABELS={'signin':'每日签到','daily_points':'日常任务积分',
        'daily_reward':'每日档位奖励','weekly_reward':'每周档位奖励',
        'card_reward':'尊享特权卡福利'}
CARD_NAMES={1:'福利卡',4001:'周卡',4002:'月卡',4003:'终身卡'}
REASONS={'config_missing':'该端当前规则尚未核实','config_not_current':'需更新该端规则',
    'config_table_missing':'该项规则尚未核实','state_missing':'当前角色未提供完整状态',
    'state_invalid':'当前角色状态格式需核实','clock_mismatch':'游戏时间与领奖状态未同步',
    'period_sync_required':'等待游戏完成跨日同步','server_time_missing':'未取得游戏服务器时间',
    'card_ids_unverified':'该端当前卡类型尚未核实','card_id_unverified':'此卡类型尚未核实',
    'already_claimed':'今日已领','already_claimed_current_day':'今日已领',
    'not_owned':'未拥有','expired':'已过期','no_pending_signin':'没有明确待领的签到',
    'signin_cycle_complete':'本轮签到已领完'}


def _key(action):
    return action['command'],json.dumps(action['params'],sort_keys=True)


def _label(entry):
    if entry.get('feature')=='card_reward' and 'cardId' in entry:
        return CARD_NAMES.get(entry['cardId'],'卡 '+str(entry['cardId']))
    if entry.get('command')=='card_claimreward':
        cid=entry['params']['cardId']
        return CARD_NAMES.get(cid,'卡 '+str(cid))
    return LABELS.get(entry['feature'],entry['feature'])


def _view(daily_plan,card_plan,completed,outcomes,body):
    """Store display fields only; never persist a complete role or claim plan."""
    blocked=[{'feature':_label(x),'reason':REASONS.get(x['reason'],'该项状态或规则仍需核实')}
             for plan in (daily_plan,card_plan) for x in plan['blocked']]
    cards=[]
    role=body.get('role',body) if isinstance(body,dict) else {}
    states=role.get('cardTime',{}) if isinstance(role,dict) else {}
    for category in ('actions','skipped','blocked'):
        for entry in card_plan[category]:
            cid=entry.get('cardId') if category!='actions' else entry['params']['cardId']
            if cid is None:continue
            status=('available' if category=='actions' else 'blocked' if category=='blocked'
                    else {'already_claimed':'claimed','not_owned':'not_owned',
                          'expired':'expired'}.get(entry['reason'],'skipped'))
            outcome=outcomes.get(('card_claimreward',json.dumps({'cardId':cid},sort_keys=True)))
            row={'cardId':cid,'name':_label({'feature':'card_reward','cardId':cid}),
                 'status':outcome or status,'confirmedThisRun':outcome=='confirmed'}
            if category!='actions':row['reason']=REASONS.get(entry['reason'],'该项状态或规则仍需核实')
            state=states.get(str(cid),states.get(cid,{})) if isinstance(states,dict) else {}
            for field in ('expireTime','lastClaimTime'):
                if isinstance(state,dict) and type(state.get(field)) is int:row[field]=state[field]
            cards.append(row)
    signin={'name':'每日签到（充值页内签到）'}
    for category in ('actions','skipped','blocked'):
        entry=next((x for x in daily_plan[category] if x['feature']=='signin'),None)
        if entry:
            signin['status']=('available' if category=='actions' else
                              'blocked' if category=='blocked' else
                              'claimed' if entry['reason']=='already_claimed_current_day' else 'skipped')
            if 'reason' in entry:signin['reason']=REASONS.get(entry['reason'],'签到状态待核实')
            break
    if ('system_signinreward','{}') in outcomes:signin['status']=outcomes[('system_signinreward','{}')]
    task_rewards=[]
    task=role.get('dailyTask',{}) if isinstance(role,dict) else {}
    for feature in ('daily_points','daily_reward','weekly_reward'):
        available=sum(x['feature']==feature for x in daily_plan['actions'] if _key(x) not in outcomes)
        blocked_entry=next((x for x in daily_plan['blocked'] if x['feature']==feature),None)
        row={'feature':feature,'name':LABELS[feature],'available':available,
             'status':'blocked' if blocked_entry else 'available' if available else 'idle'}
        points=task.get('weekPoint' if feature=='weekly_reward' else 'dailyPoint') if isinstance(task,dict) else None
        if type(points) is int and points>=0 and feature!='daily_points':row['points']=points
        task_rewards.append(row)
    return {'observedAt':int(time.time()),'completed':completed,'blocked':blocked,'tasks':task_rewards,
            'available':[_label(x) for p in (daily_plan,card_plan) for x in p['actions'] if _key(x) not in outcomes],
            'cards':sorted(cards,key=lambda r:r['cardId']),'signin':signin}


async def read_fresh_role(runner,job_id,account_id,client,role_params):
    while True:
        await runner.checkpoint(job_id,account_id)
        version=runner.control_versions.get(job_id,0)
        body=await client.request('role_getroleinfo',role_params)
        await runner.checkpoint(job_id,account_id)
        if version==runner.control_versions.get(job_id,0):return body


async def run_rewards(runner,job_id,account_id,client,credentials,body,role_params,summary,*,execute=True):
    seen=set();outcomes={};rejections=0;completed=0;last_plan=None;last_card_plan=None
    provider=runner.hub.provider(credentials)
    if provider=='dianfeng':
        await runner.checkpoint(job_id,account_id)
        await client.request('task_checkdailytask',{})
    suffix=provider+':'+str(summary.get('serverId',''))
    candidate=runner.store.setting('dailyConfig:'+suffix)
    if candidate is None:
        candidate=packaged_daily_candidate(provider,summary.get('serverId'))
    card_candidate=runner.store.setting('cardConfig:'+suffix)
    if (card_candidate is None and isinstance(candidate,dict)
            and isinstance(candidate.get('tables'),dict) and 'CardConf' in candidate['tables']):
        card_candidate=candidate
    if card_candidate is None:
        card_candidate=packaged_card_candidate(provider,summary.get('serverId'))
    config_version=None
    cached_body=None
    cached_version=None
    for _ in range(40):
        await runner.checkpoint(job_id,account_id)
        control_version=runner.control_versions.get(job_id,0)
        if config_version!=control_version:
            config=await verify_runtime_config(candidate,provider,summary.get('serverId'),client)
            card_config=(config if card_candidate is not None and card_candidate is candidate else
                         await verify_runtime_config(card_candidate,provider,summary.get('serverId'),client))
            await runner.checkpoint(job_id,account_id)
            if control_version!=runner.control_versions.get(job_id,0):continue
            config_version=control_version
        if cached_body is not None and cached_version==config_version:
            body=cached_body
            cached_body=None
        else:
            body=await runner._rewards_role(job_id,account_id,client,role_params)
        version=runner.control_versions.get(job_id,0)
        if version!=config_version:continue
        current=role_summary(body,credentials)
        if (current['roleId']!=summary['roleId']
                or current.get('serverId')!=summary.get('serverId')):raise GameError('role_shape')
        plan=plan_daily_rewards(body,config,provider=provider,
            server_time_ms=getattr(client,'server_time_ms',None),expected_role_id=summary['roleId'])
        card_plan=plan_card_rewards(body,card_config,provider=provider,
            server_time_ms=getattr(client,'server_time_ms',None),expected_role_id=summary['roleId'])
        last_plan=plan;last_card_plan=card_plan
        actions=[a for p in (plan,card_plan) for a in p['actions'] if _key(a) not in seen]
        def publish():
            runner.store.set_setting('rewards:'+account_id,_view(plan,card_plan,completed,outcomes,body))
        publish()
        if not execute:
            runner.store.mark_account(account_id,'verified',current)
            runner.item(job_id,account_id,'done','福利状态',
                f'已读取签到、卡福利和任务档位；{len(actions)} 项待领取')
            return
        if not actions:break
        action=actions[0];key=_key(action);label=_label(action)
        await runner.checkpoint(job_id,account_id)
        if version!=runner.control_versions.get(job_id,0):
            continue
        runner.item(job_id,account_id,'running',label)
        seen.add(key)
        outcomes[key]='uncertain';publish()
        try:
            await client.request(action['command'],action['params'])
        except Exception as exc:
            if not isinstance(exc,GameError) or exc.kind!='rejected':
                outcomes[key]='uncertain';publish()
                if isinstance(exc,GameError):raise
                raise GameError('uncertain') from None
            rejections+=1
            outcomes[key]='rejected';publish()
            runner.store.log(job_id,account_id,label+'：游戏拒绝了此项请求'+(f'（{exc.code}）' if exc.code is not None else ''),'warning')
            continue
        outcomes[key]='uncertain';publish()
        body=await runner._rewards_role(job_id,account_id,client,role_params)
        current=role_summary(body,credentials)
        if current['roleId']!=summary['roleId']:raise GameError('role_shape')
        verification=(verify_card_reward(action,body,provider=provider,
            server_time_ms=getattr(client,'server_time_ms',None),expected_role_id=summary['roleId'])
            if action['command']=='card_claimreward' else verify_claim(action,body))
        if not verification['confirmed']:raise GameError('uncertain')
        completed+=1
        outcomes[key]='confirmed';publish()
        cached_body=body
        cached_version=runner.control_versions.get(job_id,0)
        runner.store.log(job_id,account_id,label+'：已复读确认领奖状态')
    else:raise GameError('uncertain')
    current=role_summary(body,credentials)
    if current['roleId']!=summary['roleId']:raise GameError('role_shape')
    runner.store.mark_account(account_id,'verified',current)
    blocked=(last_plan['blocked'] if last_plan else [])+(last_card_plan['blocked'] if last_card_plan else [])
    for entry in blocked:
        runner.store.log(job_id,account_id,_label(entry)+'：'+REASONS.get(entry['reason'],'该项状态或规则仍需核实'),'warning')
    signin=_view(last_plan,last_card_plan,completed,outcomes,body).get('signin',{})
    signed='签到今日已领；' if signin.get('status') in ('claimed','confirmed') else ''
    runner.item(job_id,account_id,'partial' if blocked or rejections else 'done','签到与卡福利',
        signed+f'已核对 {completed} 项领奖状态；{len(blocked)} 项待同步或适配，{rejections} 项被拒绝')
