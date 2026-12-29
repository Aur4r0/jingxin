const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const { test } = require('node:test');

function createMockDialogEnv(apiImpl) {
  const appended = [];
  function makeEl(tag) {
    const classes = new Set();
    const listeners = {};
    const el = {
      tagName: tag.toUpperCase(),
      textContent: '',
      id: '',
      type: '',
      disabled: false,
      open: false,
      children: [],
      attributes: {},
      classList: {
        add(c) { classes.add(c); },
        remove(c) { classes.delete(c); },
        toggle(c, force) {
          if (force === undefined) {
            if (classes.has(c)) classes.delete(c); else classes.add(c);
          } else if (force) {
            classes.add(c);
          } else {
            classes.delete(c);
          }
        },
        contains(c) { return classes.has(c); },
      },
      set className(v) {
        classes.clear();
        String(v || '').split(/\s+/).filter(Boolean).forEach(c => classes.add(c));
      },
      get className() { return Array.from(classes).join(' '); },
      setAttribute(k, v) { this.attributes[k] = String(v); },
      append(...nodes) { this.children.push(...nodes); },
      addEventListener(type, cb) { (listeners[type] ||= []).push(cb); },
      focus() {},
      showModal() { this.open = true; },
      close() {
        this.open = false;
        (listeners.close || []).forEach(cb => cb());
      },
      remove() {
        const idx = appended.indexOf(this);
        if (idx >= 0) appended.splice(idx, 1);
      },
    };
    return el;
  }

  const document = {
    createElement: makeEl,
    body: {
      append(node) { appended.push(node); },
    },
  };
  const context = {
    document,
    window: {},
    api: apiImpl,
  };
  vm.runInNewContext(fs.readFileSync('static/interactions.js', 'utf8'), context);
  return { context, appended };
}

test('confirmAction renders explicit multi-exchange live/demo scopes without calling /system/config', async () => {
  let apiCalls = 0;
  const { context, appended } = createMockDialogEnv(async () => {
    apiCalls++;
    return { okx_simulated: true };
  });

  // 1. Binance live scope
  const p1 = context.window.confirmAction({
    title: '一键市价全平',
    detail: '测试详情',
    confirmText: '确认全平',
    danger: true,
    scope: { exchange: 'binance', environment: 'live' },
  });
  assert.equal(appended.length, 1);
  const dialog1 = appended[0];
  const envEl1 = dialog1.children[1];
  const actions1 = dialog1.children[3];
  const acceptBtn1 = actions1.children[1];
  assert.equal(envEl1.textContent, '目标执行作用域：BINANCE 实盘 · 涉及真实资金');
  assert.equal(envEl1.classList.contains('is-live'), true);
  assert.equal(acceptBtn1.disabled, false);
  assert.match(acceptBtn1.className, /btn-danger/);
  assert.equal(apiCalls, 0);
  acceptBtn1.onclick();
  assert.equal(await p1, true);

  // 2. Bybit demo scope
  const p2 = context.window.confirmAction({
    title: '确认平仓',
    detail: '测试详情',
    danger: true,
    scope: { exchange: 'bybit', environment: 'demo' },
  });
  const dialog2 = appended[0];
  const envEl2 = dialog2.children[1];
  assert.equal(envEl2.textContent, '目标执行作用域：BYBIT 模拟盘');
  assert.equal(envEl2.classList.contains('is-live'), false);
  dialog2.children[3].children[0].onclick();
  assert.equal(await p2, false);

  // 3. All exchanges / all environments scope
  const p3 = context.window.confirmAction({
    title: '全部作用域',
    detail: '测试详情',
    scope: { exchange: 'all', environment: 'all' },
  });
  const dialog3 = appended[0];
  const envEl3 = dialog3.children[1];
  assert.match(envEl3.textContent, /当前筛选的全部交易所 \/ 环境/);
  assert.equal(envEl3.classList.contains('is-live'), true);
  dialog3.children[3].children[0].onclick();
  assert.equal(await p3, false);

  // 4. Fallback without scope queries /system/config
  const p4 = context.window.confirmAction({
    title: '默认兼容',
    detail: '无 scope 参数',
  });
  await new Promise(r => setImmediate(r));
  const dialog4 = appended[0];
  const envEl4 = dialog4.children[1];
  assert.equal(apiCalls, 1);
  assert.equal(envEl4.textContent, '当前已保存环境：OKX 模拟盘');
  assert.equal(envEl4.classList.contains('is-live'), false);
  dialog4.children[3].children[0].onclick();
  assert.equal(await p4, false);
});

test('monitor.js pauses automatic refresh while user has non-empty text selection', async () => {
  const elements = {};
  function el(id) {
    return (elements[id] ??= {
      checked: true,
      hidden: true,
      disabled: false,
      textContent: '',
      dataset: { monitorInterval: '15' },
      addEventListener() {},
      contains() { return false; },
      classList: { toggle() {} },
    });
  }
  let scheduled;
  let fetches = 0;
  let selectedText = 'BTC-USDT-SWAP';
  const document = {
    hidden: false,
    activeElement: null,
    querySelector(selector) {
      if (selector === '[data-monitor-interval]') return el('toolbar');
      if (selector === '#monitorContent') return el('monitorContent');
      return null;
    },
    querySelectorAll() { return []; },
    getElementById(id) { return id === 'monitorChartData' ? null : el(id); },
    addEventListener() {},
  };
  const context = {
    document,
    window: {
      addEventListener() {},
      getSelection() { return { toString() { return selectedText; } }; },
    },
    localStorage: { getItem() { return null; }, setItem() {} },
    location: { pathname: '/logs', search: '' },
    Date,
    Number,
    JSON,
    URL,
    AbortController,
    setTimeout(cb) { scheduled = cb; return 1; },
    clearTimeout() {},
    fetch: async () => { fetches++; throw Error('expected network failure'); },
  };
  vm.runInNewContext(fs.readFileSync('static/monitor.js', 'utf8'), context);

  // Active text selection must pause auto-refresh
  await scheduled();
  assert.equal(fetches, 0, '选区非空时应暂缓自动刷新');

  // Whitespace-only or empty selection resumes auto-refresh
  selectedText = '   ';
  await scheduled();
  assert.equal(fetches, 1, '清空选区后应恢复自动刷新');
});
