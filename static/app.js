'use strict';
const $=id=>document.getElementById(id);
const selected=new Set();let snapshot={accounts:[],jobs:[],events:[]};let loadedSchedule=false;let refreshFlight=null;let refreshQueued=false;let pollTimer=null;let lastSnapshotKey='';const stateEtags=new Map();const paintKeys=new Map();
const clubs=new Map();let clubRequests=0;let clubRenderKey='';
const queuedJobs=new Map(), submittingAccounts=new Set();
const recentSubmissions=new Map();
let mutationVersion=0;
let groupingAccounts=false;
const statusNames={awaiting:'待验证',verified:'已验证',needs_login:'需重新登录',failed:'验证 / 执行失败',queued:'排队中',running:'执行中',paused:'已暂停',done:'完成',partial:'部分完成',uncertain:'结果待核实',stopped:'已停止',interrupted:'已中断'};
const e=(tag,text,cls)=>{const n=document.createElement(tag);if(text!==undefined)n.textContent=text;if(cls)n.className=cls;return n};
function toast(text){$('toast').textContent=text;$('toast').hidden=false;clearTimeout(toast.timer);toast.timer=setTimeout(()=>$('toast').hidden=true,5500)}
function refreshSoon(){void refresh();}
function accountBusy(id){return submittingAccounts.has(id)||snapshot.jobs.some(job=>['queued','running','paused'].includes(job.state)&&job.items.some(item=>(item.account_id||item.accountId)===id))}
async function api(path,data,method='POST'){
  providerView.assertRequest(path,data,method);
  const queue=method==='POST'&&['/api/jobs','/api/tasks'].includes(path);
  const ids=queue?(data.accounts||data.accountIds||[]):[];
  if(ids.some(id=>submittingAccounts.has(id)))throw Error('正在提交，请稍候。');
  const receiptKey=queue?JSON.stringify([path,data.action||data.kind,ids,data.options||{}]):'';
  const recent=recentSubmissions.get(receiptKey);
  if(queue&&recent&&Date.now()-recent.at<650&&snapshot.jobs.some(j=>j.id===recent.id&&['queued','running','paused'].includes(j.state)))throw Error('刚刚已提交，任务进度会自动更新。');
  if(queue)data={...data,enqueue:true};
  if(method!=='GET')mutationVersion++;
  ids.forEach(id=>submittingAccounts.add(id));
  try{
    const response=await fetch(providerView.url(path),{method,headers:{'Content-Type':'application/json'},...(data!==undefined?{body:JSON.stringify(data)}:{})});
    let body;try{body=await response.json()}catch{throw Error('服务器未返回有效响应')}
    if(!response.ok)throw Error(body.error||'请求未完成');
    body=providerView.filterResponse(path,body);
    if(path==='/api/workflows'&&body.policies){snapshot.dailyWorkflows={...snapshot.dailyWorkflows,...body.policies};snapshot.workflowRuns={...snapshot.workflowRuns,...body.runs}}
    if(path==='/api/redeem-codes'&&body.codes)snapshot.redeemCodes={...snapshot.redeemCodes,...body.codes};
    if(path==='/api/arena/guard'&&body.arenaGuards)snapshot.arenaGuards={...snapshot.arenaGuards,...body.arenaGuards};
    if(path==='/api/lineups/preview'&&body.accountId){
      const previews={...snapshot.lineups?.[body.accountId]};
      if(body.deleted)delete previews[body.index];else previews[body.index]=body;
      snapshot.lineups={...snapshot.lineups,[body.accountId]:previews};
    }
    if(path.startsWith('/api/accounts/')&&body.account)snapshot.accounts=snapshot.accounts.map(a=>a.id===body.account.id?body.account:a);
    if(queue&&body.id){
      recentSubmissions.set(receiptKey,{at:Date.now(),id:body.id});for(const [key,receipt]of recentSubmissions)if(Date.now()-receipt.at>5000)recentSubmissions.delete(key);
      const job={id:body.id,action:data.action||data.kind,state:'queued',items:ids.map(id=>({account_id:id,label:snapshot.accounts.find(a=>a.id===id)?.label,state:'queued',step:'等待执行',note:''}))};
      queuedJobs.set(job.id,job);snapshot.jobs=[job,...snapshot.jobs.filter(row=>row.id!==job.id)];
      queueMicrotask(()=>{selectionCount();paint('jobs',[snapshot.jobs,snapshot.accounts,snapshot.tasks],renderJobs)});
    }
    return body;
  }finally{ids.forEach(id=>submittingAccounts.delete(id))}
}
const accountEditor=createAccountEditor({api,onSaved:()=>{toast('账号备注和分组已保存');refreshSoon()}});
const sharedSaltView=createSharedSaltView({api,refresh:refreshSoon,toast});
const todayView=createTodayView({api,refresh:refreshSoon,toast});
const accountStatusView=createAccountStatusView({api,onUpdated:refreshSoon,toast,onLogin:account=>{onboardingView.open();$('label').value=account.label;$('group').value=account.group_name}});
function memoView(view, fields, enabled=()=>true){
  const original=view.render.bind(view);let previous='';
  view.render=(data,selection,...extra)=>{
    if(!enabled())return;
    const signature=JSON.stringify([fields.map(key=>data?.[key]),[...(selection||[])],extra]);
    if(signature===previous)return;
    original(data,selection,...extra);previous=signature;
  };
  return view;
}
function paint(key,value,render){const signature=JSON.stringify(value);if(paintKeys.get(key)===signature)return;render();paintKeys.set(key,signature)}
const assetsView=memoView(createAssetsView({api,run,onSaved:refreshSoon,toast}),['accounts','tasks','jobs','assets','lineups','refineRules'],()=>Boolean($('assets').open));
const weeklyView=memoView(createWeeklyView({api,onQueued:refreshSoon,toast}),['accounts','tasks','jobs','weekly']);
const redeemView=memoView(createRedeemView({api,onQueued:refreshSoon,toast}),['accounts','tasks','jobs','redemptions','redeemCodes']);
const workflowView=memoView(createWorkflowView({api,onSaved:refreshSoon,toast}),['accounts','tasks','jobs','dailyWorkflows','workflowRuns']);
const itemsView=memoView(createItemsView({api,onQueued:refresh,toast}),['accounts','tasks','jobs','itemUse']);
const roundRewardsView=memoView(createRoundRewardsView({api,onQueued:refreshSoon,toast}),['accounts','tasks','jobs','roundRewards']);
const growthView=memoView(createGrowthView({api,onQueued:refresh,toast}),['accounts','tasks','jobs','growthRuns','growthStates']);
const battleView=memoView(createBattleView({run}),['accounts','tasks','jobs','battle']);
const arenaView=memoView(createArenaView({api,onQueued:refreshSoon,toast}),['accounts','tasks','jobs','arenaRuns','arenaGuards']);
const progressionView=memoView(createProgressionView({api,onQueued:refreshSoon,toast}),['accounts','tasks','jobs','mainlineRuns','bootstrapRuns','cultivationRuns','dreamFarms','dreamFarmBatches']);
function taskSpec(action){return (snapshot.tasks||[]).find(task=>task.action===action)}
function renderConcurrency(){const value=(taskSpec('daily')||taskSpec('probe'))?.concurrency;$('concurrencyLimit').replaceChildren(document.createTextNode(Number.isSafeInteger(value)?String(value)+' ':'— '),e('small','个账号'))}
function supportsTask(action,account){const task=taskSpec(action);const provider=({创世:'cs',无双:'wushuang',梦想:'dream',巅峰:'dianfeng'})[account.game];return !!task&&task.providers.includes(provider)&&(!task.requires_verified||account.state==='verified')}
function badge(state){return e('span',statusNames[state]||state,'badge '+(state==='verified'||state==='done'?'good':['failed','uncertain','interrupted'].includes(state)?'bad':'pending'))}
function options(select,values,first){const previous=select.value;select.replaceChildren();if(first!==null){const option=e('option',first);option.value='';select.append(option)}for(const value of values)select.append(e('option',value));if([...select.options].some(o=>o.value===previous))select.value=previous}
function regionKey(a){return [a.game,a.summary.zoneId||'',a.summary.regionId||'',a.summary.serverId||'unknown'].join(':')}
function regionLabel(a){const name=a.summary.zoneName||a.summary.regionName;if(name)return name+(a.summary.serverId?' / 角色服 '+a.summary.serverId:'');return a.summary.serverId?'区服 '+a.summary.serverId:'区服待识别'}
function updateRegionFilter(){const select=$('regionFilter');const previous=select.value;select.replaceChildren(e('option','全部区服'));select.firstChild.value='';const values=new Map(snapshot.accounts.map(a=>[regionKey(a),a.game+' · '+regionLabel(a)]));for(const [key,label] of values){const option=e('option',label);option.value=key;select.append(option)}if([...select.options].some(o=>o.value===previous))select.value=previous}
function filtered(){return snapshot.accounts.filter(a=>(!$('gameFilter').value||a.game===$('gameFilter').value)&&(!$('groupFilter').value||a.group_name===$('groupFilter').value)&&(!$('regionFilter').value||regionKey(a)===$('regionFilter').value))}
function updateGroupOptions(){
  const values=[...new Set(['默认分组',...(snapshot.accountGroups||[]),...snapshot.accounts.filter(a=>!$('gameFilter').value||a.game===$('gameFilter').value).map(a=>a.group_name).filter(Boolean)])].sort();
  options($('groupFilter'),values,'全部分组');
  $('groupBatchOptions').replaceChildren(...values.map(value=>e('option',value)));
}
function updateGroupControls(){
  $('groupBatchName').hidden=$('groupBatchSave').hidden=!providerView.provider;
  $('groupBatchName').disabled=groupingAccounts;
  $('groupBatchSave').disabled=groupingAccounts||!selected.size||!$('groupBatchName').value.trim();
  if($('groupAdd'))$('groupAdd').disabled=groupingAccounts||!$('groupBatchName').value.trim();
  $('groupBatchSave').textContent=groupingAccounts?'正在保存…':'移入分组';
}
function syncAccountFocus(){
  const picker=$('accountPicker'),context=$('accountContext');
  if(!picker||!context)return;
  context.hidden=!providerView.accountId;
  if(!providerView.accountId)return;
  const directory=snapshot.accountDirectory||snapshot.accounts;
  paint('accountDirectory',directory,()=>picker.replaceChildren(...directory.map(account=>{const option=e('option',account.label+' · '+account.group_name);option.value=account.id;return option})));
  picker.value=providerView.accountId;
  picker.onchange=()=>{if(picker.value)location.href=providerView.accountHref(providerView.provider,picker.value)+location.hash};
}
function renderAccountWorkspace(){
  const account=snapshot.accounts.find(row=>row.id===providerView.accountId),panel=$('accountWorkspace');
  if(!panel)return;
  panel.hidden=!providerView.accountId;
  if(!account)return;
  $('pageTitle').textContent=account.label;
  $('pageIntro').textContent=[account.game,account.group_name,regionLabel(account),account.summary?.name,account.summary?.roleId?'ID '+account.summary.roleId:''].filter(Boolean).join(' · ');
  document.title=account.label+' · '+account.game+' · 咸鱼托管台';
  const login=$('accountLoginStatus');login.textContent=account.state==='verified'?'已验证':statusNames[account.state]||account.state;login.className='badge '+(account.state==='verified'?'good':account.state==='needs_login'||account.state==='failed'?'bad':'pending');
  const reward=snapshot.rewards?.[account.id],signin=reward?.signin;
  const day=value=>new Intl.DateTimeFormat('sv-SE',{timeZone:'Asia/Shanghai'}).format(new Date(value));
  const fresh=reward?.observedAt&&day(reward.observedAt*1000)===day(Date.now());
  const signed=fresh&&['claimed','confirmed'].includes(signin?.status);
  const sign=$('accountSigninStatus');sign.textContent=signed?'签到今日已领':!fresh?'今日签到待更新':signin?.status==='available'?'签到待领取':'签到状态待核对';sign.className='badge '+(signed?'good':'pending');
  $('accountLastCheck').textContent=reward?.observedAt?'最近核对：'+new Date(reward.observedAt*1000).toLocaleString('zh-CN',{hour12:false}):'尚未读取签到状态';
  $('editCurrentAccount').onclick=()=>accountEditor.open(account);
  accountStatusView.render(snapshot,account);
}
function selectionCount(){if(!providerView.provider){selected.clear();sharedSaltView.render(snapshot);providerView.enforceOverview();return}if(providerView.accountId){selected.clear();selected.add(providerView.accountId)}updateGroupControls();if(!providerView.provider)selected.clear();for(const id of [...selected])if(!snapshot.accounts.some(a=>a.id===id))selected.delete(id);syncAccountFocus();renderAccountWorkspace();itemsView.render(snapshot,selected);roundRewardsView.render(snapshot,selected);workflowView.render(snapshot,selected);weeklyView.render(snapshot,selected);redeemView.render(snapshot,selected);battleView.render(snapshot,selected);arenaView.render(snapshot,selected);progressionView.render(snapshot,selected);growthView.render(snapshot,selected);$('selectedCount').textContent=selected.size?`已选择 ${selected.size} 个账号`:'未选择账号';const list=filtered();$('selectAll').checked=list.length>0&&list.every(a=>selected.has(a.id));$('probe').disabled=!selected.size;$('daily').disabled=!selected.size||snapshot.accounts.some(a=>selected.has(a.id)&&!supportsTask('daily',a));$('dailyRewards').disabled=!selected.size||snapshot.accounts.some(a=>selected.has(a.id)&&!supportsTask('daily_rewards',a));$('rewardsRead').disabled=!selected.size||snapshot.accounts.some(a=>selected.has(a.id)&&!supportsTask('daily_rewards_read',a));$('dailyRewards').title='领取签到、已拥有卡福利和已达成的任务档位';$('daily').title='按各端规则领取邮件、挂机奖励和俱乐部签到';const accounts=snapshot.accounts.filter(a=>selected.has(a.id));const eligible=accounts.length>0&&accounts.every(a=>supportsTask('salt_probe',a));assetsView.render(snapshot,selected,filtered());const ready=accounts.filter(a=>followReady(a)).length;$('saltProbe').disabled=!eligible;$('saltFollow').disabled=!eligible||ready!==accounts.length;$('saltSelectionNote').textContent=!accounts.length?'先逐号保存盐场配置，再勾选账号批量启动。':!eligible?'请选择已验证的创世、梦想或巅峰账号。':ready!==accounts.length?`已选择 ${accounts.length} 个账号，${ready} 个配置已就绪；请先为其余账号配置目的地和行动并保存。`:`将按 ${accounts.length} 个账号各自保存的目标、行动和加速设置启动。`;providerView.enforceOverview()}
function renderAccounts(){paint('accounts',[snapshot.accounts,$('gameFilter').value,$('groupFilter').value,$('regionFilter').value],()=>{const rows=$('accountRows');rows.replaceChildren();$('empty').hidden=snapshot.accounts.length>0;for(const a of filtered()){const row=e('tr');const check=e('input');check.type='checkbox';check.dataset.accountId=a.id;check.checked=selected.has(a.id);check.setAttribute('aria-label','选择 '+a.label);check.onchange=()=>{check.checked?selected.add(a.id):selected.delete(a.id);selectionCount();renderClubConfigs()};const cell=e('td');cell.append(check);row.append(cell);const name=e('td');name.append(e('b',a.label));row.append(name);const group=e('td',a.game);group.append(e('small',regionLabel(a)),e('small',a.group_name));row.append(group);const role=e('td',a.summary.name||'—');if(a.summary.roleId)role.append(e('small','ID '+a.summary.roleId));row.append(role);const state=e('td');state.append(badge(a.state));row.append(state);const actions=e('td');const open=e('a','进入账号');open.href=providerView.accountHref(providerView.games[a.game],a.id);open.className='account-open';const remove=e('button','移除');remove.onclick=async()=>{if(!confirm('移除 '+a.label+' 的服务器接入信息？'))return;try{await api('/api/accounts/'+a.id,{},'DELETE');selected.delete(a.id);clubs.delete(a.id);await refresh()}catch(err){toast(err.message)}};const edit=e('button','编辑备注');edit.type='button';edit.setAttribute('aria-label','编辑 '+a.label+' 的备注');edit.onclick=()=>accountEditor.open(a);if(providerView.provider)actions.append(open,edit,remove);else{const link=e('a','进入端页');link.href=providerView.href(providerView.games[a.game]);actions.append(link)}row.append(actions);rows.append(row)}});for(const check of $('accountRows').querySelectorAll('input[data-account-id]'))check.checked=selected.has(check.dataset.accountId);selectionCount();renderClubConfigs();primeClubCache()}
function renderJobs(){
  const rows=$('jobRows');rows.replaceChildren();
  const active=snapshot.jobs.filter(job=>['queued','running','paused'].includes(job.state));
  const recent=snapshot.jobs.filter(job=>!['queued','running','paused'].includes(job.state)).slice(0,1);
  for(const job of [...active,...recent]){
    const article=e('article');article.dataset.jobId=job.id;
    const title=e('div',undefined,'job-title');
    const games=[...new Set(job.items.map(item=>snapshot.accounts.find(a=>a.id===(item.account_id||item.accountId))?.game).filter(Boolean))];
    const prefix=!providerView.provider&&games.length?games.join(' / ')+' · ':'';
    const label=e('span',prefix+(taskSpec(job.action)?.title||job.action)+' · '+job.items.length+' 个账号');
    if(!providerView.provider)label.append(document.createTextNode(' · '+job.items.slice(0,3).map(i=>i.label||snapshot.accounts.find(a=>a.id===(i.account_id||i.accountId))?.label||'账号').join('、')+(job.items.length>3?'等':'')));
    label.append(document.createTextNode('  '),badge(job.state));title.append(label);
    if(!job.scopePartial&&['queued','running','paused'].includes(job.state)){
      const controls=e('div');
      for(const [control,text] of [['pause','暂停'],['run','继续'],['stop','停止']]){
        const button=e('button',control==='stop'&&job.state==='queued'?'取消排队':text);button.onclick=async()=>{try{await api('/api/jobs/'+job.id+'/control',{control});await refresh()}catch(err){toast(err.message)}};controls.append(button)
      }
      title.append(controls)
    }
    if(providerView.accountId&&job.scopePartial){const link=e('a','到端页控制批量任务');link.href=providerView.href(providerView.provider)+'#activeJobs';title.append(link)}
    article.append(title);
    if(providerView.provider){
      const items=e('div',undefined,'job-items');
      for(const item of job.items){const row=e('div',undefined,'job-item');row.append(e('b',item.label||'已移除账号'),badge(item.state),e('span',item.step),e('span',item.note,'note'));items.append(row)}
      article.append(items)
    }
    rows.append(article)
  }
  if(!snapshot.jobs.length)rows.append(e('p','暂无任务','muted'))
}
function renderEvents(){const list=$('events');list.replaceChildren();for(const item of snapshot.events){const row=e('div',undefined,'event');row.append(e('time',new Date(item.at).toLocaleString('zh-CN',{hour12:false})),e('span',item.label||'任务控制'),e('span',item.message,item.level));list.append(row)}if(!snapshot.events.length)list.append(e('p','还没有执行记录','muted'))}
function connected(ok){$('connection').textContent=ok?'服务器已连接':'服务器连接中断';$('connectionDot').classList.toggle('live',ok)}
function schedulePoll(){
  clearTimeout(pollTimer);
  if(document.hidden)return;
  const usingItems=snapshot.jobs.some(job=>['items_read','items_use','growth_read','growth_run'].includes(job.action)&&['queued','running'].includes(job.state));
  const active=snapshot.jobs.some(job=>['queued','running','paused'].includes(job.state));
  pollTimer=setTimeout(()=>refresh(false),usingItems?500:active?3000:12000);
}
async function fetchState(){
  const requestedVersion=mutationVersion;
  const full=Boolean($('assets').open||$('growth').open||$('refineRuleDialog').open);
  const path=providerView.url('/api/state?view='+(full?'full':'compact'));
  const headers={};if(stateEtags.has(path))headers['If-None-Match']=stateEtags.get(path);
  const controller=new AbortController();const timeout=setTimeout(()=>controller.abort(),15000);
  try{
    const response=await fetch(path,{cache:'no-store',headers,signal:controller.signal});
    if(response.status===304){connected(true);return}
    if(!response.ok){const error=await response.json().catch(()=>({}));throw Error(error.error||'连接失败')}
    const body=await response.json();
    // A read started before a successful save must not overwrite its receipt
    // or restore the old form values while the next refresh is on its way.
    if(requestedVersion!==mutationVersion){refreshQueued=true;return}
    // Compact responses deliberately omit heavy inventory maps. Keep the last
    // loaded maps, then reapply provider/account filtering after account removal.
    if(!Object.prototype.hasOwnProperty.call(body,'growthStates'))body.growthStates=snapshot.growthStates||{};
    if(!Object.prototype.hasOwnProperty.call(body,'assets'))body.assets=snapshot.assets||{};
    if(!Object.prototype.hasOwnProperty.call(body,'lineups'))body.lineups=snapshot.lineups||{};
    if(!Object.prototype.hasOwnProperty.call(body,'refineRules'))body.refineRules=snapshot.refineRules||{};
    const next=providerView.filterState(body);
    for(const [id,job] of queuedJobs){
      if(next.jobs.some(row=>row.id===id)||job.items.some(item=>!next.accounts.some(a=>a.id===item.account_id)))queuedJobs.delete(id);
      else next.jobs.unshift(job);
    }
    const tag=response.headers.get('ETag');if(tag)stateEtags.set(path,tag);else stateEtags.delete(path);
    // The ETag already represents the projected payload. Avoid serializing
    // every inventory/lineup map again on each poll.
    const key=tag||JSON.stringify(next);const changed=key!==lastSnapshotKey;
    snapshot=next;connected(true);
    if($('accountPageError'))$('accountPageError').hidden=true;
    if(!changed)return;
    lastSnapshotKey=key;
    paint('concurrency',snapshot.tasks,renderConcurrency);
    $('total').textContent=snapshot.accounts.length;
    $('verified').textContent=snapshot.accounts.filter(a=>a.state==='verified').length;
    $('running').textContent=snapshot.jobs.filter(j=>['running','queued','paused'].includes(j.state)).length;
    todayView.render(snapshot);
    if(!providerView.provider){selected.clear();providerView.renderOverview(snapshot);sharedSaltView.render(snapshot);paint('jobs',[snapshot.jobs,snapshot.accounts,snapshot.tasks],renderJobs);providerView.enforceOverview();return}
    const ids=new Set(snapshot.accounts.map(a=>a.id));
    for(const id of selected)if(!ids.has(id))selected.delete(id);
    for(const id of clubs.keys())if(!ids.has(id))clubs.delete(id);
    syncClubSummaries();
    paint('filters',[snapshot.accounts,snapshot.accountGroups,$('gameFilter').value],()=>{
      updateRegionFilter();updateGroupOptions();const groups=[...new Set(snapshot.accounts.map(a=>a.group_name))];
      options($('scheduleGroup'),['全部',...groups],null);
    });
    if(!loadedSchedule){$('scheduleEnabled').checked=snapshot.schedule.enabled;$('scheduleTime').value=snapshot.schedule.time;$('scheduleGroup').value=snapshot.schedule.group;loadedSchedule=true}
    renderAccounts();
    paint('jobs',[snapshot.jobs,snapshot.accounts,snapshot.tasks],renderJobs);
    paint('events',snapshot.events,renderEvents);
    paint('salt',[snapshot.salt,snapshot.accounts],renderSalt);battleView.render(snapshot,selected);arenaView.render(snapshot,selected);progressionView.render(snapshot,selected);growthView.render(snapshot,selected);
    paint('rewards',[snapshot.rewards,snapshot.accounts],renderRewards);
    providerView.restoreDrafts(snapshot);providerView.enforceOverview();
  }catch(error){stateEtags.delete(path);lastSnapshotKey='';paintKeys.clear();connected(false);if(providerView.accountId&&$('accountPageError')){$('accountPageError').textContent=error.message||'暂时无法读取账号，请稍后刷新或返回账号列表。';$('accountPageError').hidden=false}}finally{clearTimeout(timeout)}
}
function refresh(force=true){
  if(refreshFlight){if(force)refreshQueued=true;return refreshFlight}
  clearTimeout(pollTimer);
  refreshFlight=(async()=>{do{refreshQueued=false;await fetchState()}while(refreshQueued)})()
    .finally(()=>{refreshFlight=null;schedulePoll()});
  return refreshFlight;
}
$('assets').addEventListener('toggle',()=>{if($('assets').open){assetsView.render(snapshot,selected,filtered());refresh()}});
document.addEventListener('visibilitychange',()=>{clearTimeout(pollTimer);if(!document.hidden)refresh(false)});

const onboardingView=createOnboardingView({api,onSaved:()=>{refreshSoon();if(providerView.accountId)void accountStatusView.check(true)},toast});
$('selectAll').onchange=()=>{for(const a of filtered())$('selectAll').checked?selected.add(a.id):selected.delete(a.id);renderAccounts()};$('gameFilter').onchange=()=>{selected.clear();updateGroupOptions();renderAccounts()};$('groupFilter').onchange=()=>{selected.clear();renderAccounts()};$('regionFilter').onchange=()=>{selected.clear();renderAccounts()};
$('groupBatchName').oninput=updateGroupControls;
$('groupBatchName').setAttribute('aria-label','目标分组名，可输入新组名');
$('groupAdd').onclick=async()=>{
  const name=$('groupBatchName').value.trim();if(!name||groupingAccounts)return;
  groupingAccounts=true;updateGroupControls();
  try{const result=await api('/api/account-groups',{name});snapshot.accountGroups=result.groups;updateGroupOptions();toast('已添加分组「'+name+'」');refreshSoon()}
  catch(error){toast(error.message)}finally{groupingAccounts=false;updateGroupControls()}
};
$('group').setAttribute('list','groupBatchOptions');
$('editAccountGroup').setAttribute('list','groupBatchOptions');
$('groupBatchSave').onclick=async()=>{
  if(groupingAccounts)return;
  const ids=[...selected],group=$('groupBatchName').value.trim();
  if(!ids.length||!group)return;
  groupingAccounts=true;updateGroupControls();
  try{
    const result=await api('/api/accounts/group',{accountIds:ids,group});
    for(const account of result.accounts||[])snapshot.accounts=snapshot.accounts.map(row=>row.id===account.id?account:row);
    for(const id of ids)selected.delete(id);
    updateGroupOptions();renderAccounts();
    toast('已将 '+ids.length+' 个账号移入「'+group+'」');refreshSoon();
  }catch(error){toast(error.message)}
  finally{groupingAccounts=false;updateGroupControls()}
};
updateGroupControls();
async function run(action){try{if(action.startsWith('salt_')){const accounts=snapshot.accounts.filter(a=>selected.has(a.id));if(!accounts.length||accounts.some(a=>!['创世','梦想','巅峰'].includes(a.game)||a.state!=='verified'))throw Error('请选择已验证的创世、梦想或巅峰账号');if(action==='salt_follow'&&accounts.some(a=>!followReady(a)))throw Error('请先为每个所选账号保存有效的盐场配置');await api('/api/tasks',{kind:action,accountIds:accounts.map(a=>a.id)})}else{await api('/api/jobs',{action,accounts:[...selected]})}toast('任务已加入队列');refreshSoon()}catch(err){toast(err.message)}}
$('probe').onclick=()=>run('probe');$('daily').onclick=()=>run('daily');$('dailyRewards').onclick=()=>run('daily_rewards');$('refresh').onclick=refresh;
$('rewardsRead').onclick=()=>run('daily_rewards_read');
$('accountWelfarePanel').addEventListener('toggle',()=>{
  if(!$('accountWelfarePanel').open||!providerView.accountId)return;
  const id=providerView.accountId,value=snapshot.rewards?.[id];
  const reading=snapshot.jobs.some(j=>j.action==='daily_rewards_read'&&['queued','running','paused'].includes(j.state)&&j.items.some(i=>i.account_id===id));
  if(!reading&&supportsTask('daily_rewards_read',snapshot.accounts.find(a=>a.id===id)||{})&&(!value||Date.now()-value.observedAt*1000>60000))void run('daily_rewards_read');
});
$('scheduleForm').onsubmit=async event=>{event.preventDefault();try{await api('/api/schedule',{enabled:$('scheduleEnabled').checked,time:$('scheduleTime').value,group:$('scheduleGroup').value});toast('定时设置已保存')}catch(err){toast(err.message)}};
refresh();

function renderRewards(){
  const rows=$('rewardsRows');rows.replaceChildren();
  const status={available:'待领',confirmed:'本次已领取',claimed:'今日已领',blocked:'待核实',not_owned:'未拥有',expired:'已过期',uncertain:'结果待核实',rejected:'游戏拒绝',skipped:'未领取'};
  for(const [id,value] of Object.entries(snapshot.rewards||{})){
    const account=snapshot.accounts.find(a=>a.id===id);if(!account)continue;
    const item=e('article');item.dataset.accountId=id;
    item.append(e('b',account.label+' · 签到与卡福利'),e('span','本次已复核领取 '+value.completed+' 项','badge'));
    if(value.signin){const entry=value.signin;item.append(e('p',entry.name+'：'+(status[entry.status]||'待核实')+(entry.reason&&['blocked','skipped'].includes(entry.status)?' · '+entry.reason:''),'reward-signin muted'))}
    for(const card of value.cards||[]){
      const row=e('p',undefined,'reward-card muted');row.dataset.cardId=card.cardId;
      row.append(e('span',card.name+'：'+(status[card.status]||'待核实')));
      if(card.reason&&['blocked','skipped'].includes(card.status))row.append(e('span',' · '+card.reason));
      if(card.expireTime>0)row.append(e('small',' · 有效至 '+new Date(card.expireTime*1000).toLocaleDateString('zh-CN')));
      item.append(row);
    }
    for(const task of value.tasks||[]){
      if(task.status==='blocked')continue;
      item.append(e('p',task.name+'：'+(Number.isSafeInteger(task.points)?task.points+' 分 · ':'')+
        (task.available?'待领 '+task.available+' 项':'暂无待领取'),'muted reward-task'));
    }
    for(const entry of value.blocked||[]){if(value.signin&&entry.feature==='每日签到'||(value.cards||[]).some(c=>c.name===entry.feature))continue;item.append(e('p',entry.feature+'：'+entry.reason,'muted'))}
    if(value.observedAt)item.append(e('small',new Date(value.observedAt*1000).toLocaleString('zh-CN',{hour12:false})));
    rows.append(item);
  }
}
function renderSalt(){const rows=$('saltRows');rows.replaceChildren();const position=p=>p?`(${p.x}, ${p.y})`:'未进场';for(const [id,value] of Object.entries(snapshot.salt||{})){const account=snapshot.accounts.find(a=>a.id===id);if(!account)continue;const item=e('article');item.dataset.accountId=id;item.append(e('b',account.label+' · '+value.self.name));item.append(e('p',`自己：${value.self.state} ${position(value.self.position)}　目标：${value.leader.name} → ${position(value.leader.target)}`));item.append(e('p',(value.note||'已读取状态')+' · '+new Date(value.observedAt*1000).toLocaleTimeString('zh-CN',{hour12:false}),'muted'));rows.append(item)}if(!rows.children.length)rows.append(e('p','选择账号后读取盐场状态','muted'))}
$('saltProbe').onclick=()=>run('salt_probe');$('saltFollow').onclick=()=>run('salt_follow');


function clubEntry(id){if(!clubs.has(id))clubs.set(id,{club:null,follow:null,draft:{legionId:'',leaderRoleId:'',speed:true,mode:'follow',attackMode:'auto',destination:''},loaded:false,loading:false,saving:false,dirty:false,error:''});return clubs.get(id)}
function setClubData(entry,data){
  if(Object.prototype.hasOwnProperty.call(data,'club'))entry.club=data.club||null;
  if(Object.prototype.hasOwnProperty.call(data,'follow'))entry.follow=data.follow||null;
  if(!entry.dirty){
    const sameClub=entry.club&&String(entry.follow?.legionId)===String(entry.club.legionId);
    entry.draft={legionId:entry.club?.legionId||'',leaderRoleId:sameClub?(entry.follow?.leaderRoleId||''):'',speed:entry.follow?.speed!==false,mode:entry.follow?.mode||'follow',attackMode:entry.follow?.attackMode||'auto',destination:entry.follow?.destination||''};
  }else if(String(entry.draft.legionId)!==String(entry.club?.legionId||'')){
    entry.draft={...entry.draft,legionId:entry.club?.legionId||'',leaderRoleId:''};
  }
}
function syncClubSummaries(){for(const a of snapshot.accounts){if(!['创世','梦想','巅峰'].includes(a.game))continue;const entry=clubEntry(a.id);if(entry.dirty||entry.saving||entry.loading)continue;const data={};if(Object.prototype.hasOwnProperty.call(snapshot.follows||{},a.id))data.follow=snapshot.follows[a.id];const club=snapshot.clubs?.[a.id];if(club){const same=String(entry.club?.legionId)===String(club.legionId);data.club={...club,members:Array.isArray(club.members)?club.members:same?(entry.club.members||[]):[]}}setClubData(entry,data)}}
function clubMembers(entry){return Array.isArray(entry.club?.members)?entry.club.members.filter(member=>String(member.roleId)!==String(entry.club.ownRoleId)):[]}
function followReady(account){if(!['创世','梦想','巅峰'].includes(account.game)||account.state!=='verified')return false;const entry=clubs.get(account.id);return !!(entry?.loaded&&!entry.loading&&!entry.saving&&!entry.dirty&&!entry.error&&String(entry.follow?.legionId)===String(entry.club?.legionId)&&(['random','avoid'].includes(entry.follow?.mode)?true:entry.follow?.mode==='direct'?entry.follow.destination:entry.follow?.leaderRoleId&&clubMembers(entry).some(member=>String(member.roleId)===String(entry.follow.leaderRoleId))))}
function primeClubCache(){if(!providerView.accountId)return;for(const account of filtered()){if(clubRequests>=4)break;const entry=clubEntry(account.id);if(!['创世','梦想','巅峰'].includes(account.game)||account.state!=='verified'||entry.loaded||entry.loading)continue;clubRequests++;loadClub(account,false).finally(()=>{clubRequests--;primeClubCache()})}}
async function loadClub(account,live){const entry=clubEntry(account.id);if(entry.loading||entry.saving)return;entry.loading=true;entry.error='';renderClubConfigs();selectionCount();try{const result=live?await api('/api/club/refresh',{accountId:account.id}):await api('/api/club?accountId='+encodeURIComponent(account.id),undefined,'GET');setClubData(entry,result);if(live)toast(account.label+' 的俱乐部名单已读取')}catch(err){entry.error=err.message}finally{entry.loaded=true;entry.loading=false;renderClubConfigs();selectionCount()}}
async function saveFollow(account){const entry=clubEntry(account.id);const direct=entry.draft.mode==='direct',random=['random','avoid'].includes(entry.draft.mode);const member=clubMembers(entry).find(m=>String(m.roleId)===String(entry.draft.leaderRoleId));if(!random&&(!entry.club?.legionId||(!direct&&!member)||(direct&&!entry.draft.destination.trim()))){toast('先读取俱乐部名单，再选择成员或填写目标地块');return}entry.saving=true;entry.error='';renderClubConfigs();selectionCount();try{const result=await api('/api/salt/settings',{accountId:account.id,legionId:entry.club?.legionId,leaderRoleId:member?.roleId,...entry.draft});entry.dirty=false;setClubData(entry,result);toast(account.label+' 的盐场配置已保存')}catch(err){entry.error=err.message}finally{entry.saving=false;renderClubConfigs();selectionCount()}}
function renderClubConfigs(){
const accounts=filtered().filter(a=>['创世','梦想','巅峰'].includes(a.game));const signature=JSON.stringify(accounts.map(a=>({id:a.id,label:a.label,state:a.state,selected:selected.has(a.id),entry:clubEntry(a.id)})));if(signature===clubRenderKey)return;clubRenderKey=signature;
const rows=$('saltConfigs'),active=document.activeElement;
const focus=rows.contains(active)&&active.getAttribute('aria-label')?{label:active.getAttribute('aria-label'),start:active.selectionStart,end:active.selectionEnd}:null;
rows.replaceChildren();if(!accounts.length){rows.append(e('p','当前列表没有支持盐场的账号。','muted'));return}
for(const account of accounts){
const entry=clubEntry(account.id),club=entry.club,locked=entry.loading||entry.saving||account.state!=='verified';
const article=e('article',undefined,'salt-config'+(selected.has(account.id)?' selected':''));article.dataset.accountId=account.id;
const heading=e('div',undefined,'salt-config-heading'),title=e('div');title.append(e('b',account.label),e('small',account.summary.name||''));heading.append(title);
const read=e('button',entry.loading?'正在读取…':'读取俱乐部名单');read.type='button';read.disabled=locked;read.onclick=()=>loadClub(account,true);heading.append(read);article.append(heading);
if(['random','avoid'].includes(entry.draft.mode))article.append(e('p','优先脚下和附近可刨目标；避战模式跳过驻敌和来袭目标，遇敌换点，无安全目标时回本方大本营。其他俱乐部大本营开场20分钟内不可进入。','muted'));
article.append(e('p',club?.legionId?`${club.name||'当前俱乐部'} · ${club.members?.length||0} 位成员`:'先验证账号并读取俱乐部名单。','salt-club-summary'));
const fields=e('div',undefined,'salt-config-fields');
const field=(caption,node)=>{const label=e('label',undefined,'field');label.append(document.createTextNode(caption),node);fields.append(label)};
const select=(caption,values,current,change)=>{const node=e('select');node.setAttribute('aria-label',account.label+' '+caption);for(const [value,text] of values){const option=e('option',text);option.value=value;node.append(option)}node.value=current;node.disabled=locked;node.onchange=()=>{change(node.value);entry.dirty=true;renderClubConfigs();selectionCount()};field(caption,node);return node};
select('行动方式',[['follow','跟随成员'],['random','随机刨地'],['avoid','避战刨地'],['direct','指定地块']],entry.draft.mode||'follow',v=>entry.draft.mode=v);
const direct=entry.draft.mode==='direct',random=['random','avoid'].includes(entry.draft.mode);
if(direct){const input=e('input');input.value=entry.draft.destination||'';input.placeholder='高山12 或 34,10';input.maxLength=40;input.disabled=locked;input.setAttribute('aria-label',account.label+' 目标地块');input.oninput=()=>{entry.draft.destination=input.value;entry.dirty=true;save.disabled=locked||!club?.legionId||!input.value.trim();note.textContent='有未保存的修改。';selectionCount()};field('目标地块',input)}
else if(!random){const values=[['','请选择成员'],...clubMembers(entry).map(m=>[String(m.roleId),m.name+' · '+({1:'团长',2:'副团长',999:'成员'}[m.job]||'成员')])];const member=select('跟随成员',values,String(entry.draft.leaderRoleId||''),v=>entry.draft.leaderRoleId=v);member.disabled=locked||!club?.legionId}
if(!random)select('到达后',[['auto','自动刨地 / 点人'],['none','仅移动'],['building','刨地'],['player','点人']],entry.draft.attackMode||'auto',v=>entry.draft.attackMode=v);
const speedLabel=e('label',undefined,'salt-speed'),speed=e('input');speed.type='checkbox';speed.checked=entry.draft.speed;speed.disabled=locked;speed.setAttribute('aria-label',account.label+' 使用金砖加速');speed.onchange=()=>{entry.draft.speed=speed.checked;entry.dirty=true;renderClubConfigs();selectionCount()};speedLabel.append(speed,document.createTextNode('连续金砖加速'));fields.append(speedLabel);
const save=e('button',entry.saving?'正在保存…':'保存此号配置');save.type='button';save.className='primary';save.disabled=locked||!entry.dirty||(!random&&(!club?.legionId||(direct?!entry.draft.destination?.trim():!entry.draft.leaderRoleId)));save.onclick=()=>saveFollow(account);fields.append(save);article.append(fields);
const saved=entry.follow;const stale=saved&&String(saved.legionId)!==String(club?.legionId);const absent=saved&&(!saved.mode||saved.mode==='follow')&&!clubMembers(entry).some(m=>String(m.roleId)===String(saved.leaderRoleId));
const message=entry.error||(entry.dirty?'有未保存的修改。':stale?'俱乐部已变化，请重新保存。':absent?'成员已不在名单，请重新选择。':saved?`已保存：${saved.mode==='avoid'?'避战刨地':saved.mode==='avoid'?'避战刨地':saved.mode==='avoid'?'避战刨地':saved.mode==='avoid'?'避战刨地':saved.mode==='random'?'随机刨地':saved.mode==='direct'?saved.destination:saved.leaderName} · ${({auto:'自动刨地 / 点人',none:'仅移动',building:'刨地',player:'点人'})[saved.attackMode||'auto']} · ${saved.speed?'金砖加速':'普通行军'}`:'尚未保存此号配置。');
const note=e('p',message,'salt-config-note'+(entry.error||stale||absent?' error':entry.dirty?' unsaved':''));article.append(note);rows.append(article)
}
if(focus)queueMicrotask(()=>{const node=[...rows.querySelectorAll('[aria-label]')].find(n=>n.getAttribute('aria-label')===focus.label);if(node&&!node.disabled){node.focus({preventScroll:true});if(typeof focus.start==='number'&&node.setSelectionRange)node.setSelectionRange(focus.start,focus.end)}});
}
