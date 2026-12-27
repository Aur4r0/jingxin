"""Risk control center, emergency stop/close, preflight check, and decision trace routes."""

from __future__ import annotations

from typing import Literal, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.engine import update_strategy_job
from app.models import Strategy, StrategyLog, SystemConfig, get_db
from app.risk.emergency_service import EmergencyScope, EmergencyService
from app.risk.preflight import run_preflight_check
from app.risk_overview import build_risk_overview
from app.time_utils import to_beijing_str

router = APIRouter(prefix="/api/risk", tags=["risk"])


class EmergencyPauseRequest(BaseModel):
    exchanges: list[str] = []
    environment: Optional[str] = None
    account_id: Optional[str] = None
    strategy_id: Optional[int] = None
    all_configured_accounts: bool = True
    reason: str = "用户触发紧急暂停"
    idempotency_key: Optional[str] = None


class EmergencyCloseRequest(BaseModel):
    exchanges: list[str] = []
    environment: Optional[str] = None
    account_id: Optional[str] = None
    strategy_id: Optional[int] = None
    all_configured_accounts: bool = False
    reason: str = "用户触发一键全平"
    idempotency_key: Optional[str] = None


class EmergencyResumeRequest(BaseModel):
    exchanges: list[str] = []
    environment: Optional[str] = None
    account_id: Optional[str] = None
    clear_all: bool = False
    reason: str = "用户手动解除紧急停止"


@router.get("/overview")
def api_risk_overview(
    exchange: Optional[str] = None,
    environment: Optional[str] = None,
    account_id: Optional[str] = None,
    aggregate: bool = False,
    db: Session = Depends(get_db),
):
    return build_risk_overview(
        db,
        exchange=exchange,
        environment=environment,
        account_id=account_id,
        aggregate=aggregate,
    )


@router.post("/pause-all")
def api_pause_all_strategies(
    req: Optional[EmergencyPauseRequest] = Body(default=None),
    db: Session = Depends(get_db),
):
    """Persistent emergency pause: blocks new risk-increasing opens and stops matching strategies."""
    cfg = db.query(SystemConfig).first()
    default_env = "demo" if (cfg is None or bool(cfg.okx_simulated)) else "live"
    body = req or EmergencyPauseRequest()
    scope = EmergencyScope(
        exchanges=tuple(body.exchanges or ()),
        environment=body.environment or default_env,
        account_id=body.account_id,
        strategy_id=body.strategy_id,
        all_configured_accounts=body.all_configured_accounts,
    )
    svc = EmergencyService(stop_job_callback=update_strategy_job)
    return svc.pause_trading(db, scope=scope, reason=body.reason, idempotency_key=body.idempotency_key)


@router.post("/resume")
def api_resume_trading(
    req: Optional[EmergencyResumeRequest] = Body(default=None),
    db: Session = Depends(get_db),
):
    """Explicitly clear persistent emergency stop for the requested scope (paused strategies remain disabled until manually re-enabled)."""
    from app.exceptions import ConfigurationError

    body = req or EmergencyResumeRequest()
    svc = EmergencyService(stop_job_callback=update_strategy_job)
    try:
        return svc.resume_trading(
            db,
            exchanges=tuple(body.exchanges or ()),
            environment=body.environment,
            account_id=body.account_id,
            clear_all=bool(body.clear_all),
            reason=body.reason,
        )
    except ConfigurationError as exc:
        raise HTTPException(400, str(exc)) from None


@router.post("/reset-errors/{strategy_id}")
def api_reset_strategy_errors(strategy_id: int, db: Session = Depends(get_db)):
    s = db.query(Strategy).filter(Strategy.id == strategy_id).first()
    if not s:
        raise HTTPException(404, "策略不存在")
    s.consecutive_errors = 0
    s.last_error_reason = ""
    db.commit()
    return {"ok": True, "message": f"已重置策略「{s.name}」的连续异常计数"}


@router.post("/close-all")
def api_close_all_positions(
    req: Optional[EmergencyCloseRequest] = Body(default=None),
    db: Session = Depends(get_db),
):
    """Emergency kill-switch: persistent stop -> cancel entry orders -> reduce-only close -> verify flat -> cancel TP/SL."""
    cfg = db.query(SystemConfig).first()
    default_env = "demo" if (cfg is None or bool(cfg.okx_simulated)) else "live"
    body = req or EmergencyCloseRequest()

    # Default explicit scope to current OKX environment if caller provided no body (backward compatible)
    exchanges = tuple(body.exchanges) if body.exchanges else (("okx",) if not body.all_configured_accounts else ())
    scope = EmergencyScope(
        exchanges=exchanges,
        environment=body.environment or default_env,
        account_id=body.account_id,
        strategy_id=body.strategy_id,
        all_configured_accounts=body.all_configured_accounts,
    )
    svc = EmergencyService(stop_job_callback=update_strategy_job)
    return svc.close_all_positions(db, scope=scope, reason=body.reason, idempotency_key=body.idempotency_key)


@router.get("/preflight")
def api_preflight_check(
    exchange: Literal["okx", "binance", "bybit"] = "okx",
    environment: Literal["demo", "live"] = "live",
    strategy_id: Optional[int] = None,
    db: Session = Depends(get_db),
):
    """Read-only preflight health check before enabling live auto-trading."""
    strategy = None
    symbols: list[str] = []
    if strategy_id is not None:
        strategy = db.query(Strategy).filter(Strategy.id == strategy_id).first()
        if not strategy:
            raise HTTPException(404, "策略不存在")
        exchange = getattr(strategy, "exchange", exchange) or exchange
        symbols = list(strategy.symbols or [])
    return run_preflight_check(
        db,
        exchange=exchange,
        environment=environment,
        symbols=symbols,
        strategy=strategy,
    )


@router.get("/decisions")
def api_decision_traces(
    execution_id: Optional[str] = None,
    strategy_id: Optional[int] = None,
    limit: int = Query(30, ge=1, le=200),
    db: Session = Depends(get_db),
):
    """Query decision trace records by execution_id or strategy_id (all sensitive info redacted)."""
    q = db.query(StrategyLog).order_by(StrategyLog.id.desc())
    if execution_id:
        q = q.filter(StrategyLog.execution_id == execution_id.strip())
    if strategy_id is not None:
        q = q.filter(StrategyLog.strategy_id == strategy_id)
    rows = q.limit(limit).all()
    strat_map = {s.id: s.name for s in db.query(Strategy).all()}
    return [
        {
            "id": r.id,
            "execution_id": getattr(r, "execution_id", "") or "",
            "time": to_beijing_str(r.created_at),
            "exchange": getattr(r, "exchange", "LEGACY") or "LEGACY",
            "environment": getattr(r, "environment", "LEGACY") or "LEGACY",
            "strategy_id": r.strategy_id,
            "strategy_name": strat_map.get(r.strategy_id, f"策略 #{r.strategy_id}"),
            "symbol": r.symbol,
            "candle_ts": getattr(r, "candle_ts", None),
            "indicators_summary": getattr(r, "indicators_summary_json", "") or "",
            "action": r.parsed_action or "",
            "confidence": r.parsed_confidence,
            "reasoning": r.parsed_reasoning or "",
            "risk_result": getattr(r, "risk_result", "") or "",
            "execution_status": getattr(r, "execution_status", "") or "",
            "planned_price": getattr(r, "planned_price", None),
            "fill_price": getattr(r, "fill_price", None),
            "planned_quantity": getattr(r, "planned_quantity", None),
            "filled_quantity": getattr(r, "filled_quantity", None),
            "slippage_bps": getattr(r, "slippage_bps", None),
            "fee_usdt": getattr(r, "fee_usdt", None),
            "protection_status": getattr(r, "protection_status", "") or "",
            "order_lifecycle": getattr(r, "order_lifecycle", "") or "",
            "duration_ms": getattr(r, "duration_ms", None),
            "error_message": r.error_message or "",
        }
        for r in rows
    ]
