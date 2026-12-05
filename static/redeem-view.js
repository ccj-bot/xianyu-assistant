'use strict';

window.createRedeemView = function ({api, onQueued, toast}) {
  const get = id => document.getElementById(id);
  const controls = {provider: get('redeemProvider'), codes: get('redeemCodes'),
    save: get('redeemSave'), run: get('redeemRun'), status: get('redeemStatus'), rows: get('redeemRows')};
  if (Object.values(controls).some(value => !value)) return {render() {}};
  const names = {cs: '创世', wushuang: '无双', dream: '梦想',dianfeng:'巅峰'};
  const providers = {创世: 'cs', 无双: 'wushuang', 梦想: 'dream',巅峰:'dianfeng'};
  const resultNames = {confirmed: '兑换记录已复核', acknowledged: '已返回奖励回执', already_redeemed: '已兑换过', invalid: '兑换码无效',
    expired: '兑换码已过期', conditions_not_met: '尚未满足领取条件',
    uncertain: '结果待核实', rejected: '游戏拒绝'};
  const taskNames = {queued: '排队中', running: '执行中', done: '本次结束',
    partial: '部分完成', uncertain: '结果待核实', failed: '执行失败',
    paused: '已暂停', stopped: '已停止', interrupted: '已中断'};
  const drafts = new Map();
  let snapshot = {accounts: [], tasks: [], redeemCodes: {}, redemptions: {}}, selected = new Set();
  let saved = {cs: null, wushuang: null, dream: null,dianfeng:null}, busy = false, current = controls.provider.value;
  const node = (tag, text, cls) => {
    const value = document.createElement(tag);
    if (text !== undefined) value.textContent = text;
    if (cls) value.className = cls;
    return value;
  };
  const validProvider = provider => Object.prototype.hasOwnProperty.call(names, provider);
  const textCodes = text => text.split(/\r\n|\n|\r/).filter(line => line.trim() !== '');
  const book = value => Array.isArray(value) && value.every(code => typeof code === 'string') ? value.slice() : null;

  controls.save.type = 'button'; controls.run.type = 'button';
  controls.status.setAttribute('role', 'status'); controls.status.setAttribute('aria-live', 'polite');
  controls.rows.setAttribute('aria-live', 'polite');
  if (!validProvider(current)) {current = 'cs'; controls.provider.value = current;}

  function draft(provider) {
    if (!drafts.has(provider)) drafts.set(provider, {text: '', dirty: false, loaded: false, notice: '', error: false});
    return drafts.get(provider);
  }
  function syncBooks(value) {
    const incoming = value && typeof value === 'object' && !Array.isArray(value) ? value : {};
    for (const provider of Object.keys(names)) {
      saved[provider] = book(incoming[provider]);
      const entry = draft(provider);
      if (saved[provider] !== null && !entry.dirty) {
        entry.text = saved[provider].join('\n'); entry.loaded = true;
      }
    }
    const entry = draft(current);
    if (controls.codes.value !== entry.text) controls.codes.value = entry.text;
  }
  function chosen() {
    return (Array.isArray(snapshot.accounts) ? snapshot.accounts : [])
      .filter(account => selected.has(String(account.id)));
  }
  function runReason() {
    if (busy) return '正在提交，请稍候';
    const accounts = chosen();
    if (!accounts.length || accounts.length !== selected.size) return '请先在上方勾选账号';
    if (accounts.some(account => account.state !== 'verified')) return '请先验证所有勾选账号的连接';
    const spec = (Array.isArray(snapshot.tasks) ? snapshot.tasks : []).find(task => task.action === 'redeem_codes');
    if (!spec || !Array.isArray(spec.providers)) return '服务器暂未开放批量兑换码任务';
    if (accounts.some(account => !spec.providers.includes(providers[account.game]))) return '勾选账号中有暂不支持兑换码的游戏端';
    if (Number.isSafeInteger(spec.max_accounts) && accounts.length > spec.max_accounts) return '所选账号超过此任务的批量上限';
    const involved = [...new Set(accounts.map(account => providers[account.game]))];
    if (involved.some(provider => !Array.isArray(saved[provider]))) return '所选游戏端的已保存码库尚未读取';
    if (involved.every(provider => (draft(provider).dirty?textCodes(draft(provider).text):saved[provider]).length === 0)) return involved.map(provider => names[provider]).join('、') + '尚无兑换码，请先添加';
    return '';
  }
  function saveReason() {
    if (busy) return '正在提交，请稍候';
    if (!validProvider(current)) return '请选择游戏端';
    if (!Array.isArray(saved[current])) return '请先读取服务器保存的码库';
    if (!draft(current).dirty) return '当前码库没有未保存修改';
    return '';
  }
  function updateStatus() {
    const entry = draft(current), savedCount = saved[current]?.length;
    const lines = [names[current] + '：' + (savedCount === undefined ? '码库尚未读取。' : savedCount ? '已保存 ' + savedCount + ' 个码。' : '暂无兑换码，可每行添加一个。')];
    if (entry.dirty) lines.push('点击“保存并兑换”可直接使用当前输入。');
    if (entry.notice) lines.push(entry.notice);
    const accounts = chosen();
    if (accounts.length) {
      const groups = new Map();
      for (const account of accounts) {
        const provider = providers[account.game];
        groups.set(provider, (groups.get(provider) || 0) + 1);
      }
      lines.push('本次按各号所属端的码库兑换：' + [...groups].map(([provider, count]) =>
        (names[provider] || '未知端') + ' ' + count + ' 号 · ' +
        (saved[provider] === null || saved[provider] === undefined ? '码库待读取'
          : (draft(provider).dirty?textCodes(draft(provider).text):saved[provider]).length + ' 个码')).join('；') + '。');
      const reason = runReason();
      if (reason && !busy) lines.push(reason + '。');
    } else lines.push('在上方勾选账号，可混选创世、无双和梦想；各号分别使用所属端的码库。');
    controls.status.textContent = lines.join('\n');
    controls.status.classList.toggle('redeem-status-error', entry.error);
  }
  function updateControls() {
    const saving = saveReason(), running = runReason();
    controls.save.disabled = Boolean(saving); controls.save.title = saving;
    controls.run.disabled = Boolean(running); controls.run.title = running;
    controls.run.textContent=busy?'正在提交…':chosen().some(a=>draft(providers[a.game]).dirty)?'保存并兑换':'执行兑换';
    controls.provider.disabled = busy; controls.codes.disabled = busy;
    controls.save.setAttribute('aria-busy', String(busy)); controls.run.setAttribute('aria-busy', String(busy));
    updateStatus();
  }
  function observedAt(value) {
    if (typeof value !== 'number' || !Number.isSafeInteger(value) || value <= 0) return '时间待核实';
    const date = new Date(value * 1000);
    return Number.isNaN(date.getTime()) ? '时间待核实'
      : date.toLocaleString('zh-CN', {timeZone: 'Asia/Shanghai', hour12: false}) + '（北京时间）';
  }
  function renderRows() {
    controls.rows.replaceChildren();
    const accounts = chosen();
    const visible = selected.size ? accounts : (Array.isArray(snapshot.accounts) ? snapshot.accounts : [])
      .filter(account => snapshot.redemptions?.[account.id]);
    if (!visible.length) {
      controls.rows.append(node('p', '尚无兑换记录。勾选账号后，可按各端保存的兑换码批量执行。', 'muted'));
      return;
    }
    for (const account of visible) {
      const article = node('article', undefined, 'redeem-account'); article.dataset.accountId = String(account.id);
      const heading = node('div', undefined, 'redeem-account-heading'), identity = node('div');
      identity.append(node('b', account.label || '未命名账号'));
      identity.append(node('small', [account.game, account.summary?.name, account.group_name]
        .filter(value => typeof value === 'string' && value).join(' · ')));
      const state = snapshot.redemptions?.[account.id];
      heading.append(identity, node('span', state ? taskNames[state.status] || '状态待核实' : '尚未兑换',
        'badge ' + (state?.status === 'uncertain' || state?.status === 'failed' ? 'bad' : state?.status === 'running' ? 'pending' : '')));
      article.append(heading);
      if (!state || typeof state !== 'object' || Array.isArray(state)) {
        const provider = providers[account.game];
        article.append(node('p', account.state !== 'verified' ? '请先完成连接验证。'
          : Array.isArray(saved[provider]) && !saved[provider].length ? names[provider] + '暂无已保存的兑换码，此号将跳过。'
            : '此号尚无兑换记录。', 'muted'));
        controls.rows.append(article); continue;
      }
      article.append(node('p', '记录时间：' + observedAt(state.observedAt), 'redeem-observation'));
      const results = Array.isArray(state.results) ? state.results : [];
      if (!results.length) article.append(node('p', '当前记录没有逐码结果。', 'muted'));
      const list = node('div', undefined, 'redeem-result-list');
      for (const result of results) {
        if (!result || typeof result !== 'object') continue;
        const row = node('div', undefined, 'redeem-result');
        row.append(node('code', result.code === null || result.code === undefined ? '兑换码未知' : String(result.code)));
        const status = typeof result.status === 'string' ? result.status : 'unknown';
        const label = resultNames[status] || '状态待核实（' + status + '）';
        row.append(node('span', label, 'badge ' + (status === 'confirmed' ? 'good'
          : ['uncertain', 'rejected', 'invalid', 'expired'].includes(status) ? 'bad' : 'pending')));
        if (result.note !== null && result.note !== undefined && String(result.note)) row.append(node('p', String(result.note), 'redeem-result-note'));
        list.append(row);
      }
      article.append(list);
      if (state.status === 'uncertain' || results.some(result => result?.status === 'uncertain')) {
        article.append(node('p', '有操作结果待核实；本次记录不会触发自动重发。', 'redeem-uncertain'));
      }
      controls.rows.append(article);
    }
  }
  async function refreshAfterRequest() {
    if (typeof onQueued === 'function') await onQueued();
  }
  controls.codes.addEventListener('input', () => {
    const entry = draft(current); entry.text = controls.codes.value;
    entry.dirty = entry.text !== (saved[current] || []).join('\n');
    entry.notice = ''; entry.error = false; updateControls();
  });
  controls.provider.addEventListener('change', () => {
    if (busy) {controls.provider.value = current; return;}
    const provider = controls.provider.value;
    if (!validProvider(provider)) {controls.provider.value = current; return;}
    current = provider; controls.codes.value = draft(current).text; updateControls();
  });
  controls.save.onclick = async () => {
    const reason = saveReason();
    if (reason) {if (!busy) toast(reason); return;}
    const provider = current, entry = draft(provider), codes = textCodes(entry.text);
    busy = true; entry.notice = '正在保存此端码库…'; entry.error = false; updateControls();
    let confirmed = false;
    try {
      const response = await api('/api/redeem-codes', {provider, codes});
      const all = response?.codes;
      if (!all || book(all[provider]) === null) throw Error('保存返回内容不完整，请刷新核对');
      entry.dirty = false;
      syncBooks(all); snapshot = {...snapshot, redeemCodes: all};
      entry.notice = names[provider] + '码库已保存，共 ' + saved[provider].length + ' 个码。';
      confirmed = true; toast(entry.notice);
    } catch (error) {
      entry.error = true; entry.notice = '保存结果待核实，当前输入已保留。';
      toast(error?.message || entry.notice);
    }
    try {await refreshAfterRequest();}
    catch {if (confirmed) toast('码库已保存，刷新暂未完成，请稍后查看');}
    finally {busy = false; updateControls(); renderRows();}
  };
  controls.run.onclick = async () => {
    const reason = runReason();
    if (reason) {if (!busy) toast(reason); return;}
    const accounts = chosen().map(account => account.id);
    busy = true; updateControls();
    let queued = false;
    try {
      for(const provider of new Set(chosen().map(a=>providers[a.game]))){
        const entry=draft(provider);if(!entry.dirty)continue;
        const response=await api('/api/redeem-codes',{provider,codes:textCodes(entry.text)});
        if(!response?.codes||!Array.isArray(response.codes[provider]))throw Error('码库尚未保存成功，未提交兑换');
        saved[provider]=response.codes[provider].slice();entry.text=saved[provider].join('\n');entry.dirty=false;
      }
      await api('/api/jobs', {action: 'redeem_codes', accounts, options: {}});
      queued = true; toast('各端兑换码任务已加入队列');
    } catch (error) {toast(error?.message || '任务提交结果待核实，请先查看任务记录');}
    try {await refreshAfterRequest();}
    catch {if (queued) toast('任务已提交，刷新暂未完成，请稍后查看');}
    finally {busy = false; updateControls();}
  };
  updateControls();
  return {render(next, selection) {
    snapshot = next && typeof next === 'object' ? next : {accounts: [], tasks: [], redeemCodes: {}, redemptions: {}};
    selected = new Set(selection && typeof selection[Symbol.iterator] === 'function' ? [...selection].map(String) : []);
    syncBooks(snapshot.redeemCodes); updateControls(); renderRows();
  }};
};
