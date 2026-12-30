const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const { test } = require('node:test');

function createKeyEvent(props) {
  const ev = {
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
  return ev;
}

function createInteractionsEnv({ navigator, elements = {}, queryMap = {}, activeElement = null } = {}) {
  const docListeners = {};
  const winListeners = {};
  const timeouts = [];
  const document = {
    readyState: 'complete',
    activeElement,
    getElementById(id) {
      return elements[id] || null;
    },
    querySelector(sel) {
      return queryMap[sel] || null;
    },
    querySelectorAll(sel) {
      return queryMap[sel] || [];
    },
    addEventListener(type, cb) {
      (docListeners[type] ||= []).push(cb);
    },
  };
  const windowObj = {
    addEventListener(type, cb) {
      (winListeners[type] ||= []).push(cb);
    },
  };
  const context = {
    document,
    window: windowObj,
    navigator: navigator || { platform: 'MacIntel', userAgent: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)' },
    setTimeout(fn, ms) {
      timeouts.push({ fn, ms });
      return timeouts.length;
    },
    clearTimeout() {},
  };
  vm.runInNewContext(fs.readFileSync('static/interactions.js', 'utf8'), context);
  return { context, windowObj, document, docListeners, winListeners, timeouts };
}

test('dual-platform shortcut formatting and keycap sync renders ⌘ on macOS and Ctrl+ on Windows', () => {
  const makeKbd = (key) => ({ dataset: { jxShortcut: key }, textContent: '' });
  const makeBtn = (tpl, key) => ({ dataset: { jxShortcutTitle: tpl, jxShortcutKey: key }, title: '' });

  // macOS UA
  const macK = makeKbd('K');
  const macS = makeKbd('S');
  const macBtn = makeBtn('保存修改 ({shortcut})', 'S');
  const macEnv = createInteractionsEnv({
    navigator: {
      platform: 'MacIntel',
      userAgent: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5) AppleWebKit/537.36',
    },
    queryMap: {
      '[data-jx-shortcut]': [macK, macS],
      '[data-jx-shortcut-title]': [macBtn],
    },
  });
  assert.equal(macEnv.windowObj.jxIsApplePlatform(), true);
  assert.equal(macEnv.windowObj.jxFormatShortcut('k'), '⌘K');
  assert.equal(macEnv.windowObj.jxFormatShortcut('s'), '⌘S');
  assert.equal(macK.textContent, '⌘K');
  assert.equal(macS.textContent, '⌘S');
  assert.equal(macBtn.title, '保存修改 (⌘S)');

  // Windows UA
  const winK = makeKbd('K');
  const winS = makeKbd('S');
  const winBtn = makeBtn('保存修改 ({shortcut})', 'S');
  const winEnv = createInteractionsEnv({
    navigator: {
      userAgentData: { platform: 'Windows' },
      platform: 'Win32',
      userAgent: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
    },
    queryMap: {
      '[data-jx-shortcut]': [winK, winS],
      '[data-jx-shortcut-title]': [winBtn],
    },
  });
  assert.equal(winEnv.windowObj.jxIsApplePlatform(), false);
  assert.equal(winEnv.windowObj.jxFormatShortcut('K'), 'Ctrl+K');
  assert.equal(winEnv.windowObj.jxFormatShortcut('S'), 'Ctrl+S');
  assert.equal(winK.textContent, 'Ctrl+K');
  assert.equal(winS.textContent, 'Ctrl+S');
  assert.equal(winBtn.title, '保存修改 (Ctrl+S)');
});

test('global save shortcut supports Meta+S, Ctrl+S, CapsLock uppercase S, and respects IME composition', () => {
  let submits = 0;
  const btnClasses = new Set();
  const saveBtn = {
    type: 'submit',
    disabled: false,
    classList: {
      add(c) { btnClasses.add(c); },
      remove(c) { btnClasses.delete(c); },
      contains(c) { return btnClasses.has(c); },
    },
  };
  const strategyForm = {
    querySelector(sel) { return sel === '#saveBtn' ? saveBtn : null; },
    contains(el) { return el === saveBtn; },
    requestSubmit() { submits++; },
  };
  const { windowObj, timeouts } = createInteractionsEnv({
    elements: { strategyForm, saveBtn },
  });

  // Meta+S (macOS)
  const evMac = createKeyEvent({ metaKey: true, key: 's', code: 'KeyS' });
  assert.equal(windowObj.jxHandleSaveShortcut(evMac), true);
  assert.equal(evMac.defaultPrevented, true);
  assert.equal(submits, 1);
  assert.equal(btnClasses.has('is-shortcut-active'), true);
  assert.equal(timeouts[0].ms, 180);
  timeouts[0].fn();
  assert.equal(btnClasses.has('is-shortcut-active'), false);

  // Ctrl+S with CapsLock uppercase 'S' (Windows/Linux)
  const evWinCaps = createKeyEvent({ ctrlKey: true, key: 'S', code: 'KeyS' });
  assert.equal(windowObj.jxHandleSaveShortcut(evWinCaps), true);
  assert.equal(evWinCaps.defaultPrevented, true);
  assert.equal(submits, 2);

  // Chinese IME composition must be ignored
  const evIme = createKeyEvent({ ctrlKey: true, key: 's', code: 'KeyS', isComposing: true });
  assert.equal(windowObj.jxHandleSaveShortcut(evIme), false);
  assert.equal(evIme.defaultPrevented, false);
  assert.equal(submits, 2);

  const evIme229 = createKeyEvent({ metaKey: true, key: 's', code: 'KeyS', keyCode: 229 });
  assert.equal(windowObj.jxHandleSaveShortcut(evIme229), false);
  assert.equal(evIme229.defaultPrevented, false);
  assert.equal(submits, 2);
});

test('save shortcut blocks underlying form when command palette is open and routes settings/modal correctly', () => {
  let submits = 0;
  const strategyForm = {
    querySelector() { return null; },
    requestSubmit() { submits++; },
  };
  const envOpenCmdk = createInteractionsEnv({
    elements: { strategyForm },
    queryMap: { '#jxCommandPalette[open]': { open: true } },
  });
  const evBlocked = createKeyEvent({ metaKey: true, key: 's', code: 'KeyS' });
  assert.equal(envOpenCmdk.windowObj.jxHandleSaveShortcut(evBlocked), true);
  assert.equal(evBlocked.defaultPrevented, true);
  assert.equal(submits, 0);

  // /prompt-templates closed modal prevents default without saving
  let tplSaved = 0;
  const closedModal = { classList: { contains() { return false; } } };
  const envClosedModal = createInteractionsEnv({ elements: { editorModal: closedModal } });
  envClosedModal.windowObj.saveTemplate = () => { tplSaved++; };
  const evClosed = createKeyEvent({ ctrlKey: true, key: 's', code: 'KeyS' });
  assert.equal(envClosedModal.windowObj.jxHandleSaveShortcut(evClosed), true);
  assert.equal(evClosed.defaultPrevented, true);
  assert.equal(tplSaved, 0);

  // /prompt-templates open modal calls saveTemplate
  const openModal = { classList: { contains(c) { return c === 'show'; } }, querySelector() { return null; } };
  const envOpenModal = createInteractionsEnv({ elements: { editorModal: openModal } });
  envOpenModal.windowObj.saveTemplate = () => { tplSaved++; };
  const evOpen = createKeyEvent({ ctrlKey: true, key: 's', code: 'KeyS' });
  assert.equal(envOpenModal.windowObj.jxHandleSaveShortcut(evOpen), true);
  assert.equal(evOpen.defaultPrevented, true);
  assert.equal(tplSaved, 1);

  // /settings routes to focused form[data-section], otherwise dirty visible form
  const submittedSections = [];
  const formAccount = {
    dataset: { section: 'account', dirty: 'false' },
    querySelector() { return null; },
    closest() { return null; },
    requestSubmit() { submittedSections.push('account'); },
  };
  const formAi = {
    dataset: { section: 'ai', dirty: 'true' },
    querySelector() { return null; },
    closest() { return { open: true }; },
    requestSubmit() { submittedSections.push('ai'); },
  };
  const envSettings = createInteractionsEnv({
    queryMap: { 'form[data-section]': [formAccount, formAi] },
  });
  const evSettings = createKeyEvent({ metaKey: true, key: 's', code: 'KeyS' });
  assert.equal(envSettings.windowObj.jxHandleSaveShortcut(evSettings), true);
  assert.equal(evSettings.defaultPrevented, true);
  assert.deepEqual(submittedSections, ['ai']);
});

test('Spotlight command palette supports Meta+K, Ctrl+K, CapsLock K, IME guard, and enforces safety redline', () => {
  const winListeners = {};
  const docListeners = {};
  let navigatedHref = '';
  let themeToggled = 0;

  function makeNode(tag) {
    const classes = new Set();
    const attrs = {};
    const listeners = {};
    const children = [];
    return {
      tagName: tag.toUpperCase(),
      className: '',
      textContent: '',
      value: '',
      dataset: {},
      children,
      open: false,
      classList: {
        add(c) { classes.add(c); },
        remove(c) { classes.delete(c); },
        toggle(c, f) { if (f) classes.add(c); else classes.delete(c); },
        contains(c) { return classes.has(c); },
      },
      setAttribute(k, v) { attrs[k] = String(v); },
      getAttribute(k) { return attrs[k]; },
      removeAttribute(k) { delete attrs[k]; },
      addEventListener(t, cb) { (listeners[t] ||= []).push(cb); },
      appendChild(child) { children.push(child); return child; },
      querySelectorAll(sel) {
        if (sel === '.jx-cmdk-item') return children.filter(c => String(c.className).includes('jx-cmdk-item'));
        return [];
      },
      focus() {},
      showModal() { this.open = true; },
      close() {
        this.open = false;
        (listeners.close || []).forEach(fn => fn());
      },
      set innerHTML(v) {
        if (v === '') children.length = 0;
      },
      _listeners: listeners,
    };
  }

  const dialog = makeNode('dialog');
  const input = makeNode('input');
  const list = makeNode('div');
  const prevBtn = { focused: false, focus() { this.focused = true; } };

  const document = {
    readyState: 'complete',
    activeElement: prevBtn,
    getElementById(id) {
      if (id === 'jxCommandPalette') return dialog;
      if (id === 'jxCmdkInput') return input;
      if (id === 'jxCmdkList') return list;
      return null;
    },
    querySelector() { return null; },
    createElement(tag) { return makeNode(tag); },
    addEventListener(type, cb) { (docListeners[type] ||= []).push(cb); },
  };
  const windowObj = {
    location: {
      set href(v) { navigatedHref = v; },
      get href() { return navigatedHref; },
    },
    toggleTheme() { themeToggled++; },
    addEventListener(type, cb) { (winListeners[type] ||= []).push(cb); },
  };
  const context = {
    document,
    window: windowObj,
    fetch: async () => ({ ok: true, json: async () => [{ id: 7, name: '趋势突破', exchange: 'okx', execution_environment: 'demo', enabled: false }] }),
  };

  vm.runInNewContext(fs.readFileSync('static/command-palette.js', 'utf8'), context);
  const palette = windowObj.jxCommandPalette;

  // 1. Safety redline: ZERO dangerous write/trading actions in static commands
  const staticCommands = palette.getStaticCommands();
  const forbiddenPattern = /平仓|全平|紧急|暂停策略|启用策略|切换实盘|切到实盘|模拟盘\/实盘|close_all|emergency|switchEnvironment/i;
  for (const cmd of staticCommands) {
    const combined = `${cmd.id} ${cmd.title} ${cmd.subtitle || ''} ${cmd.href || ''} ${cmd.action || ''}`;
    assert.equal(forbiddenPattern.test(combined), false, `Forbidden dangerous command found: ${combined}`);
  }
  assert.ok(staticCommands.some(c => c.href === '/strategies/new'), 'Must include /strategies/new');
  assert.ok(staticCommands.some(c => c.action === 'toggleTheme'), 'Must include theme toggle');

  // 2. Meta+K opens palette and prevents default
  const evMetaK = createKeyEvent({ metaKey: true, key: 'k', code: 'KeyK' });
  assert.equal(palette.handleGlobalKeydown(evMetaK), true);
  assert.equal(evMetaK.defaultPrevented, true);
  assert.equal(dialog.open, true);

  // 3. IME isComposing on Enter or KeyK must NOT trigger execution or close
  const evImeEnter = createKeyEvent({ key: 'Enter', isComposing: true });
  assert.equal(palette.handlePaletteKeydown(evImeEnter), false);
  assert.equal(evImeEnter.defaultPrevented, false);
  assert.equal(navigatedHref, '');
  assert.equal(dialog.open, true);

  const evImeK = createKeyEvent({ ctrlKey: true, key: 'k', code: 'KeyK', isComposing: true });
  assert.equal(palette.handleGlobalKeydown(evImeK), false);
  assert.equal(evImeK.defaultPrevented, false);
  assert.equal(dialog.open, true);

  // 4. Ctrl+K with CapsLock uppercase 'K' closes palette and prevents default (restoring focus)
  const evCtrlCapsK = createKeyEvent({ ctrlKey: true, key: 'K', code: 'KeyK' });
  assert.equal(palette.handleGlobalKeydown(evCtrlCapsK), true);
  assert.equal(evCtrlCapsK.defaultPrevented, true);
  assert.equal(dialog.open, false);
  assert.equal(prevBtn.focused, true);

  // 5. Reopen, filter by keyword, press Enter to toggle theme
  palette.open();
  input.value = '主题';
  input._listeners.input[0]();
  const evEnter = createKeyEvent({ key: 'Enter' });
  assert.equal(palette.handlePaletteKeydown(evEnter), true);
  assert.equal(evEnter.defaultPrevented, true);
  assert.equal(themeToggled, 1);
  assert.equal(dialog.open, false);
});
