"""Review reports built strictly from ExecutionFill ledger and EquitySnapshot."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from app.models import EquitySnapshot, ExecutionFill


def _dec(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        d = Decimal(str(value))
        return d if d.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def _fmt_bj(dt: datetime | None, fmt: str = "%Y-%m-%d %H:%M") -> str:
    if not dt:
        return ""
    return (dt + timedelta(hours=8)).strftime(fmt)


def build_ledger_report(db, days: int = 30) -> dict[str, Any]:
    """Build exact-decimal performance review from ExecutionFill and EquitySnapshot."""
    days = max(1, min(366, int(days)))
    since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days)

    fills = (
        db.query(ExecutionFill)
        .filter(ExecutionFill.filled_at >= since)
        .order_by(ExecutionFill.filled_at.asc())
        .all()
    )

    realized_total = Decimal("0")
    usdt_fee_total = Decimal("0")
    non_usdt_fees: dict[str, Decimal] = {}
    win_count = 0
    loss_count = 0
    gross_profit = Decimal("0")
    gross_loss = Decimal("0")
    symbol_map: dict[str, dict[str, Any]] = {}
    month_map: dict[str, dict[str, Any]] = {}
    daily_cum: dict[str, Decimal] = {}
    recent_closed: list[dict[str, Any]] = []

    cum = Decimal("0")
    peak = Decimal("0")
    max_dd_usdt = Decimal("0")

    for f in fills:
        rpnl = _dec(f.realized_pnl)
        fee = _dec(f.fee_signed)
        fee_ccy = (f.fee_currency or "").upper()
        bj_month = _fmt_bj(f.filled_at, "%Y-%m") or "未知"
        bj_day = _fmt_bj(f.filled_at, "%m-%d") or "未知"

        sym_entry = symbol_map.setdefault(
            f.symbol,
            {"symbol": f.symbol, "fills": 0, "realized_pnl": Decimal("0"), "usdt_fee": Decimal("0")},
        )
        sym_entry["fills"] += 1

        m_entry = month_map.setdefault(
            bj_month,
            {"month": bj_month, "fills": 0, "realized_pnl": Decimal("0"), "usdt_fee": Decimal("0")},
        )
        m_entry["fills"] += 1

        if rpnl is not None:
            realized_total += rpnl
            sym_entry["realized_pnl"] += rpnl
            m_entry["realized_pnl"] += rpnl
            if rpnl > 0:
                win_count += 1
                gross_profit += rpnl
            elif rpnl < 0:
                loss_count += 1
                gross_loss += abs(rpnl)
            if rpnl != 0:
                recent_closed.append({
                    "time": _fmt_bj(f.filled_at),
                    "symbol": f.symbol,
                    "side": f.position_side or f.side,
                    "price": f.price,
                    "contracts": f.contracts,
                    "realized_pnl": str(rpnl.quantize(Decimal("0.0001"))),
                    "fee_signed": str(fee.quantize(Decimal("0.0001"))) if fee is not None else "0.0000",
                    "fee_currency": fee_ccy,
                })

        if fee is not None:
            if fee_ccy == "USDT":
                usdt_fee_total += fee
                sym_entry["usdt_fee"] += fee
                m_entry["usdt_fee"] += fee
            elif fee_ccy:
                non_usdt_fees[fee_ccy] = non_usdt_fees.get(fee_ccy, Decimal("0")) + fee

        step_net = (rpnl or Decimal("0")) + (fee if (fee is not None and fee_ccy == "USDT") else Decimal("0"))
        cum += step_net
        daily_cum[bj_day] = cum
        if cum > peak:
            peak = cum
        dd = peak - cum
        if dd > max_dd_usdt:
            max_dd_usdt = dd

    net_usdt = realized_total + usdt_fee_total
    closed_events = win_count + loss_count
    win_rate = round((win_count / closed_events) * 100.0, 2) if closed_events > 0 else None
    profit_factor = (
        round(float(gross_profit / gross_loss), 2)
        if gross_loss > 0
        else (round(float(gross_profit), 2) if gross_profit > 0 else None)
    )

    snaps = (
        db.query(EquitySnapshot)
        .filter(EquitySnapshot.timestamp >= since)
        .order_by(EquitySnapshot.timestamp.asc())
        .all()
    )
    eq_peak = 0.0
    eq_max_dd_pct = 0.0
    for s in snaps:
        val = float(s.total_equity or 0.0)
        if val > eq_peak:
            eq_peak = val
        if eq_peak > 0:
            dd_pct = (eq_peak - val) / eq_peak * 100.0
            if dd_pct > eq_max_dd_pct:
                eq_max_dd_pct = dd_pct

    by_symbol = [
        {
            "symbol": item["symbol"],
            "fills": item["fills"],
            "realized_pnl": str(item["realized_pnl"].quantize(Decimal("0.0001"))),
            "usdt_fee": str(item["usdt_fee"].quantize(Decimal("0.0001"))),
            "net_pnl": str((item["realized_pnl"] + item["usdt_fee"]).quantize(Decimal("0.0001"))),
        }
        for item in sorted(symbol_map.values(), key=lambda x: x["realized_pnl"] + x["usdt_fee"], reverse=True)
    ]

    monthly_returns = [
        {
            "month": item["month"],
            "fills": item["fills"],
            "realized_pnl": str(item["realized_pnl"].quantize(Decimal("0.0001"))),
            "usdt_fee": str(item["usdt_fee"].quantize(Decimal("0.0001"))),
            "net_pnl": str((item["realized_pnl"] + item["usdt_fee"]).quantize(Decimal("0.0001"))),
        }
        for item in sorted(month_map.values(), key=lambda x: x["month"], reverse=True)
    ]

    cumulative_curve = [
        {"label": day, "net_pnl": round(float(val), 4)}
        for day, val in daily_cum.items()
    ]

    return {
        "days": days,
        "fills_count": len(fills),
        "closed_pnl_events": closed_events,
        "win_count": win_count,
        "loss_count": loss_count,
        "win_rate_pct": win_rate,
        "profit_factor": profit_factor,
        "realized_pnl_usdt": str(realized_total.quantize(Decimal("0.0001"))),
        "usdt_fee_signed": str(usdt_fee_total.quantize(Decimal("0.0001"))),
        "net_pnl_usdt": str(net_usdt.quantize(Decimal("0.0001"))),
        "non_usdt_fees": {k: str(v) for k, v in non_usdt_fees.items()},
        "max_realized_drawdown_usdt": str(max_dd_usdt.quantize(Decimal("0.0001"))),
        "equity_max_drawdown_pct": round(eq_max_dd_pct, 2),
        "equity_snapshots_count": len(snaps),
        "by_symbol": by_symbol,
        "monthly_returns": monthly_returns,
        "cumulative_curve": cumulative_curve,
        "recent_closed": list(reversed(recent_closed[-20:])),
        "note": "统计严格基于交易所已同步成交账本（十进制精确计算），不含未实现盈亏与资金费。",
    }
