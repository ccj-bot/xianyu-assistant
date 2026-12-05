'use strict';
window.createItemsView = function ({api, onQueued, toast}) {
  const node = (tag, text, cls) => {const n = document.createElement(tag); if (text !== undefined) n.textContent = text; if (cls) n.className = cls; return n;};
  const c = Object.fromEntries(['Account', 'Read', 'Run', 'Rows', 'Status', 'Scope'].map(key => [key, document.getElementById('items' + key)]));
  if (Object.values(c).some(value => !value)) return {render() {}};
  const key = 'xianyu.items-quantities.v2:' + (window.providerView?.provider || 'overview') + (window.providerView?.accountId ? ':' + window.providerView.accountId : '');
  let quantities = {}, snapshot = {accounts: [], tasks: []}, selected = new Set(), current = '', busy = false, signature = '', notice = '';
  const opened = new Map();
  const submittedJobs = new Map();
  const repeatButton=document.getElementById('itemsRepeat'),quick=document.getElementById('itemsQuick'),progress=document.getElementById('itemsProgress');
  let lastRuns={};try{const saved=JSON.parse(sessionStorage.getItem(key+':last-runs')||'{}');if(saved&&typeof saved==='object'&&!Array.isArray(saved))lastRuns=saved}catch{}
  const selectionKey=()=>accounts().map(a=>a.id).sort().join('|');
  try {const value = JSON.parse(sessionStorage.getItem(key) || '{}'); if (value && typeof value === 'object' && !Array.isArray(value)) quantities = value;} catch { /* no storage */ }
  const number = value => typeof value === 'string' && /^\d{1,80}$/.test(value) ? BigInt(value) : null;
  const amount = value => value === null ? '未知' : String(value).replace(/\B(?=(\d{3})+(?!\d))/g, ',');
  const save = () => {try {sessionStorage.setItem(key, JSON.stringify(quantities));} catch { /* no storage */ }};
  const plans = () => Object.fromEntries(Object.entries(quantities).filter(([, value]) => number(value) !== null && number(value) > 0n));
  const accounts = () => (snapshot.accounts || []).filter(a => selected.has(a.id));
  const task = action => (snapshot.tasks || []).find(task => task.action === action);
  const view = id => snapshot.itemUse?.[id];
  const active = id => {const rows=(snapshot.jobs||[]).filter(job=>['queued','running','paused'].includes(job.state)&&(job.items||[]).some(item=>(item.account_id||item.accountId)===id&&['queued','running','paused'].includes(item.state)));return rows.find(job=>job.items.some(item=>(item.account_id||item.accountId)===id&&['running','paused'].includes(item.state)))||rows[rows.length-1]};
  const runReason = (requested=plans()) => {
    if (!window.providerView?.provider) return '请先进入对应游戏端。';
    if (busy) return '正在提交，请稍候。';
    const targets = accounts(), spec = task('items_use');
    if (!spec) return '此端尚未开放道具使用。';
    if (!targets.length || targets.length !== selected.size) return '请在上方勾选本端账号。';
    if (targets.some(a => a.state !== 'verified')) return '请先验证所选账号连接。';
    if (targets.some(a => submittedJobs.has(a.id))) return '正在同步排队回执。';
    if (!Object.keys(requested).length) return '请明确填写至少一种道具的使用数量。';
    if (Number.isSafeInteger(spec.max_accounts) && targets.length > spec.max_accounts) return '所选账号超过批量上限。';
    for (const a of targets) {
      const stock = view(a.id);
      if (!stock || !Array.isArray(stock.items) || !stock.items.length) continue;
      for (const id of Object.keys(requested)) {
        const item = stock.items.find(item => String(item.itemId) === id);
        if (!item?.supported) return '所选账号中有尚未开放的道具，请调整数量。';
      }
    }
    return '';
  };
  const update = () => {
    const targets = accounts(), spec = task('items_read');
    c.Read.disabled = busy || !window.providerView?.provider || !spec || !targets.length || targets.some(a => a.state !== 'verified' || submittedJobs.has(a.id) || active(a.id)) ||
      (Number.isSafeInteger(spec?.max_accounts) && targets.length > spec.max_accounts);
    const reason = runReason(); c.Run.disabled = Boolean(reason); c.Run.title = reason;
    c.Run.textContent = busy ? '正在提交…' : targets.some(a => active(a.id)) ? '排队使用道具' : '使用已选道具';
    const requested = plans();
    c.Scope.textContent = targets.length ? '操作范围：' + targets.map(a => a.label).join('、') + '。本次数量：' +
      (Object.entries(requested).map(([id, quantity]) => '道具 ' + id + ' × ' + amount(quantity)).join('；') || '尚未填写') + '。' : '';
    c.Status.textContent = notice || reason || (targets.some(a=>active(a.id))?'本号已有任务；新提交的道具操作会排队接续。':'按本次数量执行，开始时自动读取库存。');
    for (const field of c.Rows.querySelectorAll('input,button')) field.disabled = busy || field.dataset.available !== 'true';
    if(repeatButton){repeatButton.disabled=!lastRuns[selectionKey()]||Boolean(runReason(lastRuns[selectionKey()]||{}));repeatButton.title=lastRuns[selectionKey()]?'再次使用上次提交的道具种类与数量':'先执行一次道具操作'}
    if(quick)for(const b of quick.querySelectorAll('button'))b.disabled=Boolean(runReason({'1001':b.dataset.quantity}));
    renderProgress();
  };
  function renderProgress(){
    if(!progress)return;progress.replaceChildren();
    const targets=accounts();let shown=false;
    for(const a of targets){
      const data=view(a.id),job=active(a.id),submitted=submittedJobs.get(a.id),pending=job&&['items_use','items_read'].includes(job.action);
      const matching=!job||data?.jobId===job.id;
      if(!busy&&!pending&&!submitted&&!(data&&data.status!=='read'))continue;
      shown=true;const row=node('div',undefined,'item-progress-row');
      const item=job?.items?.find(i=>(i.account_id||i.accountId)===a.id);
      let text='';
      if(busy)text='正在提交…';
      else if((pending||submitted)&&(!matching||!data))text=job?.state==='queued'?'排队中，轮到本号会自动开始':item?.step==='连接验证'?'正在连接游戏并读取库存…':item?.step||'已提交，等待执行…';
      else if(data){
        const confirmed=Object.values(data.confirmedQuantities||{}).reduce((n,v)=>n+(number(v)||0n),0n);
        const requested=Object.values(data.requestedQuantities||{}).reduce((n,v)=>n+(number(v)||0n),0n);
        const parts=Object.entries(data.requestedQuantities||{}).map(([id,v])=>(data.items?.find(i=>String(i.itemId)===id)?.name||'道具 '+id)+' '+amount(number(data.confirmedQuantities?.[id])||0n)+' / '+amount(number(v)));
        const state={running:'执行中',done:'已完成',partial:'部分完成',uncertain:'结果待核对',interrupted:'已停止'}[data.status]||data.status;
        text=state+' · '+parts.join('；');
        if(data.status==='running'&&data.blocked?.some(b=>b.reason==='cooldown'))text+=' · 等待游戏冷却';
        if(requested>0n){const bar=node('progress');bar.max=100;bar.value=Number(confirmed*100n/requested);bar.setAttribute('aria-label',a.label+' 道具完成进度');row.append(bar)}
      }
      row.prepend(node('b',a.label),node('span',text));progress.append(row);
    }
    progress.hidden=!shown;
  }
  const renderBody = () => {
    const stock = view(current), rows = Array.isArray(stock?.items) && stock.items.length ? stock.items :
      [[1001, '招募令'], [2001, '木箱'], [2002, '青铜宝箱'], [2003, '黄金宝箱'], [2004, '铂金宝箱']]
        .map(([itemId, name]) => ({itemId, name, supported: true}));
    const value = JSON.stringify([current, rows]); if (signature === value) return; signature = value;
    c.Rows.replaceChildren();
    if (!rows.length) {c.Rows.append(node('p', '读取本号库存后显示道具和可用数量。', 'muted')); return;}
    for (const item of rows.filter(item => item.supported === true)) {
      const id = String(item.itemId), known = item.known === true ? number(item.quantity) : null;
      const row = node('article', undefined, 'item-use-row'); row.dataset.itemId = id;
      const name = node('div', undefined, 'item-use-name'); name.append(node('b', item.name || '道具 ' + id), node('small', '本次数量'));
      const inventory = node('div', undefined, 'item-use-stock');
      inventory.append(node('small', item.complete === false ? '已知可用' : '可用库存'), node('b', amount(known)));
      const controls = node('div', undefined, 'item-quantity'), minus = node('button', '−'), input = node('input'), plus = node('button', '+');
      minus.type = plus.type = 'button'; input.type = 'text'; input.inputMode = 'numeric'; input.pattern = '[0-9]*';
      input.value = number(quantities[id]) !== null ? quantities[id] : '0';
      input.setAttribute('aria-label', (item.name || id) + ' 每号最多使用数量');
      minus.setAttribute('aria-label', '减少 ' + (item.name || id)); plus.setAttribute('aria-label', '增加 ' + (item.name || id));
      const available = item.supported === true;
      for (const field of [minus, input, plus]) {field.dataset.available = String(available); field.disabled = busy || !available;}
      const change = raw => {
        const parsed = number(raw); if (parsed === null) {input.value = quantities[id] || '0'; return;}
        quantities[id] = String(parsed); input.value = quantities[id]; save(); notice = ''; update(); renderCards();
      };
      minus.onclick = () => {const value = number(input.value) || 0n; change(String(value > 0n ? value - 1n : 0n));};
      plus.onclick = () => change(String((number(input.value) || 0n) + 1n)); input.onchange = () => change(input.value); input.oninput = () => change(input.value);
      controls.append(minus, input, plus);
      const presets=node('div',undefined,'item-presets');
      for(const value of ['10','100','500','1000',...(known!==null?['全部']:[])]){
        const b=node('button',value);b.type='button';b.dataset.available='true';b.setAttribute('aria-label',(item.name||id)+' 选择 '+value);b.onclick=()=>change(value==='全部'?String(known):value);presets.append(b);
      }
      inventory.title = item.complete === false ? '仅统计已确认可用的库存' : '可用库存';
      row.append(name, inventory, controls,presets); c.Rows.append(row);
    }
  };
  const cards = node('div', undefined, 'item-account-records'); c.Rows.after(cards);
  const renderCards = () => {
    cards.replaceChildren();
    const visible = selected.size ? accounts() : snapshot.accounts || [];
    for (const a of visible) {
      const data = view(a.id), detail = node('details', undefined, 'item-account-card'), heading = node('summary');
      detail.dataset.accountId = a.id; detail.open = opened.get(a.id) === true;
      detail.addEventListener('toggle', () => opened.set(a.id, detail.open));
      heading.append(node('b', a.label), node('span', data ? '已有库存记录' : '尚未同步', 'badge')); detail.append(heading);
      if (data?.status && data.status !== 'read') {
        const names = {running: '执行中', done: '已完成', partial: '部分完成', uncertain: '结果待核实', interrupted: '已中断'};
        const progress = Object.entries(data.confirmedQuantities || {}).map(([id, count]) => {
          const item = data.items?.find(item => String(item.itemId) === id);
          return (item?.name || '道具 ' + id) + ' ' + amount(number(count)) + ' / ' + amount(number(data.requestedQuantities?.[id]));
        }).join('；');
        heading.append(node('span', (names[data.status] || data.status) + (progress ? ' · ' + progress : '')));
      }
      const body = node('div', undefined, 'item-account-body');
      for (const id of Object.keys(plans())) {
        const item = data?.items?.find(item => String(item.itemId) === id);
        body.append(node('p', (item?.name || '道具 ' + id) + ' · 可用 ' + amount(item?.known === true ? number(item.quantity) : null)));
      }
      for (const result of Array.isArray(data?.results) ? data.results : []) body.append(node('p', '道具 ' + result.itemId + ' · ' + (result.note || '执行状态待核实')));
      if (!body.children.length) body.append(node('p', '点击使用时自动读取库存。', 'muted'));
      detail.append(body); cards.append(detail);
    }
  };
  c.Account.onchange = () => {current = c.Account.value; signature = ''; renderBody(); update();};
  const submit = async (action,override) => {
    const requested = override||plans();
    if (action === 'items_use' ? Boolean(runReason(requested)) : c.Read.disabled) return;
    // One click completes the entered quantity. Native batches are ten; a
    // recruit remainder uses single draws. Do not silently stop at 100 batches.
    const batches = Object.entries(requested).reduce((total, [id, quantity]) => {
      const n = number(quantity);
      return total + (id === '1001' ? n / 10n + n % 10n : (n + 9n) / 10n);
    }, 0n);
    const ids = accounts().map(a => a.id), options = action === 'items_use' ?
      {quantities: requested, maxActions: Number(batches > 5000n ? 5000n : batches || 1n)} : {};
    busy = true; notice = ''; update();
    try {
      const result = await api('/api/jobs', {action, accounts: ids, options});
      if(action==='items_use'){lastRuns[selectionKey()]={...requested};try{sessionStorage.setItem(key+':last-runs',JSON.stringify(lastRuns))}catch{}}
      for (const id of ids) submittedJobs.set(id, result.id);
      notice = action === 'items_read' ? '正在读取库存。' : '正在使用道具，进度会自动更新。'; toast(notice);
    }
    catch (error) {notice = error.message||'提交失败，请重试。'; toast(notice);}
    // A click is a queue submission, so do not block the control on a full
    // state refresh. The normal poll will show the receipt and progress.
    busy = false; update(); renderCards();
    Promise.resolve(onQueued()).catch(() => {});
  };
  c.Read.onclick = () => submit('items_read'); c.Run.onclick = () => submit('items_use');
  if(repeatButton)repeatButton.onclick=()=>submit('items_use',lastRuns[selectionKey()]);
  if(quick)for(const quantity of ['10','100','500','1000']){const b=node('button','招募 '+quantity+' 次');b.type='button';b.dataset.quantity=quantity;b.onclick=event=>{if(event.detail>1)return;submit('items_use',{'1001':quantity})};quick.append(b)}
  return {render(next, selection) {
    snapshot = next || {accounts: [], tasks: []}; selected = new Set(selection || []);
    for (const [id, jobId] of submittedJobs) {
      if ((snapshot.jobs || []).some(job => job.id === jobId) || !snapshot.accounts.some(a => a.id === id)) {
        submittedJobs.delete(id); notice = '';
      }
    }
    const previous = current; c.Account.replaceChildren();
    for (const a of snapshot.accounts || []) {const option = node('option', a.label); option.value = a.id; c.Account.append(option);}
    current = snapshot.accounts.some(a => a.id === previous) ? previous : snapshot.accounts[0]?.id || ''; c.Account.value = current;
    renderBody(); renderCards(); update();
  }};
};
