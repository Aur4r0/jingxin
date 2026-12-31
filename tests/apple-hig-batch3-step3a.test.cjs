const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

function loadAppHelpers() {
  const ctx = {
    window: {},
    document: {},
    console,
    setTimeout,
    clearTimeout,
  };
  ctx.window = ctx;
  vm.runInNewContext(fs.readFileSync('static/app.js', 'utf8'), ctx);
  return ctx;
}

test('fmtMoney formats positive, negative, thousands, signed, and non-finite fallbacks', () => {
  const { fmtMoney } = loadAppHelpers();
  assert.equal(fmtMoney(12345.678), '12,345.68');
  assert.equal(fmtMoney(12345.678, 2, true), '+12,345.68');
  assert.equal(fmtMoney(-9876.5, 2, true), '-9,876.50');
  assert.equal(fmtMoney(-0.00001, 2, true), '0.00');
  assert.equal(fmtMoney(0, 2, true), '0.00');
  assert.equal(fmtMoney('10248.6', 2), '10,248.60');
  assert.equal(fmtMoney(42, 0), '42');
  assert.equal(fmtMoney(null), '—');
  assert.equal(fmtMoney(undefined), '—');
  assert.equal(fmtMoney(''), '—');
  assert.equal(fmtMoney(NaN), '—');
  assert.equal(fmtMoney(Infinity), '—');
  assert.equal(fmtMoney(-Infinity), '—');
  assert.equal(fmtMoney(true), '—');
});

test('fmtPct formats percentages and preserves em-dash fallback', () => {
  const { fmtPct } = loadAppHelpers();
  assert.equal(fmtPct(12.345), '12.35%');
  assert.equal(fmtPct(12.345, 2, true), '+12.35%');
  assert.equal(fmtPct(-3.4, 1, true), '-3.4%');
  assert.equal(fmtPct(0, 2, true), '0.00%');
  assert.equal(fmtPct(null), '—');
  assert.equal(fmtPct(NaN), '—');
  assert.equal(fmtPct(Infinity), '—');
});

test('monitor.js pulses only [data-metric-key] elements whose text changed on refresh', async () => {
  function makeMetricEl(key, text) {
    const classes = new Set();
    return {
      dataset: { metricKey: key },
      textContent: text,
      classList: {
        add(c) { classes.add(c); },
        remove(c) { classes.delete(c); },
        contains(c) { return classes.has(c); },
      },
    };
  }

  let currentMetrics = [
    makeMetricEl('overview.total_equity', '10,000.00'),
    makeMetricEl('overview.available_balance', '9,500.00'),
    makeMetricEl('overview.unrealized_pnl', '+12.30'),
  ];

  const nextMetrics = [
    makeMetricEl('overview.total_equity', '10,250.50'),
    makeMetricEl('overview.available_balance', '9,500.00'),
    makeMetricEl('overview.unrealized_pnl', '+262.80'),
  ];

  const monitorContent = {
    childNodes: currentMetrics,
    contains: () => false,
    querySelectorAll(sel) {
      return sel === '[data-metric-key]' ? this.childNodes : [];
    },
    replaceChildren(...nodes) {
      this.childNodes = nodes;
    },
  };

  const button = { disabled: false, addEventListener() {}, removeEventListener() {} };
  const auto = { checked: false, addEventListener() {}, removeEventListener() {} };
  const status = { textContent: '' };
  const error = { hidden: true, textContent: '' };
  const toolbar = { dataset: { monitorInterval: '15' }, after() {} };

  const scheduledTimeouts = [];
  const context = {
    console,
    URL,
    AbortController,
    Map,
    Date,
    setTimeout(fn, ms) {
      scheduledTimeouts.push({ fn, ms });
      return scheduledTimeouts.length;
    },
    clearTimeout() {},
    localStorage: { getItem: () => 'off', setItem() {} },
    location: { pathname: '/overview', search: '' },
    addEventListener() {},
    window: null,
    document: {
      hidden: false,
      activeElement: null,
      addEventListener() {},
      querySelector(sel) {
        if (sel === '[data-monitor-interval]') return toolbar;
        if (sel === '#monitorContent') return monitorContent;
        return null;
      },
      querySelectorAll: () => [],
      createElement: () => ({ id: '', className: '', hidden: true, innerHTML: '', setAttribute() {}, querySelector: () => null }),
      getElementById(id) {
        return {
          monitorAuto: auto,
          monitorStatus: status,
          monitorError: error,
          monitorRefresh: button,
          monitorContent,
        }[id] || null;
      },
    },
    DOMParser: class {
      parseFromString() {
        return {
          getElementById(id) {
            if (id !== 'monitorContent') return null;
            return {
              childNodes: nextMetrics,
              querySelector: () => null,
            };
          },
        };
      }
    },
    fetch: async () => ({
      ok: true,
      status: 200,
      url: 'http://127.0.0.1/overview',
      text: async () => '<div id="monitorContent"></div>',
    }),
  };
  context.window = context;

  vm.runInNewContext(fs.readFileSync('static/monitor.js', 'utf8'), context);
  await context.refreshMonitor();

  assert.equal(nextMetrics[0].classList.contains('jx-metric-pulse'), true, 'changed total_equity should pulse');
  assert.equal(nextMetrics[1].classList.contains('jx-metric-pulse'), false, 'unchanged available_balance must not pulse');
  assert.equal(nextMetrics[2].classList.contains('jx-metric-pulse'), true, 'changed unrealized_pnl should pulse');

  // Verify cleanup timeout removes pulse class
  const pulseClearers = scheduledTimeouts.filter(t => t.ms === 650);
  assert.equal(pulseClearers.length, 2);
  pulseClearers.forEach(t => t.fn());
  assert.equal(nextMetrics[0].classList.contains('jx-metric-pulse'), false);
  assert.equal(nextMetrics[2].classList.contains('jx-metric-pulse'), false);
});

test('/risk Chinese status mapping eliminates raw STALE/MISSING_SYNC/UNKNOWN and login/base versions match', () => {
  const riskHtml = fs.readFileSync('templates/risk.html', 'utf8');
  const scriptMatch = riskHtml.match(/<script>([\s\S]*?)<\/script>/);
  assert.ok(scriptMatch, 'risk.html should have inline script');

  const ctx = {
    window: {},
    document: {
      getElementById: () => null,
    },
    location: { search: '', href: 'http://127.0.0.1/risk' },
    URLSearchParams,
    URL,
    history: { replaceState() {} },
    console,
    api: async () => ({}),
  };
  ctx.window = ctx;
  vm.runInNewContext(scriptMatch[1], ctx);

  assert.equal(ctx.formatDataValidityLabel('VALID'), '有效');
  assert.equal(ctx.formatDataValidityLabel('STALE'), '已过期');
  assert.equal(ctx.formatDataValidityLabel('MISSING_SYNC'), '未同步');
  assert.equal(ctx.formatDataValidityLabel('UNKNOWN'), '未确认');
  assert.equal(ctx.formatHealthLabel('账本不可信 (MISSING_SYNC)', 'UNKNOWN'), '账本不可信（未同步）');
  assert.equal(ctx.formatHealthLabel('账本不可信 (STALE)', 'STALE'), '账本不可信（已过期）');
  assert.equal(ctx.formatHealthLabel('', 'STALE'), '数据过期');
  assert.equal(ctx.formatAccountMasked('UNKNOWN'), '未配置账户');
  assert.equal(ctx.formatExecStatusLabel('PROTECTION_FAILED'), '保护单失败');

  // Verify base.html and login.html share the exact same apple-studio.css version
  const baseHtml = fs.readFileSync('templates/base.html', 'utf8');
  const loginHtml = fs.readFileSync('templates/login.html', 'utf8');
  const baseVer = baseHtml.match(/apple-studio\.css\?v=([^"']+)/);
  const loginVer = loginHtml.match(/apple-studio\.css\?v=([^"']+)/);
  assert.ok(baseVer && loginVer, 'both base.html and login.html must reference apple-studio.css with ?v=');
  assert.equal(loginVer[1], baseVer[1], 'login.html and base.html apple-studio.css versions must match');
});
