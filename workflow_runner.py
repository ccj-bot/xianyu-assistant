"""Run saved workflow steps through their own existing restricted clients."""
import aiohttp
import asyncio

from daily_workflow import execute_workflow,WorkflowStopRequested
from game_client import GameError,role_summary
from assets_task import read_assets
from battle_task import run_battle_read
from item_use import run_items
from rewards_task import run_rewards
from storage import verified_identity
from task_catalog import lookup_task
from weekly_task import run_weekly


async def run_account_workflow(runner,job_id,account_id,credentials,bound,policy_record,*,schedule_ticket=None):
    async def checkpoint():
        await runner.workflow_checkpoint(job_id,account_id)

    async def execute_step(action,options):
        await checkpoint()
        runner.item(job_id,account_id,'running','日常清单',lookup_task(action).title)
        factory={'daily':runner.daily_factory,'daily_rewards':runner.rewards_factory,
                 'assets_read':runner.assets_factory,'items_read':runner.items_factory,
                 'battle_read':runner.battle_factory,
                 'weekly_read':runner.weekly_factory,'weekly_run':runner.weekly_factory}[action]
        started=False
        try:
            account=runner.store.account(account_id)
            role_params=runner.hub.role_params(credentials)
            async with factory(credentials) as client:
                body=await client.request('role_getroleinfo',role_params)
                summary=role_summary(body,credentials)
                actual=verified_identity(account['game'],credentials,summary)
                if bound is None or not runner._same_identity(bound,actual):
                    raise GameError('role_shape')
                runner.store.mark_account(account_id,'verified',summary)
                await checkpoint()
                started=True
                if action=='daily':
                    await runner._basic_daily(job_id,account_id,client,credentials,role_params,summary)
                elif action=='daily_rewards':
                    await run_rewards(runner,job_id,account_id,client,credentials,body,role_params,summary)
                elif action=='assets_read':
                    await read_assets(runner,job_id,account_id,client,credentials,role_params,summary)
                elif action=='items_read':
                    await run_items(runner,job_id,account_id,client,credentials,role_params,summary,
                                    execute=False,options={})
                elif action=='battle_read':
                    await run_battle_read(runner,job_id,account_id,client,credentials,role_params,summary)
                else:
                    await run_weekly(runner,job_id,account_id,client,credentials,role_params,summary,
                                     execute=action=='weekly_run',options=options)
            row=runner.store.rows('SELECT state,note FROM items WHERE job_id=? AND account_id=?',
                                   (job_id,account_id))[0]
            if row['state'] not in ('done','partial','rejected','skipped','uncertain','interrupted','failed','stopped'):
                raise GameError('protocol')
            result={'status':row['state'],'note':row['note']}
            runner.item(job_id,account_id,'running','日常清单',lookup_task(action).title+'已返回')
            return result
        except GameError as exc:
            if exc.kind=='rejected':
                runner.store.log(job_id,account_id,lookup_task(action).title+'：游戏拒绝了此步骤','warning')
                return {'status':'rejected','note':'游戏拒绝了此步骤，继续其他独立步骤'}
            state='uncertain' if started or exc.kind in ('uncertain','disconnected','network','sequence') else 'failed'
            runner.store.mark_account(account_id,'needs_login' if exc.kind=='authentication' else 'failed')
            return {'status':state,'note':'结果待核实，未自动重发' if state=='uncertain' else '连接或角色状态需核实'}
        except (aiohttp.ClientError,OSError,asyncio.TimeoutError):
            runner.store.mark_account(account_id,'failed')
            return {'status':'uncertain' if started else 'failed','note':'连接中断，未自动重发'}

    result=await execute_workflow(runner.store,account_id,run_id=job_id,
        execute_step=execute_step,checkpoint=checkpoint,policy_record=policy_record,schedule_ticket=schedule_ticket)
    state=result.get('state','failed')
    steps=result.get('steps',[])
    completed=sum(row.get('status') in ('done','partial','rejected','skipped') for row in steps)
    note=(f'已处理 {completed}/{len(steps)} 个清单步骤；'+
          ('结果待核实，已停止后续步骤' if state=='uncertain' else
           '有步骤未全部完成，请展开查看' if state=='partial' else
           '已按本号清单处理' if state=='done' else '已停止后续步骤'))
    runner.item(job_id,account_id,state,'日常清单',note)
    return result
