'use strict';
window.createRoundRewardsView = function ({api, onQueued, toast}) {
  const node = (tag, text, cls) => {const n = document.createElement(tag); if (text !== undefined) n.textContent = text; if (cls) n.className = cls; return n;};
  const c = Object.fromEntries(['Read', 'Claim', 'Status', 'Rows'].map(key => [key, document.getElementById('roundRewards' + key)]));
  if (Object.values(c).some(value => !value)) return {render() {}};
  const integer = value => {
    const result = typeof value === 'number' ? value : typeof value === 'string' && /^\d{1,16}$/.test(value) ? Number(value) : NaN;
    return Number.isSafeInteger(result) && result >= 0 ? result : null;
  };
  let snapshot = {accounts: [], tasks: []}, selected = new Set(), busy = false, notice = '', signature = '';
  const drafts = new Map(), opened = new Map();
  const accounts = () => (snapshot.accounts || []).filter(a => selected.has(a.id));
  const spec = action => (snapshot.tasks || []).find(task => task.action === action);
  const reasons={config_missing:'本服奖励规则暂未读取',config_not_current:'奖励规则已更新，请稍后刷新',config_server_mismatch:'奖励规则与区服不符',
    round_claim_state_missing:'未读到领取记录，请刷新',round_claim_state_incomplete:'领取记录尚未同步，请刷新',
    round_options_missing:'本期没有提供自选奖励',round_options_invalid:'奖励选项尚未同步',progress_period_mismatch:'本期进度尚未同步',
    stage_rewards_sync_required:'活动进度尚未同步，请刷新',event_absent:'本期未开放此活动',event_ended:'本期活动已结束',
    server_time_missing:'游戏时间尚未同步，请刷新'};
  const claimBlockReason = event => event.status === 'previous_attempt_held'
    ? '已有领取记录待核实，本活动已暂停再次领取；请先读取轮次奖励查看最新状态。'
    : event.status === 'claimed' ? '本期可领取轮次已领完。'
    : event.status === 'no_completed_rounds' ? '尚无已完成轮次可领取。'
    : '本活动暂不可领取，请先读取轮次奖励核对状态。';
  const key = (id, event) => JSON.stringify([id, event.type, event.activityId, event.period, event.configVersion, event.optionsDigest]);
  const draft = (id, event) => {
    const value = key(id, event); if (!drafts.has(value)) drafts.set(value, {checked: false, index: '', rounds: '0'});
    return drafts.get(value);
  };
  const policies = () => {
    const values = {}, errors = [];
    for (const a of accounts()) for (const event of snapshot.roundRewards?.[a.id]?.events || []) {
      const choice = draft(a.id, event); if (!choice.checked) continue;
      if (event.canClaim !== true) {errors.push(claimBlockReason(event)); continue;}
      const rounds = integer(choice.rounds), pending = integer(event.pendingChoiceRounds), index = integer(choice.index);
      if (a.state !== 'verified' || rounds === null || rounds < 1 || rounds > 1000 || pending === null || rounds > pending || index === null || index > 99 ||
          !Array.isArray(event.options) || !event.options.some(option => integer(option.index) === index) ||
          ![1,2].includes(event.type) || !integer(event.activityId) ||
          !event.period || integer(event.period.start) === null || integer(event.period.end) === null ||
          Number(event.period.end) <= Number(event.period.start) ||
          typeof event.optionsDigest !== 'string' || !/^[0-9a-f]{64}$/.test(event.optionsDigest) ||
          typeof event.configVersion !== 'string' || !event.configVersion || values[a.id]) {
        errors.push('请核对勾选项的奖励、轮数与当前活动。'); continue;
      }
      values[a.id] = {type: event.type, activityId: event.activityId, period: {...event.period},
        configVersion: event.configVersion, optionsDigest: event.optionsDigest,
        selectRewardsMap: {[String(index)]: rounds}};
    }
    return {values, errors};
  };
  const update = () => {
    const targets = accounts(), enabled = Boolean(window.providerView?.provider);
    const read = spec('round_rewards_read');
    c.Read.disabled = busy || !enabled || !read || !targets.length || targets.some(a => a.state !== 'verified') ||
      (Number.isSafeInteger(read?.max_accounts) && targets.length > read.max_accounts);
    const claim = spec('round_rewards_claim'), result = policies();
    const cap = Number.isSafeInteger(claim?.max_accounts) && Object.keys(result.values).length > claim.max_accounts;
    c.Claim.disabled = busy || !enabled || !claim || Boolean(cap) || result.errors.length > 0 || !Object.keys(result.values).length;
    c.Status.textContent = result.errors[0] || notice || (!enabled ? '请进入对应游戏端后操作。' : !claim ? '此端尚未开放轮次奖励领取。' :
      Object.keys(result.values).length ? '本次将为 ' + Object.keys(result.values).length + ' 个明确勾选的账号领取已选奖励。' : '先读取轮次奖励，再明确勾选活动、选择奖励和领取轮数。');
    c.Rows.querySelectorAll('input,select').forEach(field => field.disabled = busy || field.dataset.available === 'false');
  };
  const renderBody = () => {
    const visible = selected.size ? accounts() : snapshot.accounts || [];
    const stateKey = JSON.stringify([visible.map(a => [a.id, a.label, a.state]), snapshot.roundRewards]);
    if (signature === stateKey) {update(); return;} signature = stateKey;
    c.Rows.replaceChildren();
    for (const a of visible) {
      const view = snapshot.roundRewards?.[a.id], detail = node('details', undefined, 'round-reward-account'); detail.dataset.accountId = a.id;
      detail.open = window.providerView?.accountId===a.id || opened.get(a.id) === true; detail.addEventListener('toggle', () => opened.set(a.id, detail.open));
      const summary = node('summary'); summary.append(node('b', a.label), node('span', view ? '已有轮次记录' : '尚未读取', 'badge')); detail.append(summary);
      const body = node('div', undefined, 'round-reward-body');
      for (const event of Array.isArray(view?.events) ? view.events : []) {
        const value = draft(a.id, event), field = node('fieldset', undefined, 'round-reward-event');
        field.dataset.activityId = String(event.activityId);
        field.append(node('legend', (event.type === 1 ? '招募周' : event.type === 2 ? '宝箱周' : '本期活动') + ' · 待选奖励 ' + (integer(event.pendingChoiceRounds) ?? '未知') + ' 轮'));
        const label = node('label'), checkbox = node('input'); checkbox.type = 'checkbox'; checkbox.checked = value.checked;
        label.append(checkbox, document.createTextNode('本次领取此活动奖励'));
        const selectLabel = node('label', undefined, 'field'), select = node('select');
        selectLabel.append(document.createTextNode('明确选择奖励')); const empty = node('option', '请选择奖励（不自动选择）'); empty.value = ''; select.append(empty);
        for (const option of Array.isArray(event.options) ? event.options : []) {
          const index = integer(option.index); if (index === null) continue;
          const choice = node('option', (option.displayName || option.name || '物品 ID ' + option.itemId) + ' × ' + option.value + ' / 每轮（选项 ' + index + '）');
          choice.value = String(index); select.append(choice);
        }
        select.value = value.index; selectLabel.append(select);
        const roundsLabel = node('label', undefined, 'field'), rounds = node('input'); rounds.type = 'number'; rounds.min = '0'; rounds.step = '1';
        const pending = integer(event.pendingChoiceRounds); if (pending !== null) rounds.max = String(pending); rounds.value = value.rounds;
        roundsLabel.append(document.createTextNode('领取轮数'), rounds);
        const usable = event.canClaim === true && a.state === 'verified' && pending !== null && pending > 0 && select.options.length > 1;
        for (const input of [checkbox, select, rounds]) {input.dataset.available = String(usable); input.disabled = busy || !usable;}
        checkbox.onchange = () => {
          if (checkbox.checked) {
            for (const other of snapshot.roundRewards?.[a.id]?.events || []) if (key(a.id, other) !== key(a.id, event)) draft(a.id, other).checked = false;
            for (const other of body.querySelectorAll('input[type=checkbox]')) if (other !== checkbox) other.checked = false;
          }
          value.checked = checkbox.checked; notice = ''; update();
        };
        select.onchange = () => {
          value.index = select.value;
          if(select.value!==''&&usable){
            for(const other of snapshot.roundRewards?.[a.id]?.events||[])if(key(a.id,other)!==key(a.id,event))draft(a.id,other).checked=false;
            for(const other of body.querySelectorAll('input[type=checkbox]'))if(other!==checkbox)other.checked=false;
            value.checked=true;checkbox.checked=true;
            if(integer(value.rounds)===0){value.rounds=String(pending);rounds.value=value.rounds;}
          }else{value.checked=false;checkbox.checked=false;}
          notice = ''; update();
        };
        rounds.onchange = () => {value.rounds = rounds.value; notice = ''; update();};
        field.append(label, selectLabel, roundsLabel);
        if (event.canClaim !== true) field.append(node('p', claimBlockReason(event), 'muted'));
        body.append(field);
      }
      if (!body.children.length) body.append(node('p', '尚无可选择的本期奖励，请先读取。', 'muted'));
      for (const blocked of Array.isArray(view?.blocked) ? view.blocked : []) body.append(node('p', blocked.reason === 'previous_attempt_held' ? claimBlockReason({status: blocked.reason}) : reasons[blocked.reason]||'本期奖励状态待更新，请刷新。', 'muted'));
      detail.append(body); c.Rows.append(detail);
    }
    update();
  };
  const submit = async action => {
    update(); if (action === 'round_rewards_read' ? c.Read.disabled : c.Claim.disabled) return;
    const selectedPolicies = policies().values;
    const ids = action === 'round_rewards_read' ? accounts().map(a => a.id) : Object.keys(selectedPolicies);
    const options = action === 'round_rewards_read' ? {eventTypes: [1, 2]} : {accountPolicies: selectedPolicies};
    busy = true; notice = ''; update();
    try {
      await api('/api/jobs', {action, accounts: ids, options});
      if (action === 'round_rewards_claim') {
        for (const choice of drafts.values()) {choice.checked = false; choice.index = ''; choice.rounds = '0';}
        signature = '';
        // Clearing the local draft must be visible immediately even when the
        // queued refresh returns an unchanged/304 state and skips rendering.
        renderBody();
      }
      notice = '轮次奖励任务已排队；领取结果以逐号复核为准。'; toast(notice);
    }
    catch (error) {notice = '提交结果待核实，请先查看当前任务。'; toast(error.message || notice);}
    try {await onQueued();} catch { /* do not resend */ }
    finally {busy = false; update();}
  };
  c.Read.onclick = () => submit('round_rewards_read'); c.Claim.onclick = () => submit('round_rewards_claim');
  const panel=c.Rows.closest('.round-rewards-panel');
  panel?.addEventListener('toggle',()=>{
    const id=window.providerView?.accountId;
    if(panel.open&&id&&!snapshot.roundRewards?.[id]&&!busy)void submit('round_rewards_read');
  });
  return {render(next, selection) {snapshot = next || {accounts: [], tasks: []}; selected = new Set(selection || []); renderBody();}};
};
