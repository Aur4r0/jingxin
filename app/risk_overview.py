"""Account & strategy risk overview aggregation (read-only, scoped, P0-03 & Phase 5.1)."""

from __future__ import annotations

import math
from datetime import timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import or_

from app.accounting.pnl_service import LedgerSyncStatus, compute_today_pnl_for_risk
from app.exceptions import ConfigurationError, mask_account_id
from app.execution.context import (
    build_execution_context,
    normalize_environment,
    normalize_exchange,
    resolve_strategy_environment,
)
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
from app.runtime_status import evaluate_positions_pnl_trust, snapshot as runtime_snapshot
from app.time_utils import to_beijing_str, utc_now_naive

STALE_SNAPSHOT_MINUTES = 15


def _safe_finite_float(value, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        v = float(value)
        return v if math.isfinite(v) else default
    except (TypeError, ValueError):
        return default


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

    # Latest scoped equity snapshot (strictly same scope; aggregate never uses single-account equity as cross-account denominator)
    snap_q = db.query(EquitySnapshot)
    if not aggregate:
        snap_q = snap_q.filter(
            EquitySnapshot.exchange == ex,
            EquitySnapshot.environment == env,
            EquitySnapshot.account_id == acct,
        )
        latest_snap = snap_q.order_by(EquitySnapshot.timestamp.desc()).first()
    else:
        latest_snap = None

    now_utc = utc_now_naive()
    snapshot_age_min = (
        (now_utc - latest_snap.timestamp).total_seconds() / 60.0
        if latest_snap and latest_snap.timestamp
        else None
    )
    snapshot_stale = snapshot_age_min is None or snapshot_age_min > STALE_SNAPSHOT_MINUTES

    raw_eq = _safe_finite_float(latest_snap.total_equity, 0.0) if (latest_snap and latest_snap.total_equity is not None) else None
    equity = raw_eq if (raw_eq is not None and raw_eq > 0 and not aggregate) else None
    available = _safe_finite_float(latest_snap.available_balance, 0.0) if (latest_snap and latest_snap.available_balance is not None and not aggregate) else None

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

    # Scoped positions (strictly isolated to requested exchange/environment/account_id; never claim cross-env LEGACY)
    pos_q = db.query(Position)
    if not aggregate:
        pos_q = pos_q.filter(
            Position.exchange == ex,
            Position.environment == env,
            Position.account_id == acct,
        )
    raw_positions = pos_q.all()
    pnl_trust = evaluate_positions_pnl_trust(raw_positions, db=db, scope=None if aggregate else scope)
    # Filter both scoped and aggregate display metrics strictly by source trustworthiness
    positions = [
        p for p in raw_positions
        if pnl_trust["per_position"].get(id(p), {}).get("source_trusted")
    ]
    untrusted_positions_count = len(raw_positions) - len(positions)
    positions_source_confirmed = bool(pnl_trust["source_confirmed"])
    positions_source_status = pnl_trust["source_status"]
    # When aggregate is incomplete (PARTIAL), keep valid individual rows but do NOT report incomplete sums or 100% shares
    totals_complete = positions_source_confirmed
    total_margin = sum(_safe_finite_float(p.margin, 0.0) for p in positions) if totals_complete else 0.0
    total_unrealized = (
        sum(
            _safe_finite_float(p.unrealized_pnl, 0.0)
            for p in positions
            if pnl_trust["per_position"].get(id(p), {}).get("known")
        )
        if pnl_trust["known"]
        else 0.0
    )
    total_unrealized_pnl_known = pnl_trust["known"]
    total_unrealized_pnl_status = pnl_trust["status"]
    total_notional_est = (
        sum(_safe_finite_float(p.margin, 0.0) * max(1, int(_safe_finite_float(p.leverage, 1.0) or 1)) for p in positions)
        if totals_complete
        else 0.0
    )
    effective_leverage = round(total_notional_est / equity, 2) if (equity and equity > 0 and not snapshot_stale) else None
    margin_usage_pct = round((total_margin / equity) * 100.0, 2) if (equity and equity > 0 and not snapshot_stale) else None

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
        p_margin = _safe_finite_float(p.margin, 0.0)
        p_lev = max(1, int(_safe_finite_float(p.leverage, 1.0) or 1))
        notional = p_margin * p_lev
        share = round((notional / total_notional_est) * 100.0, 1) if (totals_complete and total_notional_est > 0) else 0.0
        p_trust = pnl_trust["per_position"].get(id(p), {"source_trusted": False, "source_status": "UNKNOWN", "known": False, "status": "UNKNOWN"})
        p_pnl_val = _safe_finite_float(p.unrealized_pnl, 0.0) if p_trust["known"] else 0.0
        concentration.append({
            "exchange": getattr(p, "exchange", "LEGACY") or "LEGACY",
            "environment": getattr(p, "environment", "LEGACY") or "LEGACY",
            "symbol": p.symbol,
            "side": p.side,
            "size": _safe_finite_float(p.size, 0.0),
            "leverage": p_lev,
            "margin": round(p_margin, 2),
            "notional_est": round(notional, 2),
            "share_pct": share,
            "source_trusted": bool(p_trust.get("source_trusted")),
            "source_status": p_trust.get("source_status", "UNKNOWN"),
            "unrealized_pnl": round(p_pnl_val, 2),
            "unrealized_pnl_known": bool(p_trust["known"]),
            "unrealized_pnl_status": p_trust["status"],
            "has_tpsl": bool(p.tp_price and p.sl_price),
        })
    concentration.sort(key=lambda x: x["notional_est"], reverse=True)

    # Strategies & circuit breaker status (scoped for single-scope health; global counts exposed separately)
    strategies = db.query(Strategy).order_by(Strategy.id.desc()).all()

    def _declared_strategy_env(strat) -> str:
        raw = str(getattr(strat, "execution_environment", "") or "").strip().lower()
        if not raw:
            return "unknown"
        try:
            return normalize_environment(raw)
        except ConfigurationError:
            return "unknown"

    def _resolved_strategy_env(strat) -> str:
        try:
            return resolve_strategy_environment(strat, cfg)
        except ConfigurationError:
            return "unknown"

    strategy_guards = []
    unknown_environment_strategies_count = 0
    for s in strategies:
        s_ex = (getattr(s, "exchange", "okx") or "okx").strip().lower()
        s_env_display = _declared_strategy_env(s)
        s_env_resolved = _resolved_strategy_env(s)
        if s_env_display == "unknown":
            unknown_environment_strategies_count += 1
        dl_active, dl_reason = is_daily_loss_protection_active(
            s,
            environment=s_env_resolved if s_env_resolved in ("demo", "live") else "",
        )
        strategy_guards.append({
            "id": s.id,
            "name": s.name,
            "exchange": s_ex,
            "execution_environment": s_env_display,
            "resolved_execution_environment": s_env_resolved,
            "enabled": bool(s.enabled),
            "mode": "AI" if (s.use_ai is None or s.use_ai) else "规则",
            "timeframe": getattr(s, "timeframe", "15m") or "15m",
            "position_usdt": _safe_finite_float(s.position_usdt, 100.0),
            "leverage": max(1, int(_safe_finite_float(s.leverage, 1.0) or 1)),
            "min_confidence": int(_safe_finite_float(getattr(s, "min_confidence", 0), 0.0)),
            "cooldown_minutes": int(_safe_finite_float(getattr(s, "cooldown_minutes", 0), 0.0)),
            "max_open_positions": int(_safe_finite_float(getattr(s, "max_open_positions", 0), 0.0)),
            "max_daily_loss_pct": _safe_finite_float(getattr(s, "max_daily_loss_pct", 0.0), 0.0),
            "daily_loss_protection_enabled": getattr(s, "daily_loss_protection_enabled", None),
            "daily_loss_protection_active": dl_active,
            "daily_loss_protection_note": dl_reason,
            "min_rr_ratio": _safe_finite_float(getattr(s, "min_rr_ratio", 0.0), 0.0),
            "consecutive_errors": int(_safe_finite_float(getattr(s, "consecutive_errors", 0), 0.0)),
            "max_consecutive_errors": max(1, int(_safe_finite_float(getattr(s, "max_consecutive_errors", 5), 5.0))),
            "last_error_reason": getattr(s, "last_error_reason", "") or "",
            "last_error_at": to_beijing_str(getattr(s, "last_error_at", None)),
        })

    scoped_guards = (
        strategy_guards
        if aggregate
        else [
            g for g in strategy_guards
            if g["exchange"] == ex
            and (
                g["execution_environment"] == env
                or (g["execution_environment"] == "unknown" and g["resolved_execution_environment"] == "live" and env == "live")
            )
        ]
    )
    enabled_count = sum(1 for g in scoped_guards if g["enabled"])
    tripped_count = sum(1 for g in scoped_guards if g["consecutive_errors"] >= g["max_consecutive_errors"])
    global_tripped_count = sum(1 for g in strategy_guards if g["consecutive_errors"] >= g["max_consecutive_errors"])
    max_consecutive_errors_seen = max((g["consecutive_errors"] for g in scoped_guards), default=0)

    # Emergency stop status
    emergency_stopped, emergency_reason = is_emergency_stopped(
        db, exchange=ex, environment=env, account_id=acct
    )

    # Recent risk alerts (scoped in single-scope mode; expose global count separately)
    # Exclude normal pagination continuation (FILL_SYNC_PENDING / PENDING) from risk alerts
    alerts_q = db.query(StrategyLog).filter(
        StrategyLog.error_message != "",
        or_(StrategyLog.execution_status.is_(None), StrategyLog.execution_status != "PENDING"),
        or_(StrategyLog.risk_result.is_(None), StrategyLog.risk_result != "FILL_SYNC_PENDING"),
    )
    global_recent_alerts_count = alerts_q.count()
    if not aggregate:
        alerts_q = alerts_q.filter(
            StrategyLog.exchange == ex,
            StrategyLog.environment == env,
            StrategyLog.account_id == acct,
        )
    recent_alerts = alerts_q.order_by(StrategyLog.created_at.desc()).limit(15).all()
    strat_names = {s.id: s.name for s in strategies}
    alerts_out = []
    for lg in recent_alerts:
        exec_status = (getattr(lg, "execution_status", "") or "").strip().upper()
        risk_res = (getattr(lg, "risk_result", "") or "").strip().upper()
        is_critical = exec_status in ("PROTECTION_FAILED", "UNKNOWN")
        severity = (
            "critical"
            if is_critical
            else ("warning" if exec_status in ("RISK_REJECTED", "DATA_ERROR", "PARTIAL_SUCCESS") else "error")
        )
        severity_label = (
            "保护单失败 · 需人工补挂"
            if exec_status == "PROTECTION_FAILED"
            else ("状态未知 · 需人工核对" if exec_status == "UNKNOWN" else "")
        )
        alerts_out.append({
            "id": lg.id,
            "time": to_beijing_str(lg.created_at),
            "strategy_name": strat_names.get(lg.strategy_id, f"策略 #{lg.strategy_id}"),
            "symbol": lg.symbol,
            "action": lg.parsed_action or "—",
            "execution_status": exec_status or "—",
            "risk_result": risk_res,
            "severity": severity,
            "severity_label": severity_label,
            "needs_manual_attention": is_critical,
            "message": lg.error_message,
        })

    # Last reconciliation event (prefer current scope; fallback to global ALL)
    last_reconcile = None
    last_reconcile_scope = "none"
    if not aggregate:
        last_reconcile = (
            db.query(RiskEvent)
            .filter(
                RiskEvent.event_type == "reconciliation",
                RiskEvent.exchange == ex,
                RiskEvent.environment == env,
                RiskEvent.account_id == acct,
            )
            .order_by(RiskEvent.created_at.desc())
            .first()
        )
        if last_reconcile is not None:
            last_reconcile_scope = "scoped"
        else:
            last_reconcile = (
                db.query(RiskEvent)
                .filter(
                    RiskEvent.event_type == "reconciliation",
                    RiskEvent.account_id == "ALL",
                )
                .order_by(RiskEvent.created_at.desc())
                .first()
            )
            if last_reconcile is not None:
                last_reconcile_scope = "global"
    else:
        last_reconcile = (
            db.query(RiskEvent)
            .filter(RiskEvent.event_type == "reconciliation")
            .order_by(RiskEvent.created_at.desc())
            .first()
        )
        if last_reconcile is not None:
            last_reconcile_scope = "global" if last_reconcile.account_id == "ALL" else "scoped"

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
    elif not positions_source_confirmed:
        if positions_source_status == "SYNC_FAILED":
            health_status = "STALE"
            health_label = "持仓同步失败"
        elif positions_source_status == "STALE":
            health_status = "STALE"
            health_label = "持仓数据过期"
        elif positions_source_status == "SCOPE_MISMATCH":
            health_status = "UNKNOWN"
            health_label = "持仓来源不匹配"
        else:
            health_status = "UNKNOWN"
            health_label = "持仓来源未确认"
    elif max_consecutive_errors_seen > 0:
        health_status = "WARNING"
        health_label = "警告"
    else:
        health_status = "NORMAL"
        health_label = "正常"

    daily_loss_enabled_count = sum(
        1 for g in scoped_guards
        if g["enabled"] and g["daily_loss_protection_active"] is True
    )
    daily_loss_disabled_in_scope = [
        g for g in scoped_guards
        if g["enabled"] and g["daily_loss_protection_active"] is False
    ]
    daily_loss_protection_disabled_count = len(daily_loss_disabled_in_scope)
    daily_loss_protection_disabled_names = [g["name"] for g in daily_loss_disabled_in_scope]
    other_scope_daily_loss_disabled_count = sum(
        1 for g in strategy_guards
        if g["daily_loss_protection_active"] is False
        and g not in daily_loss_disabled_in_scope
    )
    daily_loss_blocking_active = daily_loss_enabled_count > 0 and not pnl_summary.confirmed

    if snapshot_stale or positions_source_status in ("STALE", "SYNC_FAILED"):
        data_validity = "STALE"
    elif not pnl_summary.confirmed or not positions_source_confirmed:
        data_validity = "UNKNOWN"
    else:
        data_validity = "VALID"

    return {
        "exchange": ex,
        "environment": env,
        "account_id_masked": mask_account_id(acct),
        "aggregate_view": aggregate,
        "cutoff_timezone": "UTC",
        "health_status": health_status,
        "health_label": health_label,
        "data_validity": data_validity,
        "hard_leverage_cap": MAX_HARD_LEVERAGE,
        "equity": round(equity, 2) if equity is not None else 0.0,
        "equity_known": equity is not None and not snapshot_stale,
        "available": round(available, 2) if available is not None else 0.0,
        "snapshot_time": to_beijing_str(latest_snap.timestamp if latest_snap else None),
        "today_net_pnl": round(today_net_pnl, 4) if today_net_pnl is not None else 0.0,
        "today_pnl_confirmed": pnl_summary.confirmed,
        "today_pnl_pct_confirmed": bool(pnl_summary.confirmed and equity is not None and equity > 0 and not snapshot_stale),
        "today_pnl_status": pnl_summary.data_status,
        "ledger_sync_status": pnl_summary.sync_status,
        "ledger_sync_state": pnl_summary.ledger_sync_state,
        "daily_loss_protection_enabled_count": daily_loss_enabled_count,
        "daily_loss_protection_disabled_count": daily_loss_protection_disabled_count,
        "daily_loss_protection_disabled_names": daily_loss_protection_disabled_names,
        "other_scope_daily_loss_disabled_count": other_scope_daily_loss_disabled_count,
        "unknown_environment_strategies_count": unknown_environment_strategies_count,
        "daily_loss_blocking_active": daily_loss_blocking_active,
        "today_pnl_unknown_reason": pnl_summary.unknown_reason,
        "today_pnl_pct": today_pnl_pct if today_pnl_pct is not None else 0.0,
        "open_positions_count": len(positions),
        "positions_source_confirmed": positions_source_confirmed,
        "positions_source_status": positions_source_status,
        "untrusted_positions_count": untrusted_positions_count,
        "pending_entry_orders_count": pending_entry_orders_count,
        "reserved_notional_usdt": round(reserved_notional, 2),
        "unknown_orders_count": unknown_orders_count,
        "unprotected_positions_count": unprotected_count,
        "total_margin": round(total_margin, 2),
        "margin_usage_pct": margin_usage_pct if margin_usage_pct is not None else 0.0,
        "total_notional_est": round(total_notional_est, 2),
        "effective_leverage": effective_leverage if effective_leverage is not None else 0.0,
        "total_unrealized_pnl": round(float(total_unrealized), 2),
        "total_unrealized_pnl_known": total_unrealized_pnl_known,
        "total_unrealized_pnl_status": total_unrealized_pnl_status,
        "enabled_strategies_count": enabled_count,
        "total_strategies_count": len(scoped_guards),
        "global_total_strategies_count": len(strategies),
        "tripped_strategies_count": tripped_count,
        "global_tripped_strategies_count": global_tripped_count,
        "max_consecutive_errors_seen": max_consecutive_errors_seen,
        "emergency_stop_active": emergency_stopped,
        "emergency_stop_reason": emergency_reason,
        "last_reconciliation": {
            "time": to_beijing_str(last_reconcile.created_at) if last_reconcile else "—",
            "message": last_reconcile.message if last_reconcile else "尚无对账记录",
            "scope": last_reconcile_scope,
        },
        "concentration": concentration,
        "strategy_guards": strategy_guards,
        "recent_alerts": alerts_out,
        "global_recent_alerts_count": global_recent_alerts_count,
    }
