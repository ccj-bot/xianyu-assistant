'use strict';

// Mounted controls retain per-account/per-preset drafts across observations.
// Every comparison response is bound to its account, preset and snapshot.
window.createLineupView = function ({api, onSaved, toast}) {
  const node = (tag, text, cls) => {
    const value = document.createElement(tag);
    if (text !== undefined) value.textContent = text;
    if (cls) value.className = cls;
    return value;
  };
  const fields = {heroId: '武将', artifactId: '鱼灵', pearlId: '鱼珠',
    toyId: '玩具', skillBallId: '技能球', equipmentIds: '装备'};
  const states = {not_returned: '未返回此槽位', empty: '已知空槽', occupied: '有武将', unknown: '未知'};
  const statuses = {same: '相同', changed: '不同', unknown: '未知', partial: '部分未知'};
  const known = value => value === null || value === undefined ? '未知' :
    Array.isArray(value) ? value.join('、') || '已返回空列表' : String(value);
  const root = node('div'), records = node('div'), comparison = node('div');
  const notice = node('p', '', 'muted'), feedback = node('p', '', 'muted');
  const controls = node('div', undefined, 'weekly-actions');
  const index = node('select'), name = node('input');
  const save = node('button', '保存当前阵容预览'), remove = node('button', '删除本地预览');
  index.setAttribute('aria-label', '本地阵容预览编号');
  name.setAttribute('aria-label', '本地阵容预览名称');
  name.maxLength = 3; name.placeholder = '预览名（1至3字）';
  save.type = remove.type = 'button';
  for (let i = 1; i <= 5; i++) {
    const option = node('option', '阵容 ' + i); option.value = String(i); index.append(option);
  }
  controls.append(index, name, save, remove);
  root.append(records, notice, controls, feedback, comparison);
  let current = '', busy = false, lineup = null, previews = {}, comparisonKey = '', requestId = 0;
  const drafts = new Map();
  const draft = () => {
    if (!drafts.has(current)) drafts.set(current, {index: '1', names: new Map()});
    return drafts.get(current);
  };
  const remember = () => {
    if (!current) return;
    const value = draft(); value.index = index.value; value.names.set(index.value, name.value);
  };
  const fillName = () => {name.value = draft().names.get(index.value) ?? previews[index.value]?.name ?? '主队';};
  const buttons = () => {
    index.disabled = name.disabled = busy;
    save.disabled = busy || lineup?.status !== 'known';
    remove.disabled = busy || !previews[index.value];
  };
  const table = (headers, rows, parent) => {
    const value = node('table', undefined, 'asset-table'), head = node('thead'), heading = node('tr');
    for (const label of headers) heading.append(node('th', label)); head.append(heading); value.append(head);
    const body = node('tbody');
    for (const values of rows) {const row = node('tr'); for (const text of values) row.append(node('td', text)); body.append(row);}
    value.append(body); parent.append(value);
  };
  const showComparison = result => {
    comparison.replaceChildren();
    const preview = result.preview;
    comparison.append(node('b', '本地预览 ' + preview.index + ' · ' + preview.name + ' 与当前阵容逐槽对比'));
    comparison.append(node('p', '每格依次为当前值 → 本地预览值。未返回和未知字段不推断为移除。', 'muted'));
    const rows = (result.comparison?.slots || []).map(slot => [
      String(slot.position), statuses[slot.status] || '未知',
      (states[slot.current?.state] || '未知') + ' → ' + (states[slot.preview?.state] || '未知'),
      ...Object.keys(fields).map(field => {
        const value = slot.fields?.[field];
        return known(value?.current) + ' → ' + known(value?.preview) + '（' + (statuses[value?.status] || '未知') + '）';
      })
    ]);
    table(['位置', '对比', '槽位状态', ...Object.values(fields)], rows, comparison);
  };
  const compare = async () => {
    const key = JSON.stringify([current, index.value, lineup, previews[index.value]]);
    if (key === comparisonKey) return;
    comparisonKey = key;
    const token = ++requestId, accountId = current, number = Number(index.value);
    comparison.replaceChildren();
    if (!previews[index.value]) {comparison.append(node('p', '此编号尚未保存本地预览。', 'muted')); return;}
    comparison.append(node('p', '正在读取本地预览对比…', 'muted'));
    try {
      const result = await api('/api/lineups/compare?accountId=' + encodeURIComponent(accountId) + '&index=' + number, undefined, 'GET');
      if (token !== requestId || current !== accountId || Number(index.value) !== number) return;
      if (result.accountId !== accountId || result.index !== number) throw Error('本地预览响应与当前选择不一致，请重新读取。');
      showComparison(result);
    } catch (error) {
      if (token !== requestId) return;
      comparison.replaceChildren(node('p', error.message || '本地预览对比读取未完成。', 'muted'));
    }
  };
  index.onchange = () => {draft().index = index.value; fillName(); feedback.textContent = ''; buttons(); compare();};
  name.oninput = remember;
  const mutate = async deleting => {
    if (busy || (deleting ? remove.disabled : save.disabled)) return;
    remember();
    const accountId = current, number = Number(index.value), label = name.value;
    busy = true; buttons(); feedback.textContent = deleting ? '正在删除本地预览…' : '正在保存本地预览…';
    try {
      const result = await api('/api/lineups/preview', deleting ? {accountId, index: number} : {accountId, index: number, name: label}, deleting ? 'DELETE' : 'POST');
      if (current === accountId) {
        previews = {...previews};
        if (deleting) delete previews[number]; else previews[number] = result;
        comparisonKey = '';
      }
      const message = deleting ? '本地预览已删除' : '阵容预览已保存';
      toast(message); await onSaved();
      if (current === accountId) feedback.textContent = message + '；游戏内阵容未变更。';
    } catch (error) {
      if (current === accountId) feedback.textContent = error.message || '操作未完成，当前输入已保留。';
      toast(error.message);
    } finally {busy = false; buttons();}
  };
  save.onclick = () => mutate(false); remove.onclick = () => mutate(true);
  return {
    render(container, accountId, observed, saved = {}) {
      if (current !== accountId) {
        remember(); current = accountId; ++requestId; comparisonKey = ''; feedback.textContent = '';
        index.value = draft().index; previews = saved; fillName();
      }
      lineup = observed; previews = saved;
      if (root.parentNode !== container) container.replaceChildren(root);
      records.replaceChildren(); records.append(node('b', '当前返回的阵容'));
      if (lineup?.status !== 'known') records.append(node('p', '当前返回的阵容字段不完整，请重新读取。', 'muted'));
      else table(['位置', '槽位状态', ...Object.values(fields)], (lineup.slots || []).map(slot => [
        String(slot.position), states[slot.slotState] || (slot.heroId ? '有武将' : '未知'),
        ...Object.keys(fields).map(field => known(slot[field]))
      ]), records);
      const names = Object.values(previews).map(value => value.index + ' · ' + value.name);
      notice.textContent = names.length ? '已保存预览：' + names.join('；') : '尚未保存本地预览。';
      buttons(); compare();
    }
  };
};
