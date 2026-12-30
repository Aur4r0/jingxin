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
