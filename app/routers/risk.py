"""Risk control center API routes."""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.engine import update_strategy_job
from app.models import Strategy, get_db
from app.risk_overview import build_risk_overview

router = APIRouter(prefix="/api/risk", tags=["risk"])


@router.get("/overview")
def api_risk_overview(db: Session = Depends(get_db)):
    return build_risk_overview(db)


@router.post("/pause-all")
def api_pause_all_strategies(db: Session = Depends(get_db)):
    """Emergency kill-switch: disable all enabled strategies and remove scheduled jobs."""
    enabled = db.query(Strategy).filter(Strategy.enabled == True).all()
    ids = [s.id for s in enabled]
    for s in enabled:
        s.enabled = False
    db.commit()
    for sid in ids:
        update_strategy_job(sid)
    return {
        "ok": True,
        "paused_count": len(ids),
        "message": f"已紧急暂停 {len(ids)} 个运行中的策略（不会自动平仓）",
    }


@router.post("/reset-errors/{strategy_id}")
def api_reset_strategy_errors(strategy_id: int, db: Session = Depends(get_db)):
    s = db.query(Strategy).filter(Strategy.id == strategy_id).first()
    if not s:
        raise HTTPException(404, "策略不存在")
    s.consecutive_errors = 0
    db.commit()
    return {"ok": True, "message": f"已重置策略「{s.name}」的连续异常计数"}


@router.post("/close-all")
def api_close_all_positions():
    """Emergency kill-switch: market-close all open positions and cancel stale TP/SL orders."""
    from app.engine import _normalize_side, _normalize_symbol, _to_float
    from app.exchange import cancel_position_tpsl, close_position, fetch_positions
    from app.risk_guard import make_client_order_id

    try:
        positions = fetch_positions()
    except Exception as exc:
        raise HTTPException(502, f"读取当前持仓失败，未执行平仓: {exc}")

    closed = []
    failed = []
    for p in positions:
        contracts = abs(_to_float(p.get("contracts"), 0.0))
        if contracts <= 0:
            continue
        symbol = _normalize_symbol(p.get("symbol", "")) or str(p.get("symbol", ""))
        side = _normalize_side(p.get("side", ""))
        if not symbol or side not in ("long", "short"):
            continue
        try:
            cid = make_client_order_id("jxE", 0, symbol, side)
            order = close_position(symbol, side, contracts, client_order_id=cid)
            canceled = cancel_position_tpsl(symbol, side)
            closed.append({
                "symbol": symbol,
                "side": side,
                "contracts": contracts,
                "order_id": (order or {}).get("id", "") if isinstance(order, dict) else "",
                "canceled_tpsl": canceled,
            })
        except Exception as exc:
            failed.append({"symbol": symbol, "side": side, "error": str(exc)})

    return {
        "ok": len(failed) == 0,
        "closed_count": len(closed),
        "failed_count": len(failed),
        "closed": closed,
        "failed": failed,
        "message": (
            f"已提交 {len(closed)} 个持仓的市价平仓并清理保护单"
            + (f"；{len(failed)} 个失败，请立即在交易所核对" if failed else "")
        ),
    }
