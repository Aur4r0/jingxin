"""Provable strategy position attribution and deduplicated fill ledger."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy.exc import IntegrityError

from app.adapters.base import to_canonical_swap_symbol
from app.decimal_utils import decimal_str, to_decimal
from app.exceptions import ExchangeUnsupportedCapabilityError, redact_sensitive
from app.execution.order_state import OrderState
from app.models import CloseFillCheckpoint, ExecutionFill, ExecutionIntent, IntentFill, LedgerSyncState, ProtectionOrder, Trade, VerifiedFlatHistory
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
        final_fee = max(dedup_fee, reported_fee, stored_fee)
    else:
        final_qty = max(reported_filled, stored_filled)
        final_fee = max(reported_fee, stored_fee)

    # Select average price strictly from the source matching `final_qty` so stale
    # out-of-order snapshots or incomplete `trades` subsets never overwrite a fresher average.
    final_avg: Decimal | None = None
    if dedup_qty > 0 and dedup_qty >= final_qty - _EPS and dedup_notional > 0:
        final_avg = dedup_notional / dedup_qty
    elif reported_filled > 0 and reported_filled >= final_qty - _EPS and reported_avg is not None:
        if reported_filled > stored_filled + _EPS or stored_avg is None:
            final_avg = reported_avg
        else:
            final_avg = stored_avg
    elif stored_filled > 0 and stored_filled >= final_qty - _EPS and stored_avg is not None:
        final_avg = stored_avg
    else:
        # NEVER adopt a stale smaller-quantity `reported_avg`; keep unknown (None)
        # until a receipt matching `final_qty` supplies a valid average price.
        final_avg = stored_avg if (stored_avg is not None and stored_filled >= final_qty - _EPS) else None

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


def _classify_external_fill(ef: ExecutionFill, norm_side: str) -> str | None:
    """Classify an uncorrelated ExecutionFill relative to `norm_side` ('long'|'short').

    Returns 'open', 'close', or None (if fill belongs to the opposite hedge side).
    """
    pos_side = str(ef.position_side or "").strip().lower()
    if pos_side in ("long", "short") and pos_side != norm_side:
        return None

    subtype = str(ef.subtype or "").strip()
    if norm_side == "long":
        if subtype == "3":
            return "open"
        if subtype in ("5", "100", "104", "125"):
            return "close"
        if subtype in ("4", "6", "101", "105", "126"):
            return None
    elif norm_side == "short":
        if subtype == "4":
            return "open"
        if subtype in ("6", "101", "105", "126"):
            return "close"
        if subtype in ("3", "5", "100", "104", "125"):
            return None

    fill_side = str(ef.side or "").strip().lower()
    if norm_side == "long":
        if fill_side == "buy":
            return "open"
        if fill_side == "sell":
            return "close"
    elif norm_side == "short":
        if fill_side == "sell":
            return "open"
        if fill_side == "buy":
            return "close"
    return None


def _scope_evidence(db, exchange, environment, account_id, norm_sym, norm_side):
    """归属计算、同步起点和建仓时间检查共用相同的意图及成交证据。"""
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
        return [], [], {}, {}

    intent_ids = [i.intent_id for i in intents]
    dedup_fills_by_intent: dict[str, Decimal] = {}
    for row in db.query(IntentFill).filter(IntentFill.intent_id.in_(intent_ids)).all():
        dedup_fills_by_intent[row.intent_id] = dedup_fills_by_intent.get(row.intent_id, Decimal("0")) + abs(
            to_decimal(row.quantity, default=Decimal("0"))
        )

    all_scope_fills = (
        db.query(ExecutionFill)
        .filter(
            ExecutionFill.exchange == exchange,
            ExecutionFill.environment == environment,
            ExecutionFill.account_key == account_id,
            ExecutionFill.symbol == norm_sym,
        )
        .order_by(ExecutionFill.filled_at.asc(), ExecutionFill.id.asc())
        .all()
    )

    intent_oids = {str(i.exchange_order_id).strip() for i in intents if i.exchange_order_id}
    ex_fills_by_oid: dict[str, Decimal] = {}
    for ef in all_scope_fills:
        if ef.order_id in intent_oids:
            ex_fills_by_oid[ef.order_id] = ex_fills_by_oid.get(ef.order_id, Decimal("0")) + abs(
                to_decimal(ef.contracts, default=Decimal("0"))
            )

    return intents, all_scope_fills, dedup_fills_by_intent, ex_fills_by_oid


def _confirmed_opens(db, exchange, environment, account_id, symbol, side):
    intents, _, local, exchange_fills = _scope_evidence(db, exchange, environment, account_id, symbol, side)
    return [
        it for it in intents if it.action in ("open_long", "open_short")
        and _confirmed_intent_qty(it, local, exchange_fills) > 0
    ]


def _compute_scope_symbol_side_ledger(
    db,
    *,
    exchange: str,
    environment: str,
    account_id: str,
    symbol: str,
    side: str,
) -> tuple[dict[int, Decimal], dict[int, str], bool, Decimal, bool]:
    """Compute provable remaining contracts and open-epoch batch_id per strategy for (scope, symbol, side).

    Chronologically merges:
    - Local ExecutionIntent open/close fills
    - Correlated ProtectionOrder (TP/SL) fills
    - External / manual ExecutionFill rows (uncorrelated to local intents or protection orders)

    Returns (provable_remaining_by_strategy, batch_id_by_strategy, has_any_intents, manual_rem, attribution_uncertain).
    """
    norm_sym = to_canonical_swap_symbol(symbol)
    norm_side = norm_pos_side(side)

    intents, all_scope_fills, dedup_fills_by_intent, ex_fills_by_oid = _scope_evidence(
        db, exchange, environment, account_id, norm_sym, norm_side
    )
    if not intents:
        return {}, {}, False, Decimal("0"), False
    intent_ids = [i.intent_id for i in intents]
    intent_oids = {str(i.exchange_order_id).strip() for i in intents if i.exchange_order_id}

    # Correlated ProtectionOrder (TP/SL hit) rows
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
    prot_oids = {str(p.exchange_order_id).strip(): p for p in prot_rows if p.exchange_order_id}

    # Build unified chronological event stream: (ts, kind_priority, seq_id, event_kind, sid, qty, ref_id)
    # kind_priority breaks same-timestamp ties naturally:
    #   0: local_open, 1: local_close / prot_close, 2: external_close, 3: external_open
    events: list[tuple[datetime, int, int, str, int | None, Decimal, str]] = []
    epoch_zero = datetime(1970, 1, 1)

    for it in intents:
        sid = int(it.strategy_id)
        qty = _confirmed_intent_qty(it, dedup_fills_by_intent, ex_fills_by_oid)
        if qty <= 0:
            continue
        ts = it.created_at or epoch_zero
        if it.action in ("open_long", "open_short"):
            events.append((ts, 0, int(it.id or 0), "local_open", sid, qty, it.intent_id))
        elif it.action in ("close_long", "close_short"):
            events.append((ts, 1, int(it.id or 0), "local_close", sid, qty, it.intent_id))

    seen_prot_oids: set[str] = set()
    for ef in all_scope_fills:
        qty = abs(to_decimal(ef.contracts, default=Decimal("0")))
        if qty <= 0:
            continue
        ts = ef.filled_at or epoch_zero
        if ef.order_id in intent_oids:
            continue  # Already accounted for via ExecutionIntent
        if ef.order_id in prot_oids:
            po = prot_oids[ef.order_id]
            sid = intent_strategy_map.get(po.intent_id)
            if sid is not None:
                seen_prot_oids.add(ef.order_id)
                events.append((ts, 1, int(ef.id or 0), "prot_close", sid, qty, po.intent_id))
            continue

        ext_kind = _classify_external_fill(ef, norm_side)
        if ext_kind == "close":
            events.append((ts, 2, int(ef.id or 0), "external_close", None, qty, ef.fill_id))
        elif ext_kind == "open":
            events.append((ts, 3, int(ef.id or 0), "external_open", None, qty, ef.fill_id))

    for po in prot_rows:
        if po.status == "FILLED" and po.exchange_order_id not in seen_prot_oids:
            sid = intent_strategy_map.get(po.intent_id)
            qty = abs(to_decimal(po.quantity, default=Decimal("0")))
            if sid is not None and qty > 0:
                ts = po.updated_at or po.created_at or epoch_zero
                events.append((ts, 1, int(po.id or 0), "prot_close", sid, qty, po.intent_id))

    events.sort(key=lambda e: (e[0], e[1], e[2]))

    running_rem: dict[int, Decimal] = {}
    epoch_open_ids: dict[int, list[str]] = {}
    manual_rem = Decimal("0")
    attribution_uncertain = False

    for _, _, _, kind, sid, qty, ref_id in events:
        if kind == "local_open" and sid is not None:
            cur = running_rem.get(sid, Decimal("0"))
            if cur <= _EPS:
                epoch_open_ids[sid] = [ref_id]
            else:
                epoch_open_ids.setdefault(sid, []).append(ref_id)
            running_rem[sid] = cur + qty

        elif kind in ("local_close", "prot_close") and sid is not None:
            cur = running_rem.get(sid, Decimal("0"))
            new_cur = max(Decimal("0"), cur - qty)
            running_rem[sid] = new_cur if new_cur > _EPS else Decimal("0")
            if running_rem[sid] <= _EPS:
                epoch_open_ids[sid] = []
            if sum(running_rem.values(), Decimal("0")) <= _EPS and manual_rem <= _EPS:
                attribution_uncertain = False

        elif kind == "external_open":
            manual_rem += qty

        elif kind == "external_close":
            active_sids = [s for s, q in running_rem.items() if q > _EPS]
            strat_total = sum((running_rem[s] for s in active_sids), Decimal("0"))
            combined_total = strat_total + manual_rem

            if strat_total <= _EPS:
                # Only manual position existed -> simply reduce manual balance
                manual_rem = max(Decimal("0"), manual_rem - qty)
                if manual_rem <= _EPS:
                    manual_rem = Decimal("0")
                    attribution_uncertain = False
            elif qty + _EPS >= combined_total:
                # External close flattened the ENTIRE open position (all strategies + manual):
                # settle every old strategy batch cleanly to 0 so any subsequent manual reopen is 100% manual!
                for s in active_sids:
                    running_rem[s] = Decimal("0")
                    epoch_open_ids[s] = []
                manual_rem = Decimal("0")
                attribution_uncertain = False
            elif manual_rem <= _EPS and len(active_sids) == 1:
                # Single strategy held all open contracts; external partial close reduces that strategy's balance
                only_sid = active_sids[0]
                new_cur = max(Decimal("0"), running_rem[only_sid] - qty)
                running_rem[only_sid] = new_cur if new_cur > _EPS else Decimal("0")
                if running_rem[only_sid] <= _EPS:
                    epoch_open_ids[only_sid] = []
            else:
                # External partial close while multiple owners (strategy+manual or multi-strategy) hold contracts:
                # cannot uniquely prove whose lot was closed -> fail-closed until flattened!
                attribution_uncertain = True

    batch_ids: dict[int, str] = {}
    for sid, open_ids in epoch_open_ids.items():
        if running_rem.get(sid, Decimal("0")) > _EPS and open_ids:
            digest = hashlib.sha256(",".join(open_ids).encode("utf-8")).hexdigest()[:12]
            batch_ids[sid] = f"lot:{digest}"

    provable = {sid: q for sid, q in running_rem.items() if q > _EPS}
    return provable, batch_ids, True, manual_rem, attribution_uncertain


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


def _extract_position_ctime(live_positions: list[dict[str, Any]] | None, norm_sym: str, norm_side: str) -> datetime | None:
    """Extract the latest valid position creation timestamp (cTime / createdTime) from live_positions."""
    latest_dt: datetime | None = None
    for p in live_positions or []:
        if not isinstance(p, dict):
            continue
        if to_canonical_swap_symbol(p.get("symbol", "")) != norm_sym or norm_pos_side(p.get("side", "")) != norm_side:
            continue
        info = p.get("info") if isinstance(p.get("info"), dict) else {}
        raw_ct = info.get("cTime") or info.get("createdTime") or p.get("cTime") or p.get("createdTime")
        if raw_ct in (None, ""):
            continue
        try:
            ms = float(raw_ct)
        except (TypeError, ValueError):
            continue
        if ms <= 0:
            continue
        sec = ms / 1000.0 if ms > 1e12 else ms
        try:
            dt = datetime.fromtimestamp(sec, timezone.utc).replace(tzinfo=None)
        except (OverflowError, OSError, ValueError):
            continue
        if latest_dt is None or dt > latest_dt:
            latest_dt = dt
    return latest_dt


def _sync_okx_close_pages(db, adapter, env, acct, symbol, since_ms) -> list[dict[str, Any]] | None:
    """断点只记录下载进度，不证明成交完整。只有本次查询覆盖整个区间才可退出。"""
    from app.fill_ledger import store_fills

    scope = dict(exchange="okx", environment=env, account_id=acct, symbol=symbol)
    state = db.get(CloseFillCheckpoint, scope)
    if state is None:
        state = CloseFillCheckpoint(**scope, origin_ms=since_ms, begin_ms=since_ms)
        db.add(state)

    # 旧版本的增量起点可能跳过迟到成交。查询范围变化时也不能沿用旧游标。
    if state.origin_ms != since_ms or state.begin_ms != since_ms:
        state.origin_ms = state.begin_ms = since_ms
        state.pending_ms = state.after = state.verified_head = state.pending_head = None

    now_ms = int(utc_now_naive().replace(tzinfo=timezone.utc).timestamp() * 1000)
    if not (0 < since_ms <= now_ms and now_ms - since_ms < 89 * 86400000):
        raise ValueError("成交历史超出可核验窗口")

    resume = state.after
    if resume is not None and (not resume.isdecimal() or not state.pending_head):
        raise ValueError("成交分页断点异常")
    rows, cursor = adapter.fetch_close_fill_pages(
        symbol, begin_ms=since_ms, after=resume, through_bill=None,
    )
    if resume and not cursor:
        # 跨轮下载期间，上一轮已读区间内也可能出现迟到成交。重新从最新页读到
        # 本轮的接续点，不能在上轮首笔处停止。重叠页只取接续点及更新的部分。
        prefix = []
        after = None
        while True:
            batch, after = adapter.fetch_close_fill_pages(
                symbol, begin_ms=since_ms, after=after, through_bill=resume,
            )
            if after is None:
                end = next(i for i, r in enumerate(batch) if r["bill_id"] == resume) + 1
                overlap = batch[end:]
                if overlap != rows[:len(overlap)]:
                    raise ValueError("续查边界两侧的成交发生变化，禁止自动平仓")
                prefix.extend(batch[:end])
                break
            prefix.extend(batch)
        rows = prefix + rows

    if not rows or any((r["exchange"], r["environment"], r["account_key"], r["symbol"])
                       != ("okx", env, acct, symbol) for r in rows):
        raise ValueError("成交查询为空或账户、合约不匹配")
    if not cursor:
        seen = {(r["order_id"], r["fill_id"]): r for r in rows}
        if len(seen) != len(rows):
            raise ValueError("成交分页含重复记录")
        start = datetime.fromtimestamp(since_ms / 1000, timezone.utc).replace(tzinfo=None)
        cached = db.query(ExecutionFill).filter_by(
            exchange="okx", environment=env, account_key=acct, symbol=symbol,
        ).filter(ExecutionFill.filled_at >= start)
        for fill in cached:
            row = seen.get((fill.order_id, fill.fill_id))
            if row is None or any(getattr(fill, key) != row[key] for key in (
                "filled_at", "side", "position_side", "subtype",
            )):
                raise ValueError("本轮成交缺失或与历史账本不一致")

    store_fills(db, rows, acct, exchange="okx", environment=env, already_parsed=True)
    state.after = cursor
    state.pending_ms = since_ms if cursor else None
    state.pending_head = (state.pending_head or rows[0]["bill_id"]) if cursor else None
    state.verified_head = None if cursor else rows[0]["bill_id"]
    db.commit()
    if cursor:
        return None
    return rows


def _flat_history_digest(evidence, side, cutoff, returned=None):
    """仅接受完整回查过的单一归属、显式双向持仓模式、逐笔归零的历史。"""
    import json

    intents, fills, local, exchange_fills = evidence
    old = [it for it in intents if it.created_at and it.created_at <= cutoff]
    if not old or len({it.strategy_id for it in old}) != 1:
        return None
    orders = {}
    records = []
    for it in old:
        oid = it.exchange_order_id
        qty = _confirmed_intent_qty(it, local, exchange_fills)
        if (not oid or oid in orders or it.order_state != OrderState.FILLED.value
                or it.action not in (f"open_{side}", f"close_{side}")
                or qty <= 0 or qty != exchange_fills.get(oid) or qty != Decimal(it.requested_quantity)):
            return None
        orders[oid] = it
        records.append((it.intent_id, it.strategy_id, oid, it.action, str(qty), it.created_at.isoformat()))

    balance = Decimal("0")
    matched = set()
    last_time = None
    for fill in fills:
        if not fill.filled_at:
            return None
        if fill.filled_at > cutoff:
            continue
        key = (fill.order_id, fill.fill_id)
        if returned is not None and key not in returned:
            return None
        if fill.position_side != side or fill.filled_at == last_time:
            return None
        last_time = fill.filled_at
        opening = fill.side == ("buy" if side == "long" else "sell")
        subtype = ("3" if opening else "5") if side == "long" else ("4" if opening else "6")
        if fill.subtype != subtype:
            return None
        it = orders.get(fill.order_id)
        if opening and it is None:
            return None
        if it:
            if it.action.startswith("open_") != opening or fill.filled_at < it.created_at:
                return None
            matched.add(fill.order_id)
        qty = Decimal(fill.contracts)
        balance += qty if opening else -qty
        if qty <= 0 or balance < 0:
            return None
        records.append((key, fill.bill_id, fill.side, subtype, fill.contracts, fill.price, last_time.isoformat()))
    if balance or matched != set(orders):
        return None
    return hashlib.sha256(json.dumps(records).encode()).hexdigest()


def _verify_new_okx_position(positions, rows, intent, symbol, side):
    """超龄历史只允许单笔策略新开，交易所建仓时间必须与实际成交精确对应。"""
    if not positions or len(positions) != 1 or len(rows) != 1:
        return False
    pos, row = positions[0], rows[0]
    info = pos.get("info") or {}
    return (
        intent.order_state == OrderState.FILLED.value
        and row["order_id"] == intent.exchange_order_id
        and row["position_side"] == side and row["subtype"] == ("3" if side == "long" else "4")
        and row["side"] == ("buy" if side == "long" else "sell")
        and row["filled_at"] >= intent.created_at
        and info.get("instId") == symbol and info.get("posSide") == side
        and str(info.get("cTime")) == str(round(row["filled_at"].replace(tzinfo=timezone.utc).timestamp() * 1000))
        and to_canonical_swap_symbol(pos.get("symbol")) == symbol and pos.get("side") == side
        and Decimal(str(info.get("pos"))) == Decimal(str(pos["contracts"]))
        == Decimal(row["contracts"]) == Decimal(intent.requested_quantity)
    )


def sync_symbol_fills_before_close(
    db,
    *,
    context,
    adapter,
    symbol: str,
    side: str,
    max_stale_seconds: int = 30,
    fresh_positions: list[dict] | None = None,
) -> tuple[bool, str, str]:
    """Synchronize recent exchange fills for (context, symbol) BEFORE strategy close attribution.

    Returns (ok, error_kind, message):
    - (True, '', '') when no active open intent exists, on-demand sync succeeds, or fresh LedgerSyncState covers it.
    - (False, 'sync_pending', msg) on a committed, advancing page cursor (no order).
    - (False, 'sync_failed', msg) on network / malformed pagination / fill conflict (Fail-Closed -> DATA_ERROR).
    - (False, 'unsupported', msg) when adapter lacks fetch_recent_fills and LedgerSyncState is not fresh/complete (Fail-Closed -> RISK_REJECTED).
    """
    norm_sym = to_canonical_swap_symbol(symbol)
    norm_side = norm_pos_side(side)
    ex = str(context.exchange or "").strip().lower()
    env = str(context.environment or "").strip().lower()
    acct = str(context.account_id or "").strip()
    sid = context.strategy_id

    if sid is None or not is_valid_scope(ex, env, acct):
        return True, "", ""

    active_opens = _confirmed_opens(db, ex, env, acct, norm_sym, norm_side)
    if not any(i.strategy_id == int(sid) for i in active_opens):
        return True, "", ""
    if any(i.created_at is None for i in active_opens):
        return False, "sync_failed", "缺少开仓时间，无法确认成交覆盖范围"

    earliest_open_dt = min(i.created_at for i in active_opens)
    since_dt = earliest_open_dt.replace(tzinfo=timezone.utc) - timedelta(seconds=60)
    since_ms = max(0, int(since_dt.timestamp() * 1000))

    from app.adapters.okx import OKXAdapter
    if ex == "okx" and isinstance(adapter, OKXAdapter):
        try:
            started = utc_now_naive()
            key = (ex, env, acct, norm_sym, norm_side)
            proof = None
            if started - since_dt.replace(tzinfo=None) >= timedelta(days=89):
                proof = db.get(VerifiedFlatHistory, key)
                if proof is None or not proof.digest:
                    raise ValueError("历史超窗且无已核验的结清记录")
                prior = _scope_evidence(db, *key)
                if _flat_history_digest(prior, norm_side, proof.cutoff) != proof.digest:
                    raise ValueError("结清记录与旧仓成交不符")
                current = [i for i in active_opens if i.created_at > proof.cutoff]
                if len(current) != 1 or current[0].strategy_id != sid:
                    raise ValueError("无法唯一确认新仓起点")
                earliest_open_dt = current[0].created_at
                since_ms = int(earliest_open_dt.replace(tzinfo=timezone.utc).timestamp() * 1000) - 60000

            rows = _sync_okx_close_pages(db, adapter, env, acct, norm_sym, since_ms)
            if rows is None:
                return False, "sync_pending", "OKX 成交分页尚未完成，已保存进度，禁止自动平仓"
            evidence = _scope_evidence(db, *key)
            intents, history, local, fills = evidence
            if proof is not None:
                if (_flat_history_digest(evidence, norm_side, proof.cutoff) != proof.digest
                        or any(not i.created_at or (i.created_at > proof.cutoff and i != current[0])
                               for i in intents)
                        or any(proof.cutoff < f.filled_at < earliest_open_dt for f in history)
                        or not _verify_new_okx_position(fresh_positions, rows, current[0], norm_sym, norm_side)):
                    raise ValueError("旧仓结清证据变化或无法核实新仓起点")
            fresh = {}
            for row in rows:
                oid = row["order_id"]
                fresh[oid] = fresh.get(oid, Decimal("0")) + Decimal(row["contracts"])
            for it in intents:
                if proof is not None and it.created_at and it.created_at <= proof.cutoff:
                    continue
                if it.action not in ("open_long", "open_short"):
                    continue
                qty = _confirmed_intent_qty(it, local, fills)
                if qty <= 0:
                    continue
                if it.created_at is None or it.created_at < earliest_open_dt:
                    return False, "sync_failed", "新增成交关联到更早的开仓，须重新核验覆盖范围"
                oid = str(it.exchange_order_id or "").strip()
                if not oid or fresh.get(oid, Decimal("0")) + _EPS < qty:
                    return False, "sync_failed", "OKX 本轮成交未覆盖已确认的开仓数量"
            if proof is None and fresh_positions == []:
                returned = {(r["order_id"], r["fill_id"]) for r in rows}
                digest = _flat_history_digest(evidence, norm_side, started, returned)
                if digest and len(history) == len(returned) and all(f.filled_at <= started for f in history):
                    db.merge(VerifiedFlatHistory(
                        exchange=ex, environment=env, account_id=acct, symbol=norm_sym, side=norm_side,
                        cutoff=started, digest=digest,
                    ))
                    db.commit()
            return True, "", ""
        except Exception as exc:
            db.rollback()
            return False, "sync_failed", f"OKX 平仓成交覆盖无法确认: {redact_sensitive(exc)}"

    try:
        recent_rows = adapter.fetch_recent_fills(norm_sym, since_ms=since_ms)
    except ExchangeUnsupportedCapabilityError as exc:
        # Check persisted LedgerSyncState before failing closed
        sync_state = (
            db.query(LedgerSyncState)
            .filter(
                LedgerSyncState.exchange == ex,
                LedgerSyncState.environment == env,
                LedgerSyncState.account_id == acct,
            )
            .first()
        )
        now = utc_now_naive()
        is_fresh_covered = (
            sync_state is not None
            and sync_state.status == "OK"
            and bool(sync_state.is_complete)
            and sync_state.last_success_at is not None
            and timedelta(0) <= now - sync_state.last_success_at <= timedelta(seconds=max_stale_seconds)
            and sync_state.covered_utc_day_start is not None
            and sync_state.covered_utc_day_start <= earliest_open_dt
            and sync_state.covered_utc_day_end is not None
            and earliest_open_dt <= sync_state.covered_utc_day_end <= now
            and now - sync_state.covered_utc_day_end <= timedelta(seconds=max_stale_seconds)
        )
        if is_fresh_covered:
            return True, "", ""
        reason = (
            f"平仓前增量成交同步不受支持且无最新完整账本覆盖（{redact_sensitive(exc)}），"
            "无法排除外部平仓或人工重开风险，已暂停策略自动平仓，请人工核对或紧急处置"
        )
        return False, "unsupported", reason
    except Exception as exc:
        reason = f"平仓前增量成交同步失败（Fail Closed 禁止自动平仓）: {redact_sensitive(exc)}"
        return False, "sync_failed", reason

    if not isinstance(recent_rows, list):
        return False, "sync_failed", "平仓前增量成交返回格式错误（Fail Closed 禁止自动平仓）"

    if recent_rows:
        from app.fill_ledger import parse_fill, store_fills
        try:
            normalized: list[dict[str, Any]] = []
            for r in recent_rows:
                if not isinstance(r, dict):
                    raise ValueError("成交记录格式无效")
                if "fill_id" in r and "order_id" in r and "contracts" in r:
                    item = dict(r)
                    item.setdefault("exchange", ex)
                    item.setdefault("environment", env)
                    item.setdefault("account_key", acct)
                    item["symbol"] = to_canonical_swap_symbol(str(item.get("symbol") or norm_sym))
                    if not isinstance(item.get("filled_at"), datetime):
                        item["filled_at"] = _parse_fill_ts(item.get("filled_at") or item.get("ts"))
                    item.setdefault("bill_id", "")
                    item.setdefault("position_side", "")
                    item.setdefault("subtype", "")
                    item.setdefault("realized_pnl", None)
                    item.setdefault("fee_signed", None)
                    item.setdefault("fee_currency", "")
                    item.setdefault("source", f"{ex}_fills_recent")
                    normalized.append(item)
                else:
                    normalized.append(
                        parse_fill(
                            r,
                            acct,
                            exchange=ex,
                            environment=env,
                            source=f"{ex}_fills_recent",
                        )
                    )
            store_fills(
                db,
                normalized,
                acct,
                exchange=ex,
                environment=env,
                already_parsed=True,
            )
            db.commit()
        except Exception as exc:
            db.rollback()
            reason = f"平仓前增量成交入库冲突或校验失败（Fail Closed 禁止自动平仓）: {redact_sensitive(exc)}"
            return False, "sync_failed", reason

    return True, "", ""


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

    provable_map, batch_map, _, manual_rem, attribution_uncertain = _compute_scope_symbol_side_ledger(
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

    # Defense-in-depth: if exchange position creation time (info.cTime / createdTime) is significantly
    # newer than this strategy's latest open intent (+60s), the position was reopened externally!
    if my_provable > _EPS:
        pos_ctime = _extract_position_ctime(live_positions, norm_sym, norm_side)
        if pos_ctime is not None:
            opens = _confirmed_opens(db, exchange, environment, account_id, norm_sym, norm_side)
            latest_open_dt = max(
                (i.created_at for i in opens if i.strategy_id == int(strategy_id) and i.created_at),
                default=None,
            )
            if latest_open_dt is not None and pos_ctime > latest_open_dt + timedelta(seconds=60):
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
                    position_batch_id=batch_id,
                    reason=(
                        f"{norm_sym} {norm_side} 交易所持仓建仓时间 ({pos_ctime.isoformat()}) 显著晚于策略 #{strategy_id} "
                        f"最近开仓时间 ({latest_open_dt.isoformat()})，疑似外部平仓后人工重开，"
                        "已暂停策略自动平仓，请人工核对或紧急处置"
                    ),
                )

    if attribution_uncertain:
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
                f"{norm_sym} {norm_side} 发生外部部分平仓且同时存在多个归属来源（策略/人工），"
                "无法证明剩余持仓归属本策略，已暂停策略自动平仓，请人工核对或紧急处置"
            ),
        )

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
    total_known = total_provable + manual_rem
    if (other_provable > _EPS or manual_rem > _EPS) and live_qty + _EPS < total_known:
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
                f"{norm_sym} {norm_side} 存在多来源共用持仓且交易所剩余量 ({live_qty}) 低于已知总量 "
                f"({total_known}，本策略 {my_provable} + 其他策略 {other_provable} + 外部/人工 {manual_rem})，"
                "归属无法唯一切分，已暂停策略自动平仓，请人工核对或紧急处置"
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
        provable_map, _, _, _, attribution_uncertain = _compute_scope_symbol_side_ledger(
            db,
            exchange=exchange,
            environment=environment,
            account_id=account_id,
            symbol=norm_sym,
            side=row.side,
        )
        if not attribution_uncertain and provable_map.get(int(strategy_id), Decimal("0")) > _EPS:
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

    provable_map, _, has_intents, manual_rem, attribution_uncertain = _compute_scope_symbol_side_ledger(
        db,
        exchange=exchange,
        environment=environment,
        account_id=account_id,
        symbol=norm_sym,
        side=norm_side,
    )
    if has_intents:
        # Only attribute the synced Position row when a SINGLE strategy uniquely covers the live position
        # (not already closed, not mixed with manual excess, not mixed with another strategy, not uncertain).
        if not attribution_uncertain and manual_rem <= _EPS and len(provable_map) == 1:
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
