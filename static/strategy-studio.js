/* 静心 · Step 2B 策略工坊实时风险试算与可点击变量胶囊（零依赖、幂等软刷新兼容） */
(function (root) {
  'use strict';

  const REF_EQUITY_DEFAULT = 10000;

  function _toFiniteNumber(val) {
    if (val === null || val === undefined || val === '') return NaN;
    const n = Number(val);
    return Number.isFinite(n) ? n : NaN;
  }

  function _fmtNum(n, digits) {
    if (!Number.isFinite(n)) return '—';
    const d = typeof digits === 'number' ? digits : 2;
    return n.toLocaleString('en-US', {
      minimumFractionDigits: d,
      maximumFractionDigits: d,
    });
  }

  function _fmtUsdt(n) {
    if (!Number.isFinite(n)) return '—';
    return `${_fmtNum(n, 2)} U`;
  }

  function _fmtPct(n, digits) {
    if (!Number.isFinite(n)) return '—';
    return `${_fmtNum(n, typeof digits === 'number' ? digits : 2)}%`;
  }

  /**
   * 纯函数：计算 Apple Wallet 资金与风险试算指标。
   * 严格对齐 app/execution/runner.py::compute_risk_based_notional 公式。
   */
  function calcStrategyRiskPreview(params) {
    const p = params || {};
    const mode = p.mode === 'risk' ? 'risk' : 'fixed';
    const leverage = _toFiniteNumber(p.leverage);
    const positionUsdt = _toFiniteNumber(p.positionUsdt);
    const riskPerTradePct = _toFiniteNumber(p.riskPerTradePct);
    const maxPositionPct = _toFiniteNumber(p.maxPositionPct);
    const stopLossPct = _toFiniteNumber(p.stopLossPct);
    const takeProfitPct = _toFiniteNumber(p.takeProfitPct);
    const refEquity = _toFiniteNumber(p.refEquity);
    const equity = Number.isFinite(refEquity) && refEquity > 0 ? refEquity : REF_EQUITY_DEFAULT;

    const validLev = Number.isFinite(leverage) && leverage >= 1 && leverage <= 20;
    const validSl = Number.isFinite(stopLossPct) && stopLossPct > 0;
    const validTp = Number.isFinite(takeProfitPct) && takeProfitPct > 0;
    const rrRatio = validSl && validTp ? takeProfitPct / stopLossPct : NaN;

    if (mode === 'risk') {
      const validRisk = Number.isFinite(riskPerTradePct) && riskPerTradePct > 0 && riskPerTradePct <= 5;
      const effectiveCapPct = Number.isFinite(maxPositionPct) && maxPositionPct > 0 && maxPositionPct <= 100
        ? maxPositionPct
        : 10;

      const riskBudget = validRisk ? equity * (riskPerTradePct / 100) : NaN;
      const capNotional = validLev ? equity * leverage * (effectiveCapPct / 100) : NaN;
      const rawNotional = validRisk && validSl ? riskBudget / (stopLossPct / 100) : NaN;
      const finalNotional = Number.isFinite(rawNotional) && Number.isFinite(capNotional)
        ? Math.min(rawNotional, capNotional)
        : NaN;
      const capped = Number.isFinite(rawNotional) && Number.isFinite(capNotional) && rawNotional > capNotional;
      const margin = Number.isFinite(finalNotional) && validLev ? finalNotional / leverage : NaN;

      return {
        mode: 'risk',
        refEquity: equity,
        riskPerTradePct: validRisk ? riskPerTradePct : NaN,
        capPct: effectiveCapPct,
        riskBudget,
        rawNotional,
        capNotional,
        notional: finalNotional,
        capped,
        margin,
        estMaxLoss: riskBudget,
        rrRatio,
        formatted: {
          riskPct: validRisk ? _fmtPct(riskPerTradePct, 2) : '—',
          capPct: _fmtPct(effectiveCapPct, 1),
          riskBudget: _fmtUsdt(riskBudget),
          notional: _fmtUsdt(finalNotional),
          capNotional: _fmtUsdt(capNotional),
          margin: _fmtUsdt(margin),
          rrRatio: Number.isFinite(rrRatio) ? `1 : ${_fmtNum(rrRatio, 2)}` : '—',
        },
      };
    }

    // fixed notional mode
    const validPos = Number.isFinite(positionUsdt) && positionUsdt >= 1;
    const margin = validPos && validLev ? positionUsdt / leverage : NaN;
    const estMaxLoss = validPos && validSl ? positionUsdt * (stopLossPct / 100) : NaN;
    const estTargetProfit = validPos && validTp ? positionUsdt * (takeProfitPct / 100) : NaN;

    return {
      mode: 'fixed',
      refEquity: equity,
      notional: validPos ? positionUsdt : NaN,
      margin,
      estMaxLoss,
      estTargetProfit,
      rrRatio,
      formatted: {
        notional: _fmtUsdt(validPos ? positionUsdt : NaN),
        margin: _fmtUsdt(margin),
        estMaxLoss: _fmtUsdt(estMaxLoss),
        estTargetProfit: _fmtUsdt(estTargetProfit),
        rrRatio: Number.isFinite(rrRatio) ? `1 : ${_fmtNum(rrRatio, 2)}` : '—',
      },
    };
  }

  /**
   * 序列化仓位与风控参数提交载荷：
   * - 固定金额模式时强制 risk_per_trade_pct = 0（保持后端按 position_usdt 定仓语义）
   * - 风险比例模式时透传 risk_per_trade_pct 与 max_position_pct
   */
  function serializePositionSizing(mode, raw) {
    const r = raw || {};
    const pos = _toFiniteNumber(r.position_usdt);
    const risk = _toFiniteNumber(r.risk_per_trade_pct);
    const maxPct = _toFiniteNumber(r.max_position_pct);
    const tp = _toFiniteNumber(r.take_profit_pct);
    const sl = _toFiniteNumber(r.stop_loss_pct);

    const safePos = Number.isFinite(pos) && pos >= 1 ? pos : 100;
    const safeMaxPct = Number.isFinite(maxPct) && maxPct >= 0.1 && maxPct <= 100 ? maxPct : 10;
    const safeTp = Number.isFinite(tp) && tp >= 0.1 && tp <= 100 ? tp : 3;
    const safeSl = Number.isFinite(sl) && sl >= 0.1 && sl <= 100 ? sl : 2;
    const safeRisk = mode === 'risk'
      ? (Number.isFinite(risk) && risk > 0 ? Math.min(5, risk) : 1)
      : 0;

    return {
      position_usdt: safePos,
      risk_per_trade_pct: safeRisk,
      max_position_pct: safeMaxPct,
      take_profit_pct: safeTp,
      stop_loss_pct: safeSl,
    };
  }

  /**
   * 将变量胶囊文本精准插入 textarea 光标位置，推进光标并派发 input 事件触发脏状态更新。
   */
  function insertPromptVariable(textarea, token) {
    if (!textarea || typeof token !== 'string' || !token) return false;
    const value = typeof textarea.value === 'string' ? textarea.value : '';
    const hasStart = typeof textarea.selectionStart === 'number';
    const hasEnd = typeof textarea.selectionEnd === 'number';
    const start = hasStart ? Math.max(0, Math.min(textarea.selectionStart, value.length)) : value.length;
    const end = hasEnd ? Math.max(start, Math.min(textarea.selectionEnd, value.length)) : start;

    const nextValue = value.slice(0, start) + token + value.slice(end);
    textarea.value = nextValue;
    const nextPos = start + token.length;
    if (typeof textarea.setSelectionRange === 'function') {
      textarea.setSelectionRange(nextPos, nextPos);
    } else {
      textarea.selectionStart = nextPos;
      textarea.selectionEnd = nextPos;
    }
    if (typeof textarea.focus === 'function') {
      textarea.focus();
    }
    if (typeof Event === 'function' && typeof textarea.dispatchEvent === 'function') {
      textarea.dispatchEvent(new Event('input', { bubbles: true }));
    }
    return true;
  }

  /**
   * 同步策略编辑页仓位模式显隐、Apple Wallet 实时风险试算卡、纯规则摘要卡与回测快捷链接。
   * 全程动态 DOM 查找，零闭包旧引用。
   */
  function updateStrategyStudio() {
    if (typeof document === 'undefined' || typeof document.getElementById !== 'function') return;
    const form = document.getElementById('strategyForm');
    if (!form) return;

    const modeInput = document.getElementById('field-sizing_mode');
    const mode = modeInput && modeInput.value === 'risk' ? 'risk' : 'fixed';

    const fixedPanel = document.getElementById('sizingModeFixedPanel');
    const riskPanel = document.getElementById('sizingModeRiskPanel');
    const riskInput = document.getElementById('field-risk_per_trade_pct');
    const maxPctInput = document.getElementById('field-max_position_pct');
    const posInput = document.getElementById('field-position_usdt');

    if (fixedPanel) fixedPanel.style.display = mode === 'fixed' ? '' : 'none';
    if (riskPanel) riskPanel.style.display = mode === 'risk' ? '' : 'none';
    if (riskInput) {
      if (mode === 'risk') {
        riskInput.removeAttribute('disabled');
        if (!riskInput.value || Number(riskInput.value) <= 0) {
          riskInput.value = '1';
        }
      } else {
        riskInput.setAttribute('disabled', 'disabled');
      }
    }
    if (maxPctInput) {
      if (mode === 'risk') maxPctInput.removeAttribute('disabled');
      else maxPctInput.setAttribute('disabled', 'disabled');
    }

    const levInput = document.getElementById('field-leverage');
    const slInput = document.getElementById('field-stop_loss_pct');
    const tpInput = document.getElementById('field-take_profit_pct');
    const envSelect = document.getElementById('field-execution_environment');
    const exSelect = document.getElementById('field-exchange');
    const tfSelect = document.getElementById('field-timeframe');
    const useAiSwitch = document.getElementById('useAiSwitch');
    const promptTextarea = document.getElementById('promptTemplate');

    const res = calcStrategyRiskPreview({
      mode,
      positionUsdt: posInput ? posInput.value : 100,
      riskPerTradePct: riskInput ? riskInput.value : 0,
      maxPositionPct: maxPctInput ? maxPctInput.value : 10,
      leverage: levInput ? levInput.value : 3,
      stopLossPct: slInput ? slInput.value : 2,
      takeProfitPct: tpInput ? tpInput.value : 3,
      refEquity: REF_EQUITY_DEFAULT,
    });

    // 1. Apple Wallet Risk Preview Card
    const walletCard = document.getElementById('walletPreviewCard');
    const isLive = !!(envSelect && String(envSelect.value).toLowerCase() === 'live');
    if (walletCard) {
      walletCard.classList.toggle('is-live', isLive);
    }
    const liveBadge = document.getElementById('walletLiveBadge');
    if (liveBadge) liveBadge.style.display = isLive ? '' : 'none';

    const modeBadge = document.getElementById('walletModeBadge');
    if (modeBadge) modeBadge.textContent = mode === 'risk' ? '按单笔风险定仓' : '固定名义金额';

    const fixedMetrics = document.getElementById('walletFixedMetrics');
    const riskMetrics = document.getElementById('walletRiskMetrics');
    if (fixedMetrics) fixedMetrics.style.display = mode === 'fixed' ? '' : 'none';
    if (riskMetrics) riskMetrics.style.display = mode === 'risk' ? '' : 'none';

    const setText = (id, text) => {
      const el = document.getElementById(id);
      if (el) el.textContent = text;
    };

    if (mode === 'fixed') {
      setText('walletFixedNotional', res.formatted.notional);
      setText('walletFixedMargin', res.formatted.margin);
      setText('walletFixedMaxLoss', res.formatted.estMaxLoss);
      setText('walletFixedRr', res.formatted.rrRatio);
      setText(
        'walletFormulaHint',
        '保证金 = 名义金额 ÷ 杠杆 · 预估单笔最大亏损 = 名义金额 × 止损%'
      );
    } else {
      setText('walletRiskPct', res.formatted.riskPct);
      setText('walletRiskCapPct', res.formatted.capPct);
      setText('walletRiskBudget', res.formatted.riskBudget);
      setText('walletRiskNotional', res.formatted.notional);
      setText('walletRiskMargin', res.formatted.margin);
      setText('walletRiskRr', res.formatted.rrRatio);
      const capNote = res.capped ? '（已触发单仓上限封顶）' : '';
      setText(
        'walletFormulaHint',
        `以 10,000 U 权益为例：风险额 = 权益 × 风险%，名义仓位 = min(风险额 ÷ 止损%, 权益 × 杠杆 × 上限%)${capNote}`
      );
    }

    // 2. Copilot lower card: Pure Rule Mode vs AI Mode
    const isAi = !useAiSwitch || !!useAiSwitch.checked;
    const rulesCard = document.getElementById('copilotRulesCard');
    const aiCard = document.getElementById('copilotAiCard');
    if (rulesCard) rulesCard.style.display = isAi ? 'none' : '';
    if (aiCard) aiCard.style.display = isAi ? '' : 'none';

    const tfVal = tfSelect ? tfSelect.value : '15m';
    setText('copilotRulesTimeframe', tfVal);
    const providerSel = document.getElementById('aiProvider');
    const modelInput = document.getElementById('field-ai_model');
    if (providerSel || modelInput) {
      const pLabel = providerSel && providerSel.value ? providerSel.value : '全局默认';
      const mLabel = modelInput && modelInput.value.trim() ? modelInput.value.trim() : '默认模型';
      setText('copilotAiModelLabel', `${pLabel} · ${mLabel}`);
    }
    if (promptTextarea) {
      const len = (promptTextarea.value || '').length;
      setText('copilotPromptChars', `${len} 字符`);
    }

    // 3. Quick Backtest Link
    const btLink = document.getElementById('goBacktestLink');
    if (btLink) {
      const tags = document.querySelectorAll('#symbolTags .badge');
      const firstSym = tags.length ? tags[0].textContent.trim() : 'BTC-USDT-SWAP';
      const exVal = exSelect ? exSelect.value : 'okx';
      const qs = new URLSearchParams();
      if (firstSym) qs.set('symbol', firstSym);
      if (tfVal) qs.set('timeframe', tfVal);
      if (exVal) qs.set('exchange', exVal);
      btLink.setAttribute('href', `/backtest?${qs.toString()}`);
    }
  }

  let _studioGlobalsBound = false;
  function _bindStudioGlobals() {
    if (_studioGlobalsBound) return;
    if (typeof document === 'undefined' || typeof document.addEventListener !== 'function') return;
    _studioGlobalsBound = true;

    // 顶层事件委托：点击变量胶囊精准插入光标处
    document.addEventListener('click', (event) => {
      const target = event.target;
      const pill = target && typeof target.closest === 'function' ? target.closest('.jx-var-pill') : null;
      if (!pill) return;
      const token = (pill.dataset && pill.dataset.var) || (pill.textContent || '').trim();
      if (!token) return;
      const group = typeof pill.closest === 'function' ? pill.closest('[data-var-target]') : null;
      const targetId = (pill.dataset && pill.dataset.target)
        || (group && group.dataset && group.dataset.varTarget)
        || '';
      if (!targetId) return;
      const textarea = document.getElementById(targetId);
      if (!textarea) return;
      insertPromptVariable(textarea, token);
    });

    // 顶层事件委托：策略表单输入/变更实时驱动右栏试算卡
    const onFormEvent = (event) => {
      const target = event.target;
      if (target && typeof target.closest === 'function' && target.closest('#strategyForm')) {
        updateStrategyStudio();
      }
    };
    document.addEventListener('input', onFormEvent);
    document.addEventListener('change', onFormEvent);
    document.addEventListener('jx:segmented-change', onFormEvent);

    if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
      window.addEventListener('jx:content-refreshed', updateStrategyStudio);
    }
  }

  if (root) {
    root.jxCalcStrategyRiskPreview = calcStrategyRiskPreview;
    root.jxSerializePositionSizing = serializePositionSizing;
    root.jxInsertPromptVariable = insertPromptVariable;
    root.jxUpdateStrategyStudio = updateStrategyStudio;
  }

  _bindStudioGlobals();
})(typeof window !== 'undefined' ? window : globalThis);
