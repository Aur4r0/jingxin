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
    target: null,
    defaultPrevented: false,
    preventDefault() {
      this.defaultPrevented = true;
    },
    ...props,
  };
}

function makeFakeNode(tag, id = '') {
  const classes = new Set();
  const attrs = {};
  const listeners = {};
  const children = [];
  const node = {
    nodeType: 1,
    tagName: tag.toUpperCase(),
    id,
    className: '',
    textContent: '',
    value: '',
    hidden: false,
    disabled: false,
    open: false,
    tabIndex: 0,
    scrollTop: 0,
    isConnected: true,
    dataset: {},
    style: {},
    children,
    focused: false,
    scrolledIntoView: false,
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
    focus() { this.focused = true; },
    scrollIntoView() { this.scrolledIntoView = true; },
    showModal() { this.open = true; },
    close() {
      this.open = false;
      (listeners.close || []).forEach(fn => fn());
    },
    querySelector(sel) {
      if (sel === '[data-inspector-nav="prev"]') return _findInTree(this, n => n.dataset && n.dataset.inspectorNav === 'prev');
      if (sel === '[data-inspector-nav="next"]') return _findInTree(this, n => n.dataset && n.dataset.inspectorNav === 'next');
      return null;
    },
    querySelectorAll() { return []; },
    matches() { return false; },
    closest() { return null; },
    set innerHTML(v) {
      if (v === '') children.length = 0;
      else throw new Error('XSS guard: innerHTML must not be assigned non-empty string');
    },
    _classes: classes,
    _attrs: attrs,
    _listeners: listeners,
  };
  return node;
}

function _findInTree(node, predicate) {
  if (!node || !Array.isArray(node.children)) return null;
  for (const child of node.children) {
    if (predicate(child)) return child;
    const nested = _findInTree(child, predicate);
    if (nested) return nested;
  }
  return null;
}

function _collectAllNodes(node, out = []) {
  if (!node) return out;
  out.push(node);
  if (Array.isArray(node.children)) {
    for (const c of node.children) _collectAllNodes(c, out);
  }
  return out;
}

test('Low-1: command palette does not open over .pp-confirm[open] or .modal.show and still calls preventDefault', () => {
  let otherModal = null;
  const dialog = makeFakeNode('dialog', 'jxCommandPalette');
  const input = makeFakeNode('input', 'jxCmdkInput');
  const list = makeFakeNode('div', 'jxCmdkList');

  const document = {
    readyState: 'complete',
    activeElement: null,
    getElementById(id) {
      if (id === 'jxCommandPalette') return dialog;
      if (id === 'jxCmdkInput') return input;
      if (id === 'jxCmdkList') return list;
      return null;
    },
    querySelector(sel) {
      if (sel.includes('dialog[open]:not(#jxCommandPalette)') && otherModal) return otherModal;
      return null;
    },
    createElement(tag) { return makeFakeNode(tag); },
    addEventListener() {},
  };
  const windowObj = { addEventListener() {} };
  vm.runInNewContext(fs.readFileSync('static/command-palette.js', 'utf8'), { document, window: windowObj });
  const palette = windowObj.jxCommandPalette;

  // Case 1: .pp-confirm[open] active
  otherModal = { className: 'pp-confirm', open: true };
  const evMetaK = createKeyEvent({ metaKey: true, key: 'k', code: 'KeyK' });
  assert.equal(palette.handleGlobalKeydown(evMetaK), true);
  assert.equal(evMetaK.defaultPrevented, true);
  assert.equal(dialog.open, false);

  // Case 2: Bootstrap .modal.show active
  otherModal = { className: 'modal show' };
  const evCtrlK = createKeyEvent({ ctrlKey: true, key: 'k', code: 'KeyK' });
  assert.equal(palette.handleGlobalKeydown(evCtrlK), true);
  assert.equal(evCtrlK.defaultPrevented, true);
  assert.equal(dialog.open, false);

  // Case 3: No blocking modal -> opens normally
  otherModal = null;
  const evOpen = createKeyEvent({ ctrlKey: true, key: 'k', code: 'KeyK' });
  assert.equal(palette.handleGlobalKeydown(evOpen), true);
  assert.equal(evOpen.defaultPrevented, true);
  assert.equal(dialog.open, true);
});

test('Inspector: open/close, ArrowUp/ArrowDown switching, Escape focus restore, IME/input guards, zero-XSS, soft refresh reset', () => {
  const byId = {};
  const winListeners = {};
  const docListeners = {};

  function registerTree(node) {
    if (node && node.id) byId[node.id] = node;
    if (node && Array.isArray(node.children)) node.children.forEach(registerTree);
  }

  const body = makeFakeNode('body');
  const origAppend = body.appendChild.bind(body);
  body.appendChild = (child) => {
    origAppend(child);
    registerTree(child);
    return child;
  };

  const row1 = makeFakeNode('div', 'row1');
  row1.dataset.inspectorRow = 'log';
  row1._inspectorData = {
    id: '101',
    created_at: '12-30 10:00:00',
    strategy_name: '恶意策略 <script>window.__xss=1</script>',
    symbol: 'BTC-USDT-SWAP',
    action_label: '做多',
    state_label: '保护单失败 · 需人工补挂',
    state_kind: 'negative',
    state_description: '止损失败 <img src=x onerror=alert(1)>',
    execution_status: 'PROTECTION_FAILED',
    risk_result: '',
    order_id: 'ord-101',
    confidence: '88%（非胜率）',
    error_message: 'TP/SL 下单失败',
    parsed_reasoning: '突破上轨 <svg onload=alert(1)>',
    prompt_sent: '<script>unsafe</script>',
    ai_raw_response: '{"action":"long"}',
    market_snapshot: '{"price":95000,"rsi":62.5}',
  };

  const row2 = makeFakeNode('div', 'row2');
  row2.dataset.inspectorRow = 'log';
  row2._inspectorData = {
    id: '102',
    created_at: '12-30 10:15:00',
    strategy_name: '稳健策略',
    symbol: 'ETH-USDT-SWAP',
    action_label: '持有',
    state_label: '观望',
    state_kind: 'neutral',
    state_description: '等待信号',
    execution_status: 'HOLD',
    market_snapshot: '',
  };

  const rows = [row1, row2];
  const document = {
    body,
    getElementById(id) {
      if (byId[id]) return byId[id];
      const found = _findInTree(body, n => n.id === id);
      if (found) byId[id] = found;
      return found;
    },
    querySelector() { return null; },
    querySelectorAll(sel) {
      if (sel === '[data-inspector-row]') return rows;
      return [];
    },
    createElement(tag) { return makeFakeNode(tag); },
    createTextNode(text) { return { nodeType: 3, textContent: String(text) }; },
    addEventListener(type, cb) { (docListeners[type] ||= []).push(cb); },
  };
  const windowObj = {
    addEventListener(type, cb) { (winListeners[type] ||= []).push(cb); },
  };

  vm.runInNewContext(fs.readFileSync('static/inspector.js', 'utf8'), {
    document,
    window: windowObj,
    setTimeout,
    clearTimeout,
  });

  const inspector = windowObj.jxInspector;
  assert.equal(inspector.isOpen(), false);

  // Open row1
  assert.equal(inspector.open(row1), true);
  assert.equal(inspector.isOpen(), true);
  assert.equal(row1._classes.has('is-selected'), true);
  assert.equal(row1._attrs['aria-selected'], 'true');
  assert.equal(document.getElementById('jxInspector')._classes.has('is-open'), true);
  assert.equal(document.getElementById('jxInspectorTitle').textContent, '恶意策略 <script>window.__xss=1</script>');

  // Zero-XSS verification: no <SCRIPT>, <IMG>, or <SVG> nodes created in inspector body
  const allBodyNodes = _collectAllNodes(document.getElementById('jxInspectorBody'));
  assert.equal(allBodyNodes.some(n => ['SCRIPT', 'IMG', 'SVG'].includes(n.tagName)), false);
  // Formatted market_snapshot JSON rendered
  const snapPre = allBodyNodes.find(n => String(n.className).includes('jx-inspector-snapshot'));
  assert.ok(snapPre, 'market_snapshot pre must be rendered');
  assert.ok(snapPre.textContent.includes('"price": 95000'));
  // High-risk callout rendered for PROTECTION_FAILED
  const callout = allBodyNodes.find(n => String(n.className).includes('is-danger'));
  assert.ok(callout, 'PROTECTION_FAILED callout must be rendered');

  // Guard 1: IME isComposing must be ignored
  const evIme = createKeyEvent({ key: 'ArrowDown', isComposing: true });
  assert.equal(inspector.handleKeydown(evIme), false);
  assert.equal(evIme.defaultPrevented, false);
  assert.equal(row1._classes.has('is-selected'), true);

  // Guard 2: Editable input focus must ignore ArrowDown
  const evInput = createKeyEvent({ key: 'ArrowDown', target: { tagName: 'INPUT' } });
  assert.equal(inspector.handleKeydown(evInput), false);
  assert.equal(evInput.defaultPrevented, false);
  assert.equal(row1._classes.has('is-selected'), true);

  // ArrowDown switches to row2 and scrolls into view
  const evDown = createKeyEvent({ key: 'ArrowDown', target: body });
  assert.equal(inspector.handleKeydown(evDown), true);
  assert.equal(evDown.defaultPrevented, true);
  assert.equal(row1._classes.has('is-selected'), false);
  assert.equal(row2._classes.has('is-selected'), true);
  assert.equal(row2._attrs['aria-selected'], 'true');
  assert.equal(row2.scrolledIntoView, true);
  assert.equal(document.getElementById('jxInspectorTitle').textContent, '稳健策略');

  // Empty market_snapshot friendly fallback
  const body2Nodes = _collectAllNodes(document.getElementById('jxInspectorBody'));
  assert.ok(body2Nodes.some(n => n.textContent === '该记录无市场快照'));

  // ArrowUp returns to row1
  const evUp = createKeyEvent({ key: 'ArrowUp', target: body });
  assert.equal(inspector.handleKeydown(evUp), true);
  assert.equal(row1._classes.has('is-selected'), true);
  assert.equal(row2._classes.has('is-selected'), false);

  // Escape closes and restores focus to row1
  row1.focused = false;
  const evEsc = createKeyEvent({ key: 'Escape', target: body });
  assert.equal(inspector.handleKeydown(evEsc), true);
  assert.equal(evEsc.defaultPrevented, true);
  assert.equal(inspector.isOpen(), false);
  assert.equal(row1.focused, true);
  assert.equal(row1._classes.has('is-selected'), false);

  // Soft refresh closes drawer without restoring focus to detached row
  inspector.open(row2);
  assert.equal(inspector.isOpen(), true);
  row2.focused = false;
  (winListeners['jx:content-refreshed'] || []).forEach(fn => fn());
  assert.equal(inspector.isOpen(), false);
  assert.equal(row2.focused, false);
});

test('monitor.js skips polling DOM replacement when .jx-inspector.is-open is present', async () => {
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
  let scheduled = null;
  let fetches = 0;
  let inspectorOpen = true;
  const document = {
    hidden: false,
    activeElement: null,
    querySelector(sel) {
      if (sel === '[data-monitor-interval]') return el('toolbar');
      if (sel === '#monitorContent') return el('monitorContent');
      if (sel.includes('.jx-inspector.is-open') && inspectorOpen) return {};
      return null;
    },
    querySelectorAll() { return []; },
    getElementById(id) { return id === 'monitorChartData' ? null : el(id); },
    addEventListener() {},
  };
  const context = {
    document,
    window: { addEventListener() {} },
    localStorage: { getItem() { return null; }, setItem() {} },
    location: { pathname: '/logs', search: '' },
    Date,
    Number,
    JSON,
    URL,
    AbortController,
    setTimeout(cb) { scheduled = cb; return 1; },
    clearTimeout() {},
    fetch: async () => {
      fetches++;
      throw Error('network');
    },
  };
  vm.runInNewContext(fs.readFileSync('static/monitor.js', 'utf8'), context);

  // While inspector is open, scheduled auto-refresh must skip fetch
  await scheduled();
  assert.equal(fetches, 0, 'polling must pause while .jx-inspector.is-open is present');

  // Once inspector closes, polling resumes
  inspectorOpen = false;
  await scheduled();
  assert.equal(fetches, 1, 'polling must resume after inspector closes');
});
