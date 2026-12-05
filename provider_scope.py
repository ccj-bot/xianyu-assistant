"""Provider page projection and request boundaries, without opening sessions."""
from copy import deepcopy

GAMES={'cs':'创世','wushuang':'无双','dream':'梦想','dianfeng':'巅峰'}
ACCOUNT_MAPS=('salt','saltConnections','accountStatus','basicDaily','todaySummary','clubs','follows','rewards','weekly','redemptions','assets',
              'lineups','refineRules','dailyWorkflows','workflowRuns','itemUse','roundRewards','battle','arenaRuns','arenaGuards',
              'mainlineRuns','bootstrapRuns','cultivationRuns','growthRuns','growthStates','dreamFarms')


def provider_arg(request):
    if request is None:return None
    values=request.query.getall('provider',[])
    if not values:return None
    if len(values)!=1 or values[0] not in GAMES:raise ValueError('请选择已支持的游戏端')
    return values[0]


def account_ids(store,provider):
    return {a['id'] for a in store.accounts() if a['game']==GAMES[provider]}


def check_request(store,request,provider,data=None):
    """A scoped page cannot read/control/modify accounts of another provider."""
    data=data if isinstance(data,dict) else {}
    selected=[]
    for key in ('accountIds','accounts'):
        if key in data:
            if not isinstance(data[key],list):raise ValueError('账号范围格式无效')
            selected.extend(data[key])
    for value in (data.get('accountId'),request.query.get('accountId')):
        if value is not None:selected.append(value)
    options=data.get('options')
    if isinstance(options,dict) and isinstance(options.get('accountPolicies'),dict):
        selected.extend(options['accountPolicies'])
    if request.path.startswith('/api/accounts/') and request.path!='/api/accounts/group':
        selected.append(request.match_info.get('id'))
    # Summary reads have no selected account or job to authorize. Resolve the
    # IDs only for requests that actually refer to them; state() scopes its own
    # single account read before loading any per-account maps.
    ids=account_ids(store,provider) if selected or request.path.startswith('/api/jobs/') else set()
    if any(not isinstance(value,str) or value not in ids for value in selected):
        raise ValueError('当前页面只可操作本端账号，请进入对应游戏端')
    if request.path.startswith('/api/jobs/'):
        rows=store.rows('SELECT account_id FROM items WHERE job_id=?',(request.match_info.get('id'),))
        if not rows or any(row['account_id'] not in ids for row in rows):
            raise ValueError('此任务包含其他端账号，请在总览核对任务')
    game=data.get('game')
    if game is not None and game!=GAMES[provider]:raise ValueError('所选游戏与当前页面不一致')
    if data.get('provider') is not None and data['provider']!=provider:
        raise ValueError('所选游戏与当前页面不一致')
    if request.path.startswith('/api/login/'):
        target=request.path.split('/')[3]
        expected={'chuangshi':'cs','captcha':'cs'}.get(target,target)
        if target!='regions' and expected in GAMES and expected!=provider:
            raise ValueError('登录入口与当前页面游戏端不一致')


def project_state(value,provider,account_id=None):
    if provider is None:return value
    value=deepcopy(value)
    ids={a['id'] for a in value['accounts'] if a['game']==GAMES[provider]}
    if account_id is not None:
        if account_id not in ids:raise ValueError('账号不属于当前游戏端')
        ids={account_id}
    value['accounts']=[a for a in value['accounts'] if a['id'] in ids]
    for key in ACCOUNT_MAPS:
        if key in value:value[key]={k:v for k,v in value[key].items() if k in ids}
    # An entire mixed-provider job stays in the overview: controlling its ID
    # would affect every account, even if a page only displayed some items.
    if account_id is not None:
        jobs=[]
        for job in value.get('jobs',[]):
            items=[i for i in job.get('items',[]) if i.get('account_id')==account_id]
            if items:jobs.append({**job,'items':items,'scopePartial':len(items)!=len(job['items'])})
        value['jobs']=jobs
    else:
        value['jobs']=[j for j in value.get('jobs',[]) if j.get('items') and
                       all(i.get('account_id') in ids for i in j['items'])]
    job_ids={j['id'] for j in value['jobs'] if not j.get('scopePartial')}
    value['events']=[e for e in value.get('events',[]) if e.get('account_id') in ids
                     or e.get('job_id') in job_ids]
    value['tasks']=[{**t,'providers':[provider]} for t in value.get('tasks',[])
                    if provider in t['providers']]
    if 'redeemCodes' in value:value['redeemCodes']={provider:value['redeemCodes'].get(provider,[])}
    caps=value.get('capabilities',{})
    if 'providers' in caps:caps['providers']={provider:caps['providers'].get(provider,{})}
    value['pageProvider']=provider
    return value
