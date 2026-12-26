"""Account-level concurrency control and risk budget reservations (P1-01)."""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from threading import Lock, RLock
from typing import Iterator

from app.adapters.base import to_canonical_swap_symbol
from app.decimal_utils import to_decimal
from app.execution.order_state import ACTIVE_RISK_ORDER_STATES
from app.models import ExecutionIntent


@dataclass
class PositionReservation:
    reservation_id: str
    scope: tuple[str, str, str]  # (exchange, environment, account_id)
    symbol: str
    side: str
    notional_usdt: Decimal
    contracts: Decimal
    strategy_id: int | None = None
    idempotency_key: str = ""
    status: str = "RESERVED"  # RESERVED | UNKNOWN | RELEASED


@dataclass
class InFlightSubmission:
    intent_id: str
    scope: tuple[str, str, str]
    symbol: str
    side: str
    reservation_id: str | None = None


class AccountRiskCoordinator:
    """Thread-safe account-level lock + in-flight risk budget reservation tracker.

    Prevents:
    - Multiple symbols in one strategy loop exceeding max_open_positions using stale snapshots.
    - Multiple strategies sharing the same (exchange, environment, account_id) racing on balance/slots.
    - Unknown/timed-out orders releasing risk budget prematurely.
    - Emergency stop vs. order submission races via a linearizable in-memory barrier.
    """

    def __init__(self) -> None:
        self._guard = Lock()
        self._account_locks: dict[tuple[str, str, str], RLock] = {}
        self._reservations: dict[str, PositionReservation] = {}
        self._in_flight: dict[str, InFlightSubmission] = {}
        self._recovery_blocked: dict[tuple[str, str, str], str] = {}

    def _get_lock(self, scope: tuple[str, str, str]) -> RLock:
        with self._guard:
            lock = self._account_locks.get(scope)
            if lock is None:
                lock = RLock()
                self._account_locks[scope] = lock
            return lock

    @contextmanager
    def account_lock(self, scope: tuple[str, str, str]) -> Iterator[None]:
        """Acquire exclusive lock for (exchange, environment, account_id)."""
        lock = self._get_lock(scope)
        lock.acquire()
        try:
            yield
        finally:
            lock.release()

    def reserve(
        self,
        *,
        scope: tuple[str, str, str],
        symbol: str,
        side: str,
        notional_usdt: Decimal,
        contracts: Decimal = Decimal("0"),
        strategy_id: int | None = None,
        reservation_id: str | None = None,
        idempotency_key: str = "",
    ) -> PositionReservation:
        norm_sym = to_canonical_swap_symbol(symbol)
        norm_side = side.strip().lower()
        with self._guard:
            if idempotency_key:
                for existing in self._reservations.values():
                    if existing.scope == scope and existing.idempotency_key == idempotency_key and existing.status in ("RESERVED", "UNKNOWN"):
                        return existing
            res_id = reservation_id or uuid.uuid4().hex[:16]
            res = PositionReservation(
                reservation_id=res_id,
                scope=scope,
                symbol=norm_sym,
                side=norm_side,
                notional_usdt=max(Decimal("0"), notional_usdt),
                contracts=max(Decimal("0"), contracts),
                strategy_id=strategy_id,
                idempotency_key=idempotency_key,
                status="RESERVED",
            )
            self._reservations[res_id] = res
            return res

    def get_by_idempotency_key(self, scope: tuple[str, str, str], idempotency_key: str) -> PositionReservation | None:
        if not idempotency_key:
            return None
        with self._guard:
            for r in self._reservations.values():
                if r.scope == scope and r.idempotency_key == idempotency_key and r.status in ("RESERVED", "UNKNOWN"):
                    return r
        return None

    def release_by_idempotency_key(self, scope: tuple[str, str, str], idempotency_key: str) -> None:
        if not idempotency_key:
            return
        with self._guard:
            to_del = [
                rid for rid, r in self._reservations.items()
                if r.scope == scope and r.idempotency_key == idempotency_key
            ]
            for rid in to_del:
                res = self._reservations.pop(rid, None)
                if res is not None:
                    res.status = "RELEASED"

    def update_fill(self, reservation_id: str, *, remaining_notional: Decimal, remaining_contracts: Decimal) -> None:
        with self._guard:
            res = self._reservations.get(reservation_id)
            if res is None:
                return
            res.notional_usdt = max(Decimal("0"), remaining_notional)
            res.contracts = max(Decimal("0"), remaining_contracts)
            if res.notional_usdt <= 0 and res.contracts <= 0:
                res.status = "RELEASED"
                self._reservations.pop(reservation_id, None)

    def mark_unknown(self, reservation_id: str) -> None:
        """Keep risk reservation active when order outcome is UNKNOWN (timeout)."""
        with self._guard:
            res = self._reservations.get(reservation_id)
            if res is not None:
                res.status = "UNKNOWN"

    def release(self, reservation_id: str) -> None:
        """Release reservation on definite rejection/cancellation/completion."""
        with self._guard:
            res = self._reservations.pop(reservation_id, None)
            if res is not None:
                res.status = "RELEASED"

    def clear_all(self) -> None:
        with self._guard:
            self._reservations.clear()
            self._in_flight.clear()
            self._recovery_blocked.clear()

    def block_account_recovery_failed(self, scope: tuple[str, str, str], reason: str) -> None:
        """Block new risk-increasing opens ONLY for the affected account scope when recovery fails."""
        with self._guard:
            self._recovery_blocked[scope] = reason or "未完成订单恢复对账失败，已阻断该账户新增开仓"

    def clear_account_recovery_block(self, scope: tuple[str, str, str]) -> None:
        """Unblock an account scope once all its unfinished intents have been reconciled cleanly."""
        with self._guard:
            self._recovery_blocked.pop(scope, None)

    def is_account_recovery_blocked(self, scope: tuple[str, str, str]) -> tuple[bool, str]:
        with self._guard:
            reason = self._recovery_blocked.get(scope)
            if reason:
                return True, reason
            return False, ""

    def authorize_risk_submission(
        self,
        db,
        *,
        scope: tuple[str, str, str],
        intent_id: str,
        symbol: str,
        side: str,
        reservation_id: str | None = None,
    ) -> tuple[bool, str]:
        """Final linearizable authorization gate right before exchange place_order.

        Synchronizes with EmergencyService via `_guard` and a fresh DB read so
        no new risk-increasing order can enter submission after emergency stop commits,
        and any order already past this gate is visible in `get_in_flight_submissions`.
        """
        from app.risk.emergency_service import is_emergency_stopped

        ex, env, acct = scope
        with self._guard:
            stopped, reason = is_emergency_stopped(
                db, exchange=ex, environment=env, account_id=acct
            )
            if stopped:
                return False, reason
            self._in_flight[intent_id] = InFlightSubmission(
                intent_id=intent_id,
                scope=scope,
                symbol=to_canonical_swap_symbol(symbol),
                side=side.strip().lower(),
                reservation_id=reservation_id,
            )
            return True, ""

    def finish_risk_submission(self, intent_id: str) -> None:
        """Remove an order from the in-flight submission registry after exchange call completes."""
        with self._guard:
            self._in_flight.pop(intent_id, None)

    def get_in_flight_submissions(
        self,
        *,
        exchange: str | None = None,
        environment: str | None = None,
        account_id: str | None = None,
        exchanges: tuple[str, ...] = (),
        all_configured_accounts: bool = False,
    ) -> list[dict[str, str]]:
        """Snapshot currently in-flight risk submissions matching an emergency scope."""
        with self._guard:
            matched: list[dict[str, str]] = []
            for item in self._in_flight.values():
                ex, env, acct = item.scope
                if not all_configured_accounts:
                    if environment and env != environment:
                        continue
                    if exchanges and ex not in exchanges:
                        continue
                    if exchange and ex != exchange:
                        continue
                    if account_id and acct != account_id:
                        continue
                matched.append({
                    "intent_id": item.intent_id,
                    "exchange": ex,
                    "environment": env,
                    "account_id": acct,
                    "symbol": item.symbol,
                    "side": item.side,
                })
            return matched

    def active_reservations(self, scope: tuple[str, str, str]) -> list[PositionReservation]:
        with self._guard:
            return [
                r for r in self._reservations.values()
                if r.scope == scope and r.status in ("RESERVED", "UNKNOWN")
            ]

    def reserved_notional(self, scope: tuple[str, str, str]) -> Decimal:
        return sum((r.notional_usdt for r in self.active_reservations(scope)), Decimal("0"))

    def reserved_contracts(self, scope: tuple[str, str, str], symbol: str, side: str) -> Decimal:
        norm_sym = to_canonical_swap_symbol(symbol)
        norm_side = side.strip().lower()
        return sum(
            (r.contracts for r in self.active_reservations(scope) if r.symbol == norm_sym and r.side == norm_side),
            Decimal("0"),
        )

    def effective_positions(
        self,
        scope: tuple[str, str, str],
        exchange_positions: list[dict],
        open_orders: list[dict] | None = None,
    ) -> list[dict]:
        """Merge live exchange positions + pending open orders + active reservations."""
        merged = list(exchange_positions or [])
        for o in open_orders or []:
            is_reduce = bool(o.get("reduceOnly") or (o.get("info") or {}).get("reduceOnly") in (True, "true", "True"))
            if is_reduce:
                continue
            rem = abs(float(o.get("remaining") or o.get("amount") or 0.0))
            if rem > 0:
                o_side = str(o.get("side") or "").lower()
                mapped = "long" if o_side in ("buy", "long") else ("short" if o_side in ("sell", "short") else o_side)
                merged.append({
                    "symbol": to_canonical_swap_symbol(o.get("symbol", "")),
                    "side": mapped,
                    "contracts": rem,
                    "_source": "open_order",
                })
        for r in self.active_reservations(scope):
            merged.append({
                "symbol": r.symbol,
                "side": r.side,
                "contracts": float(r.contracts) if r.contracts > 0 else 1.0,
                "_source": "reservation",
                "_reservation_id": r.reservation_id,
            })
        return merged

    def recover_from_db(self, db) -> int:
        """Restore active/unknown open ExecutionIntent reservations after app restart."""
        active_states = [s.value for s in ACTIVE_RISK_ORDER_STATES]
        intents = (
            db.query(ExecutionIntent)
            .filter(
                ExecutionIntent.order_state.in_(active_states),
                ExecutionIntent.action.in_(["open_long", "open_short"]),
            )
            .all()
        )
        restored = 0
        for intent in intents:
            scope = (intent.exchange, intent.environment, intent.account_id)
            req = to_decimal(intent.requested_quantity, default=Decimal("0"))
            filled = to_decimal(intent.filled_quantity, default=Decimal("0"))
            rem = max(Decimal("0"), req - filled)
            px = to_decimal(intent.planned_price, default=Decimal("0"))
            res = self.reserve(
                scope=scope,
                symbol=intent.symbol,
                side=intent.side,
                notional_usdt=rem * px if px > 0 else Decimal("0"),
                contracts=rem,
                strategy_id=intent.strategy_id,
                reservation_id=f"intent:{intent.intent_id}",
                idempotency_key=intent.idempotency_key,
            )
            if intent.order_state == "UNKNOWN":
                self.mark_unknown(res.reservation_id)
            restored += 1
        return restored


account_risk_coordinator = AccountRiskCoordinator()
