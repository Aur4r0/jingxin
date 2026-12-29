/* 策略文档库在线编辑器 */
let _docsCache = [];
let _activeSlug = '';
let _docFormDirty = false;

function _setDocDirty(dirty) {
  _docFormDirty = !!dirty;
  const form = document.getElementById('docForm');
  if (form) form.dataset.dirty = _docFormDirty ? 'true' : 'false';
}
window.hasUnsavedStrategyDoc = function() {
  return _docFormDirty;
};
document.addEventListener('input', function(e) {
  if (e.target && e.target.closest && e.target.closest('#docForm')) _setDocDirty(true);
});
document.addEventListener('change', function(e) {
  if (e.target && e.target.closest && e.target.closest('#docForm')) _setDocDirty(true);
});

async function loadDocList(selectSlug) {
  const listEl = document.getElementById('docList');
  const countEl = document.getElementById('docListCount');
  const errEl = document.getElementById('docGlobalError');
  errEl.textContent = '';
  try {
    const data = await api('GET', '/strategy-docs');
    _docsCache = data.docs || [];
    countEl.textContent = `${_docsCache.length} 份`;
    if (data.errors && data.errors.length) {
      errEl.textContent = '部分文档解析异常：' + data.errors.map(e => `${e.file}: ${e.error}`).join('；');
    }
    if (!_docsCache.length) {
      listEl.innerHTML = '<div class="jx-empty"><strong>暂无策略文档</strong><p>点击右上角「新建文档」开始编写。</p></div>';
      newDoc();
      return;
    }
    const target = selectSlug || _activeSlug || _docsCache[0].slug;
    renderDocList(target);
    const matched = _docsCache.find(d => d.slug === target) || _docsCache[0];
    fillEditor(matched);
  } catch (e) {
    errEl.textContent = '读取策略文档失败：' + e.message;
  }
}

function renderDocList(activeSlug) {
  const listEl = document.getElementById('docList');
  listEl.innerHTML = _docsCache.map(d => {
    const active = d.slug === activeSlug;
    return `
      <button type="button" class="text-start p-3 rounded-3 border ${active ? 'border-primary' : ''}"
              style="background:${active ? 'var(--surface-2)' : 'var(--surface)'};border-color:${active ? 'var(--accent)' : 'var(--border)'}!important;color:var(--text-0);"
              onclick="selectDoc('${escapeHtml(d.slug)}')">
        <div class="d-flex justify-content-between align-items-center gap-2 mb-1">
          <strong style="font-size:var(--fs-body);">${escapeHtml(d.name)}</strong>
          <span class="jx-status">${escapeHtml((d.exchange || 'okx').toUpperCase())}</span>
        </div>
        <div class="jx-muted" style="font-size:var(--fs-caption);">${escapeHtml(d.slug)}.md · ${escapeHtml(d.schedule.timeframe)} · ${escapeHtml(d.engine.mode === 'rules' ? '规则' : 'AI')}</div>
      </button>
    `;
  }).join('');
}

function selectDoc(slug) {
  const doc = _docsCache.find(d => d.slug === slug);
  if (!doc) return;
  renderDocList(slug);
  fillEditor(doc);
}

function fillEditor(d) {
  _activeSlug = d.slug;
  document.getElementById('docSaveError').textContent = '';
  document.getElementById('editorHeading').textContent = `编辑：${d.name}`;
  document.getElementById('docSlug').value = d.slug;
  document.getElementById('docSlug').readOnly = true;
  document.getElementById('docName').value = d.name || '';
  document.getElementById('docExchange').value = d.exchange || 'okx';
  document.getElementById('docDesc').value = d.description || '';
  document.getElementById('docMode').value = (d.engine && d.engine.mode) || 'ai';
  document.getElementById('docInterval').value = (d.schedule && d.schedule.interval_minutes) || 15;
  document.getElementById('docTimeframe').value = (d.schedule && d.schedule.timeframe) || '15m';
  document.getElementById('docVersion').value = d.version || 1;
  document.getElementById('docSymbols').value = (d.symbols || []).join(', ');
  document.getElementById('docPosUsdt').value = (d.risk && d.risk.position_usdt) ?? 100;
  document.getElementById('docLeverage').value = (d.risk && d.risk.leverage) ?? 3;
  document.getElementById('docMinConf').value = (d.risk && d.risk.min_confidence) ?? 0;
  document.getElementById('docMaxPos').value = (d.risk && d.risk.max_open_positions) ?? 0;
  document.getElementById('docCooldown').value = (d.risk && d.risk.cooldown_minutes) ?? 0;
  document.getElementById('docDailyLoss').value = (d.risk && d.risk.daily_loss_limit_pct) ?? 0;
  document.getElementById('docMinRr').value = (d.risk && d.risk.min_rr_ratio) ?? 0;
  document.getElementById('docScanEnabled').checked = !!(d.scan && d.scan.enabled);
  document.getElementById('docScanTopN').value = (d.scan && d.scan.top_n) ?? 5;
  document.getElementById('docScanMinChg').value = (d.scan && d.scan.min_change_pct) ?? 3;
  document.getElementById('docScanMinVol').value = (d.scan && d.scan.min_volume_usdt) ?? 500000;
  document.getElementById('docPrompt').value = d.prompt || '';
  document.getElementById('importDocBtn').disabled = false;
  document.getElementById('deleteDocBtn').disabled = false;
  _setDocDirty(false);
}

function newDoc() {
  _activeSlug = '';
  renderDocList('');
  document.getElementById('docSaveError').textContent = '';
  document.getElementById('editorHeading').textContent = '新建策略文档';
  document.getElementById('docSlug').value = '';
  document.getElementById('docSlug').readOnly = false;
  document.getElementById('docName').value = '';
  document.getElementById('docExchange').value = 'okx';
  document.getElementById('docDesc').value = '';
  document.getElementById('docMode').value = 'ai';
  document.getElementById('docInterval').value = 15;
  document.getElementById('docTimeframe').value = '15m';
  document.getElementById('docVersion').value = 1;
  document.getElementById('docSymbols').value = 'BTC-USDT-SWAP';
  document.getElementById('docPosUsdt').value = 100;
  document.getElementById('docLeverage').value = 3;
  document.getElementById('docMinConf').value = 60;
  document.getElementById('docMaxPos').value = 2;
  document.getElementById('docCooldown').value = 15;
  document.getElementById('docDailyLoss').value = 5;
  document.getElementById('docMinRr').value = 1.2;
  document.getElementById('docScanEnabled').checked = false;
  document.getElementById('docPrompt').value = '';
  document.getElementById('importDocBtn').disabled = true;
  document.getElementById('deleteDocBtn').disabled = true;
  _setDocDirty(false);
}

async function saveCurrentDoc() {
  const slug = document.getElementById('docSlug').value.trim().toLowerCase();
  const errEl = document.getElementById('docSaveError');
  const btn = document.getElementById('saveDocBtn');
  errEl.textContent = '';
  if (!slug) {
    errEl.textContent = '请填写文档标识 (slug)';
    return;
  }
  const symbols = document.getElementById('docSymbols').value
    .split(/[,，\s]+/)
    .map(s => s.trim().toUpperCase())
    .filter(Boolean);

  const payload = {
    name: document.getElementById('docName').value.trim(),
    description: document.getElementById('docDesc').value.trim(),
    version: parseInt(document.getElementById('docVersion').value, 10) || 1,
    exchange: document.getElementById('docExchange').value || 'okx',
    symbols,
    interval_minutes: parseInt(document.getElementById('docInterval').value, 10) || 15,
    timeframe: document.getElementById('docTimeframe').value || '15m',
    mode: document.getElementById('docMode').value || 'ai',
    scan_enabled: document.getElementById('docScanEnabled').checked,
    scan_top_n: parseInt(document.getElementById('docScanTopN').value, 10) || 5,
    scan_min_change_pct: parseFloat(document.getElementById('docScanMinChg').value) || 3.0,
    scan_min_volume_usdt: parseFloat(document.getElementById('docScanMinVol').value) || 500000.0,
    scan_exclude: [],
    position_usdt: parseFloat(document.getElementById('docPosUsdt').value) || 100.0,
    leverage: parseInt(document.getElementById('docLeverage').value, 10) || 3,
    min_confidence: parseInt(document.getElementById('docMinConf').value, 10) || 0,
    max_open_positions: parseInt(document.getElementById('docMaxPos').value, 10) || 0,
    cooldown_minutes: parseInt(document.getElementById('docCooldown').value, 10) || 0,
    daily_loss_limit_pct: parseFloat(document.getElementById('docDailyLoss').value) || 0.0,
    min_rr_ratio: parseFloat(document.getElementById('docMinRr').value) || 0.0,
    prompt: document.getElementById('docPrompt').value,
  };

  setLoading(btn, true);
  try {
    const saved = await api('PUT', `/strategy-docs/${encodeURIComponent(slug)}`, payload);
    showToast(`已保存文档「${saved.name}」`);
    await loadDocList(saved.slug);
  } catch (e) {
    errEl.textContent = '保存失败：' + e.message;
  } finally {
    setLoading(btn, false);
  }
}

async function importCurrentDoc() {
  if (!_activeSlug) return;
  const btn = document.getElementById('importDocBtn');
  setLoading(btn, true);
  try {
    const created = await api('POST', `/strategy-docs/${encodeURIComponent(_activeSlug)}/import`);
    showToast(`已导入策略「${created.name}」（默认已暂停，可前往交易策略启用）`);
  } catch (e) {
    showToast('导入失败：' + e.message, 'error');
  } finally {
    setLoading(btn, false);
  }
}

async function deleteCurrentDoc() {
  if (!_activeSlug) return;
  if (!await confirmAction({
    title: '删除策略文档',
    detail: `确认删除 strategies/${_activeSlug}.md？不会影响已导入数据库中的策略。`,
    confirmText: '确认删除',
  })) return;
  const btn = document.getElementById('deleteDocBtn');
  setLoading(btn, true);
  try {
    await api('DELETE', `/strategy-docs/${encodeURIComponent(_activeSlug)}`);
    showToast('文档已删除');
    _activeSlug = '';
    await loadDocList();
  } catch (e) {
    showToast('删除失败：' + e.message, 'error');
  } finally {
    setLoading(btn, false);
  }
}

async function toggleRawPreview() {
  const wrap = document.getElementById('rawPreviewWrap');
  const pre = document.getElementById('rawPreviewPre');
  if (!_activeSlug) return;
  if (wrap.style.display !== 'none') {
    wrap.style.display = 'none';
    return;
  }
  try {
    const data = await api('GET', `/strategy-docs/${encodeURIComponent(_activeSlug)}/raw`);
    pre.textContent = data.raw || '';
    wrap.style.display = '';
  } catch (e) {
    showToast('读取原文失败：' + e.message, 'error');
  }
}

async function checkGithubDocs() {
  const btn = document.getElementById('ghCheckBtn');
  const fb = document.getElementById('ghFeedback');
  setLoading(btn, true);
  fb.textContent = '';
  try {
    const res = await api('POST', '/strategy-docs/github/check', {
      repo: document.getElementById('ghRepo').value.trim(),
      branch: document.getElementById('ghBranch').value.trim() || 'main',
    });
    const names = (res.new_files || []).map(f => f.name).join(', ');
    fb.textContent = res.new_count > 0
      ? `远端共 ${res.remote_count} 份文档，发现 ${res.new_count} 份本地未有的新文档：${names}`
      : `远端共 ${res.remote_count} 份文档，本地已全部包含，无新增。`;
  } catch (e) {
    fb.textContent = '检查失败：' + e.message;
  } finally {
    setLoading(btn, false);
  }
}

async function applyGithubDocs() {
  const btn = document.getElementById('ghApplyBtn');
  const fb = document.getElementById('ghFeedback');
  setLoading(btn, true);
  try {
    const res = await api('POST', '/strategy-docs/github/apply', {
      repo: document.getElementById('ghRepo').value.trim(),
      branch: document.getElementById('ghBranch').value.trim() || 'main',
    });
    fb.textContent = res.message + (res.errors && res.errors.length ? `（${res.errors.length} 份校验未通过已跳过）` : '');
    showToast(res.message);
    await loadDocList();
  } catch (e) {
    fb.textContent = '同步失败：' + e.message;
    showToast('同步失败：' + e.message, 'error');
  } finally {
    setLoading(btn, false);
  }
}

loadDocList();
