const fs = require('fs');
const vm = require('vm');
const assert = require('assert');

function makeElement(id) {
  const listeners = {};
  return {
    id,
    checked: true,
    hidden: true,
    disabled: false,
    textContent: '',
    innerHTML: '',
    dataset: { monitorInterval: '15' },
    after() {},
    setAttribute() {},
    querySelector() { return null; },
    addEventListener(evt, fn) { (listeners[evt] ??= new Set()).add(fn); },
    removeEventListener(evt, fn) { listeners[evt]?.delete(fn); },
    dispatch(evt) { for (const fn of [...(listeners[evt] || [])]) fn(); },
    listenerCount(evt) { return (listeners[evt] || new Set()).size; },
    contains() { return false; },
    replaceChildren(...nodes) { this._children = nodes; },
    classList: { toggle() {} },
  };
}

let dom = {
  toolbar: makeElement('toolbar'),
  monitorAuto: makeElement('monitorAuto'),
  monitorStatus: makeElement('monitorStatus'),
  monitorError: makeElement('monitorError'),
  monitorRefresh: makeElement('monitorRefresh'),
  monitorContent: makeElement('monitorContent'),
};

let fetchedUrls = [];
const document = {
  hidden: false,
  activeElement: null,
  querySelector(sel) {
    if (sel === '[data-monitor-interval]') return dom.toolbar;
    if (sel === '#monitorContent') return dom.monitorContent;
    return null;
  },
  querySelectorAll() { return []; },
  getElementById(id) { return dom[id] || null; },
  createElement(tag) { return makeElement(tag); },
  addEventListener() {},
};

const win = { addEventListener() {} };
const context = {
  document,
  window: win,
  localStorage: { getItem() { return null; }, setItem() {} },
  location: { pathname: '/overview', search: '' },
  Date, Number, JSON, URL, AbortController,
  DOMParser: class {
    parseFromString() {
      return {
        getElementById(id) {
          return id === 'monitorContent' ? { querySelector() { return null; }, childNodes: ['updated'] } : null;
        },
      };
    }
  },
  setTimeout() { return 1; },
  clearTimeout() {},
  fetch: async (url) => {
    fetchedUrls.push(String(url));
    if (String(url).includes('/api/runtime/status')) {
      return { ok: true, status: 200, url: 'http://127.0.0.1/api/runtime/status', json: async () => ({}) };
    }
    return { ok: true, status: 200, url: 'http://127.0.0.1/overview', text: async () => '<div id="monitorContent"></div>' };
  },
};

vm.runInNewContext(fs.readFileSync('static/monitor.js', 'utf8'), context);

(async () => {
  assert.equal(typeof win.rebindMonitor, 'function', 'rebindMonitor 必须导出');
  const oldButton = dom.monitorRefresh;
  const oldAuto = dom.monitorAuto;
  assert.equal(oldButton.listenerCount('click'), 1);

  // Simulate soft refresh replacing DOM nodes inside .pp-content
  dom = {
    toolbar: makeElement('toolbar'),
    monitorAuto: makeElement('monitorAuto'),
    monitorStatus: makeElement('monitorStatus'),
    monitorError: makeElement('monitorError'),
    monitorRefresh: makeElement('monitorRefresh'),
    monitorContent: makeElement('monitorContent'),
  };

  assert.equal(win.rebindMonitor(), true, '软刷新后应重新绑定新控件');
  assert.equal(oldButton.listenerCount('click'), 0, '旧刷新按钮监听应解绑');
  assert.equal(oldAuto.listenerCount('change'), 0, '旧自动刷新开关监听应解绑');
  assert.equal(dom.monitorRefresh.listenerCount('click'), 1, '新刷新按钮应已绑定监听');

  dom.monitorRefresh.dispatch('click');
  await new Promise(r => setTimeout(r, 20));
  assert.equal(fetchedUrls.filter(u => u === '/overview').length, 1, '点击软刷新后的新刷新按钮应触发一次页面刷新请求');
  assert.match(dom.monitorStatus.textContent, /自动刷新已开启/, '状态应写入新 DOM 节点');
  console.log('软刷新重新绑定验证通过');
})().catch(e => {
  console.error(e);
  process.exitCode = 1;
});
