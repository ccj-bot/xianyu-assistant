'use strict';

// Account presentation changes stay separate from login and game connections.
window.createAccountEditor = function ({api, onSaved}) {
  const get = id => document.getElementById(id);
  const dialog = get('editAccountDialog');
  const form = get('editAccountForm');
  const submit = get('saveAccountMetadata');
  const close = get('closeEditAccount');
  let accountId = null;
  let saving = false;

  close.onclick = () => dialog.close();
  dialog.addEventListener('cancel', event => { if (saving) event.preventDefault(); });
  dialog.addEventListener('close', () => { accountId = null; get('editAccountStatus').textContent = ''; });
  form.onsubmit = async event => {
    event.preventDefault();
    if (saving || !accountId) return;
    saving = true; submit.disabled = true; close.disabled = true;
    get('editAccountStatus').textContent = '正在保存…';
    try {
      const result = await api('/api/accounts/' + encodeURIComponent(accountId), {
        label: get('editAccountLabel').value,
        group: get('editAccountGroup').value
      }, 'PATCH');
      dialog.close();
      await onSaved(result.account);
    } catch (error) {
      get('editAccountStatus').textContent = error.message;
    } finally {
      saving = false; submit.disabled = false; close.disabled = false;
    }
  };
  return {open(account) {
    if (saving) return;
    accountId = account.id;
    get('editAccountIdentity').textContent = [account.game, account.summary.name || '',
      account.summary.roleId ? '角色 ID ' + account.summary.roleId : '待验证角色'].filter(Boolean).join(' · ');
    get('editAccountLabel').value = account.label;
    get('editAccountGroup').value = account.group_name;
    get('editAccountStatus').textContent = '';
    dialog.showModal();
    get('editAccountLabel').focus();
  }};
};
