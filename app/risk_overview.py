"""Account & strategy risk overview aggregation (read-only, scoped, P0-03 & Phase 5.1)."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

from app.accounting.pnl_service import LedgerSyncStatus, compute_today_pnl_for_risk
from app.exceptions import mask_account_id
from app.execution.context import build_execution_context, normalize_environment, normalize_exchange
from app.execution.order_state import OrderState, ProtectionState
from app.models import (
    EquitySnapshot,
    ExecutionIntent,
    Position,
    RiskEvent,
    Strategy,
    StrategyLog,
    SystemConfig,
)
from app.risk.account_limits import account_risk_coordinator
from app.risk.emergency_service import is_emergency_stopped
from app.risk_guard import MAX_HARD_LEVERAGE, is_daily_loss_protection_active
from app.runtime_status import snapshot as runtime_snapshot
from app.time_utils import to_beijing_str, utc_now_naive

STALE_SNAPSHOT_MINUTES = 15


def build_risk_overview(
    db,
    *,
    exchange: str | None = None,
    environment: str | None = None,
    account_id: str | None = None,
    aggregate: bool = False,
) -> dict[str, Any]:
    """Build real-time scoped risk control overview from DB snapshots, positions, fills, and strategies."""
    cfg = db.query(SystemConfig).first()
    ex = normalize_exchange(exchange or "okx")
    env = normalize_environment(environment or ("demo" if (cfg is None or bool(cfg.okx_simulated)) else "live"))
    ctx, _ = build_execution_context(cfg, exchange=ex, environment=env)
    acct = account_id or ctx.account_id
    scope = (ex, env, acct)

    # Latest scoped equity snapshot (fallback to legacy only for display with explicit staleness/scope note)
    snap_q = db.query(EquitySnapshot)
    if not aggregate:
        snap_q = snap_q.filter(
            EquitySnapshot.exchange == ex,
            EquitySnapshot.environment == env,
            EquitySnapshot.account_id == acct,
        )
    latest_snap = snap_q.order_by(EquitySnapshot.timestamp.desc()).first()
    if latest_snap is None and not aggregate:
        # Backward compatibility for pre-v2.1 snapshots stored with LEGACY scope
        latest_snap = (
            db.query(EquitySnapshot)
            .filter(EquitySnapshot.account_id == "LEGACY")
            .order_by(EquitySnapshot.timestamp.desc())
            .first()
        )

    now_utc = utc_now_naive()
    snapshot_age_min = (
        (now_utc - latest_snap.timestamp).total_seconds() / 60.0
        if latest_snap and latest_snap.timestamp
        else None
    )
    snapshot_stale = snapshot_age_min is None or snapshot_age_min > STALE_SNAPSHOT_MINUTES

    equity = float(latest_snap.total_equity) if latest_snap and latest_snap.total_equity else None
    available = float(latest_snap.available_balance) if latest_snap and latest_snap.available_balance else None

    # Today's scoped PnL using Single Source of Truth backed by persisted LedgerSyncState (v2.1.2 P0-01)
    pnl_summary = compute_today_pnl_for_risk(
        db,
        exchange=ex,
        environment=env,
        account_id=acct,
        now_utc=now_utc,
    )
    today_net_pnl = float(pnl_summary.net_pnl) if pnl_summary.confirmed else None
    today_pnl_pct = (
        round((today_net_pnl / equity) * 100.0, 2)
        if (today_net_pnl is not None and equity and equity > 0)
        else None
    )

    # Scoped positions
    pos_q = db.query(Position)
    if not aggregate:
        pos_q = pos_q.filter(
            (Position.exchange == ex) & (Position.environment == env) & (Position.account_id == acct)
            | (Position.account_id == "LEGACY")
        )
    positions = pos_q.all()
    total_margin = sum(float(p.margin or 0.0) for p in positions)
    total_unrealized = sum(float(p.unrealized_pnl or 0.0) for p in positions)
    total_notional_est = sum(float(p.margin or 0.0) * max(1, int(p.leverage or 1)) for p in positions)
    effective_leverage = round(total_notional_est / equity, 2) if (equity and equity > 0) else None
    margin_usage_pct = round((total_margin / equity) * 100.0, 2) if (equity and equity > 0) else None

    unprotected_pos_count = sum(1 for p in positions if not p.tp_price or not p.sl_price)

    # Execution intents: open entry orders, unknown orders, unprotected intents
    intent_q = db.query(ExecutionIntent)
    if not aggregate:
        intent_q = intent_q.filter(
            ExecutionIntent.exchange == ex,
            ExecutionIntent.environment == env,
            ExecutionIntent.account_id == acct,
        )
    all_intents = intent_q.all()
    pending_entry_orders_count = sum(
        1 for i in all_intents
        if i.action in ("open_long", "open_short")
        and i.order_state in (OrderState.SUBMITTING.value, OrderState.SUBMITTED.value, OrderState.PARTIALLY_FILLED.value)
    )
    unknown_orders_count = sum(1 for i in all_intents if i.order_state == OrderState.UNKNOWN.value)
    unprotected_intents_count = sum(
        1 for i in all_intents
        if i.order_state in (OrderState.FILLED.value, OrderState.PARTIALLY_FILLED.value)
        and i.protection_state in (
            ProtectionState.UNPROTECTED.value,
            ProtectionState.FAILED.value,
            ProtectionState.PARTIAL.value,
            ProtectionState.UNKNOWN.value,
        )
    )
    unprotected_count = unprotected_pos_count + unprotected_intents_count
    reserved_notional = float(account_risk_coordinator.reserved_notional(scope))

    concentration = []
    for p in positions:
        notional = float(p.margin or 0.0) * max(1, int(p.leverage or 1))
        share = round((notional / total_notional_est) * 100.0, 1) if total_notional_est > 0 else 0.0
        concentration.append({
            "exchange": getattr(p, "exchange", "LEGACY") or "LEGACY",
            "environment": getattr(p, "environment", "LEGACY") or "LEGACY",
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
    max_consecutive_errors_seen = max(
        (int(getattr(s, "consecutive_errors", 0) or 0) for s in strategies),
        default=0,
    )
    strategy_guards = [
        {
            "id": s.id,
            "name": s.name,
            "exchange": getattr(s, "exchange", "okx") or "okx",
            "execution_environment": getattr(s, "execution_environment", "demo") or "demo",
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
            "last_error_reason": getattr(s, "last_error_reason", "") or "",
            "last_error_at": to_beijing_str(getattr(s, "last_error_at", None)),
        }
        for s in strategies
    ]

    # Emergency stop status
    emergency_stopped, emergency_reason = is_emergency_stopped(
        db, exchange=ex, environment=env, account_id=acct
    )

    # Recent risk alerts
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
            "time": to_beijing_str(lg.created_at),
            "strategy_name": strat_names.get(lg.strategy_id, f"策略 #{lg.strategy_id}"),
            "symbol": lg.symbol,
            "action": lg.parsed_action or "—",
            "execution_status": getattr(lg, "execution_status", "") or "—",
            "message": lg.error_message,
        }
        for lg in recent_alerts
    ]

    # Last reconciliation event
    last_reconcile = (
        db.query(RiskEvent)
        .filter(RiskEvent.event_type == "reconciliation")
        .order_by(RiskEvent.created_at.desc())
        .first()
    )

    # Explicit overall risk health status (never fakes unknown as 0/normal)
    if emergency_stopped:
        health_status = "CIRCUIT_BROKEN"
        health_label = "已熔断（紧急停止中）"
    elif unknown_orders_count > 0 or unprotected_count > 0:
        health_status = "MANUAL_REQUIRED"
        health_label = "需要人工处理"
    elif tripped_count > 0:
        health_status = "CIRCUIT_BROKEN"
        health_label = "策略已熔断"
    elif not pnl_summary.confirmed:
        if pnl_summary.data_status == LedgerSyncStatus.STALE.value:
            health_status = "STALE"
            health_label = "账本数据过期"
        else:
            health_status = "UNKNOWN"
            health_label = f"账本不可信 ({pnl_summary.data_status})"
    elif equity is None:
        health_status = "UNKNOWN"
        health_label = "数据未知"
    elif snapshot_stale:
        health_status = "STALE"
        health_label = "数据过期"
    elif max_consecutive_errors_seen > 0:
        health_status = "WARNING"
        health_label = "警告"
    else:
        health_status = "NORMAL"
        health_label = "正常"

    daily_loss_enabled_count = sum(
        1 for s in strategies
        if s.enabled
        and (getattr(s, "exchange", "okx") or "okx").strip().lower() == ex
        and (getattr(s, "execution_environment", "demo") or "demo").strip().lower() == env
        and is_daily_loss_protection_active(s, environment=env)[0]
    )
    daily_loss_blocking_active = daily_loss_enabled_count > 0 and not pnl_summary.confirmed

    return {
        "exchange": ex,
        "environment": env,
        "account_id_masked": mask_account_id(acct),
        "aggregate_view": aggregate,
        "cutoff_timezone": "UTC",
        "health_status": health_status,
        "health_label": health_label,
        "data_validity": "STALE" if snapshot_stale else ("UNKNOWN" if not pnl_summary.confirmed else "VALID"),
        "hard_leverage_cap": MAX_HARD_LEVERAGE,
        "equity": round(equity, 2) if equity is not None else 0.0,
        "equity_known": equity is not None,
        "available": round(available, 2) if available is not None else 0.0,
        "snapshot_time": to_beijing_str(latest_snap.timestamp if latest_snap else None),
        "today_net_pnl": round(today_net_pnl, 4) if today_net_pnl is not None else 0.0,
        "today_pnl_confirmed": pnl_summary.confirmed,
        "today_pnl_status": pnl_summary.data_status,
        "ledger_sync_status": pnl_summary.sync_status,
        "ledger_sync_state": pnl_summary.ledger_sync_state,
        "daily_loss_protection_enabled_count": daily_loss_enabled_count,
        "daily_loss_blocking_active": daily_loss_blocking_active,
        "today_pnl_unknown_reason": pnl_summary.unknown_reason,
        "today_pnl_pct": today_pnl_pct if today_pnl_pct is not None else 0.0,
        "open_positions_count": len(positions),
        "pending_entry_orders_count": pending_entry_orders_count,
        "reserved_notional_usdt": round(reserved_notional, 2),
        "unknown_orders_count": unknown_orders_count,
        "unprotected_positions_count": unprotected_count,
        "total_margin": round(total_margin, 2),
        "margin_usage_pct": margin_usage_pct if margin_usage_pct is not None else 0.0,
        "total_notional_est": round(total_notional_est, 2),
        "effective_leverage": effective_leverage if effective_leverage is not None else 0.0,
        "total_unrealized_pnl": round(total_unrealized, 2),
        "enabled_strategies_count": enabled_count,
        "total_strategies_count": len(strategies),
        "tripped_strategies_count": tripped_count,
        "max_consecutive_errors_seen": max_consecutive_errors_seen,
        "emergency_stop_active": emergency_stopped,
        "emergency_stop_reason": emergency_reason,
        "last_reconciliation": {
            "time": to_beijing_str(last_reconcile.created_at) if last_reconcile else "—",
            "message": last_reconcile.message if last_reconcile else "尚无对账记录",
        },
        "concentration": concentration,
        "strategy_guards": strategy_guards,
        "recent_alerts": alerts_out,
    }
