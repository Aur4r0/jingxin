/* 危险操作集中确认，仅用户确认后调用原接口。 */
let confirmationBusy = false;

function formatConfirmScope(scope) {
  if (!scope || typeof scope !== 'object') return null;
  const ex = String(scope.exchange || '').trim().toLowerCase();
  const env = String(scope.environment || '').trim().toLowerCase();
  if (scope.label && String(scope.label).trim()) {
    const isLive = env === 'live' || env === 'all' || !env;
    return { text: `目标执行作用域：${String(scope.label).trim()}`, isLive };
  }
  if (!ex || ex === 'all' || !env || env === 'all') {
    if (ex && ex !== 'all') {
      return {
        text: `目标执行作用域：${ex.toUpperCase()} 全部环境（若含实盘将涉及真实资金）`,
        isLive: true,
      };
    }
    if (env === 'live') {
      return {
        text: '目标执行作用域：全部交易所 实盘 · 涉及真实资金',
        isLive: true,
      };
    }
    if (env === 'demo' || env === 'sim') {
      return {
        text: '目标执行作用域：全部交易所 模拟盘',
        isLive: false,
      };
    }
    return {
      text: '目标执行作用域：当前筛选的全部交易所 / 环境（若含实盘将涉及真实资金）',
      isLive: true,
    };
  }
  const isLive = env === 'live';
  return {
    text: isLive
      ? `目标执行作用域：${ex.toUpperCase()} 实盘 · 涉及真实资金`
      : `目标执行作用域：${ex.toUpperCase()} 模拟盘`,
    isLive,
  };
}

async function confirmAction({title, detail, confirmText = '确认', danger = false, scope = null}) {
  if (confirmationBusy) return false;
  confirmationBusy = true;
  const dialog = document.createElement('dialog');
  dialog.className = 'pp-confirm';
  const heading = document.createElement('h2'); heading.textContent = title; heading.id = 'confirmationTitle';
  const environment = document.createElement('p'); environment.className = 'pp-confirm-environment'; environment.textContent = '正在核对交易环境…';
  const description = document.createElement('p'); description.textContent = detail; description.id = 'confirmationDetail';
  dialog.setAttribute('aria-labelledby', heading.id); dialog.setAttribute('aria-describedby', description.id);
  const actions = document.createElement('div'); actions.className = 'pp-confirm-actions';
  const cancel = document.createElement('button'); cancel.type = 'button'; cancel.className = 'btn btn-outline-secondary'; cancel.textContent = '取消';
  const accept = document.createElement('button'); accept.type = 'button'; accept.className = `btn ${danger ? 'btn-danger' : 'btn-primary'}`; accept.textContent = confirmText; accept.disabled = true;
  actions.append(cancel, accept); dialog.append(heading, environment, description, actions); document.body.append(dialog);
  let accepted = false;
  const result = new Promise(resolve => {
    cancel.onclick = () => dialog.close();
    accept.onclick = () => { accepted = true; dialog.close(); };
    dialog.addEventListener('close', () => {dialog.remove(); confirmationBusy = false; resolve(accepted);}, {once:true});
  });
  dialog.showModal(); cancel.focus();
  const formattedScope = formatConfirmScope(scope);
  if (formattedScope) {
    environment.textContent = formattedScope.text;
    environment.classList.toggle('is-live', formattedScope.isLive);
    accept.disabled = false;
    return result;
  }
  try {
    const config = await api('GET', '/system/config');
    if (!dialog.open) return result;
    const isLive = !config.okx_simulated;
    environment.textContent = isLive ? '当前已保存环境：OKX 实盘 · 涉及真实资金' : '当前已保存环境：OKX 模拟盘';
    environment.classList.toggle('is-live', isLive);
    accept.disabled = false;
  } catch (_) {
    environment.textContent = '无法核对当前交易环境，操作已禁用。请取消并刷新后重试。';
  }
  return result;
}
if (typeof window !== 'undefined') {
  window.confirmAction = confirmAction;
  window.formatConfirmScope = formatConfirmScope;
}

/* 通用 Apple 弹簧分段控件（幂等重绑、零游离监听） */
let _jxSegmentedGlobalBound = false;
let _jxSegmentedResizeRaf = 0;

function _findSegmentedTarget(seg) {
  if (!seg || !seg.dataset || !seg.dataset.target || typeof document === 'undefined' || typeof document.getElementById !== 'function') {
    return null;
  }
  const id = String(seg.dataset.target).replace(/^#/, '').trim();
  return id ? document.getElementById(id) : null;
}

function _positionSegmentedThumb(seg, activeOpt, animate) {
  if (!seg || !activeOpt) return;
  let thumb = seg.querySelector ? seg.querySelector('.jx-segmented-thumb') : null;
  if (!thumb && typeof document !== 'undefined' && typeof document.createElement === 'function') {
    thumb = document.createElement('div');
    thumb.className = 'jx-segmented-thumb';
    thumb.setAttribute('aria-hidden', 'true');
    if (typeof seg.prepend === 'function') seg.prepend(thumb);
    else seg.insertBefore(thumb, seg.firstChild || null);
  }
  if (!thumb) return;
  const width = activeOpt.offsetWidth || 0;
  const left = activeOpt.offsetLeft || 0;
  if (width <= 0) return;
  if (!animate) {
    seg.classList.add('is-no-anim');
    thumb.style.width = `${width}px`;
    thumb.style.transform = `translate3d(${left}px, 0, 0)`;
    seg.classList.add('is-ready');
    if (typeof requestAnimationFrame === 'function') {
      requestAnimationFrame(() => seg.classList.remove('is-no-anim'));
    } else {
      seg.classList.remove('is-no-anim');
    }
  } else {
    seg.classList.remove('is-no-anim');
    thumb.style.width = `${width}px`;
    thumb.style.transform = `translate3d(${left}px, 0, 0)`;
    seg.classList.add('is-ready');
  }
}

function syncSegmentedControl(seg, opts) {
  if (!seg || typeof seg.querySelectorAll !== 'function') return;
  const animate = !!(opts && opts.animate);
  const options = Array.from(seg.querySelectorAll('.jx-segmented-opt'));
  if (!options.length) return;
  const target = _findSegmentedTarget(seg);
  let activeOpt = null;
  if (target && target.value !== undefined && target.value !== null) {
    const val = String(target.value);
    activeOpt = options.find(o => o.dataset && String(o.dataset.value) === val) || null;
  }
  if (!activeOpt) {
    activeOpt = options.find(o => o.getAttribute('aria-checked') === 'true' || o.classList.contains('is-active')) || options[0];
  }
  options.forEach(o => {
    const isActive = o === activeOpt;
    o.setAttribute('aria-checked', String(isActive));
    o.classList.toggle('is-active', isActive);
    o.tabIndex = isActive ? 0 : -1;
  });
  if (activeOpt.dataset && activeOpt.dataset.tone) {
    seg.dataset.tone = activeOpt.dataset.tone;
  } else if (seg.dataset) {
    delete seg.dataset.tone;
  }
  _positionSegmentedThumb(seg, activeOpt, animate);
}

function _selectSegmentedOption(seg, opt, animate) {
  if (!seg || !opt || opt.disabled) return;
  const options = Array.from(seg.querySelectorAll('.jx-segmented-opt'));
  const val = opt.dataset ? opt.dataset.value : '';
  options.forEach(o => {
    const isActive = o === opt;
    o.setAttribute('aria-checked', String(isActive));
    o.classList.toggle('is-active', isActive);
    o.tabIndex = isActive ? 0 : -1;
  });
  if (opt.dataset && opt.dataset.tone) {
    seg.dataset.tone = opt.dataset.tone;
  } else if (seg.dataset) {
    delete seg.dataset.tone;
  }
  _positionSegmentedThumb(seg, opt, animate);
  const target = _findSegmentedTarget(seg);
  if (target && String(target.value) !== String(val)) {
    target.value = val;
    if (typeof Event === 'function' && typeof target.dispatchEvent === 'function') {
      target.dispatchEvent(new Event('change', { bubbles: true }));
    }
  }
  if (typeof CustomEvent === 'function' && typeof seg.dispatchEvent === 'function') {
    seg.dispatchEvent(new CustomEvent('jx:segmented-change', { bubbles: true, detail: { value: val, option: opt } }));
  }
}

function initSegmentedControls(root) {
  if (typeof document === 'undefined' || typeof document.querySelectorAll !== 'function') return;
  const scope = root && typeof root.querySelectorAll === 'function' ? root : document;
  scope.querySelectorAll('.jx-segmented').forEach(seg => syncSegmentedControl(seg, { animate: false }));
}

function _bindSegmentedGlobals() {
  if (_jxSegmentedGlobalBound) return;
  if (typeof document === 'undefined' || typeof document.addEventListener !== 'function') return;
  _jxSegmentedGlobalBound = true;

  document.addEventListener('click', (event) => {
    const target = event.target;
    const opt = target && typeof target.closest === 'function' ? target.closest('.jx-segmented-opt') : null;
    if (!opt) return;
    const seg = opt.closest('.jx-segmented');
    if (!seg) return;
    _selectSegmentedOption(seg, opt, true);
  });

  document.addEventListener('keydown', (event) => {
    const target = event.target;
    const opt = target && typeof target.closest === 'function' ? target.closest('.jx-segmented-opt') : null;
    if (!opt) return;
    const seg = opt.closest('.jx-segmented');
    if (!seg) return;
    const options = Array.from(seg.querySelectorAll('.jx-segmented-opt')).filter(o => !o.disabled);
    const idx = options.indexOf(opt);
    if (idx < 0) return;
    let nextIdx = -1;
    if (event.key === 'ArrowRight' || event.key === 'ArrowDown') nextIdx = (idx + 1) % options.length;
    else if (event.key === 'ArrowLeft' || event.key === 'ArrowUp') nextIdx = (idx - 1 + options.length) % options.length;
    else if (event.key === 'Home') nextIdx = 0;
    else if (event.key === 'End') nextIdx = options.length - 1;
    if (nextIdx >= 0 && nextIdx !== idx) {
      event.preventDefault();
      options[nextIdx].focus();
      _selectSegmentedOption(seg, options[nextIdx], true);
    }
  });

  document.addEventListener('change', (event) => {
    const target = event.target;
    if (!target || !target.id || typeof document.querySelectorAll !== 'function') return;
    const id = target.id;
    document.querySelectorAll('.jx-segmented[data-target]').forEach(seg => {
      const ref = String(seg.dataset.target || '').replace(/^#/, '').trim();
      if (ref === id) syncSegmentedControl(seg, { animate: true });
    });
  });

  if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
    window.addEventListener('resize', () => {
      if (_jxSegmentedResizeRaf) return;
      const run = () => {
        _jxSegmentedResizeRaf = 0;
        initSegmentedControls();
      };
      if (typeof requestAnimationFrame === 'function') {
        _jxSegmentedResizeRaf = requestAnimationFrame(run);
      } else {
        run();
      }
    });
    window.addEventListener('jx:content-refreshed', () => {
      initSegmentedControls();
    });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => initSegmentedControls(), { once: true });
  } else {
    initSegmentedControls();
  }
}

if (typeof window !== 'undefined') {
  window.initSegmentedControls = initSegmentedControls;
  window.syncSegmentedControl = syncSegmentedControl;
}
_bindSegmentedGlobals();

/* 双平台自适应键位系统与全局 ⌘S / Ctrl+S 上下文保存路由 */
let _jxShortcutGlobalsBound = false;

function jxIsApplePlatform(nav) {
  const n = nav || (typeof navigator !== 'undefined' ? navigator : null);
  if (!n) return false;
  const uadPlatform = n.userAgentData && typeof n.userAgentData.platform === 'string'
    ? n.userAgentData.platform
    : '';
  const platform = uadPlatform || (typeof n.platform === 'string' ? n.platform : '');
  const ua = typeof n.userAgent === 'string' ? n.userAgent : '';
  return /mac|iphone|ipad|ipod/i.test(platform) || /macintosh|iphone|ipad|ipod/i.test(ua);
}

function jxFormatShortcut(key, opts) {
  const k = String(key || '').trim().toUpperCase();
  if (!k) return '';
  const isApple = (opts && typeof opts.isApple === 'boolean')
    ? opts.isApple
    : jxIsApplePlatform(opts && opts.navigator);
  return isApple ? `⌘${k}` : `Ctrl+${k}`;
}

function syncShortcutKeycaps(root, opts) {
  if (typeof document === 'undefined' || typeof document.querySelectorAll !== 'function') return;
  const scope = root && typeof root.querySelectorAll === 'function' ? root : document;
  const isApple = (opts && typeof opts.isApple === 'boolean')
    ? opts.isApple
    : jxIsApplePlatform(opts && opts.navigator);
  scope.querySelectorAll('[data-jx-shortcut]').forEach(el => {
    const key = (el.dataset && el.dataset.jxShortcut)
      || (typeof el.getAttribute === 'function' ? el.getAttribute('data-jx-shortcut') : '');
    if (!key) return;
    el.textContent = jxFormatShortcut(key, { isApple });
  });
  scope.querySelectorAll('[data-jx-shortcut-title]').forEach(el => {
    const tpl = (el.dataset && el.dataset.jxShortcutTitle)
      || (typeof el.getAttribute === 'function' ? el.getAttribute('data-jx-shortcut-title') : '');
    if (!tpl) return;
    const key = (el.dataset && el.dataset.jxShortcutKey)
      || (typeof el.getAttribute === 'function' ? el.getAttribute('data-jx-shortcut-key') : '')
      || 'S';
    el.title = tpl.replace(/\{shortcut\}/g, jxFormatShortcut(key, { isApple }));
  });
}

function _pulseShortcutButton(btn) {
  if (!btn || !btn.classList || typeof btn.classList.add !== 'function') return;
  btn.classList.add('is-shortcut-active');
  setTimeout(() => {
    if (btn && btn.classList && typeof btn.classList.remove === 'function') {
      btn.classList.remove('is-shortcut-active');
    }
  }, 180);
}

function _submitFormSafely(form, btn) {
  if (!form) return false;
  if (btn && btn.disabled) return false;
  if (btn) _pulseShortcutButton(btn);
  if (typeof form.requestSubmit === 'function') {
    const isInternalSubmit = !!(btn && btn.type === 'submit' && typeof form.contains === 'function' && form.contains(btn));
    form.requestSubmit(isInternalSubmit ? btn : undefined);
    return true;
  }
  if (btn && typeof btn.click === 'function') {
    btn.click();
    return true;
  }
  return false;
}

function _isFormVisibleInDetails(form) {
  if (!form) return false;
  if (form.hidden) return false;
  if (typeof form.closest === 'function') {
    const panel = form.closest('[data-settings-panel]');
    if (panel && (panel.hidden || (panel.classList && panel.classList.contains('d-none')))) {
      return false;
    }
    const details = form.closest('details');
    if (details && 'open' in details && !details.open) return false;
  }
  return true;
}

function isSaveShortcutEvent(e) {
  if (!e) return false;
  if (e.isComposing || e.keyCode === 229) return false;
  if (!(e.metaKey || e.ctrlKey) || e.altKey || e.shiftKey) return false;
  const key = typeof e.key === 'string' ? e.key.toLowerCase() : '';
  return key === 's' || e.code === 'KeyS';
}

function jxHandleSaveShortcut(e) {
  if (!isSaveShortcutEvent(e)) return false;
  if (typeof document === 'undefined') return false;

  // 1. 命令面板或原生确认弹窗打开时，仅阻止浏览器保存网页，不误触底层表单
  const cmdkOpen = typeof document.querySelector === 'function'
    && document.querySelector('#jxCommandPalette[open]');
  if (cmdkOpen) {
    if (typeof e.preventDefault === 'function') e.preventDefault();
    return true;
  }
  const anyDialogOpen = typeof document.querySelector === 'function'
    && document.querySelector('dialog[open]');
  if (anyDialogOpen) {
    if (typeof e.preventDefault === 'function') e.preventDefault();
    return true;
  }

  // 2. /prompt-templates：编辑弹窗打开时触发保存；未打开时仅阻止浏览器存网页
  const editorModal = typeof document.getElementById === 'function'
    ? document.getElementById('editorModal')
    : null;
  if (editorModal) {
    if (typeof e.preventDefault === 'function') e.preventDefault();
    const isShown = !!(editorModal.classList && editorModal.classList.contains('show'));
    if (isShown) {
      const btn = (typeof editorModal.querySelector === 'function' && editorModal.querySelector('#saveBtn'))
        || (typeof document.getElementById === 'function' ? document.getElementById('saveBtn') : null);
      if (btn && btn.disabled) return true;
      if (btn) _pulseShortcutButton(btn);
      if (typeof window !== 'undefined' && typeof window.saveTemplate === 'function') {
        window.saveTemplate();
      } else if (btn && typeof btn.click === 'function') {
        btn.click();
      }
    }
    return true;
  }

  // 3. /strategies/new 与 /strategies/{id}/edit：实时查找 #strategyForm，保留原生校验与实盘二次确认
  const strategyForm = typeof document.getElementById === 'function'
    ? document.getElementById('strategyForm')
    : null;
  if (strategyForm) {
    if (typeof e.preventDefault === 'function') e.preventDefault();
    const btn = (typeof strategyForm.querySelector === 'function' && strategyForm.querySelector('#saveBtn'))
      || (typeof document.getElementById === 'function' ? document.getElementById('saveBtn') : null);
    _submitFormSafely(strategyForm, btn);
    return true;
  }

  // 4. /strategy-docs：实时查找 #docForm 与 #saveDocBtn，走与点击主保存按钮完全一致的流程
  const docForm = typeof document.getElementById === 'function'
    ? document.getElementById('docForm')
    : null;
  if (docForm) {
    if (typeof e.preventDefault === 'function') e.preventDefault();
    const btn = typeof document.getElementById === 'function'
      ? document.getElementById('saveDocBtn')
      : null;
    if (btn && btn.disabled) return true;
    if (btn && typeof btn.click === 'function') {
      _pulseShortcutButton(btn);
      btn.click();
    } else {
      _submitFormSafely(docForm, btn);
    }
    return true;
  }

  // 5. /settings：焦点所在分区 > 脏且可见分区 > 首个可见分区，保留切换实盘二次确认
  const sectionForms = typeof document.querySelectorAll === 'function'
    ? Array.from(document.querySelectorAll('form[data-section]'))
    : [];
  if (sectionForms.length > 0) {
    if (typeof e.preventDefault === 'function') e.preventDefault();
    const active = document.activeElement;
    let targetForm = active && typeof active.closest === 'function'
      ? active.closest('form[data-section]')
      : null;
    if (targetForm && !_isFormVisibleInDetails(targetForm)) {
      targetForm = null;
    }
    if (!targetForm) {
      targetForm = sectionForms.find(f => f.dataset && f.dataset.dirty === 'true' && _isFormVisibleInDetails(f)) || null;
    }
    if (!targetForm) {
      targetForm = sectionForms.find(f => _isFormVisibleInDetails(f)) || sectionForms[0];
    }
    const btn = targetForm && typeof targetForm.querySelector === 'function'
      ? targetForm.querySelector('[type="submit"]')
      : null;
    _submitFormSafely(targetForm, btn);
    return true;
  }

  return false;
}

function _bindShortcutGlobals() {
  if (_jxShortcutGlobalsBound) return;
  if (typeof document === 'undefined' || typeof document.addEventListener !== 'function') return;
  _jxShortcutGlobalsBound = true;

  document.addEventListener('keydown', jxHandleSaveShortcut);

  if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
    window.addEventListener('jx:content-refreshed', () => {
      syncShortcutKeycaps();
    });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => syncShortcutKeycaps(), { once: true });
  } else {
    syncShortcutKeycaps();
  }
}

if (typeof window !== 'undefined') {
  window.jxIsApplePlatform = jxIsApplePlatform;
  window.jxFormatShortcut = jxFormatShortcut;
  window.syncShortcutKeycaps = syncShortcutKeycaps;
  window.jxHandleSaveShortcut = jxHandleSaveShortcut;
}
_bindShortcutGlobals();
