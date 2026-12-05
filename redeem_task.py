"""Scoped code banks and account-serialized, persistent one-attempt redemption."""
from copy import deepcopy
import asyncio
import time

from game_client import GameError,role_summary
from rewards_task import read_fresh_role
from redeem_codes import (default_codes,normalize_codes,plan_redeem_codes,
                          verify_redeem_code,classify_redeem_error,classify_redeem_response,
                          redeem_platform_type,STOP_STATUSES)

PROVIDERS=('cs','wushuang','dream','dianfeng')
# Local batch pacing; this is not a claim about the game's rate limit.
REDEEM_INTERVAL_SECONDS=0.25
NOTES={'confirmed':'角色兑换记录已复核','already_redeemed':'此号已经兑换',
       'invalid':'兑换码不存在','expired':'兑换码已过期','in_flight':'请求已发起，等待复核',
       'uncertain':'结果待核实，未自动重发','rejected':'此码不可用，已跳过',
       'interrupted':'上次请求已中断，需核实结果','unknown':'状态待核实'}
NOTES['acknowledged']='游戏已返回奖励回执，背包到账未独立复核'


def codebooks(store):
    return {p:normalize_codes(store.setting('redeemCodes:'+p,default_codes(p))) for p in PROVIDERS}


def save_codebook(store,provider,codes):
    if not isinstance(provider,str) or provider not in PROVIDERS or type(codes) is not list:
        raise ValueError('请选择游戏端并提交每行一个兑换码')
    try:normalized=normalize_codes(codes)
    except ValueError:raise ValueError('兑换码格式无效；每端最多200条，每条最多128字，不能含隐藏控制字符') from None
    store.set_setting('redeemCodes:'+provider,normalized)
    return codebooks(store)


async def run_redemptions(runner,job_id,account_id,client,credentials,role_params,summary,options):
    provider=runner.hub.provider(credentials);codes=options['codebooks'][provider]
    platform=redeem_platform_type(provider)
    history=runner.store.setting('redeemHistory:'+account_id,[])
    if not isinstance(history,list):raise GameError('protocol')
    history=deepcopy(history);attempted=0
    def same_scope(row):
        return (row.get('provider')==provider and row.get('roleId')==summary['roleId']
                and type(row.get('serverId')) is int and row['serverId']==summary['serverId'])
    if any(not isinstance(row,dict) or not same_scope(row) for row in history):raise GameError('role_shape')

    def publish(status,blocked=None):
        results=[{k:r[k] for k in ('code','status','note','observedAt','evidenceSource','assetVerified') if k in r}
                 for r in history if r['code'] in codes or r['status'] in ('uncertain','in_flight','rejected','interrupted')]
        runner.store.set_setting('redeemHistory:'+account_id,history)
        runner.store.set_setting('redemptions:'+account_id,{'observedAt':int(time.time()),'status':status,
            'provider':provider,'attemptedActions':attempted,'codeCount':len(codes),
            'results':results,'blocked':blocked or []})

    def record(code,status,*,action=None,error=None,outcome=None):
        row=next((r for r in history if r['code']==code),None)
        if row is None:
            row={'provider':provider,'roleId':summary['roleId'],'serverId':summary['serverId'],'code':code}
            history.append(row)
        row.update(status=status,note=NOTES.get(status,'状态待核实'),observedAt=int(time.time()))
        if action is not None:row['action']=deepcopy(action)
        if error is not None:row['errorCode']=error
        if outcome:
            for key in ('evidenceSource','assetVerified'):
                if key in outcome:row[key]=outcome[key]
        if status in ('confirmed','already_redeemed','invalid','expired','acknowledged'):row.pop('action',None)

    async def fresh():
        body=await read_fresh_role(runner,job_id,account_id,client,role_params)
        actual=role_summary(body,credentials)
        if actual['roleId']!=summary['roleId'] or actual.get('serverId')!=summary['serverId']:raise GameError('role_shape')
        return body,actual

    cached=None
    while True:
        await runner.checkpoint(job_id,account_id)
        if cached is not None and cached[2]==runner.control_versions.get(job_id,0):
            body,actual,_=cached;cached=None
        else:
            body,actual=await fresh()
        revision=runner.control_versions.get(job_id,0)
        # A newly observed marker can resolve an interrupted request without
        # re-sending it. No negative/missing marker authorizes another attempt.
        for row in list(history):
            if (row['status'] in ('in_flight','uncertain','interrupted')
                    and isinstance(row.get('action'),dict) and row['action'].get('code')==row['code']):
                checked=verify_redeem_code(row['action'],body,provider=provider,
                    expected_role_id=summary['roleId'],expected_server_id=summary['serverId'],platform_type=platform)
                if checked['confirmed']:record(row['code'],'confirmed')
        # Each code is independent. A NEW explicit job can handle other codes,
        # while old unresolved/rejected attempts are held and never replayed.
        # A newly unknown write still stops this task immediately below.
        held=[r for r in history if r['status'] in STOP_STATUSES]
        held_codes={r['code'] for r in held}
        prior_blocked=[{'feature':'redeem_code','code':r['code'],
                        'reason':'previous_attempt_unresolved','status':r['status']} for r in held]
        plan=plan_redeem_codes(body,[c for c in codes if c not in held_codes],provider=provider,
            expected_role_id=summary['roleId'],expected_server_id=summary['serverId'],platform_type=platform,
            history=[r for r in history if r['status'] not in STOP_STATUSES])
        for row in plan['skipped']:
            if row['reason']=='role_marker_already_redeemed':record(row['code'],'already_redeemed')
        if plan['blocked'] or not plan['actions']:
            partial=bool(plan['blocked'] or prior_blocked)
            publish('partial' if partial else 'done',plan['blocked']+prior_blocked)
            runner.store.mark_account(account_id,'verified',actual)
            note='当前角色或规则需核对，已停止本号' if plan['blocked'] else '其余兑换码已处理' if prior_blocked else '本端码库为空，已跳过' if not codes else '整轮兑换完成，不可用的码已跳过'
            runner.item(job_id,account_id,'partial' if partial else 'done','兑换码',note)
            return
        await runner.checkpoint(job_id,account_id)
        if revision!=runner.control_versions.get(job_id,0):continue
        action=plan['actions'][0];code=action['code'];attempted+=1
        record(code,'in_flight',action=action);publish('running')
        runner.item(job_id,account_id,'running','兑换码',f'正在处理第 {attempted} 个码：'+code)
        try:
            response=await client.request(action['command'],action['params'])
        except GameError as exc:
            result=classify_redeem_error(exc.kind,exc.code,provider=provider,
                                         error_message=getattr(exc,'redeem_message',None))
            if result.get('requiresFreshRoleAfter') and result['continueBatch']:
                try:await fresh()
                except Exception:
                    record(code,'uncertain',action=action);publish('uncertain');raise GameError('uncertain') from None
            record(code,result['status'],action=action,error=result.get('errorCode'),outcome=result)
            publish('running' if result['continueBatch'] else 'partial' if result['status']=='rejected' else 'uncertain')
            runner.store.log(job_id,account_id,'兑换码 '+code+'：'+NOTES[result['status']],
                             'info' if result['continueBatch'] else 'warning')
            if result['continueBatch']:
                await asyncio.sleep(REDEEM_INTERVAL_SECONDS);continue
            if result['status']=='rejected':
                runner.item(job_id,account_id,'partial','兑换码','游戏拒绝请求，未自动重发');return
            raise GameError('uncertain') from None
        except Exception:
            record(code,'uncertain',action=action);publish('uncertain');raise GameError('uncertain') from None
        try:after,actual=await fresh()
        except Exception:
            record(code,'uncertain',action=action);publish('uncertain');raise GameError('uncertain') from None
        receipt=classify_redeem_response(action,response,provider=provider)
        cached=(after,actual,runner.control_versions.get(job_id,0))
        if receipt['continueBatch']:
            record(code,receipt['status'],outcome=receipt);publish('running')
            runner.store.log(job_id,account_id,'兑换码 '+code+'：'+NOTES[receipt['status']])
            await asyncio.sleep(REDEEM_INTERVAL_SECONDS);continue
        checked=verify_redeem_code(action,after,provider=provider,expected_role_id=summary['roleId'],
            expected_server_id=summary['serverId'],platform_type=platform)
        if not checked['confirmed']:
            record(code,'uncertain',action=action);publish('uncertain');raise GameError('uncertain')
        record(code,'confirmed');publish('running')
        runner.store.log(job_id,account_id,'兑换码 '+code+'：角色兑换记录已复核')
        await asyncio.sleep(REDEEM_INTERVAL_SECONDS)
