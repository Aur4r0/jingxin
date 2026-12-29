"""Trading, positions, and logs API routes"""

import json
import math

from fastapi.responses import JSONResponse
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session, defer

from app.models import StrategyLog, Trade, Position, EquitySnapshot, get_db
from app.schemas import (
    StrategyLogOut, TradeOut, PositionOut, EquitySnapshotOut, ManualCloseRequest,
)
from app.engine import sync_positions

router = APIRouter(prefix="/api", tags=["trading"])


def _to_float(value, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _fee_cost(order: dict) -> float:
    fee = _as_dict(_as_dict(order).get("fee"))
    return _to_float(fee.get("cost"), 0.0)


def _safe_optional_float(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _parse_market_snapshot(raw: str | None) -> dict | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        def _reject_non_finite(token: str):
            raise ValueError(f"Non-finite JSON token: {token}")
        parsed = json.loads(raw, parse_constant=_reject_non_finite)
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


# ──────────── Strategy Logs ────────────

@router.get("/logs", response_model=list[StrategyLogOut])
def list_logs(
    strategy_id: int | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
):
    q = (
        db.query(StrategyLog)
        .options(defer(StrategyLog.market_snapshot))
        .order_by(StrategyLog.id.desc())
    )
    if strategy_id:
        q = q.filter(StrategyLog.strategy_id == strategy_id)
    total = q.count()
    logs = q.offset((page - 1) * page_size).limit(page_size).all()
    return logs


@router.get("/logs/count")
def logs_count(strategy_id: int | None = None, db: Session = Depends(get_db)):
    q = db.query(StrategyLog)
    if strategy_id:
        q = q.filter(StrategyLog.strategy_id == strategy_id)
    return {"count": q.count()}


@router.get("/logs/{log_id}/snapshot")
def get_log_market_snapshot(log_id: int, db: Session = Depends(get_db)):
    """Read-only decision market snapshot replay endpoint (empty-safe for legacy logs)."""
    log = db.query(StrategyLog).filter(StrategyLog.id == log_id).first()
    if log is None:
        raise HTTPException(404, "未找到指定的策略日志")

    snapshot = _parse_market_snapshot(getattr(log, "market_snapshot", None))
    return {
        "log_id": log.id,
        "strategy_id": log.strategy_id,
        "symbol": log.symbol,
        "exchange": getattr(log, "exchange", "LEGACY") or "LEGACY",
        "environment": getattr(log, "environment", "LEGACY") or "LEGACY",
        "execution_id": getattr(log, "execution_id", "") or "",
        "execution_status": getattr(log, "execution_status", "") or "",
        "parsed_action": log.parsed_action or "",
        "parsed_confidence": int(log.parsed_confidence or 0),
        "parsed_reasoning": log.parsed_reasoning or "",
        "order_placed": bool(log.order_placed),
        "order_id": log.order_id or "",
        "candle_ts": getattr(log, "candle_ts", None),
        "planned_price": _safe_optional_float(getattr(log, "planned_price", None)),
        "fill_price": _safe_optional_float(getattr(log, "fill_price", None)),
        "created_at": log.created_at.isoformat() if log.created_at else None,
        "has_snapshot": snapshot is not None,
        "snapshot": snapshot,
    }


# ──────────── Trades ────────────

@router.get("/trades", response_model=list[TradeOut])
def list_trades(
    strategy_id: int | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
):
    q = db.query(Trade).order_by(Trade.id.desc())
    if strategy_id:
        q = q.filter(Trade.strategy_id == strategy_id)
    trades = q.offset((page - 1) * page_size).limit(page_size).all()
    return trades


@router.get("/trades/count")
def trades_count(strategy_id: int | None = None, db: Session = Depends(get_db)):
    q = db.query(Trade)
    if strategy_id:
        q = q.filter(Trade.strategy_id == strategy_id)
    return {"count": q.count()}


@router.get("/trades/statistics")
def trade_statistics(period: str = "today", start_date: str = "", end_date: str = "",
                     symbol: str = "", db: Session = Depends(get_db)):
    from app.trade_dashboard import dashboard, public_stats
    try:
        return public_stats(dashboard(db, period, start_date, end_date, symbol))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except RuntimeError:
        raise HTTPException(409, "无法读取模拟盘配置，请检查配套加密密钥") from None


@router.post("/trades/sync-fills")
def sync_fills_now(db: Session = Depends(get_db)):
    from app.fill_ledger import sync_demo_fills
    from app.runtime_status import record
    try:
        result = sync_demo_fills(db)
        record("fills", True, result["message"])
        return result
    except ValueError as exc:
        record("fills", False, str(exc))
        raise HTTPException(409, str(exc)) from None
    except Exception:
        db.rollback()
        message = "成交同步失败，本地历史已保留；请检查模拟盘凭据、网络及接口状态"
        record("fills", False, message)
        raise HTTPException(502, message) from None


# ──────────── Positions ────────────

def _serialize_positions_with_trust(db: Session, positions: list[Position], *, scope=None) -> list[PositionOut]:
    from app.runtime_status import evaluate_positions_pnl_trust

    trust = evaluate_positions_pnl_trust(positions, db=db, scope=scope)
    per_pos = trust.get("per_position") or {}
    out: list[PositionOut] = []
    for p in positions:
        p_trust = per_pos.get(id(p), {})
        out.append(PositionOut(
            id=p.id,
            strategy_id=p.strategy_id,
            symbol=p.symbol,
            side=p.side,
            size=p.size,
            avg_price=p.avg_price,
            unrealized_pnl=p.unrealized_pnl,
            leverage=p.leverage,
            margin=p.margin,
            tp_price=p.tp_price,
            sl_price=p.sl_price,
            exchange=getattr(p, "exchange", "LEGACY") or "LEGACY",
            environment=getattr(p, "environment", "LEGACY") or "LEGACY",
            source_trusted=bool(p_trust.get("source_trusted", False)),
            source_status=p_trust.get("source_status", "UNKNOWN"),
            updated_at=p.updated_at,
        ))
    return out


@router.get("/positions", response_model=list[PositionOut])
def list_positions(
    exchange: str | None = None,
    environment: str | None = None,
    account_id: str | None = None,
    include_legacy: bool | None = None,
    db: Session = Depends(get_db),
):
    from app.execution.context import normalize_environment, normalize_exchange

    q = db.query(Position)
    scoped = any(v is not None and str(v).strip() for v in (exchange, environment, account_id))
    ex = normalize_exchange(exchange) if exchange else None
    env = normalize_environment(environment) if environment else None
    acct = account_id.strip() if account_id else None
    if ex:
        q = q.filter(Position.exchange == ex)
    if env:
        q = q.filter(Position.environment == env)
    if acct:
        q = q.filter(Position.account_id == acct)
    allow_legacy = (not scoped) if include_legacy is None else bool(include_legacy)
    if not allow_legacy:
        q = q.filter(Position.account_id != "LEGACY")
    rows = q.all()
    scope_tuple = (ex, env, acct) if (ex and env and acct) else None
    return _serialize_positions_with_trust(db, rows, scope=scope_tuple)


@router.get("/positions/live", response_model=list[PositionOut])
def list_positions_live(db: Session = Depends(get_db)):
    """Realtime positions for UI: sync from exchange then return latest snapshot."""
    if not sync_positions():
        raise HTTPException(502, "同步失败，原持仓记录已保留；请查看运行状态")
    return _serialize_positions_with_trust(db, db.query(Position).all())


@router.post("/positions/sync")
def sync_positions_now():
    """Manually sync positions from OKX."""
    try:
        if not sync_positions():
            from app.runtime_status import snapshot
            return JSONResponse({"detail": snapshot().get("positions", {}).get("message", "同步失败，原记录已保留")}, status_code=502)
        return {"message": "持仓同步完成，已更新本地记录"}
    except Exception as e:
        raise HTTPException(500, f"同步失败: {str(e)}")


def _norm_pos_side(raw_side) -> str:
    s = str(raw_side or "").strip().lower()
    if s in ("buy", "long"):
        return "long"
    if s in ("sell", "short"):
        return "short"
    return s


@router.post("/positions/close")
def manual_close(data: ManualCloseRequest, db: Session = Depends(get_db)):
    """Manually close a position strictly via bound ExecutionContext + ExchangeAdapter (W-08)."""
    import hashlib
    import json
    from decimal import Decimal
    from app.adapters.base import to_canonical_swap_symbol
    from app.adapters.factory import get_adapter
    from app.decimal_utils import to_decimal
    from app.exceptions import ConfigurationError, OrderUnknownError, redact_sensitive
    from app.execution.context import build_execution_context, normalize_environment, normalize_exchange
    from app.models import ExecutionIntent, RiskEvent, SystemConfig

    # Step 1: Strict input normalization & whitelist validation
    side = str(data.side or "").strip().lower()
    if side not in ("long", "short"):
        raise HTTPException(400, f"无效的持仓方向: {data.side!r}（仅支持 long / short）")

    norm_sym = to_canonical_swap_symbol(data.symbol)
    if not norm_sym:
        raise HTTPException(400, "交易对不能为空")

    # Step 2: Read SystemConfig & freeze scope (Fail-Closed)
    cfg = db.query(SystemConfig).first()
    if cfg is None:
        raise HTTPException(409, "系统配置未初始化，无法执行手动平仓")

    current_rev = int(getattr(cfg, "config_revision", 1) or 1)
    if data.expected_config_revision is not None and int(data.expected_config_revision) != current_rev:
        raise HTTPException(409, "配置已变更，请刷新页面核对环境后重试")

    if data.account_id is not None and str(data.account_id).strip().upper() == "LEGACY":
        raise HTTPException(409, "该持仓为历史未归属记录（LEGACY），请先执行持仓同步确认真实账户归属")

    pos_by_id = None
    if data.position_id is not None:
        pos_by_id = db.query(Position).filter(Position.id == data.position_id).first()
        if pos_by_id is None:
            raise HTTPException(404, "未找到指定的本地持仓记录")

        pos_ex = str(getattr(pos_by_id, "exchange", "") or "").strip().lower()
        pos_env = str(getattr(pos_by_id, "environment", "") or "").strip().lower()
        pos_acct = str(getattr(pos_by_id, "account_id", "") or "").strip()
        if (
            pos_ex in ("", "legacy")
            or pos_env not in ("demo", "live")
            or not pos_acct
            or pos_acct.upper() == "LEGACY"
        ):
            raise HTTPException(409, "该持仓为历史未归属记录（LEGACY），请先执行持仓同步确认真实账户归属")

        if to_canonical_swap_symbol(pos_by_id.symbol) != norm_sym or str(pos_by_id.side or "").strip().lower() != side:
            raise HTTPException(409, "持仓记录与请求的交易对或方向不一致，请刷新页面后重试")

        if data.exchange is not None and str(data.exchange).strip():
            try:
                req_ex = normalize_exchange(data.exchange)
                pos_ex_norm = normalize_exchange(pos_ex)
            except ConfigurationError as exc:
                raise HTTPException(400, str(exc)) from None
            if req_ex != pos_ex_norm:
                raise HTTPException(409, "持仓记录与请求的交易所不一致，请刷新页面后重试")

        if data.environment is not None and str(data.environment).strip():
            try:
                req_env = normalize_environment(data.environment)
                pos_env_norm = normalize_environment(pos_env)
            except ConfigurationError as exc:
                raise HTTPException(400, str(exc)) from None
            if req_env != pos_env_norm:
                raise HTTPException(409, "持仓记录与请求的执行环境不一致，请刷新页面后重试")

        if data.account_id is not None and str(data.account_id).strip():
            if str(data.account_id).strip() != pos_acct:
                raise HTTPException(409, "持仓记录与请求的账户标识不一致，请刷新页面后重试")

    raw_exchange = (
        data.exchange
        if (data.exchange is not None and str(data.exchange).strip())
        else (pos_by_id.exchange if pos_by_id is not None else "okx")
    )
    try:
        venue = normalize_exchange(raw_exchange)
    except ConfigurationError as exc:
        raise HTTPException(400, str(exc)) from None

    if data.environment is not None and str(data.environment).strip():
        try:
            env = normalize_environment(data.environment)
        except ConfigurationError as exc:
            raise HTTPException(400, str(exc)) from None
    elif pos_by_id is not None:
        try:
            env = normalize_environment(pos_by_id.environment)
        except ConfigurationError as exc:
            raise HTTPException(409, str(exc)) from None
    else:
        if not bool(cfg.okx_simulated):
            raise HTTPException(409, "当前为实盘模式，手动平仓必须显式指定 environment='live' 并确认实盘操作")
        env = "demo"

    # Step 3: Build immutable ExecutionContext + VenueCredentials (unified across all exchanges)
    try:
        ctx, creds = build_execution_context(cfg, exchange=venue, environment=env)
        creds.require_complete()
    except Exception as exc:
        raise HTTPException(409, redact_sensitive(exc)) from None

    expected_acct = (
        str(data.account_id).strip()
        if (data.account_id is not None and str(data.account_id).strip())
        else (str(pos_by_id.account_id).strip() if pos_by_id is not None else "")
    )
    if expected_acct and expected_acct != ctx.account_id:
        raise HTTPException(409, "账户配置已变更（account_id 不匹配），请刷新页面核对账户后重试")

    # Step 4: Live double guardrail
    if ctx.is_live and data.confirm_live is not True:
        raise HTTPException(409, "实盘平仓涉及真实资金，请传入 confirm_live=true 确认")

    # Step 5: Obtain bound ExchangeAdapter & verify real-time exchange position quantity
    try:
        adapter = get_adapter(ctx, creds, public_only=False)
    except Exception as exc:
        raise HTTPException(409, f"无法初始化交易所适配器: {redact_sensitive(exc)}") from None

    pos = db.query(Position).filter(
        Position.exchange == ctx.exchange,
        Position.environment == ctx.environment,
        Position.account_id == ctx.account_id,
        Position.symbol == norm_sym,
        Position.side == side,
    ).first()

    try:
        exchange_pos = adapter.fetch_positions(norm_sym)
    except Exception as exc:
        raise HTTPException(502, f"查询交易所实时持仓失败，已中止平仓: {redact_sensitive(exc)}") from None

    live_qty = Decimal("0")
    entry_price = 0.0
    for p in exchange_pos or []:
        if to_canonical_swap_symbol(p.get("symbol", "")) == norm_sym and _norm_pos_side(p.get("side")) == side:
            qty_part = abs(to_decimal(p.get("contracts"), default=Decimal("0")))
            if qty_part > 0:
                live_qty += qty_part
                if entry_price <= 0:
                    entry_price = _to_float(p.get("entryPrice"), 0.0)

    if live_qty <= 0:
        try:
            sync_positions(exchange=ctx.exchange, environment=ctx.environment)
        except Exception:
            pass
        raise HTTPException(404, "交易所当前无该方向持仓，已尝试刷新本地记录")

    if entry_price <= 0 and pos is not None:
        entry_price = _to_float(pos.avg_price, 0.0)
    amount = float(live_qty)

    # Step 6: Scoped strategy_id attribution (never cross-scope or cross-side)
    strategy_id = pos.strategy_id if pos is not None else None
    if strategy_id is None:
        matched_intent = db.query(ExecutionIntent).filter(
            ExecutionIntent.exchange == ctx.exchange,
            ExecutionIntent.environment == ctx.environment,
            ExecutionIntent.account_id == ctx.account_id,
            ExecutionIntent.symbol == norm_sym,
            ExecutionIntent.side == side,
            ExecutionIntent.action.in_(["open_long", "open_short"]),
            ExecutionIntent.strategy_id.isnot(None),
        ).order_by(ExecutionIntent.created_at.desc(), ExecutionIntent.id.desc()).first()
        if matched_intent is not None:
            strategy_id = matched_intent.strategy_id

    if strategy_id is None:
        matched_open = db.query(Trade).filter(
            Trade.exchange == ctx.exchange,
            Trade.environment == ctx.environment,
            Trade.account_id == ctx.account_id,
            Trade.account_id != "LEGACY",
            Trade.action == "open",
            Trade.symbol == norm_sym,
            Trade.side == side,
        ).order_by(Trade.created_at.desc(), Trade.id.desc()).first()
        if matched_open is not None:
            strategy_id = matched_open.strategy_id

    # Step 7: Submit reduce-only close order with idempotent client_order_id + OrderUnknownError handling
    idem_seed = (data.idempotency_key or "").strip() or ctx.execution_id
    cid_hash = hashlib.sha256(
        f"mc:{ctx.exchange}:{ctx.environment}:{ctx.account_id}:{norm_sym}:{side}:{idem_seed}".encode("utf-8")
    ).hexdigest()[:24]
    cid = f"jxM{cid_hash}"[:32]

    try:
        order = adapter.close_position(norm_sym, side, live_qty, client_order_id=cid)
    except OrderUnknownError as exc:
        err_msg = redact_sensitive(exc)
        db.add(RiskEvent(
            exchange=ctx.exchange,
            environment=ctx.environment,
            account_id=ctx.account_id,
            strategy_id=strategy_id,
            execution_id=ctx.execution_id,
            event_type="manual_close_unknown",
            severity="critical",
            symbol=norm_sym,
            message=f"手动平仓请求超时或状态未知: {err_msg}",
            details_json=json.dumps({
                "symbol": norm_sym,
                "side": side,
                "amount": str(live_qty),
                "client_order_id": cid,
                "status": "UNKNOWN",
                "error": err_msg,
            }, ensure_ascii=False),
        ))
        db.commit()
        unknown_msg = "平仓请求已发出但交易所响应超时，请先核对交易所实际仓位，切勿盲目重复平仓"
        return JSONResponse(
            status_code=202,
            content={
                "status": "UNKNOWN",
                "message": unknown_msg,
                "detail": unknown_msg,
                "order_id": "",
                "client_order_id": cid,
                "exchange": ctx.exchange,
                "environment": ctx.environment,
                "account_id": ctx.account_id,
                "trade_recorded": False,
                "warning": f"状态未知（已保留原有保护单）：{err_msg}",
            },
        )
    except Exception as exc:
        db.rollback()
        raise HTTPException(500, f"平仓失败: {redact_sensitive(exc)}") from None

    order_dict = _as_dict(order)
    warnings: list[str] = []
    canceled_tpsl = 0

    # Re-verify position is flat before canceling TP/SL protection orders
    if data.cancel_tpsl_if_flat:
        try:
            post_positions = adapter.fetch_positions(norm_sym)
            rem_qty = Decimal("0")
            for pp in post_positions or []:
                if to_canonical_swap_symbol(pp.get("symbol", "")) == norm_sym and _norm_pos_side(pp.get("side")) == side:
                    rem_qty += abs(to_decimal(pp.get("contracts"), default=Decimal("0")))
            if rem_qty <= 0:
                try:
                    canceled_tpsl = adapter.cancel_position_tpsl(norm_sym, side)
                except Exception as tpsl_exc:
                    warnings.append(f"仓位已归零，但清理保护单失败，请人工核对：{redact_sensitive(tpsl_exc)}")
            else:
                warnings.append(f"平仓后仍检测到剩余仓位 {rem_qty} 张，已保留原有保护单，请人工核对处理")
        except Exception as verify_exc:
            warnings.append(f"平仓后仓位复核失败，已保留原有保护单，请人工核对：{redact_sensitive(verify_exc)}")

    # Step 8: Scoped Trade record + unconditional RiskEvent audit + scoped sync_positions
    trade_recorded = False
    try:
        if strategy_id is not None:
            close_price = _to_float(order_dict.get("price"), 0.0) or _to_float(order_dict.get("average"), 0.0) or entry_price
            trade = Trade(
                strategy_id=strategy_id,
                symbol=norm_sym,
                side=side,
                action="close",
                price=close_price,
                quantity=amount,
                order_id=order_dict.get("id", ""),
                client_order_id=cid,
                pnl=None,
                status="submitted",
                fee=_fee_cost(order_dict),
                exchange=ctx.exchange,
                environment=ctx.environment,
                account_id=ctx.account_id,
                execution_id=ctx.execution_id,
            )
            db.add(trade)
            trade_recorded = True
        else:
            warnings.append("已平仓，但未找到同作用域对应策略，未写入交易记录")

        warning_text = "；".join(warnings)
        db.add(RiskEvent(
            exchange=ctx.exchange,
            environment=ctx.environment,
            account_id=ctx.account_id,
            strategy_id=strategy_id,
            execution_id=ctx.execution_id,
            event_type="manual_close",
            severity="warning" if ctx.is_demo else "critical",
            symbol=norm_sym,
            message=f"手动平仓 {ctx.exchange.upper()} {ctx.environment} {norm_sym} {side} qty={live_qty}",
            details_json=json.dumps({
                "exchange": ctx.exchange,
                "environment": ctx.environment,
                "account_id": ctx.account_id,
                "symbol": norm_sym,
                "side": side,
                "amount": str(live_qty),
                "order_id": order_dict.get("id", ""),
                "client_order_id": cid,
                "trade_recorded": trade_recorded,
                "canceled_tpsl": canceled_tpsl,
                "warning": warning_text,
            }, ensure_ascii=False),
        ))
        db.commit()
    except Exception as exc:
        db.rollback()
        raise HTTPException(500, f"平仓已提交但本地记账失败: {redact_sensitive(exc)}") from None

    try:
        sync_positions(exchange=ctx.exchange, environment=ctx.environment)
    except Exception:
        pass

    env_label = "模拟盘" if ctx.is_demo else "实盘"
    return {
        "status": "SUBMITTED",
        "message": f"已提交平仓请求 {ctx.exchange.upper()} ({env_label}) {norm_sym} {side}，成交结果以成交同步为准",
        "order_id": order_dict.get("id", ""),
        "client_order_id": cid,
        "exchange": ctx.exchange,
        "environment": ctx.environment,
        "account_id": ctx.account_id,
        "canceled_tpsl": canceled_tpsl,
        "trade_recorded": trade_recorded,
        "warning": warning_text,
    }


# ──────────── Equity ────────────

@router.get("/equity", response_model=list[EquitySnapshotOut])
def list_equity(
    limit: int = Query(288, ge=1, le=10000),  # default ~24h at 5min intervals
    exchange: str | None = None,
    environment: str | None = None,
    account_id: str | None = None,
    aggregate: bool = False,
    db: Session = Depends(get_db),
):
    from app.execution.context import normalize_environment, normalize_exchange

    q = db.query(EquitySnapshot)
    if not aggregate:
        scoped = any(v is not None and str(v).strip() for v in (exchange, environment, account_id))
        if exchange:
            q = q.filter(EquitySnapshot.exchange == normalize_exchange(exchange))
        if environment:
            q = q.filter(EquitySnapshot.environment == normalize_environment(environment))
        if account_id:
            q = q.filter(EquitySnapshot.account_id == account_id.strip())
        if scoped:
            q = q.filter(EquitySnapshot.account_id != "LEGACY")
    return q.order_by(
        EquitySnapshot.timestamp.desc()
    ).limit(limit).all()[::-1]


@router.get("/runtime/status")
def runtime_status():
    from app.runtime_status import snapshot
    return snapshot()
