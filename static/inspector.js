/* 通用 macOS Inspector 右侧详情抽屉（支持 /logs 与 /positions，零 XSS DOM 构造、双平台键盘流、零游离引用）。 */
(function () {
  let _bound = false;
  let _isOpen = false;
  let _activeRow = null;
  let _triggerRow = null;

  function _getRows() {
    if (typeof document === 'undefined' || typeof document.querySelectorAll !== 'function') return [];
    return Array.from(document.querySelectorAll('[data-inspector-row]'));
  }

  function _isEditableTarget(target) {
    if (!target) return false;
    const tag = String(target.tagName || '').toUpperCase();
    if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return true;
    if (target.isContentEditable) return true;
    if (typeof target.closest === 'function' && target.closest('input, textarea, select, [contenteditable="true"]')) {
      return true;
    }
    return false;
  }

  function _hasBlockingModal() {
    if (typeof document === 'undefined' || typeof document.querySelector !== 'function') return false;
    return !!document.querySelector('dialog[open], .modal.show');
  }

  function _el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function _ensureDrawer() {
    if (typeof document === 'undefined' || typeof document.getElementById !== 'function') return null;
    let panel = document.getElementById('jxInspector');
    let backdrop = document.getElementById('jxInspectorBackdrop');
    if (panel && backdrop) return { panel, backdrop };
    if (typeof document.createElement !== 'function' || !document.body) return null;

    if (!backdrop) {
      backdrop = _el('div', 'jx-inspector-backdrop');
      backdrop.id = 'jxInspectorBackdrop';
      backdrop.hidden = true;
      backdrop.setAttribute('aria-hidden', 'true');
      document.body.appendChild(backdrop);
    }
    if (!panel) {
      panel = _el('aside', 'jx-inspector');
      panel.id = 'jxInspector';
      panel.setAttribute('role', 'dialog');
      panel.setAttribute('aria-modal', 'false');
      panel.setAttribute('aria-labelledby', 'jxInspectorTitle');
      panel.setAttribute('aria-hidden', 'true');
      panel.tabIndex = -1;

      const head = _el('div', 'jx-inspector-head');
      const headTitle = _el('div', 'jx-inspector-head-title');
      const eyebrow = _el('span', 'jx-inspector-eyebrow');
      eyebrow.id = 'jxInspectorEyebrow';
      const title = _el('h2', 'jx-inspector-title');
      title.id = 'jxInspectorTitle';
      const subtitle = _el('span', 'jx-inspector-subtitle');
      subtitle.id = 'jxInspectorSubtitle';
      headTitle.appendChild(eyebrow);
      headTitle.appendChild(title);
      headTitle.appendChild(subtitle);

      const headActions = _el('div', 'jx-inspector-head-actions');
      const prevBtn = _el('button', 'btn btn-sm btn-outline-secondary jx-inspector-icon-btn');
      prevBtn.type = 'button';
      prevBtn.dataset.inspectorNav = 'prev';
      prevBtn.setAttribute('aria-label', '上一条');
      prevBtn.title = '上一条 (↑)';
      const prevIcon = _el('i', 'bi bi-chevron-up');
      prevIcon.setAttribute('aria-hidden', 'true');
      prevBtn.appendChild(prevIcon);

      const nextBtn = _el('button', 'btn btn-sm btn-outline-secondary jx-inspector-icon-btn');
      nextBtn.type = 'button';
      nextBtn.dataset.inspectorNav = 'next';
      nextBtn.setAttribute('aria-label', '下一条');
      nextBtn.title = '下一条 (↓)';
      const nextIcon = _el('i', 'bi bi-chevron-down');
      nextIcon.setAttribute('aria-hidden', 'true');
      nextBtn.appendChild(nextIcon);

      const closeBtn = _el('button', 'btn btn-sm btn-outline-secondary jx-inspector-icon-btn');
      closeBtn.type = 'button';
      closeBtn.dataset.inspectorClose = '1';
      closeBtn.setAttribute('aria-label', '关闭详情');
      closeBtn.title = '关闭 (Esc)';
      const closeIcon = _el('i', 'bi bi-x-lg');
      closeIcon.setAttribute('aria-hidden', 'true');
      closeBtn.appendChild(closeIcon);

      headActions.appendChild(prevBtn);
      headActions.appendChild(nextBtn);
      headActions.appendChild(closeBtn);

      head.appendChild(headTitle);
      head.appendChild(headActions);

      const body = _el('div', 'jx-inspector-body');
      body.id = 'jxInspectorBody';

      const foot = _el('div', 'jx-inspector-foot');
      const hints = _el('div', 'jx-inspector-hints');
      const hintNav = _el('span');
      hintNav.appendChild(_el('kbd', 'jx-kbd', '↑↓'));
      hintNav.appendChild(document.createTextNode(' 切换'));
      const hintEsc = _el('span');
      hintEsc.appendChild(_el('kbd', 'jx-kbd', 'Esc'));
      hintEsc.appendChild(document.createTextNode(' 关闭'));
      hints.appendChild(hintNav);
      hints.appendChild(hintEsc);

      const footActions = _el('div', 'jx-inspector-foot-actions');
      footActions.id = 'jxInspectorFootActions';

      foot.appendChild(hints);
      foot.appendChild(footActions);

      panel.appendChild(head);
      panel.appendChild(body);
      panel.appendChild(foot);
      document.body.appendChild(panel);
    }
    return { panel, backdrop };
  }

  function _readFieldsFromRow(row) {
    if (!row) return {};
    if (row._inspectorData && typeof row._inspectorData === 'object') {
      return row._inspectorData;
    }
    const fields = {};
    const tpl = typeof row.querySelector === 'function'
      ? row.querySelector('template.jx-inspector-source')
      : null;
    const root = tpl && tpl.content ? tpl.content : tpl;
    if (root && typeof root.querySelectorAll === 'function') {
      root.querySelectorAll('[data-field]').forEach((node) => {
        const key = (node.dataset && node.dataset.field)
          || (typeof node.getAttribute === 'function' ? node.getAttribute('data-field') : '');
        if (key) fields[key] = node.textContent || '';
      });
    }
    return fields;
  }

  function _makeCopyButton(label, getText) {
    const btn = _el('button', 'btn btn-sm btn-outline-secondary jx-inspector-copy-btn', label);
    btn.type = 'button';
    let resetTimer = null;
    btn.addEventListener('click', async () => {
      const content = String(getText() || '');
      let ok = false;
      try {
        if (typeof navigator !== 'undefined' && navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
          await navigator.clipboard.writeText(content);
          ok = true;
        }
      } catch (_) {
        ok = false;
      }
      if (!ok && typeof document !== 'undefined' && typeof document.createElement === 'function' && document.body) {
        try {
          const ta = document.createElement('textarea');
          ta.value = content;
          ta.style.position = 'fixed';
          ta.style.opacity = '0';
          document.body.appendChild(ta);
          ta.select();
          ok = typeof document.execCommand === 'function' && document.execCommand('copy');
          ta.remove();
        } catch (_) {
          ok = false;
        }
      }
      btn.textContent = ok ? '已复制' : '复制失败，请手动选择';
      if (resetTimer) clearTimeout(resetTimer);
      resetTimer = setTimeout(() => {
        btn.textContent = label;
      }, 1800);
    });
    return btn;
  }

  function _makeSection(titleText) {
    const sec = _el('section', 'jx-inspector-section');
    const h3 = _el('h3', 'jx-inspector-section-title', titleText);
    sec.appendChild(h3);
    return sec;
  }

  function _makeKvGrid(entries) {
    const dl = _el('dl', 'jx-inspector-kv');
    entries.forEach(([label, value, extraClass]) => {
      const item = _el('div', 'jx-inspector-kv-item');
      item.appendChild(_el('dt', '', label));
      const dd = _el('dd', extraClass || '');
      if (value && typeof value === 'object' && value.nodeType) {
        dd.appendChild(value);
      } else {
        dd.textContent = value !== undefined && value !== null && String(value) !== '' ? String(value) : '—';
      }
      item.appendChild(dd);
      dl.appendChild(item);
    });
    return dl;
  }

  function _formatSnapshotJson(raw) {
    const text = String(raw || '').trim();
    if (!text) return '';
    try {
      return JSON.stringify(JSON.parse(text), null, 2);
    } catch (_) {
      return text;
    }
  }

  function _renderLogInspector(fields, elements) {
    const logId = fields.id || '';
    const createdAt = fields.created_at || '-';
    const strategyName = fields.strategy_name || '已删除策略';
    const symbol = fields.symbol || '-';
    const actionLabel = fields.action_label || '-';
    const stateLabel = fields.state_label || '-';
    const stateKind = fields.state_kind || 'neutral';
    const stateDesc = fields.state_description || '';
    const execStatus = (fields.execution_status || '').trim();
    const riskResult = (fields.risk_result || '').trim();
    const orderId = (fields.order_id || '').trim() || '未记录下单';
    const confidence = (fields.confidence || '').trim() || '未记录';
    const plannedQty = (fields.planned_quantity || '').trim();
    const filledQty = (fields.filled_quantity || '').trim();
    const plannedPrice = (fields.planned_price || '').trim();
    const fillPrice = (fields.fill_price || '').trim();
    const errorMsg = (fields.error_message || '').trim();
    const reasoning = (fields.parsed_reasoning || '').trim();
    const promptSent = fields.prompt_sent || '';
    const aiRaw = fields.ai_raw_response || '';
    const marketSnapshot = (fields.market_snapshot || '').trim();

    elements.eyebrow.textContent = `运行记录${logId ? ' #' + logId : ''} · ${createdAt}`;
    elements.title.textContent = strategyName;
    elements.subtitle.textContent = `${symbol} · ${actionLabel}`;

    // 1. 执行概览与处置指引
    const sec1 = _makeSection('执行概览与处置指引');
    const badgeRow = _el('div', 'jx-inspector-badge-row');
    badgeRow.appendChild(_el('span', `jx-status ${stateKind}`, stateLabel));
    if (execStatus) badgeRow.appendChild(_el('span', 'jx-inspector-code-pill', execStatus));
    if (riskResult) badgeRow.appendChild(_el('span', 'jx-inspector-code-pill', riskResult));
    sec1.appendChild(badgeRow);

    if (stateDesc) {
      sec1.appendChild(_el('p', 'jx-inspector-desc', stateDesc));
    }

    if (execStatus === 'PROTECTION_FAILED' || execStatus === 'UNKNOWN') {
      const callout = _el('div', 'jx-inspector-callout is-danger');
      callout.setAttribute('role', 'alert');
      callout.appendChild(_el('strong', '', '高危处置指引'));
      callout.appendChild(_el('p', '', '高危处置提示：请立即核对交易所实际持仓与止盈止损挂单。确认仓位状态后再决定补挂保护单或手动平仓。'));
      const links = _el('div', 'jx-inspector-callout-actions');
      const posLink = _el('a', 'btn btn-sm btn-outline-danger', '核对当前持仓');
      posLink.href = '/positions';
      const riskLink = _el('a', 'btn btn-sm btn-outline-secondary', '前往风控控制');
      riskLink.href = '/risk';
      links.appendChild(posLink);
      links.appendChild(riskLink);
      callout.appendChild(links);
      sec1.appendChild(callout);
    }

    if (errorMsg) {
      const isPending = execStatus === 'PENDING' || riskResult === 'FILL_SYNC_PENDING';
      const errNode = _el('p', isPending ? 'jx-caption' : 'jx-alert', errorMsg);
      if (!isPending) errNode.setAttribute('role', 'alert');
      sec1.appendChild(errNode);
    }

    const kvItems = [
      ['执行时间', createdAt, 'jx-num'],
      ['完整订单 ID', orderId, 'jx-num'],
      ['模型返回置信度', confidence],
      ['执行状态码', execStatus || '未记录'],
      ['风控判定', riskResult || '未触发拦截'],
      ['成交核实', '请查看历史交易，本页不作成交判断'],
    ];
    if (plannedQty || filledQty) {
      kvItems.push(['计划量 / 成交量', `${plannedQty || '—'} / ${filledQty || '—'}`, 'jx-num']);
    }
    if (plannedPrice || fillPrice) {
      kvItems.push(['计划价 / 成交价', `${plannedPrice || '—'} / ${fillPrice || '—'}`, 'jx-num']);
    }
    sec1.appendChild(_makeKvGrid(kvItems));
    elements.body.appendChild(sec1);

    // 2. AI 推理与提示词
    const sec2 = _makeSection('AI 推理与提示词');
    if (reasoning) {
      const reasonBlock = _el('div', 'jx-inspector-block');
      reasonBlock.appendChild(_el('div', 'jx-inspector-block-head', '决策理由 / 规则说明'));
      reasonBlock.appendChild(_el('p', 'jx-inspector-prose', reasoning));
      sec2.appendChild(reasonBlock);
    }
    if (promptSent) {
      const block = _el('div', 'jx-inspector-block');
      const head = _el('div', 'jx-inspector-block-head');
      head.appendChild(_el('span', '', '发送给 AI 的提示词'));
      head.appendChild(_makeCopyButton('复制提示词', () => promptSent));
      block.appendChild(head);
      block.appendChild(_el('pre', 'jx-inspector-pre', promptSent));
      sec2.appendChild(block);
    }
    if (aiRaw) {
      const block = _el('div', 'jx-inspector-block');
      const head = _el('div', 'jx-inspector-block-head');
      head.appendChild(_el('span', '', 'AI 原始响应'));
      head.appendChild(_makeCopyButton('复制响应', () => aiRaw));
      block.appendChild(head);
      block.appendChild(_el('pre', 'jx-inspector-pre', aiRaw));
      sec2.appendChild(block);
    }
    if (!reasoning && !promptSent && !aiRaw) {
      sec2.appendChild(_el('p', 'jx-caption', '没有 AI 请求或响应内容，可能使用规则模式或在请求前结束。'));
    }
    elements.body.appendChild(sec2);

    // 3. 市场快照
    const sec3 = _makeSection('市场快照 (market_snapshot)');
    if (marketSnapshot) {
      const formatted = _formatSnapshotJson(marketSnapshot);
      const block = _el('div', 'jx-inspector-block');
      const head = _el('div', 'jx-inspector-block-head');
      head.appendChild(_el('span', '', 'JSON 快照'));
      head.appendChild(_makeCopyButton('复制快照', () => formatted));
      block.appendChild(head);
      block.appendChild(_el('pre', 'jx-inspector-pre jx-inspector-snapshot', formatted));
      sec3.appendChild(block);
    } else {
      sec3.appendChild(_el('p', 'jx-caption', '该记录无市场快照'));
    }
    elements.body.appendChild(sec3);
  }

  function _renderPositionInspector(fields, elements) {
    const symbol = fields.symbol || '-';
    const side = fields.side || '';
    const sideLabel = fields.side_label || (side === 'long' ? '多仓' : side === 'short' ? '空仓' : '方向待核实');
    const isLegacy = fields.is_legacy === 'true';
    const exchange = (fields.exchange || '').toLowerCase();
    const environment = (fields.environment || '').toLowerCase();
    const accountId = fields.account_id || 'LEGACY';
    const scopeLabel = fields.scope_label || (isLegacy ? 'LEGACY · 未归属' : `${exchange.toUpperCase()} · ${environment === 'live' ? '实盘' : '模拟盘'}`);
    const scopeTone = isLegacy ? 'warning' : (environment === 'live' ? 'negative' : 'neutral');
    const size = fields.size_display || fields.size || '—';
    const avgPrice = fields.avg_price_display || '—';
    const pnlText = fields.pnl_display || '—';
    const pnlTone = fields.pnl_tone || 'neutral';
    const leverage = fields.leverage_display || '待核实';
    const margin = fields.margin_display || '—';
    const tpPrice = fields.tp_price_display || '未记录';
    const slPrice = fields.sl_price_display || '未记录';
    const protLabel = fields.protection_label || '待核实';
    const protTone = fields.protection_tone || 'warning';
    const strategyName = fields.strategy_name || '未关联';
    const updatedAt = fields.updated_at || '-';

    elements.eyebrow.textContent = `当前持仓 · ${scopeLabel}`;
    elements.title.textContent = symbol;
    elements.subtitle.textContent = `${sideLabel} · ${size} 张`;

    const sec1 = _makeSection('仓位概览');
    const badgeRow = _el('div', 'jx-inspector-badge-row');
    badgeRow.appendChild(_el('span', `jx-status ${scopeTone}`, scopeLabel));
    badgeRow.appendChild(_el('span', `jx-status ${protTone}`, protLabel));
    sec1.appendChild(badgeRow);

    if (isLegacy) {
      const callout = _el('div', 'jx-inspector-callout is-warning');
      callout.appendChild(_el('strong', '', '历史未归属记录（LEGACY）'));
      callout.appendChild(_el('p', '', '该持仓缺少明确的交易所/环境/账户归属，平仓按钮已按安全规则禁用。请先执行「同步持仓」确认真实账户后再操作。'));
      sec1.appendChild(callout);
    }

    sec1.appendChild(_makeKvGrid([
      ['合约张数', size, 'jx-num'],
      ['开仓均价', avgPrice, 'jx-num'],
      ['估算浮动盈亏', `${pnlText} USDT`, `jx-num ${pnlTone}`],
      ['杠杆倍数', leverage, 'jx-num'],
      ['保证金（本地记录）', `${margin} USDT`, 'jx-num'],
      ['交易所 / 环境作用域', `${scopeLabel}${accountId && accountId !== 'LEGACY' ? ' · ' + accountId : ''}`],
    ]));
    elements.body.appendChild(sec1);

    const sec2 = _makeSection('保护单价格记录（TP / SL）');
    sec2.appendChild(_makeKvGrid([
      ['止盈价格记录 (TP)', tpPrice, 'jx-num'],
      ['止损价格记录 (SL)', slPrice, 'jx-num'],
    ]));
    sec2.appendChild(_el('p', 'jx-caption', '本地价格记录，待核实交易所挂单。现有数据只保存保护价格，无法证明算法单当前有效或数量匹配。未记录价格也不能直接认定没有保护单。基础币数量和名义金额因缺少已核实合约规格，不作推算。'));
    elements.body.appendChild(sec2);

    const sec3 = _makeSection('归属与同步记录');
    sec3.appendChild(_makeKvGrid([
      ['本地策略关联 · 未核实', strategyName],
      ['记录更新时间', updatedAt, 'jx-num'],
    ]));
    elements.body.appendChild(sec3);

    // Footer action: reuse exact closePos(...) flow
    const closeBtn = _el('button', 'btn btn-sm btn-outline-danger', isLegacy ? '历史未归属' : '平仓');
    closeBtn.type = 'button';
    closeBtn.dataset.positionId = fields.position_id || '';
    closeBtn.dataset.symbol = symbol;
    closeBtn.dataset.side = side;
    closeBtn.dataset.size = fields.size || '';
    closeBtn.dataset.exchange = exchange;
    closeBtn.dataset.environment = environment;
    closeBtn.dataset.accountId = accountId;
    closeBtn.dataset.configRevision = fields.config_revision || '';
    if (isLegacy) {
      closeBtn.disabled = true;
      closeBtn.title = '历史未归属记录（LEGACY），请先同步持仓确认真实账户后再操作';
    } else {
      closeBtn.addEventListener('click', () => {
        if (typeof window !== 'undefined' && typeof window.closePos === 'function') {
          window.closePos(closeBtn.dataset.symbol, closeBtn.dataset.side, closeBtn);
        }
      });
    }
    elements.footActions.appendChild(closeBtn);
  }

  function _updateSelectionUI(activeRow) {
    const rows = _getRows();
    rows.forEach((row) => {
      const selected = row === activeRow;
      if (row.classList && typeof row.classList.toggle === 'function') {
        row.classList.toggle('is-selected', selected);
      }
      if (typeof row.setAttribute === 'function') {
        row.setAttribute('aria-selected', String(selected));
      }
    });

    const panel = document.getElementById('jxInspector');
    if (panel && typeof panel.querySelector === 'function') {
      const idx = activeRow ? rows.indexOf(activeRow) : -1;
      const prevBtn = panel.querySelector('[data-inspector-nav="prev"]');
      const nextBtn = panel.querySelector('[data-inspector-nav="next"]');
      if (prevBtn) prevBtn.disabled = idx <= 0;
      if (nextBtn) nextBtn.disabled = idx < 0 || idx >= rows.length - 1;
    }
  }

  function openInspector(row, opts) {
    if (!row) return false;
    const shell = _ensureDrawer();
    if (!shell) return false;
    const { panel, backdrop } = shell;
    const eyebrow = document.getElementById('jxInspectorEyebrow');
    const title = document.getElementById('jxInspectorTitle');
    const subtitle = document.getElementById('jxInspectorSubtitle');
    const body = document.getElementById('jxInspectorBody');
    const footActions = document.getElementById('jxInspectorFootActions');
    if (!eyebrow || !title || !subtitle || !body || !footActions) return false;

    const kind = (row.dataset && row.dataset.inspectorRow)
      || (typeof row.getAttribute === 'function' ? row.getAttribute('data-inspector-row') : '');
    const fields = _readFieldsFromRow(row);

    body.innerHTML = '';
    footActions.innerHTML = '';

    if (kind === 'position') {
      _renderPositionInspector(fields, { eyebrow, title, subtitle, body, footActions });
    } else {
      _renderLogInspector(fields, { eyebrow, title, subtitle, body, footActions });
    }

    if (!_isOpen) {
      _triggerRow = row;
    }
    _activeRow = row;
    _isOpen = true;

    backdrop.hidden = false;
    panel.classList.add('is-open');
    panel.setAttribute('aria-hidden', 'false');
    _updateSelectionUI(row);

    if (opts && opts.scrollRow && typeof row.scrollIntoView === 'function') {
      try {
        row.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
      } catch (_) {
        row.scrollIntoView();
      }
    }
    if (body.scrollTop !== undefined) body.scrollTop = 0;
    return true;
  }

  function closeInspector(opts) {
    const restoreFocus = !opts || opts.restoreFocus !== false;
    const focusTarget = _activeRow || _triggerRow;
    const panel = typeof document !== 'undefined' && typeof document.getElementById === 'function'
      ? document.getElementById('jxInspector')
      : null;
    const backdrop = typeof document !== 'undefined' && typeof document.getElementById === 'function'
      ? document.getElementById('jxInspectorBackdrop')
      : null;

    _isOpen = false;
    _activeRow = null;
    _triggerRow = null;

    if (panel) {
      panel.classList.remove('is-open');
      panel.setAttribute('aria-hidden', 'true');
    }
    if (backdrop) {
      backdrop.hidden = true;
    }
    _updateSelectionUI(null);

    if (restoreFocus && focusTarget && typeof focusTarget.focus === 'function') {
      const isConnected = focusTarget.isConnected !== false;
      if (isConnected) {
        try { focusTarget.focus(); } catch (_) {}
      }
    }
    return true;
  }

  function stepInspector(delta) {
    if (!_isOpen) return false;
    const rows = _getRows();
    if (!rows.length) {
      closeInspector({ restoreFocus: false });
      return false;
    }
    const idx = rows.indexOf(_activeRow);
    const nextIdx = idx < 0 ? 0 : idx + delta;
    if (nextIdx < 0 || nextIdx >= rows.length) return false;
    return openInspector(rows[nextIdx], { scrollRow: true });
  }

  function handleInspectorKeydown(e) {
    if (!e || !_isOpen) return false;
    if (e.isComposing || e.keyCode === 229) return false;
    if (_hasBlockingModal()) return false;

    if (e.key === 'Escape') {
      if (typeof e.preventDefault === 'function') e.preventDefault();
      closeInspector({ restoreFocus: true });
      return true;
    }
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      if (_isEditableTarget(e.target)) return false;
      if (typeof e.preventDefault === 'function') e.preventDefault();
      stepInspector(e.key === 'ArrowDown' ? 1 : -1);
      return true;
    }
    return false;
  }

  function _bindInspectorGlobals() {
    if (_bound) return;
    if (typeof document === 'undefined' || typeof document.addEventListener !== 'function') return;
    _bound = true;

    document.addEventListener('click', (event) => {
      const target = event.target;
      if (!target) return;

      if (target.id === 'jxInspectorBackdrop') {
        closeInspector({ restoreFocus: true });
        return;
      }
      if (typeof target.closest === 'function') {
        if (target.closest('[data-inspector-close]')) {
          closeInspector({ restoreFocus: true });
          return;
        }
        const navBtn = target.closest('[data-inspector-nav]');
        if (navBtn) {
          stepInspector(navBtn.dataset.inspectorNav === 'prev' ? -1 : 1);
          return;
        }
        if (target.closest('button, a, input, select, textarea, summary, [data-inspector-ignore]')) {
          return;
        }
        const row = target.closest('[data-inspector-row]');
        if (row) {
          openInspector(row);
        }
      }
    });

    document.addEventListener('keydown', (event) => {
      if (event.isComposing || event.keyCode === 229) return;
      if (_isOpen && handleInspectorKeydown(event)) return;

      if ((event.key === 'Enter' || event.key === ' ') && event.target) {
        const target = event.target;
        if (typeof target.matches === 'function' && target.matches('[data-inspector-row]')) {
          event.preventDefault();
          openInspector(target);
        }
      }
    });

    if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
      window.addEventListener('jx:content-refreshed', () => {
        closeInspector({ restoreFocus: false });
      });
    }
  }

  if (typeof window !== 'undefined') {
    window.jxInspector = {
      open: openInspector,
      close: closeInspector,
      step: stepInspector,
      isOpen: () => _isOpen,
      handleKeydown: handleInspectorKeydown,
    };
  }
  _bindInspectorGlobals();
})();
