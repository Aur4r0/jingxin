"""Provable strategy position attribution and deduplicated fill ledger."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy.exc import IntegrityError

from app.adapters.base import to_canonical_swap_symbol
from app.decimal_utils import decimal_str, to_decimal
from app.execution.order_state import OrderState
from app.models import ExecutionFill, ExecutionIntent, IntentFill, ProtectionOrder, Trade
from app.time_utils import utc_now_naive

_EPS = Decimal("1e-9")


def is_valid_scope(exchange: Any, environment: Any, account_id: Any) -> bool:
    for raw in (exchange, environment, account_id):
        val = str(raw or "").strip()
        if not val:
            return False
        upper = val.upper()
        if upper in ("LEGACY", "UNKNOWN") or upper.startswith("UNCONFIGURED:"):
            return False
    return True


def norm_pos_side(side: Any) -> str:
    s = str(side or "").strip().lower()
    if s in ("buy", "long"):
        return "long"
    if s in ("sell", "short"):
        return "short"
    return s


def _parse_fill_ts(raw_ts: Any) -> datetime:
    if isinstance(raw_ts, datetime):
        return raw_ts.replace(tzinfo=None)
    if isinstance(raw_ts, (int, float)) and raw_ts > 0:
        sec = raw_ts / 1000.0 if raw_ts > 1e12 else float(raw_ts)
        return datetime.fromtimestamp(sec, timezone.utc).replace(tzinfo=None)
    return utc_now_naive()


def _extract_order_trades(order: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(order, dict):
        return []
    raw_trades = order.get("trades")
    if not isinstance(raw_trades, list):
        raw_trades = order.get("fills")
    if not isinstance(raw_trades, list):
        return []
    return [t for t in raw_trades if isinstance(t, dict)]


def record_intent_fills(
    db,
    intent: ExecutionIntent,
    order: dict[str, Any] | None,
) -> tuple[Decimal, Decimal | None, Decimal]:
    """Persist deduplicated fills correlated to `intent` and return (filled_qty, avg_price, fee_usdt).

    Guarantees:
    - Individual fills (from `order["trades"]`/`order["fills"]` or synced `ExecutionFill` rows
      matching `intent.exchange_order_id`) are deduplicated by
      `(exchange, environment, account_id, symbol, exchange_order_id, fill_id)`.
    - Cumulative `order["filled"]` is combined monotonically (never summed across duplicate receipts).
    - Missing/zero `filled` NEVER fabricates `requested_quantity`.
    """
    oid = str(intent.exchange_order_id or (order.get("id") if isinstance(order, dict) else "") or "").strip()
    if oid and not intent.exchange_order_id:
        intent.exchange_order_id = oid

    norm_sym = to_canonical_swap_symbol(intent.symbol)
    raw_trades = _extract_order_trades(order)

    if oid and raw_trades:
        for tr in raw_trades:
            fid = str(tr.get("id") or tr.get("tradeId") or tr.get("fill_id") or "").strip()
            qty = abs(to_decimal(tr.get("amount") or tr.get("fillSz") or tr.get("quantity"), default=Decimal("0")))
            if not fid or qty <= 0:
                continue
            px = to_decimal(tr.get("price") or tr.get("fillPx"), default=Decimal("0"))
            fee_obj = tr.get("fee")
            if isinstance(fee_obj, dict):
                fee_val = abs(to_decimal(fee_obj.get("cost"), default=Decimal("0")))
            else:
                fee_val = abs(to_decimal(tr.get("fee_usdt") or tr.get("fee"), default=Decimal("0")))
            filled_at = _parse_fill_ts(tr.get("timestamp") or tr.get("ts") or tr.get("filled_at"))

            existing = (
                db.query(IntentFill)
                .filter(
                    IntentFill.exchange == intent.exchange,
                    IntentFill.environment == intent.environment,
                    IntentFill.account_id == intent.account_id,
                    IntentFill.symbol == norm_sym,
                    IntentFill.exchange_order_id == oid,
                    IntentFill.fill_id == fid,
                )
                .first()
            )
            if existing is None:
                try:
                    with db.begin_nested():
                        db.add(IntentFill(
                            intent_id=intent.intent_id,
                            exchange=intent.exchange,
                            environment=intent.environment,
                            account_id=intent.account_id,
                            strategy_id=intent.strategy_id,
                            symbol=norm_sym,
                            side=norm_pos_side(intent.side),
                            action=intent.action,
                            exchange_order_id=oid,
                            fill_id=fid,
                            quantity=decimal_str(qty),
                            price=decimal_str(px),
                            fee_usdt=decimal_str(fee_val),
                            filled_at=filled_at,
                        ))
                        db.flush()
                except IntegrityError:
                    pass

    # Also correlate any already-synced ExecutionFill rows for this exact order_id & scope
    if oid:
        synced_fills = (
            db.query(ExecutionFill)
            .filter(
                ExecutionFill.exchange == intent.exchange,
                ExecutionFill.environment == intent.environment,
                ExecutionFill.account_key == intent.account_id,
                ExecutionFill.symbol == norm_sym,
                ExecutionFill.order_id == oid,
            )
            .all()
        )
        for ef in synced_fills:
            fid = str(ef.fill_id or "").strip()
            qty = abs(to_decimal(ef.contracts, default=Decimal("0")))
            if not fid or qty <= 0:
                continue
            existing = (
                db.query(IntentFill)
                .filter(
                    IntentFill.exchange == intent.exchange,
                    IntentFill.environment == intent.environment,
                    IntentFill.account_id == intent.account_id,
                    IntentFill.symbol == norm_sym,
                    IntentFill.exchange_order_id == oid,
                    IntentFill.fill_id == fid,
                )
                .first()
            )
            if existing is None:
                px = to_decimal(ef.price, default=Decimal("0"))
                fee_val = abs(to_decimal(ef.fee_signed, default=Decimal("0"))) if ef.fee_signed not in (None, "") else Decimal("0")
                try:
                    with db.begin_nested():
                        db.add(IntentFill(
                            intent_id=intent.intent_id,
                            exchange=intent.exchange,
                            environment=intent.environment,
                            account_id=intent.account_id,
                            strategy_id=intent.strategy_id,
                            symbol=norm_sym,
                            side=norm_pos_side(intent.side),
                            action=intent.action,
                            exchange_order_id=oid,
                            fill_id=fid,
                            quantity=decimal_str(qty),
                            price=decimal_str(px),
                            fee_usdt=decimal_str(fee_val),
                            filled_at=ef.filled_at or utc_now_naive(),
                        ))
                        db.flush()
                except IntegrityError:
                    pass

    # Aggregate deduplicated IntentFill rows for this intent
    rows = db.query(IntentFill).filter(IntentFill.intent_id == intent.intent_id).all()
    dedup_qty = Decimal("0")
    dedup_notional = Decimal("0")
    dedup_fee = Decimal("0")
    for r in rows:
        q = abs(to_decimal(r.quantity, default=Decimal("0")))
        p = to_decimal(r.price, default=Decimal("0"))
        f = abs(to_decimal(r.fee_usdt, default=Decimal("0")))
        dedup_qty += q
        if p > 0:
            dedup_notional += q * p
        dedup_fee += f

    # Monotonic cumulative comparison with reported order dict & persisted intent.filled_quantity
    reported_filled = Decimal("0")
    reported_avg: Decimal | None = None
    reported_fee = Decimal("0")
    if isinstance(order, dict):
        if order.get("filled") not in (None, ""):
            reported_filled = max(Decimal("0"), to_decimal(order.get("filled"), default=Decimal("0")))
        avg_raw = order.get("average") or order.get("price")
        if avg_raw not in (None, ""):
            parsed_avg = to_decimal(avg_raw, default=None)
            if parsed_avg is not None and parsed_avg > 0:
                reported_avg = parsed_avg
        fee_dict = order.get("fee") if isinstance(order.get("fee"), dict) else {}
        if fee_dict.get("cost") not in (None, ""):
            reported_fee = abs(to_decimal(fee_dict.get("cost"), default=Decimal("0")))

    stored_filled = max(Decimal("0"), to_decimal(intent.filled_quantity, default=Decimal("0")))
    stored_fee = max(Decimal("0"), to_decimal(intent.fee_usdt, default=Decimal("0")))
    stored_avg = to_decimal(intent.average_fill_price, default=None) if intent.average_fill_price else None

    if dedup_qty > 0:
        final_qty = max(dedup_qty, reported_filled, stored_filled)
        final_avg = (dedup_notional / dedup_qty) if dedup_notional > 0 else (reported_avg or stored_avg)
        final_fee = max(dedup_fee, reported_fee, stored_fee)
    else:
        final_qty = max(reported_filled, stored_filled)
        final_avg = reported_avg if reported_avg is not None else stored_avg
        final_fee = max(reported_fee, stored_fee)

    return final_qty, final_avg, final_fee


def _confirmed_intent_qty(
    intent: ExecutionIntent,
    dedup_fills_by_intent: dict[str, Decimal],
    ex_fills_by_oid: dict[str, Decimal],
) -> Decimal:
    """Return provably confirmed filled quantity for an intent (0 for SUBMITTED/REJECTED/UNKNOWN without fills)."""
    dedup_qty = dedup_fills_by_intent.get(intent.intent_id, Decimal("0"))
    ex_qty = ex_fills_by_oid.get(str(intent.exchange_order_id or "").strip(), Decimal("0")) if intent.exchange_order_id else Decimal("0")
    stored = max(Decimal("0"), to_decimal(intent.filled_quantity, default=Decimal("0")))

    state_str = str(intent.order_state or "").upper()
    if state_str in (
        OrderState.FILLED.value,
        OrderState.PARTIALLY_FILLED.value,
        OrderState.CLOSED.value,
        OrderState.CANCELLED.value,
    ):
        return max(dedup_qty, ex_qty, stored)

    # For SUBMITTED / SUBMITTING / UNKNOWN / REJECTED / CREATED / RISK_APPROVED:
    # ONLY trust actual deduplicated fills if any exist; NEVER trust unconfirmed stored/requested qty!
    return max(dedup_qty, ex_qty)


def _compute_scope_symbol_side_ledger(
    db,
    *,
    exchange: str,
    environment: str,
    account_id: str,
    symbol: str,
    side: str,
) -> tuple[dict[int, Decimal], dict[int, str], bool]:
    """Compute provable remaining contracts and open-epoch batch_id per strategy for (scope, symbol, side).

    Returns (provable_remaining_by_strategy, batch_id_by_strategy, has_any_intents).
    """
    norm_sym = to_canonical_swap_symbol(symbol)
    norm_side = norm_pos_side(side)

    intents = (
        db.query(ExecutionIntent)
        .filter(
            ExecutionIntent.exchange == exchange,
            ExecutionIntent.environment == environment,
            ExecutionIntent.account_id == account_id,
            ExecutionIntent.symbol == norm_sym,
            ExecutionIntent.side == norm_side,
            ExecutionIntent.strategy_id.isnot(None),
        )
        .order_by(ExecutionIntent.created_at.asc(), ExecutionIntent.id.asc())
        .all()
    )
    if not intents:
        return {}, {}, False

    intent_ids = [i.intent_id for i in intents]
    dedup_fills_by_intent: dict[str, Decimal] = {}
    for row in db.query(IntentFill).filter(IntentFill.intent_id.in_(intent_ids)).all():
        dedup_fills_by_intent[row.intent_id] = dedup_fills_by_intent.get(row.intent_id, Decimal("0")) + abs(
            to_decimal(row.quantity, default=Decimal("0"))
        )

    oids = {str(i.exchange_order_id).strip() for i in intents if i.exchange_order_id}
    ex_fills_by_oid: dict[str, Decimal] = {}
    if oids:
        for ef in (
            db.query(ExecutionFill)
            .filter(
                ExecutionFill.exchange == exchange,
                ExecutionFill.environment == environment,
                ExecutionFill.account_key == account_id,
                ExecutionFill.symbol == norm_sym,
                ExecutionFill.order_id.in_(list(oids)),
            )
            .all()
        ):
            ex_fills_by_oid[ef.order_id] = ex_fills_by_oid.get(ef.order_id, Decimal("0")) + abs(
                to_decimal(ef.contracts, default=Decimal("0"))
            )

    # Also account for any filled ProtectionOrder (TP/SL hit) correlated via ExecutionFill or status=FILLED
    prot_rows = (
        db.query(ProtectionOrder)
        .filter(
            ProtectionOrder.intent_id.in_(intent_ids),
            ProtectionOrder.exchange == exchange,
            ProtectionOrder.environment == environment,
            ProtectionOrder.account_id == account_id,
            ProtectionOrder.symbol == norm_sym,
            ProtectionOrder.side == norm_side,
        )
        .all()
    )
    intent_strategy_map = {i.intent_id: int(i.strategy_id) for i in intents if i.strategy_id is not None}
    prot_closed_by_strategy: dict[int, Decimal] = {}
    prot_oids = {str(p.exchange_order_id).strip(): p for p in prot_rows if p.exchange_order_id}
    if prot_oids:
        seen_prot_oids: set[str] = set()
        for ef in (
            db.query(ExecutionFill)
            .filter(
                ExecutionFill.exchange == exchange,
                ExecutionFill.environment == environment,
                ExecutionFill.account_key == account_id,
                ExecutionFill.symbol == norm_sym,
                ExecutionFill.order_id.in_(list(prot_oids.keys())),
            )
            .all()
        ):
            po = prot_oids.get(ef.order_id)
            if po is None:
                continue
            sid = intent_strategy_map.get(po.intent_id)
            if sid is None:
                continue
            seen_prot_oids.add(ef.order_id)
            prot_closed_by_strategy[sid] = prot_closed_by_strategy.get(sid, Decimal("0")) + abs(
                to_decimal(ef.contracts, default=Decimal("0"))
            )
        for p in prot_rows:
            if p.status == "FILLED" and p.exchange_order_id not in seen_prot_oids:
                sid = intent_strategy_map.get(p.intent_id)
                if sid is not None:
                    prot_closed_by_strategy[sid] = prot_closed_by_strategy.get(sid, Decimal("0")) + abs(
                        to_decimal(p.quantity, default=Decimal("0"))
                    )

    # Walk intents chronologically per strategy to track running balance and current open-epoch batch ID
    running_rem: dict[int, Decimal] = {}
    epoch_open_ids: dict[int, list[str]] = {}

    for it in intents:
        sid = int(it.strategy_id)
        qty = _confirmed_intent_qty(it, dedup_fills_by_intent, ex_fills_by_oid)
        if qty <= 0:
            continue
        cur = running_rem.get(sid, Decimal("0"))
        if it.action in ("open_long", "open_short"):
            if cur <= _EPS:
                epoch_open_ids[sid] = [it.intent_id]
            else:
                epoch_open_ids.setdefault(sid, []).append(it.intent_id)
            running_rem[sid] = cur + qty
        elif it.action in ("close_long", "close_short"):
            new_cur = max(Decimal("0"), cur - qty)
            running_rem[sid] = new_cur
            if new_cur <= _EPS:
                running_rem[sid] = Decimal("0")
                epoch_open_ids[sid] = []

    # Subtract any correlated TP/SL protection fills
    for sid, prot_closed in prot_closed_by_strategy.items():
        if prot_closed > 0 and sid in running_rem:
            new_cur = max(Decimal("0"), running_rem[sid] - prot_closed)
            running_rem[sid] = new_cur if new_cur > _EPS else Decimal("0")
            if running_rem[sid] <= _EPS:
                epoch_open_ids[sid] = []

    batch_ids: dict[int, str] = {}
    for sid, open_ids in epoch_open_ids.items():
        if running_rem.get(sid, Decimal("0")) > _EPS and open_ids:
            digest = hashlib.sha256(",".join(open_ids).encode("utf-8")).hexdigest()[:12]
            batch_ids[sid] = f"lot:{digest}"

    provable = {sid: q for sid, q in running_rem.items() if q > _EPS}
    return provable, batch_ids, True


@dataclass(frozen=True)
class StrategyAttributionResult:
    exchange: str
    environment: str
    account_id: str
    strategy_id: int | None
    symbol: str
    side: str
    live_qty: Decimal
    strategy_provable_qty: Decimal
    other_strategies_provable_qty: Decimal
    closeable_qty: Decimal
    has_external_excess: bool
    status: str  # flat | ok | ok_capped_by_live | unattributed | ambiguous | invalid_scope
    position_batch_id: str = ""
    reason: str = ""


def compute_strategy_position_attribution(
    db,
    *,
    exchange: str,
    environment: str,
    account_id: str,
    strategy_id: int | None,
    symbol: str,
    side: str,
    live_positions: list[dict[str, Any]] | None,
) -> StrategyAttributionResult:
    """Compute provable closeable quantity for a strategy on (exchange, environment, account_id, symbol, side).

    Rules:
    - Invalid/LEGACY scopes NEVER authorize strategy auto-close.
    - Manual positions and unattributed/legacy positions have `strategy_provable_qty == 0` -> blocked.
    - Multiple strategies sharing (symbol, side) when `live_qty < sum(provable)` -> ambiguous -> blocked.
    - When `live_qty >= my_provable + other_provable`, `closeable_qty == my_provable` (never touches manual/other).
    """
    norm_sym = to_canonical_swap_symbol(symbol)
    norm_side = norm_pos_side(side)
    live_qty = sum(
        (
            abs(to_decimal(p.get("contracts"), default=Decimal("0")))
            for p in (live_positions or [])
            if to_canonical_swap_symbol(p.get("symbol", "")) == norm_sym
            and norm_pos_side(p.get("side", "")) == norm_side
        ),
        Decimal("0"),
    )

    if live_qty <= _EPS:
        return StrategyAttributionResult(
            exchange=str(exchange or ""),
            environment=str(environment or ""),
            account_id=str(account_id or ""),
            strategy_id=strategy_id,
            symbol=norm_sym,
            side=norm_side,
            live_qty=Decimal("0"),
            strategy_provable_qty=Decimal("0"),
            other_strategies_provable_qty=Decimal("0"),
            closeable_qty=Decimal("0"),
            has_external_excess=False,
            status="flat",
        )

    if strategy_id is None or not is_valid_scope(exchange, environment, account_id):
        return StrategyAttributionResult(
            exchange=str(exchange or ""),
            environment=str(environment or ""),
            account_id=str(account_id or ""),
            strategy_id=strategy_id,
            symbol=norm_sym,
            side=norm_side,
            live_qty=live_qty,
            strategy_provable_qty=Decimal("0"),
            other_strategies_provable_qty=Decimal("0"),
            closeable_qty=Decimal("0"),
            has_external_excess=True,
            status="invalid_scope",
            reason="账户环境或策略归属无效（如 LEGACY/未配置），禁止策略自动平仓，请使用人工或紧急处置",
        )

    provable_map, batch_map, _ = _compute_scope_symbol_side_ledger(
        db,
        exchange=exchange,
        environment=environment,
        account_id=account_id,
        symbol=norm_sym,
        side=norm_side,
    )
    my_provable = provable_map.get(int(strategy_id), Decimal("0"))
    other_provable = sum((q for sid, q in provable_map.items() if sid != int(strategy_id)), Decimal("0"))
    batch_id = batch_map.get(int(strategy_id), "")

    if my_provable <= _EPS:
        return StrategyAttributionResult(
            exchange=exchange,
            environment=environment,
            account_id=account_id,
            strategy_id=strategy_id,
            symbol=norm_sym,
            side=norm_side,
            live_qty=live_qty,
            strategy_provable_qty=Decimal("0"),
            other_strategies_provable_qty=other_provable,
            closeable_qty=Decimal("0"),
            has_external_excess=True,
            status="unattributed",
            reason=(
                f"无法证明 {norm_sym} {norm_side} 持仓（交易所剩余 {live_qty}）归属策略 #{strategy_id}"
                "（可能为人工仓、其他策略仓或旧版未归属仓），已暂停策略自动平仓，请人工核对或紧急处置"
            ),
        )

    total_provable = my_provable + other_provable
    if other_provable > _EPS and live_qty + _EPS < total_provable:
        return StrategyAttributionResult(
            exchange=exchange,
            environment=environment,
            account_id=account_id,
            strategy_id=strategy_id,
            symbol=norm_sym,
            side=norm_side,
            live_qty=live_qty,
            strategy_provable_qty=my_provable,
            other_strategies_provable_qty=other_provable,
            closeable_qty=Decimal("0"),
            has_external_excess=True,
            status="ambiguous",
            position_batch_id=batch_id,
            reason=(
                f"{norm_sym} {norm_side} 存在多策略共用持仓且交易所剩余量 ({live_qty}) 低于各策略可证明总量 "
                f"({total_provable}，本策略 {my_provable} + 其他策略 {other_provable})，归属无法唯一切分，"
                "已暂停策略自动平仓，请人工核对或紧急处置"
            ),
        )

    if other_provable <= _EPS and live_qty + _EPS < my_provable:
        return StrategyAttributionResult(
            exchange=exchange,
            environment=environment,
            account_id=account_id,
            strategy_id=strategy_id,
            symbol=norm_sym,
            side=norm_side,
            live_qty=live_qty,
            strategy_provable_qty=my_provable,
            other_strategies_provable_qty=Decimal("0"),
            closeable_qty=live_qty,
            has_external_excess=False,
            status="ok_capped_by_live",
            position_batch_id=batch_id,
        )

    return StrategyAttributionResult(
        exchange=exchange,
        environment=environment,
        account_id=account_id,
        strategy_id=strategy_id,
        symbol=norm_sym,
        side=norm_side,
        live_qty=live_qty,
        strategy_provable_qty=my_provable,
        other_strategies_provable_qty=other_provable,
        closeable_qty=my_provable,
        has_external_excess=(live_qty > my_provable + _EPS),
        status="ok",
        position_batch_id=batch_id,
    )


def build_strategy_scoped_positions(
    db,
    *,
    exchange: str,
    environment: str,
    account_id: str,
    strategy_id: int | None,
    live_positions: list[dict[str, Any]] | None,
    symbol: str | None = None,
) -> list[dict[str, Any]]:
    """Build a decision-safe position list containing ONLY this strategy's provable remaining contracts."""
    if not live_positions or strategy_id is None or not is_valid_scope(exchange, environment, account_id):
        return []

    target_sym = to_canonical_swap_symbol(symbol) if symbol else ""
    seen_keys: set[tuple[str, str]] = set()
    scoped: list[dict[str, Any]] = []

    for pos in live_positions:
        if not isinstance(pos, dict):
            continue
        norm_sym = to_canonical_swap_symbol(pos.get("symbol", ""))
        norm_side = norm_pos_side(pos.get("side", ""))
        if not norm_sym or norm_side not in ("long", "short"):
            continue
        if target_sym and norm_sym != target_sym:
            continue
        key = (norm_sym, norm_side)
        if key in seen_keys:
            continue
        seen_keys.add(key)

        attr = compute_strategy_position_attribution(
            db,
            exchange=exchange,
            environment=environment,
            account_id=account_id,
            strategy_id=strategy_id,
            symbol=norm_sym,
            side=norm_side,
            live_positions=live_positions,
        )
        if attr.closeable_qty > _EPS:
            cloned = dict(pos)
            cloned["symbol"] = norm_sym
            cloned["side"] = norm_side
            cloned["contracts"] = float(attr.closeable_qty)
            scoped.append(cloned)

    return scoped


def get_strategy_provable_symbols(
    db,
    *,
    exchange: str,
    environment: str,
    account_id: str,
    strategy_id: int | None,
) -> list[str]:
    """Return canonical symbols where `strategy_id` has provable remaining contracts > 0 in this scope."""
    if strategy_id is None or not is_valid_scope(exchange, environment, account_id):
        return []
    if not hasattr(db, "bind") and not hasattr(db, "get_bind"):
        return []

    rows = (
        db.query(ExecutionIntent)
        .filter(
            ExecutionIntent.exchange == exchange,
            ExecutionIntent.environment == environment,
            ExecutionIntent.account_id == account_id,
            ExecutionIntent.strategy_id == int(strategy_id),
            ExecutionIntent.action.in_(["open_long", "open_short"]),
        )
        .all()
    )
    active_symbols: list[str] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, ExecutionIntent):
            continue
        norm_sym = to_canonical_swap_symbol(row.symbol)
        if not norm_sym or norm_sym in seen:
            continue
        provable_map, _, _ = _compute_scope_symbol_side_ledger(
            db,
            exchange=exchange,
            environment=environment,
            account_id=account_id,
            symbol=norm_sym,
            side=row.side,
        )
        if provable_map.get(int(strategy_id), Decimal("0")) > _EPS:
            seen.add(norm_sym)
            active_symbols.append(norm_sym)
    return active_symbols


def resolve_synced_position_strategy_id(
    db,
    *,
    exchange: str,
    environment: str,
    account_id: str,
    symbol: str,
    side: str,
    live_size: Decimal,
) -> int | None:
    """Resolve `Position.strategy_id` during `sync_positions` without misattributing closed/manual/mixed positions."""
    if not is_valid_scope(exchange, environment, account_id) or live_size <= _EPS:
        return None

    norm_sym = to_canonical_swap_symbol(symbol)
    norm_side = norm_pos_side(side)

    provable_map, _, has_intents = _compute_scope_symbol_side_ledger(
        db,
        exchange=exchange,
        environment=environment,
        account_id=account_id,
        symbol=norm_sym,
        side=norm_side,
    )
    if has_intents:
        # Only attribute the synced Position row when a SINGLE strategy uniquely covers the live position
        # (not already closed, not mixed with manual excess, not mixed with another strategy).
        if len(provable_map) == 1:
            sid, qty = next(iter(provable_map.items()))
            if live_size <= qty + _EPS:
                return sid
        return None

    # Fallback ONLY when no ExecutionIntents exist for this (scope, symbol, side) at all:
    # compute net open - close from same-scope non-LEGACY Trade rows so closed/manual positions return None.
    trades = (
        db.query(Trade)
        .filter(
            Trade.exchange == exchange,
            Trade.environment == environment,
            Trade.account_id == account_id,
            Trade.account_id != "LEGACY",
            Trade.symbol == norm_sym,
            Trade.side == norm_side,
            Trade.strategy_id.isnot(None),
        )
        .order_by(Trade.created_at.asc(), Trade.id.asc())
        .all()
    )
    net_by_sid: dict[int, Decimal] = {}
    for t in trades:
        sid = int(t.strategy_id)
        qty = abs(to_decimal(t.quantity, default=Decimal("0")))
        if qty <= 0:
            continue
        if t.action == "open":
            net_by_sid[sid] = net_by_sid.get(sid, Decimal("0")) + qty
        elif t.action == "close":
            net_by_sid[sid] = max(Decimal("0"), net_by_sid.get(sid, Decimal("0")) - qty)

    active = {sid: q for sid, q in net_by_sid.items() if q > _EPS}
    if len(active) == 1:
        sid, qty = next(iter(active.items()))
        if live_size <= qty + _EPS:
            return sid
    return None
