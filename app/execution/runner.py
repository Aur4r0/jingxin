"""Adapter-isolated, Decimal-precise strategy execution helpers (P0-01..P1-05)."""

from __future__ import annotations

import json
import logging
import math
import time
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from typing import Any

from app.accounting.pnl_service import compute_today_pnl_for_risk
from app.adapters.base import ExchangeAdapter, MarketSpecs, to_canonical_swap_symbol
from app.decimal_utils import normalize_price, require_positive_decimal, to_decimal
from app.exceptions import (
    ExchangeConnectionError,
    MarketDataError,
    OrderSubmissionError,
    OrderUnknownError,
    ProtectionError,
    redact_sensitive,
)
from app.execution.context import ExecutionContext
from app.execution.order_service import build_idempotency_key, order_service
from app.execution.order_state import OrderState, ProtectionState
from app.execution.result import ExecutionStatus, SymbolExecutionResult
from app.models import ExecutionIntent, RiskEvent, Strategy, StrategyLog, Trade
from app.risk.account_limits import account_risk_coordinator
from app.risk.emergency_service import is_emergency_stopped
from app.risk.preflight import check_live_execution_gate
from app.risk_guard import check_open_risk

logger = logging.getLogger(__name__)


def _norm_side(side: Any) -> str:
    s = str(side or "").lower().strip()
    if s in ("buy", "long"):
        return "long"
    if s in ("sell", "short"):
        return "short"
    return s


def compute_risk_based_notional(
    equity: Any,
    entry_price: Any,
    sl_price: Any,
    risk_per_trade_pct: Any,
    leverage: Any,
    max_position_pct: Any = 10.0,
) -> Decimal:
    """Compute risk-based notional USDT using exact Decimal arithmetic.

    Formula:
      stop_distance_pct = abs(entry_price - sl_price) / entry_price
      risk_budget = equity * (risk_per_trade_pct / 100)
      raw_notional = risk_budget / stop_distance_pct
      cap_pct = max_position_pct if max_position_pct > 0 else 10.0
      cap_notional = equity * leverage * (cap_pct / 100)
      notional = min(raw_notional, cap_notional)

    Fail-closed: raises ValueError when any required input is non-finite, boolean, <= 0,
    or when stop_distance_pct <= 0.
    """
    equity_dec = require_positive_decimal(equity, "equity")
    entry_dec = require_positive_decimal(entry_price, "entry_price")
    sl_dec = require_positive_decimal(sl_price, "sl_price")
    risk_pct_dec = require_positive_decimal(risk_per_trade_pct, "risk_per_trade_pct")
    leverage_dec = require_positive_decimal(leverage, "leverage")

    stop_distance_pct = abs(entry_dec - sl_dec) / entry_dec
    if not stop_distance_pct.is_finite() or stop_distance_pct <= 0:
        raise ValueError(f"stop_distance_pct 必须大于 0（entry={entry_dec}, sl={sl_dec}）")

    if max_position_pct is None or max_position_pct == "":
        cap_pct_dec = Decimal("10.0")
    else:
        parsed_cap = to_decimal(max_position_pct, field_name="max_position_pct")
        cap_pct_dec = parsed_cap if parsed_cap > 0 else Decimal("10.0")

    risk_budget = equity_dec * (risk_pct_dec / Decimal("100"))
    raw_notional = risk_budget / stop_distance_pct
    cap_notional = equity_dec * leverage_dec * (cap_pct_dec / Decimal("100"))
    final_notional = min(raw_notional, cap_notional)

    if not final_notional.is_finite() or final_notional <= 0:
        raise ValueError(f"计算名义仓位无效: {final_notional}")
    return final_notional


def adjust_tpsl_decimal(
    *,
    specs: MarketSpecs,
    side: str,
    current_price: Decimal,
    raw_tp: Any,
    raw_sl: Any,
) -> tuple[Decimal, Decimal] | None:
    """Validate and snap TP/SL prices using exchange tick_size (Decimal, no round(..., 4))."""
    try:
        tp = require_positive_decimal(raw_tp, "tp_price")
        sl = require_positive_decimal(raw_sl, "sl_price")
    except ValueError:
        return None

    tick = specs.tick_size
    tolerance = current_price * Decimal("0.005")

    if side == "long":
        if tp < current_price - tolerance or sl > current_price + tolerance:
            return None
        if tp <= current_price:
            tp = current_price + tick
        if sl >= current_price:
            sl = current_price - tick
        tp = normalize_price(tp, tick, rounding=ROUND_UP)
        sl = normalize_price(sl, tick, rounding=ROUND_DOWN)
        if not (tp > current_price and sl < current_price):
            return None
        return tp, sl

    if side == "short":
        if tp > current_price + tolerance or sl < current_price - tolerance:
            return None
        if tp >= current_price:
            tp = current_price - tick
        if sl <= current_price:
            sl = current_price + tick
        tp = normalize_price(tp, tick, rounding=ROUND_DOWN)
        sl = normalize_price(sl, tick, rounding=ROUND_UP)
        if not (tp < current_price and sl > current_price):
            return None
        return tp, sl

    return None


def execute_open_with_adapter(
    db,
    *,
    context: ExecutionContext,
    adapter: ExchangeAdapter,
    strategy: Strategy,
    symbol: str,
    side: str,
    current_price: float,
    equity: float,
    live_positions: list[dict],
    log: StrategyLog,
    ai_tp_price: Any = None,
    ai_sl_price: Any = None,
    confidence: int = 0,
    signal_candle_ts: int | None = None,
    ledger_sync_confirmed: bool | None = None,
) -> SymbolExecutionResult:
    """Execute open order strictly bound to `context` and `adapter` with account-level locking."""
    norm_sym = to_canonical_swap_symbol(symbol)
    t0 = time.monotonic()

    if not math.isfinite(current_price) or current_price <= 0 or not math.isfinite(equity) or equity <= 0:
        msg = f"价格或权益数据无效: price={current_price}, equity={equity}"
        log.error_message = msg
        log.execution_status = ExecutionStatus.DATA_ERROR.value
        return SymbolExecutionResult(symbol=norm_sym, status=ExecutionStatus.DATA_ERROR, action=side, error_message=msg)

    # 0. Mandatory live authorization & critical Preflight gate for risk-increasing opens (P0-03 & Round 3 E1)
    if context.is_live:
        live_ok, live_reason = check_live_execution_gate(
            db,
            strategy=strategy,
            context=context,
            require_credentials=False,
            adapter=adapter,
        )
        if not live_ok:
            log.error_message = live_reason
            log.risk_result = "LIVE_NOT_AUTHORIZED"
            log.execution_status = ExecutionStatus.RISK_REJECTED.value
            db.add(RiskEvent(
                exchange=context.exchange,
                environment=context.environment,
                account_id=context.account_id,
                strategy_id=strategy.id,
                execution_id=context.execution_id,
                event_type="live_gate_blocked",
                severity="critical",
                symbol=norm_sym,
                message=live_reason,
            ))
            db.commit()
            return SymbolExecutionResult(
                symbol=norm_sym,
                status=ExecutionStatus.RISK_REJECTED,
                action=side,
                error_message=live_reason,
            )

    # 1. Fetch exchange market specs (Fail Closed if unavailable or unsupported contract)
    try:
        specs = adapter.get_market_specs(norm_sym)
        specs.validate_linear_usdt()
    except Exception as exc:
        msg = f"合约规格无效或不可用 ({context.exchange} {norm_sym}): {redact_sensitive(exc)}"
        log.error_message = msg
        log.execution_status = ExecutionStatus.DATA_ERROR.value
        return SymbolExecutionResult(symbol=norm_sym, status=ExecutionStatus.DATA_ERROR, action=side, error_message=msg)

    px_dec = require_positive_decimal(current_price, "current_price")
    adjusted = adjust_tpsl_decimal(
        specs=specs,
        side=side,
        current_price=px_dec,
        raw_tp=ai_tp_price,
        raw_sl=ai_sl_price,
    )
    if adjusted is None:
        msg = f"止盈止损价格无效或方向错误: {side} 现价={px_dec}, TP={ai_tp_price}, SL={ai_sl_price}"
        log.error_message = msg
        log.risk_result = "REJECTED"
        log.execution_status = ExecutionStatus.RISK_REJECTED.value
        return SymbolExecutionResult(symbol=norm_sym, status=ExecutionStatus.RISK_REJECTED, action=side, error_message=msg)
    tp_dec, sl_dec = adjusted

    # 2. Account-level lock prevents multi-symbol / multi-strategy race conditions (P1-01)
    reservation_id: str | None = None
    action_name = "open_long" if side == "long" else "open_short"
    idem_key = build_idempotency_key(
        exchange=context.exchange,
        environment=context.environment,
        account_id=context.account_id,
        strategy_id=context.strategy_id,
        symbol=norm_sym,
        signal_candle_ts=signal_candle_ts,
        action=action_name,
    )
    existing_intent_found = False
    qty_dec = Decimal("0")

    with account_risk_coordinator.account_lock(context.account_scope_key):
      for _ in (0,):
        # 2a. Emergency stop check (P0-05)
        stopped, stop_reason = is_emergency_stopped(
            db,
            exchange=context.exchange,
            environment=context.environment,
            account_id=context.account_id,
        )
        if stopped:
            log.error_message = stop_reason
            log.risk_result = "EMERGENCY_STOPPED"
            log.execution_status = ExecutionStatus.RISK_REJECTED.value
            return SymbolExecutionResult(symbol=norm_sym, status=ExecutionStatus.RISK_REJECTED, action=side, error_message=stop_reason)

        # 2a-rec. Per-account recovery failure block (P1-04: isolates only the affected account)
        rec_blocked, rec_reason = account_risk_coordinator.is_account_recovery_blocked(context.account_scope_key)
        if rec_blocked:
            log.error_message = rec_reason
            log.risk_result = "RECOVERY_BLOCKED"
            log.execution_status = ExecutionStatus.RISK_REJECTED.value
            return SymbolExecutionResult(symbol=norm_sym, status=ExecutionStatus.RISK_REJECTED, action=side, error_message=rec_reason)

        # 2a-bis. Check if this exact idempotency_key already exists (P1-01: never double-reserve on retry!)
        existing_intent = (
            db.query(ExecutionIntent)
            .filter(ExecutionIntent.idempotency_key == idem_key)
            .first()
        )
        existing_res = account_risk_coordinator.get_by_idempotency_key(context.account_scope_key, idem_key)
        if existing_intent is not None or existing_res is not None:
            existing_intent_found = True
            if existing_intent is not None:
                qty_dec = to_decimal(existing_intent.requested_quantity, default=Decimal("0"))
            elif existing_res is not None:
                qty_dec = existing_res.contracts
            reservation_id = existing_res.reservation_id if existing_res is not None else None
            log.risk_result = "APPROVED"
            break

        # 2b. Refresh live positions & open orders inside account_lock (Fail Closed, prevents stale snapshots)
        try:
            live_positions = adapter.fetch_positions()
        except Exception as exc:
            msg = f"无法确认实时持仓（Fail Closed 禁止开仓）: {redact_sensitive(exc)}"
            log.error_message = msg
            log.risk_result = "DATA_ERROR"
            log.execution_status = ExecutionStatus.DATA_ERROR.value
            return SymbolExecutionResult(symbol=norm_sym, status=ExecutionStatus.DATA_ERROR, action=side, error_message=msg)

        try:
            open_orders = adapter.fetch_open_orders(norm_sym)
        except Exception as exc:
            msg = f"无法确认未成交挂单（Fail Closed 禁止开仓）: {redact_sensitive(exc)}"
            log.error_message = msg
            log.risk_result = "DATA_ERROR"
            log.execution_status = ExecutionStatus.DATA_ERROR.value
            return SymbolExecutionResult(symbol=norm_sym, status=ExecutionStatus.DATA_ERROR, action=side, error_message=msg)

        # Re-check fresh emergency stop after network I/O (fetch_positions / fetch_open_orders)
        stopped, stop_reason = is_emergency_stopped(
            db,
            exchange=context.exchange,
            environment=context.environment,
            account_id=context.account_id,
        )
        if stopped:
            log.error_message = stop_reason
            log.risk_result = "EMERGENCY_STOPPED"
            log.execution_status = ExecutionStatus.RISK_REJECTED.value
            return SymbolExecutionResult(symbol=norm_sym, status=ExecutionStatus.RISK_REJECTED, action=side, error_message=stop_reason)

        # 2c. Scoped daily PnL strictly backed by persisted LedgerSyncState (v2.1.2 P0-01)
        today_pnl_summary = compute_today_pnl_for_risk(
            db,
            exchange=context.exchange,
            environment=context.environment,
            account_id=context.account_id,
            ledger_sync_confirmed=ledger_sync_confirmed,
        )

        # 2d. Effective positions include live positions + open entry orders + active reservations (P1-01)
        effective_positions = account_risk_coordinator.effective_positions(
            context.account_scope_key,
            live_positions,
            open_orders,
        )

        # Scoped recent open trade for cooldown
        recent_open = (
            db.query(Trade)
            .filter(
                Trade.strategy_id == strategy.id,
                Trade.symbol == norm_sym,
                Trade.action == "open",
                Trade.exchange == context.exchange,
                Trade.environment == context.environment,
                Trade.account_id == context.account_id,
            )
            .order_by(Trade.created_at.desc())
            .first()
        )

        risk_decision = check_open_risk(
            strategy=strategy,
            symbol=norm_sym,
            side=side,
            confidence=confidence,
            entry_price=float(px_dec),
            tp_price=float(tp_dec),
            sl_price=float(sl_dec),
            equity=equity,
            all_positions=effective_positions,
            recent_open_time=recent_open.created_at if recent_open else None,
            today_realized_pnl=float(today_pnl_summary.net_pnl) if today_pnl_summary.confirmed else None,
            today_pnl_confirmed=today_pnl_summary.confirmed,
            today_pnl_unknown_reason=today_pnl_summary.unknown_reason,
            emergency_stopped=stopped,
            emergency_stop_reason=stop_reason,
            environment=context.environment,
        )
        if not risk_decision.allowed:
            log.error_message = risk_decision.reason
            log.risk_result = "REJECTED"
            log.execution_status = ExecutionStatus.RISK_REJECTED.value
            if "日亏损" in risk_decision.reason or "Fail Closed" in risk_decision.reason:
                db.add(RiskEvent(
                    exchange=context.exchange,
                    environment=context.environment,
                    account_id=context.account_id,
                    strategy_id=strategy.id,
                    execution_id=context.execution_id,
                    event_type="daily_loss",
                    severity="warning",
                    symbol=norm_sym,
                    message=risk_decision.reason,
                ))
            return SymbolExecutionResult(symbol=norm_sym, status=ExecutionStatus.RISK_REJECTED, action=side, error_message=risk_decision.reason)

        log.risk_result = "APPROVED"

        # 2e. Close opposite position strictly on THIS adapter with strict flat confirmation (P0-01 & P0-02)
        qty_epsilon = min(specs.step_size * Decimal("0.01"), Decimal("1e-8"))
        opposite_side = "short" if side == "long" else "long"
        opposite_contracts = sum(
            (
                abs(to_decimal(p.get("contracts"), default=Decimal("0")))
                for p in live_positions
                if to_canonical_swap_symbol(p.get("symbol", "")) == norm_sym
                and _norm_side(p.get("side", "")) == opposite_side
            ),
            Decimal("0"),
        )
        has_opposite_open_entry = any(
            not bool(o.get("reduceOnly") or (o.get("info") or {}).get("reduceOnly") in (True, "true", "True"))
            and _norm_side(o.get("side", "")) == opposite_side
            and abs(to_decimal(o.get("remaining") or o.get("amount"), default=Decimal("0"))) > qty_epsilon
            for o in open_orders
        )

        if has_opposite_open_entry:
            try:
                adapter.cancel_open_orders(norm_sym, entry_only=True)
                open_orders = adapter.fetch_open_orders(norm_sym)
            except Exception as exc:
                msg = f"撤销反向开仓挂单失败（Fail Closed 禁止继续反向开仓）: {redact_sensitive(exc)}"
                log.error_message = msg
                log.execution_status = ExecutionStatus.UNKNOWN.value
                return SymbolExecutionResult(symbol=norm_sym, status=ExecutionStatus.UNKNOWN, action=side, error_message=msg)

        if opposite_contracts > qty_epsilon:
            close_cid = f"jxC{context.execution_id[:10]}{strategy.id}"[:32]
            try:
                close_ord = adapter.close_position(norm_sym, opposite_side, opposite_contracts, client_order_id=close_cid)
            except OrderUnknownError as exc:
                msg = f"反向平仓超时状态未知（保留原保护单，禁止继续开仓）: {redact_sensitive(exc)}"
                log.error_message = msg
                log.execution_status = ExecutionStatus.UNKNOWN.value
                return SymbolExecutionResult(symbol=norm_sym, status=ExecutionStatus.UNKNOWN, action=side, error_message=msg)
            except Exception as exc:
                msg = f"反向平仓失败 ({context.exchange} {norm_sym} {opposite_side}): {redact_sensitive(exc)}"
                log.error_message = msg
                log.execution_status = ExecutionStatus.ORDER_FAILED.value
                return SymbolExecutionResult(symbol=norm_sym, status=ExecutionStatus.ORDER_FAILED, action=side, error_message=msg)

            close_dict = close_ord if isinstance(close_ord, dict) else {}
            close_oid = str(close_dict.get("id") or "")
            close_status = str(close_dict.get("status") or "").lower()
            close_filled_raw = close_dict.get("filled")
            close_filled = to_decimal(close_filled_raw, default=Decimal("0")) if close_filled_raw not in (None, "") else Decimal("0")

            # If fill info is incomplete or still open, query exchange order details
            if close_oid and (close_filled_raw in (None, "") or close_status in ("open", "submitted", "")):
                try:
                    fetched_close = adapter.fetch_order(close_oid, norm_sym, client_order_id=close_cid)
                    if isinstance(fetched_close, dict):
                        close_dict = fetched_close
                        close_status = str(close_dict.get("status") or close_status).lower()
                        if close_dict.get("filled") not in (None, ""):
                            close_filled = to_decimal(close_dict.get("filled"), default=Decimal("0"))
                except Exception as exc:
                    msg = f"反向平仓成交确认超时（保留原保护单，禁止继续开仓）: {redact_sensitive(exc)}"
                    log.error_message = msg
                    log.execution_status = ExecutionStatus.UNKNOWN.value
                    return SymbolExecutionResult(symbol=norm_sym, status=ExecutionStatus.UNKNOWN, action=side, error_message=msg)

            fee_dict = close_dict.get("fee") if isinstance(close_dict.get("fee"), dict) else {}
            db.add(Trade(
                strategy_id=strategy.id,
                symbol=norm_sym,
                side=opposite_side,
                action="close",
                price=float(to_decimal(close_dict.get("average") or close_dict.get("price"), default=px_dec)),
                quantity=float(close_filled if close_filled > 0 else opposite_contracts),
                order_id=close_oid,
                client_order_id=close_cid,
                pnl=None,
                status=close_status or "submitted",
                fee=float(to_decimal((fee_dict or {}).get("cost"), default=Decimal("0"))),
                exchange=context.exchange,
                environment=context.environment,
                account_id=context.account_id,
                execution_id=context.execution_id,
            ))
            db.commit()

            # Verify live remaining opposite position BEFORE cancelling TP/SL or opening new direction!
            try:
                post_pos = adapter.fetch_positions(norm_sym)
            except Exception as exc:
                msg = f"反向平仓后无法确认剩余仓位（保留原保护单，禁止继续开仓）: {redact_sensitive(exc)}"
                log.error_message = msg
                log.execution_status = ExecutionStatus.UNKNOWN.value
                return SymbolExecutionResult(symbol=norm_sym, status=ExecutionStatus.UNKNOWN, action=side, error_message=msg)

            rem = sum(
                (
                    abs(to_decimal(pp.get("contracts"), default=Decimal("0")))
                    for pp in post_pos
                    if to_canonical_swap_symbol(pp.get("symbol", "")) == norm_sym
                    and _norm_side(pp.get("side", "")) == opposite_side
                ),
                Decimal("0"),
            )

            if rem > qty_epsilon:
                # NEVER delete protection orders and NEVER open opposite side while original side remains!
                if close_status in ("canceled", "cancelled", "expired") and close_filled <= qty_epsilon:
                    msg = f"反向平仓订单已取消且零成交（剩余 {opposite_side} 仓位 {rem}，已保留保护单并中止反向开仓）"
                    log.error_message = msg
                    log.execution_status = ExecutionStatus.CANCELLED.value
                    return SymbolExecutionResult(symbol=norm_sym, status=ExecutionStatus.CANCELLED, action=side, order_id=close_oid, error_message=msg)
                if close_filled >= opposite_contracts - qty_epsilon:
                    msg = f"反向平仓回报全部成交但持仓快照仍有剩余 {rem}（可能存在持仓延迟，已保留保护单并中止反向开仓）"
                    log.error_message = msg
                    log.execution_status = ExecutionStatus.UNKNOWN.value
                    return SymbolExecutionResult(symbol=norm_sym, status=ExecutionStatus.UNKNOWN, action=side, order_id=close_oid, error_message=msg)
                if close_filled > qty_epsilon or rem < opposite_contracts - qty_epsilon:
                    msg = f"反向平仓仅部分成交（已平 {close_filled}，剩余 {opposite_side} 仓位 {rem}，已保留保护单并禁止继续开仓）"
                    log.error_message = msg
                    log.execution_status = ExecutionStatus.PARTIAL_SUCCESS.value
                    return SymbolExecutionResult(symbol=norm_sym, status=ExecutionStatus.PARTIAL_SUCCESS, action=side, order_id=close_oid, error_message=msg)
                msg = f"反向平仓零成交（剩余 {opposite_side} 仓位 {rem}，已保留保护单并禁止继续开仓）"
                log.error_message = msg
                log.execution_status = ExecutionStatus.ORDER_FAILED.value
                return SymbolExecutionResult(symbol=norm_sym, status=ExecutionStatus.ORDER_FAILED, action=side, order_id=close_oid, error_message=msg)

            # Confirmed flat (rem <= qty_epsilon): safely cancel old TP/SL and refresh balance/positions/open_orders
            try:
                adapter.cancel_position_tpsl(norm_sym, opposite_side)
            except Exception as tpsl_exc:
                logger.warning("Failed to cancel old TP/SL after confirmed flat reverse close: %s", redact_sensitive(tpsl_exc))

            try:
                from app.engine import _extract_usdt_balance
                refreshed_bal = adapter.fetch_balance()
                new_eq, _ = _extract_usdt_balance(refreshed_bal)
                if math.isfinite(new_eq) and new_eq > 0:
                    equity = new_eq
                live_positions = adapter.fetch_positions()
                open_orders = adapter.fetch_open_orders(norm_sym)
            except Exception as refresh_exc:
                msg = f"反向平仓后刷新余额/持仓失败（Fail Closed 暂停新开仓）: {redact_sensitive(refresh_exc)}"
                log.error_message = msg
                log.execution_status = ExecutionStatus.DATA_ERROR.value
                return SymbolExecutionResult(symbol=norm_sym, status=ExecutionStatus.DATA_ERROR, action=side, error_message=msg)

            # Re-verify risk limits with post-close equity and positions
            refreshed_eff = account_risk_coordinator.effective_positions(
                context.account_scope_key, live_positions, open_orders
            )
            post_risk = check_open_risk(
                strategy=strategy,
                symbol=norm_sym,
                side=side,
                confidence=confidence,
                entry_price=float(px_dec),
                tp_price=float(tp_dec),
                sl_price=float(sl_dec),
                equity=equity,
                all_positions=refreshed_eff,
                recent_open_time=recent_open.created_at if recent_open else None,
                today_realized_pnl=float(today_pnl_summary.net_pnl) if today_pnl_summary.confirmed else None,
                today_pnl_confirmed=today_pnl_summary.confirmed,
                today_pnl_unknown_reason=today_pnl_summary.unknown_reason,
                emergency_stopped=False,
                emergency_stop_reason="",
                environment=context.environment,
            )
            if not post_risk.allowed:
                log.error_message = post_risk.reason
                log.risk_result = "REJECTED"
                log.execution_status = ExecutionStatus.RISK_REJECTED.value
                return SymbolExecutionResult(symbol=norm_sym, status=ExecutionStatus.RISK_REJECTED, action=side, error_message=post_risk.reason)

        # 2f. Decimal sizing with exchange contract specs + reserved exposure (P1-01 & P1-05)
        raw_risk_pct = getattr(strategy, "risk_per_trade_pct", 0.0)
        try:
            risk_pct_dec = (
                Decimal("0")
                if raw_risk_pct is None
                else to_decimal(raw_risk_pct, field_name="risk_per_trade_pct")
            )
            if risk_pct_dec < 0:
                raise ValueError(f"risk_per_trade_pct 不能为负数: {risk_pct_dec}")
        except ValueError as exc:
            msg = f"风险仓位参数无效: {exc}"
            log.error_message = msg
            log.risk_result = "REJECTED"
            log.execution_status = ExecutionStatus.RISK_REJECTED.value
            return SymbolExecutionResult(
                symbol=norm_sym,
                status=ExecutionStatus.RISK_REJECTED,
                action=side,
                error_message=msg,
            )

        if risk_pct_dec > 0:
            try:
                pos_usdt_raw = compute_risk_based_notional(
                    equity=equity,
                    entry_price=px_dec,
                    sl_price=sl_dec,
                    risk_per_trade_pct=risk_pct_dec,
                    leverage=max(1, int(getattr(strategy, "leverage", 1) or 1)),
                    max_position_pct=getattr(strategy, "max_position_pct", 10.0),
                )
            except ValueError as exc:
                msg = f"风险仓位计算拦截: {exc}"
                log.error_message = msg
                log.risk_result = "REJECTED"
                log.execution_status = ExecutionStatus.RISK_REJECTED.value
                return SymbolExecutionResult(
                    symbol=norm_sym,
                    status=ExecutionStatus.RISK_REJECTED,
                    action=side,
                    error_message=msg,
                )
        else:
            pos_usdt_raw = to_decimal(getattr(strategy, "position_usdt", None), default=Decimal("0"))
            if pos_usdt_raw <= 0:
                pct = to_decimal(getattr(strategy, "max_position_pct", 10.0), default=Decimal("10"))
                lev = Decimal(max(1, int(getattr(strategy, "leverage", 1) or 1)))
                pos_usdt_raw = to_decimal(equity) * (pct / Decimal("100")) * lev

        held_contracts = sum(
            (abs(to_decimal(p.get("contracts"), default=Decimal("0")))
             for p in live_positions
             if to_canonical_swap_symbol(p.get("symbol", "")) == norm_sym and _norm_side(p.get("side", "")) == side),
            Decimal("0"),
        )
        pending_contracts = sum(
            (abs(to_decimal(o.get("remaining") or o.get("amount"), default=Decimal("0")))
             for o in open_orders
             if _norm_side(o.get("side", "")) == side),
            Decimal("0"),
        ) + account_risk_coordinator.reserved_contracts(context.account_scope_key, norm_sym, side)

        qty_dec = specs.size_for_budget(
            pos_usdt_raw,
            px_dec,
            held_amount=held_contracts,
            pending_amount=pending_contracts,
        )
        if qty_dec <= 0:
            msg = (
                f"剩余可开额度不足或低于最小下单量（预算 {pos_usdt_raw}U，已有持仓 {held_contracts}，"
                f"挂单/预占 {pending_contracts}，最小下单 {specs.min_amount}）"
            )
            log.error_message = msg
            log.risk_result = "REJECTED"
            log.execution_status = ExecutionStatus.RISK_REJECTED.value
            return SymbolExecutionResult(symbol=norm_sym, status=ExecutionStatus.RISK_REJECTED, action=side, error_message=msg)

        # A leftover TP/SL from a closed position would hit the new one, so it must be gone first.
        orphan_errors = order_service.cleanup_orphan_protection(
            db, scope=context.account_scope_key, adapter=adapter, symbol=norm_sym, block_on_deferred=True
        )
        if orphan_errors:
            msg = f"旧仓位残留的止盈止损单未清理，暂停新开仓: {'；'.join(orphan_errors)}"
            log.error_message = msg
            log.risk_result = "REJECTED"
            log.execution_status = ExecutionStatus.DATA_ERROR.value
            return SymbolExecutionResult(symbol=norm_sym, status=ExecutionStatus.DATA_ERROR, action=side, error_message=msg)

        # Reserve risk budget immediately while holding account lock (keyed by idempotency_key to prevent leaks!)
        notional_dec = specs.calc_notional_usdt(qty_dec, px_dec)
        res = account_risk_coordinator.reserve(
            scope=context.account_scope_key,
            symbol=norm_sym,
            side=side,
            notional_usdt=notional_dec,
            contracts=qty_dec,
            strategy_id=strategy.id,
            idempotency_key=idem_key,
        )
        reservation_id = res.reservation_id

    # 3. Execute order outside account lock (reservation keeps risk budget protected across threads!)
    log.planned_price = float(px_dec)
    log.planned_quantity = float(qty_dec)
    try:
        outcome = order_service.execute_open_order(
            db,
            context=context,
            adapter=adapter,
            symbol=norm_sym,
            side=side,
            quantity=qty_dec,
            leverage=int(getattr(strategy, "leverage", 1) or 1),
            planned_price=px_dec,
            tp_price=tp_dec,
            sl_price=sl_dec,
            signal_candle_ts=signal_candle_ts,
            reservation_id=reservation_id,
        )
    except OrderSubmissionError as exc:
        msg = f"下单被拒绝或失败: {redact_sensitive(exc)}"
        log.error_message = msg
        log.order_lifecycle = OrderState.REJECTED.value
        log.execution_status = ExecutionStatus.ORDER_FAILED.value
        log.duration_ms = int((time.monotonic() - t0) * 1000)
        return SymbolExecutionResult(symbol=norm_sym, status=ExecutionStatus.ORDER_FAILED, action=side, error_message=msg)
    except Exception as exc:
        if reservation_id:
            account_risk_coordinator.mark_unknown(reservation_id)
        msg = f"下单异常（状态未知，已保留风险预占）: {redact_sensitive(exc)}"
        log.error_message = msg
        log.order_lifecycle = OrderState.UNKNOWN.value
        log.execution_status = ExecutionStatus.UNKNOWN.value
        log.duration_ms = int((time.monotonic() - t0) * 1000)
        return SymbolExecutionResult(symbol=norm_sym, status=ExecutionStatus.UNKNOWN, action=side, error_message=msg)

    # 4. Populate decision trace & EXPLICIT, EXHAUSTIVE OrderState -> ExecutionStatus mapping (P1-02)
    log.order_placed = outcome.order_state in (
        OrderState.SUBMITTED,
        OrderState.PARTIALLY_FILLED,
        OrderState.FILLED,
    )
    log.order_id = outcome.order_id
    log.order_lifecycle = outcome.order_state.value
    log.protection_status = outcome.protection_state.value
    log.filled_quantity = float(outcome.filled_quantity)
    log.fee_usdt = float(outcome.fee_usdt)
    if outcome.average_price is not None and px_dec > 0:
        log.fill_price = float(outcome.average_price)
        diff = (outcome.average_price - px_dec) if side == "long" else (px_dec - outcome.average_price)
        log.slippage_bps = round(float(diff / px_dec * Decimal("10000")), 2)
    log.duration_ms = int((time.monotonic() - t0) * 1000)

    if outcome.emergency_blocked:
        log.error_message = outcome.error_message or "系统处于紧急停止状态，禁止新增开仓"
        log.risk_result = "EMERGENCY_STOPPED"
        log.execution_status = ExecutionStatus.RISK_REJECTED.value
        return SymbolExecutionResult(
            symbol=norm_sym,
            status=ExecutionStatus.RISK_REJECTED,
            action=side,
            order_id=outcome.order_id,
            client_order_id=outcome.client_order_id,
            error_message=log.error_message,
        )

    if outcome.order_state == OrderState.FILLED:
        if outcome.protection_state == ProtectionState.PROTECTED:
            log.execution_status = ExecutionStatus.SUCCESS.value
            return SymbolExecutionResult(
                symbol=norm_sym,
                status=ExecutionStatus.SUCCESS,
                action=side,
                order_id=outcome.order_id,
                client_order_id=outcome.client_order_id,
            )
        log.error_message = outcome.error_message or "开仓已成交但止盈止损保护单未完整确认，请立即人工核对"
        log.execution_status = ExecutionStatus.PROTECTION_FAILED.value
        from app.runtime_status import record
        record("protection:" + norm_sym, False, log.error_message)
        return SymbolExecutionResult(
            symbol=norm_sym,
            status=ExecutionStatus.PROTECTION_FAILED,
            action=side,
            order_id=outcome.order_id,
            client_order_id=outcome.client_order_id,
            error_message=log.error_message,
        )

    if outcome.order_state in (OrderState.SUBMITTED, OrderState.SUBMITTING):
        log.error_message = outcome.error_message or "订单已提交，等待成交确认"
        log.execution_status = ExecutionStatus.PENDING.value
        return SymbolExecutionResult(
            symbol=norm_sym,
            status=ExecutionStatus.PENDING,
            action=side,
            order_id=outcome.order_id,
            client_order_id=outcome.client_order_id,
            error_message=log.error_message,
        )

    if outcome.order_state == OrderState.PARTIALLY_FILLED:
        if outcome.protection_state in (
            ProtectionState.UNPROTECTED,
            ProtectionState.FAILED,
            ProtectionState.PARTIAL,
            ProtectionState.UNKNOWN,
        ):
            log.error_message = outcome.error_message or "部分成交但止盈止损保护单未完整确认，请立即人工核对"
            log.execution_status = ExecutionStatus.PROTECTION_FAILED.value
            from app.runtime_status import record
            record("protection:" + norm_sym, False, log.error_message)
            return SymbolExecutionResult(
                symbol=norm_sym,
                status=ExecutionStatus.PROTECTION_FAILED,
                action=side,
                order_id=outcome.order_id,
                client_order_id=outcome.client_order_id,
                error_message=log.error_message,
            )
        log.error_message = outcome.error_message or f"订单部分成交（已成交 {outcome.filled_quantity}）"
        log.execution_status = ExecutionStatus.PARTIAL_SUCCESS.value
        return SymbolExecutionResult(
            symbol=norm_sym,
            status=ExecutionStatus.PARTIAL_SUCCESS,
            action=side,
            order_id=outcome.order_id,
            client_order_id=outcome.client_order_id,
            error_message=log.error_message,
        )

    if outcome.order_state == OrderState.REJECTED:
        log.error_message = outcome.error_message or "订单被交易所拒绝"
        log.execution_status = ExecutionStatus.ORDER_FAILED.value
        return SymbolExecutionResult(
            symbol=norm_sym,
            status=ExecutionStatus.ORDER_FAILED,
            action=side,
            order_id=outcome.order_id,
            client_order_id=outcome.client_order_id,
            error_message=log.error_message,
        )

    if outcome.order_state == OrderState.CANCELLED:
        log.error_message = outcome.error_message or "订单已取消且未成交"
        log.execution_status = ExecutionStatus.CANCELLED.value
        return SymbolExecutionResult(
            symbol=norm_sym,
            status=ExecutionStatus.CANCELLED,
            action=side,
            order_id=outcome.order_id,
            client_order_id=outcome.client_order_id,
            error_message=log.error_message,
        )

    # UNKNOWN or any unhandled state MUST NEVER default to SUCCESS!
    log.error_message = outcome.error_message or f"订单状态未知或未处理（{outcome.order_state.value}），等待对账确认"
    log.execution_status = ExecutionStatus.UNKNOWN.value
    return SymbolExecutionResult(
        symbol=norm_sym,
        status=ExecutionStatus.UNKNOWN,
        action=side,
        order_id=outcome.order_id,
        client_order_id=outcome.client_order_id,
        error_message=log.error_message,
    )


def execute_close_with_adapter(
    db,
    *,
    context: ExecutionContext,
    adapter: ExchangeAdapter,
    strategy: Strategy,
    symbol: str,
    side: str,
    live_positions: list[dict],
    log: StrategyLog,
) -> SymbolExecutionResult:
    """Close an open position strictly through `adapter`, verifying flat before canceling TP/SL."""
    norm_sym = to_canonical_swap_symbol(symbol)
    target_qty = Decimal("0")
    for p in live_positions:
        if to_canonical_swap_symbol(p.get("symbol", "")) == norm_sym and _norm_side(p.get("side", "")) == side:
            target_qty += abs(to_decimal(p.get("contracts"), default=Decimal("0")))

    if target_qty <= 0:
        log.parsed_action = "hold"
        extra = f"当前无{side}方向持仓，已忽略平仓指令"
        log.parsed_reasoning = f"{log.parsed_reasoning}；{extra}" if log.parsed_reasoning else extra
        log.error_message = ""
        log.execution_status = ExecutionStatus.HOLD.value
        return SymbolExecutionResult(symbol=norm_sym, status=ExecutionStatus.HOLD, action="hold")

    close_cid = f"jxC{context.execution_id[:10]}{strategy.id}"[:32]
    try:
        order = adapter.close_position(norm_sym, side, target_qty, client_order_id=close_cid)
    except OrderUnknownError as exc:
        msg = f"平仓超时状态未知（保留保护单）: {redact_sensitive(exc)}"
        log.error_message = msg
        log.execution_status = ExecutionStatus.UNKNOWN.value
        return SymbolExecutionResult(symbol=norm_sym, status=ExecutionStatus.UNKNOWN, action=f"close_{side}", error_message=msg)
    except Exception as exc:
        msg = f"平仓失败: {redact_sensitive(exc)}"
        log.error_message = msg
        log.execution_status = ExecutionStatus.ORDER_FAILED.value
        return SymbolExecutionResult(symbol=norm_sym, status=ExecutionStatus.ORDER_FAILED, action=f"close_{side}", error_message=msg)

    order_dict = order if isinstance(order, dict) else {}
    oid = str(order_dict.get("id") or "")
    close_price = float(to_decimal(order_dict.get("average") or order_dict.get("price"), default=Decimal("0")))
    fee_dict = order_dict.get("fee") if isinstance(order_dict.get("fee"), dict) else {}
    fee_cost = float(to_decimal((fee_dict or {}).get("cost"), default=Decimal("0")))

    # Verify flat before canceling protection orders!
    try:
        post_pos = adapter.fetch_positions(norm_sym)
        rem = sum(
            (abs(to_decimal(pp.get("contracts"), default=Decimal("0")))
             for pp in post_pos
             if to_canonical_swap_symbol(pp.get("symbol", "")) == norm_sym and _norm_side(pp.get("side", "")) == side),
            Decimal("0"),
        )
        if rem <= 0:
            adapter.cancel_position_tpsl(norm_sym, side)
    except Exception as exc:
        logger.warning("Post-close verification/TPSL cleanup warning on %s %s: %s", context.exchange, norm_sym, redact_sensitive(exc))

    log.order_placed = True
    log.order_id = oid
    log.fill_price = close_price if close_price > 0 else None
    log.filled_quantity = float(target_qty)
    log.fee_usdt = fee_cost
    log.execution_status = ExecutionStatus.SUCCESS.value

    db.add(Trade(
        strategy_id=strategy.id,
        symbol=norm_sym,
        side=side,
        action="close",
        price=close_price,
        quantity=float(target_qty),
        order_id=oid,
        client_order_id=close_cid,
        pnl=None,
        status="submitted",
        fee=fee_cost,
        exchange=context.exchange,
        environment=context.environment,
        account_id=context.account_id,
        execution_id=context.execution_id,
    ))
    db.commit()

    return SymbolExecutionResult(
        symbol=norm_sym,
        status=ExecutionStatus.SUCCESS,
        action=f"close_{side}",
        order_id=oid,
        client_order_id=close_cid,
    )
