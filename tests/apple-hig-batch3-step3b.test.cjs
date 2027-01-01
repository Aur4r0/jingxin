const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function createMockEnv(initialTheme = 'dark') {
  let theme = initialTheme;
  const winListeners = new Map();
  const canvasListeners = new Map();
  let observerConnected = 0;
  const fontsUsed = [];
  const strokeColors = [];
  const dashCalls = [];
  const textCalls = [];

  function addTo(map, type, fn) {
    if (!map.has(type)) map.set(type, new Set());
    map.get(type).add(fn);
  }
  function removeFrom(map, type, fn) {
    if (map.has(type)) map.get(type).delete(fn);
  }
  function countListeners(map) {
    let total = 0;
    for (const set of map.values()) total += set.size;
    return total;
  }

  let currentFont = '';
  let currentStroke = '';
  const ctx2d = {
    get font() { return currentFont; },
    set font(v) { currentFont = String(v); fontsUsed.push(currentFont); },
    get strokeStyle() { return currentStroke; },
    set strokeStyle(v) { currentStroke = String(v); strokeColors.push(currentStroke); },
    fillStyle: '',
    lineWidth: 1,
    lineJoin: 'miter',
    textAlign: 'left',
    textBaseline: 'alphabetic',
    setTransform() {},
    clearRect() {},
    beginPath() {},
    closePath() {},
    moveTo() {},
    lineTo() {},
    quadraticCurveTo() {},
    arc() {},
    stroke() {},
    fill() {},
    fillRect() {},
    save() {},
    restore() {},
    setLineDash(arr) { dashCalls.push(arr); },
    measureText(t) { return { width: String(t).length * 7 }; },
    fillText(t) { textCalls.push(String(t)); },
  };

  const canvas = {
    width: 0,
    height: 0,
    style: {},
    parentNode: { clientWidth: 624, clientHeight: 240 },
    getContext() { return ctx2d; },
    getBoundingClientRect() { return { left: 10, top: 20, width: 600, height: 240 }; },
    getAttribute(name) { return name === 'height' ? '240' : null; },
    addEventListener(type, fn) { addTo(canvasListeners, type, fn); },
    removeEventListener(type, fn) { removeFrom(canvasListeners, type, fn); },
    dispatch(type, event) {
      const set = canvasListeners.get(type);
      if (set) for (const fn of Array.from(set)) fn(event);
    },
  };

  const themePalette = {
    dark: {
      '--chart-line': '#0a84ff',
      '--accent': '#0a84ff',
      '--text-0': '#f5f5f7',
      '--text-2': '#98989d',
      '--surface': '#242426',
      '--border-strong': '#3a3a3c',
      '--chart-grid': '#2c2c2e',
      '--success': '#30d158',
      '--danger': '#ff453a',
    },
    light: {
      '--chart-line': '#0066cc',
      '--accent': '#0066cc',
      '--text-0': '#1d1d1f',
      '--text-2': '#6e6e73',
      '--surface': '#ffffff',
      '--border-strong': '#d2d2d7',
      '--chart-grid': '#e5e5ea',
      '--success': '#1b8a3e',
      '--danger': '#d70015',
    },
  };

  class MockResizeObserver {
    constructor(cb) { this.cb = cb; }
    observe() { observerConnected++; }
    disconnect() { observerConnected = Math.max(0, observerConnected - 1); }
  }

  const sandbox = {
    console,
    Math,
    Number,
    Date,
    String,
    Array,
    Object,
    isFinite,
    parseFloat,
    parseInt,
    devicePixelRatio: 1,
    ResizeObserver: MockResizeObserver,
    requestAnimationFrame(cb) { cb(); return 1; },
    cancelAnimationFrame() {},
    document: {
      documentElement: {
        getAttribute(name) { return name === 'data-theme' ? theme : null; },
      },
      getElementById(id) { return id === 'testCanvas' ? canvas : null; },
    },
    getComputedStyle() {
      return {
        getPropertyValue(prop) { return themePalette[theme][prop] || ''; },
      };
    },
    addEventListener(type, fn) { addTo(winListeners, type, fn); },
    removeEventListener(type, fn) { removeFrom(winListeners, type, fn); },
    dispatchWindow(type) {
      const set = winListeners.get(type);
      if (set) for (const fn of Array.from(set)) fn({ type });
    },
    setTheme(next) { theme = next; },
  };
  sandbox.window = sandbox;

  return {
    sandbox,
    canvas,
    fontsUsed,
    strokeColors,
    dashCalls,
    textCalls,
    getWinListenerCount: () => countListeners(winListeners),
    getCanvasListenerCount: () => countListeners(canvasListeners),
    getObserverCount: () => observerConnected,
  };
}

test('chart-lite.js supports pointermove scrubbing, pointerleave reset, themechange redraw, and zero-leak destroy/re-init', () => {
  const env = createMockEnv('dark');
  vm.runInNewContext(fs.readFileSync('static/chart-lite.js', 'utf8'), env.sandbox);

  const hoverEvents = [];
  const chart = new env.sandbox.Chart(env.canvas, {
    type: 'line',
    data: {
      labels: ['01-01 08:00', '01-01 12:00', '01-01 16:00'],
      datasets: [{ label: '账户权益', data: [1000, 1050, 1120], fill: true }],
    },
    options: {
      useThemeColors: true,
      unit: 'USDT',
      onHover: pt => hoverEvents.push(pt),
    },
  });

  assert.equal(env.canvas.style.touchAction, 'pan-y');
  assert.equal(chart.getHoverState(), null);

  // Move pointer near the last data point (rect.left=10, plot right ~586)
  env.canvas.dispatch('pointermove', { clientX: 580, clientY: 120 });
  const active = chart.getHoverState();
  assert.ok(active, 'pointermove inside plot should activate crosshair hover state');
  assert.equal(active.index, 2);
  assert.equal(active.value, 1120);
  assert.equal(active.delta, 120);
  assert.equal(hoverEvents.length, 1);
  assert.equal(hoverEvents[0].index, 2);
  assert.ok(env.dashCalls.some(d => d[0] === 4 && d[1] === 4), 'crosshair should draw dashed line');

  // Pointerleave resets hover state and calls onHover(null)
  env.canvas.dispatch('pointerleave', {});
  assert.equal(chart.getHoverState(), null);
  assert.equal(hoverEvents.length, 2);
  assert.equal(hoverEvents[1], null);

  // Themechange immediately re-renders using light theme CSS tokens
  env.strokeColors.length = 0;
  env.sandbox.setTheme('light');
  env.sandbox.dispatchWindow('themechange');
  assert.ok(env.strokeColors.includes('#0066cc'), 'themechange should re-render with light theme --chart-line');

  // All canvas fonts strictly >= 13px
  for (const fontStr of env.fontsUsed) {
    const m = fontStr.match(/(\d+)px/);
    assert.ok(m && Number(m[1]) >= 13, `canvas font must be >= 13px, got: ${fontStr}`);
  }

  // Re-initializing on same canvas must auto-destroy prior instance (zero listener leak)
  const winCountBefore = env.getWinListenerCount();
  const canvasCountBefore = env.getCanvasListenerCount();
  const chart2 = new env.sandbox.Chart(env.canvas, {
    type: 'line',
    data: { labels: ['A', 'B'], datasets: [{ data: [10, 20] }] },
  });
  assert.equal(env.getWinListenerCount(), winCountBefore);
  assert.equal(env.getCanvasListenerCount(), canvasCountBefore);
  assert.equal(env.getObserverCount(), 1);

  // Idempotent destroy leaves zero listeners
  chart2.destroy();
  chart2.destroy();
  assert.equal(env.getWinListenerCount(), 0);
  assert.equal(env.getCanvasListenerCount(), 0);
  assert.equal(env.getObserverCount(), 0);
});

test('kline-lite.js supports OHLC crosshair scrubbing with markers, themechange redraw, and zero-leak destroy/re-init', () => {
  const env = createMockEnv('dark');
  vm.runInNewContext(fs.readFileSync('static/kline-lite.js', 'utf8'), env.sandbox);

  const hoverEvents = [];
  const baseTs = Date.UTC(2026, 0, 1, 0, 0, 0);
  const kline = new env.sandbox.KlineLite(env.canvas, {
    candles: [
      [baseTs, 100, 105, 98, 104, 10],
      [baseTs + 3600000, 104, 110, 103, 108, 12],
      [baseTs + 7200000, 108, 112, 101, 102, 15],
    ],
    markers: [{ index: 1, label: '做多', color: '#30d158', position: 'below' }],
    onHover: c => hoverEvents.push(c),
  });

  assert.equal(env.canvas.style.touchAction, 'pan-y');
  assert.equal(kline.getHoverState(), null);

  // Move to middle candle (index 1)
  const midX = kline._candles[1].x;
  env.canvas.dispatch('pointermove', { clientX: 10 + midX, clientY: 120 });
  const hovered = kline.getHoverState();
  assert.ok(hovered);
  assert.equal(hovered.index, 1);
  assert.equal(hovered.open, 104);
  assert.equal(hovered.close, 108);
  assert.deepEqual(Array.from(hovered.markers), ['做多']);
  assert.ok(env.textCalls.some(t => t.includes('开 104.0000') && t.includes('做多')), 'OHLC readout should include O/H/L/C and marker');

  // Pointerleave clears hover
  env.canvas.dispatch('pointerleave', {});
  assert.equal(kline.getHoverState(), null);
  assert.equal(hoverEvents[hoverEvents.length - 1], null);

  // Themechange re-renders with light theme colors
  env.strokeColors.length = 0;
  env.sandbox.setTheme('light');
  env.sandbox.dispatchWindow('themechange');
  assert.ok(env.strokeColors.includes('#1b8a3e') || env.strokeColors.includes('#d70015'), 'themechange should re-render with light theme up/down colors');

  // All canvas fonts >= 13px
  for (const fontStr of env.fontsUsed) {
    const m = fontStr.match(/(\d+)px/);
    assert.ok(m && Number(m[1]) >= 13, `kline font must be >= 13px, got: ${fontStr}`);
  }

  // Same-canvas re-init auto-destroys prior instance
  const winCountBefore = env.getWinListenerCount();
  const canvasCountBefore = env.getCanvasListenerCount();
  const kline2 = new env.sandbox.KlineLite(env.canvas, {
    candles: [[baseTs, 100, 105, 98, 104, 10]],
  });
  assert.equal(env.getWinListenerCount(), winCountBefore);
  assert.equal(env.getCanvasListenerCount(), canvasCountBefore);
  assert.equal(env.getObserverCount(), 1);

  kline2.destroy();
  kline2.destroy();
  assert.equal(env.getWinListenerCount(), 0);
  assert.equal(env.getCanvasListenerCount(), 0);
  assert.equal(env.getObserverCount(), 0);
});

test('templates have zero external CDN references and local vendor assets exist and are non-empty', () => {
  const templatesDir = path.join(process.cwd(), 'templates');
  const cdnRegex = /(cdn\.jsdelivr\.net|unpkg\.com|cdnjs\.cloudflare\.com|fonts\.googleapis\.com)/i;

  function walkHtml(dir) {
    const out = [];
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) out.push(...walkHtml(full));
      else if (entry.name.endsWith('.html')) out.push(full);
    }
    return out;
  }

  const htmlFiles = walkHtml(templatesDir);
  assert.ok(htmlFiles.length >= 10);
  for (const file of htmlFiles) {
    const content = fs.readFileSync(file, 'utf8');
    assert.equal(cdnRegex.test(content), false, `Found external CDN link in ${path.relative(process.cwd(), file)}`);
  }

  const requiredVendorFiles = [
    'static/vendor/bootstrap/bootstrap.min.css',
    'static/vendor/bootstrap/bootstrap.bundle.min.js',
    'static/vendor/bootstrap-icons/bootstrap-icons.min.css',
    'static/vendor/bootstrap-icons/fonts/bootstrap-icons.woff2',
    'static/vendor/bootstrap-icons/fonts/bootstrap-icons.woff',
  ];
  for (const rel of requiredVendorFiles) {
    const stat = fs.statSync(rel);
    assert.ok(stat.isFile() && stat.size > 1024, `Vendor asset missing or empty: ${rel}`);
  }

  const bsBundle = fs.readFileSync('static/vendor/bootstrap/bootstrap.bundle.min.js', 'utf8');
  assert.equal(bsBundle.includes('sourceMappingURL'), false, 'bootstrap.bundle.min.js should not have dangling sourceMappingURL');
});

test('/backtest disposes _klineChart and _eqChart on jx:content-refreshed with idempotent listener registration', () => {
  const html = fs.readFileSync('templates/backtest.html', 'utf8');
  const scriptMatch = html.match(/<script>([\s\S]*?)<\/script>\s*\{%\s*endblock\s*%\}/);
  assert.ok(scriptMatch, 'backtest.html should contain inline script block');

  const winListeners = new Map();
  let klineDestroyed = 0;
  let eqDestroyed = 0;

  const makeEl = () => ({
    value: '',
    textContent: '',
    innerHTML: '',
    style: {},
    options: [],
    scrollIntoView() {},
  });

  const elements = new Map();
  const getEl = id => {
    if (!elements.has(id)) elements.set(id, makeEl());
    return elements.get(id);
  };

  const sandbox = {
    console,
    URLSearchParams,
    Array,
    Object,
    Math,
    Number,
    String,
    escapeHtml: s => String(s ?? ''),
    fmtMoney: v => String(v),
    fmtPct: v => String(v),
    showToast() {},
    setLoading() {},
    api: async () => ({ docs: [] }),
    location: { search: '' },
    document: {
      getElementById: getEl,
    },
    KlineLite: class {
      constructor() {}
      destroy() { klineDestroyed++; }
    },
    Chart: class {
      constructor() {}
      destroy() { eqDestroyed++; }
    },
    addEventListener(type, fn) {
      if (!winListeners.has(type)) winListeners.set(type, new Set());
      winListeners.get(type).add(fn);
    },
    removeEventListener(type, fn) {
      if (winListeners.has(type)) winListeners.get(type).delete(fn);
    },
    dispatchEvent(type) {
      const set = winListeners.get(type);
      if (set) for (const fn of Array.from(set)) fn({ type });
    },
  };
  sandbox.window = sandbox;

  // Evaluate script once and render a backtest result mounting both charts
  vm.runInNewContext(scriptMatch[1], sandbox);
  sandbox.renderBacktestResult({
    symbol: 'BTC-USDT-SWAP',
    timeframe: '15m',
    net_pnl: 10,
    return_pct: 1,
    final_equity: 1010,
    total_trades: 1,
    win_trades: 1,
    loss_trades: 0,
    win_rate_pct: 100,
    max_drawdown_pct: 0,
    profit_factor: 2,
    sharpe_ratio: 1,
    bars_tested: 10,
    candles_preview: [[1700000000000, 100, 105, 99, 104, 1]],
    equity_curve: [{ equity: 1000 }, { equity: 1010 }],
    trades: [],
    assumptions: [],
  });

  // Trigger soft refresh: both charts must be destroyed cleanly
  sandbox.dispatchEvent('jx:content-refreshed');
  assert.equal(klineDestroyed, 1, 'kline chart must be destroyed on jx:content-refreshed');
  assert.equal(eqDestroyed, 1, 'equity chart must be destroyed on jx:content-refreshed');

  // Second soft refresh without re-rendering must not double-destroy
  sandbox.dispatchEvent('jx:content-refreshed');
  assert.equal(klineDestroyed, 1);
  assert.equal(eqDestroyed, 1);

  // Listener count for jx:content-refreshed must remain 1
  assert.equal(winListeners.get('jx:content-refreshed').size, 1);
});
