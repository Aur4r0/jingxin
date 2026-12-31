let savedEnvironment;
let savedConfigRevision;
let revealOther = false;
let _positionModeLoaded = false;
let _settingsGlobalsBound = false;

const SETTINGS_GROUPS = ['account', 'ai', 'notify', 'advanced'];
const SETTINGS_HASH_ALIAS = {
  account: 'account',
  ai: 'ai',
  notify: 'notify',
  notification: 'notify',
  advanced: 'advanced',
  risk: 'advanced',
};

const secretNames = new Set([
  'okx_live_api_key', 'okx_live_secret_key', 'okx_live_passphrase',
  'okx_sim_api_key', 'okx_sim_secret_key', 'okx_sim_passphrase',
  'ai_default_api_key', 'tg_bot_token',
  'binance_live_api_key', 'binance_live_secret_key',
  'binance_sim_api_key', 'binance_sim_secret_key',
  'bybit_live_api_key', 'bybit_live_secret_key',
  'bybit_sim_api_key', 'bybit_sim_secret_key',
]);

function _getAccountForm() {
  return typeof document !== 'undefined' && typeof document.getElementById === 'function'
    ? document.getElementById('configForm')
    : null;
}

function _getSimSwitch() {
  return typeof document !== 'undefined' && typeof document.getElementById === 'function'
    ? document.getElementById('simSwitch')
    : null;
}

function normalizeSettingsGroup(raw) {
  const cleaned = String(raw || '').replace(/^#/, '').trim().toLowerCase();
  return SETTINGS_HASH_ALIAS[cleaned] || 'account';
}

function selectSettingsGroup(group, opts) {
  const nextGroup = normalizeSettingsGroup(group);
  const updateHash = !(opts && opts.updateHash === false);
  const shouldLoadAdvanced = !(opts && opts.loadAdvanced === false);
  if (typeof document === 'undefined' || typeof document.querySelectorAll !== 'function') {
    return nextGroup;
  }

  document.querySelectorAll('[data-settings-nav]').forEach((btn) => {
    const isActive = btn.dataset && btn.dataset.settingsNav === nextGroup;
    btn.classList.toggle('is-active', isActive);
    btn.setAttribute('aria-selected', String(isActive));
    btn.tabIndex = isActive ? 0 : -1;
  });

  document.querySelectorAll('[data-settings-panel]').forEach((panel) => {
    const isActive = panel.dataset && panel.dataset.settingsPanel === nextGroup;
    panel.hidden = !isActive;
  });

  if (updateHash && typeof window !== 'undefined') {
    const targetHash = `#${nextGroup}`;
    if (window.location && window.location.hash !== targetHash) {
      if (window.history && typeof window.history.replaceState === 'function') {
        window.history.replaceState(null, '', targetHash);
      } else {
        window.location.hash = targetHash;
      }
    }
  }

  if (nextGroup === 'advanced' && shouldLoadAdvanced && !_positionModeLoaded) {
    _positionModeLoaded = true;
    loadPositionMode();
  }

  return nextGroup;
}

function syncSettingsDirtyIndicators() {
  if (typeof document === 'undefined' || typeof document.querySelectorAll !== 'function') return;
  const dirtyByGroup = {};
  SETTINGS_GROUPS.forEach((g) => { dirtyByGroup[g] = false; });

  document.querySelectorAll('[data-settings-panel]').forEach((panel) => {
    const group = panel.dataset && panel.dataset.settingsPanel;
    if (!group) return;
    const forms = typeof panel.querySelectorAll === 'function'
      ? Array.from(panel.querySelectorAll('form[data-section]'))
      : [];
    if (forms.some((f) => f.dataset && f.dataset.dirty === 'true')) {
      dirtyByGroup[group] = true;
    }
  });

  document.querySelectorAll('[data-settings-nav]').forEach((btn) => {
    const group = btn.dataset && btn.dataset.settingsNav;
    const isDirty = !!dirtyByGroup[group];
    btn.classList.toggle('is-dirty', isDirty);
    const dot = typeof btn.querySelector === 'function' ? btn.querySelector('.jx-settings-dirty-dot') : null;
    if (dot) dot.hidden = !isDirty;
    const sr = typeof btn.querySelector === 'function' ? btn.querySelector('.jx-settings-dirty-sr') : null;
    if (sr) sr.textContent = isDirty ? '有未保存的修改' : '';
  });
}

function _applySecretButtonState(btn, revealed) {
  if (!btn) return;
  const label = (btn.dataset && btn.dataset.secretLabel) || '密钥';
  btn.setAttribute('aria-pressed', String(revealed));
  btn.textContent = revealed ? '隐藏' : '显示';
  btn.setAttribute('aria-label', `${revealed ? '隐藏' : '显示'} ${label}`);
}

function toggleSecretVisibility(btn) {
  if (!btn || typeof document === 'undefined' || typeof document.getElementById !== 'function') return false;
  const targetId = (btn.dataset && btn.dataset.secretToggle)
    || (typeof btn.getAttribute === 'function' ? btn.getAttribute('data-secret-toggle') : '');
  if (!targetId) return false;
  const input = document.getElementById(targetId);
  if (!input) return false;
  const reveal = input.type === 'password';
  input.type = reveal ? 'text' : 'password';
  _applySecretButtonState(btn, reveal);
  return reveal;
}

function resetFormSecrets(form, opts) {
  if (!form || typeof form.querySelectorAll !== 'function') return;
  const clearValues = !!(opts && opts.clearValues);
  form.querySelectorAll('[data-secret-toggle]').forEach((btn) => {
    const targetId = (btn.dataset && btn.dataset.secretToggle)
      || (typeof btn.getAttribute === 'function' ? btn.getAttribute('data-secret-toggle') : '');
    const input = targetId && typeof document !== 'undefined' && typeof document.getElementById === 'function'
      ? document.getElementById(targetId)
      : null;
    if (input) {
      input.type = 'password';
      if (clearValues && input.value) {
        input.value = '';
        input.placeholder = '已设置，留空保留';
      }
    }
    _applySecretButtonState(btn, false);
  });
  form.querySelectorAll('input').forEach((input) => {
    if (!secretNames.has(input.name)) return;
    input.type = 'password';
    if (clearValues && input.value) {
      input.value = '';
      input.placeholder = '已设置，留空保留';
    }
  });
}

function toggleSimWarning() {
  const simSwitch = _getSimSwitch();
  const labelEl = document.getElementById('simLabel');
  if (!simSwitch || !labelEl) return;
  if (savedEnvironment === null) {
    labelEl.textContent = `已保存环境未知 · 当前草稿：${simSwitch.checked ? '模拟盘' : '实盘'}（尚未确认）`;
  } else {
    labelEl.textContent = `${simSwitch.checked === savedEnvironment ? '已保存环境' : '待保存环境'}：${simSwitch.checked ? '模拟盘' : '实盘'}${simSwitch.checked !== savedEnvironment ? '（尚未生效）' : ''}`;
  }
  const liveWarning = document.getElementById('liveWarning');
  if (liveWarning) liveWarning.classList.toggle('d-none', simSwitch.checked);
  const sections = document.querySelectorAll('.credential-section');
  sections.forEach((section, index) => {
    section.hidden = !revealOther && (simSwitch.checked ? index === 0 : index === 1);
  });
}

window.syncSavedEnvironmentFromConfig = function (config) {
  const accountForm = _getAccountForm();
  const simSwitch = _getSimSwitch();
  if (!config || typeof config.okx_simulated !== 'boolean') {
    savedEnvironment = null;
    toggleSimWarning();
    return;
  }
  const wasDirty = accountForm && accountForm.dataset.dirty === 'true';
  savedEnvironment = config.okx_simulated;
  if (typeof config.config_revision === 'number') {
    savedConfigRevision = config.config_revision;
  }
  if (!wasDirty && simSwitch) {
    simSwitch.checked = config.okx_simulated;
  }
  document.getElementById('savedLiveWarning')?.classList.toggle('d-none', config.okx_simulated);
  const metaAccount = document.querySelector('[data-settings-meta="account"]');
  if (metaAccount) {
    metaAccount.textContent = `${config.okx_simulated ? 'OKX 模拟盘' : 'OKX 实盘'} · 多交易所`;
  }
  toggleSimWarning();
};

function showOtherCredentials() {
  revealOther = !revealOther;
  const btn = document.getElementById('otherCredentials');
  if (btn) {
    btn.setAttribute('aria-expanded', String(revealOther));
    btn.textContent = revealOther ? '收起另一套账户凭据' : '展开另一套账户凭据';
  }
  toggleSimWarning();
}

function feedback(form, message, error = false) {
  const el = form.querySelector(':scope > .settings-feedback') || form.querySelector('.settings-feedback');
  if (el) {
    el.textContent = message;
    el.className = `settings-feedback ${error ? 'text-danger' : 'text-success'}`;
    el.setAttribute('role', error ? 'alert' : 'status');
  }
  if (!error) {
    form.dataset.dirty = 'false';
    const state = form.querySelector('[data-save-state]');
    if (state) state.textContent = '已保存 · 连接状态以测试结果为准';
    syncSettingsDirtyIndicators();
  }
}

async function saveSection(event, form) {
  event.preventDefault();
  const button = form.querySelector('[type="submit"]');
  const simSwitch = _getSimSwitch();
  const payload = {};
  for (const [key, value] of new FormData(form)) {
    if (secretNames.has(key) && !String(value).trim()) continue;
    payload[key] = value;
  }
  if (form.dataset.section === 'account' && simSwitch) {
    payload.okx_simulated = simSwitch.checked;
    if (payload.okx_simulated !== savedEnvironment) {
      if (!await confirmAction({
        title: `切换为${payload.okx_simulated ? '模拟盘' : '实盘'}`,
        detail: '保存后，OKX 默认切换环境将更新（已独立绑定执行环境的策略不会自动改绑）；旧环境的持仓不会自动关闭或迁移。建议先检查两套账户。',
        confirmText: '确认切换',
        danger: !payload.okx_simulated,
      })) return;
    }
  }
  if (typeof setLoading === 'function') setLoading(button, true);
  try {
    const config = (typeof window.submitSystemConfigUpdate === 'function')
      ? await window.submitSystemConfigUpdate(payload, 'settings')
      : await api('PUT', '/system/config', payload);
    if (config && typeof config.config_revision === 'number') {
      savedConfigRevision = config.config_revision;
    }
    if (form.dataset.section === 'account' && config) {
      savedEnvironment = config.okx_simulated;
      document.getElementById('savedLiveWarning')?.classList.toggle('d-none', config.okx_simulated);
      const metaAccount = document.querySelector('[data-settings-meta="account"]');
      if (metaAccount) {
        metaAccount.textContent = `${config.okx_simulated ? 'OKX 模拟盘' : 'OKX 实盘'} · 多交易所`;
      }
      toggleSimWarning();
    }
    resetFormSecrets(form, { clearValues: true });
    if (form.dataset.section === 'ai' && config) {
      const metaAi = document.querySelector('[data-settings-meta="ai"]');
      if (metaAi) metaAi.textContent = `${config.ai_default_provider} · ${config.ai_default_model}`;
    }
    if (form.dataset.section === 'notification' && config) {
      const metaNotify = document.querySelector('[data-settings-meta="notify"]');
      if (metaNotify) metaNotify.textContent = `${config.tg_bot_token_set ? '已配置' : '未配置'} · Telegram`;
    }
    feedback(form, '本区域配置已保存。其他区域未修改。');
  } catch (error) {
    feedback(form, '保存失败：' + error.message + '。输入内容已保留，请检查后重试。', true);
  } finally {
    if (typeof setLoading === 'function') setLoading(button, false);
  }
}

async function testConnection(button) {
  const result = document.getElementById('connResult');
  result.className = 'settings-feedback';
  result.textContent = '正在测试已保存的交易账户…';
  setLoading(button, true);
  try {
    const data = await api('POST', '/system/test-connection');
    result.textContent = `${data.mode || ''} · ${data.message}`;
    result.classList.add(data.ok ? 'text-success' : 'text-danger');
    if (!data.ok) result.textContent += ' 请检查已保存的账户环境、凭据权限和代理连接。';
  } catch (error) {
    result.textContent = '连接测试失败：' + error.message + '。请检查网络与已保存配置。';
    result.classList.add('text-danger');
  } finally {
    setLoading(button, false);
  }
}

async function testTelegram(button) {
  const fd = new FormData(document.getElementById('notificationForm'));
  const result = document.getElementById('tgTestResult');
  result.className = 'settings-feedback';
  result.textContent = '正在发送测试消息…';
  setLoading(button, true);
  try {
    const data = await api('POST', '/system/test-telegram', Object.fromEntries(fd));
    result.textContent = data.message;
    result.classList.add(data.ok ? 'text-success' : 'text-danger');
  } catch (error) {
    result.textContent = '测试消息发送失败：' + error.message + '。请检查机器人、接收人和代理设置。';
    result.classList.add('text-danger');
  } finally {
    setLoading(button, false);
  }
}

function renderPositionMode(mode) {
  const badge = document.getElementById('positionModeBadge');
  const select = document.getElementById('positionModeSelect');
  if (badge) badge.textContent = mode === 'long_short_mode' ? '双向持仓' : '单向持仓';
  if (select) select.value = mode;
}

function getSavedOkxEnv() {
  return savedEnvironment === false ? 'live' : 'demo';
}

async function loadPositionMode() {
  const env = getSavedOkxEnv();
  try {
    const data = await api('GET', `/system/position-mode?environment=${encodeURIComponent(env)}`);
    renderPositionMode(data.mode);
  } catch (error) {
    const badge = document.getElementById('positionModeBadge');
    const tip = document.getElementById('positionModeTip');
    if (badge) badge.textContent = '读取失败';
    if (tip) tip.textContent = '无法读取已保存账户的持仓模式：' + error.message;
  }
}

async function setPositionMode() {
  const mode = document.getElementById('positionModeSelect').value;
  const label = mode === 'long_short_mode' ? '双向持仓' : '单向持仓';
  const env = getSavedOkxEnv();
  const envLabel = env === 'live' ? '实盘 · 涉及真实资金' : '模拟盘';
  if (!await confirmAction({
    title: `修改账户持仓模式（OKX · ${envLabel}）`,
    detail: `将已保存的 OKX ${envLabel}账户切换为${label}，会直接修改交易所账户设置。存在持仓或挂单时，交易所可能拒绝操作。此操作不使用尚未保存的账户配置。`,
    confirmText: '应用持仓模式',
    danger: true,
  })) return;
  const button = document.getElementById('setPositionModeBtn');
  setLoading(button, true);
  try {
    const payload = { mode, environment: env };
    if (typeof savedConfigRevision === 'number' && !Number.isNaN(savedConfigRevision)) {
      payload.expected_config_revision = savedConfigRevision;
    }
    const data = await api('PUT', '/system/position-mode', payload);
    renderPositionMode(data.mode || mode);
    document.getElementById('positionModeTip').textContent = data.message || '持仓模式已更新';
  } catch (error) {
    document.getElementById('positionModeTip').textContent = '切换失败：' + error.message;
  } finally {
    setLoading(button, false);
  }
}

async function testBinance(button, environment) {
  const result = button.parentElement.querySelector('.binance-test-result');
  result.textContent = '正在读取已保存的账户配置…';
  result.classList.remove('text-danger', 'text-success');
  setLoading(button, true);
  try {
    const data = await api('POST', '/system/test-binance', { environment });
    result.textContent = data.message;
    result.classList.add('text-success');
  } catch (error) {
    result.textContent = error.message;
    result.classList.add('text-danger');
  } finally {
    setLoading(button, false);
  }
}

async function testVenue(button, exchange, environment) {
  const result = button.parentElement.querySelector('.binance-test-result');
  result.textContent = `正在测试已保存的 ${exchange.toUpperCase()} 账户…`;
  result.classList.remove('text-danger', 'text-success');
  setLoading(button, true);
  try {
    const data = await api('POST', '/system/test-exchange', { exchange, environment });
    result.textContent = data.message;
    result.classList.add('text-success');
  } catch (error) {
    result.textContent = error.message;
    result.classList.add('text-danger');
  } finally {
    setLoading(button, false);
  }
}

function _bindSettingsGlobals() {
  if (_settingsGlobalsBound || typeof document === 'undefined' || typeof document.addEventListener !== 'function') {
    return;
  }
  _settingsGlobalsBound = true;

  document.addEventListener('click', (event) => {
    const target = event.target;
    if (!target || typeof target.closest !== 'function') return;

    const navBtn = target.closest('[data-settings-nav]');
    if (navBtn) {
      selectSettingsGroup(navBtn.dataset.settingsNav, { updateHash: true });
      return;
    }

    const secretBtn = target.closest('[data-secret-toggle]');
    if (secretBtn) {
      toggleSecretVisibility(secretBtn);
    }
  });

  document.addEventListener('keydown', (event) => {
    const target = event.target;
    const navBtn = target && typeof target.closest === 'function' ? target.closest('[data-settings-nav]') : null;
    if (!navBtn) return;
    const items = Array.from(document.querySelectorAll('[data-settings-nav]'));
    const idx = items.indexOf(navBtn);
    if (idx < 0) return;

    if (event.key === 'Enter' || event.key === ' ') {
      event.preventDefault();
      selectSettingsGroup(navBtn.dataset.settingsNav, { updateHash: true });
      return;
    }

    let nextIdx = -1;
    if (event.key === 'ArrowDown' || event.key === 'ArrowRight') nextIdx = (idx + 1) % items.length;
    else if (event.key === 'ArrowUp' || event.key === 'ArrowLeft') nextIdx = (idx - 1 + items.length) % items.length;
    else if (event.key === 'Home') nextIdx = 0;
    else if (event.key === 'End') nextIdx = items.length - 1;
    if (nextIdx >= 0 && nextIdx !== idx) {
      event.preventDefault();
      items[nextIdx].focus();
      selectSettingsGroup(items[nextIdx].dataset.settingsNav, { updateHash: true });
    }
  });

  const markDirty = (event) => {
    const target = event.target;
    const form = target && typeof target.closest === 'function' ? target.closest('form[data-section]') : null;
    if (!form) return;
    form.dataset.dirty = 'true';
    const hint = typeof form.querySelector === 'function' ? form.querySelector('[data-save-state]') : null;
    if (hint) hint.textContent = '有未保存的修改';
    syncSettingsDirtyIndicators();
  };
  document.addEventListener('input', markDirty);
  document.addEventListener('change', markDirty);

  if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
    window.addEventListener('hashchange', () => {
      if (document.getElementById('settingsNav')) {
        selectSettingsGroup(window.location.hash, { updateHash: false });
      }
    });
    window.addEventListener('jx:content-refreshed', () => {
      if (document.getElementById('settingsNav')) {
        initSettingsPage();
      }
    });
  }
}

function initSettingsPage() {
  const accountForm = _getAccountForm();
  const simSwitch = _getSimSwitch();
  if (simSwitch) savedEnvironment = simSwitch.checked;
  if (accountForm && accountForm.dataset.configRevision) {
    savedConfigRevision = Number(accountForm.dataset.configRevision);
  }
  _positionModeLoaded = false;
  toggleSimWarning();
  const initialHash = typeof window !== 'undefined' && window.location ? window.location.hash : '';
  const hasExplicitHash = !!(initialHash && initialHash.replace(/^#/, '').trim());
  selectSettingsGroup(initialHash || 'account', {
    updateHash: false,
    loadAdvanced: hasExplicitHash,
  });
  syncSettingsDirtyIndicators();
}

if (typeof window !== 'undefined') {
  window.jxSettings = {
    selectGroup: selectSettingsGroup,
    normalizeGroup: normalizeSettingsGroup,
    syncDirtyIndicators: syncSettingsDirtyIndicators,
    toggleSecretVisibility,
    resetFormSecrets,
    init: initSettingsPage,
  };
}

_bindSettingsGlobals();
initSettingsPage();
