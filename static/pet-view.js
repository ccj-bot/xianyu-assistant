'use strict';

// Display only the projected pet snapshot. This view has no game actions.
window.createPetView = function () {
  const node = (tag, text, cls) => {
    const element = document.createElement(tag);
    if (text !== undefined) element.textContent = text;
    if (cls) element.className = cls;
    return element;
  };
  const known = value => value === null || value === undefined ? '未知' : String(value);
  const attributes = rows => {
    if (!Array.isArray(rows)) return '未知';
    return rows.map(row => {
      const values = Array.isArray(row.attrs) ? row.attrs.map(attr =>
        '属性 ' + known(attr.attrId) + ' · attrNum ' + known(attr.attrNum) +
        ' · newAttrNum ' + known(attr.newAttrNum)).join('；') || '空' : '未知';
      return '槽 ' + known(row.slot) + '：' + values;
    }).join('\n') || '空';
  };
  return {
    render(container, data, {search = '', limit = 80} = {}) {
      container.replaceChildren();
      if (!Array.isArray(data?.pets)) {
        container.append(node('p', '此快照的宠物状态未知，请重新读取。', 'muted'));
        return {count: null, observedCount: null, hasMore: false};
      }
      const query = search.trim().toLowerCase();
      const rows = data.pets.filter(row => !query || JSON.stringify(row).toLowerCase().includes(query));
      const countKnown = data.status === 'known' && data.limits?.truncated !== true;
      if (!rows.length) {
        const empty = query ? '没有符合筛选的已读取记录。' : countKnown ?
          '当前返回数据中没有宠物记录。' : '宠物条目格式待适配，完整数量未知。';
        container.append(node('p', empty, 'muted'));
      } else {
        const table = node('table', undefined, 'asset-table'), head = node('thead'), heading = node('tr');
        for (const title of ['宠物', '等级 / 星级', '锁定', '淬炼词条']) heading.append(node('th', title));
        head.append(heading); table.append(head);
        const body = node('tbody');
        for (const pet of rows.slice(0, limit)) {
          const row = node('tr'), identity = node('td'), level = node('td'), attrs = node('td');
          identity.append(node('b', '宠物 ' + known(pet.petId)), node('small', '实例 ' + known(pet.uId)));
          identity.append(node('small', pet.slot === '-1' ? '当前宠物' : '槽位 ' + known(pet.slot)));
          level.append(node('span', '等级 ' + known(pet.level)), node('small', '星级 ID ' + known(pet.starId)));
          const locked = pet.isLocked === true ? '是' : pet.isLocked === false ? '否' : '未知';
          attrs.className = 'asset-attributes';
          attrs.append(node('span', attributes(pet.quenches)), node('small', '淬炼 ID ' + known(pet.quenchId)));
          row.append(identity, level, node('td', locked), attrs); body.append(row);
        }
        table.append(body); container.append(table);
      }
      if (data.status !== 'known') container.append(node('p', '部分宠物字段未返回或格式待适配，未知字段已单独保留。', 'muted'));
      return {count: countKnown ? data.pets.length : null, observedCount: data.pets.length,
        hasMore: rows.length > limit, filteredCount: rows.length};
    }
  };
};
