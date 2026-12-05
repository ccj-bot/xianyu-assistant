'use strict';

// One stable editor for a shared, explicit target. Policies and opponent
// qualification are owned by the server; the browser only queues the target.
window.createArenaView = function ({api, onQueued, toast}) {
  const container = document.getElementById('arenaEditor');
  if (!container) return {render() {}};
  const node = (tag, text, cls) => {
    const value = document.createElement(tag);
    if (text !== undefined) value.textContent = text;
    if (cls) value.className = cls;
    return value;
  };
  const providers = {创世: 'cs', 无双: 'wushuang', 梦想: 'dream', 巅峰: 'dianfeng'};
  const activeStates = new Set(['queued', 'running', 'paused']);
  const states = {queued: '排队中', running: '执行中', paused: '已暂停', done: '本次结束',
    partial: '部分完成', blocked: '未执行', failed: '执行失败', uncertain: '结果待核实',
    interrupted: '已中断', stopped: '已停止', rejected: '请求被拒绝'};
  const phases = {reading: '读取当前状态', history: '读取历史战绩', sparring: '切磋筛选', fighting: '正式挑战', finished: '已结束'};
  const reasons = {
    runtime_missing: '当前竞技场规则尚未核实', battle_version_unknown: '当前战斗版本尚未核实',
    ticket_item_unknown: '竞技场门票状态未知', team_unknown: '竞技阵容状态未知',
    identity_changed: '角色或区服已变化', sparring_mismatch: '切磋回执与当前对手不一致',
    sparring_unresolved: '切磋结果待核实', no_qualified_target: '当前没有通过切磋筛选的对手',
    transport_uncertain: '请求结果待核实，未自动重发', phase_changed: '竞技场阶段已变化',
    battle_limit: '已达到本次执行上限', target_reached: '已达到目标名次',
  };
  const value = item => item === null || item === undefined ? '未知' : String(item);
  const heading = node('h3', '竞技场冲榜与守榜');
  const rules = node('p', '优先挑战历史最近交手获胜的对手，关闭切磋也可选；最近落败的先跳过，无战绩的切磋 10 场至少 6 胜后挑战。门票大于 10 张，北京时间 06:00–22:00。', 'muted');
  const controls = node('div', undefined, 'weekly-actions');
  const label = node('label', '目标前 N 名', 'field');
  const target = node('input'), run = node('button', '按战绩筛选并冲榜');
  target.id = 'arenaTargetRank'; target.type = 'text'; target.inputMode = 'numeric';
  target.pattern = '[0-9]*'; target.placeholder = '填写目标名次'; target.maxLength = 7;
  target.setAttribute('aria-label', '竞技场目标前 N 名'); target.required = true;
  run.id = 'arenaRun'; run.type = 'button'; label.append(target); controls.append(label, run);
  const autoControls = node('div', undefined, 'weekly-actions');
  const startGuard = node('button', '按已保存目标开启今日守榜'), stopGuard = node('button', '停止所选账号守榜');
  startGuard.id = 'arenaGuardStart'; stopGuard.id = 'arenaGuardStop';
  startGuard.type = stopGuard.type = 'button'; autoControls.append(startGuard, stopGuard);
  const autoHint = node('p', '各号分别保存目标后开启。服务器自动冲榜，达到目标后每分钟查榜，掉榜补打，22:00 自动结束。关闭网页仍运行，次日需重新开启。', 'muted');
  const guards = node('div', undefined, 'job-list'); guards.id = 'arenaGuards';
  const status = node('p', '', 'muted'), scope = node('p', '', 'muted'), records = node('div', undefined, 'job-list');
  status.id = 'arenaStatus'; status.setAttribute('role', 'status');
  scope.id = 'arenaScope'; records.id = 'arenaRuns'; records.setAttribute('aria-live', 'polite');
  container.append(heading, rules, controls, autoHint, autoControls, status, scope, guards, records);
  let snapshot = {accounts: [], jobs: [], tasks: []}, selected = new Set(), busy = false, notice = '';
  const cards = new Map(), guardCards = new Map(), receipts = new Map();
  const accounts = () => snapshot.accounts.filter(account => selected.has(account.id));
  const targetRank = () => /^[1-9][0-9]{0,6}$/.test(target.value) && Number(target.value) <= 1000000 ? Number(target.value) : null;
  const bound = (record, account) => record && record.provider === providers[account.game] &&
    record.roleId !== null && record.roleId !== undefined && account.summary?.roleId !== null && account.summary?.roleId !== undefined &&
    String(record.roleId) === String(account.summary.roleId) && record.serverId !== null && record.serverId !== undefined &&
    account.summary?.serverId !== null && account.summary?.serverId !== undefined &&
    String(record.serverId) === String(account.summary.serverId);
  const hasActiveJob = accountId => (snapshot.jobs || []).some(job => activeStates.has(job.state) &&
    (job.items || []).some(item => String(item.account_id || item.accountId) === accountId));
  const runReason = () => {
    if (busy) return '正在提交，请稍候。';
    const targets = accounts(), spec = (snapshot.tasks || []).find(task => task.action === 'arena_run');
    if (!spec) return '此端暂未开放竞技场冲榜。';
    if (!targets.length || targets.length !== selected.size) return '请在上方勾选账号。';
    if (targets.some(account => account.state !== 'verified' || !spec.providers.includes(providers[account.game]))) return '请选择已验证的创世或无双账号。';
    if (Number.isSafeInteger(spec.max_accounts) && targets.length > spec.max_accounts) return '所选账号超过本任务批量上限。';
    if (targetRank() === null) return '请明确填写 1 到 1000000 之间的目标名次。';
    if ([...receipts.values()].some(ids => targets.some(account => ids.includes(account.id)))) return '任务已排队，正在同步执行状态。';
    if (targets.some(account => hasActiveJob(account.id) ||
        (bound(snapshot.arenaRuns?.[account.id], account) && activeStates.has(snapshot.arenaRuns[account.id].state)))) return '所选账号已有任务，请等待结束或在任务进度中停止。';
    return '';
  };
  const text = (element, content) => {if (element.textContent !== content) element.textContent = content;};
  const update = () => {
    const reason = runReason(); target.disabled = busy; run.disabled = Boolean(reason); run.title = reason;
    text(status, notice || reason || '将按所选账号分别参考历史战绩筛选并冲榜。');
    const chosen = accounts();
    startGuard.disabled = busy || !chosen.length || chosen.some(account =>
      !bound(snapshot.arenaGuards?.[account.id], account) || account.state !== 'verified' || hasActiveJob(account.id));
    stopGuard.disabled = busy || !chosen.some(account => snapshot.arenaGuards?.[account.id]?.enabled);
    text(scope, chosen.length ? '所选账号：' + chosen.map(account => account.label).join('、') +
      '；' + (targetRank() === null ? '目标名次待填写。' : '各号目标前 ' + targetRank() + ' 名。') : '');
  };
  const guardAction = async (ids, action, policy) => {
    if (busy) return;
    busy = true; notice = ''; update(); renderGuards();
    try {
      const result = await api('/api/arena/guard', {accountIds: ids, action, ...(policy ? {policy} : {})});
      snapshot.arenaGuards = {...snapshot.arenaGuards, ...result.arenaGuards};
      if (action === 'save') for (const id of ids) {const card = guardCards.get(id); if (card) card.dirty = false;}
      notice = action === 'save' ? '本号目标已保存。' : action === 'stop' ? '自动守榜已停止。' :
        Object.values(result.arenaGuards).some(row => row?.enabled) ? '今日冲榜与守榜已开启，服务器自动执行。' : '今日已过22:00，目标已保留。';
      toast(notice);
    } catch (error) {notice = error.message || '操作结果待核实，请查看本号状态。'; toast(notice);}
    try {await onQueued();} catch { /* status remains visible until next refresh */ }
    finally {busy = false; renderGuards(); update();}
  };
  const renderGuards = () => {
    const visible = (selected.size ? accounts() : snapshot.accounts).filter(account => ['cs', 'wushuang'].includes(providers[account.game]));
    const keep = new Set();
    for (const account of visible) {
      keep.add(account.id);
      let card = guardCards.get(account.id);
      if (!card) {
        card = {root: node('article'), heading: node('b'), status: node('p', '', 'muted'),
          target: node('input'), floor: node('input'), save: node('button', '保存本号目标'),
          start: node('button', '开启今日守榜'), stop: node('button', '停止守榜'), dirty: false};
        card.root.dataset.guardAccountId = account.id;
        const row = node('div', undefined, 'weekly-actions');
        for (const [field, caption] of [[card.target, '冲榜前 N 名'], [card.floor, '保底前 N 名']]) {
          const label = node('label', caption, 'field'); field.type = 'text'; field.inputMode = 'numeric';
          field.maxLength = 7; field.setAttribute('aria-label', account.label + ' ' + caption);
          field.oninput = () => {card.dirty = true;}; label.append(field); row.append(label);
        }
        for (const button of [card.save, card.start, card.stop]) {button.type = 'button'; row.append(button);}
        card.save.onclick = () => {
          const rank = Number(card.target.value), floor = card.floor.value === '' ? rank : Number(card.floor.value);
          if (!Number.isSafeInteger(rank) || rank < 1 || rank > 1000000 || !Number.isSafeInteger(floor) || floor < rank || floor > 1000000) {
            toast('请填写有效的冲榜名次，保底名次不能优于冲榜目标。'); return;
          }
          guardAction([account.id], 'save', {targetRank: rank, floorRank: floor});
        };
        card.start.onclick = () => guardAction([account.id], 'start');
        card.stop.onclick = () => guardAction([account.id], 'stop');
        card.root.append(card.heading, row, card.status); guardCards.set(account.id, card); guards.append(card.root);
      }
      const record = snapshot.arenaGuards?.[account.id], valid = bound(record, account);
      const labels = {saved: '目标已保存', waiting: '等待检查', guarding: '守榜中', climbing: '冲榜中', ended: '今日已结束', stopped: '已停止', held: '需要处理'};
      text(card.heading, account.label + ' · ' + (valid ? labels[record.state] || '等待检查' : '未设置自动守榜'));
      if (!card.dirty && ![card.target, card.floor].includes(document.activeElement)) {
        card.target.value = valid ? String(record.targetRank) : '';
        card.floor.value = valid ? String(record.floorRank) : '';
      }
      text(card.status, valid ? '冲前 ' + record.targetRank + ' · 保前 ' + record.floorRank +
        (record.currentRank ? ' · 上次检查第 ' + record.currentRank + ' 名' : '') +
        (record.day ? ' · ' + record.day : '') + ' · ' + (record.note || '') : '填写本号目标并保存，然后开启今日守榜。');
      card.save.disabled = busy || account.state !== 'verified';
      card.start.disabled = busy || !valid || record.enabled || hasActiveJob(account.id) || account.state !== 'verified';
      card.stop.disabled = busy || !valid || !record.enabled;
    }
    for (const [id, card] of guardCards) if (!keep.has(id)) {card.root.remove(); guardCards.delete(id);}
  };
  startGuard.onclick = () => guardAction(accounts().map(account => account.id), 'start');
  stopGuard.onclick = () => guardAction(accounts().map(account => account.id), 'stop');
  const renderRecords = () => {
    const visible = selected.size ? accounts() : snapshot.accounts;
    const keep = new Set();
    for (const account of visible) {
      const record = snapshot.arenaRuns?.[account.id];
      if (!bound(record, account)) continue;
      keep.add(account.id);
      let card = cards.get(account.id);
      if (!card) {
        card = {root: node('article'), heading: node('b'), rank: node('p'), phase: node('p'),
          selection: node('p'), sparring: node('p'), battles: node('p'), reason: node('p', '', 'muted')};
        card.root.dataset.accountId = account.id;
        card.root.append(card.heading, card.rank, card.phase, card.selection, card.sparring, card.battles, card.reason);
        cards.set(account.id, card); records.append(card.root);
      }
      text(card.heading, account.label + ' · ' + (states[record.state] || '状态待核实'));
      text(card.rank, '当前排名 ' + value(record.currentRank) +
        (record.currentScore !== null && record.currentScore !== undefined ? ' · 积分 ' + value(record.currentScore) : '') +
        ' · 目标前 ' + value(record.targetRank) + ' 名 · 门票' +
        (record.ticketsExact === false && record.ticketsRemaining !== null && record.ticketsRemaining !== undefined ? '至少 ' : ' ') + value(record.ticketsRemaining));
      text(card.phase, '当前阶段：' + (phases[record.phase] || '等待状态更新'));
      const selection = record.selection;
      card.selection.hidden = selection?.source !== 'history';
      if (!card.selection.hidden) text(card.selection, '筛选依据：历史最近交手获胜 · 对手 ' + value(selection.targetRoleId));
      const trial = record.sparring;
      card.sparring.hidden = !trial;
      if (trial) text(card.sparring, '对手 ' + value(trial.targetRoleId) + ' · 已切磋 ' + value(trial.trials) + '/10 场 · ' + value(trial.wins) + ' 胜' +
        (trial.qualified === true ? ' · 已通过筛选' : trial.qualified === false ? ' · 未通过筛选' : ''));
      text(card.battles, '正式挑战 ' + value(record.battles) + ' 场 · ' + value(record.wins) + ' 胜');
      text(card.reason, record.note || reasons[record.stopReason] || '');
    }
    for (const [id, card] of cards) if (!keep.has(id)) {card.root.remove(); cards.delete(id);}
  };
  target.oninput = () => {notice = ''; update();};
  run.onclick = async () => {
    if (runReason()) return;
    const ids = accounts().map(account => account.id), rank = targetRank();
    busy = true; notice = ''; update();
    try {
      const result = await api('/api/jobs', {action: 'arena_run', accounts: ids, options: {targetRank: rank}});
      receipts.set(result.id, ids); notice = '竞技场任务已排队，请查看逐号进度。'; toast(notice);
    } catch (error) {
      notice = '提交结果待核实，请先查看任务记录。'; toast(error.message || notice);
    }
    try {await onQueued();} catch { /* retain the queue receipt while state refresh is unavailable */ }
    finally {busy = false; update();}
  };
  return {render(next, selection) {
    snapshot = next || {accounts: [], jobs: [], tasks: []}; selected = new Set(selection || []);
    const supported = ['cs', 'wushuang'].includes(window.providerView?.provider);
    container.hidden = !supported;
    if (!supported) return;
    for (const id of receipts.keys()) if ((snapshot.jobs || []).some(job => job.id === id)) {receipts.delete(id); notice = '';}
    renderGuards(); renderRecords(); update();
  }};
};
