const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const { test } = require('node:test');

test('setLoading locks button width, is idempotent on repeated calls, and restores cleanly', () => {
  const classes = new Set();
  const attrs = {};
  const btn = {
    offsetWidth: 112,
    disabled: false,
    innerHTML: '<span>刷新</span>',
    dataset: {},
    style: { minWidth: '' },
    classList: {
      add(c) { classes.add(c); },
      remove(c) { classes.delete(c); },
      contains(c) { return classes.has(c); },
    },
    setAttribute(k, v) { attrs[k] = String(v); },
    removeAttribute(k) { delete attrs[k]; },
  };

  const context = { window: {}, document: {} };
  vm.runInNewContext(fs.readFileSync('static/app.js', 'utf8'), context);

  context.setLoading(btn, true);
  assert.equal(btn.disabled, true);
  assert.equal(btn.style.minWidth, '112px');
  assert.equal(btn.dataset.origText, '<span>刷新</span>');
  assert.equal(classes.has('jx-btn-loading'), true);
  assert.equal(attrs['aria-busy'], 'true');
  assert.match(btn.innerHTML, /jx-btn-label/);
  assert.match(btn.innerHTML, /jx-btn-spinner/);
  assert.match(btn.innerHTML, /aria-hidden="true"/);

  // Repeated setLoading(btn, true) must be idempotent and never overwrite original HTML
  const loadingHtml = btn.innerHTML;
  btn.offsetWidth = 140;
  context.setLoading(btn, true);
  assert.equal(btn.dataset.origText, '<span>刷新</span>');
  assert.equal(btn.style.minWidth, '112px');
  assert.equal(btn.innerHTML, loadingHtml);

  // Exiting loading restores original HTML and clears temporary styles/attributes
  context.setLoading(btn, false);
  assert.equal(btn.disabled, false);
  assert.equal(btn.innerHTML, '<span>刷新</span>');
  assert.equal(btn.style.minWidth, '');
  assert.equal(classes.has('jx-btn-loading'), false);
  assert.equal(attrs['aria-busy'], undefined);
  assert.equal(btn.dataset.jxLoading, undefined);
});

test('jx-segmented syncs thumb, target select, and rebinds idempotently on jx:content-refreshed', () => {
  const docListeners = {};
  const winListeners = {};
  let changeEvents = 0;

  function makeOpt(value, left, width, tone) {
    const classes = new Set(['jx-segmented-opt']);
    const attrs = { 'aria-checked': 'false' };
    return {
      offsetLeft: left,
      offsetWidth: width,
      disabled: false,
      tabIndex: -1,
      dataset: tone ? { value, tone } : { value },
      classList: {
        add(c) { classes.add(c); },
        remove(c) { classes.delete(c); },
        toggle(c, force) { if (force) classes.add(c); else classes.delete(c); },
        contains(c) { return classes.has(c); },
      },
      getAttribute(k) { return attrs[k]; },
      setAttribute(k, v) { attrs[k] = String(v); },
      closest(sel) {
        if (sel === '.jx-segmented-opt') return this;
        if (sel === '.jx-segmented') return seg;
        return null;
      },
      focus() {},
    };
  }

  const thumb = { style: { width: '', transform: '' } };
  const optDemo = makeOpt('demo', 3, 68);
  const optLive = makeOpt('live', 71, 56, 'danger');
  const segClasses = new Set(['jx-segmented']);
  const seg = {
    dataset: { target: 'riskEnv' },
    classList: {
      add(c) { segClasses.add(c); },
      remove(c) { segClasses.delete(c); },
      contains(c) { return segClasses.has(c); },
    },
    querySelector(sel) { return sel === '.jx-segmented-thumb' ? thumb : null; },
    querySelectorAll(sel) { return sel === '.jx-segmented-opt' ? [optDemo, optLive] : []; },
    dispatchEvent() {},
  };

  const targetSelect = {
    id: 'riskEnv',
    value: 'demo',
    dispatchEvent(ev) {
      if (ev.type === 'change') changeEvents++;
    },
  };

  const document = {
    readyState: 'complete',
    getElementById(id) { return id === 'riskEnv' ? targetSelect : null; },
    querySelectorAll(sel) {
      if (sel === '.jx-segmented' || sel === '.jx-segmented[data-target]') return [seg];
      return [];
    },
    addEventListener(type, cb) { (docListeners[type] ||= []).push(cb); },
  };
  const windowObj = {
    addEventListener(type, cb) { (winListeners[type] ||= []).push(cb); },
  };

  const context = {
    document,
    window: windowObj,
    Event: class Event { constructor(type) { this.type = type; } },
    CustomEvent: class CustomEvent { constructor(type, init) { this.type = type; this.detail = init && init.detail; } },
    requestAnimationFrame(cb) { cb(); return 1; },
  };

  vm.runInNewContext(fs.readFileSync('static/interactions.js', 'utf8'), context);

  // Initial sync positions thumb on demo
  assert.equal(thumb.style.width, '68px');
  assert.equal(thumb.style.transform, 'translate3d(3px, 0, 0)');
  assert.equal(optDemo.getAttribute('aria-checked'), 'true');
  assert.equal(seg.dataset.tone, undefined);

  // Click on live option moves thumb, sets danger tone, updates select, dispatches change
  docListeners.click[0]({ target: optLive });
  assert.equal(targetSelect.value, 'live');
  assert.equal(changeEvents, 1);
  assert.equal(thumb.style.width, '56px');
  assert.equal(thumb.style.transform, 'translate3d(71px, 0, 0)');
  assert.equal(seg.dataset.tone, 'danger');
  assert.equal(optLive.getAttribute('aria-checked'), 'true');

  // Rebinding on jx:content-refreshed does not add duplicate listeners
  const clickCountBefore = docListeners.click.length;
  winListeners['jx:content-refreshed'][0]();
  context.window.initSegmentedControls();
  assert.equal(docListeners.click.length, clickCountBefore);
  assert.equal(thumb.style.width, '56px');
  assert.equal(thumb.style.transform, 'translate3d(71px, 0, 0)');
});
