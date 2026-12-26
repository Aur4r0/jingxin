"""Single Source of Truth for scoped PnL, fees, and daily loss checks (P0-03)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from app.decimal_utils import to_decimal
from app.models import ExecutionFill, Position, Trade
from app.runtime_status import snapshot as runtime_snapshot
from app.time_utils import utc_day_start_naive, utc_now_naive

DEFAULT_MAX_SYNC_AGE_MINUTES = 15


def get_runtime_ledger_sync_state() -> tuple[bool | None, datetime | None, str]:
    """Unified ledger sync state reader from runtime_status for execution, risk overview, and reports."""
    rt = runtime_snapshot()
    fills_rt = rt.get("fills") or {}
    if not fills_rt:
        return None, None, ""
    ok = fills_rt.get("ok")
    msg = str(fills_rt.get("message") or "")
    last_sync_at: datetime | None = None
    ts_raw = fills_rt.get("last_success") or fills_rt.get("checked_at")
    if ts_raw:
        try:
            dt = datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00"))
            last_sync_at = dt.replace(tzinfo=None)
        except Exception:
            last_sync_at = None
    if ok is True:
        return True, last_sync_at, msg
    if ok is False:
        return False, last_sync_at, msg
    return None, last_sync_at, msg


@dataclass(frozen=True)
class ScopedPnLSummary:
    exchange: str
    environment: str
    account_id: str
    data_status: str  # "OK" | "STALE" | "PARTIAL" | "UNKNOWN" | "SYNC_FAILED"
    confirmed: bool
    realized_pnl: Decimal
    unrealized_pnl: Decimal
    trading_fee: Decimal     # signed: negative = cost, positive = rebate
    funding_fee: Decimal     # signed: negative = cost, positive = received
    net_pnl: Decimal         # realized_pnl + trading_fee + funding_fee
    fills_count: int
    legacy_excluded_count: int
    unknown_reason: str = ""
    cutoff_timezone: str = "UTC"
    missing_fields_count: int = 0
    non_usdt_fees: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "exchange": self.exchange,
            "environment": self.environment,
            "account_id": self.account_id,
            "data_status": self.data_status,
            "confirmed": self.confirmed,
            "realized_pnl": float(self.realized_pnl),
            "unrealized_pnl": float(self.unrealized_pnl),
            "trading_fee": float(self.trading_fee),
            "funding_fee": float(self.funding_fee),
            "net_pnl": float(self.net_pnl),
            "fills_count": self.fills_count,
            "legacy_excluded_count": self.legacy_excluded_count,
            "unknown_reason": self.unknown_reason,
            "cutoff_timezone": self.cutoff_timezone,
            "missing_fields_count": self.missing_fields_count,
            "non_usdt_fees": dict(self.non_usdt_fees),
        }


def compute_scoped_pnl(
    db,
    *,
    exchange: str,
    environment: str,
    account_id: str,
    since_utc: datetime | None = None,
    strategy_id: int | None = None,
    require_confirmed_for_risk: bool = False,
    ledger_sync_confirmed: bool | None = None,
    last_sync_at: datetime | None = None,
    max_sync_age_minutes: int = DEFAULT_MAX_SYNC_AGE_MINUTES,
    now_utc: datetime | None = None,
) -> ScopedPnLSummary:
    """Compute strictly scoped PnL for a single (exchange, environment, account_id).

    Trust statuses:
    - OK: valid scope, sync not failed/stale, required fill fields present, no unconverted non-USDT fees.
    - SYNC_FAILED: explicit ledger_sync_confirmed=False (NEVER confirmed=True even if fills exist).
    - STALE: last_sync_at older than max_sync_age_minutes (confirmed=False).
    - PARTIAL: unconverted non-USDT fees or missing required fill fields (confirmed=False).
    - UNKNOWN: invalid/unconfigured scope or live account with no fills and unconfirmed sync (confirmed=False).
    """
    ex = (exchange or "").strip().lower()
    env = (environment or "").strip().lower()
    acct = (account_id or "").strip()
    now_ref = now_utc or utc_now_naive()

    if not ex or not env or not acct or acct.startswith("UNCONFIGURED:") or acct in ("LEGACY", "UNKNOWN"):
        return ScopedPnLSummary(
            exchange=ex or "UNKNOWN",
            environment=env or "UNKNOWN",
            account_id=acct or "UNKNOWN",
            data_status="UNKNOWN",
            confirmed=False,
            realized_pnl=Decimal("0"),
            unrealized_pnl=Decimal("0"),
            trading_fee=Decimal("0"),
            funding_fee=Decimal("0"),
            net_pnl=Decimal("0"),
            fills_count=0,
            legacy_excluded_count=0,
            unknown_reason="账户作用域无效或未配置，无法确认盈亏数据",
        )

    q = db.query(ExecutionFill).filter(
        ExecutionFill.exchange == ex,
        ExecutionFill.environment == env,
        ExecutionFill.account_key == acct,
    )
    if since_utc is not None:
        q = q.filter(ExecutionFill.filled_at >= since_utc)
    if strategy_id is not None:
        q = q.filter(ExecutionFill.strategy_id == strategy_id)
    fills = q.all()

    # Count legacy/unattributed rows separately for transparency without contaminating current scope
    legacy_q = db.query(Trade).filter(
        (Trade.account_id == "LEGACY") | (Trade.account_id == "UNKNOWN") | (Trade.account_id == "")
    )
    if since_utc is not None:
        legacy_q = legacy_q.filter(Trade.created_at >= since_utc)
    legacy_excluded_count = legacy_q.count()

    # Unrealized PnL strictly from scoped positions
    pos_q = db.query(Position).filter(
        Position.exchange == ex,
        Position.environment == env,
        Position.account_id == acct,
    )
    if strategy_id is not None:
        pos_q = pos_q.filter(Position.strategy_id == strategy_id)
    unrealized = sum(
        (to_decimal(p.unrealized_pnl, default=Decimal("0")) for p in pos_q.all()),
        Decimal("0"),
    )

    realized = Decimal("0")
    trading_fee = Decimal("0")
    funding_fee = Decimal("0")
    missing_fields_count = 0
    non_usdt_fee_totals: dict[str, Decimal] = {}

    for f in fills:
        if f.price in (None, "") or f.contracts in (None, ""):
            missing_fields_count += 1
        if f.realized_pnl in (None, ""):
            missing_fields_count += 1
        else:
            realized += to_decimal(f.realized_pnl, default=Decimal("0"))

        fee_ccy = (f.fee_currency or "").strip().upper()
        if f.fee_signed in (None, ""):
            missing_fields_count += 1
        elif fee_ccy == "USDT":
            trading_fee += to_decimal(f.fee_signed, default=Decimal("0"))
        elif fee_ccy:
            fee_val = to_decimal(f.fee_signed, default=Decimal("0"))
            if fee_val != 0:
                non_usdt_fee_totals[fee_ccy] = non_usdt_fee_totals.get(fee_ccy, Decimal("0")) + fee_val
        else:
            fee_val = to_decimal(f.fee_signed, default=Decimal("0"))
            if fee_val != 0:
                missing_fields_count += 1

        if getattr(f, "funding_fee", None) not in (None, ""):
            funding_fee += to_decimal(f.funding_fee, default=Decimal("0"))

    net_pnl = realized + trading_fee + funding_fee
    non_usdt_fees_str = {k: str(v) for k, v in non_usdt_fee_totals.items()}

    # Evaluate sync failure & staleness BEFORE trusting any historical rows!
    sync_failed = ledger_sync_confirmed is False
    sync_stale = (
        last_sync_at is not None
        and (now_ref - last_sync_at) > timedelta(minutes=max(1, int(max_sync_age_minutes)))
    )

    if fills:
        if sync_failed:
            return ScopedPnLSummary(
                exchange=ex, environment=env, account_id=acct,
                data_status="SYNC_FAILED", confirmed=False,
                realized_pnl=realized, unrealized_pnl=unrealized,
                trading_fee=trading_fee, funding_fee=funding_fee, net_pnl=net_pnl,
                fills_count=len(fills), legacy_excluded_count=legacy_excluded_count,
                unknown_reason="成交账本同步失败，历史成交可能不完整（Fail Closed）",
                missing_fields_count=missing_fields_count,
                non_usdt_fees=non_usdt_fees_str,
            )
        if sync_stale:
            return ScopedPnLSummary(
                exchange=ex, environment=env, account_id=acct,
                data_status="STALE", confirmed=False,
                realized_pnl=realized, unrealized_pnl=unrealized,
                trading_fee=trading_fee, funding_fee=funding_fee, net_pnl=net_pnl,
                fills_count=len(fills), legacy_excluded_count=legacy_excluded_count,
                unknown_reason=f"成交账本同步已过期（超过 {max_sync_age_minutes} 分钟），无法确认最新净盈亏",
                missing_fields_count=missing_fields_count,
                non_usdt_fees=non_usdt_fees_str,
            )
        if non_usdt_fee_totals or missing_fields_count > 0:
            reasons = []
            if non_usdt_fee_totals:
                reasons.append(f"存在未折算的非 USDT 手续费: {', '.join(sorted(non_usdt_fee_totals.keys()))}")
            if missing_fields_count > 0:
                reasons.append(f"存在 {missing_fields_count} 处缺失必要成交字段")
            return ScopedPnLSummary(
                exchange=ex, environment=env, account_id=acct,
                data_status="PARTIAL", confirmed=False,
                realized_pnl=realized, unrealized_pnl=unrealized,
                trading_fee=trading_fee, funding_fee=funding_fee, net_pnl=net_pnl,
                fills_count=len(fills), legacy_excluded_count=legacy_excluded_count,
                unknown_reason="；".join(reasons),
                missing_fields_count=missing_fields_count,
                non_usdt_fees=non_usdt_fees_str,
            )
        return ScopedPnLSummary(
            exchange=ex, environment=env, account_id=acct,
            data_status="OK", confirmed=True,
            realized_pnl=realized, unrealized_pnl=unrealized,
            trading_fee=trading_fee, funding_fee=funding_fee, net_pnl=net_pnl,
            fills_count=len(fills), legacy_excluded_count=legacy_excluded_count,
            missing_fields_count=0,
            non_usdt_fees={},
        )

    # No ExecutionFill rows in this scope for the window.
    if sync_failed:
        return ScopedPnLSummary(
            exchange=ex, environment=env, account_id=acct,
            data_status="SYNC_FAILED", confirmed=False,
            realized_pnl=Decimal("0"), unrealized_pnl=unrealized,
            trading_fee=Decimal("0"), funding_fee=Decimal("0"), net_pnl=Decimal("0"),
            fills_count=0, legacy_excluded_count=legacy_excluded_count,
            unknown_reason="成交账本同步失败，无法确认当日盈亏（Fail Closed）",
        )
    if sync_stale:
        return ScopedPnLSummary(
            exchange=ex, environment=env, account_id=acct,
            data_status="STALE", confirmed=False,
            realized_pnl=Decimal("0"), unrealized_pnl=unrealized,
            trading_fee=Decimal("0"), funding_fee=Decimal("0"), net_pnl=Decimal("0"),
            fills_count=0, legacy_excluded_count=legacy_excluded_count,
            unknown_reason=f"成交账本同步已过期（超过 {max_sync_age_minutes} 分钟），无法确认当日盈亏",
        )

    # Check strictly scoped closed trades (same exchange, environment, account_id) if any.
    trade_q = db.query(Trade).filter(
        Trade.exchange == ex,
        Trade.environment == env,
        Trade.account_id == acct,
        Trade.action == "close",
        Trade.pnl.isnot(None),
    )
    if since_utc is not None:
        trade_q = trade_q.filter(Trade.created_at >= since_utc)
    if strategy_id is not None:
        trade_q = trade_q.filter(Trade.strategy_id == strategy_id)
    scoped_trades = trade_q.all()

    if scoped_trades:
        t_realized = sum((to_decimal(t.pnl, default=Decimal("0")) for t in scoped_trades), Decimal("0"))
        t_fee = -sum((abs(to_decimal(t.fee, default=Decimal("0"))) for t in scoped_trades), Decimal("0"))
        return ScopedPnLSummary(
            exchange=ex, environment=env, account_id=acct,
            data_status="OK", confirmed=True,
            realized_pnl=t_realized, unrealized_pnl=unrealized,
            trading_fee=t_fee, funding_fee=Decimal("0"), net_pnl=t_realized + t_fee,
            fills_count=len(scoped_trades), legacy_excluded_count=legacy_excluded_count,
        )

    # Zero fills and zero scoped closed trades in window:
    if require_confirmed_for_risk and env == "live" and ledger_sync_confirmed is not True:
        return ScopedPnLSummary(
            exchange=ex, environment=env, account_id=acct,
            data_status="UNKNOWN", confirmed=False,
            realized_pnl=Decimal("0"), unrealized_pnl=unrealized,
            trading_fee=Decimal("0"), funding_fee=Decimal("0"), net_pnl=Decimal("0"),
            fills_count=0, legacy_excluded_count=legacy_excluded_count,
            unknown_reason="实盘缺少已确认的成交账本数据，无法确认当日盈亏（Fail Closed）",
        )

    return ScopedPnLSummary(
        exchange=ex, environment=env, account_id=acct,
        data_status="OK", confirmed=True,
        realized_pnl=Decimal("0"), unrealized_pnl=unrealized,
        trading_fee=Decimal("0"), funding_fee=Decimal("0"), net_pnl=Decimal("0"),
        fills_count=0, legacy_excluded_count=legacy_excluded_count,
    )


def compute_today_pnl_for_risk(
    db,
    *,
    exchange: str,
    environment: str,
    account_id: str,
    now_utc: datetime | None = None,
    ledger_sync_confirmed: bool | None = None,
    last_sync_at: datetime | None = None,
    max_sync_age_minutes: int = DEFAULT_MAX_SYNC_AGE_MINUTES,
) -> ScopedPnLSummary:
    """UTC-day scoped PnL summary for account-level daily loss circuit breaker."""
    day_start = utc_day_start_naive(now_utc)
    return compute_scoped_pnl(
        db,
        exchange=exchange,
        environment=environment,
        account_id=account_id,
        since_utc=day_start,
        require_confirmed_for_risk=True,
        ledger_sync_confirmed=ledger_sync_confirmed,
        last_sync_at=last_sync_at,
        max_sync_age_minutes=max_sync_age_minutes,
        now_utc=now_utc,
    )
