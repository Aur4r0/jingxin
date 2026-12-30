/* 零依赖 Spotlight 命令面板（⌘K / Ctrl+K），仅包含页面跳转与只读视图操作，严禁危险写操作。 */
(function () {
  const STATIC_COMMANDS = [
    // 盯盘总控
    { id: 'nav-overview', group: '盯盘总控', title: '账户概览', subtitle: '总权益、近期持仓与净值曲线', icon: 'grid', href: '/overview', keywords: 'overview gailan zhanghu 首页 资产 权益' },
    { id: 'nav-positions', group: '盯盘总控', title: '当前持仓', subtitle: '查看各交易所实时持仓与浮动盈亏', icon: 'layers', href: '/positions', keywords: 'positions chicang 仓位 持仓' },
    { id: 'nav-risk', group: '盯盘总控', title: '风险控制', subtitle: '风控总览、熔断状态与告警列表', icon: 'shield-check', href: '/risk', keywords: 'risk fengkong 风险 熔断 告警' },
    { id: 'nav-logs', group: '盯盘总控', title: '运行记录', subtitle: '策略执行日志与 AI 决策明细', icon: 'journal-text', href: '/logs', keywords: 'logs rizhi 日志 决策 记录' },
    // 策略工坊
    { id: 'nav-strategies', group: '策略工坊', title: '交易策略', subtitle: '查看和管理全部交易策略', icon: 'sliders', href: '/strategies', keywords: 'strategies celue 策略 列表' },
    { id: 'nav-strategy-new', group: '策略工坊', title: '新建交易策略', subtitle: '创建新策略（默认暂停，不自动下单）', icon: 'plus-circle', href: '/strategies/new', keywords: 'new strategy xinjian 创建 新建策略' },
    { id: 'nav-backtest', group: '策略工坊', title: '策略回测', subtitle: '使用历史 K 线验证规则与参数', icon: 'graph-up', href: '/backtest', keywords: 'backtest huice 回测 研究' },
    { id: 'nav-strategy-docs', group: '策略工坊', title: '策略文档', subtitle: '管理 strategies/*.md 策略蓝图', icon: 'file-earmark-text', href: '/strategy-docs', keywords: 'strategy-docs wendang 蓝图 markdown 文档' },
    { id: 'nav-prompt-templates', group: '策略工坊', title: '提示词模板', subtitle: '管理可复用的 AI 决策提示词', icon: 'chat-square-text', href: '/prompt-templates', keywords: 'prompt-templates tishici 模板 ai' },
    // 业绩账本
    { id: 'nav-report', group: '业绩账本', title: '业绩报告', subtitle: '周期收益、胜率与盈亏比汇总', icon: 'bar-chart-line', href: '/report', keywords: 'report yeji 报告 统计 胜率' },
    { id: 'nav-trades', group: '业绩账本', title: '历史交易', subtitle: '按日归集的成交账本与明细', icon: 'clock-history', href: '/trades', keywords: 'trades jiaoyi 成交 账本 历史' },
    // 系统设置
    { id: 'nav-settings', group: '系统设置', title: '系统设置', subtitle: '交易所凭据、AI 模型与通知配置', icon: 'gear', href: '/settings', keywords: 'settings shezhi 配置 api okx binance bybit telegram' },
    // 视图操作（仅只读/界面视图切换，严禁平仓、启停策略或切换实盘）
    { id: 'view-toggle-theme', group: '视图操作', title: '切换日间 / 夜间主题', subtitle: '立即在浅色与深色工作室外观间切换', icon: 'circle-half', action: 'toggleTheme', keywords: 'theme zhuti 主题 日间 夜间 dark light' },
    { id: 'view-refresh-monitor', group: '视图操作', title: '刷新当前页面监控数据', subtitle: '重新拉取当前监控页最新展示内容', icon: 'arrow-clockwise', action: 'refreshMonitor', requiresMonitor: true, keywords: 'refresh shuaxin 刷新 监控 数据' },
  ];

  let _bound = false;
  let _strategiesCache = null;
  let _strategiesLoading = false;
  let _activeIndex = 0;
  let _renderedItems = [];
  let _previousFocus = null;

  function _getDialog() {
    return typeof document !== 'undefined' && typeof document.getElementById === 'function'
      ? document.getElementById('jxCommandPalette')
      : null;
  }

  function _getInput() {
    return typeof document !== 'undefined' && typeof document.getElementById === 'function'
      ? document.getElementById('jxCmdkInput')
      : null;
  }

  function _getList() {
    return typeof document !== 'undefined' && typeof document.getElementById === 'function'
      ? document.getElementById('jxCmdkList')
      : null;
  }

  function _hasActiveMonitor() {
    return typeof window !== 'undefined'
      && typeof window.refreshMonitor === 'function'
      && typeof document !== 'undefined'
      && typeof document.querySelector === 'function'
      && !!document.querySelector('[data-monitor-interval]');
  }

  function _buildAllCommands() {
    const base = STATIC_COMMANDS.filter(cmd => !cmd.requiresMonitor || _hasActiveMonitor());
    if (!Array.isArray(_strategiesCache) || !_strategiesCache.length) return base;
    const strategyItems = _strategiesCache.map(s => {
      const ex = String(s.exchange || 'okx').toUpperCase();
      const env = String(s.execution_environment || 'demo').toLowerCase() === 'live' ? '实盘' : '模拟盘';
      const status = s.enabled ? '运行中' : '已暂停';
      return {
        id: `strategy-edit-${s.id}`,
        group: '策略直达',
        title: String(s.name || `策略 #${s.id}`),
        subtitle: `${ex} · ${env} · ${status}`,
        icon: 'sliders',
        href: `/strategies/${s.id}/edit`,
        keywords: `strategy celue ${s.name || ''} ${ex} ${env} ${s.id}`,
      };
    });
    return base.concat(strategyItems);
  }

  function _fuzzyScore(query, item) {
    const q = String(query || '').trim().toLowerCase();
    if (!q) return 1;
    const title = String(item.title || '').toLowerCase();
    const subtitle = String(item.subtitle || '').toLowerCase();
    const group = String(item.group || '').toLowerCase();
    const keywords = String(item.keywords || '').toLowerCase();
    const haystack = `${title} ${subtitle} ${group} ${keywords}`;

    if (title === q) return 100;
    if (title.startsWith(q)) return 80;
    if (title.includes(q)) return 60;
    if (haystack.includes(q)) return 40;

    // 多词空格拆分匹配
    const tokens = q.split(/\s+/).filter(Boolean);
    if (tokens.length > 1 && tokens.every(t => haystack.includes(t))) return 35;

    // 顺序子序列模糊匹配
    let qi = 0;
    for (let i = 0; i < haystack.length && qi < q.length; i++) {
      if (haystack[i] === q[qi]) qi++;
    }
    return qi === q.length ? 20 : 0;
  }

  function filterCommands(query, commands) {
    const list = Array.isArray(commands) ? commands : _buildAllCommands();
    const q = String(query || '').trim();
    if (!q) return list.slice();
    return list
      .map((item, idx) => ({ item, score: _fuzzyScore(q, item), idx }))
      .filter(entry => entry.score > 0)
      .sort((a, b) => (b.score - a.score) || (a.idx - b.idx))
      .map(entry => entry.item);
  }

  function _renderList(query) {
    const listEl = _getList();
    if (!listEl) return;
    const filtered = filterCommands(query);
    _renderedItems = filtered;
    if (_activeIndex >= filtered.length) _activeIndex = 0;
    if (_activeIndex < 0) _activeIndex = 0;

    listEl.innerHTML = '';
    if (!filtered.length) {
      const empty = document.createElement('div');
      empty.className = 'jx-cmdk-empty';
      empty.textContent = '未找到匹配的页面或命令';
      listEl.appendChild(empty);
      return;
    }

    const groups = [];
    const byGroup = new Map();
    filtered.forEach(item => {
      if (!byGroup.has(item.group)) {
        const arr = [];
        byGroup.set(item.group, arr);
        groups.push([item.group, arr]);
      }
      byGroup.get(item.group).push(item);
    });

    let flatIdx = 0;
    groups.forEach(([groupName, items]) => {
      const header = document.createElement('div');
      header.className = 'jx-cmdk-group';
      header.textContent = groupName;
      listEl.appendChild(header);

      items.forEach(item => {
        const idx = flatIdx++;
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'jx-cmdk-item' + (idx === _activeIndex ? ' is-active' : '');
        btn.id = `jxCmdkOpt-${idx}`;
        btn.setAttribute('role', 'option');
        btn.setAttribute('aria-selected', String(idx === _activeIndex));
        btn.dataset.index = String(idx);

        const iconEl = document.createElement('i');
        iconEl.className = `bi bi-${item.icon || 'arrow-right'} jx-cmdk-item-icon`;
        iconEl.setAttribute('aria-hidden', 'true');

        const textWrap = document.createElement('span');
        textWrap.className = 'jx-cmdk-item-text';
        const titleEl = document.createElement('span');
        titleEl.className = 'jx-cmdk-item-title';
        titleEl.textContent = item.title;
        textWrap.appendChild(titleEl);
        if (item.subtitle) {
          const subEl = document.createElement('span');
          subEl.className = 'jx-cmdk-item-sub';
          subEl.textContent = item.subtitle;
          textWrap.appendChild(subEl);
        }

        btn.appendChild(iconEl);
        btn.appendChild(textWrap);
        btn.addEventListener('mouseenter', () => _setActiveIndex(idx, false));
        btn.addEventListener('click', () => _executeItem(item));
        listEl.appendChild(btn);
      });
    });

    const input = _getInput();
    if (input && _renderedItems.length) {
      input.setAttribute('aria-activedescendant', `jxCmdkOpt-${_activeIndex}`);
    }
  }

  function _setActiveIndex(nextIdx, scroll) {
    const listEl = _getList();
    if (!listEl || !_renderedItems.length) return;
    const len = _renderedItems.length;
    _activeIndex = ((nextIdx % len) + len) % len;
    const nodes = listEl.querySelectorAll('.jx-cmdk-item');
    nodes.forEach(node => {
      const isAct = Number(node.dataset.index) === _activeIndex;
      node.classList.toggle('is-active', isAct);
      node.setAttribute('aria-selected', String(isAct));
      if (isAct && scroll && typeof node.scrollIntoView === 'function') {
        node.scrollIntoView({ block: 'nearest' });
      }
    });
    const input = _getInput();
    if (input) input.setAttribute('aria-activedescendant', `jxCmdkOpt-${_activeIndex}`);
  }

  function _executeItem(item) {
    if (!item) return;
    closePalette();
    if (item.href) {
      if (typeof window !== 'undefined' && window.location) {
        window.location.href = item.href;
      }
      return;
    }
    if (item.action === 'toggleTheme' && typeof window !== 'undefined' && typeof window.toggleTheme === 'function') {
      window.toggleTheme();
      return;
    }
    if (item.action === 'refreshMonitor' && typeof window !== 'undefined' && typeof window.refreshMonitor === 'function') {
      window.refreshMonitor();
    }
  }

  async function _ensureStrategiesLoaded() {
    if (_strategiesCache !== null || _strategiesLoading) return;
    if (typeof fetch !== 'function') return;
    _strategiesLoading = true;
    try {
      const resp = await fetch('/api/strategies', {
        credentials: 'same-origin',
        headers: { Accept: 'application/json' },
      });
      if (!resp || !resp.ok) {
        _strategiesCache = [];
        return;
      }
      const data = await resp.json();
      _strategiesCache = Array.isArray(data) ? data : [];
      const dialog = _getDialog();
      const input = _getInput();
      if (dialog && dialog.open) {
        _renderList(input ? input.value : '');
      }
    } catch (_) {
      _strategiesCache = [];
    } finally {
      _strategiesLoading = false;
    }
  }

  function _restoreFocus() {
    const prev = _previousFocus;
    _previousFocus = null;
    if (prev && typeof prev.focus === 'function') {
      try { prev.focus(); } catch (_) {}
    }
  }

  function _hasOtherOpenModal() {
    if (typeof document === 'undefined' || typeof document.querySelector !== 'function') return false;
    return !!document.querySelector('dialog[open]:not(#jxCommandPalette), .modal.show');
  }

  function openPalette() {
    const dialog = _getDialog();
    if (!dialog) return false;
    if (dialog.open) return true;
    if (_hasOtherOpenModal()) return false;
    _previousFocus = typeof document !== 'undefined' ? document.activeElement : null;
    if (typeof window !== 'undefined' && typeof window.syncShortcutKeycaps === 'function') {
      window.syncShortcutKeycaps(dialog);
    }
    if (typeof dialog.showModal === 'function') {
      dialog.showModal();
    } else {
      dialog.open = true;
      if (typeof dialog.setAttribute === 'function') dialog.setAttribute('open', '');
    }
    const input = _getInput();
    if (input) {
      input.value = '';
    }
    _activeIndex = 0;
    _renderList('');
    if (input && typeof input.focus === 'function') {
      input.focus();
    }
    _ensureStrategiesLoaded();
    return true;
  }

  function closePalette() {
    const dialog = _getDialog();
    if (!dialog) return false;
    if (!dialog.open) return false;
    if (typeof dialog.close === 'function') {
      dialog.close();
    } else {
      dialog.open = false;
      if (typeof dialog.removeAttribute === 'function') dialog.removeAttribute('open');
      _restoreFocus();
    }
    return true;
  }

  function togglePalette() {
    const dialog = _getDialog();
    if (!dialog) return false;
    return dialog.open ? closePalette() : openPalette();
  }

  function isPaletteShortcutEvent(e) {
    if (!e) return false;
    if (e.isComposing || e.keyCode === 229) return false;
    if (!(e.metaKey || e.ctrlKey) || e.altKey || e.shiftKey) return false;
    const key = typeof e.key === 'string' ? e.key.toLowerCase() : '';
    return key === 'k' || e.code === 'KeyK';
  }

  function handleGlobalKeydown(e) {
    if (isPaletteShortcutEvent(e)) {
      if (typeof e.preventDefault === 'function') e.preventDefault();
      const dialog = _getDialog();
      if ((!dialog || !dialog.open) && _hasOtherOpenModal()) {
        return true;
      }
      togglePalette();
      return true;
    }
    return false;
  }

  function handlePaletteKeydown(e) {
    if (!e) return false;
    if (e.isComposing || e.keyCode === 229) return false;
    if (e.key === 'ArrowDown') {
      if (typeof e.preventDefault === 'function') e.preventDefault();
      _setActiveIndex(_activeIndex + 1, true);
      return true;
    }
    if (e.key === 'ArrowUp') {
      if (typeof e.preventDefault === 'function') e.preventDefault();
      _setActiveIndex(_activeIndex - 1, true);
      return true;
    }
    if (e.key === 'Enter') {
      if (typeof e.preventDefault === 'function') e.preventDefault();
      if (_renderedItems[_activeIndex]) {
        _executeItem(_renderedItems[_activeIndex]);
      }
      return true;
    }
    if (e.key === 'Escape') {
      if (typeof e.preventDefault === 'function') e.preventDefault();
      closePalette();
      return true;
    }
    return false;
  }

  function bindCommandPalette() {
    if (_bound) return;
    if (typeof document === 'undefined' || typeof document.addEventListener !== 'function') return;
    _bound = true;

    if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
      window.addEventListener('keydown', handleGlobalKeydown, true);
    } else {
      document.addEventListener('keydown', handleGlobalKeydown, true);
    }

    document.addEventListener('click', (e) => {
      const target = e.target;
      if (target && typeof target.closest === 'function' && target.closest('#cmdkTriggerBtn')) {
        openPalette();
        return;
      }
      const dialog = _getDialog();
      if (dialog && dialog.open && target === dialog) {
        closePalette();
      }
    });

    const wireDialogEvents = () => {
      const dialog = _getDialog();
      const input = _getInput();
      if (dialog && !dialog.dataset.jxCmdkWired) {
        dialog.dataset.jxCmdkWired = '1';
        dialog.addEventListener('close', _restoreFocus);
        dialog.addEventListener('keydown', handlePaletteKeydown);
      }
      if (input && !input.dataset.jxCmdkWired) {
        input.dataset.jxCmdkWired = '1';
        input.addEventListener('input', () => {
          _activeIndex = 0;
          _renderList(input.value);
        });
      }
    };

    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', wireDialogEvents, { once: true });
    } else {
      wireDialogEvents();
    }
  }

  if (typeof window !== 'undefined') {
    window.jxCommandPalette = {
      open: openPalette,
      close: closePalette,
      toggle: togglePalette,
      getStaticCommands: () => STATIC_COMMANDS.slice(),
      filterCommands,
      handleGlobalKeydown,
      handlePaletteKeydown,
    };
  }
  bindCommandPalette();
})();
