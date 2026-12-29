"""Order lifecycle management, idempotency, protection, and restart recovery (P1-03 & P1-04)."""

from __future__ import annotations

import hashlib
import inspect
import logging
import threading
import uuid
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Any, Callable

from sqlalchemy.exc import IntegrityError

from app.adapters.base import ExchangeAdapter, to_canonical_swap_symbol
from app.decimal_utils import decimal_str, to_decimal
from app.exceptions import (
    OrderSubmissionError,
    OrderUnknownError,
    ProtectionError,
    redact_sensitive,
)
from app.execution.context import ExecutionContext
from app.execution.db_lock import begin_sqlite_immediate
from app.execution.order_state import (
    OrderState,
    ProtectionState,
    assert_order_transition,
)
from app.execution.position_ledger import (
    compute_strategy_position_attribution,
    norm_pos_side,
    record_intent_fills,
)
from app.models import ExecutionIntent, ProtectionOrder, RiskEvent, Trade
from app.risk.account_limits import account_risk_coordinator
from app.time_utils import utc_now_naive

logger = logging.getLogger(__name__)

ORPHAN_PROTECTION_MIN_AGE = timedelta(seconds=60)


def build_idempotency_key(
    *,
    exchange: str,
    environment: str,
    account_id: str,
    strategy_id: int | None,
    symbol: str,
    signal_candle_ts: int | None,
    action: str,
    manual_nonce: str = "",
) -> str:
    """Build deterministic idempotency key independent of wall-clock minute buckets."""
    norm_sym = to_canonical_swap_symbol(symbol)
    parts = [
        exchange.strip().lower(),
        environment.strip().lower(),
        account_id.strip(),
        str(strategy_id if strategy_id is not None else 0),
        norm_sym,
        str(signal_candle_ts if signal_candle_ts is not None else "no_ts"),
        action.strip().lower(),
    ]
    if manual_nonce:
        parts.append(f"m:{manual_nonce.strip()}")
    raw = "|".join(parts)
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
    return f"idem:{digest}"


def build_close_idempotency_key(
    *,
    exchange: str,
    environment: str,
    account_id: str,
    strategy_id: int | None,
    symbol: str,
    side: str,
    position_batch_id: str,
    signal_candle_ts: int | None,
    action: str,
    manual_nonce: str = "",
) -> str:
    """Build deterministic, symbol-distinct close idempotency key independent of execution_id."""
    norm_sym = to_canonical_swap_symbol(symbol)
    norm_side = norm_pos_side(side)
    parts = [
        "close",
        exchange.strip().lower(),
        environment.strip().lower(),
        account_id.strip(),
        str(strategy_id if strategy_id is not None else 0),
        norm_sym,
        norm_side,
        (position_batch_id or "no_batch").strip(),
        str(signal_candle_ts if signal_candle_ts is not None else "no_ts"),
        action.strip().lower(),
    ]
    if manual_nonce:
        parts.append(f"m:{manual_nonce.strip()}")
    raw = "|".join(parts)
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
    return f"idemc:{digest}"


def make_exchange_client_order_id(exchange: str, idempotency_key: str, *, prefix: str = "jx") -> str:
    """Build an exchange-compliant alphanumeric client_order_id (<= 32 chars for OKX/Binance/Bybit)."""
    clean_prefix = "".join(ch for ch in (prefix or "jx") if ch.isalnum())[:4] or "jx"
    ex_tag = (exchange or "x").strip().lower()[:2]
    digest = hashlib.sha256(f"{exchange}:{idempotency_key}".encode("utf-8")).hexdigest()[:24]
    return f"{clean_prefix}{ex_tag}{digest}"[:32]


def _parse_order_fill_info(
    order: dict[str, Any] | None,
    requested_qty: Decimal,
) -> tuple[OrderState, Decimal, Decimal | None, Decimal, bool]:
    """Parse ccxt order dict into (OrderState, filled_qty, avg_price, fee_usdt, remaining_cancelled).

    STRICT P1-03 RULE:
    - NEVER infer `filled_qty = requested_qty` when `filled` is missing or invalid!
    - Missing `filled` on a closed/filled order enters `OrderState.UNKNOWN` (pending reconciliation).
    - `remaining_cancelled=True` when exchange status is canceled/expired after a partial fill.
    """
    if not isinstance(order, dict):
        return OrderState.UNKNOWN, Decimal("0"), None, Decimal("0"), False

    status_raw = str(order.get("status") or "").lower().strip()
    filled_raw = order.get("filled")
    has_explicit_filled = filled_raw not in (None, "")
    filled = to_decimal(filled_raw, default=Decimal("0")) if has_explicit_filled else Decimal("0")
    amount = to_decimal(order.get("amount"), default=requested_qty)
    avg_raw = order.get("average") or order.get("price")
    avg_price = to_decimal(avg_raw, default=None) if avg_raw not in (None, "") else None
    fee_dict = order.get("fee") if isinstance(order.get("fee"), dict) else {}
    fee_cost = to_decimal(fee_dict.get("cost"), default=Decimal("0"))

    if status_raw in ("closed", "filled"):
        if not has_explicit_filled or filled <= 0:
            # Missing or zero filled on a closed/filled order -> MUST reconcile, NEVER guess requested_qty!
            return OrderState.UNKNOWN, Decimal("0"), avg_price, fee_cost, False
        target_qty = amount if amount > 0 else requested_qty
        if target_qty > 0 and filled < target_qty:
            return OrderState.PARTIALLY_FILLED, filled, avg_price, fee_cost, True
        return OrderState.FILLED, filled, avg_price, fee_cost, False

    if status_raw in ("canceled", "cancelled", "expired"):
        if has_explicit_filled and filled > 0:
            return OrderState.PARTIALLY_FILLED, filled, avg_price, fee_cost, True
        if not has_explicit_filled:
            # Canceled without explicit filled field -> treat as CANCELLED only if no ambiguity,
            # or if explicitly 0 -> CANCELLED
            return OrderState.CANCELLED, Decimal("0"), avg_price, fee_cost, True
        return OrderState.CANCELLED, Decimal("0"), avg_price, fee_cost, True

    if status_raw in ("rejected", "failed"):
        return OrderState.REJECTED, Decimal("0"), avg_price, fee_cost, True

    if has_explicit_filled and filled > 0:
        if amount > 0 and filled >= amount:
            return OrderState.FILLED, filled, avg_price, fee_cost, False
        return OrderState.PARTIALLY_FILLED, filled, avg_price, fee_cost, False

    if status_raw in ("open", "submitted", "new", "partially_filled") or (order.get("id") and status_raw != "unknown"):
        return OrderState.SUBMITTED, Decimal("0"), avg_price, fee_cost, False

    return OrderState.UNKNOWN, Decimal("0"), avg_price, fee_cost, False


def _extract_order_fill_info(order: dict[str, Any] | None, requested_qty: Decimal) -> tuple[OrderState, Decimal, Decimal | None, Decimal]:
    """Backward-compatible wrapper returning (OrderState, filled_qty, avg_price, fee_usdt)."""
    state, filled, avg_price, fee_cost, _ = _parse_order_fill_info(order, requested_qty)
    return state, filled, avg_price, fee_cost


@dataclass
class OrderExecutionOutcome:
    intent: ExecutionIntent | None
    order_state: OrderState
    protection_state: ProtectionState
    reused_existing: bool = False
    order_id: str = ""
    client_order_id: str = ""
    filled_quantity: Decimal = Decimal("0")
    average_price: Decimal | None = None
    fee_usdt: Decimal = Decimal("0")
    tp_order_id: str = ""
    sl_order_id: str = ""
    error_message: str = ""
    emergency_blocked: bool = False
    post_verify_ok: bool = True
    remaining_cancelled: bool = False
    attribution_blocked: bool = False
    is_flat: bool = False


class OrderService:
    """Manages persistent ExecutionIntent lifecycle, idempotency, TP/SL protection, and recovery."""

    def __init__(self) -> None:
        self._close_locks: dict[tuple[str, str, str, int, str, str], threading.RLock] = {}
        self._close_locks_guard = threading.Lock()

    def get_close_lock(
        self,
        *,
        exchange: str,
        environment: str,
        account_id: str,
        strategy_id: int | None,
        symbol: str,
        side: str,
    ) -> threading.RLock:
        key = (
            exchange.strip().lower(),
            environment.strip().lower(),
            account_id.strip(),
            int(strategy_id or 0),
            to_canonical_swap_symbol(symbol),
            norm_pos_side(side),
        )
        with self._close_locks_guard:
            lk = self._close_locks.get(key)
            if lk is None:
                lk = threading.RLock()
                self._close_locks[key] = lk
            return lk

    _get_close_lock = get_close_lock

    def get_or_create_intent(
        self,
        db,
        *,
        context: ExecutionContext,
        symbol: str,
        action: str,
        side: str,
        quantity: Decimal,
        planned_price: Decimal,
        signal_candle_ts: int | None,
        tp_price: Decimal | None = None,
        sl_price: Decimal | None = None,
        manual_nonce: str = "",
    ) -> tuple[ExecutionIntent, bool]:
        """Persist a new ExecutionIntent before exchange call, or return existing matching intent."""
        idem_key = build_idempotency_key(
            exchange=context.exchange,
            environment=context.environment,
            account_id=context.account_id,
            strategy_id=context.strategy_id,
            symbol=symbol,
            signal_candle_ts=signal_candle_ts,
            action=action,
            manual_nonce=manual_nonce,
        )
        existing = db.query(ExecutionIntent).filter(ExecutionIntent.idempotency_key == idem_key).first()
        if existing is not None:
            return existing, True

        prefix = "jxO" if action.startswith("open") else "jxC"
        cid = make_exchange_client_order_id(context.exchange, idem_key, prefix=prefix)
        intent = ExecutionIntent(
            intent_id=uuid.uuid4().hex[:16],
            idempotency_key=idem_key,
            client_order_id=cid,
            exchange=context.exchange,
            environment=context.environment,
            account_id=context.account_id,
            strategy_id=context.strategy_id,
            execution_id=context.execution_id,
            symbol=to_canonical_swap_symbol(symbol),
            action=action,
            side=side,
            signal_candle_ts=signal_candle_ts,
            order_state=OrderState.RISK_APPROVED.value,
            protection_state=ProtectionState.PENDING.value if action.startswith("open") else ProtectionState.NONE.value,
            requested_quantity=decimal_str(quantity),
            filled_quantity="0",
            protected_quantity="0",
            tp_protected_quantity="0",
            sl_protected_quantity="0",
            planned_price=decimal_str(planned_price),
            tp_price=decimal_str(tp_price) if tp_price is not None else "",
            sl_price=decimal_str(sl_price) if sl_price is not None else "",
        )
        db.add(intent)
        try:
            db.commit()
            db.refresh(intent)
            return intent, False
        except IntegrityError:
            db.rollback()
            existing = db.query(ExecutionIntent).filter(ExecutionIntent.idempotency_key == idem_key).one()
            return existing, True

    def _sync_reservation_for_intent(
        self,
        intent: ExecutionIntent,
        *,
        order_state: OrderState,
        filled_qty: Decimal,
        remaining_cancelled: bool = False,
        reservation_id: str | None = None,
    ) -> None:
        """Keep AccountRiskCoordinator reservation strictly consistent with intent state."""
        scope = (intent.exchange, intent.environment, intent.account_id)
        req_qty = to_decimal(intent.requested_quantity, default=Decimal("0"))
        planned_px = to_decimal(intent.planned_price, default=Decimal("0"))

        res_ids = set()
        if reservation_id:
            res_ids.add(reservation_id)
        res_ids.add(f"intent:{intent.intent_id}")
        by_idem = account_risk_coordinator.get_by_idempotency_key(scope, intent.idempotency_key)
        if by_idem is not None:
            res_ids.add(by_idem.reservation_id)

        if order_state in (OrderState.FILLED, OrderState.CANCELLED, OrderState.REJECTED) or (
            order_state == OrderState.PARTIALLY_FILLED and remaining_cancelled
        ):
            for rid in res_ids:
                account_risk_coordinator.release(rid)
            account_risk_coordinator.release_by_idempotency_key(scope, intent.idempotency_key)
        elif order_state == OrderState.PARTIALLY_FILLED:
            rem = max(Decimal("0"), req_qty - filled_qty)
            for rid in res_ids:
                account_risk_coordinator.update_fill(
                    rid,
                    remaining_notional=rem * planned_px,
                    remaining_contracts=rem,
                )
        elif order_state == OrderState.UNKNOWN:
            for rid in res_ids:
                account_risk_coordinator.mark_unknown(rid)

    def _norm_pos_side(self, side: Any) -> str:
        s = str(side or "").strip().lower()
        if s in ("buy", "long"):
            return "long"
        if s in ("sell", "short"):
            return "short"
        return s

    def _compute_local_protection_totals(self, db, intent: ExecutionIntent) -> tuple[Decimal, Decimal, bool]:
        """Return (active_tp_qty, active_sl_qty, has_unknown) from ProtectionOrder rows, deduplicated by (leg, order_id)."""
        rows = (
            db.query(ProtectionOrder)
            .filter(ProtectionOrder.intent_id == intent.intent_id)
            .all()
        )
        if rows:
            tp_qty = Decimal("0")
            sl_qty = Decimal("0")
            seen_oids: set[tuple[str, str]] = set()
            for r in rows:
                if r.status != "ACTIVE":
                    continue
                oid = str(r.exchange_order_id or "").strip()
                if oid:
                    k = (r.leg, oid)
                    if k in seen_oids:
                        continue
                    seen_oids.add(k)
                q = to_decimal(r.quantity, default=Decimal("0"))
                if r.leg == "tp":
                    tp_qty += q
                elif r.leg == "sl":
                    sl_qty += q
            has_unknown = any(r.status == "UNKNOWN" for r in rows)
            return tp_qty, sl_qty, has_unknown
        # Backward-compatible fallback for legacy intents created before protection_orders existed
        prot_legacy = to_decimal(getattr(intent, "protected_quantity", "0"), default=Decimal("0"))
        tp_qty = to_decimal(getattr(intent, "tp_protected_quantity", "0"), default=Decimal("0"))
        sl_qty = to_decimal(getattr(intent, "sl_protected_quantity", "0"), default=Decimal("0"))
        if tp_qty <= 0 and prot_legacy > 0:
            tp_qty = prot_legacy
        if sl_qty <= 0 and prot_legacy > 0:
            sl_qty = prot_legacy
        has_unknown = intent.protection_state == ProtectionState.UNKNOWN.value
        return tp_qty, sl_qty, has_unknown

    def _sync_intent_protection_summary(
        self,
        db,
        intent: ExecutionIntent,
        *,
        target_qty: Decimal,
        errors: list[str] | None = None,
    ) -> ProtectionState:
        """Update intent's independent TP/SL protected quantities & ProtectionState without overwriting historical IDs."""
        tp_qty, sl_qty, has_unknown = self._compute_local_protection_totals(db, intent)
        intent.tp_protected_quantity = decimal_str(tp_qty)
        intent.sl_protected_quantity = decimal_str(sl_qty)
        intent.protected_quantity = decimal_str(min(tp_qty, sl_qty))

        err_list = [str(e) for e in (errors or []) if e]
        if has_unknown:
            intent.protection_state = ProtectionState.UNKNOWN.value
            if err_list:
                intent.error_message = "止盈止损保护单状态未知（已阻断）: " + "; ".join(err_list)
            elif not intent.error_message:
                intent.error_message = "止盈止损保护单存在未知状态订单，已阻断恢复与开仓"
        elif target_qty <= 0:
            intent.protection_state = ProtectionState.CANCELLED.value
            intent.error_message = ""
        elif tp_qty >= target_qty and sl_qty >= target_qty:
            intent.protection_state = ProtectionState.PROTECTED.value
            intent.error_message = ""
        elif tp_qty > 0 or sl_qty > 0:
            intent.protection_state = ProtectionState.PARTIAL.value
            if err_list:
                intent.error_message = "止盈止损保护单仅部分创建成功: " + "; ".join(err_list)
            elif not intent.error_message:
                intent.error_message = f"保护单数量不足（目标 {target_qty}，TP={tp_qty}，SL={sl_qty}）"
        else:
            intent.protection_state = ProtectionState.UNPROTECTED.value
            intent.error_message = "止盈止损保护单创建失败: " + ("; ".join(err_list) or "交易所未返回保护单 ID")
        intent.updated_at = utc_now_naive()
        return ProtectionState(intent.protection_state)

    def _record_protection_order(
        self,
        db,
        intent: ExecutionIntent,
        *,
        leg: str,
        order_id: str,
        quantity: Decimal,
        trigger_price: Decimal | str,
        status: str = "ACTIVE",
        client_order_id: str = "",
        error_message: str = "",
    ) -> ProtectionOrder:
        """Persist a ProtectionOrder row and backfill intent historical tp/sl_order_id ONLY if empty."""
        po = ProtectionOrder(
            intent_id=intent.intent_id,
            exchange=intent.exchange,
            environment=intent.environment,
            account_id=intent.account_id,
            symbol=intent.symbol,
            side=intent.side,
            leg=leg,
            exchange_order_id=str(order_id or ""),
            client_order_id=str(client_order_id or ""),
            trigger_price=decimal_str(trigger_price) if isinstance(trigger_price, Decimal) else str(trigger_price or ""),
            quantity=decimal_str(quantity),
            status=status,
            error_message=str(error_message or ""),
        )
        db.add(po)
        # Preserve historical IDs: NEVER overwrite non-empty intent.tp_order_id / sl_order_id!
        if status == "ACTIVE" and order_id:
            if leg == "tp" and not intent.tp_order_id:
                intent.tp_order_id = str(order_id)
            elif leg == "sl" and not intent.sl_order_id:
                intent.sl_order_id = str(order_id)
        return po

    def _make_protection_client_order_id(self, intent: ExecutionIntent, leg: str, seq: int) -> str:
        prefix = "jT" if leg == "tp" else "jS"
        digest = hashlib.sha256(f"{intent.intent_id}:{leg}:{seq}".encode("utf-8")).hexdigest()[:22]
        return f"{prefix}{digest}"[:32]

    def _trigger_prices_match(self, expected_raw: Any, actual_raw: Any) -> bool:
        """Verify trigger price ownership match (strict Decimal comparison; missing price never matches)."""
        if expected_raw in (None, "") or actual_raw in (None, ""):
            return False
        exp = to_decimal(expected_raw, default=None)
        act = to_decimal(actual_raw, default=None)
        if exp is None or act is None or exp <= 0 or act <= 0:
            return False
        return abs(exp - act) <= max(Decimal("1e-8"), exp * Decimal("0.0005"))

    def _is_order_confirmed_terminal_on_exchange(
        self,
        adapter: ExchangeAdapter,
        intent: ExecutionIntent,
        po: ProtectionOrder,
    ) -> bool:
        """Confirm via fetch_order whether an absent ACTIVE protection order is truly cancelled/closed.

        Round 3 Blocker D2: MUST strictly verify returned order identity (id or clientOrderId)
        and symbol; wrong-order terminal responses NEVER confirm cancellation!
        """
        if not po.exchange_order_id and not po.client_order_id:
            return False
        try:
            ord_info = adapter.fetch_order(
                po.exchange_order_id or "",
                intent.symbol,
                client_order_id=po.client_order_id or "",
            )
            if not isinstance(ord_info, dict):
                return False
            ret_id = str(ord_info.get("id") or "").strip()
            info_dict = ord_info.get("info") if isinstance(ord_info.get("info"), dict) else {}
            ret_cid = str(
                ord_info.get("clientOrderId")
                or info_dict.get("algoClOrdId")
                or info_dict.get("clientOrderId")
                or info_dict.get("orderLinkId")
                or ""
            ).strip()
            id_matches = bool(
                (po.exchange_order_id and ret_id and ret_id == po.exchange_order_id)
                or (po.client_order_id and ret_cid and ret_cid == po.client_order_id)
            )
            if not id_matches:
                return False
            ret_sym = ord_info.get("symbol")
            if ret_sym and to_canonical_swap_symbol(str(ret_sym)) != to_canonical_swap_symbol(intent.symbol):
                return False
            st = str(ord_info.get("status") or "").strip().lower()
            return st in ("canceled", "cancelled", "expired", "closed", "filled", "rejected")
        except Exception:
            return False

    def reconcile_protection(self, db, intent: ExecutionIntent, adapter: ExchangeAdapter) -> ProtectionState:
        """Verify live remaining position & exchange protection orders before filling ONLY the missing TP/SL gap (v2.1.2 P1-01)."""
        scope = (intent.exchange, intent.environment, intent.account_id)
        with account_risk_coordinator.account_lock(scope):
            db.refresh(intent)
            if not intent.action.startswith("open"):
                return ProtectionState(intent.protection_state)

            filled_qty = to_decimal(intent.filled_quantity, default=Decimal("0"))
            if filled_qty <= 0:
                return ProtectionState(intent.protection_state)

            # 1. Verify current remaining position on exchange BEFORE placing any recovery protection!
            try:
                live_positions = adapter.fetch_positions(intent.symbol)
            except Exception as exc:
                intent.protection_state = ProtectionState.UNKNOWN.value
                intent.error_message = f"恢复前核实剩余仓位失败（未知状态已阻断）: {redact_sensitive(exc)}"
                intent.updated_at = utc_now_naive()
                self._record_risk_event(db, intent, "protection_unknown", "critical", intent.error_message)
                db.commit()
                return ProtectionState.UNKNOWN

            remaining_pos = sum(
                (
                    abs(to_decimal(p.get("contracts"), default=Decimal("0")))
                    for p in (live_positions or [])
                    if to_canonical_swap_symbol(p.get("symbol", "")) == to_canonical_swap_symbol(intent.symbol)
                    and self._norm_pos_side(p.get("side", "")) == self._norm_pos_side(intent.side)
                ),
                Decimal("0"),
            )
            if remaining_pos <= 0:
                # Position is already closed on exchange -> DO NOT place any protection orders!
                if getattr(adapter, "supports_protection_cancel_by_id", False) is True:
                    outcome, cleanup_err = self._cancel_orphans_when_flat(
                        db, scope, intent.symbol, intent.side, adapter
                    )
                    if outcome == "failed":
                        intent.protection_state = ProtectionState.UNKNOWN.value
                        intent.error_message = f"仓位已归零但残留保护单未清理: {cleanup_err}"
                        intent.updated_at = utc_now_naive()
                        self._record_risk_event(db, intent, "protection_unknown", "critical", intent.error_message)
                        db.commit()
                        return ProtectionState.UNKNOWN
                    if outcome == "deferred":
                        return ProtectionState(intent.protection_state)
                for po in db.query(ProtectionOrder).filter(
                    ProtectionOrder.intent_id == intent.intent_id,
                    ProtectionOrder.status.in_(["ACTIVE", "UNKNOWN"]),
                ).all():
                    po.status = "CANCELLED"
                    po.updated_at = utc_now_naive()
                intent.protection_state = ProtectionState.CANCELLED.value
                intent.error_message = ""
                intent.updated_at = utc_now_naive()
                db.commit()
                return ProtectionState.CANCELLED

            target_qty = min(filled_qty, remaining_pos)

            # 2. Verify existing exchange protection orders BEFORE placing any recovery protection!
            try:
                ex_orders = adapter.fetch_protection_orders(intent.symbol, intent.side)
            except Exception as exc:
                intent.protection_state = ProtectionState.UNKNOWN.value
                intent.error_message = f"恢复前核实交易所保护单失败（未知状态已阻断）: {redact_sensitive(exc)}"
                intent.updated_at = utc_now_naive()
                self._record_risk_event(db, intent, "protection_unknown", "critical", intent.error_message)
                db.commit()
                return ProtectionState.UNKNOWN

            # Review Item D-3: If adapter cannot list exchange protection orders (returns None/non-list),
            # we CANNOT verify existing protection orders -> MUST block as UNKNOWN instead of blindly submitting!
            if not isinstance(ex_orders, list):
                intent.protection_state = ProtectionState.UNKNOWN.value
                intent.error_message = "适配器不支持查询交易所保护单（返回 None），无法核实已有保护单归属与数量，已阻断恢复"
                intent.updated_at = utc_now_naive()
                self._record_risk_event(db, intent, "protection_unknown", "critical", intent.error_message)
                db.commit()
                return ProtectionState.UNKNOWN

            # Deduplicate raw exchange orders by (leg, order_id) first (Review Item E-2)
            all_ex_orders: list[dict[str, Any]] = []
            seen_ex_keys: set[tuple[str, str]] = set()
            for eo in ex_orders:
                if not isinstance(eo, dict):
                    continue
                leg = str(eo.get("leg") or "").strip().lower()
                if leg not in ("tp", "sl"):
                    continue
                oid = str(eo.get("order_id") or "").strip()
                cid = str(eo.get("client_order_id") or "").strip()
                qty_val = to_decimal(eo.get("quantity"), default=Decimal("0"))
                if qty_val <= 0:
                    continue
                if oid:
                    dk = (leg, oid)
                    if dk in seen_ex_keys:
                        continue
                    seen_ex_keys.add(dk)
                all_ex_orders.append({
                    "order_id": oid,
                    "client_order_id": cid,
                    "leg": leg,
                    "quantity": qty_val,
                    "trigger_price": str(eo.get("trigger_price") or ""),
                    "matched": False,
                })

            # Review Item E-1: Exclude orders claimed by OTHER intents AND only count other intents'
            # protection quantity that is VERIFIED PRESENT in the current exchange snapshot!
            other_intent_rows = (
                db.query(ProtectionOrder)
                .filter(
                    ProtectionOrder.exchange == intent.exchange,
                    ProtectionOrder.environment == intent.environment,
                    ProtectionOrder.account_id == intent.account_id,
                    ProtectionOrder.symbol == intent.symbol,
                    ProtectionOrder.side == intent.side,
                    ProtectionOrder.intent_id != intent.intent_id,
                    ProtectionOrder.status.in_(["ACTIVE", "UNKNOWN"]),
                )
                .all()
            )
            other_claimed_oids = {r.exchange_order_id for r in other_intent_rows if r.exchange_order_id}
            other_claimed_cids = {r.client_order_id for r in other_intent_rows if r.client_order_id}

            other_active_tp_qty = Decimal("0")
            other_active_sl_qty = Decimal("0")
            norm_ex: list[dict[str, Any]] = []
            for eo in all_ex_orders:
                is_other = (eo["order_id"] and eo["order_id"] in other_claimed_oids) or (
                    eo["client_order_id"] and eo["client_order_id"] in other_claimed_cids
                )
                if is_other:
                    if eo["leg"] == "tp":
                        other_active_tp_qty += eo["quantity"]
                    elif eo["leg"] == "sl":
                        other_active_sl_qty += eo["quantity"]
                    continue
                norm_ex.append(eo)

            local_rows = (
                db.query(ProtectionOrder)
                .filter(ProtectionOrder.intent_id == intent.intent_id)
                .all()
            )

            # First pass: match existing local ACTIVE/UNKNOWN rows
            for po in local_rows:
                if po.status not in ("ACTIVE", "UNKNOWN"):
                    continue
                matched_eo = None
                for eo in norm_ex:
                    if eo["matched"] or eo["leg"] != po.leg:
                        continue
                    if po.exchange_order_id and eo["order_id"] and po.exchange_order_id == eo["order_id"]:
                        matched_eo = eo
                        break
                    if po.client_order_id and eo["client_order_id"] and po.client_order_id == eo["client_order_id"]:
                        matched_eo = eo
                        break
                if matched_eo is not None:
                    matched_eo["matched"] = True
                    po.status = "ACTIVE"
                    if matched_eo["order_id"] and not po.exchange_order_id:
                        po.exchange_order_id = matched_eo["order_id"]
                    po.quantity = decimal_str(matched_eo["quantity"])
                    po.error_message = ""
                    po.updated_at = utc_now_naive()
                    if po.leg == "tp" and not intent.tp_order_id and po.exchange_order_id:
                        intent.tp_order_id = po.exchange_order_id
                    elif po.leg == "sl" and not intent.sl_order_id and po.exchange_order_id:
                        intent.sl_order_id = po.exchange_order_id
                elif po.status == "UNKNOWN":
                    # Round 3 Blocker D1: NEVER adopt by price/quantity alone!
                    # Ownership is ONLY verified by exchange_order_id or client_order_id (checked above).
                    # Keep status=UNKNOWN so recovery blocks instead of adopting manual orders or duplicating!
                    po.updated_at = utc_now_naive()
                else:
                    # Round 3 Blocker D2: Confirmed ACTIVE order absent from a single list snapshot!
                    # Only mark CANCELLED if fetch_order verifies BOTH matching order identity AND terminal status;
                    # otherwise transition to UNKNOWN and block to prevent duplicate submissions!
                    if self._is_order_confirmed_terminal_on_exchange(adapter, intent, po):
                        po.status = "CANCELLED"
                    else:
                        po.status = "UNKNOWN"
                        po.error_message = "已确认保护单在当前快照中不可见且未通过订单身份确认撤销，已转 UNKNOWN 阻断重复下单"
                    po.updated_at = utc_now_naive()

            # Second pass: import remaining unclaimed exchange orders ONLY when verifiable identity matches this intent!
            known_intent_oids = {x for x in (intent.tp_order_id, intent.sl_order_id) if x}
            for eo in norm_ex:
                if eo["matched"]:
                    continue
                if not (eo["order_id"] and eo["order_id"] in known_intent_oids):
                    continue
                exp_trig = intent.tp_price if eo["leg"] == "tp" else intent.sl_price
                self._record_protection_order(
                    db,
                    intent,
                    leg=eo["leg"],
                    order_id=eo["order_id"],
                    quantity=eo["quantity"],
                    trigger_price=eo["trigger_price"] or exp_trig,
                    status="ACTIVE",
                    client_order_id=eo["client_order_id"],
                )
            db.flush()

            # 3. Compute independent TP & SL targets and gaps (accounting for other intents on same position!)
            active_tp_qty, active_sl_qty, has_unknown = self._compute_local_protection_totals(db, intent)
            if has_unknown:
                intent.protection_state = ProtectionState.UNKNOWN.value
                intent.error_message = "存在状态未知的保护单且尚未在交易所确认（延迟可见或超时），已阻断重复下单"
                intent.updated_at = utc_now_naive()
                self._record_risk_event(db, intent, "protection_unknown", "critical", intent.error_message)
                db.commit()
                return ProtectionState.UNKNOWN

            tp_target = min(filled_qty, max(Decimal("0"), remaining_pos - other_active_tp_qty))
            sl_target = min(filled_qty, max(Decimal("0"), remaining_pos - other_active_sl_qty))
            eff_target_qty = min(tp_target, sl_target) if (tp_target > 0 and sl_target > 0) else max(tp_target, sl_target)
            tp_gap = max(Decimal("0"), tp_target - active_tp_qty)
            sl_gap = max(Decimal("0"), sl_target - active_sl_qty)

            if tp_gap <= 0 and sl_gap <= 0:
                st = self._sync_intent_protection_summary(db, intent, target_qty=eff_target_qty)
                db.commit()
                return st

            if not intent.tp_price or not intent.sl_price:
                st = self._sync_intent_protection_summary(
                    db, intent, target_qty=target_qty, errors=["缺少 TP/SL 触发价格配置"]
                )
                db.commit()
                return st

            tp_px = to_decimal(intent.tp_price)
            sl_px = to_decimal(intent.sl_price)

            # 4. Fill ONLY the missing gap!
            if tp_gap > 0 and sl_gap > 0 and tp_gap == sl_gap:
                return self.attach_protection(
                    db,
                    intent,
                    adapter,
                    size=tp_gap,
                    tp_price=tp_px,
                    sl_price=sl_px,
                    target_qty=target_qty,
                )

            # Single-sided gap or unequal gaps: place ONLY the missing leg(s) independently!
            intent.protection_state = ProtectionState.PROTECTING.value
            db.commit()
            errors: list[str] = []
            existing_count = db.query(ProtectionOrder).filter(ProtectionOrder.intent_id == intent.intent_id).count()
            seq = existing_count

            for leg, gap, trig_px in (("tp", tp_gap, tp_px), ("sl", sl_gap, sl_px)):
                if gap <= 0:
                    continue
                seq += 1
                cid = self._make_protection_client_order_id(intent, leg, seq)
                try:
                    res = adapter.place_single_protection(
                        intent.symbol,
                        intent.side,
                        leg,
                        gap,
                        trig_px,
                        client_order_id=cid,
                    )
                    oid = str((res or {}).get("order_id") or "")
                    r_status = str((res or {}).get("status") or "").strip().lower()
                    r_err = str((res or {}).get("error") or "")
                    if r_status == "unknown":
                        self._record_protection_order(
                            db, intent, leg=leg, order_id=oid, quantity=gap,
                            trigger_price=trig_px, status="UNKNOWN", client_order_id=cid,
                            error_message=r_err or f"{leg.upper()} 保护单状态未知",
                        )
                        errors.append(r_err or f"{leg.upper()} 状态未知")
                        self._record_risk_event(db, intent, "protection_unknown", "critical", f"{leg.upper()} 保护单状态未知: {r_err}")
                    elif oid:
                        self._record_protection_order(
                            db, intent, leg=leg, order_id=oid, quantity=gap,
                            trigger_price=trig_px, status="ACTIVE", client_order_id=cid,
                        )
                    else:
                        errors.append(r_err or f"{leg.upper()} 未返回保护单 ID")
                        self._record_risk_event(db, intent, "protection_failed", "critical", f"{leg.upper()} 补单失败: {r_err}")
                except OrderUnknownError as exc:
                    err_s = redact_sensitive(exc)
                    self._record_protection_order(
                        db, intent, leg=leg, order_id="", quantity=gap,
                        trigger_price=trig_px, status="UNKNOWN", client_order_id=cid,
                        error_message=err_s,
                    )
                    errors.append(f"{leg.upper()} 超时未知: {err_s}")
                    self._record_risk_event(db, intent, "protection_unknown", "critical", f"{leg.upper()} 保护单超时未知: {err_s}")
                except Exception as exc:
                    err_s = redact_sensitive(exc)
                    errors.append(f"{leg.upper()} 异常: {err_s}")
                    self._record_risk_event(db, intent, "protection_failed", "critical", f"{leg.upper()} 保护单异常: {err_s}")

            db.flush()
            st = self._sync_intent_protection_summary(db, intent, target_qty=target_qty, errors=errors)
            db.commit()
            return st

    def _cancel_orphans_when_flat(
        self,
        db,
        scope: tuple[str, str, str],
        symbol: str,
        side: str,
        adapter: ExchangeAdapter,
    ) -> tuple[str, str]:
        """Cancel this system's leftover TP/SL for a (symbol, side) that has no position.

        Must be called with the account lock held. Only registered order IDs are cancelled, so
        manual orders are never touched. Returns (outcome, detail):
        - "done": nothing of ours is left on the exchange.
        - "deferred": too early to cancel safely; detail is set if an order is or may be live.
        - "failed": the exchange could not be queried or did not confirm the cancellation.
        """
        ex, env, acct = scope
        rows = (
            db.query(ProtectionOrder)
            .filter(
                ProtectionOrder.exchange == ex,
                ProtectionOrder.environment == env,
                ProtectionOrder.account_id == acct,
                ProtectionOrder.symbol == symbol,
                ProtectionOrder.side == side,
            )
            .all()
        )
        open_rows = [r for r in rows if r.status in ("ACTIVE", "UNKNOWN")]
        if not open_rows:
            return "done", ""
        # Opens are submitted outside the account lock and position snapshots can lag a fill,
        # so a freshly protected position may briefly look flat.
        cutoff = utc_now_naive() - ORPHAN_PROTECTION_MIN_AGE
        recent_rows = [r for r in open_rows if r.created_at is not None and r.created_at > cutoff]

        try:
            live = adapter.fetch_protection_orders(symbol, side)
            if not isinstance(live, list):
                return "failed", "适配器未返回保护单列表"
            known_oids = {r.exchange_order_id for r in rows if r.exchange_order_id}
            known_cids = {r.client_order_id for r in rows if r.client_order_id}
            to_cancel = sorted({
                str(o["order_id"])
                for o in live
                if o.get("order_id")
                and (o["order_id"] in known_oids or (o.get("client_order_id") and o["client_order_id"] in known_cids))
            })
            cid_by_oid = {str(o.get("order_id")): str(o.get("client_order_id") or "") for o in live}
            if recent_rows:
                # An UNKNOWN order may have been accepted without being listed yet.
                if to_cancel or any(r.status == "UNKNOWN" for r in recent_rows):
                    return "deferred", f"{symbol} {side} 有刚挂出的保护单尚未清理，稍后自动重试"
                return "deferred", ""
            if (symbol, side) in self._live_position_keys(adapter.fetch_positions(symbol)):
                return "deferred", f"{symbol} {side} 持仓查询结果前后不一致，稍后自动重试"
            cancelled = adapter.cancel_protection_orders(symbol, to_cancel) if to_cancel else set()
        except Exception as exc:
            return "failed", redact_sensitive(exc)

        leftover_oids = set(to_cancel) - set(cancelled)
        leftover_cids = {cid_by_oid[o] for o in leftover_oids if cid_by_oid.get(o)}
        still_open_intents: set[str] = set()
        for row in rows:
            if row.exchange_order_id in leftover_oids or row.client_order_id in leftover_cids:
                row.status = "ACTIVE"
                still_open_intents.add(row.intent_id)
            elif row.status in ("ACTIVE", "UNKNOWN"):
                row.status = "CANCELLED"
            else:
                continue
            row.updated_at = utc_now_naive()
        closed_intent_ids = {r.intent_id for r in open_rows} - still_open_intents
        for intent in db.query(ExecutionIntent).filter(ExecutionIntent.intent_id.in_(closed_intent_ids)).all():
            intent.protection_state = ProtectionState.CANCELLED.value
            intent.error_message = ""
            intent.updated_at = utc_now_naive()
        db.commit()
        if cancelled:
            logger.info("Cancelled %d orphaned TP/SL orders on %s %s %s", len(cancelled), ex, symbol, side)
        if leftover_oids:
            return "failed", f"{symbol} {side} 有 {len(leftover_oids)} 张残留保护单未确认撤销"
        return "done", ""

    def _live_position_keys(self, positions: list[dict[str, Any]] | None) -> set[tuple[str, str]]:
        return {
            (to_canonical_swap_symbol(p.get("symbol", "")), self._norm_pos_side(p.get("side", "")))
            for p in positions or []
            if abs(to_decimal(p.get("contracts"), default=Decimal("0"))) > 0
        }

    def cleanup_orphan_protection(
        self,
        db,
        *,
        scope: tuple[str, str, str],
        adapter: ExchangeAdapter,
        symbol: str | None = None,
        block_on_deferred: bool = False,
    ) -> list[str]:
        """Cancel leftover TP/SL whose position is gone, so they cannot hit a later position.

        Covers separate TP/SL orders, where OKX does not cancel the other leg after a fill.
        Returns error messages for sides that could not be cleaned. Callers that need the exchange
        to be clear right now must pass block_on_deferred=True, so that orders left for a later
        retry are reported as well.
        """
        if getattr(adapter, "supports_protection_cancel_by_id", False) is not True:
            return []
        ex, env, acct = scope
        with account_risk_coordinator.account_lock(scope):
            query = db.query(ProtectionOrder.symbol, ProtectionOrder.side).filter(
                ProtectionOrder.exchange == ex,
                ProtectionOrder.environment == env,
                ProtectionOrder.account_id == acct,
                ProtectionOrder.status.in_(["ACTIVE", "UNKNOWN"]),
            )
            if symbol:
                query = query.filter(ProtectionOrder.symbol == symbol)
            keys = sorted({(r.symbol, r.side) for r in query.distinct().all()})
            if not keys:
                return []
            try:
                held = self._live_position_keys(adapter.fetch_positions(symbol))
            except Exception as exc:
                return [f"查询持仓失败: {redact_sensitive(exc)}"]
            errors: list[str] = []
            for sym, side in keys:
                if (sym, side) in held:
                    continue
                outcome, err = self._cancel_orphans_when_flat(db, scope, sym, side, adapter)
                if outcome == "deferred" and err and block_on_deferred:
                    errors.append(err)
                elif outcome == "failed":
                    errors.append(err)
                    db.add(RiskEvent(
                        exchange=ex,
                        environment=env,
                        account_id=acct,
                        event_type="orphan_protection_cleanup_failed",
                        severity="critical",
                        symbol=sym,
                        message=f"{sym} {side} 已无持仓但残留保护单清理失败: {err}",
                    ))
            db.commit()
            return errors

    def reconcile_intent(self, db, intent: ExecutionIntent, adapter: ExchangeAdapter) -> ExecutionIntent:
        """Query exchange as source of truth to reconcile an existing/unknown/partial intent."""
        if intent.action.startswith("close"):
            reconciled, _ = self.reconcile_close_intent(db, intent, adapter)
            if reconciled.order_state == OrderState.FILLED.value:
                post_ok, post_msg = self._finalize_close_protection_cleanup(
                    db,
                    reconciled,
                    adapter,
                    pre_live_qty=None,
                    has_external_excess=False,
                    qty_epsilon=Decimal("1e-8"),
                )
                if not post_ok:
                    # On recovery of a mixed position (strategy + manual/other), if this strategy's
                    # provable remaining is now 0, safely cancel ONLY this strategy's own protection IDs.
                    try:
                        live_pos = adapter.fetch_positions(reconciled.symbol)
                        attr = compute_strategy_position_attribution(
                            db,
                            exchange=reconciled.exchange,
                            environment=reconciled.environment,
                            account_id=reconciled.account_id,
                            strategy_id=reconciled.strategy_id,
                            symbol=reconciled.symbol,
                            side=reconciled.side,
                            live_positions=live_pos,
                        )
                        if attr.strategy_provable_qty <= Decimal("1e-8") and attr.live_qty > Decimal("1e-8"):
                            self._cancel_strategy_protection_by_id(db, reconciled, adapter)
                        elif post_msg:
                            self._record_risk_event(db, reconciled, "close_post_verify_mismatch", "critical", post_msg)
                            db.commit()
                    except Exception:
                        if post_msg:
                            self._record_risk_event(db, reconciled, "close_post_verify_mismatch", "critical", post_msg)
                            db.commit()
            return reconciled

        req_qty = to_decimal(intent.requested_quantity, default=Decimal("0"))
        remaining_cancelled = False
        try:
            order = adapter.fetch_order(
                intent.exchange_order_id or "",
                intent.symbol,
                client_order_id=intent.client_order_id,
            )
            new_state, parsed_filled, parsed_avg, parsed_fee, remaining_cancelled = _parse_order_fill_info(order, req_qty)
            if isinstance(order, dict) and order.get("id") and not intent.exchange_order_id:
                intent.exchange_order_id = str(order["id"])
            dedup_filled, dedup_avg, dedup_fee = record_intent_fills(db, intent, order)
            filled_qty = max(parsed_filled, dedup_filled)
            avg_price = dedup_avg
            fee_usdt = max(parsed_fee, dedup_fee)
            if new_state == OrderState.UNKNOWN and filled_qty > 0 and req_qty > 0 and filled_qty >= req_qty:
                new_state = OrderState.FILLED
            current = OrderState(intent.order_state)
            if new_state != current:
                try:
                    assert_order_transition(current, new_state)
                    intent.order_state = new_state.value
                except ValueError:
                    # Exchange truth overrides stale local state when reconciling UNKNOWN/SUBMITTING
                    intent.order_state = new_state.value
            intent.filled_quantity = decimal_str(filled_qty)
            if avg_price is not None:
                intent.average_fill_price = decimal_str(avg_price)
            intent.fee_usdt = decimal_str(fee_usdt)
            if new_state != OrderState.UNKNOWN:
                intent.error_message = ""
            intent.updated_at = utc_now_naive()
            db.commit()
            self._sync_reservation_for_intent(
                intent,
                order_state=new_state,
                filled_qty=filled_qty,
                remaining_cancelled=remaining_cancelled,
            )
        except Exception as exc:
            intent.error_message = f"对账查询失败: {redact_sensitive(exc)}"
            intent.updated_at = utc_now_naive()
            db.commit()
            return intent

        # If open intent has confirmed filled quantity, reconcile protection against live position & exchange orders!
        if intent.action.startswith("open"):
            filled_qty = to_decimal(intent.filled_quantity, default=Decimal("0"))
            if filled_qty > 0 and intent.tp_price and intent.sl_price:
                self.reconcile_protection(db, intent, adapter)
        return intent

    def _upsert_close_trade(
        self,
        db,
        intent: ExecutionIntent,
        *,
        order_state: OrderState,
        filled_qty: Decimal,
        avg_price: Decimal | None,
        fee_usdt: Decimal,
    ) -> None:
        """Persist or update a close Trade row without fabricating filled quantities or duplicating rows."""
        if intent.strategy_id is None:
            return
        if order_state in (OrderState.REJECTED, OrderState.UNKNOWN) and filled_qty <= 0:
            return
        if order_state == OrderState.CANCELLED and filled_qty <= 0:
            return

        existing = (
            db.query(Trade)
            .filter(
                Trade.exchange == intent.exchange,
                Trade.environment == intent.environment,
                Trade.account_id == intent.account_id,
                Trade.client_order_id == intent.client_order_id,
                Trade.action == "close",
            )
            .first()
        )
        px_val = float(avg_price) if avg_price is not None and avg_price > 0 else 0.0
        qty_val = float(filled_qty) if filled_qty > 0 else 0.0
        status_val = order_state.value.lower()
        if existing is not None:
            existing.status = status_val
            existing.quantity = qty_val
            if px_val > 0:
                existing.price = px_val
            if intent.exchange_order_id:
                existing.order_id = intent.exchange_order_id
            existing.fee = float(fee_usdt)
        else:
            db.add(Trade(
                strategy_id=intent.strategy_id,
                symbol=intent.symbol,
                side=intent.side,
                action="close",
                price=px_val,
                quantity=qty_val,
                order_id=intent.exchange_order_id or "",
                client_order_id=intent.client_order_id,
                pnl=None,
                status=status_val,
                fee=float(fee_usdt),
                exchange=intent.exchange,
                environment=intent.environment,
                account_id=intent.account_id,
                execution_id=intent.execution_id,
            ))

    def _cancel_strategy_protection_by_id(
        self,
        db,
        intent: ExecutionIntent,
        adapter: ExchangeAdapter,
    ) -> None:
        """Cancel ONLY this strategy's registered ProtectionOrder IDs when manual/other positions remain."""
        if getattr(adapter, "supports_protection_cancel_by_id", False) is not True:
            return
        if intent.strategy_id is None:
            return
        strat_intent_ids = [
            row[0]
            for row in db.query(ExecutionIntent.intent_id)
            .filter(
                ExecutionIntent.exchange == intent.exchange,
                ExecutionIntent.environment == intent.environment,
                ExecutionIntent.account_id == intent.account_id,
                ExecutionIntent.strategy_id == intent.strategy_id,
                ExecutionIntent.symbol == intent.symbol,
                ExecutionIntent.side == intent.side,
                ExecutionIntent.action.in_(["open_long", "open_short"]),
            )
            .all()
        ]
        if not strat_intent_ids:
            return
        prot_rows = (
            db.query(ProtectionOrder)
            .filter(
                ProtectionOrder.intent_id.in_(strat_intent_ids),
                ProtectionOrder.status.in_(["ACTIVE", "UNKNOWN"]),
            )
            .all()
        )
        oids = sorted({r.exchange_order_id for r in prot_rows if r.exchange_order_id})
        if not oids:
            return
        try:
            cancelled = adapter.cancel_protection_orders(intent.symbol, oids)
            for r in prot_rows:
                if r.exchange_order_id in cancelled:
                    r.status = "CANCELLED"
                    r.updated_at = utc_now_naive()
            db.commit()
        except Exception as exc:
            logger.warning(
                "Strategy-scoped TP/SL cancel-by-id warning on %s %s: %s",
                intent.exchange, intent.symbol, redact_sensitive(exc),
            )

    def _finalize_close_protection_cleanup(
        self,
        db,
        intent: ExecutionIntent,
        adapter: ExchangeAdapter,
        *,
        pre_live_qty: Decimal | None,
        has_external_excess: bool,
        qty_epsilon: Decimal,
    ) -> tuple[bool, str]:
        """Verify post-close remaining position BEFORE cancelling TP/SL protection orders.

        - NEVER cancels position-wide TP/SL while live position > 0 (protects manual/other strategies).
        - Returns (True, '') when confirmed flat or when strategy share closed cleanly with external excess.
        - Returns (False, reason) when post-close check fails or unexpected contracts remain.
        """
        norm_sym = to_canonical_swap_symbol(intent.symbol)
        norm_side = norm_pos_side(intent.side)
        filled_qty = to_decimal(intent.filled_quantity, default=Decimal("0"))

        try:
            post_pos = adapter.fetch_positions(norm_sym)
        except Exception as exc:
            msg = f"平仓后无法确认剩余仓位（已保留保护单待核对）: {redact_sensitive(exc)}"
            logger.warning("Post-close position verification failed on %s %s: %s", intent.exchange, norm_sym, msg)
            return False, msg

        rem_live = sum(
            (
                abs(to_decimal(pp.get("contracts"), default=Decimal("0")))
                for pp in (post_pos or [])
                if to_canonical_swap_symbol(pp.get("symbol", "")) == norm_sym
                and norm_pos_side(pp.get("side", "")) == norm_side
            ),
            Decimal("0"),
        )

        if rem_live <= qty_epsilon:
            try:
                adapter.cancel_position_tpsl(norm_sym, norm_side)
            except Exception as exc:
                logger.warning(
                    "Post-close TPSL cleanup warning on %s %s: %s",
                    intent.exchange, norm_sym, redact_sensitive(exc),
                )
            for po in (
                db.query(ProtectionOrder)
                .filter(
                    ProtectionOrder.exchange == intent.exchange,
                    ProtectionOrder.environment == intent.environment,
                    ProtectionOrder.account_id == intent.account_id,
                    ProtectionOrder.symbol == norm_sym,
                    ProtectionOrder.side == norm_side,
                    ProtectionOrder.status.in_(["ACTIVE", "UNKNOWN"]),
                )
                .all()
            ):
                po.status = "CANCELLED"
                po.updated_at = utc_now_naive()
            db.commit()
            return True, ""

        # Live position still > 0: NEVER call position-wide cancel_position_tpsl!
        if (
            has_external_excess
            and pre_live_qty is not None
            and rem_live <= max(Decimal("0"), pre_live_qty - filled_qty) + qty_epsilon
        ):
            self._cancel_strategy_protection_by_id(db, intent, adapter)
            return True, ""

        return False, (
            f"平仓回报已成交（{filled_qty}）但交易所仍有未预期剩余仓位 {rem_live}，已保留保护单待核对"
        )

    def reconcile_close_intent(
        self,
        db,
        intent: ExecutionIntent,
        adapter: ExchangeAdapter,
        *,
        qty_epsilon: Decimal = Decimal("1e-8"),
    ) -> tuple[ExecutionIntent, bool]:
        """Reconcile an existing close ExecutionIntent against exchange truth with fill deduplication."""
        req_qty = to_decimal(intent.requested_quantity, default=Decimal("0"))
        remaining_cancelled = False
        try:
            order = adapter.fetch_order(
                intent.exchange_order_id or "",
                intent.symbol,
                client_order_id=intent.client_order_id,
            )
            new_state, parsed_filled, parsed_avg, parsed_fee, remaining_cancelled = _parse_order_fill_info(order, req_qty)
            if isinstance(order, dict) and order.get("id") and not intent.exchange_order_id:
                intent.exchange_order_id = str(order["id"])
            dedup_filled, dedup_avg, dedup_fee = record_intent_fills(db, intent, order)
            filled_qty = max(parsed_filled, dedup_filled)
            avg_price = dedup_avg
            fee_usdt = max(parsed_fee, dedup_fee)

            if req_qty > 0 and filled_qty >= req_qty - qty_epsilon and new_state in (
                OrderState.PARTIALLY_FILLED,
                OrderState.SUBMITTED,
                OrderState.UNKNOWN,
            ):
                new_state = OrderState.FILLED
            elif new_state == OrderState.UNKNOWN and filled_qty > qty_epsilon and (req_qty <= 0 or filled_qty < req_qty - qty_epsilon):
                new_state = OrderState.PARTIALLY_FILLED

            current = OrderState(intent.order_state)
            if new_state != current:
                try:
                    assert_order_transition(current, new_state)
                    intent.order_state = new_state.value
                except ValueError:
                    intent.order_state = new_state.value

            intent.filled_quantity = decimal_str(filled_qty)
            if avg_price is not None:
                intent.average_fill_price = decimal_str(avg_price)
            intent.fee_usdt = decimal_str(fee_usdt)
            if new_state != OrderState.UNKNOWN:
                intent.error_message = ""
            intent.updated_at = utc_now_naive()
            self._upsert_close_trade(
                db,
                intent,
                order_state=new_state,
                filled_qty=filled_qty,
                avg_price=avg_price,
                fee_usdt=fee_usdt,
            )
            db.commit()
            return intent, remaining_cancelled
        except Exception as exc:
            intent.error_message = f"平仓对账查询失败: {redact_sensitive(exc)}"
            intent.updated_at = utc_now_naive()
            db.commit()
            return intent, False

    def execute_close_order(
        self,
        db,
        *,
        context: ExecutionContext,
        adapter: ExchangeAdapter,
        symbol: str,
        side: str,
        quantity: Decimal,
        position_batch_id: str,
        signal_candle_ts: int | None,
        pre_live_qty: Decimal | None = None,
        has_external_excess: bool = False,
        qty_epsilon: Decimal = Decimal("1e-8"),
        manual_nonce: str = "",
        live_positions: list[dict[str, Any]] | None = None,
        require_full_opposite_flat: bool = False,
    ) -> OrderExecutionOutcome:
        """Persistent, symbol-distinct, idempotent close-order lifecycle with SQLite BEGIN IMMEDIATE reservation."""
        norm_sym = to_canonical_swap_symbol(symbol)
        norm_side = norm_pos_side(side)
        action = "close_long" if norm_side == "long" else "close_short"
        close_lock = self._get_close_lock(
            exchange=context.exchange,
            environment=context.environment,
            account_id=context.account_id,
            strategy_id=context.strategy_id,
            symbol=norm_sym,
            side=norm_side,
        )

        with close_lock:
            eff_nonce = manual_nonce
            intent: ExecutionIntent | None = None

            # Loop at most twice: iteration 2 only runs if iteration 1 reconciled and archived
            # a terminal PARTIALLY_FILLED (remainder cancelled) intent into CLOSED.
            for _attempt in range(2):
                begin_sqlite_immediate(db)
                db.expire_all()

                # 1. Check ANY unresolved close intent inside the atomic write lock
                unresolved = (
                    db.query(ExecutionIntent)
                    .filter(
                        ExecutionIntent.exchange == context.exchange,
                        ExecutionIntent.environment == context.environment,
                        ExecutionIntent.account_id == context.account_id,
                        ExecutionIntent.strategy_id == context.strategy_id,
                        ExecutionIntent.symbol == norm_sym,
                        ExecutionIntent.side == norm_side,
                        ExecutionIntent.action == action,
                        ExecutionIntent.order_state.in_([
                            OrderState.RISK_APPROVED.value,
                            OrderState.SUBMITTING.value,
                            OrderState.SUBMITTED.value,
                            OrderState.PARTIALLY_FILLED.value,
                            OrderState.UNKNOWN.value,
                        ]),
                    )
                    .order_by(ExecutionIntent.created_at.desc(), ExecutionIntent.id.desc())
                    .first()
                )
                if unresolved is not None:
                    unresolved_id = unresolved.intent_id
                    unresolved_idem = unresolved.idempotency_key
                    prior_filled = to_decimal(unresolved.filled_quantity, default=Decimal("0"))
                    # Release SQLite write lock BEFORE performing network I/O (fetch_order)!
                    db.rollback()
                    unresolved = db.query(ExecutionIntent).filter(ExecutionIntent.intent_id == unresolved_id).one()
                    unresolved, rem_cancelled = self.reconcile_close_intent(
                        db, unresolved, adapter, qty_epsilon=qty_epsilon
                    )
                    u_state = OrderState(unresolved.order_state)
                    u_filled = to_decimal(unresolved.filled_quantity, default=Decimal("0"))
                    u_avg = to_decimal(unresolved.average_fill_price, default=None) if unresolved.average_fill_price else None
                    u_fee = to_decimal(unresolved.fee_usdt, default=Decimal("0"))

                    if u_state == OrderState.FILLED:
                        post_ok, post_msg = self._finalize_close_protection_cleanup(
                            db,
                            unresolved,
                            adapter,
                            pre_live_qty=pre_live_qty,
                            has_external_excess=has_external_excess,
                            qty_epsilon=qty_epsilon,
                        )
                        if not post_ok:
                            unresolved.error_message = post_msg
                            db.commit()
                        return OrderExecutionOutcome(
                            intent=unresolved,
                            order_state=u_state,
                            protection_state=ProtectionState(unresolved.protection_state),
                            reused_existing=True,
                            order_id=unresolved.exchange_order_id or "",
                            client_order_id=unresolved.client_order_id,
                            filled_quantity=u_filled,
                            average_price=u_avg,
                            fee_usdt=u_fee,
                            error_message=post_msg or unresolved.error_message or "",
                            post_verify_ok=post_ok,
                        )

                    cur_idem = build_close_idempotency_key(
                        exchange=context.exchange,
                        environment=context.environment,
                        account_id=context.account_id,
                        strategy_id=context.strategy_id,
                        symbol=norm_sym,
                        side=norm_side,
                        position_batch_id=position_batch_id,
                        signal_candle_ts=signal_candle_ts,
                        action=action,
                        manual_nonce=eff_nonce,
                    )
                    still_in_flight = u_state in (
                        OrderState.RISK_APPROVED,
                        OrderState.SUBMITTING,
                        OrderState.SUBMITTED,
                        OrderState.UNKNOWN,
                    ) or (u_state == OrderState.PARTIALLY_FILLED and not rem_cancelled)

                    if still_in_flight or (unresolved_idem == cur_idem and not (u_state == OrderState.PARTIALLY_FILLED and rem_cancelled)):
                        return OrderExecutionOutcome(
                            intent=unresolved,
                            order_state=u_state,
                            protection_state=ProtectionState(unresolved.protection_state),
                            reused_existing=True,
                            order_id=unresolved.exchange_order_id or "",
                            client_order_id=unresolved.client_order_id,
                            filled_quantity=u_filled,
                            average_price=u_avg,
                            fee_usdt=u_fee,
                            error_message=unresolved.error_message or f"复用未完成平仓意图 {unresolved.intent_id}（状态 {u_state.value}）",
                            remaining_cancelled=rem_cancelled,
                        )

                    if u_state == OrderState.PARTIALLY_FILLED and rem_cancelled:
                        unresolved.order_state = OrderState.CLOSED.value
                        unresolved.updated_at = utc_now_naive()
                        db.commit()
                        eff_nonce = eff_nonce or f"rem:{unresolved.intent_id}:{decimal_str(u_filled)}"

                    delta_filled = max(Decimal("0"), u_filled - prior_filled)
                    if delta_filled > 0 and live_positions is None:
                        quantity = max(Decimal("0"), quantity - delta_filled)
                    if live_positions is None and quantity <= qty_epsilon:
                        return OrderExecutionOutcome(
                            intent=unresolved,
                            order_state=u_state,
                            protection_state=ProtectionState(unresolved.protection_state),
                            reused_existing=True,
                            order_id=unresolved.exchange_order_id or "",
                            client_order_id=unresolved.client_order_id,
                            filled_quantity=u_filled,
                            average_price=u_avg,
                            fee_usdt=u_fee,
                            error_message=unresolved.error_message or "",
                            remaining_cancelled=rem_cancelled,
                        )
                    continue

                # 2. Re-verify attribution & closeable quantity atomically INSIDE BEGIN IMMEDIATE!
                if live_positions is not None:
                    attr = compute_strategy_position_attribution(
                        db,
                        exchange=context.exchange,
                        environment=context.environment,
                        account_id=context.account_id,
                        strategy_id=context.strategy_id,
                        symbol=norm_sym,
                        side=norm_side,
                        live_positions=live_positions,
                    )
                    if attr.status == "flat":
                        db.rollback()
                        return OrderExecutionOutcome(
                            intent=None,
                            order_state=OrderState.CANCELLED,
                            protection_state=ProtectionState.NONE,
                            is_flat=True,
                        )
                    blocked_by_opp = (
                        require_full_opposite_flat
                        and attr.live_qty > qty_epsilon
                        and attr.closeable_qty < attr.live_qty - qty_epsilon
                    )
                    if (
                        attr.status in ("unattributed", "ambiguous", "invalid_scope")
                        or attr.closeable_qty <= qty_epsilon
                        or blocked_by_opp
                    ):
                        reason = attr.reason or (
                            f"反向持仓 {norm_sym} {norm_side}（{attr.live_qty}）含非本策略可证明份额"
                            f"（本策略可平 {attr.closeable_qty}），已禁止自动反手平仓，请人工核对"
                            if blocked_by_opp
                            else f"无法证明 {norm_sym} {norm_side} 持仓归属本策略，已暂停策略自动平仓"
                        )
                        db.add(RiskEvent(
                            exchange=context.exchange,
                            environment=context.environment,
                            account_id=context.account_id,
                            strategy_id=context.strategy_id,
                            execution_id=context.execution_id,
                            event_type="close_attribution_blocked",
                            severity="critical" if attr.status == "ambiguous" else "warning",
                            symbol=norm_sym,
                            message=reason,
                        ))
                        db.commit()
                        return OrderExecutionOutcome(
                            intent=None,
                            order_state=OrderState.REJECTED,
                            protection_state=ProtectionState.NONE,
                            error_message=reason,
                            attribution_blocked=True,
                        )
                    quantity = attr.closeable_qty
                    position_batch_id = attr.position_batch_id
                    pre_live_qty = attr.live_qty
                    has_external_excess = attr.has_external_excess

                idem_key = build_close_idempotency_key(
                    exchange=context.exchange,
                    environment=context.environment,
                    account_id=context.account_id,
                    strategy_id=context.strategy_id,
                    symbol=norm_sym,
                    side=norm_side,
                    position_batch_id=position_batch_id,
                    signal_candle_ts=signal_candle_ts,
                    action=action,
                    manual_nonce=eff_nonce,
                )

                # 3. Check exact idempotency_key inside BEGIN IMMEDIATE
                existing = (
                    db.query(ExecutionIntent)
                    .filter(ExecutionIntent.idempotency_key == idem_key)
                    .first()
                )
                if existing is not None:
                    e_state = OrderState(existing.order_state)
                    e_filled = to_decimal(existing.filled_quantity, default=Decimal("0"))
                    e_avg = to_decimal(existing.average_fill_price, default=None) if existing.average_fill_price else None
                    e_fee = to_decimal(existing.fee_usdt, default=Decimal("0"))
                    e_oid = existing.exchange_order_id or ""
                    e_cid = existing.client_order_id
                    e_prot = ProtectionState(existing.protection_state)
                    e_err = existing.error_message or f"复用已有平仓意图 {existing.intent_id}（状态 {e_state.value}）"
                    db.rollback()
                    return OrderExecutionOutcome(
                        intent=existing,
                        order_state=e_state,
                        protection_state=e_prot,
                        reused_existing=True,
                        order_id=e_oid,
                        client_order_id=e_cid,
                        filled_quantity=e_filled,
                        average_price=e_avg,
                        fee_usdt=e_fee,
                        error_message=e_err,
                    )

                # 4. Atomically reserve close intent as SUBMITTING and commit (releases SQLite write lock!)
                cid = make_exchange_client_order_id(context.exchange, idem_key, prefix="jxC")
                intent = ExecutionIntent(
                    intent_id=uuid.uuid4().hex[:16],
                    idempotency_key=idem_key,
                    client_order_id=cid,
                    exchange=context.exchange,
                    environment=context.environment,
                    account_id=context.account_id,
                    strategy_id=context.strategy_id,
                    execution_id=context.execution_id,
                    symbol=norm_sym,
                    action=action,
                    side=norm_side,
                    signal_candle_ts=signal_candle_ts,
                    position_batch_id=position_batch_id or "",
                    order_state=OrderState.SUBMITTING.value,
                    protection_state=ProtectionState.NONE.value,
                    requested_quantity=decimal_str(quantity),
                    filled_quantity="0",
                    protected_quantity="0",
                    tp_protected_quantity="0",
                    sl_protected_quantity="0",
                    planned_price="0",
                )
                db.add(intent)
                try:
                    db.commit()
                    db.refresh(intent)
                    break
                except IntegrityError:
                    # Partial unique index `uq_intents_one_active_close` or `idempotency_key` caught a
                    # concurrent instance/process race: rollback and reconcile the winning intent!
                    db.rollback()
                    winner = (
                        db.query(ExecutionIntent)
                        .filter(ExecutionIntent.idempotency_key == idem_key)
                        .first()
                    )
                    if winner is None:
                        winner = (
                            db.query(ExecutionIntent)
                            .filter(
                                ExecutionIntent.exchange == context.exchange,
                                ExecutionIntent.environment == context.environment,
                                ExecutionIntent.account_id == context.account_id,
                                ExecutionIntent.strategy_id == context.strategy_id,
                                ExecutionIntent.symbol == norm_sym,
                                ExecutionIntent.side == norm_side,
                                ExecutionIntent.action == action,
                                ExecutionIntent.order_state.in_([
                                    OrderState.RISK_APPROVED.value,
                                    OrderState.SUBMITTING.value,
                                    OrderState.SUBMITTED.value,
                                    OrderState.PARTIALLY_FILLED.value,
                                    OrderState.UNKNOWN.value,
                                ]),
                            )
                            .order_by(ExecutionIntent.created_at.desc(), ExecutionIntent.id.desc())
                            .first()
                        )
                    if winner is not None:
                        winner, rem_can = self.reconcile_close_intent(db, winner, adapter, qty_epsilon=qty_epsilon)
                        return OrderExecutionOutcome(
                            intent=winner,
                            order_state=OrderState(winner.order_state),
                            protection_state=ProtectionState(winner.protection_state),
                            reused_existing=True,
                            order_id=winner.exchange_order_id or "",
                            client_order_id=winner.client_order_id,
                            filled_quantity=to_decimal(winner.filled_quantity, default=Decimal("0")),
                            average_price=to_decimal(winner.average_fill_price, default=None) if winner.average_fill_price else None,
                            fee_usdt=to_decimal(winner.fee_usdt, default=Decimal("0")),
                            error_message=winner.error_message or "",
                            remaining_cancelled=rem_can,
                        )
                    return OrderExecutionOutcome(
                        intent=None,
                        order_state=OrderState.REJECTED,
                        protection_state=ProtectionState.NONE,
                        error_message="并发平仓意图冲突，已取消重复提交",
                        attribution_blocked=True,
                    )

            assert intent is not None

            # 5. Submit reduce-only close order to exchange (outside SQLite write lock)
            try:
                order = adapter.close_position(
                    norm_sym,
                    norm_side,
                    quantity,
                    client_order_id=intent.client_order_id,
                )
            except OrderUnknownError as exc:
                err_s = redact_sensitive(exc)
                intent.order_state = OrderState.UNKNOWN.value
                intent.error_message = f"平仓超时状态未知（保留保护单，下次先对账）: {err_s}"
                intent.updated_at = utc_now_naive()
                self._record_risk_event(db, intent, "close_order_unknown", "critical", intent.error_message)
                db.commit()
                return OrderExecutionOutcome(
                    intent=intent,
                    order_state=OrderState.UNKNOWN,
                    protection_state=ProtectionState.NONE,
                    order_id=intent.exchange_order_id or "",
                    client_order_id=intent.client_order_id,
                    filled_quantity=Decimal("0"),
                    error_message=intent.error_message,
                )
            except Exception as exc:
                err_s = redact_sensitive(exc)
                intent.order_state = OrderState.REJECTED.value
                intent.error_message = f"平仓被拒绝或失败: {err_s}"
                intent.updated_at = utc_now_naive()
                db.commit()
                return OrderExecutionOutcome(
                    intent=intent,
                    order_state=OrderState.REJECTED,
                    protection_state=ProtectionState.NONE,
                    order_id=intent.exchange_order_id or "",
                    client_order_id=intent.client_order_id,
                    filled_quantity=Decimal("0"),
                    error_message=intent.error_message,
                )

            # 6. Parse response + deduplicate fills (NEVER fabricate filled_qty = requested_qty!)
            new_state, parsed_filled, parsed_avg, parsed_fee, rem_cancelled = _parse_order_fill_info(order, quantity)
            intent.exchange_order_id = str((order or {}).get("id") or "") if isinstance(order, dict) else ""
            dedup_filled, dedup_avg, dedup_fee = record_intent_fills(db, intent, order)
            filled_qty = max(parsed_filled, dedup_filled)
            avg_price = dedup_avg
            fee_usdt = max(parsed_fee, dedup_fee)

            # Persist first-pass cumulative state on `intent` BEFORE optional second `fetch_order`
            # so a stale smaller-quantity `fetch_order` response can NEVER overwrite `avg_price` (B3).
            intent.filled_quantity = decimal_str(filled_qty)
            if avg_price is not None:
                intent.average_fill_price = decimal_str(avg_price)
            intent.fee_usdt = decimal_str(fee_usdt)

            # If exchange returned SUBMITTED or UNKNOWN with an order_id, query fetch_order once to resolve fill
            if new_state in (OrderState.SUBMITTED, OrderState.UNKNOWN) and intent.exchange_order_id:
                try:
                    checked = adapter.fetch_order(
                        intent.exchange_order_id,
                        norm_sym,
                        client_order_id=intent.client_order_id,
                    )
                    c_state, c_parsed_filled, _c_avg, c_fee, c_rem_can = _parse_order_fill_info(checked, quantity)
                    c_dedup_filled, c_dedup_avg, c_dedup_fee = record_intent_fills(db, intent, checked)
                    if c_state != OrderState.UNKNOWN or new_state == OrderState.UNKNOWN:
                        new_state = c_state
                        rem_cancelled = c_rem_can
                    filled_qty = max(filled_qty, c_parsed_filled, c_dedup_filled)
                    avg_price = c_dedup_avg
                    fee_usdt = max(fee_usdt, c_fee, c_dedup_fee)
                except Exception as fetch_exc:
                    logger.warning("Close order fill verification query failed: %s", redact_sensitive(fetch_exc))

            if quantity > 0 and filled_qty >= quantity - qty_epsilon and new_state in (
                OrderState.PARTIALLY_FILLED,
                OrderState.SUBMITTED,
                OrderState.UNKNOWN,
            ):
                new_state = OrderState.FILLED
            elif new_state == OrderState.UNKNOWN and filled_qty > qty_epsilon and filled_qty < quantity - qty_epsilon:
                new_state = OrderState.PARTIALLY_FILLED

            intent.order_state = new_state.value
            intent.filled_quantity = decimal_str(filled_qty)
            if avg_price is not None:
                intent.average_fill_price = decimal_str(avg_price)
            intent.fee_usdt = decimal_str(fee_usdt)
            if new_state == OrderState.UNKNOWN and not intent.error_message:
                intent.error_message = "平仓回执未确认有效成交数量，已进入 UNKNOWN 待对账状态（保留保护单）"
                self._record_risk_event(db, intent, "close_fill_unconfirmed", "critical", intent.error_message)
            intent.updated_at = utc_now_naive()
            self._upsert_close_trade(
                db,
                intent,
                order_state=new_state,
                filled_qty=filled_qty,
                avg_price=avg_price,
                fee_usdt=fee_usdt,
            )
            db.commit()

            # 6. Post-close verification & protection cleanup ONLY when confirmed FILLED!
            post_ok = True
            post_msg = ""
            if new_state == OrderState.FILLED:
                post_ok, post_msg = self._finalize_close_protection_cleanup(
                    db,
                    intent,
                    adapter,
                    pre_live_qty=pre_live_qty,
                    has_external_excess=has_external_excess,
                    qty_epsilon=qty_epsilon,
                )
                if not post_ok:
                    intent.error_message = post_msg
                    intent.updated_at = utc_now_naive()
                    self._record_risk_event(db, intent, "close_post_verify_mismatch", "critical", post_msg)
                    db.commit()

            return OrderExecutionOutcome(
                intent=intent,
                order_state=new_state,
                protection_state=ProtectionState.NONE,
                reused_existing=False,
                order_id=intent.exchange_order_id or "",
                client_order_id=intent.client_order_id,
                filled_quantity=filled_qty,
                average_price=avg_price,
                fee_usdt=fee_usdt,
                error_message=post_msg or intent.error_message or "",
                post_verify_ok=post_ok,
                remaining_cancelled=rem_cancelled,
            )

    def attach_protection(
        self,
        db,
        intent: ExecutionIntent,
        adapter: ExchangeAdapter,
        *,
        size: Decimal,
        tp_price: Decimal,
        sl_price: Decimal,
        target_qty: Decimal | None = None,
    ) -> ProtectionState:
        """Attach TP/SL strictly for actual filled (unprotected) quantity, tracking each leg independently."""
        if size <= 0:
            return ProtectionState(intent.protection_state)

        eff_target = target_qty if target_qty is not None else to_decimal(intent.filled_quantity, default=size)
        intent.protection_state = ProtectionState.PROTECTING.value
        db.commit()

        existing_cnt = db.query(ProtectionOrder).filter(ProtectionOrder.intent_id == intent.intent_id).count()
        tp_cid = self._make_protection_client_order_id(intent, "tp", existing_cnt + 1)
        sl_cid = self._make_protection_client_order_id(intent, "sl", existing_cnt + 2)

        try:
            # Pass deterministic client_order_ids when adapter.place_tp_sl accepts them (Round 3 Blocker D1)
            place_fn = adapter.place_tp_sl
            extra_kw: dict[str, Any] = {}
            try:
                sig = inspect.signature(place_fn)
                if "tp_client_order_id" in sig.parameters:
                    extra_kw["tp_client_order_id"] = tp_cid
                if "sl_client_order_id" in sig.parameters:
                    extra_kw["sl_client_order_id"] = sl_cid
            except (TypeError, ValueError):
                pass
            tpsl = place_fn(intent.symbol, intent.side, size, tp_price, sl_price, **extra_kw)
            tp_id = str((tpsl or {}).get("tp_order_id") or "")
            sl_id = str((tpsl or {}).get("sl_order_id") or "")
            tp_unknown = bool((tpsl or {}).get("tp_unknown"))
            sl_unknown = bool((tpsl or {}).get("sl_unknown"))
            errors = [str(e) for e in ((tpsl or {}).get("errors") or []) if e]
            # An OCO carries both legs under one client ID; store the ID actually sent so that
            # a timed-out order can still be claimed for both legs.
            tp_cid = str((tpsl or {}).get("tp_client_order_id") or tp_cid)
            sl_cid = str((tpsl or {}).get("sl_client_order_id") or sl_cid)

            if tp_id:
                self._record_protection_order(
                    db, intent, leg="tp", order_id=tp_id, quantity=size,
                    trigger_price=tp_price, status="ACTIVE", client_order_id=tp_cid,
                )
            elif tp_unknown:
                self._record_protection_order(
                    db, intent, leg="tp", order_id="", quantity=size,
                    trigger_price=tp_price, status="UNKNOWN", client_order_id=tp_cid,
                    error_message="; ".join(errors) or "TP 保护单超时状态未知",
                )
                self._record_risk_event(db, intent, "protection_unknown", "critical", "TP 保护单超时状态未知")

            if sl_id:
                self._record_protection_order(
                    db, intent, leg="sl", order_id=sl_id, quantity=size,
                    trigger_price=sl_price, status="ACTIVE", client_order_id=sl_cid,
                )
            elif sl_unknown:
                self._record_protection_order(
                    db, intent, leg="sl", order_id="", quantity=size,
                    trigger_price=sl_price, status="UNKNOWN", client_order_id=sl_cid,
                    error_message="; ".join(errors) or "SL 保护单超时状态未知",
                )
                self._record_risk_event(db, intent, "protection_unknown", "critical", "SL 保护单超时状态未知")

            db.flush()
            st = self._sync_intent_protection_summary(db, intent, target_qty=eff_target, errors=errors)
            if st in (ProtectionState.PARTIAL, ProtectionState.UNPROTECTED):
                self._record_risk_event(db, intent, "protection_failed", "critical", intent.error_message)
            db.commit()
            return st
        except OrderUnknownError as exc:
            err_s = redact_sensitive(exc)
            self._record_protection_order(
                db, intent, leg="tp", order_id="", quantity=size,
                trigger_price=tp_price, status="UNKNOWN", client_order_id=tp_cid, error_message=err_s,
            )
            self._record_protection_order(
                db, intent, leg="sl", order_id="", quantity=size,
                trigger_price=sl_price, status="UNKNOWN", client_order_id=sl_cid, error_message=err_s,
            )
            intent.protection_state = ProtectionState.UNKNOWN.value
            intent.error_message = f"止盈止损保护单超时状态未知（已阻断）: {err_s}"
            self._record_risk_event(db, intent, "protection_unknown", "critical", intent.error_message)
            db.commit()
            return ProtectionState.UNKNOWN
        except Exception as exc:
            intent.protection_state = ProtectionState.FAILED.value
            intent.error_message = f"止盈止损保护单异常: {redact_sensitive(exc)}"
            self._record_risk_event(db, intent, "protection_failed", "critical", intent.error_message)
            db.commit()
            return ProtectionState.FAILED

    def execute_open_order(
        self,
        db,
        *,
        context: ExecutionContext,
        adapter: ExchangeAdapter,
        symbol: str,
        side: str,
        quantity: Decimal,
        leverage: int,
        planned_price: Decimal,
        tp_price: Decimal,
        sl_price: Decimal,
        signal_candle_ts: int | None,
        reservation_id: str | None = None,
        manual_nonce: str = "",
    ) -> OrderExecutionOutcome:
        """Full open-order lifecycle: persist intent -> submit -> verify fill -> attach protection."""
        action = "open_long" if side == "long" else "open_short"
        intent, existed = self.get_or_create_intent(
            db,
            context=context,
            symbol=symbol,
            action=action,
            side=side,
            quantity=quantity,
            planned_price=planned_price,
            signal_candle_ts=signal_candle_ts,
            tp_price=tp_price,
            sl_price=sl_price,
            manual_nonce=manual_nonce,
        )

        # Duplicate / retry of existing intent: NEVER blindly resubmit; reconcile first!
        if existed:
            state = OrderState(intent.order_state)
            # Release any redundant newly-created reservation that does NOT belong to an active/UNKNOWN existing intent
            existing_res = account_risk_coordinator.get_by_idempotency_key(
                context.account_scope_key, intent.idempotency_key
            )
            if reservation_id and (existing_res is None or reservation_id != existing_res.reservation_id):
                if state not in (OrderState.UNKNOWN, OrderState.SUBMITTING, OrderState.SUBMITTED, OrderState.PARTIALLY_FILLED):
                    account_risk_coordinator.release(reservation_id)
                elif existing_res is not None:
                    # Existing intent already owns its own reservation -> release the duplicate one
                    account_risk_coordinator.release(reservation_id)

            if state in (OrderState.SUBMITTING, OrderState.SUBMITTED, OrderState.PARTIALLY_FILLED, OrderState.UNKNOWN):
                intent = self.reconcile_intent(db, intent, adapter)
                state = OrderState(intent.order_state)
            elif reservation_id:
                # Existing intent is already FILLED/CANCELLED/REJECTED -> ensure caller's reservation is released
                account_risk_coordinator.release(reservation_id)
            return OrderExecutionOutcome(
                intent=intent,
                order_state=state,
                protection_state=ProtectionState(intent.protection_state),
                reused_existing=True,
                order_id=intent.exchange_order_id or "",
                client_order_id=intent.client_order_id,
                filled_quantity=to_decimal(intent.filled_quantity, default=Decimal("0")),
                average_price=to_decimal(intent.average_fill_price, default=None) if intent.average_fill_price else None,
                fee_usdt=to_decimal(intent.fee_usdt, default=Decimal("0")),
                tp_order_id=intent.tp_order_id or "",
                sl_order_id=intent.sl_order_id or "",
                error_message=intent.error_message or f"复用已有交易意图 {intent.intent_id}（当前状态 {state.value}）",
            )

        # Final linearizable authorization gate BEFORE submitting to exchange (no DB write tx across network I/O)
        authorized, stop_reason = account_risk_coordinator.authorize_risk_submission(
            db,
            scope=context.account_scope_key,
            intent_id=intent.intent_id,
            symbol=intent.symbol,
            side=side,
            reservation_id=reservation_id,
        )
        if not authorized:
            intent.order_state = OrderState.CANCELLED.value
            intent.protection_state = ProtectionState.NONE.value
            intent.error_message = stop_reason
            if reservation_id:
                account_risk_coordinator.release(reservation_id)
            db.commit()
            return OrderExecutionOutcome(
                intent=intent,
                order_state=OrderState.CANCELLED,
                protection_state=ProtectionState.NONE,
                order_id="",
                client_order_id=intent.client_order_id,
                error_message=stop_reason,
                emergency_blocked=True,
            )

        # Transition to SUBMITTING and commit BEFORE network call (no DB lock across network I/O)
        assert_order_transition(OrderState(intent.order_state), OrderState.SUBMITTING)
        intent.order_state = OrderState.SUBMITTING.value
        db.commit()

        # Submit to exchange while registered as in-flight
        try:
            order = adapter.place_order(
                symbol,
                side,
                quantity,
                leverage,
                client_order_id=intent.client_order_id,
                reduce_only=False,
            )
        except OrderUnknownError as exc:
            # Timeout / uncertain outcome: mark UNKNOWN, keep reservation, attempt immediate reconcile!
            intent.order_state = OrderState.UNKNOWN.value
            intent.error_message = redact_sensitive(exc)
            if reservation_id:
                account_risk_coordinator.mark_unknown(reservation_id)
            self._record_risk_event(db, intent, "order_unknown", "critical", intent.error_message)
            db.commit()
            return OrderExecutionOutcome(
                intent=intent,
                order_state=OrderState.UNKNOWN,
                protection_state=ProtectionState(intent.protection_state),
                order_id=intent.exchange_order_id or "",
                client_order_id=intent.client_order_id,
                error_message=intent.error_message,
            )
        except Exception as exc:
            # Definite submission failure: mark REJECTED and release reservation
            intent.order_state = OrderState.REJECTED.value
            intent.protection_state = ProtectionState.NONE.value
            intent.error_message = redact_sensitive(exc)
            if reservation_id:
                account_risk_coordinator.release(reservation_id)
            db.commit()
            raise OrderSubmissionError(intent.error_message) from None
        finally:
            account_risk_coordinator.finish_risk_submission(intent.intent_id)

        # Parse exchange response (STRICT P1-03: never infer requested_qty when filled is missing!)
        new_state, parsed_filled, parsed_avg, parsed_fee, remaining_cancelled = _parse_order_fill_info(order, quantity)
        intent.exchange_order_id = str((order or {}).get("id") or "")
        dedup_filled, dedup_avg, dedup_fee = record_intent_fills(db, intent, order)
        filled_qty = max(parsed_filled, dedup_filled)
        avg_price = dedup_avg if dedup_avg is not None else parsed_avg
        fee_usdt = max(parsed_fee, dedup_fee)
        intent.order_state = new_state.value
        intent.filled_quantity = decimal_str(filled_qty)
        if avg_price is not None:
            intent.average_fill_price = decimal_str(avg_price)
        intent.fee_usdt = decimal_str(fee_usdt)

        # If order returned SUBMITTED or UNKNOWN (e.g. missing filled qty on closed order) with an order_id,
        # query exchange order details immediately to resolve actual filled quantity.
        if new_state in (OrderState.SUBMITTED, OrderState.UNKNOWN) and intent.exchange_order_id:
            try:
                checked = adapter.fetch_order(
                    intent.exchange_order_id,
                    intent.symbol,
                    client_order_id=intent.client_order_id,
                )
                c_state, c_filled, c_avg, c_fee, c_rem_can = _parse_order_fill_info(checked, quantity)
                if c_state != OrderState.UNKNOWN or new_state == OrderState.UNKNOWN:
                    new_state, filled_qty, remaining_cancelled = c_state, c_filled, c_rem_can
                    if c_avg is not None:
                        avg_price = c_avg
                        intent.average_fill_price = decimal_str(c_avg)
                    fee_usdt = c_fee
                    intent.order_state = new_state.value
                    intent.filled_quantity = decimal_str(filled_qty)
                    intent.fee_usdt = decimal_str(fee_usdt)
            except Exception as fetch_exc:
                logger.warning("Order fill verification query failed: %s", redact_sensitive(fetch_exc))

        if new_state == OrderState.UNKNOWN and not intent.error_message:
            intent.error_message = "交易所未返回有效成交数量，已进入待对账状态（保留风险额度，禁止猜测数量创建保护单）"
            self._record_risk_event(db, intent, "fill_qty_unconfirmed", "critical", intent.error_message)

        # Post-submit emergency stop reconciliation for in-flight / partially filled orders
        from app.risk.emergency_service import is_emergency_stopped
        post_stopped, post_stop_reason = is_emergency_stopped(
            db,
            exchange=context.exchange,
            environment=context.environment,
            account_id=context.account_id,
        )
        if post_stopped:
            self._record_risk_event(
                db,
                intent,
                "emergency_inflight_reconcile",
                "critical",
                f"订单在途期间触发紧急停止（{post_stop_reason}），状态={new_state.value}，已成交={filled_qty}",
            )
            if new_state in (OrderState.SUBMITTED, OrderState.PARTIALLY_FILLED):
                try:
                    adapter.cancel_open_orders(intent.symbol, entry_only=True)
                except Exception as cancel_exc:
                    logger.warning("Failed to cancel remaining in-flight order during emergency stop: %s", redact_sensitive(cancel_exc))
                if intent.exchange_order_id:
                    try:
                        checked = adapter.fetch_order(
                            intent.exchange_order_id,
                            intent.symbol,
                            client_order_id=intent.client_order_id,
                        )
                        c_state, c_filled, c_avg, c_fee, c_rem_can = _parse_order_fill_info(checked, quantity)
                        new_state, filled_qty, remaining_cancelled = c_state, c_filled, c_rem_can
                        if c_avg is not None:
                            avg_price = c_avg
                            intent.average_fill_price = decimal_str(c_avg)
                        fee_usdt = c_fee
                        intent.order_state = new_state.value
                        intent.filled_quantity = decimal_str(filled_qty)
                        intent.fee_usdt = decimal_str(fee_usdt)
                    except Exception as fetch_exc:
                        logger.warning("Failed to reconcile in-flight order after emergency cancel: %s", redact_sensitive(fetch_exc))

        # Update reservation strictly according to confirmed fill state & remaining_cancelled
        self._sync_reservation_for_intent(
            intent,
            order_state=new_state,
            filled_qty=filled_qty,
            remaining_cancelled=remaining_cancelled,
            reservation_id=reservation_id,
        )

        db.commit()

        # Determine protection size: ONLY attach protection for CONFIRMED filled_qty > 0 (never guess on UNKNOWN!)
        prot_state = ProtectionState(intent.protection_state)
        if new_state in (OrderState.FILLED, OrderState.PARTIALLY_FILLED) and filled_qty > 0:
            prot_state = self.attach_protection(
                db,
                intent,
                adapter,
                size=filled_qty,
                tp_price=tp_price,
                sl_price=sl_price,
            )
        elif new_state in (OrderState.CANCELLED, OrderState.REJECTED):
            intent.protection_state = ProtectionState.NONE.value
            prot_state = ProtectionState.NONE
            db.commit()

        # Persist Trade record for actual filled/submitted orders (not for zero-fill cancelled)
        if context.strategy_id is not None and new_state not in (OrderState.CANCELLED, OrderState.REJECTED):
            trade = Trade(
                strategy_id=context.strategy_id or 0,
                symbol=intent.symbol,
                side=side,
                action="open",
                price=float(avg_price if avg_price is not None else planned_price),
                quantity=float(filled_qty if filled_qty > 0 else quantity),
                order_id=intent.exchange_order_id or "",
                client_order_id=intent.client_order_id,
                tp_price=float(tp_price),
                sl_price=float(sl_price),
                tp_order_id=intent.tp_order_id or "",
                sl_order_id=intent.sl_order_id or "",
                fee=float(fee_usdt),
                status=new_state.value.lower(),
                exchange=context.exchange,
                environment=context.environment,
                account_id=context.account_id,
                execution_id=context.execution_id,
                protection_state=prot_state.value,
            )
            db.add(trade)
            db.commit()

        return OrderExecutionOutcome(
            intent=intent,
            order_state=new_state,
            protection_state=prot_state,
            reused_existing=False,
            order_id=intent.exchange_order_id or "",
            client_order_id=intent.client_order_id,
            filled_quantity=filled_qty,
            average_price=avg_price,
            fee_usdt=fee_usdt,
            tp_order_id=intent.tp_order_id or "",
            sl_order_id=intent.sl_order_id or "",
            error_message=intent.error_message or "",
        )

    def verify_account_protection_coverage(
        self,
        db,
        *,
        scope: tuple[str, str, str],
        adapter: ExchangeAdapter,
    ) -> tuple[bool, str]:
        """Verify live remaining positions vs verifiable effective TP & SL quantities on exchange (Round 3 Blocker E1).

        Checks EVERY open live position on `scope` (including previously PROTECTED intents whose
        exchange protection orders may have vanished), persists downgraded protection_state in DB
        so blocks survive restarts, and returns (False, reason) whenever eff_tp < pos or eff_sl < pos.
        """
        ex, env, acct = scope
        with account_risk_coordinator.account_lock(scope):
            try:
                live_positions = adapter.fetch_positions()
            except Exception as exc:
                reason = f"门禁核实账户剩余仓位失败（Fail Closed）: {redact_sensitive(exc)}"
                return False, reason

            pos_by_key: dict[tuple[str, str], Decimal] = {}
            for p in live_positions or []:
                sym = to_canonical_swap_symbol(p.get("symbol", ""))
                side = self._norm_pos_side(p.get("side", ""))
                qty = abs(to_decimal(p.get("contracts"), default=Decimal("0")))
                if sym and side in ("long", "short") and qty > 0:
                    pos_by_key[(sym, side)] = pos_by_key.get((sym, side), Decimal("0")) + qty

            if not pos_by_key:
                return True, ""

            gaps: list[str] = []
            for (sym, side), rem_pos in sorted(pos_by_key.items()):
                try:
                    ex_orders = adapter.fetch_protection_orders(sym, side)
                except Exception as exc:
                    reason = f"核实 {sym} {side} 保护单失败（Fail Closed）: {redact_sensitive(exc)}"
                    return False, reason

                if not isinstance(ex_orders, list):
                    return False, f"适配器不支持查询 {sym} {side} 保护单，无法核实剩余仓位 {rem_pos} 的 TP/SL 覆盖"

                # Deduplicate live exchange protection orders by (leg, order_id)
                dedup_ex: list[dict[str, Any]] = []
                seen_ex: set[tuple[str, str]] = set()
                for eo in ex_orders:
                    if not isinstance(eo, dict):
                        continue
                    leg = str(eo.get("leg") or "").strip().lower()
                    if leg not in ("tp", "sl"):
                        continue
                    oid = str(eo.get("order_id") or "").strip()
                    cid = str(eo.get("client_order_id") or "").strip()
                    qty = to_decimal(eo.get("quantity"), default=Decimal("0"))
                    if qty <= 0:
                        continue
                    if oid:
                        if (leg, oid) in seen_ex:
                            continue
                        seen_ex.add((leg, oid))
                    dedup_ex.append({"leg": leg, "order_id": oid, "client_order_id": cid, "quantity": qty})

                # Re-verify all open FILLED/PARTIALLY_FILLED intents for (scope, sym, side) including PROTECTED ones!
                scope_intents = (
                    db.query(ExecutionIntent)
                    .filter(
                        ExecutionIntent.exchange == ex,
                        ExecutionIntent.environment == env,
                        ExecutionIntent.account_id == acct,
                        ExecutionIntent.symbol == sym,
                        ExecutionIntent.side == side,
                        ExecutionIntent.action.in_(["open_long", "open_short"]),
                        ExecutionIntent.order_state.in_([OrderState.FILLED.value, OrderState.PARTIALLY_FILLED.value]),
                    )
                    .all()
                )
                intent_ids = [i.intent_id for i in scope_intents]
                tracked_rows = (
                    db.query(ProtectionOrder)
                    .filter(
                        ProtectionOrder.intent_id.in_(intent_ids),
                        ProtectionOrder.status.in_(["ACTIVE", "UNKNOWN"]),
                    )
                    .all()
                    if intent_ids
                    else []
                )
                tracked_oids = {r.exchange_order_id for r in tracked_rows if r.exchange_order_id}
                tracked_cids = {r.client_order_id for r in tracked_rows if r.client_order_id}
                intent_map = {i.intent_id: i for i in scope_intents}

                # Downgrade any previously ACTIVE local ProtectionOrder that vanished from exchange!
                dirty_intents: set[str] = set()
                for po in tracked_rows:
                    if po.status != "ACTIVE":
                        continue
                    present = any(
                        eo["leg"] == po.leg
                        and (
                            (po.exchange_order_id and eo["order_id"] == po.exchange_order_id)
                            or (po.client_order_id and eo["client_order_id"] == po.client_order_id)
                        )
                        for eo in dedup_ex
                    )
                    if not present:
                        parent_intent = intent_map.get(po.intent_id)
                        if parent_intent is not None and self._is_order_confirmed_terminal_on_exchange(adapter, parent_intent, po):
                            po.status = "CANCELLED"
                        else:
                            po.status = "UNKNOWN"
                            po.error_message = "保护单在交易所快照中消失且未确认撤销，已转 UNKNOWN 阻断"
                        po.updated_at = utc_now_naive()
                        dirty_intents.add(po.intent_id)

                if dirty_intents:
                    db.flush()
                    for iid in dirty_intents:
                        it = intent_map[iid]
                        f_qty = to_decimal(it.filled_quantity, default=Decimal("0"))
                        self._sync_intent_protection_summary(db, it, target_qty=min(f_qty, rem_pos))

                # Sum verifiable effective TP & SL quantities on exchange for (sym, side)
                eff_tp = Decimal("0")
                eff_sl = Decimal("0")
                for eo in dedup_ex:
                    verified = bool(
                        (eo["order_id"] and eo["order_id"] in tracked_oids)
                        or (eo["client_order_id"] and eo["client_order_id"] in tracked_cids)
                    )
                    if not verified:
                        continue
                    if eo["leg"] == "tp":
                        eff_tp += eo["quantity"]
                    elif eo["leg"] == "sl":
                        eff_sl += eo["quantity"]

                if eff_tp < rem_pos or eff_sl < rem_pos:
                    msg = f"仓位 {sym} {side} 剩余 {rem_pos} 保护不足（有效 TP={eff_tp}, SL={eff_sl}）"
                    gaps.append(msg)
                    db.add(RiskEvent(
                        exchange=ex,
                        environment=env,
                        account_id=acct,
                        event_type="protection_coverage_gap",
                        severity="critical",
                        symbol=sym,
                        message=msg,
                    ))

            db.commit()
            if gaps:
                full_msg = "账户保护单覆盖不足（已阻断新增风险）：" + "；".join(gaps)
                return False, full_msg
            return True, ""

    def recover_unfinished_intents(
        self,
        db,
        adapter_resolver: Callable[[str, str, str], ExchangeAdapter],
    ) -> list[dict[str, Any]]:
        """Scan and reconcile all unfinished/unprotected intents AND verify live position TP/SL coverage."""
        unfinished_order_states = [
            OrderState.SUBMITTING.value,
            OrderState.SUBMITTED.value,
            OrderState.PARTIALLY_FILLED.value,
            OrderState.UNKNOWN.value,
        ]
        unfinished_prot_states = [
            ProtectionState.PENDING.value,
            ProtectionState.PROTECTING.value,
            ProtectionState.UNPROTECTED.value,
            ProtectionState.PARTIAL.value,
            ProtectionState.FAILED.value,
            ProtectionState.UNKNOWN.value,
        ]
        intents = (
            db.query(ExecutionIntent)
            .filter(
                (ExecutionIntent.order_state.in_(unfinished_order_states))
                | (
                    (ExecutionIntent.order_state == OrderState.FILLED.value)
                    & (ExecutionIntent.action.in_(["open_long", "open_short"]))
                    & (ExecutionIntent.protection_state.in_(unfinished_prot_states))
                )
            )
            .all()
        )
        # Round 3 Blocker E1: Also collect scopes of all active open intents (including PROTECTED ones)
        # so vanished exchange protection orders on previously PROTECTED intents are detected!
        active_open_scopes = {
            (row.exchange, row.environment, row.account_id)
            for row in db.query(ExecutionIntent.exchange, ExecutionIntent.environment, ExecutionIntent.account_id)
            .filter(
                ExecutionIntent.action.in_(["open_long", "open_short"]),
                ExecutionIntent.order_state.in_([OrderState.FILLED.value, OrderState.PARTIALLY_FILLED.value]),
            )
            .distinct()
            .all()
        }
        reports: list[dict[str, Any]] = []
        failed_scopes: dict[tuple[str, str, str], str] = {}
        touched_scopes: set[tuple[str, str, str]] = set(active_open_scopes)
        resolved_adapters: dict[tuple[str, str, str], ExchangeAdapter] = {}
        blocking_prot_states = {
            ProtectionState.UNPROTECTED.value,
            ProtectionState.PARTIAL.value,
            ProtectionState.FAILED.value,
            ProtectionState.UNKNOWN.value,
        }
        for intent in intents:
            scope = (intent.exchange, intent.environment, intent.account_id)
            touched_scopes.add(scope)
            try:
                adapter = resolved_adapters.get(scope)
                if adapter is None:
                    adapter = adapter_resolver(intent.exchange, intent.environment, intent.account_id)
                    resolved_adapters[scope] = adapter
                reconciled = self.reconcile_intent(db, intent, adapter)
                err_text = reconciled.error_message or ""
                filled_dec = to_decimal(reconciled.filled_quantity, default=Decimal("0"))
                prot_failed = (
                    reconciled.action.startswith("open")
                    and filled_dec > 0
                    and reconciled.protection_state in blocking_prot_states
                )
                if err_text.startswith(("对账查询失败", "平仓对账查询失败")) or reconciled.order_state == OrderState.UNKNOWN.value or prot_failed:
                    failed_scopes[scope] = err_text or (
                        f"意图 {reconciled.intent_id} 保护单状态异常 ({reconciled.protection_state})"
                        if prot_failed
                        else f"意图 {reconciled.intent_id} 仍处于 UNKNOWN 状态"
                    )
                    self._record_risk_event(
                        db,
                        reconciled,
                        "recovery_failed",
                        "critical",
                        f"启动/周期恢复对账失败，已阻断该账户新增开仓：{failed_scopes[scope]}",
                    )
                    db.commit()
                reports.append({
                    "intent_id": reconciled.intent_id,
                    "symbol": reconciled.symbol,
                    "order_state": reconciled.order_state,
                    "protection_state": reconciled.protection_state,
                    "filled_quantity": reconciled.filled_quantity,
                    "protected_quantity": reconciled.protected_quantity,
                    "tp_protected_quantity": getattr(reconciled, "tp_protected_quantity", "0"),
                    "sl_protected_quantity": getattr(reconciled, "sl_protected_quantity", "0"),
                    "error": err_text,
                })
            except Exception as exc:
                err_text = redact_sensitive(exc)
                failed_scopes[scope] = f"恢复适配器/对账失败: {err_text}"
                self._record_risk_event(
                    db,
                    intent,
                    "recovery_failed",
                    "critical",
                    f"启动/周期恢复对账异常，已阻断该账户新增开仓：{err_text}",
                )
                db.commit()
                reports.append({
                    "intent_id": intent.intent_id,
                    "symbol": intent.symbol,
                    "order_state": intent.order_state,
                    "protection_state": intent.protection_state,
                    "error": err_text,
                })

        # Verify account-level live remaining position vs effective TP/SL coverage across ALL touched scopes!
        for scope in sorted(touched_scopes):
            if scope in failed_scopes:
                continue
            try:
                adapter = resolved_adapters.get(scope)
                if adapter is None:
                    adapter = adapter_resolver(scope[0], scope[1], scope[2])
                    resolved_adapters[scope] = adapter
                for err in self.cleanup_orphan_protection(db, scope=scope, adapter=adapter):
                    logger.warning("Orphaned TP/SL cleanup failed on %s/%s, will retry: %s", scope[0], scope[1], err)
                cov_ok, cov_reason = self.verify_account_protection_coverage(db, scope=scope, adapter=adapter)
                if not cov_ok:
                    failed_scopes[scope] = cov_reason
            except Exception as exc:
                failed_scopes[scope] = f"核实账户剩余仓位保护覆盖异常: {redact_sensitive(exc)}"

        for scope in touched_scopes:
            if scope in failed_scopes:
                account_risk_coordinator.block_account_recovery_failed(scope, failed_scopes[scope])
                try:
                    from app.telegram_notify import send_alert_notification
                    send_alert_notification(
                        title="未完成订单恢复失败（已阻断该账户开仓）",
                        message=f"账户 {scope[0]}/{scope[1]} 恢复失败：{failed_scopes[scope]}",
                        strategy_name="系统恢复对账",
                    )
                except Exception:
                    logger.warning("Failed to send recovery_failed Telegram alert")
            else:
                account_risk_coordinator.clear_account_recovery_block(scope)

        return reports

    def _record_risk_event(self, db, intent: ExecutionIntent, event_type: str, severity: str, message: str) -> None:
        db.add(RiskEvent(
            exchange=intent.exchange,
            environment=intent.environment,
            account_id=intent.account_id,
            strategy_id=intent.strategy_id,
            execution_id=intent.execution_id,
            event_type=event_type,
            severity=severity,
            symbol=intent.symbol,
            message=message,
        ))


order_service = OrderService()
