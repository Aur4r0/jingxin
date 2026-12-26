"""Single Source of Truth for scoped PnL, fees, daily loss checks, and persistent LedgerSyncState (v2.1.2 P0-01)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from enum import Enum
from typing import Any

from sqlalchemy.exc import IntegrityError, OperationalError

from app.decimal_utils import to_decimal
from app.models import ExecutionFill, LedgerSyncState, Position, Trade
from app.time_utils import utc_day_start_naive, utc_now_naive

DEFAULT_MAX_SYNC_AGE_MINUTES = 15


class LedgerSyncStatus(str, Enum):
    """Seven explicit persisted ledger sync states (v2.1.2 P0-01)."""
    NEVER_SYNCED = "NEVER_SYNCED"
    SYNCING = "SYNCING"
    OK = "OK"
    STALE = "STALE"
    PARTIAL = "PARTIAL"
    FAILED = "FAILED"
    UNSUPPORTED = "UNSUPPORTED"


VALID_LEDGER_SYNC_STATUSES = frozenset(s.value for s in LedgerSyncStatus)


@dataclass(frozen=True)
class ScopedLedgerSyncInfo:
    exchange: str
    environment: str
    account_id: str
    status: LedgerSyncStatus
    stored_status: str
    trusted: bool
    is_complete: bool
    last_attempt_at: datetime | None = None
    last_success_at: datetime | None = None
    covered_utc_day_start: datetime | None = None
    covered_utc_day_end: datetime | None = None
    error_message: str = ""
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "exchange": self.exchange,
            "environment": self.environment,
            "account_id": self.account_id,
            "status": self.status.value,
            "stored_status": self.stored_status,
            "trusted": self.trusted,
            "is_complete": self.is_complete,
            "last_attempt_at": self.last_attempt_at.isoformat() + "Z" if self.last_attempt_at else None,
            "last_success_at": self.last_success_at.isoformat() + "Z" if self.last_success_at else None,
            "covered_utc_day_start": self.covered_utc_day_start.isoformat() + "Z" if self.covered_utc_day_start else None,
            "covered_utc_day_end": self.covered_utc_day_end.isoformat() + "Z" if self.covered_utc_day_end else None,
            "error_message": self.error_message,
            "reason": self.reason,
        }


def _normalize_scope(exchange: str, environment: str, account_id: str) -> tuple[str, str, str]:
    ex = (exchange or "").strip().lower()
    env = (environment or "").strip().lower()
    acct = (account_id or "").strip()
    return ex, env, acct


def _is_valid_scope(ex: str, env: str, acct: str) -> bool:
    if not ex or not env or not acct:
        return False
    if acct.startswith("UNCONFIGURED:") or acct in ("LEGACY", "UNKNOWN"):
        return False
    return True


def record_ledger_sync_state(
    db,
    *,
    exchange: str,
    environment: str,
    account_id: str,
    status: LedgerSyncStatus | str,
    attempt_at: datetime | None = None,
    success_at: datetime | None = None,
    covered_utc_day_start: datetime | None = None,
    covered_utc_day_end: datetime | None = None,
    is_complete: bool | None = None,
    error_message: str = "",
    commit: bool = True,
) -> LedgerSyncState:
    """Persistently upsert LedgerSyncState strictly scoped by (exchange, environment, account_id)."""
    ex, env, acct = _normalize_scope(exchange, environment, account_id)
    if not _is_valid_scope(ex, env, acct):
        raise ValueError(f"无效的账本同步作用域: ({ex!r}, {env!r}, {acct!r})")

    st = LedgerSyncStatus(status) if not isinstance(status, LedgerSyncStatus) else status
    now = attempt_at or utc_now_naive()

    row = (
        db.query(LedgerSyncState)
        .filter(
            LedgerSyncState.exchange == ex,
            LedgerSyncState.environment == env,
            LedgerSyncState.account_id == acct,
        )
        .first()
    )
    if row is None:
        row = LedgerSyncState(
            exchange=ex,
            environment=env,
            account_id=acct,
            status=st.value,
            is_complete=False,
            error_message="",
        )
        db.add(row)

    row.status = st.value
    if attempt_at is not None or st in (
        LedgerSyncStatus.SYNCING,
        LedgerSyncStatus.OK,
        LedgerSyncStatus.PARTIAL,
        LedgerSyncStatus.FAILED,
        LedgerSyncStatus.UNSUPPORTED,
    ):
        row.last_attempt_at = now

    if st == LedgerSyncStatus.OK:
        eff_success = success_at or now
        row.last_success_at = eff_success
        row.covered_utc_day_start = covered_utc_day_start or utc_day_start_naive(eff_success)
        row.covered_utc_day_end = covered_utc_day_end or eff_success
        row.is_complete = True if is_complete is None else bool(is_complete)
        row.error_message = ""
    else:
        if success_at is not None:
            row.last_success_at = success_at
        if covered_utc_day_start is not None:
            row.covered_utc_day_start = covered_utc_day_start
        if covered_utc_day_end is not None:
            row.covered_utc_day_end = covered_utc_day_end
        if is_complete is not None:
            row.is_complete = bool(is_complete)
        elif st in (
            LedgerSyncStatus.NEVER_SYNCED,
            LedgerSyncStatus.PARTIAL,
            LedgerSyncStatus.FAILED,
            LedgerSyncStatus.UNSUPPORTED,
        ):
            row.is_complete = False
        if error_message or st != LedgerSyncStatus.SYNCING:
            row.error_message = str(error_message or "")

    row.updated_at = utc_now_naive()
    if commit:
        try:
            db.commit()
            db.refresh(row)
        except IntegrityError:
            db.rollback()
            existing = (
                db.query(LedgerSyncState)
                .filter(
                    LedgerSyncState.exchange == ex,
                    LedgerSyncState.environment == env,
                    LedgerSyncState.account_id == acct,
                )
                .one()
            )
            existing.status = row.status
            existing.last_attempt_at = row.last_attempt_at
            if row.last_success_at is not None:
                existing.last_success_at = row.last_success_at
            if row.covered_utc_day_start is not None:
                existing.covered_utc_day_start = row.covered_utc_day_start
            if row.covered_utc_day_end is not None:
                existing.covered_utc_day_end = row.covered_utc_day_end
            existing.is_complete = row.is_complete
            existing.error_message = row.error_message
            existing.updated_at = utc_now_naive()
            db.commit()
            db.refresh(existing)
            return existing
    return row


def get_scoped_ledger_sync_state(
    db,
    *,
    exchange: str,
    environment: str,
    account_id: str,
    now_utc: datetime | None = None,
    max_sync_age_minutes: int = DEFAULT_MAX_SYNC_AGE_MINUTES,
    required_utc_day_start: datetime | None = None,
) -> ScopedLedgerSyncInfo:
    """Read persisted LedgerSyncState strictly for (exchange, environment, account_id).

    NEVER reads global runtime_status['fills'] and NEVER infers trust from historical fills.
    """
    ex, env, acct = _normalize_scope(exchange, environment, account_id)
    now_ref = now_utc or utc_now_naive()
    req_day_start = required_utc_day_start or utc_day_start_naive(now_ref)

    if not _is_valid_scope(ex, env, acct):
        return ScopedLedgerSyncInfo(
            exchange=ex or "UNKNOWN",
            environment=env or "UNKNOWN",
            account_id=acct or "UNKNOWN",
            status=LedgerSyncStatus.NEVER_SYNCED,
            stored_status=LedgerSyncStatus.NEVER_SYNCED.value,
            trusted=False,
            is_complete=False,
            reason="账户作用域无效或未配置，无法确认账本同步状态",
        )

    try:
        row = (
            db.query(LedgerSyncState)
            .filter(
                LedgerSyncState.exchange == ex,
                LedgerSyncState.environment == env,
                LedgerSyncState.account_id == acct,
            )
            .first()
        )
    except OperationalError:
        # Backward-compatibility safety if called against an unmigrated legacy DB
        row = None

    if row is None:
        return ScopedLedgerSyncInfo(
            exchange=ex,
            environment=env,
            account_id=acct,
            status=LedgerSyncStatus.NEVER_SYNCED,
            stored_status=LedgerSyncStatus.NEVER_SYNCED.value,
            trusted=False,
            is_complete=False,
            reason=f"账户 {ex}/{env} 从未完成持久化成交账本同步（NEVER_SYNCED，Fail Closed）",
        )

    try:
        stored = LedgerSyncStatus(str(row.status or LedgerSyncStatus.NEVER_SYNCED.value))
    except ValueError:
        stored = LedgerSyncStatus.FAILED

    err_msg = str(row.error_message or "")

    if stored == LedgerSyncStatus.NEVER_SYNCED:
        return ScopedLedgerSyncInfo(
            exchange=ex, environment=env, account_id=acct,
            status=LedgerSyncStatus.NEVER_SYNCED, stored_status=stored.value,
            trusted=False, is_complete=False,
            last_attempt_at=row.last_attempt_at, last_success_at=row.last_success_at,
            covered_utc_day_start=row.covered_utc_day_start, covered_utc_day_end=row.covered_utc_day_end,
            error_message=err_msg,
            reason=err_msg or f"账户 {ex}/{env} 尚未完成成交账本同步（NEVER_SYNCED）",
        )

    if stored == LedgerSyncStatus.SYNCING:
        return ScopedLedgerSyncInfo(
            exchange=ex, environment=env, account_id=acct,
            status=LedgerSyncStatus.SYNCING, stored_status=stored.value,
            trusted=False, is_complete=bool(row.is_complete),
            last_attempt_at=row.last_attempt_at, last_success_at=row.last_success_at,
            covered_utc_day_start=row.covered_utc_day_start, covered_utc_day_end=row.covered_utc_day_end,
            error_message=err_msg,
            reason=f"账户 {ex}/{env} 成交账本正在同步中（SYNCING），同步完成前不可信",
        )

    if stored == LedgerSyncStatus.FAILED:
        return ScopedLedgerSyncInfo(
            exchange=ex, environment=env, account_id=acct,
            status=LedgerSyncStatus.FAILED, stored_status=stored.value,
            trusted=False, is_complete=False,
            last_attempt_at=row.last_attempt_at, last_success_at=row.last_success_at,
            covered_utc_day_start=row.covered_utc_day_start, covered_utc_day_end=row.covered_utc_day_end,
            error_message=err_msg,
            reason=err_msg or f"账户 {ex}/{env} 成交账本同步失败（FAILED，Fail Closed）",
        )

    if stored == LedgerSyncStatus.PARTIAL:
        return ScopedLedgerSyncInfo(
            exchange=ex, environment=env, account_id=acct,
            status=LedgerSyncStatus.PARTIAL, stored_status=stored.value,
            trusted=False, is_complete=False,
            last_attempt_at=row.last_attempt_at, last_success_at=row.last_success_at,
            covered_utc_day_start=row.covered_utc_day_start, covered_utc_day_end=row.covered_utc_day_end,
            error_message=err_msg,
            reason=err_msg or f"账户 {ex}/{env} 成交账本同步不完整（PARTIAL，Fail Closed）",
        )

    if stored == LedgerSyncStatus.UNSUPPORTED:
        return ScopedLedgerSyncInfo(
            exchange=ex, environment=env, account_id=acct,
            status=LedgerSyncStatus.UNSUPPORTED, stored_status=stored.value,
            trusted=False, is_complete=False,
            last_attempt_at=row.last_attempt_at, last_success_at=row.last_success_at,
            covered_utc_day_start=row.covered_utc_day_start, covered_utc_day_end=row.covered_utc_day_end,
            error_message=err_msg,
            reason=err_msg or f"账户 {ex}/{env} 当前不支持成交账本自动同步（UNSUPPORTED，Fail Closed）",
        )

    if stored == LedgerSyncStatus.STALE:
        return ScopedLedgerSyncInfo(
            exchange=ex, environment=env, account_id=acct,
            status=LedgerSyncStatus.STALE, stored_status=stored.value,
            trusted=False, is_complete=bool(row.is_complete),
            last_attempt_at=row.last_attempt_at, last_success_at=row.last_success_at,
            covered_utc_day_start=row.covered_utc_day_start, covered_utc_day_end=row.covered_utc_day_end,
            error_message=err_msg,
            reason=err_msg or f"账户 {ex}/{env} 成交账本同步已过期（STALE，Fail Closed）",
        )

    # stored == OK: verify completeness, freshness, and UTC day window coverage!
    if not bool(row.is_complete):
        return ScopedLedgerSyncInfo(
            exchange=ex, environment=env, account_id=acct,
            status=LedgerSyncStatus.PARTIAL, stored_status=stored.value,
            trusted=False, is_complete=False,
            last_attempt_at=row.last_attempt_at, last_success_at=row.last_success_at,
            covered_utc_day_start=row.covered_utc_day_start, covered_utc_day_end=row.covered_utc_day_end,
            error_message=err_msg,
            reason="成交账本完整性标记为 False（PARTIAL，Fail Closed）",
        )

    if row.last_success_at is None:
        return ScopedLedgerSyncInfo(
            exchange=ex, environment=env, account_id=acct,
            status=LedgerSyncStatus.NEVER_SYNCED, stored_status=stored.value,
            trusted=False, is_complete=False,
            last_attempt_at=row.last_attempt_at, last_success_at=None,
            covered_utc_day_start=row.covered_utc_day_start, covered_utc_day_end=row.covered_utc_day_end,
            error_message=err_msg,
            reason="成交账本缺少有效成功同步时间（NEVER_SYNCED）",
        )

    max_age_delta = timedelta(minutes=max(1, int(max_sync_age_minutes)))
    age = now_ref - row.last_success_at
    if age > max_age_delta:
        return ScopedLedgerSyncInfo(
            exchange=ex, environment=env, account_id=acct,
            status=LedgerSyncStatus.STALE, stored_status=stored.value,
            trusted=False, is_complete=True,
            last_attempt_at=row.last_attempt_at, last_success_at=row.last_success_at,
            covered_utc_day_start=row.covered_utc_day_start, covered_utc_day_end=row.covered_utc_day_end,
            error_message=err_msg,
            reason=f"成交账本同步已过期（超过 {max_sync_age_minutes} 分钟，STALE，Fail Closed）",
        )

    if row.covered_utc_day_start is None or row.covered_utc_day_end is None:
        return ScopedLedgerSyncInfo(
            exchange=ex, environment=env, account_id=acct,
            status=LedgerSyncStatus.STALE, stored_status=stored.value,
            trusted=False, is_complete=True,
            last_attempt_at=row.last_attempt_at, last_success_at=row.last_success_at,
            covered_utc_day_start=row.covered_utc_day_start, covered_utc_day_end=row.covered_utc_day_end,
            error_message=err_msg,
            reason="成交账本缺少 UTC 日窗口覆盖时间（STALE，Fail Closed）",
        )

    if row.covered_utc_day_end < row.covered_utc_day_start:
        return ScopedLedgerSyncInfo(
            exchange=ex, environment=env, account_id=acct,
            status=LedgerSyncStatus.PARTIAL, stored_status=stored.value,
            trusted=False, is_complete=False,
            last_attempt_at=row.last_attempt_at, last_success_at=row.last_success_at,
            covered_utc_day_start=row.covered_utc_day_start, covered_utc_day_end=row.covered_utc_day_end,
            error_message=err_msg,
            reason="成交账本覆盖区间无效（结束时间早于开始时间，PARTIAL，Fail Closed）",
        )

    if (
        row.covered_utc_day_start > req_day_start
        or row.covered_utc_day_end < req_day_start
        or (now_ref - row.covered_utc_day_end) > max_age_delta
        or (row.last_success_at - row.covered_utc_day_end) > timedelta(seconds=60)
    ):
        return ScopedLedgerSyncInfo(
            exchange=ex, environment=env, account_id=acct,
            status=LedgerSyncStatus.STALE, stored_status=stored.value,
            trusted=False, is_complete=True,
            last_attempt_at=row.last_attempt_at, last_success_at=row.last_success_at,
            covered_utc_day_start=row.covered_utc_day_start, covered_utc_day_end=row.covered_utc_day_end,
            error_message=err_msg,
            reason="成交账本未覆盖当前完整 UTC 日窗口或覆盖截止时间落后于最新同步时间（STALE，Fail Closed）",
        )

    return ScopedLedgerSyncInfo(
        exchange=ex, environment=env, account_id=acct,
        status=LedgerSyncStatus.OK, stored_status=stored.value,
        trusted=True, is_complete=True,
        last_attempt_at=row.last_attempt_at, last_success_at=row.last_success_at,
        covered_utc_day_start=row.covered_utc_day_start, covered_utc_day_end=row.covered_utc_day_end,
        error_message="",
        reason="",
    )


def get_runtime_ledger_sync_state(
    db=None,
    *,
    exchange: str = "",
    environment: str = "",
    account_id: str = "",
    now_utc: datetime | None = None,
    max_sync_age_minutes: int = DEFAULT_MAX_SYNC_AGE_MINUTES,
) -> tuple[bool | None, datetime | None, str]:
    """Scoped ledger sync state reader backed strictly by persisted LedgerSyncState.

    NEVER falls back to process-global runtime_status['fills'].
    """
    if db is None or not _is_valid_scope(*_normalize_scope(exchange, environment, account_id)):
        return None, None, ""
    info = get_scoped_ledger_sync_state(
        db,
        exchange=exchange,
        environment=environment,
        account_id=account_id,
        now_utc=now_utc,
        max_sync_age_minutes=max_sync_age_minutes,
    )
    if info.trusted:
        return True, info.last_success_at, info.reason
    if info.status in (
        LedgerSyncStatus.FAILED,
        LedgerSyncStatus.PARTIAL,
        LedgerSyncStatus.UNSUPPORTED,
        LedgerSyncStatus.STALE,
        LedgerSyncStatus.SYNCING,
        LedgerSyncStatus.NEVER_SYNCED,
    ):
        return False, info.last_success_at, info.reason
    return None, info.last_success_at, info.reason


@dataclass(frozen=True)
class ScopedPnLSummary:
    exchange: str
    environment: str
    account_id: str
    data_status: str  # 7-state: NEVER_SYNCED | SYNCING | OK | STALE | PARTIAL | FAILED | UNSUPPORTED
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
    sync_status: str = LedgerSyncStatus.NEVER_SYNCED.value
    ledger_sync_state: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "exchange": self.exchange,
            "environment": self.environment,
            "account_id": self.account_id,
            "data_status": self.data_status,
            "sync_status": self.sync_status,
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
            "ledger_sync_state": dict(self.ledger_sync_state),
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

    Trust is determined EXCLUSIVELY by persisted scoped LedgerSyncState (unless explicitly
    overridden via `ledger_sync_confirmed=True/False` in targeted unit tests), plus fill
    completeness checks. NEVER trusts global runtime_status['fills'] or historical fills/trades!
    """
    ex, env, acct = _normalize_scope(exchange, environment, account_id)
    now_ref = now_utc or utc_now_naive()
    req_day_start = since_utc or utc_day_start_naive(now_ref)

    if not _is_valid_scope(ex, env, acct):
        return ScopedPnLSummary(
            exchange=ex or "UNKNOWN",
            environment=env or "UNKNOWN",
            account_id=acct or "UNKNOWN",
            data_status=LedgerSyncStatus.NEVER_SYNCED.value,
            sync_status=LedgerSyncStatus.NEVER_SYNCED.value,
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

    legacy_q = db.query(Trade).filter(
        (Trade.account_id == "LEGACY") | (Trade.account_id == "UNKNOWN") | (Trade.account_id == "")
    )
    if since_utc is not None:
        legacy_q = legacy_q.filter(Trade.created_at >= since_utc)
    legacy_excluded_count = legacy_q.count()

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

    # Determine sync trust state BEFORE trusting any historical rows!
    if ledger_sync_confirmed is None:
        sync_info = get_scoped_ledger_sync_state(
            db,
            exchange=ex,
            environment=env,
            account_id=acct,
            now_utc=now_ref,
            max_sync_age_minutes=max_sync_age_minutes,
            required_utc_day_start=req_day_start,
        )
        sync_dict = sync_info.to_dict()
        if not sync_info.trusted:
            return ScopedPnLSummary(
                exchange=ex,
                environment=env,
                account_id=acct,
                data_status=sync_info.status.value,
                sync_status=sync_info.status.value,
                confirmed=False,
                realized_pnl=realized,
                unrealized_pnl=unrealized,
                trading_fee=trading_fee,
                funding_fee=funding_fee,
                net_pnl=net_pnl,
                fills_count=len(fills),
                legacy_excluded_count=legacy_excluded_count,
                unknown_reason=sync_info.reason,
                missing_fields_count=missing_fields_count,
                non_usdt_fees=non_usdt_fees_str,
                ledger_sync_state=sync_dict,
            )
    else:
        # Explicit caller override (used by targeted unit tests)
        sync_stale = (
            last_sync_at is not None
            and (now_ref - last_sync_at) > timedelta(minutes=max(1, int(max_sync_age_minutes)))
        )
        if ledger_sync_confirmed is False:
            sync_dict = {
                "exchange": ex, "environment": env, "account_id": acct,
                "status": LedgerSyncStatus.FAILED.value, "trusted": False,
                "is_complete": False, "reason": "成交账本同步失败（Fail Closed）",
            }
            return ScopedPnLSummary(
                exchange=ex, environment=env, account_id=acct,
                data_status=LedgerSyncStatus.FAILED.value,
                sync_status=LedgerSyncStatus.FAILED.value,
                confirmed=False,
                realized_pnl=realized, unrealized_pnl=unrealized,
                trading_fee=trading_fee, funding_fee=funding_fee, net_pnl=net_pnl,
                fills_count=len(fills), legacy_excluded_count=legacy_excluded_count,
                unknown_reason="成交账本同步失败，历史成交可能不完整（Fail Closed）",
                missing_fields_count=missing_fields_count,
                non_usdt_fees=non_usdt_fees_str,
                ledger_sync_state=sync_dict,
            )
        if sync_stale:
            sync_dict = {
                "exchange": ex, "environment": env, "account_id": acct,
                "status": LedgerSyncStatus.STALE.value, "trusted": False,
                "is_complete": True, "reason": f"成交账本同步已过期（超过 {max_sync_age_minutes} 分钟）",
            }
            return ScopedPnLSummary(
                exchange=ex, environment=env, account_id=acct,
                data_status=LedgerSyncStatus.STALE.value,
                sync_status=LedgerSyncStatus.STALE.value,
                confirmed=False,
                realized_pnl=realized, unrealized_pnl=unrealized,
                trading_fee=trading_fee, funding_fee=funding_fee, net_pnl=net_pnl,
                fills_count=len(fills), legacy_excluded_count=legacy_excluded_count,
                unknown_reason=f"成交账本同步已过期（超过 {max_sync_age_minutes} 分钟），无法确认最新净盈亏",
                missing_fields_count=missing_fields_count,
                non_usdt_fees=non_usdt_fees_str,
                ledger_sync_state=sync_dict,
            )
        sync_dict = {
            "exchange": ex, "environment": env, "account_id": acct,
            "status": LedgerSyncStatus.OK.value, "trusted": True,
            "is_complete": True, "reason": "",
        }

    # Ledger sync itself is OK & covers the UTC window; now check fill-level completeness
    if non_usdt_fee_totals or missing_fields_count > 0:
        reasons = []
        if non_usdt_fee_totals:
            reasons.append(f"存在未折算的非 USDT 手续费: {', '.join(sorted(non_usdt_fee_totals.keys()))}")
        if missing_fields_count > 0:
            reasons.append(f"存在 {missing_fields_count} 处缺失必要成交字段")
        return ScopedPnLSummary(
            exchange=ex, environment=env, account_id=acct,
            data_status=LedgerSyncStatus.PARTIAL.value,
            sync_status=LedgerSyncStatus.PARTIAL.value,
            confirmed=False,
            realized_pnl=realized, unrealized_pnl=unrealized,
            trading_fee=trading_fee, funding_fee=funding_fee, net_pnl=net_pnl,
            fills_count=len(fills), legacy_excluded_count=legacy_excluded_count,
            unknown_reason="；".join(reasons),
            missing_fields_count=missing_fields_count,
            non_usdt_fees=non_usdt_fees_str,
            ledger_sync_state=sync_dict,
        )

    # Zero fills or all valid fills with verified OK LedgerSyncState -> confirmed=True!
    return ScopedPnLSummary(
        exchange=ex, environment=env, account_id=acct,
        data_status=LedgerSyncStatus.OK.value,
        sync_status=LedgerSyncStatus.OK.value,
        confirmed=True,
        realized_pnl=realized, unrealized_pnl=unrealized,
        trading_fee=trading_fee, funding_fee=funding_fee, net_pnl=net_pnl,
        fills_count=len(fills), legacy_excluded_count=legacy_excluded_count,
        missing_fields_count=0,
        non_usdt_fees={},
        ledger_sync_state=sync_dict,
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
