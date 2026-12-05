'use strict';

// The route defines the boundary. Account selection and credentials never persist
// across a navigation; only allowlisted noncredential form drafts are retained.
window.providerView = (() => {
  const names = {cs: '创世', wushuang: '无双', dream: '梦想', dianfeng: '巅峰'};
  const games = Object.fromEntries(Object.entries(names).map(([key, value]) => [value, key]));
  const match = location.pathname.match(/^\/game\/(cs|wushuang|dream|dianfeng)\/?$/);
  const provider = match?.[1] || null;
  const accountId = provider ? new URLSearchParams(location.search).get('accountId') : null;
  const draftKey = 'xianyu.provider-draft.v1:' + (provider || 'overview') + (accountId ? ':' + accountId : '');
  const draftIds = ['groupFilter', 'weeklyRecruit', 'weeklyBox', 'weeklyTargetRounds', 'redeemCodes',
    'workflowAccount', 'workflowBase', 'workflowRewards', 'workflowAssets', 'workflowItems', 'workflowBattle',
    'workflowWeekly', 'workflowRecruit',
    'workflowBox', 'workflowTargetRounds', 'workflowScheduleEnabled', 'workflowScheduleTime',
    'assetAccount', 'assetKind', 'assetSearch'];
  let drafts = {}, restored = new Set(), restoring = false, ready = false;
  let accountIds = new Set(), jobIds = new Set(), saltAccountIds = new Set();
  try {
    const value = JSON.parse(sessionStorage.getItem(draftKey) || '{}');
    if (value && typeof value === 'object' && !Array.isArray(value)) drafts = value;
  } catch { /* browser storage may be unavailable */ }
  const saveDrafts = () => {try {sessionStorage.setItem(draftKey, JSON.stringify(drafts));} catch { /* private mode */ }};
  const href = key => '/game/' + key;
  const providerUrl = path => {
    const value = new URL(path, location.origin);
    if (value.origin !== location.origin) throw Error('此页面只访问自己的托管服务器。');
    if (provider) {
      const requested = value.searchParams.get('provider');
      if (requested && requested !== provider) throw Error('请进入对应游戏端的管理页。');
      value.searchParams.set('provider', provider);
    }
    return value.pathname + value.search;
  };
  const url = path => {
    const value = new URL(providerUrl(path), location.origin);
    if (accountId && value.pathname === '/api/state') value.searchParams.set('accountId', accountId);
    return value.pathname + value.search;
  };
  const accountHref = (key, id) => '/game/' + key + '?accountId=' + encodeURIComponent(id);
  const assertRequest = (path, data, method) => {
    const readOnly = ['GET', 'HEAD'].includes(method);
    const value = new URL(providerUrl(path), location.origin);
    if (!provider) {
      if (readOnly) return;
      if(value.pathname==='/api/salt/group-settings'&&['cs','dream','dianfeng'].includes(value.searchParams.get('provider'))&&typeof data?.group==='string')return;
      if(value.pathname==='/api/jobs'&&['daily','daily_rewards','daily_workflow'].includes(data?.action)&&Array.isArray(data.accounts)&&data.accounts.length&&data.accounts.every(id=>accountIds.has(String(id))))return;
      if (value.pathname === '/api/tasks' && ['salt_probe','salt_follow'].includes(data?.kind) &&
          Array.isArray(data.accountIds) && data.accountIds.length && data.accountIds.every(id => saltAccountIds.has(String(id)))) return;
      if (/^\/api\/jobs\/[^/]+\/control$/.test(value.pathname) && jobIds.has(value.pathname.split('/')[3])) return;
      throw Error('请进入对应游戏端，或使用全端盐场工作台。');
    }
    const queryAccount = value.searchParams.get('accountId');
    if (queryAccount && !accountIds.has(queryAccount)) throw Error('此账号不属于当前游戏端。');
    if (data && typeof data === 'object') {
      for (const key of ['accounts', 'accountIds']) {
        if (Array.isArray(data[key]) && data[key].some(id => !accountIds.has(String(id)))) throw Error('所选账号不属于当前游戏端。');
      }
      if (data.accountId !== undefined && !accountIds.has(String(data.accountId))) throw Error('此账号不属于当前游戏端。');
      if (data.options?.accountPolicies && Object.keys(data.options.accountPolicies).some(id => !accountIds.has(id))) throw Error('奖励选择中存在其他游戏端账号。');
      if (data.provider && data.provider !== provider) throw Error('操作的游戏端与当前页面不一致。');
      if (data.game && games[data.game] !== provider) throw Error('请在对应游戏端导入会话。');
    }
    const accountPath = value.pathname.match(/^\/api\/accounts\/([^/]+)/);
    if (accountPath && value.pathname !== '/api/accounts/group' && !accountIds.has(decodeURIComponent(accountPath[1]))) throw Error('此账号不属于当前游戏端。');
    const jobPath = value.pathname.match(/^\/api\/jobs\/([^/]+)\/control$/);
    if (jobPath && !jobIds.has(decodeURIComponent(jobPath[1]))) throw Error('此任务不能从当前游戏端控制。');
    const login = value.pathname.match(/^\/api\/login\/(chuangshi|wushuang|dream|dianfeng)(?:\/roles)?$/);
    if (login && (login[1] === 'chuangshi' ? 'cs' : login[1]) !== provider) throw Error('请在对应游戏端登录。');
  };
  const filterBooks = books => Object.fromEntries(['cs', 'wushuang', 'dream', 'dianfeng'].map(key =>
    [key, !provider || key === provider ? (Array.isArray(books?.[key]) ? books[key] : []) : []]));
  const filterState = input => {
    const value = {...input};
    value.accounts = (input.accounts || []).filter(a => !provider || games[a.game] === provider);
    value.accountDirectory = (input.accountDirectory || value.accounts).filter(a => !a.game || games[a.game] === provider)
      .map(a => ({id: a.id, label: a.label, group_name: a.group_name}));
    if (accountId && !value.accounts.some(a => String(a.id) === String(accountId))) {
      throw Error('账号不属于当前游戏端');
    }
    if (accountId) value.accounts = value.accounts.filter(a => String(a.id) === String(accountId));
    accountIds = new Set(value.accounts.map(a => String(a.id))); ready = true;
    if (!provider) {
      saltAccountIds = new Set(value.accounts.filter(a => ['创世','梦想','巅峰'].includes(a.game)).map(a => String(a.id)));
      jobIds = new Set((value.jobs || []).map(job => String(job.id)));
      for (const key of ['salt', 'clubs', 'follows', 'rewards', 'weekly', 'redemptions', 'assets', 'lineups',
        'refineRules', 'dailyWorkflows', 'workflowRuns', 'itemUse', 'roundRewards', 'battle', 'arenaRuns', 'arenaGuards', 'mainlineRuns', 'bootstrapRuns', 'cultivationRuns','growthRuns','growthStates','dreamFarms']) value[key] = {};
      value.salt = input.salt || {}; value.follows = input.follows || {}; value.saltConnections = input.saltConnections || {};value.clubs=input.clubs||{};
      value.redeemCodes = filterBooks({}); value.events = [];
      return value;
    }
    for (const key of ['salt', 'saltConnections', 'accountStatus','basicDaily','todaySummary', 'clubs', 'follows', 'rewards', 'weekly', 'redemptions', 'assets', 'lineups',
      'refineRules', 'dailyWorkflows', 'workflowRuns', 'itemUse', 'itemUses', 'itemPlans', 'roundRewards', 'battle', 'arenaRuns', 'arenaGuards', 'mainlineRuns', 'bootstrapRuns', 'cultivationRuns','growthRuns','growthStates','dreamFarms']) {
      if (input[key] && typeof input[key] === 'object' && !Array.isArray(input[key])) {
        value[key] = Object.fromEntries(Object.entries(input[key]).filter(([id]) => accountIds.has(id)));
      }
    }
    value.jobs = (input.jobs || []).map(job => {
      const all = Array.isArray(job.items) ? job.items : [];
      const items = all.filter(item => accountIds.has(String(item.account_id || item.accountId)));
      return {...job, items, scopePartial: job.scopePartial === true || items.length !== all.length};
    }).filter(job => job.items.length && (!job.scopePartial || accountId));
    jobIds = new Set(value.jobs.filter(job => !job.scopePartial).map(job => String(job.id)));
    value.events = (input.events || []).filter(event => accountIds.has(String(event.account_id || event.accountId)) ||
      (!accountId && event.provider === provider) || (event.job_id && jobIds.has(String(event.job_id))));
    value.tasks = (input.tasks || []).filter(task => Array.isArray(task.providers) && task.providers.includes(provider))
      .map(task => ({...task, providers: [provider]}));
    if (input.redeemCodes) value.redeemCodes = filterBooks(input.redeemCodes);
    return value;
  };
  const filterResponse = (path, body) => {
    if (provider && new URL(path, location.origin).pathname === '/api/redeem-codes' && body?.codes) {
      return {...body, codes: filterBooks(body.codes)};
    }
    return body;
  };
  const oneOption = (id, value) => {
    const select = document.getElementById(id); if (!select) return;
    for (const option of [...select.options]) if (option.value !== value) option.remove();
    select.value = value;
  };
  const openLanding = () => {
    const target = document.querySelector('#providerLanding a'); target?.focus();
    document.getElementById('providerLanding')?.scrollIntoView({block: 'center'});
  };
  const renderOverview = snapshot => {
    if (provider) return;
    for (const link of document.querySelectorAll('#providerLanding a')) {
      const key = link.pathname.split('/').pop();
      const accounts = (snapshot.accounts || []).filter(a => games[a.game] === key);
      link.querySelector('small').textContent = accounts.length + ' 个账号 · ' + accounts.filter(a => a.state === 'verified').length + ' 个已验证 →';
    }
  };
  const setup = () => {
    document.body.dataset.provider = provider || 'overview';
    document.body.classList.toggle('account-focus', Boolean(accountId));
    document.querySelectorAll('[data-provider-link]').forEach(link => {
      const active = link.dataset.providerLink === (provider || 'overview');
      link.classList.toggle('active', active);
      if (active) link.setAttribute('aria-current', 'page');
    });
    const title = document.getElementById('pageTitle'), intro = document.getElementById('pageIntro');
    if (title) title.textContent = provider ? (accountId ? names[provider] + ' · 账号工作台' : names[provider] + '托管') : '咸鱼托管台';
    if (intro) intro.textContent = provider ? (accountId ? '当前页面只操作这个账号；可从顶部切换同端账号。' : '选择账号，执行任务或设置每日托管。') : '查看全部账号；进入相应端页后执行任务和保存配置。';
    document.title = (provider ? names[provider] + (accountId ? ' · 账号' : ' · ') : '总览 · ') + '咸鱼托管台';
    const context = document.getElementById('accountContext');
    if (context) context.hidden = !accountId;
    const back = document.getElementById('accountBack');
    if (back && provider) back.href = href(provider);
    const workspace = document.getElementById('accountWorkspace');
    if (workspace) workspace.hidden = !accountId;
    if (accountId) {
      const actions = document.getElementById('accountQuickActions');
      workspace.append(document.getElementById('accountWelfarePanel'));
      for (const id of ['probe', 'daily', 'dailyRewards']) {
        const button = document.getElementById(id); if (button && actions) actions.prepend(button);
      }
      for (const id of ['itemsAccount', 'workflowAccount', 'assetAccount']) {
        const field = document.getElementById(id); if (field) field.closest('label').hidden = true;
      }
      document.getElementById('workflowApply').hidden = true;
      document.getElementById('addAccount').hidden = true;
      document.getElementById('schedule').hidden = true;
      document.querySelector('nav a[href="#accounts"]').textContent = '返回账号列表';
      document.querySelector('nav a[href="#accounts"]').href = href(provider);
      document.getElementById('pageIntro').textContent = '载入账号信息…';
      for (const [id, text] of Object.entries({workflowRun:'执行日常清单',workflowSave:'保存清单',redeemRun:'执行兑换',assetsRead:'同步装备与背包',battleReadPanel:'读取战斗状态',saltProbe:'读取盐场',saltFollow:'按配置启动'})) {
        const button = document.getElementById(id); if (button) button.textContent = text;
      }
    } else if (provider) {
      if (intro) intro.textContent = '按分组找到账号，点击“进入账号”打开独立工作台。';
      document.querySelectorAll('nav a[href^="#"]').forEach(link => {link.hidden = !['#accounts', '#activeJobs'].includes(link.hash);});
    }
    document.getElementById('providerLanding').hidden = Boolean(provider);
    document.getElementById('todayWorkspace').open=!provider||Boolean(accountId);
    document.getElementById('providerOverviewNote').hidden = Boolean(provider);
    if (!provider) {
      document.getElementById('globalSaltWorkspace').hidden = false;
      document.getElementById('pageIntro').textContent = '全端账号与盐场并发工作台。';
      document.getElementById('accounts').hidden = true;
      document.getElementById('moduleOverview').hidden = true;
      document.querySelector('.module-stack').hidden = true;
      document.getElementById('addAccount').hidden = true;
      document.querySelectorAll('nav a').forEach(link => link.hidden = link.hash !== '#activeJobs');
      document.querySelector('.primary-workspace').classList.add('overview-workspace');
      document.getElementById('providerOverviewNote').textContent = '单号功能进入对应端页；盐场可以在下方跨端同时运行。';
      document.querySelector('#activeJobs .section-heading p').textContent = '这里只查看任务概况，进入相应游戏端查看和控制任务。';
      return;
    }
    oneOption('gameFilter', names[provider]); document.getElementById('gameFilter').disabled = true;
    const loginValue = provider === 'cs' ? 'login' : provider;
    const loginValues = provider === 'dream' ? ['dream', 'dream_register'] : provider === 'dianfeng' ? ['dianfeng', 'dianfeng_register'] : [loginValue];
    for (const option of [...document.getElementById('loginMode').options]) {
      if (![...loginValues, 'session'].includes(option.value)) option.remove();
    }
    document.getElementById('loginMode').value = loginValue;
    oneOption('game', names[provider]);
    
    oneOption('redeemProvider', provider);
    const unsupported = provider === 'dianfeng'
      ? ['battle', 'arena', 'progression']
      : provider === 'dream' ? ['battle', 'arena', 'growth'] : provider === 'cs' ? [] : ['salt'];
    for (const id of unsupported) {
      const panel = document.getElementById(id); if (panel) {panel.hidden = true; panel.dataset.scopeUnavailable = 'true';}
      document.querySelectorAll('[data-open-module="' + id + '"],nav a[href="#' + id + '"]').forEach(node => node.hidden = true);
    }
    document.getElementById('addAccount').textContent = '＋ 添加账号';
  };
  const restoreDrafts = snapshot => {
    if (!provider || restoring) return;
    restoring = true;
    try {
      for (const id of draftIds) {
        if (restored.has(id) || !Object.prototype.hasOwnProperty.call(drafts, id)) continue;
        if (id.startsWith('workflow') && !snapshot.dailyWorkflows) continue;
        const field = document.getElementById(id); if (!field) continue;
        const value = drafts[id];
        if (field.tagName === 'SELECT' && ![...field.options].some(option => option.value === value)) continue;
        if (field.type === 'checkbox') {if (typeof value !== 'boolean') continue; field.checked = value;}
        else {if (typeof value !== 'string') continue; field.value = value;}
        restored.add(id);
        field.dispatchEvent(new Event(id === 'redeemCodes' || id === 'assetSearch' ? 'input' : 'change', {bubbles: true}));
      }
    } finally {restoring = false;}
  };
  for (const type of ['input', 'change']) document.addEventListener(type, event => {
    const field = event.target;
    if (!provider || restoring || !draftIds.includes(field.id)) return;
    drafts[field.id] = field.type === 'checkbox' ? field.checked : field.value;
    restored.add(field.id); saveDrafts();
  });
  const enforceOverview = () => {
    if (provider) return;
    for (const id of ['selectAll', 'probe', 'daily', 'dailyRewards', 'mainlineRead', 'mainlineRun', 'cultivationRead', 'cultivationClaim', 'battleRead', 'battleReadPanel',
      'workflowSave', 'workflowApply', 'workflowRun',
      'rewardsRead', 'weeklyRead', 'weeklyRun', 'weeklyFill', 'itemsRead', 'itemsRun', 'roundRewardsRead', 'roundRewardsClaim', 'redeemSave', 'redeemRun', 'assetsRead', 'saltProbe', 'saltFollow']) {
      const control = document.getElementById(id); if (control) {control.disabled = true; control.title = '进入对应游戏端后操作';}
    }
    document.querySelectorAll('#accountRows input[type=checkbox],#scheduleForm input,#scheduleForm select,#scheduleForm button').forEach(control => control.disabled = true);
    document.querySelectorAll('[data-module-panel] button,[data-module-panel] input,[data-module-panel] textarea,[data-module-panel] select:not(#featureGame)').forEach(control => control.disabled = true);
  };
  return {provider, accountId, names, games, href, accountHref, url, providerUrl, assertRequest, filterState, filterResponse,
    setup, restoreDrafts, enforceOverview, openLanding, renderOverview, get ready() {return ready;}};
})();
window.providerView.setup();
