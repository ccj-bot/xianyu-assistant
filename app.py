from __future__ import annotations
import argparse
import asyncio
import contextlib
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import aiohttp
from aiohttp import web

from game_client import GameError,role_summary
from jobs import Runner,ERRORS
from account_status import read_account_status
from today_summary import today_summaries,load_basic_daily
from salt_group_settings import configure_salt_group
from arena_guard import configure_guard,public_guard
from session_hub import SessionHub
from club import validate_target
from feature_catalog import feature_catalog,STATUS_LABELS
from storage import Store,now,validate_account_metadata,ACCOUNT_METADATA_PREFIX
from task_catalog import task_capabilities
from refine_service import refine_states,save_refine_rule
from refine_rules import RefinePolicyError
from redeem_task import codebooks,save_codebook
from daily_workflow import load_policy,load_runs,save_policies,normalize_policy,public_policy
from provider_scope import provider_arg,check_request,project_state,account_ids,GAMES
from lineup_service import (lineup_view,save_lineup_preview,valid_previews,
                            compare_lineup_preview,delete_lineup_preview)
from onboarding_service import OnboardingService
from onboarding_routes import mount_onboarding_routes
from dream_farm import configure as configure_farm,public_flow
from dream_farm_registration import create_batch,public_batch
from dream_farm_stats import region_stats

ROOT=Path(__file__).resolve().parent


def make_app(data_dir,allowed_peers,allowed_hosts,*,store=None,runner_factory=Runner,session_hub=None):
    store=store or Store(data_dir)
    hub=session_hub or SessionHub()
    login=hub.cs_login
    runner=runner_factory(store,session_hub=hub)

    @web.middleware
    async def protection(request,handler):
        if request.remote not in allowed_peers or request.host not in allowed_hosts:
            raise web.HTTPForbidden(text='仅允许配置的 Tailscale 设备访问')
        if request.method not in ('GET','HEAD'):
            if request.headers.get('Content-Type','').split(';')[0]!='application/json':
                raise web.HTTPUnsupportedMediaType()
            origin=request.headers.get('Origin')
            if origin and origin not in {'http://'+host for host in allowed_hosts}:
                raise web.HTTPForbidden()
            if request.headers.get('Sec-Fetch-Site') not in (None,'same-origin','none'):
                raise web.HTTPForbidden()
        try:
            provider=provider_arg(request)
            if provider and request.path.startswith('/api/'):
                data=await request.json() if request.can_read_body and request.method not in ('GET','HEAD') else None
                check_request(store,request,provider,data)
            response=await handler(request)
        except web.HTTPException:
            raise
        except (ValueError,sqlite3.IntegrityError) as exc:
            # sqlite errors may contain data; use controlled validation messages.
            message=str(exc) if type(exc) is ValueError else '账号已存在，请更新原账号'
            response=web.json_response({'error':message},status=400)
        except Exception as exc:
            kind=exc.kind if isinstance(exc,GameError) else 'network' if isinstance(exc,(aiohttp.ClientError,OSError,asyncio.TimeoutError)) else 'protocol'
            message='登录未通过，请检查账号密码并刷新验证码' if kind=='login_rejected' else ERRORS.get(kind,'请求未完成，请核查连接信息')
            response=web.json_response({'error':message},status=400)
        response.headers.update({'Cache-Control':'no-store','X-Content-Type-Options':'nosniff',
             'Referrer-Policy':'no-referrer','X-Frame-Options':'DENY',
             'Content-Security-Policy':"default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"})
        return response

    app=web.Application(middlewares=[protection],client_max_size=48000)
    app['store']=store;app['runner']=runner;app['login']=login;app['session_hub']=hub

    async def index(request):
        if request.match_info.get('page_provider') not in (None,*GAMES):raise web.HTTPNotFound()
        return web.FileResponse(ROOT/'static'/'index.html')
    async def features(request):
        rows=feature_catalog();provider=provider_arg(request)
        if provider:
            for row in rows:
                status=row['provider_status'].get(provider,'planned')
                row.update(provider_status={provider:status},providers=[provider],games=[GAMES[provider]],
                    available_providers=[p for p in row['available_providers'] if p==provider],
                    status=status,status_label=STATUS_LABELS[status])
                row['available']=bool(row['available_providers'])
        return web.json_response({'features':rows})
    async def health(request):
        provider=provider_arg(request)
        query="SELECT COUNT(*) AS count,MAX(CASE WHEN state='verified' THEN 1 ELSE 0 END) AS verified FROM accounts"
        row=store.rows(query+(' WHERE game=?' if provider else ''),(GAMES[provider],) if provider else ())[0]
        return web.json_response({'ok':True,'version':'0.9.42','accounts':row['count'],'game_connection_verified':bool(row['verified'])})

    def workflow_state(accounts=None):
        policies={};runs={}
        for account in (store.accounts() if accounts is None else accounts):
            account_id=account['id']
            if account['game'] not in ('创世','无双','梦想','巅峰'):continue
            try:
                # Display saved configuration without opening/decrypting a session.
                # Binding is authoritatively rechecked when saving or queuing work.
                record=store.setting('dailyWorkflow:'+account_id)
                if record is None:
                    record={'accountId':account_id,'configured':False,'policy':normalize_policy()}
                policies[account_id]=public_policy(record)
            except ValueError:
                policies[account_id]={'accountId':account_id,'configured':False,
                    'policy':normalize_policy(),'error':'请验证连接或重新保存本号清单'}
            history=load_runs(store,account_id)
            if history:runs[account_id]=history
        return {'policies':policies,'runs':runs}
    async def state(_):
        provider=provider_arg(_)
        requested=_.query.getall('accountId',[]) if _ is not None else []
        if requested and (not provider or len(requested)!=1):raise ValueError('请选择一个本端账号')
        account_id=requested[0] if requested else None
        view=_.query.get('view','full') if _ is not None else 'full'
        if view not in ('full','compact'):raise ValueError('状态视图无效')
        accounts=[a for a in store.accounts() if not provider or a['game']==GAMES[provider]]
        directory=[{key:a[key] for key in ('id','label','group_name')} for a in accounts] if account_id else []
        if account_id:
            accounts=[a for a in accounts if a['id']==account_id]
            if not accounts:raise ValueError('账号不存在或不属于当前游戏端')
        workflow=workflow_state(accounts)
        jobs=(store.rows('SELECT * FROM jobs WHERE id IN (SELECT job_id FROM items WHERE account_id=?) ORDER BY created_at DESC LIMIT 30',(account_id,))
              if account_id else store.rows("SELECT * FROM jobs WHERE state IN ('queued','running','paused') OR id IN (SELECT id FROM jobs ORDER BY created_at DESC LIMIT 30) ORDER BY created_at DESC"))
        for job in jobs:
            job['items']=store.rows('SELECT items.*,accounts.label FROM items LEFT JOIN accounts ON accounts.id=items.account_id WHERE job_id=?',(job['id'],))
        payload={'accounts':accounts,'jobs':jobs,
            'events':store.rows('SELECT events.*,accounts.label FROM events LEFT JOIN accounts ON accounts.id=events.account_id ORDER BY events.id DESC LIMIT 150'),
            'schedule':store.setting('schedule',{'enabled':False,'time':'08:05','group':'全部'}),
            'salt':{a['id']:value for a in accounts if (value:=store.setting('salt:'+a['id']))},
            'clubs':{a['id']:value for a in accounts if (value:=store.setting('club:'+a['id']))},
            'follows':{a['id']:value for a in accounts if (value:=store.setting('follow:'+a['id']))},
            'accountStatus':{a['id']:value for a in accounts if (value:=store.setting('accountStatus:'+a['id']))},
            'saltConnections':{a['id']:value for a in accounts if (value:=store.setting('saltConnection:'+a['id']))},
            'rewards':{a['id']:value for a in accounts if (value:=store.setting('rewards:'+a['id']))},
            'basicDaily':load_basic_daily(store,accounts),
            'weekly':{a['id']:value for a in accounts if (value:=store.setting('weekly:'+a['id']))},
            'roundRewards':{a['id']:value for a in accounts if (value:=store.setting('roundRewards:'+a['id']))},
            'itemUse':{a['id']:value for a in accounts if (value:=store.setting('itemUse:'+a['id']))},
            'battle':{a['id']:value for a in accounts if (value:=store.setting('battle:'+a['id']))},
            'arenaRuns':{a['id']:value for a in accounts if (value:=store.setting('arenaRun:'+a['id']))},
            'arenaGuards':{a['id']:public_guard(value) for a in accounts if (value:=store.setting('arenaGuard:'+a['id']))},
            'growthRuns':{a['id']:value for a in accounts if (value:=store.setting('growth:'+a['id']))},
            'mainlineRuns':{a['id']:value for a in accounts if (value:=store.setting('mainline:'+a['id']))},
            'bootstrapRuns':{a['id']:value for a in accounts if (value:=store.setting('bootstrap:'+a['id']))},
            'dreamFarms':{a['id']:public_flow(value) for a in accounts if (value:=store.setting('dreamFarm:'+a['id']))},
            'cultivationRuns':{a['id']:value for a in accounts if (value:=store.setting('cultivation:'+a['id']))},
            'redeemCodes':codebooks(store),
            'dailyWorkflows':workflow['policies'],'workflowRuns':workflow['runs'],
            'redemptions':{a['id']:value for a in accounts if (value:=store.setting('redemptions:'+a['id']))},
            'tasks':task_capabilities(),
            'capabilities':{'daily':'创世、无双、梦想基础领奖试运行','salt':'创世、梦想、巅峰逐号设置跟随与金砖加速','peach':'只读适配，未开放任务','flag':'只读适配，未开放任务',
                'providers':{provider:{'game':game,'login':True,
                    'registration':OnboardingService.capabilities(provider)['registration'],
                    **{task['action']:True for task in task_capabilities(provider)},
                    'salt':provider in ('cs','dream','dianfeng')} for provider,game in [('cs','创世'),('wushuang','无双'),('dream','梦想'),('dianfeng','巅峰')]}}}
        payload['todaySummary']=today_summaries(accounts,payload)
        if provider=='dream':
            payload['dreamFarmBatches']=[public_batch(json.loads(r['value'])) for r in store.rows("SELECT value FROM settings WHERE key LIKE 'dreamFarmBatch:%'")]
            if not account_id:payload['dreamFarmRegions']=region_stats(store,accounts)
        if view=='full':
            payload['growthStates']={a['id']:value for a in accounts if (value:=store.setting('growthState:'+a['id']))}
            payload['assets']={a['id']:value for a in accounts if (value:=store.setting('assets:'+a['id']))}
            payload['lineups']={a['id']:value for a in accounts if (value:=valid_previews(store,a))}
            payload['refineRules']={a['id']:refine_states(store,a['id']) for a in accounts if store.setting('refineRules:'+a['id'])}
        if provider:
            payload['schedule']=store.setting('schedule:'+provider,store.setting('schedule',{'enabled':False,'time':'08:05','group':'全部'}))
            payload['accountGroups']=account_groups(provider,directory if account_id else accounts)
        if provider and account_id:
            payload['accountDirectory']=directory
        response=web.json_response(project_state(payload,provider,account_id))
        tag='"'+hashlib.sha256(response.body).hexdigest()+'"'
        if _ is not None and _.headers.get('If-None-Match')==tag:
            return web.Response(status=304,headers={'ETag':tag})
        response.headers['ETag']=tag
        if len(response.body)>8192:response.enable_compression()
        return response

    def names(data):
        if type(data) is not dict:raise ValueError('账号信息格式无效')
        return validate_account_metadata(data.get('label'),data.get('group','默认分组'))

    async def edit_account(request):
        data=await request.json()
        if type(data) is not dict or set(data)!={'label','group'}:
            raise ValueError('只可编辑账号备注和分组')
        account_id=request.match_info['id']
        account=store.update_account_metadata(account_id,data['label'],data['group'])
        store.log(None,account_id,'已更新账号备注和分组')
        return web.json_response({'account':account})

    async def edit_account_groups(request):
        if not provider_arg(request):raise ValueError('请进入对应游戏端后分组')
        data=await request.json()
        if type(data) is not dict or set(data)!={'accountIds','group'}:
            raise ValueError('请指定账号和分组')
        accounts=store.update_account_groups(data['accountIds'],data['group'])
        for account in accounts: store.log(None,account['id'],'已批量移入分组：'+account['group_name'])
        return web.json_response({'accounts':accounts})

    def account_groups(provider,accounts=None):
        rows=store.accounts() if accounts is None else accounts
        return sorted({'默认分组',*store.setting('accountGroups:'+provider,[]),
                       *(a['group_name'] for a in rows if a.get('game',GAMES[provider])==GAMES[provider])})

    async def add_account_group(request):
        provider=provider_arg(request)
        if not provider:raise ValueError('请进入对应游戏端添加分组')
        data=await request.json()
        if type(data) is not dict or set(data)!={'name'}:raise ValueError('请填写分组名称')
        _,name=validate_account_metadata('分组',data['name'])
        groups=account_groups(provider)
        if name not in groups:groups.append(name)
        store.set_setting('accountGroups:'+provider,sorted(groups))
        return web.json_response({'groups':sorted(groups)})

    async def refine_save(request):
        data=await request.json()
        if type(data) is not dict or set(data)!={'accountId','policy'} or not isinstance(data['accountId'],str):
            raise ValueError('请指定账号及此件装备的洗练目标')
        try:
            result=save_refine_rule(store,data['accountId'],data['policy'])
        except RefinePolicyError as exc:
            messages={'attempt_limit_invalid':'次数上限需为1到10000的整数',
                'material_budget_invalid':'请填写有效的材料预算',
                'lock_material_budget_invalid':'锁定材料预算需为0或正整数，0表示不消耗锁定材料',
                'lock_material_budget_required':'自动锁定需单独填写锁定材料预算，0表示不消耗锁定材料',
                'auto_lock_invalid':'请选择是否自动锁定命中的目标词条',
                'delay_invalid':'操作间隔需为0到10000毫秒的整数',
                'minimum_ratio_invalid':'词条数值比例需为1到100之间的数值',
                'duplicate_attribute_target':'同一属性请合并条数，不要重复添加',
                'target_slots_exceed_five':'目标总条数不能超过5条',
                'locks_must_be_preserved':'当前必须保留已锁定词条',
                'minimum_color_invalid':'请选择白色到红色的最低品质，或填写数值比例后选择不限品质',
                'targets_invalid':'请设置1到5组目标属性'}
            raise ValueError(messages.get(exc.code,'洗练目标格式无效，请检查武将、部位、属性及上限')) from None
        return web.json_response(result)

    async def save(request):
        data=await request.json();label,group=names(data)
        game=data.get('game')
        providers={'创世':'cs','无双':'wushuang','梦想':'dream','巅峰':'dianfeng'}
        if game not in providers:raise ValueError('请选择游戏服')
        credentials,fingerprint=hub.prepare_session(data,providers[game])
        account_id=store.save_account(label,game,group,credentials,fingerprint)
        return web.json_response({'id':account_id})

    async def lineups_get(request):
        account_id=request.query.get('accountId','')
        return web.json_response(lineup_view(store,account_id))

    async def lineups_preview_save(request):
        data=await request.json()
        if type(data) is not dict or set(data)!={'accountId','index','name'}:
            raise ValueError('请指定账号、阵容编号和预览名称')
        account_id=data.get('accountId')
        result=save_lineup_preview(store,account_id,name=data['name'],index=data['index'])
        return web.json_response(result)

    async def lineups_compare(request):
        raw=request.query.get('index','')
        if raw not in ('1','2','3','4','5'):
            raise ValueError('阵容编号需为1到5')
        result=compare_lineup_preview(store,request.query.get('accountId',''),index=int(raw))
        return web.json_response(result)

    async def lineups_preview_delete(request):
        data=await request.json()
        if type(data) is not dict or set(data)!={'accountId','index'}:
            raise ValueError('请指定账号和阵容编号')
        return web.json_response(delete_lineup_preview(store,data['accountId'],index=data['index']))

    async def delete(request):
        account_id=request.match_info['id']
        if store.busy(account_id):raise ValueError('请先停止此账号的任务')
        if hasattr(runner,'warm_sessions'):await runner.warm_sessions.drop(account_id)
        store.execute('DELETE FROM accounts WHERE id=?',(account_id,))
        prefixes=('growth:','growthRead:','growthAttempt:','growthReadAttempt:','growthState:','growthBefore:','club:','follow:','salt:','saltConnection:','accountStatus:','rewards:','assets:','lineupPreview:','refineRules:',
                  'weekly:','redemptions:','redeemHistory:','dailyWorkflow:','workflowRuns:',
                  'workflowSchedule:','battle:','arenaRun:','arenaAttempt:','arenaGuard:','mainline:',
                  'mainlineAttempt:','bootstrap:','bootstrapAttempt:','cultivation:','cultivationAttempt:','legacyDrawLedger:','roundRewards:',
                  'roundRewardHistory:','itemUse:','itemUseHistory:','dreamFarm:','dreamNative:','dreamFlowAction:','dreamFlowActionAttempt:')
        keys=tuple(prefix+account_id for prefix in prefixes)+(ACCOUNT_METADATA_PREFIX+account_id,)
        store.execute('DELETE FROM settings WHERE key IN ('+','.join('?' for _ in keys)+')',keys)
        if store.rows("SELECT name FROM sqlite_master WHERE type='table' AND name='dream_farm_secrets'"):
            store.execute('DELETE FROM dream_farm_secrets WHERE account_id=?',(account_id,))
        for prefix in ('workflowScheduleDay:'+account_id+':','workflowRunClaim:'+account_id+':','dreamFlowJournal:'+account_id+':'):
            store.execute('DELETE FROM settings WHERE substr(key,1,?)=?',(len(prefix),prefix))
        return web.json_response({'ok':True})

    async def captcha(_):return web.json_response(await login.captcha())
    async def register_login(label,group,credentials,provider):
        credentials,_=hub.prepare_session(credentials,provider)
        async with hub.client(credentials) as client:
            body=await client.request('role_getroleinfo',hub.role_params(credentials))
            summary=role_summary(body,credentials)
        if summary.get('serverId') is not None:credentials['serverId']=summary['serverId']
        account_id=store.save_verified_account(label,{'cs':'创世','wushuang':'无双','dream':'梦想','dianfeng':'巅峰'}[provider],
            group,credentials,summary)
        return {'id':account_id,'job_id':runner.record_probe(account_id)}

    async def normal_login(request):
        data=await request.json();label,group=names(data)
        server=data.get('serverId')
        if server not in (None,''):
            try:server=int(server)
            except (TypeError,ValueError):raise ValueError('区服 ID 必须为数字')
            if not 0<server<10000000:raise ValueError('区服 ID 无效')
        else:server=None
        credentials=await login.login(str(data.get('username','')).strip(),str(data.get('password','')),
                  str(data.get('ticket','')),str(data.get('captcha','')).strip(),server)
        return web.json_response(await register_login(label,group,credentials,'cs'))

    async def regions(request):
        provider=request.query.get('provider')
        if provider=='wushuang':
            result=await hub.wushuang_login.discover()
            rows=[{'id':zone['id'],'name':zone['name']} for zone in result['zones']]
        elif provider=='dream':
            result=await hub.dream_login.discover()
            rows=[{'id':row['regionId'],'name':str(row.get('groupName') or '')+' · '+str(row['serverName'])}
                  for row in result['regions']]
        elif provider=='dianfeng':
            result=await hub.dianfeng_login.discover()
            return web.json_response({'provider':provider,'regions':[],'automaticRegion':True,
                'clientVersion':result['clientVersion'],'accepted':result['accepted']})
        else:raise ValueError('请选择已支持的游戏端')
        return web.json_response({'provider':provider,'regions':rows})

    async def provider_login(request):
        provider=request.match_info['provider']
        if provider not in ('wushuang','dream','dianfeng'):raise web.HTTPNotFound()
        data=await request.json();label,group=names(data)
        username=str(data.get('username','')).strip();password=str(data.get('password',''))
        if provider=='wushuang':
            requested=data.get('serverId')
            if requested in (None,''):requested=None
            credentials=await hub.wushuang_login.login(username,password,data.get('zoneId'),requested)
        elif provider=='dream':
            credentials=await hub.dream_login.login(username,password,data.get('regionId'))
        else:
            server=data.get('serverId')
            role=data.get('roleId')
            kwargs={} if role in (None,'') else {'role_id':role}
            credentials=await hub.dianfeng_login.login(username,password,None if server in (None,'') else server,**kwargs)
        return web.json_response(await register_login(label,group,credentials,provider))

    async def dianfeng_roles(request):
        data=await request.json()
        if type(data) is not dict or set(data)!={'username','password'}:raise ValueError('请填写巅峰账号和密码后读取已有角色')
        return web.json_response(await hub.dianfeng_login.discover_roles(data['username'],data['password']))

    def club_state(account_id):
        account=next((a for a in store.accounts() if a['id']==account_id),None)
        if not account:raise ValueError('账号不存在')
        if account['game'] not in ('创世','梦想','巅峰'):raise ValueError('俱乐部跟随支持创世、梦想和巅峰')
        return {'club':store.setting('club:'+account_id),'follow':store.setting('follow:'+account_id)}

    async def club_get(request):return web.json_response(club_state(request.query.get('accountId')))
    async def club_refresh(request):
        data=await request.json();account_id=data.get('accountId')
        await runner.read_club(account_id)
        return web.json_response(club_state(account_id))

    async def follow_save(request):
        data=await request.json();account_id=data.get('accountId')
        account=next((a for a in store.accounts() if a['id']==account_id),None)
        if not account:raise ValueError('账号不存在')
        if account['game'] not in ('创世','梦想','巅峰') or account['state']!='verified':raise ValueError('请先验证创世、梦想或巅峰账号')
        if store.busy(account_id):raise ValueError('请先停止此账号的任务再更改跟随设置')
        if type(data.get('speed')) is not bool:raise ValueError('请选择是否使用金砖加速')
        from salt_actions import policy as salt_policy
        behavior=salt_policy(data)
        roster=store.setting('club:'+account_id)
        if behavior['mode'] in ('random','avoid') and not roster:roster=await runner.read_club(account_id)
        direct=behavior['mode'] in ('direct','random','avoid')
        member=validate_target(roster,account['summary'].get('roleId') if direct else data.get('leaderRoleId'),account_id=account_id,
            own_role_id=account['summary'].get('roleId'),legion_id=(roster['legionId'] if behavior['mode'] in ('random','avoid') else data.get('legionId')),allow_self=direct)
        follow={'accountId':account_id,'ownRoleId':account['summary']['roleId'],
                'legionId':roster['legionId'],'leaderRoleId':member['roleId'],'leaderName':member['name'],
                'speed':data['speed'],'savedAt':now(),**behavior}
        store.set_setting('follow:'+account_id,follow)
        store.log(None,account_id,'已单独保存盐场配置：'+(('避战刨地' if behavior['mode']=='avoid' else '随机刨地') if behavior['mode'] in ('random','avoid') else behavior['destination'] if direct else member['name']))
        return web.json_response({'club':roster,'follow':follow})

    async def group_follow_save(request):
        data=await request.json()
        if type(data) is not dict:raise ValueError('分组配置格式无效')
        return web.json_response(await configure_salt_group(runner,provider_arg(request),data.get('group'),data))

    def scoped_codebooks(request):
        rows=codebooks(store);provider=provider_arg(request)
        return {provider:rows.get(provider,[])} if provider else rows
    async def redeem_get(request):return web.json_response({'codes':scoped_codebooks(request)})
    async def redeem_save(request):
        data=await request.json()
        if type(data) is not dict or set(data)!={'provider','codes'}:raise ValueError('兑换码保存参数无效')
        save_codebook(store,data['provider'],data['codes'])
        return web.json_response({'codes':scoped_codebooks(request)})

    def scoped_workflows(request):
        value=workflow_state();provider=provider_arg(request)
        if provider:
            ids=account_ids(store,provider)
            value={key:{k:v for k,v in rows.items() if k in ids} for key,rows in value.items()}
        return value
    async def workflows_get(request):return web.json_response(scoped_workflows(request))

    async def workflows_save(request):
        data=await request.json()
        if type(data) is not dict or set(data)!={'accountIds','policy'}:
            raise ValueError('请指定账号和日常清单设置')
        save_policies(store,data['accountIds'],data['policy'])
        for account_id in data['accountIds']:
            store.log(None,account_id,'已保存本号日常清单与独立定时设置')
        return web.json_response(scoped_workflows(request))

    async def arena_guard_save(request):
        data=await request.json()
        if type(data) is not dict or not {'accountIds','action'} <= set(data) or set(data)-{'accountIds','action','policy'}:
            raise ValueError('请指定账号和竞技场守榜操作')
        records=configure_guard(runner,data['accountIds'],data['action'],data.get('policy'))
        return web.json_response({'arenaGuards':records})

    async def create_job(request):
        data=await request.json()
        if type(data.get('enqueue',False)) is not bool:raise ValueError('排队选项无效')
        queue={'enqueue':True} if data.get('enqueue') else {}
        return web.json_response({'id':runner.create(data.get('action'),data.get('accounts'),data.get('options'),**queue)})
    async def account_status(request):
        if not provider_arg(request):raise ValueError('请进入账号所在游戏端')
        data=await request.json()
        if type(data) is not dict or set(data)-{'accountId','force'} or not isinstance(data.get('accountId'),str) or type(data.get('force',False)) is not bool:raise ValueError('请选择账号后读取状态')
        status=await read_account_status(runner,data['accountId'],force=data.get('force',False))
        return web.json_response({'accountId':data['accountId'],'status':status})
    async def create_task(request):
        data=await request.json()
        if type(data.get('enqueue',False)) is not bool:raise ValueError('排队选项无效')
        queue={'enqueue':True} if data.get('enqueue') else {}
        return web.json_response({'id':runner.create(data.get('kind'),data.get('accountIds'),data.get('options'),**queue)})
    async def control_job(request):
        data=await request.json();runner.control(request.match_info['id'],data.get('control'))
        return web.json_response({'ok':True})
    async def schedule(request):
        data=await request.json()
        if type(data.get('enabled')) is not bool or not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d',str(data.get('time',''))):
            raise ValueError('请填写有效的每天执行时间')
        group=data.get('group');provider=provider_arg(request)
        if group!='全部' and group not in {x['group_name'] for x in store.accounts() if not provider or x['game']==GAMES[provider]}:raise ValueError('分组不存在')
        store.set_setting('schedule:'+provider if provider else 'schedule',{'enabled':data['enabled'],'time':data['time'],'group':group})
        return web.json_response({'ok':True})

    app.router.add_get('/',index);app.router.add_get('/api/health',health)
    app.router.add_get('/game/{page_provider}',index)
    app.router.add_get('/api/features',features)
    app.router.add_get('/api/redeem-codes',redeem_get);app.router.add_post('/api/redeem-codes',redeem_save)
    app.router.add_get('/api/workflows',workflows_get);app.router.add_post('/api/workflows',workflows_save)
    async def dream_farm_control(request):
        if provider_arg(request)!='dream':raise ValueError('请在梦想页面启动全流程')
        data=await request.json()
        if not isinstance(data,dict) or set(data)!={'accounts','action'}:raise ValueError('请指定账号和操作')
        return web.json_response({'dreamFarms':configure_farm(runner,data['accounts'],data['action'])})
    app.router.add_post('/api/dream-farm',dream_farm_control)
    async def dream_farm_batches(request):
        if provider_arg(request)!='dream':raise ValueError('请在梦想页面使用批量起号')
        if request.method=='POST':
            return web.json_response({'batch':create_batch(runner,await request.json())})
        rows=store.rows("SELECT value FROM settings WHERE key LIKE 'dreamFarmBatch:%'")
        return web.json_response({'batches':[public_batch(json.loads(r['value'])) for r in rows]})
    app.router.add_post('/api/dream-farm/batches',dream_farm_batches)
    app.router.add_get('/api/dream-farm/batches',dream_farm_batches)
    app.router.add_post('/api/arena/guard',arena_guard_save)
    app.router.add_get('/api/state',state);app.router.add_post('/api/accounts',save)
    app.router.add_post('/api/accounts/group',edit_account_groups)
    app.router.add_post('/api/account-status',account_status)
    app.router.add_post('/api/account-groups',add_account_group)
    app.router.add_patch('/api/accounts/{id}',edit_account)
    app.router.add_post('/api/refine/rules',refine_save)
    app.router.add_get('/api/lineups',lineups_get);app.router.add_post('/api/lineups/preview',lineups_preview_save)
    app.router.add_get('/api/lineups/compare',lineups_compare)
    app.router.add_delete('/api/lineups/preview',lineups_preview_delete)
    app.router.add_delete('/api/accounts/{id}',delete)
    app.router.add_post('/api/login/captcha',captcha);app.router.add_post('/api/login/chuangshi',normal_login)
    mount_onboarding_routes(app,OnboardingService(hub),register_login)
    app.router.add_post('/api/login/dianfeng/roles',dianfeng_roles)
    app.router.add_get('/api/login/regions',regions);app.router.add_post('/api/login/{provider}',provider_login)
    app.router.add_get('/api/club',club_get);app.router.add_post('/api/club/refresh',club_refresh)
    app.router.add_post('/api/salt/settings',follow_save);app.router.add_post('/api/tasks',create_task)
    app.router.add_post('/api/salt/group-settings',group_follow_save)
    app.router.add_post('/api/jobs',create_job);app.router.add_post('/api/jobs/{id}/control',control_job)
    app.router.add_post('/api/schedule',schedule)
    app.router.add_static('/static/',ROOT/'static',show_index=False)

    async def start(app): app['scheduler']=asyncio.create_task(runner.scheduler())
    async def stop(app):
        app['scheduler'].cancel()
        with contextlib.suppress(asyncio.CancelledError):await app['scheduler']
        await runner.close();store.db.close()
    app.on_startup.append(start);app.on_cleanup.append(stop)
    return app


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--config',default=str(ROOT/'config.json'))
    args=parser.parse_args();settings=json.loads(Path(args.config).read_text(encoding='utf-8-sig'))
    port=int(settings.get('port',18882));hosts=settings['bind'];peers=set(settings['allowed_peers'])
    app=make_app(ROOT/'data',peers,{host+':'+str(port) for host in hosts})
    web.run_app(app,host=hosts,port=port,access_log=None,print=None)
