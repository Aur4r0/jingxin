"""Account & strategy risk overview aggregation (read-only)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from app.models import EquitySnapshot, ExecutionFill, Position, Strategy, StrategyLog, SystemConfig
from app.risk_guard import MAX_HARD_LEVERAGE


def _dec(val: Any) -> Decimal:
    try:
        d = Decimal(str(val))
        return d if d.is_finite() else Decimal("0")
    except (InvalidOperation, ValueError, TypeError):
        return Decimal("0")


def _fmt_bj(dt: datetime | None) -> str:
    if not dt:
        return "—"
    return (dt + timedelta(hours=8)).strftime("%Y-%m-%d %H:%M")


def build_risk_overview(db) -> dict[str, Any]:
    """Build real-time risk control overview from DB snapshots, positions, fills, and strategies."""
    cfg = db.query(SystemConfig).first()
    is_sim = True if cfg is None else bool(cfg.okx_simulated)

    latest_snap = db.query(EquitySnapshot).order_by(EquitySnapshot.timestamp.desc()).first()
    equity = float(latest_snap.total_equity) if latest_snap and latest_snap.total_equity else 0.0
    available = float(latest_snap.available_balance) if latest_snap and latest_snap.available_balance else 0.0

    # Today's realized PnL (UTC day)
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    day_start = now_utc.replace(hour=0, minute=0, second=0, microsecond=0)
    today_fills = db.query(ExecutionFill).filter(ExecutionFill.filled_at >= day_start).all()
    today_realized = Decimal("0")
    today_fees = Decimal("0")
    for f in today_fills:
        if f.realized_pnl not in (None, ""):
            today_realized += _dec(f.realized_pnl)
        if f.fee_signed not in (None, "") and (f.fee_currency or "").upper() == "USDT":
            today_fees += _dec(f.fee_signed)
    today_net_pnl = float(today_realized + today_fees)
    today_pnl_pct = round((today_net_pnl / equity) * 100.0, 2) if equity > 0 else 0.0

    # Positions & exposure
    positions = db.query(Position).all()
    total_margin = sum(float(p.margin or 0.0) for p in positions)
    total_unrealized = sum(float(p.unrealized_pnl or 0.0) for p in positions)
    total_notional_est = sum(float(p.margin or 0.0) * max(1, int(p.leverage or 1)) for p in positions)
    effective_leverage = round(total_notional_est / equity, 2) if equity > 0 else 0.0
    margin_usage_pct = round((total_margin / equity) * 100.0, 2) if equity > 0 else 0.0

    unprotected_count = sum(1 for p in positions if not p.tp_price or not p.sl_price)
    concentration = []
    for p in positions:
        notional = float(p.margin or 0.0) * max(1, int(p.leverage or 1))
        share = round((notional / total_notional_est) * 100.0, 1) if total_notional_est > 0 else 0.0
        concentration.append({
            "symbol": p.symbol,
            "side": p.side,
            "size": p.size,
            "leverage": p.leverage,
            "margin": round(float(p.margin or 0.0), 2),
            "notional_est": round(notional, 2),
            "share_pct": share,
            "unrealized_pnl": round(float(p.unrealized_pnl or 0.0), 2),
            "has_tpsl": bool(p.tp_price and p.sl_price),
        })
    concentration.sort(key=lambda x: x["notional_est"], reverse=True)

    # Strategies & circuit breaker status
    strategies = db.query(Strategy).order_by(Strategy.id.desc()).all()
    enabled_count = sum(1 for s in strategies if s.enabled)
    tripped_count = sum(
        1 for s in strategies
        if int(getattr(s, "consecutive_errors", 0) or 0) >= int(getattr(s, "max_consecutive_errors", 5) or 5)
    )
    strategy_guards = [
        {
            "id": s.id,
            "name": s.name,
            "enabled": bool(s.enabled),
            "mode": "AI" if (s.use_ai is None or s.use_ai) else "规则",
            "timeframe": getattr(s, "timeframe", "15m") or "15m",
            "position_usdt": float(s.position_usdt or 100.0),
            "leverage": int(s.leverage or 1),
            "min_confidence": int(getattr(s, "min_confidence", 0) or 0),
            "cooldown_minutes": int(getattr(s, "cooldown_minutes", 0) or 0),
            "max_open_positions": int(getattr(s, "max_open_positions", 0) or 0),
            "max_daily_loss_pct": float(getattr(s, "max_daily_loss_pct", 0.0) or 0.0),
            "min_rr_ratio": float(getattr(s, "min_rr_ratio", 0.0) or 0.0),
            "consecutive_errors": int(getattr(s, "consecutive_errors", 0) or 0),
            "max_consecutive_errors": int(getattr(s, "max_consecutive_errors", 5) or 5),
        }
        for s in strategies
    ]

    # Recent risk / execution error logs
    recent_alerts = (
        db.query(StrategyLog)
        .filter(StrategyLog.error_message != "")
        .order_by(StrategyLog.created_at.desc())
        .limit(15)
        .all()
    )
    strat_names = {s.id: s.name for s in strategies}
    alerts_out = [
        {
            "id": lg.id,
            "time": _fmt_bj(lg.created_at),
            "strategy_name": strat_names.get(lg.strategy_id, f"策略 #{lg.strategy_id}"),
            "symbol": lg.symbol,
            "action": lg.parsed_action or "—",
            "message": lg.error_message,
        }
        for lg in recent_alerts
    ]

    return {
        "environment": "demo" if is_sim else "live",
        "hard_leverage_cap": MAX_HARD_LEVERAGE,
        "equity": round(equity, 2),
        "available": round(available, 2),
        "snapshot_time": _fmt_bj(latest_snap.timestamp if latest_snap else None),
        "today_net_pnl": round(today_net_pnl, 4),
        "today_pnl_pct": today_pnl_pct,
        "open_positions_count": len(positions),
        "unprotected_positions_count": unprotected_count,
        "total_margin": round(total_margin, 2),
        "margin_usage_pct": margin_usage_pct,
        "total_notional_est": round(total_notional_est, 2),
        "effective_leverage": effective_leverage,
        "total_unrealized_pnl": round(total_unrealized, 2),
        "enabled_strategies_count": enabled_count,
        "total_strategies_count": len(strategies),
        "tripped_strategies_count": tripped_count,
        "concentration": concentration,
        "strategy_guards": strategy_guards,
        "recent_alerts": alerts_out,
    }
