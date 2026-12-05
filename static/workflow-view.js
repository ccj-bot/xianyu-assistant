'use strict';

window.createWorkflowView = function ({api, onSaved, toast}) {
  const names = {cs: '创世', wushuang: '无双', dream: '梦想'};
  const providers = {创世: 'cs', 无双: 'wushuang', 梦想: 'dream',巅峰:'dianfeng'};
  const ids = ['workflowAccount', 'workflowBase', 'workflowRewards', 'workflowAssets',
    'workflowItems', 'workflowBattle', 'workflowWeekly',
    'workflowWeeklyOptions', 'workflowRecruit', 'workflowBox', 'workflowTargetRounds',
    'workflowScheduleEnabled', 'workflowScheduleTime', 'workflowSave', 'workflowApply',
    'workflowRun', 'workflowScope', 'workflowStatus', 'workflowRows', 'workflowMaterialNote', 'workflowOrderList'];
  const c = Object.fromEntries(ids.map(id => [id.replace('workflow', ''), document.getElementById(id)]));
  if (Object.values(c).some(node => !node)) return {render() {}};
  const defaults = () => ({steps: ['daily', 'daily_rewards'], weekly: {eventTypes: [1, 2]},
    schedule: {enabled: false, time: '08:05'}});
  const copy = value => JSON.parse(JSON.stringify(value));
  const node = (tag, value, cls) => {
    const n = document.createElement(tag); if (value !== undefined) n.textContent = value;
    if (cls) n.className = cls; return n;
  };
  const object = value => value && typeof value === 'object' && !Array.isArray(value);
  const canonical = policy => {
    if (!object(policy) || !Array.isArray(policy.steps) || !object(policy.weekly) ||
        !Array.isArray(policy.weekly.eventTypes) || !object(policy.schedule)) return null;
    const value = {steps: [...policy.steps], weekly: {eventTypes: [...policy.weekly.eventTypes]},
      schedule: {enabled: policy.schedule.enabled, time: policy.schedule.time}};
    if (policy.weekly.targetRounds !== undefined && policy.weekly.targetRounds !== null) value.weekly.targetRounds = policy.weekly.targetRounds;
    return value;
  };
  const equal = (a, b) => JSON.stringify(a) === JSON.stringify(b);
  const states = {queued: '排队中', running: '执行中', done: '本次结束', partial: '部分完成',
    uncertain: '结果待核实', interrupted: '已中断', failed: '执行失败', stopped: '已停止',
    pending: '待执行', in_flight: '请求处理中', rejected: '游戏拒绝', blocked: '已阻塞',
    skipped: '已跳过', confirmed: '已复核'};
  const steps = {daily: '基础领奖', daily_rewards: '签到与卡福利',
    assets_read: '同步装备与背包', items_read: '同步道具库存', battle_read: '读取战斗状态',
    weekly_read: '读取周活动', weekly_run: '推进周活动'};
  let snapshot = {accounts: [], tasks: []}, selected = new Set(), current = '', busy = false;
  let accountKey = '', notice = '', failed = false;
  const drafts = new Map(), openRows = new Map();
  try {
    const stored = JSON.parse(localStorage.getItem('xianyu.workflow-open.v1') || '{}');
    if (object(stored)) for (const [key, value] of Object.entries(stored)) if (typeof value === 'boolean') openRows.set(key, value);
  } catch { /* storage may be unavailable */ }
  const disclosure = (detail, key) => {
    detail.open = openRows.get(key) === true;
    detail.addEventListener('toggle', () => {
      openRows.set(key, detail.open);
      try {localStorage.setItem('xianyu.workflow-open.v1', JSON.stringify(Object.fromEntries(openRows)));} catch { /* private mode */ }
    });
  };
  const available = () => object(snapshot.dailyWorkflows) && object(snapshot.workflowRuns);
  const account = id => (snapshot.accounts || []).find(a => a.id === id);
  const chosen = () => (snapshot.accounts || []).filter(a => selected.has(a.id));
  const record = id => snapshot.dailyWorkflows?.[id];
  const bound = a => {
    const value = record(a?.id);
    const serverId = typeof value?.serverId === 'number' ? value.serverId :
      (typeof value?.serverId === 'string' && /^[0-9]+$/.test(value.serverId) ? Number(value.serverId) : NaN);
    return value?.configured === true && value.accountId === a.id && value.provider === providers[a.game] &&
      String(value.roleId) === String(a.summary?.roleId) &&
      Number.isSafeInteger(serverId) && serverId > 0 && serverId === a.summary?.serverId && canonical(value.policy);
  };
  const editable = a => a && a.state === 'verified' && providers[a.game] &&
    a.summary?.roleId && Number.isSafeInteger(a.summary?.serverId) && a.summary.serverId > 0;
  const supportsPolicy = (a, policy) => Boolean(a) && policy.steps.every(action =>
    (snapshot.tasks || []).some(task => task.action === action && task.providers?.includes(providers[a.game])));
  const draft = id => {
    const saved = canonical(record(id)?.policy), baseline = saved || defaults();
    let value = drafts.get(id);
    if (!value) {
      value = {policy: copy(baseline), baseline: copy(baseline), dirty: false}; drafts.set(id, value);
    } else if (!value.dirty && !equal(value.baseline, baseline)) {
      value.policy = copy(baseline); value.baseline = copy(baseline);
    }
    return value;
  };
  const invalidPolicy = policy => {
    if (!policy.steps.length) return '请至少选择一个执行步骤。';
    if (policy.steps.includes('weekly_read') && policy.steps.includes('weekly_run')) return '请选择读取或推进周活动中的一项。';
    if (policy.steps.some(step => !steps[step])) return '已有步骤需要重新核对后保存。';
    const types = policy.weekly.eventTypes;
    if ((policy.steps.some(step => step.startsWith('weekly_')) && !types.length) ||
        types.some(type => ![1, 2].includes(type))) return '请至少选择一种周活动。';
    const rounds = policy.weekly.targetRounds;
    if (rounds !== undefined && (!Number.isSafeInteger(rounds) || rounds < 1 || rounds > 5)) return '请选择有效目标轮次。';
    if (!/^([01]\d|2[0-3]):[0-5]\d$/.test(policy.schedule.time)) return '请填写北京时间。';
    return '';
  };
  const readForm = () => {
    const policy = defaults(); policy.steps = [];
    if (c.Base.checked) policy.steps.push('daily');
    if (c.Rewards.checked) policy.steps.push('daily_rewards');
    if (c.Assets.checked) policy.steps.push('assets_read');
    if (c.Items.checked) policy.steps.push('items_read');
    if (c.Battle.checked) policy.steps.push('battle_read');
    if (c.Weekly.value === 'read') policy.steps.push('weekly_read');
    if (c.Weekly.value === 'run') policy.steps.push('weekly_run');
    // Keep the user's order when editing another field. Switching weekly mode
    // replaces that step in place; newly checked steps join the end.
    const active = policy.steps;
    const weekly = active.find(step => step.startsWith('weekly_'));
    const previous = current ? draft(current).policy.steps : [];
    policy.steps = previous.map(step => step.startsWith('weekly_') ? weekly : step)
      .filter(step => active.includes(step));
    for (const step of active) if (!policy.steps.includes(step)) policy.steps.push(step);
    policy.weekly.eventTypes = [];
    if (c.Recruit.checked) policy.weekly.eventTypes.push(1);
    if (c.Box.checked) policy.weekly.eventTypes.push(2);
    if (c.TargetRounds.value) policy.weekly.targetRounds = Number(c.TargetRounds.value);
    policy.schedule = {enabled: c.ScheduleEnabled.checked, time: c.ScheduleTime.value};
    return policy;
  };
  const fillForm = () => {
    const policy = current ? draft(current).policy : defaults();
    c.Base.checked = policy.steps.includes('daily'); c.Rewards.checked = policy.steps.includes('daily_rewards');
    c.Assets.checked = policy.steps.includes('assets_read'); c.Items.checked = policy.steps.includes('items_read');
    c.Battle.checked = policy.steps.includes('battle_read');
    c.Weekly.value = policy.steps.includes('weekly_run') ? 'run' : policy.steps.includes('weekly_read') ? 'read' : 'none';
    c.Recruit.checked = policy.weekly.eventTypes.includes(1); c.Box.checked = policy.weekly.eventTypes.includes(2);
    c.TargetRounds.value = policy.weekly.targetRounds === undefined ? '' : String(policy.weekly.targetRounds);
    c.ScheduleEnabled.checked = policy.schedule.enabled === true; c.ScheduleTime.value = policy.schedule.time;
  };
  const orderRows = new Map();
  const moveStep = (action, delta) => {
    if (busy || !available() || !editable(account(current))) return;
    const value = draft(current), order = value.policy.steps;
    const from = order.indexOf(action), to = from + delta;
    if (from < 0 || to < 0 || to >= order.length) return;
    [order[from], order[to]] = [order[to], order[from]];
    value.dirty = !equal(value.policy, value.baseline);
    notice = ''; failed = false; update();
    const row = orderRows.get(action);
    const preferred = row.querySelector(delta < 0 ? '[data-direction="up"]' : '[data-direction="down"]');
    (preferred.disabled ? row : preferred).focus();
  };
  const renderOrder = () => {
    const order = current ? draft(current).policy.steps : [];
    for (const [action, row] of orderRows) if (!order.includes(action)) row.remove();
    order.forEach((action, position) => {
      let row = orderRows.get(action);
      if (!row) {
        row = node('li'); row.dataset.step = action; row.tabIndex = -1;
        row.append(node('span', steps[action] || '待核实步骤'));
        for (const [direction, delta, label] of [['up', -1, '上移'], ['down', 1, '下移']]) {
          const button = node('button', label); button.type = 'button';
          button.dataset.direction = direction;
          button.setAttribute('aria-label', label + ' ' + (steps[action] || '待核实步骤'));
          button.onclick = () => moveStep(action, delta); row.append(button);
        }
        orderRows.set(action, row);
      }
      const locked = busy || !available() || !editable(account(current));
      row.querySelector('[data-direction="up"]').disabled = locked || position === 0;
      row.querySelector('[data-direction="down"]').disabled = locked || position === order.length - 1;
      // Polling must not detach unchanged rows or steal keyboard focus.
      if (c.OrderList.children[position] !== row) c.OrderList.insertBefore(row, c.OrderList.children[position] || null);
    });
    c.OrderList.hidden = !order.length;
  };
  const runReason = () => {
    if (!available()) return '清单功能等待服务器接入。';
    if (busy) return '正在提交，请稍候。';
    const accounts = chosen(), task = (snapshot.tasks || []).find(task => task.action === 'daily_workflow');
    if (!accounts.length || accounts.length !== selected.size) return '请先在上方勾选账号。';
    if (!task || !Array.isArray(task.providers)) return '服务器暂未开放清单执行。';
    if (accounts.some(a => !editable(a) || !task.providers.includes(providers[a.game]))) return '请先验证所选账号的连接和支持范围。';
    if (Number.isSafeInteger(task.max_accounts) && accounts.length > task.max_accounts) return '所选账号超过本任务的批量上限。';
    if (accounts.some(a => !bound(a))) return '请先为每个所选账号保存清单。';
    if (accounts.some(a => !supportsPolicy(a, record(a.id).policy))) return '所选账号有尚未开放的清单步骤。';
    if (accounts.some(a => drafts.get(a.id)?.dirty)) return '请先保存所选账号的清单修改。';
    return '';
  };
  const update = () => {
    const a = account(current), value = current ? draft(current) : null;
    const ready = available() && editable(a);
    const validation = value ? invalidPolicy(value.policy) ||
      (!supportsPolicy(a, value.policy) ? '当前端尚未开放所选步骤，请调整清单。' : '') : '请选择账号。';
    const editableIds = ['Account', 'Base', 'Rewards', 'Assets', 'Items', 'Battle', 'Weekly', 'Recruit', 'Box', 'TargetRounds', 'ScheduleEnabled', 'ScheduleTime'];
    for (const id of editableIds) c[id].disabled = busy || !available() || (id !== 'Account' && !editable(a));
    c.Battle.disabled = c.Battle.disabled || !(snapshot.tasks || []).some(task =>
      task.action === 'battle_read' && task.providers?.includes(providers[a?.game]));
    c.Assets.disabled=c.Assets.disabled||!(snapshot.tasks||[]).some(t=>t.action==='assets_read');
    c.Weekly.disabled=c.Weekly.disabled||!(snapshot.tasks||[]).some(t=>t.action==='weekly_read');
    c.WeeklyOptions.hidden = c.Weekly.value === 'none'; c.MaterialNote.hidden = c.Weekly.value !== 'run';
    c.Save.disabled = busy || !ready || Boolean(validation) || (!value?.dirty && Boolean(bound(a)));
    const selectedAccounts = chosen();
    c.Apply.disabled = busy || !ready || Boolean(validation) || !selectedAccounts.length ||
      selectedAccounts.length !== selected.size ||
      selectedAccounts.some(a => !editable(a) || !supportsPolicy(a, value.policy));
    const reason = runReason(); c.Run.disabled = Boolean(reason); c.Run.title = reason;
    c.Scope.textContent = selectedAccounts.length ? '批量应用将覆盖上方勾选的 ' + selectedAccounts.length +
      ' 个账号：' + selectedAccounts.map(a => a.label + '（' + a.game + '）').join('、') : '尚未勾选批量应用范围。';
    let status = !available() ? '清单功能等待服务器接入。' : !a ? '请选择要编辑的账号。' : !editable(a) ?
      '此账号需要先完成连接验证。' : validation || (value.dirty ? '此号清单有未保存的修改。' :
        bound(a) ? '显示此号已保存的清单。' : '此号尚未保存清单；默认基础领奖、签到与卡福利，定时关闭。');
    if (notice) status = notice;
    c.Status.textContent = status; c.Status.classList.toggle('form-status', failed);
    renderOrder();
  };
  const when = value => {
    let time = typeof value === 'number' ? value : /^\d+$/.test(String(value)) ? Number(value) : Date.parse(value);
    if (Number.isFinite(time) && time > 0 && time < 1e12) time *= 1000;
    return Number.isFinite(time) && time > 0 ? time : 0;
  };
  const renderRun = run => {
    const row = node('div', undefined, 'workflow-run');
    row.append(node('b', '执行状态：' + (states[run.state] || '状态待核实')));
    const time = when(run.updatedAt || run.createdAt);
    if (time) row.append(node('small', new Date(time).toLocaleString('zh-CN', {timeZone: 'Asia/Shanghai', hour12: false}) + '（北京时间）'));
    for (const item of Array.isArray(run.steps) ? run.steps : []) {
      const line = node('p'); line.append(node('b', (steps[item.step] || '待核实步骤') + ' · ' +
        (states[item.status] || '状态待核实')));
      if (typeof item.note === 'string' && item.note) line.append(node('span', item.note));
      row.append(line);
    }
    return row;
  };
  const renderRows = () => {
    c.Rows.replaceChildren();
    if (!available()) {c.Rows.append(node('p', '接入后可在这里查看各号清单与执行记录。', 'muted')); return;}
    const accounts = selected.size ? chosen() : (snapshot.accounts || []);
    for (const a of accounts) {
      const detail = node('details', undefined, 'workflow-account'); detail.dataset.accountId = a.id;
      disclosure(detail, a.id);
      const summary = node('summary'), identity = node('span', undefined, 'workflow-account-identity');
      identity.append(node('b', a.label), node('small', a.game));
      summary.append(identity, node('span', !editable(a) ? '连接待验证' : bound(a) ? '清单已保存' : '清单未配置',
        'badge ' + (editable(a) && bound(a) ? 'good' : 'pending'))); detail.append(summary);
      const body = node('div', undefined, 'workflow-account-body'), binding = bound(a);
      if (binding) {
        const policy = canonical(record(a.id).policy);
        body.append(node('p', '步骤：' + policy.steps.map(step => steps[step] || '待核实步骤').join(' → ')));
        body.append(node('p', policy.schedule.enabled ? '每天 ' + policy.schedule.time + '（北京时间）执行此清单' : '此号清单定时关闭', 'muted'));
      } else body.append(node('p', editable(a) ? '先保存此号清单。' : '先完成此号连接验证。', 'muted'));
      const runs = (Array.isArray(snapshot.workflowRuns?.[a.id]) ? snapshot.workflowRuns[a.id] : []).slice()
        .sort((left, right) => when(right.createdAt) - when(left.createdAt));
      if (runs.length) body.append(renderRun(runs[0])); else body.append(node('p', '尚无清单执行记录。', 'muted'));
      if (runs.length > 1) {
        const history = node('details', undefined, 'workflow-history'); disclosure(history, 'history:' + a.id);
        history.append(node('summary', '更早的 ' + (runs.length - 1) + ' 次执行'));
        for (const run of runs.slice(1)) history.append(renderRun(run)); body.append(history);
      }
      detail.append(body); c.Rows.append(detail);
    }
  };
  const save = async batch => {
    update(); if (batch ? c.Apply.disabled : c.Save.disabled) return;
    const id = current, value = draft(id), policy = copy(value.policy);
    const accountIds = batch ? chosen().map(a => a.id) : [id];
    busy = true; notice = ''; failed = false; update();
    let accepted = false;
    try {
      const result = await api('/api/workflows', {accountIds, policy}); accepted = true;
      if (result.policies) snapshot.dailyWorkflows = {...snapshot.dailyWorkflows, ...result.policies};
      for (const target of accountIds) drafts.set(target, {policy: copy(policy), baseline: copy(policy), dirty: false});
      notice = batch ? '已提交 ' + accountIds.length + ' 个账号的清单配置。' : '此号清单已保存。';
      toast(notice);
    } catch (error) {failed = true; notice = '保存结果待核实，当前输入已保留。'; toast(error?.message || notice);}
    try {await onSaved();} catch {if (accepted) notice = '清单已保存，刷新暂未完成，请稍后核对。';}
    finally {busy = false; if (current === id && accepted) fillForm(); update(); renderRows();}
  };
  c.Account.addEventListener('change', () => {current = c.Account.value; notice = ''; failed = false; fillForm(); update();});
  for (const id of ['Base', 'Rewards', 'Assets', 'Items', 'Battle', 'Weekly', 'Recruit', 'Box', 'TargetRounds', 'ScheduleEnabled', 'ScheduleTime']) {
    c[id].addEventListener('change', () => {
      if (!current || busy) return;
      const value = draft(current); value.policy = readForm(); value.dirty = !equal(value.policy, value.baseline);
      notice = ''; failed = false; update();
    });
  }
  c.Save.onclick = () => save(false); c.Apply.onclick = () => save(true);
  c.Run.onclick = async () => {
    if (runReason()) return;
    const accounts = chosen().map(a => a.id); busy = true; notice = ''; failed = false; update();
    try {await api('/api/jobs', {action: 'daily_workflow', accounts, options: {}}); notice = '所选账号已按各自保存的清单排队。'; toast(notice);}
    catch (error) {failed = true; notice = '提交结果待核实，请先查看当前任务。'; toast(error?.message || notice);}
    try {await onSaved();} catch { /* the successful queue receipt remains valid */ }
    finally {busy = false; update(); renderRows();}
  };
  return {render(next, selection) {
    snapshot = next || {accounts: [], tasks: []}; selected = new Set(selection || []);
    const accounts = snapshot.accounts || [], key = JSON.stringify(accounts.map(a => [a.id, a.label, a.game]));
    if (key !== accountKey) {
      accountKey = key; c.Account.replaceChildren();
      if (!accounts.length) {const empty = node('option', '尚无账号'); empty.value = ''; c.Account.append(empty);}
      for (const a of accounts) {const option = node('option', a.label + ' · ' + a.game); option.value = a.id; c.Account.append(option);}
    }
    if (!accounts.some(a => a.id === current)) {current = accounts[0]?.id || ''; c.Account.value = current; fillForm();}
    else {
      c.Account.value = current;
      const before = drafts.get(current)?.policy; const after = draft(current).policy;
      if (!equal(before, after)) fillForm();
    }
    for (const id of [...drafts.keys()]) if (!accounts.some(a => a.id === id)) drafts.delete(id);
    update(); renderRows();
  }};
};
