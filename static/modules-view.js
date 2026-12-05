'use strict';

// Collapsible module shell. It owns only disclosure state and URL navigation;
// feature modules continue to own their existing controls and API calls.
window.createModulesView = function () {
  const storageKey = 'xianyu.module-open.v4:' + (window.providerView?.provider || 'overview') + (window.providerView?.accountId ? ':' + window.providerView.accountId : '');
  let state = {};
  const readState = () => {
    try {
      const parsed = JSON.parse(localStorage.getItem(storageKey) || '{}');
      state = parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : {};
    } catch { state = {}; }
  };
  const writeState = () => {
    try { localStorage.setItem(storageKey, JSON.stringify(state)); } catch { /* private mode */ }
  };
  const panels = () => [...document.querySelectorAll('[data-module-panel]')];
  const panelFor = id => {
    const target = document.getElementById(id);
    return target?.closest('[data-module-panel]') || null;
  };
  const updateSummary = panel => {
    const text = panel.querySelector('[data-module-state]');
    if (text) text.textContent = panel.open ? '收起' : '展开';
    document.querySelectorAll('[data-open-module]').forEach(button => {
      if (button.getAttribute('data-open-module') !== panel.id) return;
      button.setAttribute('aria-expanded', String(panel.open));
      button.classList.toggle('is-open', panel.open);
    });
    const count = document.getElementById('moduleOpenCount');
    if (count) count.textContent = panels().filter(item => !item.hidden && item.open).length + ' 个展开';
  };
  const setOpen = (panel, open, persist = true) => {
    if (!panel) return;
    if (open) for (const other of panels()) {
      if (other !== panel && other.id !== 'history') {other.open = false; state[other.id] = false; updateSummary(other);}
    }
    panel.open = Boolean(open);
    if (persist) {
      state[panel.dataset.moduleKey || panel.id] = panel.open;
      writeState();
    }
    updateSummary(panel);
  };
  const focusTarget = id => {
    const target = document.getElementById(id);
    if (!target || target.hidden || target.closest('[data-scope-unavailable="true"]')) return;
    const panel = target.closest('[data-module-panel]');
    if (panel) setOpen(panel, true);
    for (let node = target; node && node !== panel; node = node.parentElement) {
      if (node.matches('details')) node.open = true;
    }
    const focus = target.matches('details') ? target.querySelector(':scope > summary') : target;
    document.querySelectorAll('nav a[href^="#"]').forEach(link => {
      const active = link.getAttribute('href') === '#' + (panel?.id || id);
      link.classList.toggle('active', active);
      if (active) link.setAttribute('aria-current', 'location'); else link.removeAttribute('aria-current');
    });
    if (focus && !focus.matches('summary,button,input,select,textarea,a')) focus.tabIndex = -1;
    focus?.focus({preventScroll: true});
    target.scrollIntoView({block: 'start'});
  };
  const openFromHash = () => {
    let id;
    try { id = decodeURIComponent(location.hash.replace(/^#/, '')); } catch { return; }
    if (id) focusTarget(id);
  };
  let focusedResult = null;
  document.addEventListener('focusin', event => {
    const summary = event.target.closest('summary[data-result-key]');
    focusedResult = summary ? {key: summary.dataset.resultKey, node: summary} : null;
  });
  const resultTypes = [
    {id: 'redeemRows', card: '.redeem-account', heading: '.redeem-account-heading', count: '.redeem-result', unit: '码'},
    {id: 'weeklyRows', card: '.weekly-account', heading: '.weekly-account-heading', count: '.weekly-event', unit: '项活动'},
    {id: 'rewardsRows', card: 'article', heading: null, count: '.reward-card', unit: '项卡福利'},
    {id: 'saltConfigs', card: '.salt-config', heading: '.salt-config-heading', count: null, unit: '跟随配置'},
    {id: 'saltRows', card: 'article', heading: null, count: null, unit: '盐场记录'}
  ];
  const decorateResults = type => {
    if(window.providerView?.accountId)return;
    const parent = document.getElementById(type.id);
    if (!parent) return;
    for (const card of [...parent.children].filter(node => node.matches(type.card))) {
      if (card.querySelector(':scope > .result-fold')) continue;
      const identity = card.dataset.accountId;
      if (!identity) continue;
      const key = 'result:' + type.id + ':' + identity;
      const heading = type.heading ? card.querySelector(type.heading) : null;
      const title = heading?.querySelector(':scope > div') || card.querySelector(':scope > b');
      if (!title) continue;
      const fold = document.createElement('details'); fold.className = 'result-fold';
      const summary = document.createElement('summary'); summary.className = 'result-summary';
      summary.dataset.resultKey = key;
      const label = document.createElement('span'); label.className = 'result-summary-identity';
      if (type.heading) {
        for (const child of title.childNodes) label.append(child.cloneNode(true));
      } else {
        const name = document.createElement('b'); name.textContent = title.textContent; label.append(name);
      }
      const right = document.createElement('span'); right.className = 'result-summary-meta';
      const badge = (heading || card).querySelector('.badge');
      if (badge) right.append(badge.cloneNode(true));
      const hint = document.createElement('small');
      hint.textContent = type.count ? card.querySelectorAll(type.count).length + ' ' + type.unit : type.unit;
      right.append(hint); summary.append(label, right);
      const body = document.createElement('div'); body.className = 'result-fold-body';
      body.append(...card.childNodes); fold.append(summary, body);
      fold.open = state[key] === true;
      fold.addEventListener('toggle', () => {state[key] = fold.open; writeState();});
      card.classList.add('collapsible-account'); card.append(fold);
      if (focusedResult?.key === key && !focusedResult.node.isConnected &&
          [document.body, document.documentElement].includes(document.activeElement)) {
        summary.focus({preventScroll: true});
      }
    }
  };
  const decorateJobs = () => {
    if (window.providerView?.accountId) return;
    for (const card of document.querySelectorAll('#jobRows > article')) {
      const items = card.querySelector(':scope > .job-items');
      if (!items) continue;
      const key = 'result:jobs:' + card.dataset.jobId;
      const fold = document.createElement('details'); fold.className = 'job-result-fold';
      const summary = document.createElement('summary'); summary.textContent = '查看逐号进度 · ' + items.children.length + ' 个账号';
      summary.dataset.resultKey = key;
      items.replaceWith(fold); fold.append(summary, items);
      fold.open = state[key] === true;
      fold.addEventListener('toggle', () => {state[key] = fold.open; writeState();});
    }
  };
  const setup = () => {
    readState();
    let restored = false;
    panels().forEach(panel => {
      const key = panel.dataset.moduleKey || panel.id;
      const saved = !panel.hidden && !restored && state[key] === true;
      if (saved) restored = true;
      panel.open = saved;
      panel.addEventListener('toggle', () => {
        state[key] = panel.open;
        writeState();
        updateSummary(panel);
      });
      updateSummary(panel);
    });
    document.querySelectorAll('[data-open-module]').forEach(button => {
      button.addEventListener('click', event => {
        event.preventDefault();
        const id = button.getAttribute('data-open-module');
        const panel = panelFor(id);
        setOpen(panel, true);
        history.pushState({}, '', '#' + encodeURIComponent(id));
        focusTarget(id);
      });
    });
    document.querySelectorAll('nav a[href^="#"]').forEach(link => {
      link.addEventListener('click', event => {
        const id = link.getAttribute('href').slice(1);
        if (!document.getElementById(id)) return;
        event.preventDefault();
        history.pushState({}, '', '#' + encodeURIComponent(id));
        focusTarget(id);
      });
    });
    window.addEventListener('hashchange', openFromHash);
    for (const type of resultTypes) {
      const parent = document.getElementById(type.id);
      if (parent) new MutationObserver(() => decorateResults(type)).observe(parent, {childList: true});
      decorateResults(type);
    }
    const jobRows = document.getElementById('jobRows');
    if (jobRows) new MutationObserver(decorateJobs).observe(jobRows, {childList: true});
    decorateJobs();
    openFromHash();
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', setup, {once: true});
  else setup();
  return {open: id => focusTarget(id), refresh: () => panels().forEach(updateSummary)};
};

window.modulesView = window.createModulesView();
