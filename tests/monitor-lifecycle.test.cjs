const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const script = fs.readFileSync('static/monitor.js', 'utf8');
const response = { ok: true, status: 200, url: 'http://localhost/trades?source=legacy', text: async () => '<main></main>' };

function setup(fetchResponse, isBusy = () => false, initialPreference = null) {
  const listeners = {};
  const timers = new Map();
  const elements = new Map();
  let timerId = 0;
  let requests = 0;
  let replacements = 0;
  let protectedDetail = '';
  function element(id) {
    if (!elements.has(id)) {
      elements.set(id, {
        checked: true, hidden: true, disabled: false, textContent: '',
        dataset: { monitorInterval: '30' }, addEventListener() {},
        contains() { return false; }, replaceChildren() { replacements++; },
      });
    }
    return elements.get(id);
  }
  const document = {
    hidden: false, activeElement: null,
    querySelector(selector) {
      if (selector === '[data-monitor-interval]') return element('toolbar');
      if (selector === '#monitorContent') return element('monitorContent');
      return isBusy() || (protectedDetail && selector.includes(protectedDetail + '[open]')) ? {} : null;
    },
    querySelectorAll() { return []; },
    getElementById(id) { return id === 'monitorChartData' ? null : element(id); },
    addEventListener(type, listener) { listeners[type] = listener; },
  };
  const window = { addEventListener(type, listener) { listeners[type] = listener; } };
  class DOMParser {
    parseFromString() {
      return { getElementById: () => ({ querySelector: () => null, childNodes: [] }) };
    }
  }
  vm.runInNewContext(script, {
    window, document, DOMParser, URL, AbortController,
    location: { pathname: '/trades', search: '?source=legacy' },
    localStorage: { getItem: () => initialPreference, setItem() {} },
    fetch(url, options) {
      if (url === '/api/runtime/status') {
        return Promise.resolve({ ok: true, json: async () => ({}) });
      }
      assert.equal(url, '/trades?source=legacy');
      assert.equal(options.method, undefined);
      requests++;
      return fetchResponse(options);
    },
    setTimeout(fn, delay) { const id = ++timerId; timers.set(id, { fn, delay }); return id; },
    clearTimeout(id) { timers.delete(id); },
  });
  function runTimer(delay) {
    const task = [...timers].find(([, timer]) => timer.delay === delay);
    assert(task, '指定的计时器应存在');
    timers.delete(task[0]);
    return task[1].fn();
  }
  return {
    window, element, document, listeners, timers, runTimer,
    setDetail(selector) { protectedDetail = selector; },
    get requests() { return requests; },
    get replacements() { return replacements; },
  };
}

async function run() {
  const cache = setup(async () => response);
  assert.equal(cache.timers.size, 1);
  cache.listeners.pagehide({ persisted: true });
  assert.equal(cache.timers.size, 0);
  await cache.window.refreshMonitor();
  assert.equal(cache.requests, 0);
  cache.listeners.pageshow({ persisted: true });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(cache.requests, 1);
  assert.equal(cache.replacements, 1);
  assert.equal(cache.timers.size, 1, '从往返缓存恢复后继续定时刷新');
  await cache.runTimer(30000);
  assert.equal(cache.requests, 2);
  assert.equal(cache.replacements, 2);
  const disabled = setup(async () => response, () => false, 'off');
  disabled.listeners.pagehide({ persisted: true });
  disabled.listeners.pageshow({ persisted: true });
  assert.equal(disabled.requests, 0, '返回时保留关闭自动刷新的偏好');

  let finishBody;
  let parsingBody;
  const reading = new Promise(resolve => { parsingBody = resolve; });
  const hidden = setup(async () => ({
    ...response, text: () => new Promise(resolve => { finishBody = resolve; parsingBody(); }),
  }));
  const pending = hidden.window.refreshMonitor();
  await reading;
  hidden.document.hidden = true;
  hidden.listeners.visibilitychange();
  hidden.document.hidden = false;
  hidden.listeners.visibilitychange();
  finishBody('<main></main>');
  await pending;
  assert.equal(hidden.replacements, 0, '进入过后台的旧响应不能覆盖页面');
  assert.equal(hidden.element('monitorError').hidden, true, '主动取消不提示失败');
  assert.equal(hidden.element('monitorRefresh').disabled, false);
  assert.equal(hidden.timers.size, 1);

  const timeout = setup(({ signal }) => new Promise((_, reject) => {
    signal.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')));
  }));
  const stalled = timeout.window.refreshMonitor();
  timeout.runTimer(12000);
  await stalled;
  assert.match(timeout.element('monitorError').textContent, /读取超时.*保留上次/);
  assert.equal(timeout.timers.size, 1);

  const open = setup(async () => response);
  for (const selector of ['details.tdb-method', 'details.tdb-legacy-record']) {
    open.setDetail(selector);
    await open.runTimer(30000);
    assert.equal(open.requests, 0, '历史页展开内容时不自动替换');
  }
  open.setDetail('');
  await open.runTimer(30000);
  assert.equal(open.replacements, 1);
}

run().catch(error => { console.error(error); process.exitCode = 1; });
