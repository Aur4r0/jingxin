const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const { test } = require('node:test');

function createKeyEvent(props) {
  return {
    key: '',
    code: '',
    keyCode: 0,
    metaKey: false,
    ctrlKey: false,
    altKey: false,
    shiftKey: false,
    isComposing: false,
    defaultPrevented: false,
    preventDefault() {
      this.defaultPrevented = true;
    },
    ...props,
  };
}

function makeClassList(initial = []) {
  const set = new Set(initial);
  return {
    add(...cls) { cls.forEach((c) => set.add(c)); },
    remove(...cls) { cls.forEach((c) => set.delete(c)); },
    toggle(c, force) {
      if (force === undefined) {
        if (set.has(c)) set.delete(c);
        else set.add(c);
        return set.has(c);
      }
      if (force) set.add(c);
      else set.delete(c);
      return !!force;
    },
    contains(c) { return set.has(c); },
  };
}

function createSettingsDomEnv({ initialHash = '', apiImpl = null } = {}) {
  const docListeners = {};
  const winListeners = {};
  const elementsById = {};
  const hashHistory = [];
  const positionModeCalls = [];
  const configUpdates = [];

  const groups = ['account', 'ai', 'notify', 'advanced'];

  const navItems = groups.map((group, idx) => {
    const dot = { hidden: true };
    const sr = { textContent: '' };
    const meta = { dataset: { settingsMeta: group }, textContent: '' };
    const btn = {
      id: `settingsTab-${group}`,
      dataset: { settingsNav: group },
      tabIndex: idx === 0 ? 0 : -1,
      attrs: { 'aria-selected': idx === 0 ? 'true' : 'false' },
      classList: makeClassList(idx === 0 ? ['is-active'] : []),
      focused: false,
      focus() { this.focused = true; },
      setAttribute(k, v) { this.attrs[k] = String(v); },
      getAttribute(k) { return this.attrs[k]; },
      querySelector(sel) {
        if (sel === '.jx-settings-dirty-dot') return dot;
        if (sel === '.jx-settings-dirty-sr') return sr;
        return null;
      },
      closest(sel) {
        if (sel === '[data-settings-nav]') return btn;
        return null;
      },
      _dot: dot,
      _sr: sr,
      _meta: meta,
    };
    elementsById[btn.id] = btn;
    return btn;
  });

  function makeSecretPair(id, name, label, form) {
    const input = {
      id,
      name,
      type: 'password',
      value: '',
      placeholder: '未设置',
      closest(sel) {
        if (sel === 'form[data-section]') return form;
        return null;
      },
    };
    const btn = {
      dataset: { secretToggle: id, secretLabel: label },
      textContent: '显示',
      attrs: { 'aria-pressed': 'false', 'aria-label': `显示 ${label}` },
      setAttribute(k, v) { this.attrs[k] = String(v); },
      getAttribute(k) { return this.attrs[k]; },
      closest(sel) {
        if (sel === '[data-secret-toggle]') return btn;
        if (sel === 'form[data-section]') return form;
        return null;
      },
    };
    elementsById[id] = input;
    return { input, btn };
  }

  function makePanelAndForm(group, section, formId) {
    const feedbackEl = { textContent: '', className: 'settings-feedback', attrs: {}, setAttribute(k, v) { this.attrs[k] = String(v); } };
    const saveStateEl = { textContent: '初始状态' };
    const submitBtn = { type: 'submit', disabled: false, classList: makeClassList() };
    const panel = {
      dataset: { settingsPanel: group },
      hidden: group !== 'account',
      classList: makeClassList(),
      forms: [],
      querySelectorAll(sel) {
        if (sel === 'form[data-section]') return this.forms;
        return [];
      },
    };
    const form = {
      id: formId || '',
      dataset: { section, dirty: 'false', configRevision: '1' },
      _inputs: [],
      _secretBtns: [],
      _entries: [],
      querySelector(sel) {
        if (sel === '[type="submit"]') return submitBtn;
        if (sel === ':scope > .settings-feedback' || sel === '.settings-feedback') return feedbackEl;
        if (sel === '[data-save-state]') return saveStateEl;
        return null;
      },
      querySelectorAll(sel) {
        if (sel === '[data-secret-toggle]') return this._secretBtns;
        if (sel === 'input') return this._inputs;
        return [];
      },
      closest(sel) {
        if (sel === '[data-settings-panel]') return panel;
        if (sel === 'form[data-section]') return form;
        return null;
      },
      _feedbackEl: feedbackEl,
      _saveStateEl: saveStateEl,
      _submitBtn: submitBtn,
    };
    panel.forms.push(form);
    if (formId) elementsById[formId] = form;
    return { panel, form };
  }

  const acc = makePanelAndForm('account', 'account', 'configForm');
  const ai = makePanelAndForm('ai', 'ai', 'aiForm');
  const notify = makePanelAndForm('notify', 'notification', 'notificationForm');
  const binance = makePanelAndForm('account', 'binance', 'binanceForm');
  const adv = makePanelAndForm('advanced', 'advanced', 'advancedForm');

  const aiKeyPair = makeSecretPair('field-ai_default_api_key', 'ai_default_api_key', 'AI API Key', ai.form);
  ai.form._inputs.push(aiKeyPair.input);
  ai.form._secretBtns.push(aiKeyPair.btn);

  const okxKeyPair = makeSecretPair('field-okx_sim_api_key', 'okx_sim_api_key', '模拟盘 API Key', acc.form);
  acc.form._inputs.push(okxKeyPair.input);
  acc.form._secretBtns.push(okxKeyPair.btn);

  const panels = [acc.panel, ai.panel, notify.panel, binance.panel, adv.panel];
  const forms = [acc.form, ai.form, notify.form, binance.form, adv.form];

  const simSwitch = { id: 'simSwitch', checked: true };
  const simLabel = { id: 'simLabel', textContent: '' };
  const liveWarning = { id: 'liveWarning', classList: makeClassList(['d-none']) };
  const savedLiveWarning = { id: 'savedLiveWarning', classList: makeClassList(['d-none']) };
  const positionModeBadge = { id: 'positionModeBadge', textContent: '切换至此页后读取' };
  const positionModeSelect = { id: 'positionModeSelect', value: 'net_mode' };
  const positionModeTip = { id: 'positionModeTip', textContent: '' };
  const settingsNav = { id: 'settingsNav' };
  Object.assign(elementsById, {
    simSwitch,
    simLabel,
    liveWarning,
    savedLiveWarning,
    positionModeBadge,
    positionModeSelect,
    positionModeTip,
    settingsNav,
  });

  const document = {
    getElementById(id) { return elementsById[id] || null; },
    querySelector(sel) {
      const m = sel.match(/^\[data-settings-meta="([^"]+)"\]$/);
      if (m) {
        const nav = navItems.find((n) => n.dataset.settingsNav === m[1]);
        return nav ? nav._meta : null;
      }
      return null;
    },
    querySelectorAll(sel) {
      if (sel === '[data-settings-nav]') return navItems;
      if (sel === '[data-settings-panel]') return panels;
      if (sel === 'form[data-section]') return forms;
      if (sel === '.credential-section') return [{ hidden: false }, { hidden: false }];
      return [];
    },
    addEventListener(type, cb) {
      (docListeners[type] ||= []).push(cb);
    },
  };

  const locationObj = { hash: initialHash };
  const windowObj = {
    location: locationObj,
    history: {
      replaceState(_s, _t, url) {
        locationObj.hash = url;
        hashHistory.push(url);
      },
    },
    addEventListener(type, cb) {
      (winListeners[type] ||= []).push(cb);
    },
    submitSystemConfigUpdate: async (payload) => {
      configUpdates.push(payload);
      return {
        okx_simulated: payload.okx_simulated ?? true,
        ai_default_provider: payload.ai_default_provider || 'deepseek',
        ai_default_model: payload.ai_default_model || 'deepseek-chat',
        tg_bot_token_set: true,
        config_revision: 2,
      };
    },
  };

  class MockFormData {
    constructor(form) {
      this._entries = [];
      for (const inp of form._inputs || []) {
        this._entries.push([inp.name, inp.value]);
      }
      for (const pair of form._entries || []) {
        this._entries.push(pair);
      }
    }
    [Symbol.iterator]() {
      return this._entries[Symbol.iterator]();
    }
  }

  const context = {
    document,
    window: windowObj,
    FormData: MockFormData,
    setLoading() {},
    confirmAction: async () => true,
    api: apiImpl || (async (method, path) => {
      if (path.startsWith('/system/position-mode')) {
        positionModeCalls.push(path);
        return { mode: 'long_short_mode' };
      }
      return {};
    }),
  };

  vm.runInNewContext(fs.readFileSync('static/settings.js', 'utf8'), context);
  return {
    context,
    windowObj,
    document,
    navItems,
    panels,
    forms,
    acc,
    ai,
    notify,
    binance,
    adv,
    aiKeyPair,
    okxKeyPair,
    docListeners,
    winListeners,
    locationObj,
    hashHistory,
    positionModeCalls,
    configUpdates,
  };
}

test('Step 2C: 4-category navigation, URL hash restore, keyboard arrows, and lazy position-mode load', () => {
  // Initial load with #notify hash restores notify group without calling position-mode
  const env = createSettingsDomEnv({ initialHash: '#notify' });
  assert.equal(env.notify.panel.hidden, false);
  assert.equal(env.acc.panel.hidden, true);
  assert.equal(env.binance.panel.hidden, true);
  assert.equal(env.ai.panel.hidden, true);
  assert.equal(env.adv.panel.hidden, true);
  assert.equal(env.navItems[2].getAttribute('aria-selected'), 'true');
  assert.equal(env.positionModeCalls.length, 0);

  // Switch to #ai via click handler
  env.docListeners.click.forEach((fn) => fn({ target: env.navItems[1] }));
  assert.equal(env.ai.panel.hidden, false);
  assert.equal(env.notify.panel.hidden, true);
  assert.equal(env.locationObj.hash, '#ai');
  assert.equal(env.navItems[1].getAttribute('aria-selected'), 'true');
  assert.equal(env.navItems[2].getAttribute('aria-selected'), 'false');

  // Keyboard ArrowDown moves from ai -> notify -> advanced (triggers lazy position mode load once)
  const evDown1 = createKeyEvent({ key: 'ArrowDown', target: env.navItems[1] });
  env.docListeners.keydown.forEach((fn) => fn(evDown1));
  assert.equal(evDown1.defaultPrevented, true);
  assert.equal(env.notify.panel.hidden, false);
  assert.equal(env.navItems[2].focused, true);

  const evDown2 = createKeyEvent({ key: 'ArrowDown', target: env.navItems[2] });
  env.docListeners.keydown.forEach((fn) => fn(evDown2));
  assert.equal(env.adv.panel.hidden, false);
  assert.equal(env.locationObj.hash, '#advanced');
  assert.equal(env.positionModeCalls.length, 1);

  // #risk hash alias resolves cleanly to advanced
  assert.equal(env.windowObj.jxSettings.normalizeGroup('#risk'), 'advanced');

  // Switch to account shows BOTH OKX and multi-venue panels together
  env.windowObj.jxSettings.selectGroup('account');
  assert.equal(env.acc.panel.hidden, false);
  assert.equal(env.binance.panel.hidden, false);
  assert.equal(env.ai.panel.hidden, true);
});

test('Step 2C: cross-group dirty dot lights up on edit, preserves drafts across tabs, and clears on save', async () => {
  const env = createSettingsDomEnv({ initialHash: '#ai' });
  const aiNav = env.navItems[1];
  assert.equal(aiNav._dot.hidden, true);

  // Simulate editing AI API Key
  env.aiKeyPair.input.value = 'sk-secret-value-123';
  env.docListeners.input.forEach((fn) => fn({ target: env.aiKeyPair.input }));
  assert.equal(env.ai.form.dataset.dirty, 'true');
  assert.equal(aiNav._dot.hidden, false);
  assert.equal(aiNav.classList.contains('is-dirty'), true);
  assert.equal(aiNav._sr.textContent, '有未保存的修改');

  // Switch to account tab — AI draft and dirty dot MUST remain intact!
  env.windowObj.jxSettings.selectGroup('account');
  assert.equal(env.ai.form.dataset.dirty, 'true');
  assert.equal(env.aiKeyPair.input.value, 'sk-secret-value-123');
  assert.equal(aiNav._dot.hidden, false);

  // Switch back to AI, reveal password, then save -> dirty dot clears AND secret resets to password + cleared value
  env.windowObj.jxSettings.selectGroup('ai');
  env.docListeners.click.forEach((fn) => fn({ target: env.aiKeyPair.btn }));
  assert.equal(env.aiKeyPair.input.type, 'text');
  assert.equal(env.aiKeyPair.btn.getAttribute('aria-pressed'), 'true');
  assert.equal(env.aiKeyPair.btn.textContent, '隐藏');

  await env.context.saveSection({ preventDefault() {} }, env.ai.form);
  assert.equal(env.configUpdates.length, 1);
  assert.equal(env.configUpdates[0].ai_default_api_key, 'sk-secret-value-123');
  assert.equal(env.ai.form.dataset.dirty, 'false');
  assert.equal(aiNav._dot.hidden, true);
  assert.equal(aiNav.classList.contains('is-dirty'), false);
  assert.equal(aiNav._sr.textContent, '');

  // Security auto-reset after save
  assert.equal(env.aiKeyPair.input.type, 'password');
  assert.equal(env.aiKeyPair.input.value, '');
  assert.equal(env.aiKeyPair.btn.getAttribute('aria-pressed'), 'false');
  assert.equal(env.aiKeyPair.btn.textContent, '显示');
});

test('Step 2C: Meta+S / Ctrl+S routes to active visible settings panel, never hidden first form', () => {
  const submitted = [];
  function makeForm(section, panelHidden, dirty = false) {
    const panel = { hidden: panelHidden, classList: makeClassList() };
    const form = {
      dataset: { section, dirty: dirty ? 'true' : 'false' },
      hidden: false,
      querySelector() { return null; },
      closest(sel) {
        if (sel === '[data-settings-panel]') return panel;
        if (sel === 'form[data-section]') return form;
        return null;
      },
      requestSubmit() { submitted.push(section); },
    };
    return { form, panel };
  }

  // Group 1 (account) is DIRTY but HIDDEN; Group 2 (ai) is ACTIVE and VISIBLE (even if clean)
  const fAcc = makeForm('account', true, true);
  const fAi = makeForm('ai', false, false);
  const fNotify = makeForm('notification', true, false);
  const fAdv = makeForm('advanced', true, false);

  const doc = {
    readyState: 'complete',
    activeElement: null,
    getElementById() { return null; },
    querySelector() { return null; },
    querySelectorAll(sel) {
      if (sel === 'form[data-section]') return [fAcc.form, fAi.form, fNotify.form, fAdv.form];
      return [];
    },
    addEventListener() {},
  };
  const win = { addEventListener() {} };
  const ctx = {
    document: doc,
    window: win,
    navigator: { platform: 'Win32', userAgent: 'Windows' },
    setTimeout() { return 1; },
    clearTimeout() {},
  };
  vm.runInNewContext(fs.readFileSync('static/interactions.js', 'utf8'), ctx);

  // Ctrl+S while AI panel active submits 'ai', NOT hidden dirty 'account'
  const evCtrl = createKeyEvent({ ctrlKey: true, key: 's', code: 'KeyS' });
  assert.equal(win.jxHandleSaveShortcut(evCtrl), true);
  assert.equal(evCtrl.defaultPrevented, true);
  assert.deepEqual(submitted, ['ai']);

  // Switch active panel to 'advanced' and press Meta+S
  fAi.panel.hidden = true;
  fAdv.panel.hidden = false;
  const evMeta = createKeyEvent({ metaKey: true, key: 's', code: 'KeyS' });
  assert.equal(win.jxHandleSaveShortcut(evMeta), true);
  assert.equal(evMeta.defaultPrevented, true);
  assert.deepEqual(submitted, ['ai', 'advanced']);
});

test('Step 2C: every password input in templates/settings.html has a matching secret visibility toggle', () => {
  const html = fs.readFileSync('templates/settings.html', 'utf8');
  const pwMatches = [...html.matchAll(/<input[^>]*\bid="([^"]+)"[^>]*\btype="password"[^>]*>/g)];
  assert.ok(pwMatches.length >= 16, `Expected >= 16 password inputs, got ${pwMatches.length}`);
  for (const m of pwMatches) {
    const id = m[1];
    assert.ok(
      html.includes(`data-secret-toggle="${id}"`),
      `Missing data-secret-toggle button for password input #${id}`
    );
  }
});
