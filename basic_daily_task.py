"""Existing basic claims, reusable from standalone and per-account workflows."""
from daily_plans import daily_plan
from game_client import GameError,role_summary
import time
import json
from today_summary import day


async def run_basic_daily(runner,job_id,account_id,client,credentials,role_params,summary,*,sleep,only_failed=False):
    failures=0
    steps=daily_plan(runner.hub.provider(credentials))
    previous=runner.store.setting('basicDaily:'+account_id,{})
    identity=lambda command,params:command+':'+json.dumps(params,sort_keys=True)
    prior={r['key']:r for r in previous.get('items',[])} if only_failed and previous.get('observedAt') and day(previous['observedAt'])==day() else {}
    rows=[{**prior.get(identity(command,params),{}),'key':identity(command,params),'label':label,'state':prior.get(identity(command,params),{}).get('state','pending')} for command,label,params in steps]
    def publish(state):runner.store.set_setting('basicDaily:'+account_id,{'jobId':job_id,'observedAt':time.time(),'state':state,'items':rows})
    publish('running')
    for index,(command,label,params) in enumerate(steps):
        row=rows[index]
        if only_failed and row['state']=='done':continue
        await runner.checkpoint(job_id,account_id)
        runner.item(job_id,account_id,'running',label)
        row['state']='running';publish('running')
        try:
            await client.request(command,params)
            row['state']='done';publish('running')
            runner.store.log(job_id,account_id,label+'：游戏已返回成功响应')
        except GameError as exc:
            row['state']='failed';row['code']=exc.code;publish('partial' if exc.kind=='rejected' else 'failed')
            if exc.kind!='rejected':raise
            failures+=1
            runner.store.log(job_id,account_id,label+'：游戏拒绝了此项请求'+
                (f'（{exc.code}）' if exc.code is not None else ''),'warning')
        await sleep(0)
    await runner.checkpoint(job_id,account_id)
    after=role_summary(await client.request('role_getroleinfo',role_params),credentials)
    if summary['roleId']!=after['roleId'] or summary.get('serverId')!=after.get('serverId'):
        raise GameError('role_shape')
    runner.store.mark_account(account_id,'verified',after)
    publish('partial' if failures else 'done')
    runner.item(job_id,account_id,'partial' if failures else 'done','基础领奖',
                f'{len(steps)} 项请求已返回，{failures} 项未成功；任务后角色复核通过')

