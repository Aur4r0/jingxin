"""Deterministic offline backtest engine (rules mode) with explicit assumptions (BT-01..BT-04)."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Callable

from app.engine import _rules_engine
from app.execution.runner import compute_risk_based_notional
from app.indicators import calc_indicators
from app.risk_guard import MAX_HARD_LEVERAGE, calc_risk_reward_ratio

BACKTEST_ASSUMPTIONS = [
    "收盘决策：仅使用当前及之前已收盘 K 线计算指标，不引入未来函数。",
    "次根开盘成交：信号在下一根 K 线开盘价叠加滑点成交；入场与平仓按各自实际名义价值分别扣减手续费。",
    "保守撮合：OHLC 无法确定盘中先后顺序时，同一根 K 线同时触及止盈与止损一律按先触发止损处理；跳空穿越止损按开盘价成交。",
    "范围边界：未提供资金费率数据时不模拟资金费率（绝不虚构资金费率），不模拟强平与盘口深度，仅供规则策略研究参考。",
]


class BacktestError(ValueError):
    """Raised when backtest parameters or candle data are invalid."""


@dataclass
class _SimPosition:
    side: str  # "long" | "short"
    entry_price: float
    qty: float                # base-equivalent quantity = entry_notional / entry_price
    entry_notional: float
    entry_fee: float
    tp_price: float
    sl_price: float
    open_ts: int
    open_bar: int


def _validate_and_clean_candles(
    candles: list[list[float]],
    timeframe_ms: int | None = None,
) -> tuple[list[list[float]], dict[str, Any]]:
    """Validate OHLCV integrity: detect duplicates, out-of-order timestamps, invalid OHLC, and gaps."""
    if not candles:
        raise BacktestError("历史 K 线为空")

    cleaned: list[list[float]] = []
    seen_ts: set[int] = set()
    duplicate_count = 0
    gap_count = 0
    prev_ts: int | None = None

    for idx, bar in enumerate(candles):
        if not isinstance(bar, (list, tuple)) or len(bar) < 6:
            raise BacktestError(f"第 {idx} 根 K 线格式无效")
        ts = int(bar[0])
        o, h, l, c, v = float(bar[1]), float(bar[2]), float(bar[3]), float(bar[4]), float(bar[5])
        if not all(math.isfinite(x) for x in (o, h, l, c, v)) or o <= 0 or h <= 0 or l <= 0 or c <= 0:
            raise BacktestError(f"第 {idx} 根 K 线包含无效价格")
        if h < l:
            raise BacktestError(f"第 {idx} 根 K 线最高价低于最低价")
        if ts in seen_ts:
            duplicate_count += 1
            continue
        if prev_ts is not None:
            if ts < prev_ts:
                raise BacktestError(f"K 线时间戳乱序: {ts} < {prev_ts}")
            if timeframe_ms and timeframe_ms > 0 and (ts - prev_ts) > timeframe_ms * 1.5:
                gap_count += 1
        seen_ts.add(ts)
        prev_ts = ts
        cleaned.append([ts, o, h, l, c, v])

    return cleaned, {
        "input_bars": len(candles),
        "valid_bars": len(cleaned),
        "duplicates_removed": duplicate_count,
        "gaps_detected": gap_count,
    }


def _compute_drawdown_stats(
    points: list[tuple[int, float]],
) -> dict[str, Any]:
    """Compute max drawdown %, peak timestamp, trough timestamp, and recovery timestamp."""
    if not points:
        return {
            "max_drawdown_pct": 0.0,
            "peak_ts": None,
            "trough_ts": None,
            "recovery_ts": None,
        }

    peak_val = points[0][1]
    peak_ts = points[0][0]
    max_dd = 0.0
    best_peak_val = peak_val
    best_peak_ts = peak_ts
    best_trough_ts = points[0][0]
    best_trough_idx = 0

    for idx, (ts, eq) in enumerate(points):
        if eq > peak_val:
            peak_val = eq
            peak_ts = ts
        if peak_val > 0:
            dd = (peak_val - eq) / peak_val * 100.0
            if dd > max_dd:
                max_dd = dd
                best_peak_val = peak_val
                best_peak_ts = peak_ts
                best_trough_ts = ts
                best_trough_idx = idx

    recovery_ts = None
    if max_dd > 0:
        for ts, eq in points[best_trough_idx + 1:]:
            if eq >= best_peak_val:
                recovery_ts = ts
                break

    return {
        "max_drawdown_pct": round(max_dd, 2),
        "peak_ts": best_peak_ts if max_dd > 0 else None,
        "trough_ts": best_trough_ts if max_dd > 0 else None,
        "recovery_ts": recovery_ts,
    }


def _bar_sharpe_ratio(equity_series: list[float], bars_per_year: float | None = None) -> tuple[float | None, float | None]:
    """Compute per-bar and (if timeframe known) annualized Sharpe Ratio from mark-to-market equity returns."""
    if len(equity_series) < 3:
        return None, None
    returns: list[float] = []
    for i in range(1, len(equity_series)):
        prev = equity_series[i - 1]
        if prev > 0:
            returns.append((equity_series[i] - prev) / prev)
    if len(returns) < 2:
        return None, None
    mean_r = sum(returns) / len(returns)
    var = sum((r - mean_r) ** 2 for r in returns) / (len(returns) - 1)
    std = math.sqrt(var)
    if std <= 1e-12:
        return None, None
    per_bar = round(mean_r / std, 4)
    annualized = round((mean_r / std) * math.sqrt(bars_per_year), 2) if (bars_per_year and bars_per_year > 0) else None
    return per_bar, annualized


def _unrealized_pnl(pos: _SimPosition | None, mark_price: float) -> float:
    if pos is None:
        return 0.0
    if pos.side == "long":
        return pos.qty * (mark_price - pos.entry_price)
    return pos.qty * (pos.entry_price - mark_price)


def simulate_candles(
    candles: list[list[float]],
    *,
    symbol: str = "BTC-USDT-SWAP",
    timeframe: str = "15m",
    position_usdt: float = 100.0,
    risk_per_trade_pct: float = 0.0,
    max_position_pct: float = 10.0,
    leverage: int = 3,
    initial_equity: float = 1000.0,
    fee_rate: float = 0.0005,
    maker_fee_rate: float | None = None,
    taker_fee_rate: float | None = None,
    slippage_bps: float = 2.0,
    min_confidence: int = 0,
    cooldown_bars: int = 0,
    min_rr_ratio: float = 0.0,
    warmup_bars: int = 25,
    close_at_end: bool = True,
    funding_rates: dict[int, float] | None = None,
    signal_fn: Callable[[str, dict, list], dict] | None = None,
    doc_metadata: dict[str, Any] | None = None,
    rules: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run a deterministic single-symbol rules backtest over OHLCV candles.

    candles: list of [timestamp_ms, open, high, low, close, volume]
    """
    if leverage < 1 or leverage > MAX_HARD_LEVERAGE:
        raise BacktestError(f"杠杆需在 1–{MAX_HARD_LEVERAGE} 之间")
    if position_usdt < 1 or initial_equity <= 0:
        raise BacktestError("初始权益与单笔仓位必须为正数")
    if isinstance(risk_per_trade_pct, bool) or not isinstance(risk_per_trade_pct, (int, float)):
        raise BacktestError("risk_per_trade_pct 必须为 [0.0, 5.0] 之间的有限数值")
    risk_pct_val = float(risk_per_trade_pct)
    if not math.isfinite(risk_pct_val) or not (0.0 <= risk_pct_val <= 5.0):
        raise BacktestError("risk_per_trade_pct 需在 0.0–5.0 之间")

    from app.strategy_docs import (
        DEFAULT_TREND_EMA_PERIOD,
        DEFAULT_TREND_FILTER,
        DEFAULT_TREND_SLOPE_BARS,
        DEFAULT_TREND_SLOPE_THRESHOLD_PCT,
        DocError,
        normalize_rule_thresholds,
    )

    resolved_rules: dict[str, Any] | None = None
    if rules is not None:
        try:
            resolved_rules = normalize_rule_thresholds(rules)
        except DocError as exc:
            raise BacktestError(str(exc)) from exc

    trend_filter_enabled = (
        bool(resolved_rules.get("trend_filter", DEFAULT_TREND_FILTER))
        if resolved_rules is not None
        else DEFAULT_TREND_FILTER
    )
    trend_ema_period = (
        int(resolved_rules.get("trend_ema_period", DEFAULT_TREND_EMA_PERIOD))
        if resolved_rules is not None
        else DEFAULT_TREND_EMA_PERIOD
    )
    trend_slope_bars = (
        int(resolved_rules.get("trend_slope_bars", DEFAULT_TREND_SLOPE_BARS))
        if resolved_rules is not None
        else DEFAULT_TREND_SLOPE_BARS
    )
    trend_slope_threshold_pct = (
        float(resolved_rules.get("trend_slope_threshold_pct", DEFAULT_TREND_SLOPE_THRESHOLD_PCT))
        if resolved_rules is not None
        else DEFAULT_TREND_SLOPE_THRESHOLD_PCT
    )
    effective_warmup_bars = (
        max(int(warmup_bars), trend_ema_period + max(5, trend_slope_bars))
        if trend_filter_enabled
        else int(warmup_bars)
    )
    indicator_window_size = max(200, trend_ema_period + max(50, trend_slope_bars + 10))

    tf_ms = None
    try:
        tf_ms = timeframe_to_ms(timeframe)
    except BacktestError:
        tf_ms = None

    cleaned, data_quality = _validate_and_clean_candles(candles, timeframe_ms=tf_ms)
    if len(cleaned) <= effective_warmup_bars + 1:
        raise BacktestError(f"历史 K 线数量不足（至少需要 {effective_warmup_bars + 2} 根）")

    taker_rate = float(fee_rate if taker_fee_rate is None else taker_fee_rate)
    maker_rate = float(fee_rate if maker_fee_rate is None else maker_fee_rate)
    slip = max(0.0, float(slippage_bps)) / 10000.0
    if signal_fn is not None:
        strategy_fn = signal_fn
    elif resolved_rules is not None:
        strategy_fn = lambda sym, ind, positions: _rules_engine(sym, ind, positions, rules=resolved_rules)
    else:
        strategy_fn = _rules_engine

    balance = float(initial_equity)  # Realized cash balance (deducts entry fee on open, settles PnL & exit fee on close)
    pos: _SimPosition | None = None
    pending_signal: dict[str, Any] | None = None
    last_open_bar = -10**9

    trades: list[dict[str, Any]] = []
    balance_curve: list[dict[str, Any]] = []
    equity_curve: list[dict[str, Any]] = []
    mtm_close_points: list[tuple[int, float]] = []
    mtm_intrabar_points: list[tuple[int, float]] = []
    rejected: dict[str, int] = {}
    total_funding_pnl = 0.0
    funding_simulated = funding_rates is not None

    def _reject(reason_key: str) -> None:
        rejected[reason_key] = rejected.get(reason_key, 0) + 1

    def _open_pos(side: str, raw_open: float, tp: float, sl: float, ts: int, bar_idx: int) -> None:
        nonlocal balance, pos, last_open_bar
        fill_entry = raw_open * (1.0 + slip) if side == "long" else raw_open * (1.0 - slip)
        if fill_entry <= 0:
            _reject("invalid_entry_price")
            return
        rr = calc_risk_reward_ratio(side, fill_entry, tp, sl)
        if rr is None:
            _reject("invalid_tpsl_direction")
            return
        if min_rr_ratio > 0 and rr < min_rr_ratio:
            _reject("low_rr_ratio")
            return
        if risk_pct_val > 0:
            try:
                notional = float(
                    compute_risk_based_notional(
                        equity=balance,
                        entry_price=fill_entry,
                        sl_price=sl,
                        risk_per_trade_pct=risk_pct_val,
                        leverage=leverage,
                        max_position_pct=max_position_pct,
                    )
                )
            except ValueError:
                _reject("invalid_risk_sizing")
                return
        else:
            notional = min(float(position_usdt), max(0.0, balance) * leverage)
        if notional <= 0:
            _reject("insufficient_equity")
            return
        entry_fee = notional * taker_rate
        qty = notional / fill_entry
        balance -= entry_fee
        pos = _SimPosition(
            side=side,
            entry_price=fill_entry,
            qty=qty,
            entry_notional=notional,
            entry_fee=entry_fee,
            tp_price=tp,
            sl_price=sl,
            open_ts=ts,
            open_bar=bar_idx,
        )
        last_open_bar = bar_idx

    def _close_pos(raw_exit: float, ts: int, reason: str, *, use_maker: bool = False) -> None:
        nonlocal balance, pos
        if pos is None:
            return
        # Apply adverse exit slippage
        fill_exit = raw_exit * (1.0 - slip) if pos.side == "long" else raw_exit * (1.0 + slip)
        exit_notional = pos.qty * fill_exit
        exit_fee = exit_notional * (maker_rate if use_maker else taker_rate)
        if pos.side == "long":
            gross_pnl = pos.qty * (fill_exit - pos.entry_price)
        else:
            gross_pnl = pos.qty * (pos.entry_price - fill_exit)
        total_fee = pos.entry_fee + exit_fee
        net_pnl = gross_pnl - total_fee
        # Entry fee was already deducted from balance on open; now add gross_pnl - exit_fee
        balance += gross_pnl - exit_fee
        trades.append({
            "side": pos.side,
            "open_ts": pos.open_ts,
            "close_ts": ts,
            "entry_price": round(pos.entry_price, 8),
            "exit_price": round(fill_exit, 8),
            "entry_notional": round(pos.entry_notional, 4),
            "exit_notional": round(exit_notional, 4),
            "notional_usdt": round(pos.entry_notional, 2),
            "entry_fee": round(pos.entry_fee, 6),
            "exit_fee": round(exit_fee, 6),
            "fee": round(total_fee, 6),
            "gross_pnl": round(gross_pnl, 6),
            "net_pnl": round(net_pnl, 6),
            "reason": reason,
        })
        pos = None

    # Walk EVERY bar from effective_warmup_bars through len(cleaned) - 1 (inclusive! Fixes BT-01!)
    last_idx = len(cleaned) - 1
    for i in range(effective_warmup_bars, len(cleaned)):
        bar = cleaned[i]
        ts, bar_open, high, low, close, _v = (
            int(bar[0]), float(bar[1]), float(bar[2]), float(bar[3]), float(bar[4]), float(bar[5])
        )

        # 1. Execute any signal queued from bar (i - 1) at THIS bar's open (no lookahead!)
        if pending_signal is not None:
            act = pending_signal.get("action", "hold")
            if act in ("close_long", "close_short") and pos is not None:
                expected_side = "long" if act == "close_long" else "short"
                if pos.side == expected_side:
                    _close_pos(bar_open, ts, "signal_close", use_maker=False)
            elif act in ("long", "short") and pos is None:
                _open_pos(
                    act,
                    bar_open,
                    float(pending_signal["tp_price"]),
                    float(pending_signal["sl_price"]),
                    ts,
                    i,
                )
            pending_signal = None

        # 2. Optional funding settlement if caller provided real historical funding rates
        if pos is not None and funding_rates is not None and ts in funding_rates:
            fr = float(funding_rates[ts])
            notional_at_open = pos.qty * bar_open
            funding_cash = (-notional_at_open * fr) if pos.side == "long" else (notional_at_open * fr)
            balance += funding_cash
            total_funding_pnl += funding_cash

        # 3. Compute intrabar worst-case mark-to-market equity BEFORE TP/SL closes position (BT-02)
        worst_price = low if (pos and pos.side == "long") else (high if (pos and pos.side == "short") else close)
        intrabar_worst_eq = balance + _unrealized_pnl(pos, worst_price)

        # 4. Check TP/SL on THIS bar (including the final bar AND entry bar! Conservative: gap -> SL first)
        if pos is not None:
            if pos.side == "long":
                if bar_open <= pos.sl_price:
                    _close_pos(bar_open, ts, "stop_loss", use_maker=False)
                elif bar_open >= pos.tp_price:
                    _close_pos(bar_open, ts, "take_profit", use_maker=True)
                elif low <= pos.sl_price:
                    _close_pos(pos.sl_price, ts, "stop_loss", use_maker=False)
                elif high >= pos.tp_price:
                    _close_pos(pos.tp_price, ts, "take_profit", use_maker=True)
            else:
                if bar_open >= pos.sl_price:
                    _close_pos(bar_open, ts, "stop_loss", use_maker=False)
                elif bar_open <= pos.tp_price:
                    _close_pos(bar_open, ts, "take_profit", use_maker=True)
                elif high >= pos.sl_price:
                    _close_pos(pos.sl_price, ts, "stop_loss", use_maker=False)
                elif low <= pos.tp_price:
                    _close_pos(pos.tp_price, ts, "take_profit", use_maker=True)

        # 5. Record Balance Curve & Mark-to-Market Equity Curve at bar close (BT-02)
        unrealized = _unrealized_pnl(pos, close)
        mtm_equity = balance + unrealized
        effective_intrabar_low = min(intrabar_worst_eq, mtm_equity)

        balance_curve.append({"ts": ts, "balance": round(balance, 4)})
        equity_curve.append({
            "ts": ts,
            "equity": round(mtm_equity, 4),
            "balance": round(balance, 4),
            "unrealized_pnl": round(unrealized, 4),
            "intrabar_low_equity": round(effective_intrabar_low, 4),
        })
        mtm_close_points.append((ts, mtm_equity))
        mtm_intrabar_points.append((ts, effective_intrabar_low))

        # 6. Decide signal on closed bar i (for execution on bar i + 1 open; never on final bar)
        if i < last_idx:
            window = cleaned[max(0, i - (indicator_window_size - 1)): i + 1]
            if (
                trend_ema_period != DEFAULT_TREND_EMA_PERIOD
                or trend_slope_bars != DEFAULT_TREND_SLOPE_BARS
                or trend_slope_threshold_pct != DEFAULT_TREND_SLOPE_THRESHOLD_PCT
            ):
                indicators = calc_indicators(
                    window,
                    trend_ema_period=trend_ema_period,
                    trend_slope_bars=trend_slope_bars,
                    trend_slope_threshold_pct=trend_slope_threshold_pct,
                )
            else:
                indicators = calc_indicators(window)
            sim_positions = (
                [{"symbol": symbol, "side": pos.side, "contracts": 1.0}]
                if pos is not None
                else []
            )
            signal = strategy_fn(symbol, indicators, sim_positions)
            action = signal.get("action", "hold")
            confidence = int(signal.get("confidence", 0) or 0)

            if action in ("close_long", "close_short") and pos is not None:
                pending_signal = {"action": action}
            elif action in ("long", "short") and pos is None:
                tp = signal.get("tp_price")
                sl = signal.get("sl_price")
                if min_confidence > 0 and confidence < min_confidence:
                    _reject("low_confidence")
                elif cooldown_bars > 0 and (i - last_open_bar) < cooldown_bars:
                    _reject("cooldown")
                elif tp is None or sl is None:
                    _reject("missing_tpsl")
                else:
                    pending_signal = {"action": action, "tp_price": float(tp), "sl_price": float(sl)}

    # 7. After final bar TP/SL has been evaluated, optionally close remaining open position at final close
    open_position_at_end = None
    if pos is not None:
        last_bar = cleaned[-1]
        if close_at_end:
            _close_pos(float(last_bar[4]), int(last_bar[0]), "end_of_test", use_maker=False)
            # Update final curve point to reflect final settled balance
            balance_curve[-1]["balance"] = round(balance, 4)
            equity_curve[-1]["equity"] = round(balance, 4)
            equity_curve[-1]["balance"] = round(balance, 4)
            equity_curve[-1]["unrealized_pnl"] = 0.0
            mtm_close_points[-1] = (int(last_bar[0]), balance)
        else:
            open_position_at_end = {
                "side": pos.side,
                "entry_price": round(pos.entry_price, 8),
                "mark_price": round(float(last_bar[4]), 8),
                "notional_usdt": round(pos.entry_notional, 4),
                "unrealized_pnl": round(_unrealized_pnl(pos, float(last_bar[4])), 4),
                "open_ts": pos.open_ts,
            }

    final_equity = balance + (_unrealized_pnl(pos, float(cleaned[-1][4])) if pos is not None else 0.0)
    wins = [t for t in trades if t["net_pnl"] > 0]
    losses = [t for t in trades if t["net_pnl"] < 0]
    gross_profit = sum(t["net_pnl"] for t in wins)
    gross_loss = abs(sum(t["net_pnl"] for t in losses))
    net_pnl = final_equity - initial_equity
    win_rate = round((len(wins) / len(trades) * 100.0), 2) if trades else 0.0

    # BT-03: Profit Factor MUST be None when gross_loss == 0 (never return dollar profit!)
    profit_factor = round(gross_profit / gross_loss, 4) if gross_loss > 0 else None
    expectancy = round(sum(t["net_pnl"] for t in trades) / len(trades), 4) if trades else None

    close_dd = _compute_drawdown_stats(mtm_close_points)
    intrabar_dd = _compute_drawdown_stats(mtm_intrabar_points)

    bars_per_year = (365.0 * 86_400_000.0 / tf_ms) if tf_ms else None
    per_bar_sharpe, ann_sharpe = _bar_sharpe_ratio([p[1] for p in mtm_close_points], bars_per_year=bars_per_year)

    # Build K-line preview & trade markers for KlineLite
    preview_offset = max(0, len(cleaned) - 300)
    candles_preview = [
        [int(c[0]), float(c[1]), float(c[2]), float(c[3]), float(c[4]), float(c[5])]
        for c in cleaned[preview_offset:]
    ]
    ts_to_idx = {c[0]: idx for idx, c in enumerate(candles_preview)}
    markers: list[dict[str, Any]] = []
    for t in trades:
        open_idx = ts_to_idx.get(t["open_ts"])
        if open_idx is not None:
            markers.append({
                "index": open_idx,
                "label": "开多" if t["side"] == "long" else "开空",
                "color": "#1f8a5b" if t["side"] == "long" else "#c93b4b",
                "position": "below" if t["side"] == "long" else "above",
            })
        close_idx = ts_to_idx.get(t["close_ts"])
        if close_idx is not None:
            markers.append({
                "index": close_idx,
                "label": "止盈" if t["reason"] == "take_profit" else ("止损" if t["reason"] == "stop_loss" else "平仓"),
                "color": "#0066cc",
                "position": "above" if t["side"] == "long" else "below",
            })

    engine_notice = ""
    if doc_metadata and str(doc_metadata.get("mode", "")).lower() == "ai":
        engine_notice = "当前策略文档声明为 AI 模式；离线回测仅使用其参数并运行确定性规则引擎（rules），未调用收费 AI API。"

    return {
        "symbol": symbol,
        "timeframe": timeframe,
        "engine_mode": "rules",
        "engine_notice": engine_notice,
        "doc_metadata": doc_metadata or {},
        "execution_model": {
            "decision_timing": "bar_close",
            "fill_timing": "next_bar_open",
            "intrabar_tie_breaker": "stop_loss_first",
            "gap_handling": "fill_at_bar_open",
            "warmup_bars": effective_warmup_bars,
            "maker_fee_rate": maker_rate,
            "taker_fee_rate": taker_rate,
            "slippage_bps": slippage_bps,
            "funding_simulated": funding_simulated,
        },
        "data_quality": data_quality,
        "bars_tested": len(cleaned),
        "initial_equity": round(initial_equity, 2),
        "final_balance": round(balance, 4),
        "final_equity": round(final_equity, 4),
        "net_pnl": round(net_pnl, 4),
        "gross_profit": round(gross_profit, 4),
        "gross_loss": round(gross_loss, 4),
        "funding_pnl": round(total_funding_pnl, 4) if funding_simulated else None,
        "funding_simulated": funding_simulated,
        "return_pct": round((net_pnl / initial_equity) * 100.0, 2),
        "total_trades": len(trades),
        "win_trades": len(wins),
        "loss_trades": len(losses),
        "win_rate_pct": win_rate,
        "profit_factor": profit_factor,
        "expectancy": expectancy,
        "max_drawdown_pct": close_dd["max_drawdown_pct"],
        "max_drawdown_peak_ts": close_dd["peak_ts"],
        "max_drawdown_trough_ts": close_dd["trough_ts"],
        "max_drawdown_recovery_ts": close_dd["recovery_ts"],
        "intrabar_max_drawdown_pct": intrabar_dd["max_drawdown_pct"],
        "sharpe_ratio": per_bar_sharpe,
        "annualized_sharpe_ratio": ann_sharpe,
        "sharpe_basis": "per_bar_mtm_equity_returns",
        "open_position_at_end": open_position_at_end,
        "rejected_counts": rejected,
        "trades": trades[-100:],
        "balance_curve": balance_curve[-200:],
        "equity_curve": equity_curve[-200:],
        "candles_preview": candles_preview,
        "markers": markers,
        "assumptions": list(BACKTEST_ASSUMPTIONS),
    }


def timeframe_to_ms(timeframe: str) -> int:
    mapping = {
        "1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000,
        "30m": 1_800_000, "1h": 3_600_000, "2h": 7_200_000, "4h": 14_400_000,
        "6h": 21_600_000, "12h": 43_200_000, "1d": 86_400_000,
    }
    if timeframe not in mapping:
        raise BacktestError(f"不支持的回测周期: {timeframe}")
    return mapping[timeframe]


def _parse_date_ms(date_str: str, end_of_day: bool = False) -> int:
    from datetime import datetime, timedelta, timezone
    try:
        dt = datetime.strptime(date_str.strip(), "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        raise BacktestError(f"日期格式无效: {date_str}（应为 YYYY-MM-DD）")
    # Convert Beijing calendar day to UTC ms
    dt = dt - timedelta(hours=8)
    if end_of_day:
        dt = dt + timedelta(days=1) - timedelta(milliseconds=1)
    return int(dt.timestamp() * 1000)


def ensure_cached_candles(
    db,
    *,
    exchange: str,
    symbol: str,
    timeframe: str,
    start_date: str,
    end_date: str,
    max_bars: int = 2000,
) -> list[list[float]]:
    """Load historical OHLCV for [start_date, end_date] using SQLite CandleCache + paginated public fetch."""
    from app.models import CandleCache
    from app.venues import fetch_public_ohlcv_venue, normalize_exchange

    ex = normalize_exchange(exchange)
    tf_ms = timeframe_to_ms(timeframe)
    start_ms = _parse_date_ms(start_date, end_of_day=False)
    end_ms = _parse_date_ms(end_date, end_of_day=True)
    if end_ms <= start_ms:
        raise BacktestError("结束日期必须晚于或等于开始日期")

    def _read_cache() -> list[list[float]]:
        rows = (
            db.query(CandleCache)
            .filter(
                CandleCache.exchange == ex,
                CandleCache.symbol == symbol,
                CandleCache.timeframe == timeframe,
                CandleCache.ts >= start_ms,
                CandleCache.ts <= end_ms,
            )
            .order_by(CandleCache.ts.asc())
            .all()
        )
        return [[r.ts, r.o, r.h, r.l, r.c, r.v] for r in rows]

    cached = _read_cache()
    expected_bars = max(1, (end_ms - start_ms) // tf_ms)
    if len(cached) >= min(expected_bars, max_bars) * 0.9:
        return cached[:max_bars]

    # Paginate missing range from public venue endpoint
    cursor = start_ms
    pages = 0
    existing_ts = {c[0] for c in cached}
    while cursor < end_ms and pages < 20 and len(existing_ts) < max_bars:
        pages += 1
        batch = fetch_public_ohlcv_venue(ex, symbol, timeframe=timeframe, limit=200, since=cursor)
        if not batch:
            break
        added_any = False
        max_ts = cursor
        for bar in batch:
            ts = int(bar[0])
            if ts > max_ts:
                max_ts = ts
            if ts < start_ms or ts > end_ms or ts in existing_ts:
                continue
            existing_ts.add(ts)
            db.add(CandleCache(
                exchange=ex, symbol=symbol, timeframe=timeframe,
                ts=ts, o=float(bar[1]), h=float(bar[2]),
                l=float(bar[3]), c=float(bar[4]), v=float(bar[5]),
            ))
            added_any = True
        if added_any:
            db.commit()
        if max_ts <= cursor or len(batch) < 2:
            break
        cursor = max_ts + tf_ms

    return _read_cache()[:max_bars]


def run_symbol_backtest(
    *,
    exchange: str = "okx",
    symbol: str = "BTC-USDT-SWAP",
    timeframe: str = "15m",
    limit: int = 300,
    start_date: str = "",
    end_date: str = "",
    db=None,
    doc_slug: str = "",
    position_usdt: float = 100.0,
    risk_per_trade_pct: float | None = None,
    max_position_pct: float = 10.0,
    leverage: int = 3,
    initial_equity: float = 1000.0,
    fee_rate: float = 0.0005,
    maker_fee_rate: float | None = None,
    taker_fee_rate: float | None = None,
    slippage_bps: float = 2.0,
    min_confidence: int = 0,
    cooldown_bars: int = 0,
    min_rr_ratio: float = 0.0,
    rules: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Fetch public OHLCV candles (with optional date range + CandleCache) and run simulate_candles."""
    from app.venues import fetch_public_ohlcv_venue, normalize_exchange

    ex = normalize_exchange(exchange)
    doc_meta: dict[str, Any] = {}
    doc_rules: dict[str, Any] | None = None
    doc_risk_pct: float = 0.0
    if doc_slug:
        try:
            from app.strategy_docs import load_doc
            doc = load_doc(doc_slug)
            doc_rules = dict(doc.rules)
            doc_risk_pct = float(getattr(doc, "risk_per_trade_pct", 0.0) or 0.0)
            doc_meta = {
                "slug": doc.slug,
                "name": doc.name,
                "version": doc.version,
                "mode": doc.mode,
                "sha256": doc.sha256,
                "rules": dict(doc.rules),
            }
        except Exception:
            doc_meta = {"slug": doc_slug}

    effective_rules = rules if rules is not None else doc_rules
    effective_risk_pct = doc_risk_pct if risk_per_trade_pct is None else risk_per_trade_pct

    if start_date and end_date and db is not None:
        candles = ensure_cached_candles(
            db, exchange=ex, symbol=symbol, timeframe=timeframe,
            start_date=start_date, end_date=end_date,
        )
    else:
        min_fetch = 60
        if isinstance(effective_rules, dict) and effective_rules.get("trend_filter") is True:
            raw_ema = effective_rules.get("trend_ema_period", 50)
            raw_slope_bars = effective_rules.get("trend_slope_bars", 5)
            ema_p = raw_ema if isinstance(raw_ema, int) and not isinstance(raw_ema, bool) else 50
            slope_b = raw_slope_bars if isinstance(raw_slope_bars, int) and not isinstance(raw_slope_bars, bool) else 5
            min_fetch = max(min_fetch, ema_p + max(5, slope_b) + 5)
        capped_limit = max(min_fetch, min(1000, int(limit)))
        candles = fetch_public_ohlcv_venue(ex, symbol, timeframe=timeframe, limit=capped_limit)
    if not candles:
        raise BacktestError(f"无法获取 {ex.upper()} {symbol} ({timeframe}) 公共历史 K 线，请检查网络或代理设置")
    result = simulate_candles(
        candles,
        symbol=symbol,
        timeframe=timeframe,
        position_usdt=position_usdt,
        risk_per_trade_pct=effective_risk_pct,
        max_position_pct=max_position_pct,
        leverage=leverage,
        initial_equity=initial_equity,
        fee_rate=fee_rate,
        maker_fee_rate=maker_fee_rate,
        taker_fee_rate=taker_fee_rate,
        slippage_bps=slippage_bps,
        min_confidence=min_confidence,
        cooldown_bars=cooldown_bars,
        min_rr_ratio=min_rr_ratio,
        doc_metadata=doc_meta,
        rules=effective_rules,
    )
    result["exchange"] = ex
    result["timeframe"] = timeframe
    if start_date and end_date:
        result["date_range"] = f"{start_date} ~ {end_date}"
    return result
