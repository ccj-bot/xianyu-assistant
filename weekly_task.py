"""Account-serialized weekly progress tasks with fresh period-scoped reads."""
from __future__ import annotations
import asyncio
from copy import deepcopy
import json
import math
from pathlib import Path
import time

from game_client import GameError,role_summary
from task_control import WorkflowStopRequested
from rewards_config import verify_runtime_config,packaged_candidate
from weekly_events import plan_weekly_events,verify_weekly_action,weekly_events_view

CONFIG_PATH=Path(__file__).with_name('weekly_event_configs.json')
NAMES={1:'招募周',2:'宝箱周'}
REASONS={'config_missing':'本服材料规则尚未核实','config_not_current':'本服材料规则版本已变化',
    'config_provider_mismatch':'材料规则与游戏端不符','config_server_mismatch':'材料规则与区服不符',
    'state_missing':'当前活动状态不完整','progress_missing':'未取得本期进度',
    'progress_period_missing':'尚不能绑定本期进度','progress_period_mismatch':'进度不属于本期活动',
    'stage_rewards_sync_required':'活动档位奖励状态尚未同步',
    'round_transition_sync_required':'等待活动更新下一轮','event_absent':'当前未开放',
    'event_not_open':'尚未开始','event_ended':'本期已结束','target_complete':'目标轮次已完成',
    'materials_exhausted':'可用材料不足','inventory_incomplete':'材料状态不完整，未继续消耗',
    'inventory_state_missing':'材料数量未提供','inventory_state_invalid':'材料数量格式需核实',
    'box_score_unverified':'本服箱子积分尚未验证','box_score_config_mismatch':'本服箱子积分规则已变化',
    'box_score_period_mismatch':'新一期箱子积分尚未核实','target_rounds_invalid':'目标轮数超出本期范围',
    'server_time_missing':'未取得游戏服务器时间','activity_rules_missing':'当前活动未提供规则',
    'activity_ambiguous':'同类活动不唯一，需选择本期活动','progress_invalid':'当前活动进度需核实'}


def weekly_options(options):
    if type(options) is not dict or set(options)-{'eventTypes','targetRounds','maxActions'}:
        raise ValueError('周活动选项无效')
    types=options.get('eventTypes',[1,2]);rounds=options.get('targetRounds');maximum=options.get('maxActions',5000)
    if (not isinstance(types,list) or not types or len(types)>2
            or any(type(value) is not int or value not in (1,2) for value in types)
            or len(set(types))!=len(types)):
        raise ValueError('请选择招募周或宝箱周')
    if rounds is not None and (type(rounds) is not int or not 1<=rounds<=1000):
        raise ValueError('目标轮数需为1到1000的整数，或本期全部轮次')
    if type(maximum) is not int or not 1<=maximum<=5000:raise ValueError('本次操作批次上限无效')
    return {'eventTypes':list(types),'targetRounds':rounds,'maxActions':maximum}


def candidate_config(store,provider,server_id):
    if provider not in ('cs','wushuang','dream','dianfeng') or type(server_id) is not int or server_id<=0:return None
    saved=store.setting('weeklyConfig:'+provider+':'+str(server_id))
    if saved is not None:
        if (not isinstance(saved,dict) or saved.get('provider')!=provider
                or type(saved.get('serverId')) is not int or saved['serverId']!=server_id):return None
        return deepcopy(saved)
    return packaged_candidate(CONFIG_PATH,provider,server_id)


async def snapshot(runner,job_id,account_id,client,credentials,role_params,expected):
    while True:
        await runner.checkpoint(job_id,account_id)
        revision=runner.control_versions.get(job_id,0)
        role=await client.request('role_getroleinfo',role_params)
        actual=role_summary(role,credentials)
        if (actual['roleId']!=expected['roleId'] or actual.get('serverId')!=expected.get('serverId')):
            raise GameError('role_shape')
        activity=await client.request('activity_get',{})
        await runner.checkpoint(job_id,account_id)
        if revision==runner.control_versions.get(job_id,0):return role,activity,actual,revision


def choices(role_body,events):
    role=role_body.get('role',role_body)
    counts,times=role.get('statistics'),role.get('statisticsTime')
    output=[]
    for event in events:
        earned=event['completedRounds']
        if not earned:continue
        pending=None
        if isinstance(counts,dict) and isinstance(times,dict):
            key='week:act:cr:cnt:'+str(event['type'])
            count,stamp=counts.get(key,0),times.get(key,0)
            if type(count) is int and count>=0 and type(stamp) is int and stamp>=0:
                claimed=count if event['period']['start']<=stamp*1000<event['period']['end'] else 0
                pending=max(0,earned-min(earned,claimed))
        output.append({'type':event['type'],'name':NAMES[event['type']],
                       'completedRounds':earned,'pendingChoiceRounds':pending,
                       'status':'choice_required' if pending else 'unknown' if pending is None else 'claimed'})
    return output


async def wait_cooldown(runner,job_id,account_id,until):
    while time.monotonic()<until:
        await runner.checkpoint(job_id,account_id)
        await asyncio.sleep(min(.5,max(0,until-time.monotonic())))


async def run_weekly(runner,job_id,account_id,client,credentials,role_params,summary,*,execute,options):
    options=weekly_options(options)
    provider=runner.hub.provider(credentials)
    completed=0;attempted=0;requested={};gained={};last_action=None
    next_allowed={'hero_recruit':0,'item_openbox':0}
    cached_snapshot=None
    while True:
        await runner.checkpoint(job_id,account_id)
        if cached_snapshot is not None and cached_snapshot[3]==runner.control_versions.get(job_id,0):
            body,activity,actual,revision=cached_snapshot
            cached_snapshot=None
        else:
            body,activity,actual,revision=await snapshot(runner,job_id,account_id,client,credentials,role_params,summary)
        candidate=candidate_config(runner.store,provider,summary['serverId'])
        config=await verify_runtime_config(candidate,provider,summary['serverId'],client) if execute else candidate
        await runner.checkpoint(job_id,account_id)
        if revision!=runner.control_versions.get(job_id,0):continue
        # Read tasks may show progress and candidate availability, never dispatch actions.
        plan=plan_weekly_events(body,activity,config,provider=provider,
            server_time_ms=client.server_time_ms,expected_role_id=summary['roleId'],
            expected_server_id=summary['serverId'],event_types=options['eventTypes'],target_rounds=options['targetRounds'])
        events=[dict(row,name=NAMES[row['type']]) for row in plan['events']]
        blocked=[{'name':NAMES.get(row.get('type'),'周活动'),'reason':REASONS.get(row['reason'],'当前状态或规则仍需核实'),'code':row['reason']} for row in plan['blocked']]
        skipped=[{'name':NAMES.get(row.get('type'),'周活动'),'reason':REASONS.get(row['reason'],'该项未执行'),'code':row['reason']} for row in plan['skipped']]
        def publish(status):
            value={'observedAt':int(time.time()),'status':status,'events':events,'blocked':blocked,
                   'skipped':skipped,'completedActions':completed,'attemptedActions':attempted,
                   'requestedMaterials':requested,'progressGained':gained,'lastAction':last_action,
                   'roundRewards':choices(body,events),'targetRounds':options['targetRounds']}
            runner.store.set_setting('weekly:'+account_id,weekly_events_view(value))
        publish('running' if execute else 'read')
        if not execute:
            runner.store.mark_account(account_id,'verified',actual)
            runner.item(job_id,account_id,'partial' if blocked else 'done','周活动进度',f'已读取 {len(events)} 项本期活动；未消耗材料')
            return
        if not plan['actions'] or attempted>=options['maxActions']:
            limited=attempted>=options['maxActions'] and bool(plan['actions'])
            pending=any(row['status']!='claimed' for row in choices(body,events))
            status='partial' if blocked or limited or pending or any(row['code']=='materials_exhausted' for row in skipped) else 'done'
            publish(status)
            runner.store.mark_account(account_id,'verified',actual)
            reason='；达到本次操作批次上限' if limited else '；整轮自选奖励待选择' if pending else ''
            runner.item(job_id,account_id,status,'宝箱周与招募周',f'已复核 {completed} 次推进；{len(blocked)} 项待处理'+reason)
            for row in blocked:runner.store.log(job_id,account_id,row['name']+'：'+row['reason'],'warning')
            return
        action=plan['actions'][0]
        if time.monotonic()<next_allowed[action['command']]:
            await wait_cooldown(runner,job_id,account_id,next_allowed[action['command']])
            continue
        await runner.checkpoint(job_id,account_id)
        if revision!=runner.control_versions.get(job_id,0):continue
        label=NAMES[action['type']]
        last_action={'name':label,'materialId':action['before']['itemId'],'number':action['number'],
                     'status':'uncertain','progressBefore':action['before']['event']['progress']}
        attempted+=1
        key=str(action['before']['itemId']);requested[key]=requested.get(key,0)+action['number']
        publish('running')
        runner.item(job_id,account_id,'running',label,f'本次使用 {action["number"]} 个材料；已复核 {completed} 次推进')
        try:
            response=await client.request(action['command'],action['params'])
        except GameError as exc:
            if exc.kind=='rejected':
                last_action['status']='rejected';publish('partial')
                runner.store.log(job_id,account_id,label+'：游戏拒绝请求，已停止本号'+(f'（{exc.code}）' if exc.code is not None else ''),'warning')
                runner.item(job_id,account_id,'partial',label,'游戏拒绝请求，未自动重发')
                return
            publish('uncertain');raise GameError('uncertain') from None
        except Exception:
            publish('uncertain');raise GameError('uncertain') from None
        # All three audited response classes initialize precisely these two
        # optional CD fields to 0. Preserve explicit invalid/null values.
        cooldown=response.get(action['cooldownField'],0) if isinstance(response,dict) else None
        if type(cooldown) not in (int,float) or not math.isfinite(cooldown) or not 0<=cooldown<=3600:
            last_action['reason']='cooldown_invalid'
            publish('uncertain');raise GameError('uncertain')
        last_action.update(cooldownSeconds=cooldown,
            cooldownSource='response' if action['cooldownField'] in response else 'audited_schema_default')
        next_allowed[action['command']]=time.monotonic()+cooldown
        try:
            after,new_activity,after_summary,after_revision=await snapshot(runner,job_id,account_id,client,credentials,role_params,summary)
        except WorkflowStopRequested:
            raise
        except Exception:
            publish('uncertain');raise GameError('uncertain') from None
        verified=verify_weekly_action(action,after,new_activity,provider=provider,
            server_time_ms=client.server_time_ms,expected_role_id=summary['roleId'],expected_server_id=summary['serverId'])
        if not verified['confirmed']:
            last_action['reason']=verified['reason'];publish('uncertain')
            raise GameError('uncertain')
        completed+=1;last_action.update(status='confirmed',progressDelta=verified['progressDelta'])
        cached_snapshot=(after,new_activity,after_summary,after_revision)
        gained[str(action['type'])]=gained.get(str(action['type']),0)+verified['progressDelta']
        publish('running')
        if completed==1 or completed%10==0 or verified.get('crossedRound') or verified.get('targetDone'):
            runner.store.log(job_id,account_id,label+f'：已复核 {completed} 次推进；本次增加 {verified["progressDelta"]}，当前总进度 {verified["progressAfter"]}')
        await asyncio.sleep(.08)
