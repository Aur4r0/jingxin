"""Review reports built strictly from ExecutionFill ledger and EquitySnapshot."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from app.accounting.pnl_service import (
    DEFAULT_MAX_SYNC_AGE_MINUTES,
    LedgerSyncStatus,
    get_scoped_ledger_sync_state,
)
from app.models import EquitySnapshot, ExecutionFill, LedgerSyncState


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


def build_ledger_report(
    db,
    days: int = 30,
    *,
    exchange: str | None = None,
    environment: str | None = None,
    account_id: str | None = None,
    aggregate: bool = True,
    ledger_sync_confirmed: bool | None = None,
    last_sync_at: datetime | None = None,
    max_sync_age_minutes: int = DEFAULT_MAX_SYNC_AGE_MINUTES,
) -> dict[str, Any]:
    """Build exact-decimal performance review from ExecutionFill and EquitySnapshot."""
    days = max(1, min(366, int(days)))
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    since = now_utc - timedelta(days=days)

    q = db.query(ExecutionFill).filter(ExecutionFill.filled_at >= since)
    if not aggregate:
        if exchange:
            q = q.filter(ExecutionFill.exchange == exchange.strip().lower())
        if environment:
            q = q.filter(ExecutionFill.environment == environment.strip().lower())
        if account_id:
            q = q.filter(ExecutionFill.account_key == account_id.strip())
    fills = q.order_by(ExecutionFill.filled_at.asc()).all()

    realized_total = Decimal("0")
    usdt_fee_total = Decimal("0")
    non_usdt_fees: dict[str, Decimal] = {}
    missing_fields_count = 0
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
        else:
            missing_fields_count += 1

        if fee is not None:
            if fee_ccy == "USDT":
                usdt_fee_total += fee
                sym_entry["usdt_fee"] += fee
                m_entry["usdt_fee"] += fee
            elif fee_ccy:
                non_usdt_fees[fee_ccy] = non_usdt_fees.get(fee_ccy, Decimal("0")) + fee
        else:
            missing_fields_count += 1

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
        else None
    )

    snaps_q = db.query(EquitySnapshot).filter(EquitySnapshot.timestamp >= since)
    if not aggregate:
        if exchange:
            snaps_q = snaps_q.filter(EquitySnapshot.exchange == exchange.strip().lower())
        if environment:
            snaps_q = snaps_q.filter(EquitySnapshot.environment == environment.strip().lower())
        if account_id:
            snaps_q = snaps_q.filter(EquitySnapshot.account_id == account_id.strip())
    snaps = snaps_q.order_by(EquitySnapshot.timestamp.asc()).all()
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

    sync_state_dict: dict[str, Any] = {}
    if ledger_sync_confirmed is None:
        if not aggregate and exchange and environment and account_id:
            sync_info = get_scoped_ledger_sync_state(
                db,
                exchange=exchange,
                environment=environment,
                account_id=account_id,
                now_utc=now_utc,
                max_sync_age_minutes=max_sync_age_minutes,
            )
            sync_state_dict = sync_info.to_dict()
            sync_status = sync_info.status.value
            sync_trusted = sync_info.trusted
            sync_reason = sync_info.reason
        else:
            # Aggregate view: inspect persisted LedgerSyncState rows (never global runtime_status)
            scopes_from_fills = {(f.exchange, f.environment, f.account_key) for f in fills}
            persisted_rows = db.query(LedgerSyncState).all()
            all_scopes = scopes_from_fills | {(r.exchange, r.environment, r.account_id) for r in persisted_rows}
            if not all_scopes:
                sync_status = LedgerSyncStatus.NEVER_SYNCED.value
                sync_trusted = False
                sync_reason = "尚未有任何账户完成持久化成交账本同步（NEVER_SYNCED）"
            else:
                infos = [
                    get_scoped_ledger_sync_state(
                        db, exchange=sx, environment=senv, account_id=sacct,
                        now_utc=now_utc, max_sync_age_minutes=max_sync_age_minutes,
                    )
                    for sx, senv, sacct in sorted(all_scopes)
                ]
                untrusted = [i for i in infos if not i.trusted]
                if untrusted:
                    first_bad = untrusted[0]
                    sync_status = first_bad.status.value
                    sync_trusted = False
                    sync_reason = first_bad.reason
                    sync_state_dict = first_bad.to_dict()
                else:
                    sync_status = LedgerSyncStatus.OK.value
                    sync_trusted = True
                    sync_reason = ""
                    sync_state_dict = infos[0].to_dict()
        if not sync_trusted:
            data_status = sync_status
            confirmed = False
            trust_warning = sync_reason
        elif non_usdt_fees or missing_fields_count > 0:
            data_status = LedgerSyncStatus.PARTIAL.value
            confirmed = False
            parts = []
            if non_usdt_fees:
                parts.append(f"含未折算非 USDT 手续费({', '.join(sorted(non_usdt_fees.keys()))})")
            if missing_fields_count > 0:
                parts.append(f"含 {missing_fields_count} 处缺失成交字段")
            trust_warning = "数据不完整：" + "，".join(parts)
        else:
            data_status = LedgerSyncStatus.OK.value
            confirmed = True
            trust_warning = ""
    else:
        sync_stale = (
            last_sync_at is not None
            and (now_utc - last_sync_at) > timedelta(minutes=max(1, int(max_sync_age_minutes)))
        )
        if ledger_sync_confirmed is False:
            data_status = LedgerSyncStatus.FAILED.value
            sync_status = LedgerSyncStatus.FAILED.value
            confirmed = False
            trust_warning = "成交账本同步失败，以下数据可能不完整，仅供参考"
        elif sync_stale:
            data_status = LedgerSyncStatus.STALE.value
            sync_status = LedgerSyncStatus.STALE.value
            confirmed = False
            trust_warning = f"成交账本同步已超过 {max_sync_age_minutes} 分钟未更新，数据可能过期"
        elif non_usdt_fees or missing_fields_count > 0:
            data_status = LedgerSyncStatus.PARTIAL.value
            sync_status = LedgerSyncStatus.PARTIAL.value
            confirmed = False
            parts = []
            if non_usdt_fees:
                parts.append(f"含未折算非 USDT 手续费({', '.join(sorted(non_usdt_fees.keys()))})")
            if missing_fields_count > 0:
                parts.append(f"含 {missing_fields_count} 处缺失成交字段")
            trust_warning = "数据不完整：" + "，".join(parts)
        else:
            data_status = LedgerSyncStatus.OK.value
            sync_status = LedgerSyncStatus.OK.value
            confirmed = True
            trust_warning = ""

    return {
        "days": days,
        "data_status": data_status,
        "sync_status": sync_status,
        "ledger_sync_state": sync_state_dict,
        "confirmed": confirmed,
        "missing_fields_count": missing_fields_count,
        "trust_warning": trust_warning,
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
