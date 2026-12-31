/**
 * Shared JS utilities for all pages
 */

// ─── API helper ────────────────────────────────────
async function api(method, path, body, extraOpts) {
  const opts = {
    method,
    headers: { 'Content-Type': 'application/json' },
    ...(extraOpts || {}),
  };
  if (body !== undefined) opts.body = JSON.stringify(body);
  const resp = await fetch('/api' + path, opts);
  if (resp.status === 401) {
    const next = encodeURIComponent(window.location.pathname + window.location.search);
    window.location.href = '/login?next=' + next;
    throw new Error('未登录或登录已失效');
  }
  if (!resp.ok) {
    let detail = '';
    try { const j = await resp.json(); detail = j.detail || JSON.stringify(j); } catch { detail = resp.statusText; }
    throw new Error(detail);
  }
  if (resp.status === 204) return null;
  return resp.json();
}

// ─── Toast notifications ───────────────────────────
function showToast(message, type = 'success') {
  let container = document.getElementById('toast-container');
  if (!container) {
    container = document.createElement('div');
    container.id = 'toast-container';
    container.className = 'toast-container position-fixed top-0 end-0 p-3';
    document.body.appendChild(container);
  }
  const bgClass = type === 'error' ? 'text-bg-danger' : type === 'warning' ? 'text-bg-warning' : 'text-bg-success';
  const html = `<div class="toast align-items-center ${bgClass} border-0" role="alert">
    <div class="d-flex"><div class="toast-body">${escapeHtml(message)}</div>
    <button type="button" class="btn-close btn-close-white me-2 m-auto" data-bs-dismiss="toast"></button></div></div>`;
  container.insertAdjacentHTML('beforeend', html);
  const el = container.lastElementChild;
  if (typeof bootstrap !== 'undefined' && bootstrap.Toast) {
    const toast = new bootstrap.Toast(el, { delay: 4000 });
    toast.show();
    el.addEventListener('hidden.bs.toast', () => el.remove());
  } else {
    el.classList.add('show');
    setTimeout(() => el.remove(), 4000);
  }
}

function escapeHtml(str) {
  return String(str ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

// ─── Format helpers ────────────────────────────────
function fmtTime(ts) {
  if (!ts) return '-';
  return new Date(ts).toLocaleString('zh-CN');
}

function actionBadgeClass(action) {
  const map = { long: 'badge-action-long', short: 'badge-action-short', close_long: 'badge-action-close_long', close_short: 'badge-action-close_short', hold: 'badge-action-hold' };
  return 'badge ' + (map[action] || 'bg-light text-dark');
}

function actionLabel(action) {
  const map = { long: '做多', short: '做空', close_long: '平多', close_short: '平空', hold: '持有' };
  return map[action] || action || '-';
}

function pnlClass(val) {
  if (val > 0) return 'text-success';
  if (val < 0) return 'text-danger';
  return '';
}

function pnlText(val) {
  if (val == null) return '-';
  return (val >= 0 ? '+' : '') + val.toFixed(4);
}

function fmtMoney(val, digits = 2, signed = false) {
  if (val === null || val === undefined || val === '' || typeof val === 'boolean') return '—';
  const n = Number(val);
  if (!Number.isFinite(n)) return '—';
  const d = Number.isInteger(digits) && digits >= 0 ? digits : 2;
  const normalized = Math.abs(n) < Math.pow(10, -(d + 1)) ? 0 : n;
  const absStr = Math.abs(normalized).toLocaleString('en-US', {
    minimumFractionDigits: d,
    maximumFractionDigits: d,
  });
  if (normalized < 0) return `-${absStr}`;
  if (signed && normalized > 0) return `+${absStr}`;
  return absStr;
}

function fmtPct(val, digits = 2, signed = false) {
  const formatted = fmtMoney(val, digits, signed);
  return formatted === '—' ? '—' : `${formatted}%`;
}

if (typeof window !== 'undefined') {
  window.fmtMoney = fmtMoney;
  window.fmtPct = fmtPct;
}

// ─── Loading overlay ───────────────────────────────
function setLoading(el, loading) {
  if (!el) return;
  if (loading) {
    if (el.dataset.jxLoading === '1') return;
    const origWidth = el.offsetWidth || 0;
    if (origWidth > 0) {
      el.dataset.jxOrigMinWidth = el.style.minWidth || '';
      el.style.minWidth = `${origWidth}px`;
    }
    el.dataset.origText = el.innerHTML;
    el.dataset.jxLoading = '1';
    el.classList.add('jx-btn-loading');
    el.disabled = true;
    el.setAttribute('aria-busy', 'true');
    el.innerHTML = `<span class="jx-btn-label" style="opacity:0">${el.dataset.origText}</span><span class="jx-btn-spinner" aria-hidden="true"><span class="spinner-border spinner-border-sm" role="status"></span></span>`;
  } else {
    if (el.dataset.jxLoading === '1') {
      el.innerHTML = el.dataset.origText ?? '';
      if ('jxOrigMinWidth' in el.dataset) {
        el.style.minWidth = el.dataset.jxOrigMinWidth;
        delete el.dataset.jxOrigMinWidth;
      }
      delete el.dataset.origText;
      delete el.dataset.jxLoading;
    }
    el.classList.remove('jx-btn-loading');
    el.disabled = false;
    el.removeAttribute('aria-busy');
  }
}
