'use strict';

window.createWeeklyView = function ({api, onQueued, toast}) {
  const get = id => document.getElementById(id);
  const controls = {
    read: get('weeklyRead'), run: get('weeklyRun'),
    recruit: get('weeklyRecruit'), box: get('weeklyBox'),
    rounds: get('weeklyTargetRounds'), rows: get('weeklyRows')
  };
  if (Object.values(controls).some(value => !value)) return {render() {}};
  controls.fill = get('weeklyFill');
  const node = (tag, text, cls) => {
    const value = document.createElement(tag);
    if (text !== undefined) value.textContent = text;
    if (cls) value.className = cls;
    return value;
  };
  const providers = {创世: 'cs', 无双: 'wushuang', 梦想: 'dream',巅峰:'dianfeng'};
  const eventNames = {1: '招募周', 2: '宝箱周'};
  const materialNames = {1001: '招募令', 2001: '木质宝箱', 2002: '青铜宝箱',
    2003: '黄金宝箱', 2004: '铂金宝箱', 2005: '钻石宝箱'};
  const statusNames = {read: '已读取', running: '执行中', done: '本次任务结束',
    partial: '部分完成', uncertain: '结果待核实', stopped: '已停止',
    queued: '排队中', paused: '已暂停', failed: '执行失败', interrupted: '已中断'};
  const reasons = {
    config_missing: '本服材料规则尚未核实', config_not_current: '本服材料规则版本已变化',
    config_provider_mismatch: '材料规则与游戏端不符', config_server_mismatch: '材料规则与区服不符',
    state_missing: '当前活动状态不完整', progress_missing: '未取得本期进度',
    progress_period_missing: '尚不能绑定本期进度', progress_period_mismatch: '进度不属于本期活动',
    stage_rewards_sync_required: '档位领取记录待核实',
    round_transition_sync_required: '等待活动更新下一轮', event_absent: '当前未开放',
    event_not_open: '尚未开始', event_ended: '本期已结束', target_complete: '目标轮次已完成',
    materials_exhausted: '可用材料不足', inventory_incomplete: '材料状态不完整，未继续消耗',
    inventory_state_missing: '材料数量未提供', inventory_state_invalid: '材料数量格式需核实',
    box_score_unverified: '本服箱子积分尚未验证', box_score_config_mismatch: '本服箱子积分规则已变化',
    box_score_period_mismatch: '新一期箱子积分尚未核实', target_rounds_invalid: '目标轮数超出本期范围',
    server_time_missing: '未取得游戏服务器时间', activity_rules_missing: '当前活动未提供规则',
    activity_ambiguous: '同类活动不唯一，需核对本期活动', progress_invalid: '当前活动进度需核实'
  };
  let snapshot = {accounts: [], tasks: [], weekly: {}}, selected = new Set(), pending = false;

  controls.recruit.checked = true;
  controls.box.checked = window.providerView?.provider !== 'dianfeng';
  if (!controls.rounds.options.length) {
    const all = node('option', '本期全部轮次'); all.value = ''; controls.rounds.append(all);
    for (let i = 1; i <= 5; i++) {
      const option = node('option', '完成前 ' + i + ' 轮'); option.value = String(i);
      controls.rounds.append(option);
    }
  }
  const allOption = [...controls.rounds.options].find(option => option.value === '' || option.value === 'all');
  if (allOption) controls.rounds.value = allOption.value;
  controls.read.type = 'button'; controls.run.type = 'button';
  if (controls.fill) controls.fill.type = 'button';
  controls.rows.setAttribute('aria-live', 'polite');

  function count(value) {
    if (value === null || value === undefined || typeof value === 'boolean') return '未知';
    if (typeof value === 'number' && (!Number.isSafeInteger(value) || value < 0)) return '待重新读取';
    const text = String(value);
    return /^(?:0|[1-9]\d*)$/.test(text) ? text.replace(/\B(?=(\d{3})+(?!\d))/g, ',') : '未知';
  }
  function positive(value) {
    return (typeof value === 'string' && /^[1-9]\d*$/.test(value)) ||
      (typeof value === 'number' && Number.isSafeInteger(value) && value > 0);
  }
  function moment(value, seconds = false) {
    let number;
    if (typeof value === 'number') number = value;
    else if (typeof value === 'string' && /^\d{1,15}$/.test(value)) number = Number(value);
    if (!Number.isSafeInteger(number) || number <= 0) return '时间待核实';
    const date = new Date(seconds ? number * 1000 : number);
    if (Number.isNaN(date.getTime())) return '时间待核实';
    return date.toLocaleString('zh-CN', {timeZone: 'Asia/Shanghai', hour12: false});
  }
  function chosen() {
    return (Array.isArray(snapshot.accounts) ? snapshot.accounts : [])
      .filter(account => selected.has(String(account.id)));
  }
  function options() {
    const eventTypes = [];
    if (controls.recruit.checked) eventTypes.push(1);
    if (controls.box.checked) eventTypes.push(2);
    const value = controls.rounds.value;
    const targetRounds = value === '' || value === 'all' ? null : /^[1-5]$/.test(value) ? Number(value) : undefined;
    return {eventTypes, targetRounds};
  }
  function readiness(action) {
    if (pending) return '正在提交任务，请稍候';
    const accounts = chosen();
    if (!accounts.length || accounts.length !== selected.size) return '请先在上方勾选账号';
    if (accounts.some(account => account.state !== 'verified')) return '请先验证所有勾选账号的连接';
    const spec = (Array.isArray(snapshot.tasks) ? snapshot.tasks : []).find(task => task.action === action);
    if (!spec || !Array.isArray(spec.providers)) return '服务器暂未开放此项任务';
    if (accounts.some(account => !spec.providers.includes(providers[account.game]))) return '勾选账号中有暂不支持此任务的游戏端';
    if (Number.isSafeInteger(spec.max_accounts) && accounts.length > spec.max_accounts) return '所选账号超过此任务的批量上限';
    const value = options();
    if (!value.eventTypes.length) return '请至少勾选招募周或宝箱周';
    if (action !== 'weekly_fill' && value.targetRounds === undefined) return '请选择全部轮次或前 1 到 5 轮';
    return '';
  }
  function updateControls() {
    for (const [button, action] of [[controls.read, 'weekly_read'], [controls.run, 'weekly_run'], [controls.fill, 'weekly_fill']]) {
      if (!button) continue;
      const reason = readiness(action);
      button.disabled = Boolean(reason); button.title = reason;
      button.setAttribute('aria-busy', String(pending));
    }
    for (const field of [controls.recruit, controls.box, controls.rounds]) field.disabled = pending;
  }
  function addIssues(parent, list, kind) {
    for (const row of (Array.isArray(list) ? list : [])) {
      const text = reasons[row?.code] || reasons[row?.reason] ||
        (typeof row?.reason === 'string' && row.reason.trim() ? row.reason : '当前状态或规则仍需核实');
      const label = typeof row?.name === 'string' && row.name ? row.name : eventNames[row?.type] || '周活动';
      const paragraph = node('p', label + ' · ' + text, 'weekly-issue ' + kind);
      parent.append(paragraph);
    }
  }
  function eventCard(event) {
    const article = node('div', undefined, 'weekly-event');
    const heading = node('div', undefined, 'weekly-event-heading');
    const name = typeof event?.name === 'string' && event.name ? event.name : eventNames[event?.type] || '周活动';
    heading.append(node('b', name));
    const progressKnown = [event?.currentRound, event?.maxRounds, event?.currentNum, event?.roundTarget]
      .every(value => !['未知', '待重新读取'].includes(count(value)));
    heading.append(node('span', event?.targetDone === true ? '目标已达成' : progressKnown ? '进行中' : '进度待核实',
      'badge ' + (event?.targetDone === true ? 'good' : 'pending')));
    article.append(heading);
    const metrics = node('dl', undefined, 'weekly-metrics');
    const metric = (label, value) => {
      const pair = node('div'); pair.append(node('dt', label), node('dd', value)); metrics.append(pair);
    };
    metric('当前轮次', count(event?.currentRound) + ' / ' + count(event?.maxRounds));
    metric(event?.type === 1 ? '本轮招募' : event?.type === 2 ? '本轮积分' : '本轮进度',
      count(event?.currentNum) + ' / ' + count(event?.roundTarget));
    metric('已完成轮数', count(event?.completedRounds));
    metric('记录目标', '完成前 ' + count(event?.targetRounds) + ' 轮');
    article.append(metrics);
    const period = event?.period;
    article.append(node('p', period && typeof period === 'object'
      ? '本期：' + moment(period.start) + ' 至 ' + moment(period.end) + '（北京时间）'
      : '本期开放时间待核实', 'weekly-period'));
    if (event?.stageRewardsSynchronized === false) article.append(node('p', '档位领取记录待核实', 'weekly-issue blocked'));
    else if (event?.stageRewardsSynchronized === true) article.append(node('p', '档位领取记录已同步', 'weekly-record-note'));
    return article;
  }
  function renderRows() {
    const rows = controls.rows; rows.replaceChildren();
    const accounts = chosen();
    const note = readiness('weekly_run');
    rows.append(node('p', note || ('已选择 ' + accounts.length + ' 个账号；读取不消耗材料，启动后按各号本期目标推进。'),
      'weekly-selection-note' + (note ? ' muted' : '')));
    const visible = selected.size ? accounts : (Array.isArray(snapshot.accounts) ? snapshot.accounts : [])
      .filter(account => snapshot.weekly?.[account.id]);
    if (!visible.length) {
      rows.append(node('p', '在上方勾选账号后读取，可查看每个号的本期轮数、进度和期限。', 'muted'));
      return;
    }
    for (const account of visible) {
      const article = node('article', undefined, 'weekly-account'); article.dataset.accountId = String(account.id);
      const heading = node('div', undefined, 'weekly-account-heading');
      const identity = node('div'); identity.append(node('b', account.label || '未命名账号'));
      const summaryName = account.summary?.name;
      identity.append(node('small', [account.game, summaryName, account.group_name].filter(value => typeof value === 'string' && value).join(' · ')));
      heading.append(identity);
      const state = snapshot.weekly?.[account.id];
      heading.append(node('span', state ? statusNames[state.status] || '状态待核实' : '尚未读取',
        'badge ' + (state?.status === 'uncertain' || state?.status === 'failed' ? 'bad' : state?.status === 'running' ? 'pending' : '')));
      article.append(heading);
      if (!state || typeof state !== 'object' || Array.isArray(state)) {
        article.append(node('p', account.state === 'verified' ? '点击“读取进度”取得此号的本期状态。' : '请先完成连接验证，再读取本期活动。', 'muted'));
        rows.append(article); continue;
      }
      article.append(node('p', '记录时间：' + moment(state.observedAt, true) +
        ' · 已复核 ' + count(state.completedActions) + ' 次推进 · 已发起 ' + count(state.attemptedActions) + ' 次操作', 'weekly-observation'));
      const events = Array.isArray(state.events) ? state.events : [];
      const eventList = node('div', undefined, 'weekly-event-list' + (events.length === 1 ? ' single' : ''));
      for (const event of events) if (event && typeof event === 'object') eventList.append(eventCard(event));
      if (events.length) article.append(eventList);
      else if (!(Array.isArray(state.blocked) && state.blocked.length) && !(Array.isArray(state.skipped) && state.skipped.length)) {
        article.append(node('p', '当前记录没有可确认的招募周或宝箱周，请重新读取。', 'muted'));
      }
      addIssues(article, state.blocked, 'blocked');
      addIssues(article, state.skipped, 'skipped');
      const materials = state.requestedMaterials;
      if (materials && typeof materials === 'object' && !Array.isArray(materials) && Object.keys(materials).length) {
        const detail = node('details', undefined, 'weekly-materials');
        detail.append(node('summary', '已提交材料数量（含待核实请求）'));
        for (const [id, quantity] of Object.entries(materials)) detail.append(node('p', (materialNames[id] || '物品 ' + id) + '：' + count(quantity)));
        article.append(detail);
      }
      for (const reward of (Array.isArray(state.roundRewards) ? state.roundRewards : [])) {
        const name = reward?.name || eventNames[reward?.type] || '周活动';
        if (reward?.status === 'choice_required' || positive(reward?.pendingChoiceRounds)) {
          article.append(node('p', name + ' · 整轮自选奖励待选择' +
            (positive(reward.pendingChoiceRounds) ? '（' + count(reward.pendingChoiceRounds) + ' 轮）' : ''), 'weekly-choice'));
        } else if (reward?.status === 'claimed') {
          article.append(node('p', name + ' · 整轮自选奖励领取记录已同步', 'weekly-record-note'));
        } else article.append(node('p', name + ' · 整轮自选奖励领取状态待核实', 'weekly-issue blocked'));
      }
      if (state.status === 'uncertain' || state.lastAction?.status === 'uncertain') {
        article.append(node('p', '上次操作结果待核实；先读取最新进度，再决定是否继续。', 'weekly-issue blocked'));
      }
      article.append(node('p', '以上为上次读取或执行的记录。活动达标与奖励领取分别记录，整轮自选奖励需另行选择。', 'weekly-record-note'));
      rows.append(article);
    }
  }
  async function queue(action) {
    const reason = readiness(action);
    if (reason) { if (!pending) toast(reason); return; }
    const value = action === 'weekly_fill' ? {eventTypes: options().eventTypes} : options();
    const accounts = chosen().map(account => account.id);
    pending = true; updateControls();
    try {
      await api('/api/jobs', {action, accounts, options: value});
    } catch (error) {
      toast(error?.message || '任务提交结果待核实，请先刷新查看');
      try { if (typeof onQueued === 'function') await onQueued(); } catch {}
      pending = false; updateControls(); return;
    }
    toast(action === 'weekly_read' ? '周活动读取任务已加入队列' : '宝箱周与招募周任务已加入队列');
    try { if (typeof onQueued === 'function') await onQueued(); }
    catch { toast('任务已提交，刷新暂未完成，请稍后查看'); }
    finally { pending = false; updateControls(); }
  }
  controls.read.onclick = () => queue('weekly_read');
  controls.run.onclick = () => queue('weekly_run');
  if (controls.fill) controls.fill.onclick = () => queue('weekly_fill');
  for (const field of [controls.recruit, controls.box, controls.rounds]) field.addEventListener('change', () => {updateControls(); renderRows();});
  updateControls();
  return {render(next, selection) {
    snapshot = next && typeof next === 'object' ? next : {accounts: [], tasks: [], weekly: {}};
    selected = new Set(selection && typeof selection[Symbol.iterator] === 'function' ? [...selection].map(String) : []);
    updateControls(); renderRows();
  }};
};
