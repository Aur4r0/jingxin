const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const { test } = require('node:test');

function loadStudioModule(extraGlobals = {}) {
  const listeners = { click: [], input: [], change: [], 'jx:segmented-change': [] };
  const winListeners = {};
  const defaultDoc = {
    addEventListener(type, cb) {
      (listeners[type] ||= []).push(cb);
    },
    getElementById() { return null; },
    querySelectorAll() { return []; },
  };
  const defaultWin = {
    addEventListener(type, cb) {
      (winListeners[type] ||= []).push(cb);
    },
  };
  const context = {
    document: extraGlobals.document || defaultDoc,
    window: extraGlobals.window || defaultWin,
    Event: extraGlobals.Event || class FakeEvent {
      constructor(type, opts) {
        this.type = type;
        this.bubbles = !!(opts && opts.bubbles);
      }
    },
    URLSearchParams,
    Number,
    Math,
    ...extraGlobals,
  };
  vm.runInNewContext(fs.readFileSync('static/strategy-studio.js', 'utf8'), context);
  return {
    window: context.window,
    listeners,
    winListeners,
  };
}

test('calcStrategyRiskPreview: fixed notional vs risk-per-trade sizing and invalid fallback to —', () => {
  const { window } = loadStudioModule();
  const calc = window.jxCalcStrategyRiskPreview;

  // 1. Fixed notional mode
  const fixed = calc({
    mode: 'fixed',
    positionUsdt: 600,
    leverage: 3,
    stopLossPct: 2,
    takeProfitPct: 6,
  });
  assert.equal(fixed.mode, 'fixed');
  assert.equal(fixed.notional, 600);
  assert.equal(fixed.margin, 200);
  assert.equal(fixed.estMaxLoss, 12);
  assert.equal(fixed.rrRatio, 3);
  assert.equal(fixed.formatted.notional, '600.00 U');
  assert.equal(fixed.formatted.margin, '200.00 U');
  assert.equal(fixed.formatted.estMaxLoss, '12.00 U');
  assert.equal(fixed.formatted.rrRatio, '1 : 3.00');

  // 2. Risk-per-trade mode (uncapped)
  // refEquity=10000, risk=1% -> budget=100 U, sl=2% -> rawNotional=5000 U
  // cap = 10000 * 5 * 20% = 10000 U -> finalNotional=5000 U, margin=1000 U
  const riskUncapped = calc({
    mode: 'risk',
    riskPerTradePct: 1,
    maxPositionPct: 20,
    leverage: 5,
    stopLossPct: 2,
    takeProfitPct: 4,
    refEquity: 10000,
  });
  assert.equal(riskUncapped.mode, 'risk');
  assert.equal(riskUncapped.riskBudget, 100);
  assert.equal(riskUncapped.notional, 5000);
  assert.equal(riskUncapped.capped, false);
  assert.equal(riskUncapped.margin, 1000);
  assert.equal(riskUncapped.formatted.riskPct, '1.00%');
  assert.equal(riskUncapped.formatted.capPct, '20.0%');
  assert.equal(riskUncapped.formatted.riskBudget, '100.00 U');
  assert.equal(riskUncapped.formatted.notional, '5,000.00 U');
  assert.equal(riskUncapped.formatted.margin, '1,000.00 U');

  // 3. Risk-per-trade mode (capped by max_position_pct)
  // refEquity=10000, risk=2% -> budget=200 U, sl=0.5% -> rawNotional=40000 U
  // cap = 10000 * 3 * 10% = 3000 U -> finalNotional=3000 U, capped=true
  const riskCapped = calc({
    mode: 'risk',
    riskPerTradePct: 2,
    maxPositionPct: 10,
    leverage: 3,
    stopLossPct: 0.5,
    takeProfitPct: 1.5,
    refEquity: 10000,
  });
  assert.equal(riskCapped.capped, true);
  assert.equal(riskCapped.notional, 3000);
  assert.equal(riskCapped.margin, 1000);

  // 4. Invalid / empty / out-of-range inputs fall back cleanly to '—'
  const badFixed = calc({
    mode: 'fixed',
    positionUsdt: '',
    leverage: 0,
    stopLossPct: -1,
    takeProfitPct: NaN,
  });
  assert.equal(badFixed.formatted.notional, '—');
  assert.equal(badFixed.formatted.margin, '—');
  assert.equal(badFixed.formatted.estMaxLoss, '—');
  assert.equal(badFixed.formatted.rrRatio, '—');

  const badRisk = calc({
    mode: 'risk',
    riskPerTradePct: 0,
    leverage: 25,
    stopLossPct: 0,
    takeProfitPct: 0,
  });
  assert.equal(badRisk.formatted.riskPct, '—');
  assert.equal(badRisk.formatted.riskBudget, '—');
  assert.equal(badRisk.formatted.notional, '—');
  assert.equal(badRisk.formatted.margin, '—');
});

test('serializePositionSizing: fixed mode zeroes risk_per_trade_pct; risk mode preserves risk and cap', () => {
  const { window } = loadStudioModule();
  const serialize = window.jxSerializePositionSizing;

  const fixedPayload = serialize('fixed', {
    position_usdt: '250',
    risk_per_trade_pct: '2.5',
    max_position_pct: '15',
    take_profit_pct: '4.5',
    stop_loss_pct: '1.5',
  });
  assert.equal(fixedPayload.position_usdt, 250);
  assert.equal(fixedPayload.risk_per_trade_pct, 0);
  assert.equal(fixedPayload.max_position_pct, 15);
  assert.equal(fixedPayload.take_profit_pct, 4.5);
  assert.equal(fixedPayload.stop_loss_pct, 1.5);

  const riskPayload = serialize('risk', {
    position_usdt: '250',
    risk_per_trade_pct: '1.5',
    max_position_pct: '25',
    take_profit_pct: '6',
    stop_loss_pct: '2',
  });
  assert.equal(riskPayload.risk_per_trade_pct, 1.5);
  assert.equal(riskPayload.max_position_pct, 25);
  assert.equal(riskPayload.position_usdt, 250);
});

test('Variable pill click inserts token at cursor position, advances caret, focuses, and fires input dirty event', () => {
  const dispatched = [];
  const textarea = {
    id: 'promptTemplate',
    value: '周期:  当前价格: {current_price}',
    selectionStart: 4,
    selectionEnd: 4,
    focused: false,
    focus() { this.focused = true; },
    setSelectionRange(s, e) {
      this.selectionStart = s;
      this.selectionEnd = e;
    },
    dispatchEvent(ev) {
      dispatched.push(ev.type);
      return true;
    },
  };

  const listeners = {};
  const document = {
    addEventListener(type, cb) { (listeners[type] ||= []).push(cb); },
    getElementById(id) { return id === 'promptTemplate' ? textarea : null; },
    querySelectorAll() { return []; },
  };
  loadStudioModule({ document });

  const pillGroup = { dataset: { varTarget: 'promptTemplate' } };
  const pill = {
    dataset: { var: '{timeframe}' },
    textContent: '{timeframe}',
    closest(sel) {
      if (sel === '.jx-var-pill') return pill;
      if (sel === '[data-var-target]') return pillGroup;
      return null;
    },
  };

  // Simulate delegated click on .jx-var-pill
  (listeners.click || []).forEach(fn => fn({ target: pill }));

  assert.equal(textarea.value, '周期: {timeframe} 当前价格: {current_price}');
  assert.equal(textarea.selectionStart, 4 + '{timeframe}'.length);
  assert.equal(textarea.selectionEnd, 4 + '{timeframe}'.length);
  assert.equal(textarea.focused, true);
  assert.deepEqual(dispatched, ['input']);
});

test('strategy_edit.html and prompt_templates.html share single-source-of-truth prompt_variables macro', () => {
  const macroSrc = fs.readFileSync('templates/components/workspace.html', 'utf8');
  const strategySrc = fs.readFileSync('templates/strategy_edit.html', 'utf8');
  const promptTplSrc = fs.readFileSync('templates/prompt_templates.html', 'utf8');

  // Macro defines single source of truth with real backend variables
  assert.ok(macroSrc.includes('{% macro prompt_variables('), 'workspace.html must define prompt_variables macro');
  for (const requiredVar of [
    '{symbol}',
    '{timeframe}',
    '{position_notional_usdt}',
    '{bb_position}',
    '{bb_width_pct}',
    '{volume_ratio}',
    '{upper_shadow_ratio}',
    '{equity}',
    '{available_balance}',
    '{indicators}',
  ]) {
    assert.ok(macroSrc.includes(`'${requiredVar}'`), `prompt_variables macro missing ${requiredVar}`);
  }
  assert.ok(macroSrc.includes('class="jx-var-pill"'), 'macro must render .jx-var-pill buttons');

  // Both templates import and invoke prompt_variables instead of duplicating inline variable lists
  assert.ok(strategySrc.includes("prompt_variables('promptTemplate')"), 'strategy_edit.html must use prompt_variables macro');
  assert.ok(promptTplSrc.includes("prompt_variables('editContent')"), 'prompt_templates.html must use prompt_variables macro');
  assert.ok(!strategySrc.includes('可用变量:'), 'strategy_edit.html must not keep duplicated inline variable list');
  assert.ok(!promptTplSrc.includes('可用变量:'), 'prompt_templates.html must not keep duplicated inline variable list');
});
