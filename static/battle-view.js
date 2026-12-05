'use strict';

function createBattleView({run}) {
  const rows = document.getElementById('battleRows');
  const button = document.getElementById('battleReadPanel');
  const node = (tag, text, cls) => {
    const value = document.createElement(tag);
    value.textContent = text;
    if (cls) value.className = cls;
    return value;
  };

  const renderArena = (item, arena) => {
    const rank = arena?.rank;
    const rankKnown = ['known', 'partial'].includes(rank?.status);
    item.append(node('p', rankKnown
      ? `竞技场：本人排名 ${rank.rank ?? '未知'} · 积分 ${rank.score ?? '未知'}`
      : '竞技场：尚未取得可核实的本人排名与积分', 'muted'));
    item.append(node('p', '免费剩余次数：未知', 'muted'));
    const team = arena?.team;
    item.append(node('p', team?.status === 'known'
      ? `竞技阵容战力：${team.power} · 本周阵容有效性待核实`
      : '竞技阵容战力：未知', 'muted'));
    const history = arena?.history;
    if (history?.status !== 'known') {
      item.append(node('p', '战报：尚未取得可核实的记录', 'muted'));
      return;
    }
    if (!history.records?.length) {
      item.append(node('p', '战报：本次返回空列表', 'muted'));
      return;
    }
    const details = document.createElement('details');
    details.append(node('summary', `战报：显示 ${history.records.length} 条${history.truncated ? '（已限制条数）' : ''}`));
    const list = document.createElement('ul');
    for (const record of history.records.slice(0, 20)) {
      const name = record.opponentName || '角色 ' + record.opponentRoleId;
      const outcome = record.isWin ? '胜' : '负';
      const direction = record.isAttack ? '进攻' : '防守';
      list.append(node('li', `${direction} · ${name} · ${outcome} · 记录积分 ${record.score}`));
    }
    details.append(list);
    item.append(details);
  };

  button.onclick = () => run('battle_read');
  return {
    render(snapshot, selected) {
      const accounts = snapshot.accounts.filter(account => selected.has(account.id));
      const task = (snapshot.tasks || []).find(value => value.action === 'battle_read');
      const providers = {创世: 'cs', 无双: 'wushuang', 梦想: 'dream', 巅峰: 'dianfeng'};
      button.disabled = !accounts.length || accounts.some(account =>
        account.state !== 'verified' || !task?.providers.includes(providers[account.game]));
      rows.replaceChildren();
      for (const [id, value] of Object.entries(snapshot.battle || {})) {
        const account = snapshot.accounts.find(account => account.id === id);
        if (!account) continue;
        const bound = String(value.roleId) === String(account.summary.roleId)
          && value.provider === providers[account.game]
          && String(value.serverId ?? '') === String(account.summary.serverId ?? '');
        if (!bound) continue;
        const item = document.createElement('article');
        item.dataset.accountId = id;
        const tower = value.tower || {};
        item.append(node('b', account.label + ' · ' + (account.summary.name || '')));
        item.append(node('p', `爬塔：第 ${tower.stageId ?? '—'} 层 · 能量 ${tower.energy ?? '—'} · ${tower.pendingRewardId ? '有待领奖励' : '无待领奖励'}`));
        renderArena(item, value.arena);
        if (value.observedAt) item.append(node('small', new Date(value.observedAt * 1000).toLocaleString('zh-CN', {hour12: false})));
        rows.append(item);
      }
      if (!rows.children.length) rows.append(node('p', '选择创世或无双账号后读取状态', 'muted'));
    }
  };
}
