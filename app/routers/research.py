"""Offline backtest and ledger review report API routes."""

import csv
import io
import json
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.backtest import BacktestError, run_symbol_backtest
from app.models import BacktestRun, ExecutionFill, Strategy, get_db
from app.reports import build_ledger_report

router = APIRouter(tags=["research"])


class BacktestRequest(BaseModel):
    doc_slug: str = ""
    exchange: str = "okx"
    symbol: str = Field("BTC-USDT-SWAP", min_length=3, max_length=40)
    timeframe: str = Field("15m", min_length=2, max_length=10)
    limit: int = Field(300, ge=60, le=1000)
    start_date: str = ""
    end_date: str = ""
    position_usdt: float = Field(100.0, ge=1.0)
    risk_per_trade_pct: float = Field(0.0, ge=0.0, le=5.0)
    max_position_pct: float = Field(10.0, ge=0.1, le=100.0)
    leverage: int = Field(3, ge=1, le=20)
    initial_equity: float = Field(1000.0, ge=10.0)
    fee_rate: float = Field(0.0005, ge=0.0, le=0.02)
    slippage_bps: float = Field(2.0, ge=0.0, le=100.0)
    min_confidence: int = Field(0, ge=0, le=100)
    cooldown_bars: int = Field(0, ge=0, le=500)
    min_rr_ratio: float = Field(0.0, ge=0.0, le=20.0)


@router.post("/api/backtest/run")
def api_run_backtest(req: BacktestRequest, db: Session = Depends(get_db)):
    try:
        result = run_symbol_backtest(
            exchange=req.exchange.strip().lower() or "okx",
            symbol=req.symbol.strip().upper(),
            timeframe=req.timeframe.strip(),
            limit=req.limit,
            start_date=req.start_date.strip(),
            end_date=req.end_date.strip(),
            db=db,
            doc_slug=req.doc_slug.strip(),
            position_usdt=req.position_usdt,
            risk_per_trade_pct=req.risk_per_trade_pct,
            max_position_pct=req.max_position_pct,
            leverage=req.leverage,
            initial_equity=req.initial_equity,
            fee_rate=req.fee_rate,
            slippage_bps=req.slippage_bps,
            min_confidence=req.min_confidence,
            cooldown_bars=req.cooldown_bars,
            min_rr_ratio=req.min_rr_ratio,
        )
        run = BacktestRun(
            doc_slug=req.doc_slug.strip(),
            symbol=result["symbol"],
            timeframe=result.get("timeframe", req.timeframe),
            bars_tested=result["bars_tested"],
            net_pnl=result["net_pnl"],
            return_pct=result["return_pct"],
            win_rate_pct=result["win_rate_pct"],
            max_drawdown_pct=result["max_drawdown_pct"],
            total_trades=result["total_trades"],
            params_json=json.dumps(req.model_dump(), ensure_ascii=False),
            result_json=json.dumps(result, ensure_ascii=False),
        )
        db.add(run)
        db.commit()
        db.refresh(run)
        result["run_id"] = run.id
        return result
    except BacktestError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:
        raise HTTPException(500, f"回测执行失败: {exc}")


@router.get("/api/backtest/runs")
def api_list_backtest_runs(limit: int = Query(30, ge=1, le=100), db: Session = Depends(get_db)):
    rows = db.query(BacktestRun).order_by(BacktestRun.id.desc()).limit(limit).all()
    return [
        {
            "id": r.id,
            "doc_slug": r.doc_slug or "",
            "symbol": r.symbol,
            "timeframe": r.timeframe,
            "bars_tested": r.bars_tested,
            "net_pnl": r.net_pnl,
            "return_pct": r.return_pct,
            "win_rate_pct": r.win_rate_pct,
            "max_drawdown_pct": r.max_drawdown_pct,
            "total_trades": r.total_trades,
            "created_at": (r.created_at + timedelta(hours=8)).strftime("%Y-%m-%d %H:%M") if r.created_at else "",
        }
        for r in rows
    ]


@router.get("/api/backtest/runs/{run_id}")
def api_get_backtest_run(run_id: int, db: Session = Depends(get_db)):
    row = db.query(BacktestRun).filter(BacktestRun.id == run_id).first()
    if not row:
        raise HTTPException(404, "回测记录不存在")
    payload = json.loads(row.result_json or "{}")
    payload["run_id"] = row.id
    payload["doc_slug"] = row.doc_slug or ""
    return payload


@router.delete("/api/backtest/runs/{run_id}")
def api_delete_backtest_run(run_id: int, db: Session = Depends(get_db)):
    row = db.query(BacktestRun).filter(BacktestRun.id == run_id).first()
    if not row:
        raise HTTPException(404, "回测记录不存在")
    db.delete(row)
    db.commit()
    return {"ok": True}


@router.get("/api/reports/summary")
def api_reports_summary(
    days: int = Query(30, ge=1, le=366),
    db: Session = Depends(get_db),
):
    return build_ledger_report(db, days=days)


@router.get("/api/reports/trades.csv")
def api_export_trades_csv(
    days: int = Query(30, ge=1, le=366),
    db: Session = Depends(get_db),
):
    since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days)
    fills = (
        db.query(ExecutionFill)
        .filter(ExecutionFill.filled_at >= since)
        .order_by(ExecutionFill.filled_at.desc())
        .all()
    )
    buf = io.StringIO()
    buf.write("\ufeff")  # UTF-8 BOM for Excel
    writer = csv.writer(buf)
    writer.writerow(["成交时间(UTC+8)", "环境", "交易对", "方向", "持仓方向", "成交价", "张数", "已实现盈亏", "手续费", "费用币种", "订单ID", "成交ID"])
    for f in fills:
        bj = (f.filled_at + timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S") if f.filled_at else ""
        writer.writerow([
            bj, f.environment, f.symbol, f.side, f.position_side or "",
            f.price, f.contracts, f.realized_pnl or "", f.fee_signed or "",
            f.fee_currency or "", f.order_id, f.fill_id,
        ])
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="jingxin-trades-{days}d.csv"'},
    )


@router.get("/api/reports/strategies.csv")
def api_export_strategies_csv(db: Session = Depends(get_db)):
    rows = db.query(Strategy).order_by(Strategy.id.desc()).all()
    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.writer(buf)
    writer.writerow(["ID", "策略名称", "状态", "交易所", "模式", "周期", "单笔名义(USDT)", "杠杆", "最低置信度", "冷却(分)", "最大持仓", "日亏损熔断%", "最低盈亏比", "交易对"])
    for s in rows:
        writer.writerow([
            s.id,
            s.name,
            "运行中" if s.enabled else "已暂停",
            getattr(s, "exchange", "okx") or "okx",
            "AI" if (s.use_ai is None or s.use_ai) else "规则",
            getattr(s, "timeframe", "15m") or "15m",
            s.position_usdt,
            s.leverage,
            getattr(s, "min_confidence", 0) or 0,
            getattr(s, "cooldown_minutes", 0) or 0,
            getattr(s, "max_open_positions", 0) or 0,
            getattr(s, "max_daily_loss_pct", 0.0) or 0.0,
            getattr(s, "min_rr_ratio", 0.0) or 0.0,
            ",".join(s.symbols or []),
        ])
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="jingxin-strategies.csv"'},
    )
