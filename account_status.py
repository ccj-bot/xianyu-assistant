"""Fresh connection and sign-in summaries without claiming rewards."""
import asyncio
import time
import aiohttp
from daily_rewards import plan_daily_rewards
from game_client import GameError,role_summary
from session_hub import account_session
from storage import verified_identity
from rewards_task import REASONS


def signin_state(body, provider, server_time_ms, summary, config=None):
    plan=plan_daily_rewards(body,config,provider=provider,server_time_ms=server_time_ms,expected_role_id=summary['roleId'])
    for category in ('actions','skipped','blocked'):
        entry=next((e for e in plan[category] if e['feature']=='signin'),None)
        if entry:
            reason=entry.get('reason')
            state='available' if category=='actions' else 'claimed' if reason=='already_claimed_current_day' else 'unavailable' if reason in ('no_pending_signin','signin_cycle_complete') else 'unknown'
            return {'status':state,'reason':REASONS.get(reason,'签到状态暂未读全') if reason else '今日签到待领取'}
    return {'status':'unknown','reason':'签到状态暂未读全'}


async def read_account_status(runner, account_id, *, force=False):
    store=runner.store
    cached=store.setting('accountStatus:'+account_id,{})
    lock=runner.locks.setdefault(account_id,asyncio.Lock())
    if store.busy(account_id) or lock.locked():return {**cached,'state':'busy','note':'当前任务执行中，沿用该号连接状态','checkedAt':cached.get('checkedAt')}
    if not force and cached.get('state')=='connected' and time.time()-cached.get('checkedAt',0)<60:return cached
    async with lock:
        async with runner.limit:
            if store.busy(account_id):return {**cached,'state':'busy','note':'当前任务执行中，状态会随任务更新'}
            account=store.account(account_id)
            credentials=account_session(account['credentials'],account['summary'])
            provider=runner.hub.provider(credentials)
            expected=verified_identity(account['game'],credentials,account['summary']) if account['summary'].get('roleId') else None
            factory=runner.items_factory
            try:
                for attempt in range(2):
                    try:
                        async with runner.warm_sessions.lease(account_id,credentials,factory) as client:
                            body=await client.request('role_getroleinfo',runner.hub.role_params(credentials))
                            summary=role_summary(body,credentials)
                            if expected and not runner._same_identity(expected,verified_identity(account['game'],credentials,summary)):raise GameError('role_shape')
                            candidate=store.setting('dailyConfig:'+provider+':'+str(summary.get('serverId','')))
                            signin=signin_state(body,provider,getattr(client,'server_time_ms',None),summary,candidate)
                            store.mark_account(account_id,'verified',summary)
                            if credentials!=account['credentials']:store.update_session(account_id,credentials)
                            status={'state':'connected','checkedAt':int(time.time()),'note':'刚刚读取游戏角色，连接正常','signin':signin}
                            store.set_setting('accountStatus:'+account_id,status)
                            return status
                    except (GameError,aiohttp.ClientError,OSError,asyncio.TimeoutError) as exc:
                        kind=exc.kind if isinstance(exc,GameError) else 'authentication' if isinstance(exc,aiohttp.WSServerHandshakeError) and exc.status in (401,403) else 'network'
                        if attempt or kind not in ('authentication','disconnected','network'):raise GameError(kind) from None
                        if credentials.get('auth'):credentials=await runner.refresh(credentials)
                raise GameError('network')
            except Exception as exc:
                kind=exc.kind if isinstance(exc,GameError) else 'network'
                note={'authentication':'登录已失效，点击重新连接','role_shape':'角色信息发生变化，请重新登录','network':'暂时连接不上，点击重试','disconnected':'游戏连接已断开，点击重试'}.get(kind,'状态读取失败，点击重试')
                status={'state':'needs_login' if kind=='authentication' else 'error','checkedAt':int(time.time()),'note':note,'signin':{'status':'read_failed','reason':'本次未读到签到状态'}}
                store.set_setting('accountStatus:'+account_id,status)
                if kind=='authentication':store.mark_account(account_id,'needs_login')
                return status
