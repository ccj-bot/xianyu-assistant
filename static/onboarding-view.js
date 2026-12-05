'use strict';

// Login, role discovery and registration share a dialog, with separate submit
// paths. Passwords stay in the form only; no credential draft is persisted.
window.createOnboardingView = function ({api, onSaved, toast}) {
  const get = id => document.getElementById(id), form = get('accountForm'), dialog = get('accountDialog');
  const mode = get('loginMode'), status = get('formStatus'), rolesSelect = get('existingRoleSelect');
  const regionLists = new Map();
  let roles = [], revision = 0, roleRevision = 0, captchaSequence = 0;
  let submitting = false, loadingRoles = false, loadingCaptcha = false, loadingRegions = false;
  let captchaTicket = '', registration = null, registrationSpent = false, registrationEnabled = false;
  const isRegistration = () => mode.value.endsWith('_register');
  const provider = () => mode.value === 'login' ? 'cs' : mode.value.replace('_register', '');
  const normalLogin = () => mode.value !== 'session' && !isRegistration();
  const hasRegions = () => normalLogin() && ['wushuang', 'dream'].includes(provider());
  const option = (value, label) => {const item = document.createElement('option'); item.value = value; item.textContent = label; return item;};
  const selectedRole = () => roles.find(role => String(role.roleId) + ':' + String(role.serverId) === rolesSelect.value);
  const fields = () => ({provider: provider(), username: get('username').value.trim(), password: get('password').value,
    ...(provider() === 'cs' ? {ticket: captchaTicket, code: get('captcha').value.trim()} : {}),
    ...(provider() === 'wushuang' ? {zoneId: Number(get('regionSelect').value)} : {}),
    ...(provider() === 'dream' ? {regionId: Number(get('regionSelect').value)} : {})});
  const rolesReady = () => normalLogin() && get('username').value.trim() && get('password').value &&
    (!hasRegions() || get('regionSelect').value) &&
    (provider() !== 'cs' || (captchaTicket && get('captcha').value.trim()));
  const update = () => {
    get('loadExistingRoles').disabled = submitting || loadingRoles || loadingRegions || !rolesReady();
    rolesSelect.disabled = submitting || loadingRoles || !roles.length;
    get('submitAccount').disabled = submitting || loadingRoles ||
      (normalLogin() && (!selectedRole() || !rolesReady())) ||
      (isRegistration() && (!registrationEnabled || !registration || registrationSpent || loadingCaptcha));
    mode.disabled = submitting;
    get('newCaptcha').disabled = submitting || loadingRoles || loadingCaptcha;
    get('newRegistrationCaptcha').disabled = submitting || loadingCaptcha || !registrationEnabled;
    get('loadRegions').disabled = submitting || loadingRoles || loadingRegions;
    for (const id of ['username', 'password', 'regionSelect', 'confirmPassword', 'registrationCode', 'agentCode', 'captcha']) get(id).disabled = submitting;
  };
  const clearRoles = (message = '先读取已有角色，再明确选择要接入的角色。') => {
    roleRevision++; roles = []; loadingRoles = false;
    rolesSelect.replaceChildren(option('', '请选择已有角色（不自动选择）'));
    get('existingRoleStatus').textContent = message; update();
  };
  const clearCaptcha = () => {captchaTicket = ''; get('captcha').value = ''; get('captchaImage').removeAttribute('src');};
  const clearRegistration = () => {
    registration = null; registrationSpent = false; get('registrationCode').value = '';
    get('registrationCaptchaImage').removeAttribute('src');
  };
  const challenge = async () => {
    if (submitting || provider() !== 'cs' || !normalLogin()) return;
    const stamp = revision, sequence = ++captchaSequence; loadingCaptcha = true; clearCaptcha(); update();
    try {
      const result = await api('/api/login/captcha', {});
      if (stamp !== revision || sequence !== captchaSequence || !dialog.open) return;
      captchaTicket = result.ticket; get('captchaImage').src = result.image;
    } catch (error) {if (stamp === revision) status.textContent = error.message;}
    finally {if (sequence === captchaSequence) loadingCaptcha = false; update();}
  };
  const registrationChallenge = async () => {
    if (submitting || !isRegistration() || !registrationEnabled) return;
    const stamp = revision, sequence = ++captchaSequence; loadingCaptcha = true; clearRegistration(); update();
    try {
      const result = await api('/api/onboarding/captcha', {provider: provider()});
      if (stamp !== revision || sequence !== captchaSequence || !dialog.open || !isRegistration()) return;
      registration = result; get('registrationCaptchaImage').src = result.image;
      get('registrationStatus').textContent = '注册仅创建游戏账号；注册后请切换到正常登录并选择已有角色。';
      status.textContent = '';
    } catch (error) {if (stamp === revision) get('registrationStatus').textContent = error.message;}
    finally {if (sequence === captchaSequence) loadingCaptcha = false; update();}
  };
  const renderRegions = () => {
    const select = get('regionSelect'), previous = select.dataset.provider === provider() ? select.value : '';
    select.dataset.provider = provider();
    select.replaceChildren(option('', '请选择已有角色所在区服'),
      ...(regionLists.get(provider()) || []).map(region => option(String(region.id), region.name)));
    select.value = previous;
    get('regionStatus').textContent = select.options.length > 1 ? '同一账号的不同区服角色可以分别添加。' : '请先读取区服列表。';
  };
  const loadRegions = async () => {
    if (!hasRegions() || submitting || loadingRegions) return;
    clearRoles(); const stamp = revision, current = provider();
    loadingRegions = true; update(); get('regionStatus').textContent = '正在读取区服列表…';
    try {
      const result = await api('/api/login/regions?provider=' + current, undefined, 'GET');
      if (stamp !== revision || current !== provider() || !dialog.open) return;
      regionLists.set(current, result.regions); renderRegions();
    } catch (error) {if (stamp === revision) get('regionStatus').textContent = error.message;}
    finally {if (stamp === revision) loadingRegions = false; update();}
  };
  const loadRoles = async () => {
    if (!rolesReady() || submitting || loadingRoles) return;
    const data = fields(); clearRoles('正在读取已有角色…');
    const stamp = revision, roleStamp = roleRevision; loadingRoles = true; update();
    try {
      const result = await api('/api/onboarding/roles', data);
      if (stamp !== revision || roleStamp !== roleRevision || !dialog.open || !normalLogin()) return;
      roles = (Array.isArray(result.roles) ? result.roles : []).filter(role => Number.isSafeInteger(role.roleId) &&
        role.roleId > 0 && Number.isSafeInteger(role.serverId) && role.serverId > 0);
      for (const role of roles) rolesSelect.append(option(String(role.roleId) + ':' + String(role.serverId),
        (role.name || '未命名角色') + ' · 角色 ID ' + role.roleId + ' · 角色服 ' + role.serverId +
        (role.level ? ' · ' + role.level + '级' : '')));
      rolesSelect.value = '';
      get('existingRoleStatus').textContent = roles.length ? '已读取 ' + roles.length + ' 个角色，请明确选择。' +
        (provider() === 'cs' ? '登录前请填写新图片验证码。' : '') : '此账号未返回可接入的已有角色。';
    } catch (error) {if (stamp === revision && roleStamp === roleRevision) get('existingRoleStatus').textContent = error.message;}
    finally {
      if (stamp === revision && roleStamp === roleRevision) {
        loadingRoles = false;
        // Native CS role discovery spends its CAPTCHA. A new image prepares
        // the later login without changing the explicitly selected role list.
        if (provider() === 'cs') await challenge();
        update();
      }
    }
  };
  const changeMode = async () => {
    revision++; captchaSequence++; loadingCaptcha = loadingRegions = false;
    clearRoles(); clearCaptcha(); clearRegistration(); registrationEnabled = false;
    const imported = mode.value === 'session', registered = isRegistration(), login = normalLogin();
    get('loginFields').hidden = imported; get('sessionFields').hidden = !imported;
    get('registrationFields').hidden = !registered;
    get('label').closest('.two-fields').hidden = registered;
    get('label').required = get('group').required = !registered;
    get('username').required = get('password').required = !imported;
    get('password').autocomplete = registered ? 'new-password' : 'current-password';
    get('confirmPassword').required = get('registrationCode').required = get('agentCode').required = registered;
    get('url').required = imported; get('captcha').required = login && provider() === 'cs';
    get('captchaLine').hidden = !get('captcha').required;
    get('regionField').hidden = !hasRegions(); get('regionSelect').required = hasRegions();
    get('serverField').hidden = true;
    get('existingRoleField').hidden = !login; rolesSelect.required = login;
    get('submitAccount').textContent = imported ? '保存会话' : registered ? '注册游戏账号' : '登录并验证';
    get('loginHelp').textContent = registered ? '填写本端代理码及验证码注册。' : '读取并选择已有角色后登录。';
    status.textContent = ''; update();
    if (login && provider() === 'cs') await challenge();
    if (hasRegions()) {renderRegions(); if (!regionLists.has(provider())) await loadRegions();}
    if (registered) {
      const stamp = revision;
      try {
        const result = await api('/api/onboarding/capabilities', undefined, 'GET');
        if (stamp !== revision || !dialog.open || !isRegistration()) return;
        registrationEnabled = result.registration === true;
        if (registrationEnabled) await registrationChallenge();
        else get('registrationStatus').textContent = result.registrationReason || '此端尚未开放注册。';
      } catch (error) {if (stamp === revision) get('registrationStatus').textContent = error.message;}
      update();
    }
  };
  const open = () => {
    if (!window.providerView?.provider) {window.providerView?.openLanding(); return;}
    dialog.showModal(); changeMode();
  };
  get('addAccount').onclick = open; get('addFirst').onclick = open;
  get('closeDialog').onclick = () => dialog.close(); mode.onchange = changeMode;
  get('loadRegions').onclick = loadRegions; get('loadExistingRoles').onclick = loadRoles;
  get('newCaptcha').onclick = challenge; get('newRegistrationCaptcha').onclick = registrationChallenge;
  rolesSelect.onchange = update;
  for (const id of ['username', 'password']) get(id).addEventListener('input', () => clearRoles('账号或密码已修改，请重新读取已有角色。'));
  get('regionSelect').addEventListener('change', () => clearRoles('区服已修改，请重新读取已有角色。'));
  get('captcha').addEventListener('input', update);
  dialog.addEventListener('close', () => {
    revision++; captchaSequence++; loadingCaptcha = loadingRegions = false;
    clearRoles(); clearCaptcha(); clearRegistration();
    for (const id of ['password', 'confirmPassword', 'roleToken', 'url', 'registrationCode']) get(id).value = '';
    status.textContent = ''; get('registrationStatus').textContent = '';
  });
  form.onsubmit = async event => {
    event.preventDefault(); if (submitting || loadingRoles) return;
    const current = provider(), registered = isRegistration(), imported = mode.value === 'session';
    const chosen = selectedRole();
    if (!imported && !registered && !chosen) {status.textContent = '请先读取并明确选择已有角色。'; return;}
    if (registered && (!registrationEnabled || !registration || registrationSpent)) return;
    if (registered && get('password').value !== get('confirmPassword').value) {status.textContent = '两次输入的密码不一致。'; return;}
    const stamp = revision; submitting = true; status.textContent = registered ? '正在提交注册…' : '正在验证连接…'; update();
    try {
      if (registered) {
        registrationSpent = true;
        const result = await api('/api/onboarding/register', {provider: current,
          username: get('username').value.trim(), password: get('password').value,
          confirmPassword: get('confirmPassword').value, agentCode: get('agentCode').value,
          ticket: registration.ticket, code: get('registrationCode').value.trim(), requestId: registration.requestId});
        if (stamp !== revision || !dialog.open) return;
        status.textContent = result.note || (result.status === 'registered' ? '注册成功，请切换到正常登录。' : '注册结果待核实，请先核实账号状态。');
        get('password').value = get('confirmPassword').value = '';
        toast(status.textContent);
      } else {
        const metadata = {label: get('label').value, group: get('group').value};
        if (imported) {
          await api('/api/accounts', {...metadata, game: get('game').value, url: get('url').value,
            roleToken: get('roleToken').value, connVer: Number(get('connVer').value)});
        } else {
          await api('/api/onboarding/login', {...fields(), ...metadata, serverId: chosen.serverId, roleId: chosen.roleId});
        }
        if (stamp !== revision || !dialog.open) return;
        dialog.close(); toast(imported ? '会话已保存，请先验证连接。' : '已接入，角色验证通过。'); await onSaved();
      }
    } catch (error) {
      if (stamp === revision && dialog.open) {
        status.textContent = registered ? error.message + '；请先核实注册结果，再决定是否刷新验证码。' : error.message;
        if (!registered && current === 'cs') {clearCaptcha();}
      }
    } finally {submitting = false; update();}
  };
  return {open};
};
