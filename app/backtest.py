"""Deterministic offline backtest engine (rules mode) with explicit assumptions."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from app.engine import _rules_engine
from app.indicators import calc_indicators
from app.risk_guard import MAX_HARD_LEVERAGE, calc_risk_reward_ratio

BACKTEST_ASSUMPTIONS = [
    "收盘决策：仅使用当前及之前已收盘 K 线计算指标，不引入未来函数。",
    "次根开盘成交：信号在下一根 K 线开盘价叠加滑点成交，并按双边费率扣减手续费。",
    "保守撮合：同一根 K 线同时触及止盈与止损时，按先触发止损处理。",
    "范围边界：不模拟资金费率、强平与盘口深度，仅供策略规则与参数研究参考。",
]


class BacktestError(ValueError):
    """Raised when backtest parameters or candle data are invalid."""


@dataclass
class _SimPosition:
    side: str  # "long" | "short"
    entry_price: float
    notional_usdt: float
    tp_price: float
    sl_price: float
    open_ts: int
    open_bar: int


def _max_drawdown_pct(equity_points: list[float]) -> float:
    if not equity_points:
        return 0.0
    peak = equity_points[0]
    max_dd = 0.0
    for eq in equity_points:
        if eq > peak:
            peak = eq
        if peak > 0:
            dd = (peak - eq) / peak * 100.0
            if dd > max_dd:
                max_dd = dd
    return round(max_dd, 2)


def _sharpe_ratio(returns: list[float]) -> float:
    if len(returns) < 2:
        return 0.0
    mean_r = sum(returns) / len(returns)
    var = sum((r - mean_r) ** 2 for r in returns) / (len(returns) - 1)
    std = math.sqrt(var)
    if std <= 0:
        return 0.0
    return round((mean_r / std) * math.sqrt(len(returns)), 2)


def simulate_candles(
    candles: list[list[float]],
    *,
    symbol: str = "BTC-USDT-SWAP",
    position_usdt: float = 100.0,
    leverage: int = 3,
    initial_equity: float = 1000.0,
    fee_rate: float = 0.0005,
    slippage_bps: float = 2.0,
    min_confidence: int = 0,
    cooldown_bars: int = 0,
    min_rr_ratio: float = 0.0,
    warmup_bars: int = 25,
) -> dict[str, Any]:
    """Run a deterministic single-symbol rules backtest over OHLCV candles.

    candles: list of [timestamp_ms, open, high, low, close, volume]
    """
    if leverage < 1 or leverage > MAX_HARD_LEVERAGE:
        raise BacktestError(f"杠杆需在 1–{MAX_HARD_LEVERAGE} 之间")
    if position_usdt < 1 or initial_equity <= 0:
        raise BacktestError("初始权益与单笔仓位必须为正数")
    if not candles or len(candles) <= warmup_bars + 2:
        raise BacktestError(f"历史 K 线数量不足（至少需要 {warmup_bars + 3} 根）")

    equity = float(initial_equity)
    pos: _SimPosition | None = None
    last_open_bar = -10**9
    trades: list[dict[str, Any]] = []
    equity_curve: list[dict[str, Any]] = []
    trade_returns: list[float] = []
    rejected: dict[str, int] = {}

    slip = max(0.0, slippage_bps) / 10000.0

    def _reject(reason_key: str) -> None:
        rejected[reason_key] = rejected.get(reason_key, 0) + 1

    def _close_pos(exit_price: float, ts: int, reason: str) -> None:
        nonlocal equity, pos
        if pos is None:
            return
        fill_exit = exit_price * (1 - slip) if pos.side == "long" else exit_price * (1 + slip)
        if pos.side == "long":
            gross_pnl = pos.notional_usdt * ((fill_exit - pos.entry_price) / pos.entry_price)
        else:
            gross_pnl = pos.notional_usdt * ((pos.entry_price - fill_exit) / pos.entry_price)
        fee = pos.notional_usdt * fee_rate * 2.0
        net_pnl = gross_pnl - fee
        prev_eq = max(equity, 1e-9)
        equity += net_pnl
        trade_returns.append(net_pnl / prev_eq)
        trades.append({
            "side": pos.side,
            "open_ts": pos.open_ts,
            "close_ts": ts,
            "entry_price": round(pos.entry_price, 6),
            "exit_price": round(fill_exit, 6),
            "notional_usdt": round(pos.notional_usdt, 2),
            "fee": round(fee, 4),
            "net_pnl": round(net_pnl, 4),
            "reason": reason,
        })
        pos = None

    # Walk bar-by-bar: decide on bar i close, fill on bar i+1 open
    for i in range(warmup_bars, len(candles) - 1):
        bar = candles[i]
        next_bar = candles[i + 1]
        ts, _o, high, low, close, _v = int(bar[0]), float(bar[1]), float(bar[2]), float(bar[3]), float(bar[4]), float(bar[5])
        next_ts, next_open = int(next_bar[0]), float(next_bar[1])

        # 1. Check intrabar TP/SL on current bar for existing position (conservative: SL first)
        if pos is not None:
            if pos.side == "long":
                if low <= pos.sl_price:
                    _close_pos(pos.sl_price, ts, "stop_loss")
                elif high >= pos.tp_price:
                    _close_pos(pos.tp_price, ts, "take_profit")
            else:
                if high >= pos.sl_price:
                    _close_pos(pos.sl_price, ts, "stop_loss")
                elif low <= pos.tp_price:
                    _close_pos(pos.tp_price, ts, "take_profit")

        # 2. Compute indicators on closed window up to bar i
        window = candles[max(0, i - 199): i + 1]
        indicators = calc_indicators(window)
        sim_positions = (
            [{"symbol": symbol, "side": pos.side, "contracts": 1.0}]
            if pos is not None
            else []
        )
        signal = _rules_engine(symbol, indicators, sim_positions)
        action = signal.get("action", "hold")
        confidence = int(signal.get("confidence", 0) or 0)

        # 3. Act on next bar open
        if action in ("close_long", "close_short") and pos is not None:
            expected_side = "long" if action == "close_long" else "short"
            if pos.side == expected_side:
                _close_pos(next_open, next_ts, "signal_close")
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
                fill_entry = next_open * (1 + slip) if action == "long" else next_open * (1 - slip)
                rr = calc_risk_reward_ratio(action, fill_entry, float(tp), float(sl))
                if rr is None:
                    _reject("invalid_tpsl_direction")
                elif min_rr_ratio > 0 and rr < min_rr_ratio:
                    _reject("low_rr_ratio")
                else:
                    pos = _SimPosition(
                        side=action,
                        entry_price=fill_entry,
                        notional_usdt=min(position_usdt, equity * leverage),
                        tp_price=float(tp),
                        sl_price=float(sl),
                        open_ts=next_ts,
                        open_bar=i + 1,
                    )
                    last_open_bar = i + 1

        equity_curve.append({"ts": ts, "equity": round(equity, 4)})

    # Close any open position at final bar close for complete mark-to-market accounting
    if pos is not None:
        last_bar = candles[-1]
        _close_pos(float(last_bar[4]), int(last_bar[0]), "end_of_test")
        equity_curve.append({"ts": int(last_bar[0]), "equity": round(equity, 4)})

    wins = [t for t in trades if t["net_pnl"] > 0]
    losses = [t for t in trades if t["net_pnl"] <= 0]
    gross_profit = sum(t["net_pnl"] for t in wins)
    gross_loss = abs(sum(t["net_pnl"] for t in losses))
    net_pnl = equity - initial_equity
    win_rate = (len(wins) / len(trades) * 100.0) if trades else 0.0
    profit_factor = round(gross_profit / gross_loss, 2) if gross_loss > 0 else (round(gross_profit, 2) if gross_profit > 0 else 0.0)

    # Build K-line preview & trade markers for KlineLite
    preview_offset = max(0, len(candles) - 300)
    candles_preview = [
        [int(c[0]), float(c[1]), float(c[2]), float(c[3]), float(c[4]), float(c[5])]
        for c in candles[preview_offset:]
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

    return {
        "symbol": symbol,
        "bars_tested": len(candles),
        "initial_equity": round(initial_equity, 2),
        "final_equity": round(equity, 2),
        "net_pnl": round(net_pnl, 4),
        "return_pct": round((net_pnl / initial_equity) * 100.0, 2),
        "total_trades": len(trades),
        "win_trades": len(wins),
        "loss_trades": len(losses),
        "win_rate_pct": round(win_rate, 2),
        "profit_factor": profit_factor,
        "max_drawdown_pct": _max_drawdown_pct([p["equity"] for p in equity_curve]),
        "sharpe_ratio": _sharpe_ratio(trade_returns),
        "rejected_counts": rejected,
        "trades": trades[-100:],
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
    position_usdt: float = 100.0,
    leverage: int = 3,
    initial_equity: float = 1000.0,
    fee_rate: float = 0.0005,
    slippage_bps: float = 2.0,
    min_confidence: int = 0,
    cooldown_bars: int = 0,
    min_rr_ratio: float = 0.0,
) -> dict[str, Any]:
    """Fetch public OHLCV candles (with optional date range + CandleCache) and run simulate_candles."""
    from app.venues import fetch_public_ohlcv_venue, normalize_exchange

    ex = normalize_exchange(exchange)
    if start_date and end_date and db is not None:
        candles = ensure_cached_candles(
            db, exchange=ex, symbol=symbol, timeframe=timeframe,
            start_date=start_date, end_date=end_date,
        )
    else:
        capped_limit = max(60, min(1000, int(limit)))
        candles = fetch_public_ohlcv_venue(ex, symbol, timeframe=timeframe, limit=capped_limit)
    if not candles:
        raise BacktestError(f"无法获取 {ex.upper()} {symbol} ({timeframe}) 公共历史 K 线，请检查网络或代理设置")
    result = simulate_candles(
        candles,
        symbol=symbol,
        position_usdt=position_usdt,
        leverage=leverage,
        initial_equity=initial_equity,
        fee_rate=fee_rate,
        slippage_bps=slippage_bps,
        min_confidence=min_confidence,
        cooldown_bars=cooldown_bars,
        min_rr_ratio=min_rr_ratio,
    )
    result["exchange"] = ex
    result["timeframe"] = timeframe
    if start_date and end_date:
        result["date_range"] = f"{start_date} ~ {end_date}"
    return result
