'use strict';

// Stable controls submit only named task options. The queue owns eligibility,
// identity, pacing and durable receipts; polling updates text without inputs.
window.createProgressionView = function ({api, onQueued, toast}) {
  const panel = document.getElementById('progression');
  if (!panel) return {render() {}};
  const get = id => document.getElementById(id);
  const providers = {创世: 'cs', 无双: 'wushuang', 梦想: 'dream', 巅峰: 'dianfeng'};
  const active = new Set(['queued', 'running', 'paused']);
  const states = {queued: '排队中', running: '执行中', paused: '已暂停', done: '完成', partial: '已结束', uncertain: '结果待核实',
    locked: '尚未解锁', waiting: '等待升级', failed: '执行失败', rejected: '请求被拒绝', stopped: '已停止', interrupted: '已中断'};
  const phases = {reading: '读取状态', calculating: '计算战斗时间', waiting: '等待战斗结算',
    settling: '结算本关', claiming: '领取中', preparation: '准备丹炉', upgrade: '丹炉升级',
    cleanup: '整理本轮功法', draw: '抽取功法', finished: '已结束'};
  const buttons = {bootstrap_prepare: get('bootstrapPrepare'), bootstrap_read: get('bootstrapRead'),
    bootstrap_cycle: get('bootstrapCycle'),
    mainline_read: get('mainlineRead'), mainline_run: get('mainlineRun'),
    cultivation_read: get('cultivationRead'), cultivation_claim: get('cultivationClaim'),
    cultivation_draw: get('cultivationDraw')};
  const target = get('mainlineTargetCompleted');
  const drawFields = {drawCount: get('legacyDrawCount'), maxPreparationDraws: get('legacyPreparationDraws'),
    maxDiamondSpeedup: get('legacyDiamondBudget'), maxExchangeDust: get('legacyExchangeBudget')};
  const drawFlags = {autoPrepareFurnace: get('legacyAutoPrepare'), stopOnRare: get('legacyStopOnRare'),
    allowExchangeExp: get('legacyExchangeExp'), resolveOwnNewLowQuality: get('legacyResolveNew'),
    keepOnlyRare: get('legacyKeepOnlyRare')};
  const limits = {drawCount: 100000, maxPreparationDraws: 100000, maxDiamondSpeedup: 1000000, maxExchangeDust: 100000000};
  const drawOptions = () => {
    const result = {};
    for (const [key, input] of Object.entries(drawFields)) {
      if (!/^(0|[1-9][0-9]*)$/.test(input.value) || Number(input.value) > limits[key] ||
          (key === 'drawCount' && Number(input.value) === 0)) return null;
      result[key] = Number(input.value);
    }
    for (const [key, input] of Object.entries(drawFlags)) result[key] = input.checked;
    return result;
  };
  const status = get('progressionStatus'), records = get('progressionRows');
  const bootstrapControls = get('bootstrapControls');
  const farmControls = get('dreamFarmControls');
  const farmLabels = ['兑换码','基础领奖','循环养成','俱乐部科技','再次养成','过关补强','服务器推关','残卷礼包','只留珍抽取'];
  const farmStates = {waiting:'等待接续',running:'自动执行中',paused:'已暂停',stopped:'已停止',complete:'已出珍',materials_exhausted:'材料耗尽',needs_growth:'需要补强',held:'本号待核实',waiting_native:'等待服务器推关'};
  const dreamPage = () => typeof providerView !== 'undefined' && providerView.provider === 'dream';
  if(farmControls&&dreamPage()&&!providerView.accountId){
    const workspace=document.createElement('section');workspace.className='card dream-farm-workspace';workspace.id='dreamFarmWorkspace';
    document.getElementById('accounts').parentElement.before(workspace);workspace.append(farmControls);
  }
  const farmSummary = farmControls ? document.createElement('p') : null;
  if(farmSummary){farmSummary.className='muted';farmSummary.id='dreamFarmSummary';farmControls.append(farmSummary);}
  let regionStatsKey='';
  const regionStatsPanel=farmControls&&dreamPage()&&!providerView.accountId?document.createElement('details'):null;
  if(regionStatsPanel){regionStatsPanel.id='dreamFarmRegionStats';regionStatsPanel.open=true;farmControls.append(regionStatsPanel);}
  const renderRegionStats=()=>{
    if(!regionStatsPanel)return;
    const stats=snapshot.dreamFarmRegions,signature=JSON.stringify(stats?.regions||[]);
    if(signature===regionStatsKey)return;regionStatsKey=signature;
    const open=new Set([...regionStatsPanel.querySelectorAll('details[open]')].map(d=>d.dataset.regionId));
    regionStatsPanel.replaceChildren();const heading=document.createElement('summary');heading.textContent='分区统计与珍功法清单';regionStatsPanel.append(heading);
    if(!stats?.regions?.length)return;
    for(const region of stats.regions){
      const section=document.createElement('details');section.dataset.regionId=String(region.regionId);section.open=open.has(String(region.regionId));
      const title=document.createElement('summary');title.textContent=region.name+' · 新增 '+region.registered+'/'+region.planned+' · 原有 '+region.existing+'号 · 已过关 '+region.passed+'号 · 当前珍 '+region.rareTotal+'本';section.append(title);
      const progress=document.createElement('p');progress.className='muted';progress.textContent=Object.entries(region.states).map(([state,count])=>(farmStates[state]||states[state]||state)+' '+count+'号').join(' · ');section.append(progress);
      for(const batch of region.batches){const p=document.createElement('p');p.className='muted';p.textContent='新增队列 '+batch.registered+'/'+batch.count+'：'+(batch.note||batch.state);section.append(p);}
      const wrap=document.createElement('div');wrap.className='table-wrap';const table=document.createElement('table');
      const header=document.createElement('tr');for(const label of ['账号','状态 / 阶段','珍功法','本数']){const th=document.createElement('th');th.textContent=label;header.append(th);}table.append(header);
      for(const a of region.accounts){const tr=document.createElement('tr');const name=document.createElement('td');const link=document.createElement('a');link.href=providerView.accountHref('dream',a.accountId);link.textContent=a.label;name.append(link);tr.append(name);
        for(const value of [(farmStates[a.state]||states[a.state]||a.state)+' / '+(farmLabels[a.stage]||''),a.rares.length?a.rares.map(r=>r.name+(r.count==null?'':' ×'+r.count)).join('、'):(a.rareCount==null?'尚未抽取/未读取':'暂无'),a.rareCount==null?'—':String(a.rareCount)]){const td=document.createElement('td');td.textContent=value;tr.append(td);}table.append(tr);}
      wrap.append(table);section.append(wrap);regionStatsPanel.append(section);
    }
    const note=document.createElement('p');note.className='muted';note.textContent='按请求区服分别统计；本数为最近核对的背包库存，已赠送的不重复计入。展开区服可查看所在账号。';regionStatsPanel.append(note);
  };
  let snapshot = {accounts: [], jobs: [], tasks: []}, selected = new Set(), busy = false, notice = '';
  let receipt = null;
  const cards = new Map();
  const text = (element, content) => {if (element.textContent !== content) element.textContent = content;};
  const number = (field, max) => /^[1-9][0-9]*$/.test(field.value) && Number(field.value) <= max ? Number(field.value) : null;
  const value = item => item === null || item === undefined ? '未知' : String(item);
  const atLeast = (item, minimum) => item !== null && item !== undefined && item !== '' &&
    Number.isFinite(Number(item)) && Number(item) >= minimum;
  const amount = item => Number.isSafeInteger(Number(item)) && item !== null && item !== '' ?
    Number(item).toLocaleString('zh-CN') : value(item);
  const accounts = () => snapshot.accounts.filter(account => selected.has(account.id));
  const bound = (record, account) => record && record.provider === providers[account.game] &&
    record.roleId != null && record.serverId != null && account.summary?.roleId != null && account.summary?.serverId != null &&
    String(record.roleId) === String(account.summary.roleId) && String(record.serverId) === String(account.summary.serverId);
  const recordFor = (key, account) => bound(snapshot[key]?.[account.id], account) ? snapshot[key][account.id] : null;
  const bootstrapFor = account => dreamPage() && providers[account.game] === 'dream' ? recordFor('bootstrapRuns', account) : null;
  const readyForLegacy = record => record?.stage === 'ready_for_legacy' &&
    atLeast(record.currentLevelId, 8001) && atLeast(record.lordLevel, 6000);
  const bootstrapStage = record => {
    if (record.state === 'uncertain') return '请先刷新起号进度，核对上次请求。';
    if (record.stage === 'ready_for_legacy') return readyForLegacy(record) ?
      '已通关8000关，可按需抽功法。' : '通关或主公等级待核实，请刷新起号进度。';
    if (record.stage === 'waiting_manual_mainline') return atLeast(record.power, 8000000000) &&
      record.currentLevelId != null && Number(record.currentLevelId) < 8001 ?
      '已达80亿，请手动打开游戏推过8000关，再回来刷新进度。' : '起号进度待核实，请刷新起号进度。';
    return {growing: '养成至80亿，达标后停止。', resources_needed: record.resourceReason || '资源不足，补充后可继续养成。'}[record.stage] || '请刷新起号进度。';
  };
  const hasJob = id => (snapshot.jobs || []).some(job => active.has(job.state) &&
    (job.items || []).some(item => String(item.account_id || item.accountId) === id));
  const reason = action => {
    const spec = (snapshot.tasks || []).find(task => task.action === action), chosen = accounts();
    const bootstrap = action === 'bootstrap_prepare' || action === 'bootstrap_read' || action === 'bootstrap_cycle';
    if (busy) return '正在提交任务…';
    if (bootstrap && !dreamPage()) return '一键起号当前支持梦想。';
    if (!spec) return '此端尚未开放此功能。';
    if (!chosen.length || chosen.length !== selected.size) return '请先在上方勾选账号。';
    if (chosen.some(account => account.state !== 'verified' || !spec.providers.includes(providers[account.game]) ||
        (bootstrap && providers[account.game] !== 'dream'))) return bootstrap ? '请选择已验证的梦想账号。' : '请选择已验证的创世、无双或梦想账号。';
    if (receipt && chosen.some(account => receipt.ids.includes(account.id))) return '任务已排队，正在同步进度。';
    if (chosen.some(account => hasJob(account.id))) return '所选账号已有任务，请等待结束或在任务进度中停止。';
    if (action === 'bootstrap_prepare') {
      if (chosen.some(account => bootstrapFor(account)?.state === 'uncertain')) return '起号请求结果待核实，请先刷新起号进度。';
      if (chosen.every(account => {
        const record = bootstrapFor(account);
        return record && (atLeast(record.power, 8000000000) || readyForLegacy(record));
      })) return '所选账号已达标；手动推过8000关后刷新进度，再按需抽功法。';
    }
    if (action === 'mainline_run') {
      if (number(target, 1000000) === null) return '目标已通关数应为 1 至 1000000。';
      if (chosen.some(account => recordFor('mainlineRuns', account)?.state === 'uncertain')) return '主线请求结果待核实，请先读取状态。';
    }
    if (action === 'cultivation_claim') {
      if (chosen.some(account => recordFor('cultivationRuns', account)?.state === 'uncertain')) return '功法请求结果待核实，请先读取状态。';
      if (chosen.some(account => {
        const record = recordFor('cultivationRuns', account);
        return !record || record.mainlineCompleted < 8000 || record.legacy?.canSubmitClaim !== true;
      })) return '请先读取功法；主线需已通关 8000 关且挂机已开始。';
    }
    if (action === 'cultivation_draw') {
      if (chosen.some(account => providers[account.game] !== 'dream')) return '一键抽功法当前支持梦想。';
      if (chosen.some(account => {
        const record = bootstrapFor(account);
        return record && (record.state !== 'done' || !readyForLegacy(record));
      })) return '手动推过8000关并达到主公6000级后，先刷新起号进度。';
      if (!drawOptions()) return '请填写有效的抽数、准备抽数与材料预算。';
      if (chosen.some(account => recordFor('cultivationRuns', account)?.state === 'uncertain')) return '上次功法请求结果待核实，请先读取状态。';
    }
    return '';
  };
  const update = () => {
    bootstrapControls.hidden = !dreamPage();
    if (farmControls) {
      farmControls.hidden = !dreamPage();
      for (const suffix of ['Start','Pause','Resume','Stop']) get('dreamFarm'+suffix).disabled = busy || !accounts().length || accounts().some(a=>a.game!=='梦想');
    }
    for (const [action, button] of Object.entries(buttons)) {
      const message = reason(action); button.disabled = Boolean(message); button.title = message;
    }
    target.disabled = busy;
    for (const input of [...Object.values(drawFields), ...Object.values(drawFlags)]) input.disabled = busy;
    text(status, notice || reason('mainline_read') || '按各号当前状态执行，可在任务进度中暂停或停止。');
  };
  const node = (tag, cls) => {const result = document.createElement(tag); if (cls) result.className = cls; return result;};
  const renderRecords = () => {
    const visible = selected.size ? accounts() : snapshot.accounts, keep = new Set();
    for (const account of visible) {
      const mainline = recordFor('mainlineRuns', account), cultivation = recordFor('cultivationRuns', account), bootstrap = bootstrapFor(account);
      const farm = snapshot.dreamFarms?.[account.id];
      if (!mainline && !cultivation && !bootstrap && !farm) continue;
      keep.add(account.id);
      let card = cards.get(account.id);
      if (!card) {
        card = {root: node('article', 'progression-account'), heading: node('b'), bootstrap: node('p'),
          bootstrapNote: node('p', 'muted'),
          farm: node('p'), mainline: node('p'), mainlineNote: node('p', 'muted'), cultivation: node('p'),
          cultivationNote: node('p', 'muted'), rewards: node('p', 'muted')};
        card.root.dataset.accountId = account.id;
        card.root.append(card.heading, card.farm, card.bootstrap, card.bootstrapNote, card.mainline, card.mainlineNote, card.cultivation, card.cultivationNote, card.rewards);
        records.append(card.root); cards.set(account.id, card);
      }
      text(card.heading, account.label + ' · ' + (account.summary?.name || '角色 ' + account.summary.roleId));
      card.farm.hidden = !farm;
      if (farm) text(card.farm,'全流程：'+(farmStates[farm.state]||farm.state)+' · '+(farmLabels[farm.step]||'')+' · '+(farm.note||''));
      card.bootstrap.hidden = card.bootstrapNote.hidden = !bootstrap;
      if (bootstrap) {
        const actions = Array.isArray(bootstrap.actions) ? bootstrap.actions.length : bootstrap.actions;
        text(card.bootstrap, '起号：战力 ' + amount(bootstrap.power) + ' / ' + amount(bootstrap.targetPower) +
          ' · 主公 ' + value(bootstrap.lordLevel) + ' 级 · 已通关 ' + value(bootstrap.completedLevels) +
          ' 关 · 已执行 ' + value(actions) + ' 步');
        text(card.bootstrapNote, (states[bootstrap.state] || '状态待核实') + ' · ' + bootstrapStage(bootstrap) +
          (bootstrap.note ? ' · ' + bootstrap.note : ''));
      }
      card.mainline.hidden = card.mainlineNote.hidden = !mainline;
      if (mainline) {
        text(card.mainline, '主线：已通关 ' + value(mainline.completedLevels) + ' 关 · 当前第 ' + value(mainline.currentLevelId) + ' 关' +
          (mainline.targetCompleted != null ? ' · 目标 ' + value(mainline.targetCompleted) + ' 关' : '') +
          ' · ' + value(mainline.battles) + ' 场 / ' + value(mainline.wins) + ' 胜');
        text(card.mainlineNote, (states[mainline.state] || '状态待核实') + ' · ' +
          (mainline.note || phases[mainline.phase] || '') +
          (mainline.phase === 'waiting' && mainline.waitRemaining != null ? ' · 约剩 ' + Math.ceil(mainline.waitRemaining) + ' 秒' : ''));
      }
      card.cultivation.hidden = card.cultivationNote.hidden = !cultivation;
      if (cultivation) {
        const legacy = cultivation.legacy;
        const drawing = cultivation.draws != null;
        text(card.cultivation, drawing ? '功法：丹炉 ' + value(cultivation.furnaceLevel) + ' 级 · 10级后已抽 ' +
          value(cultivation.draws) + ' 次 · 准备已抽 ' + value(cultivation.preparationDraws) + ' 次 · 剩余残卷 ' + value(cultivation.dust) :
          '功法：' + (legacy ? '赛季 ' + value(legacy.scheduleId) +
          ' · ' + (legacy.activeHangUp === true ? '挂机中' : legacy.activeHangUp === false ? '未挂机' : '挂机状态未知') +
          ' · 累计产出进度 ' + value(legacy.productionProgress) : '主线已通关 ' + value(cultivation.mainlineCompleted) + ' 关'));
        text(card.cultivationNote, (states[cultivation.state] || '状态待核实') + ' · ' + (cultivation.note || phases[cultivation.phase] || ''));
      }
      const rewards = cultivation?.rewards || [];
      card.rewards.hidden = !rewards.length;
      text(card.rewards, rewards.length ? '本次领取：' + rewards.map(item => '物品 ' + value(item.itemId) + ' × ' + value(item.quantity)).join('、') : '');
    }
    for (const [id, card] of cards) if (!keep.has(id)) {card.root.remove(); cards.delete(id);}
  };
  const queue = async action => {
    if (reason(action)) return;
    const ids = accounts().map(account => account.id);
    const options = action === 'mainline_run' ? {targetCompleted: number(target, 1000000)} :
      action === 'cultivation_draw' ? drawOptions() : {};
    busy = true; notice = ''; update();
    try {
      const result = await api('/api/jobs', {action, accounts: ids, options});
      receipt = {id: result.id, ids}; notice = '任务已加入队列，请查看各号进度。'; toast(notice);
    } catch (error) {notice = '提交未确认，请先查看任务记录。'; toast(error.message || notice);}
    try {await onQueued();} catch { /* keep the local receipt until a later state poll */ }
    finally {busy = false; update();}
  };
  for (const [action, button] of Object.entries(buttons)) button.onclick = () => queue(action);
  target.oninput = () => {notice = ''; update();};
  for (const input of [...Object.values(drawFields), ...Object.values(drawFlags)])
    input.oninput = () => {notice = ''; update();};
  for (const [suffix,action] of Object.entries({Start:'start',Pause:'pause',Resume:'resume',Stop:'stop'})) {
    const button=get('dreamFarm'+suffix);
    if(button) button.onclick=async()=>{
      if(busy||!accounts().length)return;
      busy=true;update();
      try {
        const result=await api('/api/dream-farm',{accounts:accounts().map(a=>a.id),action});
        snapshot.dreamFarms={...snapshot.dreamFarms,...result.dreamFarms};
        text(get('dreamFarmStatus'),action==='start'||action==='resume'?'服务器已接管，关闭页面后仍会继续。':'操作已保存，当前请求结束后生效。');
        onQueued();
      } catch(error) {toast(error.message);text(get('dreamFarmStatus'),error.message);}
      finally{busy=false;renderRecords();update();}
    };
  }
  let newBatchRequest=null;
  if(get('dreamFarmNew')) get('dreamFarmNew').onclick=async()=>{
    const count=Number(get('dreamFarmNewCount').value),regionId=Number(get('dreamFarmRegion').value),group=get('dreamFarmGroup').value.trim();
    if(!Number.isInteger(count)||count<1||count>50||!Number.isInteger(regionId)||regionId<=0||!group){toast('请填写1到50个新增账号、区服和分组');return;}
    const payload={count,regionId,group};
    if(!newBatchRequest||JSON.stringify(newBatchRequest.payload)!==JSON.stringify(payload))newBatchRequest={payload,requestId:Array.from(crypto.getRandomValues(new Uint8Array(16)),b=>b.toString(16).padStart(2,'0')).join('')};
    get('dreamFarmNew').disabled=true;
    try {
      const result=await api('/api/dream-farm/batches',{...payload,requestId:newBatchRequest.requestId});
      text(get('dreamFarmBatchStatus'),'已建立新增'+result.batch.count+'个账号的服务器队列。');newBatchRequest=null;onQueued();
    }catch(error){toast(error.message);}finally{get('dreamFarmNew').disabled=false;}
  };
  return {render(next, selection) {
    snapshot = next || {accounts: [], jobs: [], tasks: []}; selected = new Set(selection || []);
    if (receipt && snapshot.jobs?.some(job => job.id === receipt.id)) {receipt = null; notice = '';}
    if(get('dreamFarmBatchStatus')&&snapshot.dreamFarmBatches?.length)text(get('dreamFarmBatchStatus'),snapshot.dreamFarmBatches.map(b=>'新增批次：'+b.registered+'/'+b.count+'个已接入 · '+(b.note||'服务器执行中')).join('；'));
    if(farmSummary){
      const flows=Object.values(snapshot.dreamFarms||{}),counts={};
      for(const flow of flows){
        const item=snapshot.jobs?.find(j=>j.id===flow.jobId)?.items?.find(i=>(i.account_id||i.accountId)===flow.accountId);
        const state=flow.enabled&&item?.state==='queued'?'排队中':flow.enabled&&item?.state==='running'?'执行中':farmStates[flow.state]||flow.state;
        counts[state]=(counts[state]||0)+1;
      }
      text(farmSummary,flows.length?'全流程共'+flows.length+'号 · '+Object.entries(counts).map(([state,count])=>state+' '+count+'号').join(' · '):'');
    }
    renderRecords(); renderRegionStats(); update();
  }};
};
