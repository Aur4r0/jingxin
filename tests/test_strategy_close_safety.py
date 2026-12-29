"""Comprehensive tests for P0 strategy close safety fixes:
1. Provable strategy attribution & close quantity capping (no auto-close of manual/other/legacy/ambiguous positions).
2. Strict close state separation (SUBMITTED/PARTIALLY_FILLED/FILLED/REJECTED/UNKNOWN), deduplicated fill ledger, no fabricated fills or premature TP/SL cancel.
3. Persistent, symbol-distinct close intents with cross-round, restart, and concurrency reconciliation.
4. Demo/live isolation, legacy DB migration, and preservation of manual/emergency disposal.
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import threading
import time
import unittest
from datetime import timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from app.adapters.base import ExchangeAdapter, MarketSpecs, to_canonical_swap_symbol
from app.exceptions import (
    ExchangeConnectionError,
    ExchangeUnsupportedCapabilityError,
    OrderSubmissionError,
    OrderUnknownError,
)
from app.execution.context import ExecutionContext, VenueCredentials
from app.execution.order_service import OrderService, build_close_idempotency_key
from app.execution.order_state import OrderState
from app.execution.position_ledger import (
    build_strategy_scoped_positions,
    compute_strategy_position_attribution,
    resolve_synced_position_strategy_id,
)
from app.execution.result import ExecutionStatus
from app.execution.runner import execute_close_with_adapter, execute_open_with_adapter
from app.migrations import SCHEMA_VERSION, run_sqlite_migrations
from app.models import (
    Base,
    ExecutionFill,
    ExecutionIntent,
    IntentFill,
    Position,
    ProtectionOrder,
    RiskEvent,
    Strategy,
    StrategyLog,
    SystemConfig,
    Trade,
)
from app.risk.account_limits import account_risk_coordinator
from app.risk.emergency_service import EmergencyScope, EmergencyService
from app.time_utils import utc_now, utc_now_naive


class _MockCloseExchangeAdapter(ExchangeAdapter):
    exchange_name = "okx"
    supports_protection_cancel_by_id = True

    def __init__(
        self,
        ctx: ExecutionContext,
        creds: VenueCredentials,
        *,
        positions: list[dict] | None = None,
        close_handler=None,
        fetch_order_handler=None,
        post_fetch_positions_error: Exception | None = None,
        recent_fills: list[dict] | None = None,
        fetch_recent_fills_error: Exception | None = None,
    ):
        super().__init__(ctx, creds)
        self._lock = threading.Lock()
        self.positions: list[dict] = [dict(p) for p in (positions or [])]
        self.close_handler = close_handler
        self.fetch_order_handler = fetch_order_handler
        self.post_fetch_positions_error = post_fetch_positions_error
        self.recent_fills: list[dict] = list(recent_fills or [])
        self.fetch_recent_fills_error = fetch_recent_fills_error
        self.fetch_recent_fills_calls: list[dict] = []
        self.close_calls: list[dict] = []
        self.fetch_order_calls: list[dict] = []
        self.cancel_tpsl_calls: list[tuple[str, str]] = []
        self.cancel_prot_by_id_calls: list[tuple[str, list[str]]] = []
        self.orders_by_cid: dict[str, dict] = {}
        self.orders_by_oid: dict[str, dict] = {}

    def _reduce_position(self, symbol: str, side: str, qty: Decimal) -> None:
        norm = to_canonical_swap_symbol(symbol)
        new_pos: list[dict] = []
        rem_to_sub = qty
        for p in self.positions:
            if to_canonical_swap_symbol(p.get("symbol", "")) == norm and p.get("side") == side and rem_to_sub > 0:
                cur = Decimal(str(p.get("contracts", 0)))
                left = max(Decimal("0"), cur - rem_to_sub)
                rem_to_sub = max(Decimal("0"), rem_to_sub - cur)
                if left > 0:
                    updated = dict(p)
                    updated["contracts"] = float(left)
                    new_pos.append(updated)
            else:
                new_pos.append(p)
        self.positions = new_pos

    def fetch_balance(self):
        return {"total": {"USDT": 10000.0}, "free": {"USDT": 10000.0}}

    def fetch_positions(self, symbol=None):
        with self._lock:
            if self.post_fetch_positions_error is not None and self.close_calls:
                raise self.post_fetch_positions_error
            if symbol is None:
                return [dict(p) for p in self.positions]
            norm = to_canonical_swap_symbol(symbol)
            return [dict(p) for p in self.positions if to_canonical_swap_symbol(p.get("symbol", "")) == norm]

    def fetch_open_orders(self, symbol=None):
        return []

    def fetch_order(self, order_id, symbol, *, client_order_id=""):
        with self._lock:
            self.fetch_order_calls.append({"order_id": order_id, "symbol": symbol, "client_order_id": client_order_id})
            if self.fetch_order_handler is not None:
                return self.fetch_order_handler(order_id, symbol, client_order_id)
            if client_order_id and client_order_id in self.orders_by_cid:
                return dict(self.orders_by_cid[client_order_id])
            if order_id and order_id in self.orders_by_oid:
                return dict(self.orders_by_oid[order_id])
            return {"id": order_id or "ord-unknown", "status": "open", "filled": 0.0, "amount": 0.0}

    def fetch_recent_fills(self, symbol, *, since_ms=None, limit=100):
        with self._lock:
            self.fetch_recent_fills_calls.append({"symbol": symbol, "since_ms": since_ms, "limit": limit})
            if self.fetch_recent_fills_error is not None:
                raise self.fetch_recent_fills_error
            return [dict(r) for r in self.recent_fills]

    def fetch_ticker(self, symbol):
        return {"last": 100.0}

    def fetch_ohlcv(self, symbol, timeframe="15m", limit=200, since=None):
        return []

    def get_market_specs(self, symbol):
        norm = to_canonical_swap_symbol(symbol)
        return MarketSpecs(
            exchange="okx",
            symbol=norm,
            ccxt_symbol=norm,
            base_currency=norm.split("-")[0],
            quote_currency="USDT",
            settle_currency="USDT",
            contract_type="linear",
            contract_size=Decimal("1"),
            tick_size=Decimal("0.01"),
            step_size=Decimal("0.01"),
            min_amount=Decimal("0.01"),
        )

    def set_leverage(self, symbol, leverage, side="long"):
        return None

    def place_order(self, symbol, side, amount, leverage, *, client_order_id="", reduce_only=False):
        return {
            "id": f"open-{client_order_id or '1'}",
            "status": "closed",
            "filled": float(amount),
            "amount": float(amount),
            "average": 100.0,
            "fee": {"cost": 0.05},
        }

    def close_position(self, symbol, side, amount, *, client_order_id=""):
        with self._lock:
            call = {"symbol": symbol, "side": side, "amount": amount, "client_order_id": client_order_id}
            self.close_calls.append(call)
            if self.close_handler is not None:
                return self.close_handler(self, symbol, side, amount, client_order_id)
            oid = f"close-{len(self.close_calls)}"
            self._reduce_position(symbol, side, amount)
            resp = {
                "id": oid,
                "clientOrderId": client_order_id,
                "status": "closed",
                "filled": float(amount),
                "amount": float(amount),
                "average": 105.0,
                "fee": {"cost": 0.02},
                "trades": [{"id": f"fill-{oid}-1", "amount": float(amount), "price": 105.0, "fee": {"cost": 0.02}}],
            }
            self.orders_by_cid[client_order_id] = resp
            self.orders_by_oid[oid] = resp
            return dict(resp)

    def place_tp_sl(self, symbol, side, size, tp_price, sl_price):
        return {"tp_order_id": "tp-1", "sl_order_id": "sl-1", "errors": []}

    def cancel_position_tpsl(self, symbol, side):
        with self._lock:
            self.cancel_tpsl_calls.append((symbol, side))
            return 1

    def cancel_protection_orders(self, symbol, order_ids):
        with self._lock:
            self.cancel_prot_by_id_calls.append((symbol, list(order_ids)))
            return set(order_ids)

    def cancel_open_orders(self, symbol=None, *, entry_only=False):
        return 0


class StrategyCloseSafetyTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "close_safety.db")
        self.engine = create_engine(f"sqlite:///{self.db_path}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(bind=self.engine)
        self.Session = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        account_risk_coordinator.clear_all()

        db = self.Session()
        db.add(SystemConfig(id=1, emergency_stop_active=False))
        s1 = Strategy(name="StratA", enabled=True, exchange="okx", execution_environment="demo", prompt_template="t", symbols_json='["BTC-USDT-SWAP"]')
        s2 = Strategy(name="StratB", enabled=True, exchange="okx", execution_environment="demo", prompt_template="t", symbols_json='["BTC-USDT-SWAP"]')
        db.add_all([s1, s2])
        db.commit()
        self.s1_id = s1.id
        self.s2_id = s2.id
        db.close()

    def tearDown(self):
        account_risk_coordinator.clear_all()
        self.engine.dispose()
        self._tmp.cleanup()

    def _ctx(self, strategy_id: int, *, env: str = "demo", account_id: str = "acct-demo-1", execution_id: str = "exec-1") -> ExecutionContext:
        return ExecutionContext(
            exchange="okx",
            environment=env,
            account_id=account_id,
            strategy_id=strategy_id,
            execution_id=execution_id,
            config_version="v1",
            started_at=utc_now(),
        )

    def _creds(self, *, env: str = "demo", account_id: str = "acct-demo-1") -> VenueCredentials:
        return VenueCredentials(
            exchange="okx",
            environment=env,
            api_key="k",
            secret="s",
            passphrase="p",
            proxy="",
            account_id=account_id,
            config_version="v1",
        )

    def _seed_open_intent(
        self,
        db,
        *,
        strategy_id: int,
        symbol: str = "BTC-USDT-SWAP",
        side: str = "long",
        qty: str = "2",
        env: str = "demo",
        account_id: str = "acct-demo-1",
        intent_id: str | None = None,
        order_state: str = "FILLED",
        tp_oid: str = "",
        sl_oid: str = "",
    ) -> ExecutionIntent:
        iid = intent_id or f"open-{strategy_id}-{symbol}-{side}-{qty}-{time.time_ns()}"
        it = ExecutionIntent(
            intent_id=iid,
            idempotency_key=f"idem-{iid}",
            client_order_id=f"jxO{iid[:20]}",
            exchange="okx",
            environment=env,
            account_id=account_id,
            strategy_id=strategy_id,
            symbol=symbol,
            action=f"open_{side}",
            side=side,
            order_state=order_state,
            protection_state="PROTECTED" if (tp_oid or sl_oid) else "NONE",
            requested_quantity=qty,
            filled_quantity=qty if order_state in ("FILLED", "PARTIALLY_FILLED") else "0",
            exchange_order_id=f"ex-{iid}",
            tp_order_id=tp_oid,
            sl_order_id=sl_oid,
        )
        db.add(it)
        if tp_oid:
            db.add(ProtectionOrder(
                intent_id=iid, exchange="okx", environment=env, account_id=account_id,
                symbol=symbol, side=side, leg="tp", exchange_order_id=tp_oid, quantity=qty, status="ACTIVE",
            ))
        if sl_oid:
            db.add(ProtectionOrder(
                intent_id=iid, exchange="okx", environment=env, account_id=account_id,
                symbol=symbol, side=side, leg="sl", exchange_order_id=sl_oid, quantity=qty, status="ACTIVE",
            ))
        db.commit()
        return it

    # ──────────────── 1. Mixed positions & Attribution ────────────────

    def test_01_mixed_strategy_and_manual_position_closes_only_strategy_share(self):
        """Strategy A holds 2.0 + Manual holds 3.0 = 5.0 live.
        Strategy A must only see 2.0, close ONLY 2.0, preserve 3.0 manual + manual TP/SL,
        cancel only its own protection IDs, and refuse any further auto-close on the remaining 3.0.
        """
        db = self.Session()
        try:
            self._seed_open_intent(db, strategy_id=self.s1_id, qty="2", tp_oid="tp-a1", sl_oid="sl-a1")
            ctx = self._ctx(self.s1_id)
            adapter = _MockCloseExchangeAdapter(
                ctx, self._creds(),
                positions=[{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 5.0, "entryPrice": 100.0}],
            )

            # Scoped decision view only exposes 2.0 to Strategy A, NOT 5.0
            scoped = build_strategy_scoped_positions(
                db, exchange="okx", environment="demo", account_id="acct-demo-1",
                strategy_id=self.s1_id, live_positions=adapter.positions, symbol="BTC-USDT-SWAP",
            )
            self.assertEqual(len(scoped), 1)
            self.assertEqual(scoped[0]["contracts"], 2.0)

            strat = db.query(Strategy).filter(Strategy.id == self.s1_id).one()
            log1 = StrategyLog(strategy_id=self.s1_id, symbol="BTC-USDT-SWAP")
            res1 = execute_close_with_adapter(
                db, context=ctx, adapter=adapter, strategy=strat,
                symbol="BTC-USDT-SWAP", side="long", live_positions=list(adapter.positions),
                log=log1, signal_candle_ts=1700001000,
            )
            self.assertEqual(res1.status, ExecutionStatus.SUCCESS)
            self.assertEqual(len(adapter.close_calls), 1)
            self.assertEqual(adapter.close_calls[0]["amount"], Decimal("2"))
            # Remaining 3.0 manual position MUST stay untouched on exchange
            self.assertEqual(adapter.positions[0]["contracts"], 3.0)
            # Position-wide cancel_position_tpsl MUST NOT be called while manual 3.0 remains!
            self.assertEqual(adapter.cancel_tpsl_calls, [])
            # Only Strategy A's own protection IDs were cancelled by ID
            self.assertEqual(adapter.cancel_prot_by_id_calls, [("BTC-USDT-SWAP", ["sl-a1", "tp-a1"])])

            # Next round: Strategy A tries to close again -> MUST BE BLOCKED (3.0 is manual)!
            log2 = StrategyLog(strategy_id=self.s1_id, symbol="BTC-USDT-SWAP")
            res2 = execute_close_with_adapter(
                db, context=self._ctx(self.s1_id, execution_id="exec-2"), adapter=adapter, strategy=strat,
                symbol="BTC-USDT-SWAP", side="long", live_positions=list(adapter.positions),
                log=log2, signal_candle_ts=1700002000,
            )
            self.assertEqual(res2.status, ExecutionStatus.RISK_REJECTED)
            self.assertEqual(log2.risk_result, "ATTRIBUTION_UNPROVEN")
            self.assertEqual(len(adapter.close_calls), 1)
            self.assertEqual(adapter.positions[0]["contracts"], 3.0)
            self.assertGreaterEqual(db.query(RiskEvent).filter(RiskEvent.event_type == "close_attribution_blocked").count(), 1)
        finally:
            db.close()

    def test_02_two_strategies_same_symbol_close_independently_and_ambiguous_reduction_blocks(self):
        db = self.Session()
        try:
            self._seed_open_intent(db, strategy_id=self.s1_id, qty="2")
            self._seed_open_intent(db, strategy_id=self.s2_id, qty="3")
            ctx1 = self._ctx(self.s1_id, execution_id="e1")
            ctx2 = self._ctx(self.s2_id, execution_id="e2")

            # Case A: live=5.0 covers both (2+3) -> StratA closes 2, StratB closes 3, then flat cancels TP/SL
            adapter = _MockCloseExchangeAdapter(
                ctx1, self._creds(),
                positions=[{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 5.0}],
            )
            s1 = db.query(Strategy).filter(Strategy.id == self.s1_id).one()
            s2 = db.query(Strategy).filter(Strategy.id == self.s2_id).one()

            res1 = execute_close_with_adapter(
                db, context=ctx1, adapter=adapter, strategy=s1,
                symbol="BTC-USDT-SWAP", side="long", live_positions=list(adapter.positions),
                log=StrategyLog(strategy_id=s1.id, symbol="BTC-USDT-SWAP"), signal_candle_ts=100,
            )
            self.assertEqual(res1.status, ExecutionStatus.SUCCESS)
            self.assertEqual(adapter.close_calls[-1]["amount"], Decimal("2"))
            self.assertEqual(adapter.positions[0]["contracts"], 3.0)
            self.assertEqual(adapter.cancel_tpsl_calls, [])

            res2 = execute_close_with_adapter(
                db, context=ctx2, adapter=adapter, strategy=s2,
                symbol="BTC-USDT-SWAP", side="long", live_positions=list(adapter.positions),
                log=StrategyLog(strategy_id=s2.id, symbol="BTC-USDT-SWAP"), signal_candle_ts=100,
            )
            self.assertEqual(res2.status, ExecutionStatus.SUCCESS)
            self.assertEqual(adapter.close_calls[-1]["amount"], Decimal("3"))
            self.assertEqual(adapter.positions, [])
            self.assertEqual(adapter.cancel_tpsl_calls, [("BTC-USDT-SWAP", "long")])

            # Case B: Ambiguous external reduction (both open again: 2 + 3 = 5, but exchange only has 1.0)
            self._seed_open_intent(db, strategy_id=self.s1_id, qty="2")
            self._seed_open_intent(db, strategy_id=self.s2_id, qty="3")
            adapter_amb = _MockCloseExchangeAdapter(
                ctx1, self._creds(),
                positions=[{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 1.0}],
            )
            res_amb = execute_close_with_adapter(
                db, context=ctx1, adapter=adapter_amb, strategy=s1,
                symbol="BTC-USDT-SWAP", side="long", live_positions=list(adapter_amb.positions),
                log=StrategyLog(strategy_id=s1.id, symbol="BTC-USDT-SWAP"), signal_candle_ts=200,
            )
            self.assertEqual(res_amb.status, ExecutionStatus.RISK_REJECTED)
            self.assertEqual(len(adapter_amb.close_calls), 0)
            self.assertEqual(
                db.query(RiskEvent).filter(RiskEvent.event_type == "close_attribution_blocked", RiskEvent.severity == "critical").count(),
                1,
            )
        finally:
            db.close()

    def test_03_pure_manual_position_and_closed_old_position_never_misattributed(self):
        db = self.Session()
        try:
            # Strategy A opened 2.0 and already closed 2.0
            self._seed_open_intent(db, strategy_id=self.s1_id, qty="2")
            db.add(ExecutionIntent(
                intent_id="close-old-1", idempotency_key="idem-close-old-1", client_order_id="jxCold1",
                exchange="okx", environment="demo", account_id="acct-demo-1", strategy_id=self.s1_id,
                symbol="BTC-USDT-SWAP", action="close_long", side="long",
                order_state="FILLED", protection_state="NONE", requested_quantity="2", filled_quantity="2",
            ))
            db.commit()

            # Now user manually opens 2.0 long on exchange
            live = [{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 2.0}]
            # sync_positions resolver MUST NOT misattribute manual position to StratA
            resolved_sid = resolve_synced_position_strategy_id(
                db, exchange="okx", environment="demo", account_id="acct-demo-1",
                symbol="BTC-USDT-SWAP", side="long", live_size=Decimal("2"),
            )
            self.assertIsNone(resolved_sid)

            # Decision view sees empty positions for StratA
            self.assertEqual(
                build_strategy_scoped_positions(
                    db, exchange="okx", environment="demo", account_id="acct-demo-1",
                    strategy_id=self.s1_id, live_positions=live, symbol="BTC-USDT-SWAP",
                ),
                [],
            )

            # Reverse open (opening short when manual long exists) MUST also be blocked!
            ctx = self._ctx(self.s1_id)
            adapter = _MockCloseExchangeAdapter(ctx, self._creds(), positions=live)
            s1 = db.query(Strategy).filter(Strategy.id == self.s1_id).one()
            res_rev = execute_open_with_adapter(
                db, context=ctx, adapter=adapter, strategy=s1,
                symbol="BTC-USDT-SWAP", side="short", current_price=100.0, equity=10000.0,
                live_positions=live, log=StrategyLog(strategy_id=s1.id, symbol="BTC-USDT-SWAP"),
                ai_tp_price=90.0, ai_sl_price=105.0, confidence=90, signal_candle_ts=300,
            )
            self.assertEqual(res_rev.status, ExecutionStatus.RISK_REJECTED)
            self.assertEqual(len(adapter.close_calls), 0)
        finally:
            db.close()

    # ──────────────── 2. Partial fills & Duplicate receipts ────────────────

    def test_04_partial_fill_and_duplicate_receipts_deduplicate_without_cancelling_tpsl(self):
        db = self.Session()
        try:
            self._seed_open_intent(db, strategy_id=self.s1_id, qty="2")
            ctx = self._ctx(self.s1_id)
            s1 = db.query(Strategy).filter(Strategy.id == self.s1_id).one()

            # Exchange returns partial fill 0.8 with duplicate trade ID in the same receipt!
            partial_receipt = {
                "id": "ex-part-1",
                "status": "open",
                "filled": 0.8,
                "amount": 2.0,
                "average": 102.0,
                "fee": {"cost": 0.01},
                "trades": [
                    {"id": "t-dup-1", "amount": 0.8, "price": 102.0, "fee": {"cost": 0.01}},
                    {"id": "t-dup-1", "amount": 0.8, "price": 102.0, "fee": {"cost": 0.01}},
                ],
            }

            def _partial_close(ad, sym, side, amt, cid):
                ad._reduce_position(sym, side, Decimal("0.8"))
                resp = dict(partial_receipt, clientOrderId=cid)
                ad.orders_by_cid[cid] = resp
                ad.orders_by_oid["ex-part-1"] = resp
                return resp

            adapter = _MockCloseExchangeAdapter(
                ctx, self._creds(),
                positions=[{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 2.0}],
                close_handler=_partial_close,
            )
            log1 = StrategyLog(strategy_id=s1.id, symbol="BTC-USDT-SWAP")
            res1 = execute_close_with_adapter(
                db, context=ctx, adapter=adapter, strategy=s1,
                symbol="BTC-USDT-SWAP", side="long", live_positions=list(adapter.positions),
                log=log1, signal_candle_ts=400,
            )
            self.assertEqual(res1.status, ExecutionStatus.PARTIAL_SUCCESS)
            self.assertEqual(log1.order_lifecycle, OrderState.PARTIALLY_FILLED.value)
            self.assertAlmostEqual(log1.filled_quantity, 0.8)
            self.assertEqual(adapter.cancel_tpsl_calls, [], "MUST NOT cancel TP/SL on partial fill!")

            # IntentFill deduplicated to 1 row = 0.8 (never 1.6!)
            fills = db.query(IntentFill).all()
            self.assertEqual(len(fills), 1)
            self.assertEqual(Decimal(fills[0].quantity), Decimal("0.8"))
            trades = db.query(Trade).filter(Trade.action == "close").all()
            self.assertEqual(len(trades), 1)
            self.assertEqual(trades[0].status, "partially_filled")
            self.assertAlmostEqual(trades[0].quantity, 0.8)

            # Replay same partial receipt on next round -> STILL 0.8, NO new close_position call, NO duplicate Trade!
            res2 = execute_close_with_adapter(
                db, context=self._ctx(self.s1_id, execution_id="exec-next"), adapter=adapter, strategy=s1,
                symbol="BTC-USDT-SWAP", side="long", live_positions=list(adapter.positions),
                log=StrategyLog(strategy_id=s1.id, symbol="BTC-USDT-SWAP"), signal_candle_ts=500,
            )
            self.assertEqual(res2.status, ExecutionStatus.PARTIAL_SUCCESS)
            self.assertEqual(len(adapter.close_calls), 1, "MUST reconcile in-flight partial close, not resend!")
            self.assertEqual(db.query(IntentFill).count(), 1)
            self.assertEqual(db.query(Trade).filter(Trade.action == "close").count(), 1)

            # Now remaining 1.2 fills with fill_id t-dup-2 (while t-dup-1 is still in trades list)
            adapter._reduce_position("BTC-USDT-SWAP", "long", Decimal("1.2"))
            full_receipt = {
                "id": "ex-part-1",
                "status": "closed",
                "filled": 2.0,
                "amount": 2.0,
                "average": 103.0,
                "fee": {"cost": 0.025},
                "trades": [
                    {"id": "t-dup-1", "amount": 0.8, "price": 102.0, "fee": {"cost": 0.01}},
                    {"id": "t-dup-2", "amount": 1.2, "price": 103.6667, "fee": {"cost": 0.015}},
                ],
            }
            adapter.orders_by_oid["ex-part-1"] = full_receipt
            adapter.orders_by_cid[res1.client_order_id] = full_receipt

            res3 = execute_close_with_adapter(
                db, context=self._ctx(self.s1_id, execution_id="exec-3"), adapter=adapter, strategy=s1,
                symbol="BTC-USDT-SWAP", side="long", live_positions=list(adapter.positions),
                log=StrategyLog(strategy_id=s1.id, symbol="BTC-USDT-SWAP"), signal_candle_ts=600,
            )
            self.assertEqual(res3.status, ExecutionStatus.SUCCESS)
            self.assertEqual(len(adapter.close_calls), 1)
            self.assertEqual(db.query(IntentFill).count(), 2)
            # Single Trade row updated in-place to filled 2.0!
            trades = db.query(Trade).filter(Trade.action == "close").all()
            self.assertEqual(len(trades), 1)
            self.assertEqual(trades[0].status, "filled")
            self.assertAlmostEqual(trades[0].quantity, 2.0)
            self.assertEqual(adapter.cancel_tpsl_calls, [("BTC-USDT-SWAP", "long")])
        finally:
            db.close()

    # ──────────────── 3. Disconnect after submit + Restart reconciliation ────────────────

    def test_05_post_submit_disconnect_and_restart_reconciles_without_resending(self):
        db = self.Session()
        try:
            self._seed_open_intent(db, strategy_id=self.s1_id, qty="2")
            ctx1 = self._ctx(self.s1_id, execution_id="round-1")
            s1 = db.query(Strategy).filter(Strategy.id == self.s1_id).one()

            # Exchange actually accepts & fills the close order, but network disconnects before response arrives!
            def _disconnect_after_fill(ad, sym, side, amt, cid):
                ad._reduce_position(sym, side, amt)
                resp = {
                    "id": "ex-ghost-1",
                    "clientOrderId": cid,
                    "status": "closed",
                    "filled": float(amt),
                    "amount": float(amt),
                    "average": 104.0,
                    "fee": {"cost": 0.02},
                    "trades": [{"id": "fill-ghost-1", "amount": float(amt), "price": 104.0, "fee": {"cost": 0.02}}],
                }
                ad.orders_by_cid[cid] = resp
                ad.orders_by_oid["ex-ghost-1"] = resp
                raise OrderUnknownError("connection reset after submit")

            adapter = _MockCloseExchangeAdapter(
                ctx1, self._creds(),
                positions=[{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 2.0}],
                close_handler=_disconnect_after_fill,
            )

            log1 = StrategyLog(strategy_id=s1.id, symbol="BTC-USDT-SWAP")
            res1 = execute_close_with_adapter(
                db, context=ctx1, adapter=adapter, strategy=s1,
                symbol="BTC-USDT-SWAP", side="long", live_positions=list(adapter.positions),
                log=log1, signal_candle_ts=700,
            )
            self.assertEqual(res1.status, ExecutionStatus.UNKNOWN)
            self.assertEqual(log1.order_lifecycle, OrderState.UNKNOWN.value)
            self.assertEqual(log1.filled_quantity, 0.0)
            self.assertFalse(log1.order_placed)
            self.assertEqual(adapter.cancel_tpsl_calls, [], "MUST NOT cancel TP/SL when outcome is UNKNOWN!")
            self.assertEqual(db.query(Trade).filter(Trade.action == "close").count(), 0, "MUST NOT fabricate Trade on UNKNOWN!")

            # Simulate restart: fresh OrderService instance reconciles unfinished intents via client_order_id!
            restarted_svc = OrderService()
            reports = restarted_svc.recover_unfinished_intents(db, lambda ex, env, acct: adapter)
            self.assertEqual(len(reports), 1)
            self.assertEqual(reports[0]["order_state"], OrderState.FILLED.value)
            self.assertEqual(Decimal(reports[0]["filled_quantity"]), Decimal("2"))
            # Confirmed flat during recovery -> TP/SL cleaned up, NO duplicate close_position sent!
            self.assertEqual(len(adapter.close_calls), 1)
            self.assertEqual(adapter.cancel_tpsl_calls, [("BTC-USDT-SWAP", "long")])
            trades = db.query(Trade).filter(Trade.action == "close").all()
            self.assertEqual(len(trades), 1)
            self.assertEqual(trades[0].status, "filled")
            self.assertAlmostEqual(trades[0].quantity, 2.0)
        finally:
            db.close()

    def test_06_unknown_receipt_missing_filled_or_post_verify_error_never_fakes_success(self):
        db = self.Session()
        try:
            self._seed_open_intent(db, strategy_id=self.s1_id, qty="1")
            ctx = self._ctx(self.s1_id)
            s1 = db.query(Strategy).filter(Strategy.id == self.s1_id).one()

            # Case A: Exchange returns status="closed" but filled=None (unconfirmed!)
            def _missing_filled(ad, sym, side, amt, cid):
                resp = {"id": "ex-nf-1", "clientOrderId": cid, "status": "closed", "filled": None, "amount": float(amt)}
                ad.orders_by_cid[cid] = resp
                ad.orders_by_oid["ex-nf-1"] = resp
                return resp

            adapter_nf = _MockCloseExchangeAdapter(
                ctx, self._creds(),
                positions=[{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 1.0}],
                close_handler=_missing_filled,
            )
            log_nf = StrategyLog(strategy_id=s1.id, symbol="BTC-USDT-SWAP")
            res_nf = execute_close_with_adapter(
                db, context=ctx, adapter=adapter_nf, strategy=s1,
                symbol="BTC-USDT-SWAP", side="long", live_positions=list(adapter_nf.positions),
                log=log_nf, signal_candle_ts=800,
            )
            self.assertEqual(res_nf.status, ExecutionStatus.UNKNOWN)
            self.assertEqual(log_nf.filled_quantity, 0.0)
            self.assertEqual(adapter_nf.cancel_tpsl_calls, [])

            # Next round while still UNKNOWN -> MUST reconcile, NEVER blindly send a second close!
            res_nf2 = execute_close_with_adapter(
                db, context=self._ctx(self.s1_id, execution_id="exec-next-unk"), adapter=adapter_nf, strategy=s1,
                symbol="BTC-USDT-SWAP", side="long", live_positions=list(adapter_nf.positions),
                log=StrategyLog(strategy_id=s1.id, symbol="BTC-USDT-SWAP"), signal_candle_ts=900,
            )
            self.assertEqual(res_nf2.status, ExecutionStatus.UNKNOWN)
            self.assertEqual(len(adapter_nf.close_calls), 1)

            # Case B: Post-close fetch_positions fails -> MUST NOT report SUCCESS or cancel TP/SL!
            self._seed_open_intent(db, strategy_id=self.s2_id, symbol="ETH-USDT-SWAP", qty="1")
            s2 = db.query(Strategy).filter(Strategy.id == self.s2_id).one()
            ctx2 = self._ctx(self.s2_id, execution_id="exec-pv")
            adapter_pv = _MockCloseExchangeAdapter(
                ctx2, self._creds(),
                positions=[{"symbol": "ETH-USDT-SWAP", "side": "long", "contracts": 1.0}],
                post_fetch_positions_error=ExchangeConnectionError("post-close positions timeout"),
            )
            res_pv = execute_close_with_adapter(
                db, context=ctx2, adapter=adapter_pv, strategy=s2,
                symbol="ETH-USDT-SWAP", side="long", live_positions=list(adapter_pv.positions),
                log=StrategyLog(strategy_id=s2.id, symbol="ETH-USDT-SWAP"), signal_candle_ts=950,
            )
            self.assertEqual(res_pv.status, ExecutionStatus.UNKNOWN)
            self.assertEqual(adapter_pv.cancel_tpsl_calls, [])
        finally:
            db.close()

    # ──────────────── 4. Multi-symbol & Same-symbol Concurrency ────────────────

    def test_07_multi_symbol_concurrent_closes_have_distinct_cids_and_same_symbol_serializes(self):
        db = self.Session()
        try:
            self._seed_open_intent(db, strategy_id=self.s1_id, symbol="BTC-USDT-SWAP", qty="1")
            self._seed_open_intent(db, strategy_id=self.s1_id, symbol="ETH-USDT-SWAP", qty="2")
            self._seed_open_intent(db, strategy_id=self.s1_id, symbol="SOL-USDT-SWAP", qty="3")
        finally:
            db.close()

        ctx_shared = self._ctx(self.s1_id, execution_id="same-round-exec")
        adapter = _MockCloseExchangeAdapter(
            ctx_shared, self._creds(),
            positions=[
                {"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 1.0},
                {"symbol": "ETH-USDT-SWAP", "side": "long", "contracts": 2.0},
                {"symbol": "SOL-USDT-SWAP", "side": "long", "contracts": 3.0},
            ],
        )

        # (a) Multi-symbol concurrent close in the SAME round -> distinct client_order_ids!
        results: dict[str, object] = {}
        errors: list[Exception] = []

        def _worker(sym: str):
            s = self.Session()
            try:
                strat = s.query(Strategy).filter(Strategy.id == self.s1_id).one()
                log = StrategyLog(strategy_id=strat.id, symbol=sym)
                results[sym] = execute_close_with_adapter(
                    s, context=ctx_shared, adapter=adapter, strategy=strat,
                    symbol=sym, side="long", live_positions=adapter.fetch_positions(),
                    log=log, signal_candle_ts=1000,
                )
            except Exception as exc:
                errors.append(exc)
            finally:
                s.close()

        threads = [threading.Thread(target=_worker, args=(sym,)) for sym in ("BTC-USDT-SWAP", "ETH-USDT-SWAP")]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        self.assertEqual(errors, [])
        self.assertEqual(results["BTC-USDT-SWAP"].status, ExecutionStatus.SUCCESS)
        self.assertEqual(results["ETH-USDT-SWAP"].status, ExecutionStatus.SUCCESS)
        self.assertNotEqual(results["BTC-USDT-SWAP"].client_order_id, results["ETH-USDT-SWAP"].client_order_id)

        # (b) Same-symbol concurrent close -> serialized, ONLY ONE close_position sent!
        sol_results: list[object] = []

        def _sol_worker():
            s = self.Session()
            try:
                strat = s.query(Strategy).filter(Strategy.id == self.s1_id).one()
                log = StrategyLog(strategy_id=strat.id, symbol="SOL-USDT-SWAP")
                sol_results.append(execute_close_with_adapter(
                    s, context=ctx_shared, adapter=adapter, strategy=strat,
                    symbol="SOL-USDT-SWAP", side="long", live_positions=[{"symbol": "SOL-USDT-SWAP", "side": "long", "contracts": 3.0}],
                    log=log, signal_candle_ts=1000,
                ))
            finally:
                s.close()

        t1 = threading.Thread(target=_sol_worker)
        t2 = threading.Thread(target=_sol_worker)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        sol_calls = [c for c in adapter.close_calls if c["symbol"] == "SOL-USDT-SWAP"]
        self.assertEqual(len(sol_calls), 1, "Concurrent close on same symbol MUST NOT duplicate exchange order!")
        self.assertEqual(len(sol_results), 2)

    # ──────────────── 5. Rejected close order ────────────────

    def test_08_rejected_close_persists_rejected_without_fake_trade_or_tpsl_cancel(self):
        db = self.Session()
        try:
            self._seed_open_intent(db, strategy_id=self.s1_id, qty="2")
            ctx = self._ctx(self.s1_id)
            s1 = db.query(Strategy).filter(Strategy.id == self.s1_id).one()

            def _reject(ad, sym, side, amt, cid):
                raise OrderSubmissionError("insufficient reduce-only size")

            adapter = _MockCloseExchangeAdapter(
                ctx, self._creds(),
                positions=[{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 2.0}],
                close_handler=_reject,
            )
            log = StrategyLog(strategy_id=s1.id, symbol="BTC-USDT-SWAP")
            res = execute_close_with_adapter(
                db, context=ctx, adapter=adapter, strategy=s1,
                symbol="BTC-USDT-SWAP", side="long", live_positions=list(adapter.positions),
                log=log, signal_candle_ts=1100,
            )
            self.assertEqual(res.status, ExecutionStatus.ORDER_FAILED)
            self.assertEqual(log.order_lifecycle, OrderState.REJECTED.value)
            self.assertEqual(log.filled_quantity, 0.0)
            self.assertFalse(log.order_placed)
            self.assertEqual(adapter.cancel_tpsl_calls, [])
            self.assertEqual(db.query(Trade).filter(Trade.action == "close").count(), 0)
            intent = db.query(ExecutionIntent).filter(ExecutionIntent.action == "close_long").one()
            self.assertEqual(intent.order_state, OrderState.REJECTED.value)
            self.assertEqual(intent.filled_quantity, "0")
        finally:
            db.close()

    # ──────────────── 6. Demo/Live isolation & Emergency disposal ────────────────

    def test_09_demo_live_isolation_and_emergency_close_preserved(self):
        db = self.Session()
        try:
            # Open in DEMO only
            self._seed_open_intent(db, strategy_id=self.s1_id, qty="2", env="demo", account_id="acct-demo-1")

            # Live strategy trying to close live position -> MUST BE BLOCKED (demo open never authorizes live close!)
            live_ctx = self._ctx(self.s1_id, env="live", account_id="acct-live-1", execution_id="exec-live")
            live_adapter = _MockCloseExchangeAdapter(
                live_ctx, self._creds(env="live", account_id="acct-live-1"),
                positions=[{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 2.0}],
            )
            s1 = db.query(Strategy).filter(Strategy.id == self.s1_id).one()
            res_live = execute_close_with_adapter(
                db, context=live_ctx, adapter=live_adapter, strategy=s1,
                symbol="BTC-USDT-SWAP", side="long", live_positions=list(live_adapter.positions),
                log=StrategyLog(strategy_id=s1.id, symbol="BTC-USDT-SWAP"), signal_candle_ts=1200,
            )
            self.assertEqual(res_live.status, ExecutionStatus.RISK_REJECTED)
            self.assertEqual(len(live_adapter.close_calls), 0)

            # Emergency disposal STILL works on unattributed/manual positions!
            with patch("app.risk.emergency_service.get_adapter", return_value=live_adapter), \
                 patch("app.risk.emergency_service.build_execution_context", return_value=(live_ctx, self._creds(env="live", account_id="acct-live-1"))):
                em_res = EmergencyService().close_all_positions(
                    db,
                    scope=EmergencyScope(exchanges=("okx",), environment="live", all_configured_accounts=False),
                    reason="紧急人工处置",
                    idempotency_key="em-close-manual-1",
                )
            self.assertEqual(em_res["status"], "CONFIRMED_FLAT")
            self.assertEqual(len(live_adapter.close_calls), 1)
            self.assertEqual(live_adapter.positions, [])
        finally:
            db.close()

    # ──────────────── 7. Legacy DB migration & LEGACY safety ────────────────

    def test_10_legacy_db_migration_idempotent_and_legacy_positions_never_auto_closed(self):
        legacy_db_path = Path(self._tmp.name) / "legacy_v213.db"
        conn = sqlite3.connect(legacy_db_path)
        conn.executescript(
            """
            CREATE TABLE execution_intents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                intent_id VARCHAR(64) UNIQUE NOT NULL,
                idempotency_key VARCHAR(128) NOT NULL,
                client_order_id VARCHAR(64) NOT NULL,
                exchange VARCHAR(20) NOT NULL,
                environment VARCHAR(10) NOT NULL,
                account_id VARCHAR(80) NOT NULL,
                strategy_id INTEGER,
                execution_id VARCHAR(64) DEFAULT '',
                symbol VARCHAR(50) NOT NULL,
                action VARCHAR(20) NOT NULL,
                side VARCHAR(10) NOT NULL,
                signal_candle_ts INTEGER,
                order_state VARCHAR(30) NOT NULL DEFAULT 'CREATED',
                protection_state VARCHAR(30) NOT NULL DEFAULT 'NONE',
                requested_quantity VARCHAR(80) DEFAULT '0',
                filled_quantity VARCHAR(80) DEFAULT '0',
                protected_quantity VARCHAR(80) DEFAULT '0',
                tp_protected_quantity VARCHAR(80) DEFAULT '0',
                sl_protected_quantity VARCHAR(80) DEFAULT '0',
                planned_price VARCHAR(80) DEFAULT '0',
                average_fill_price VARCHAR(80) DEFAULT '',
                tp_price VARCHAR(80) DEFAULT '',
                sl_price VARCHAR(80) DEFAULT '',
                exchange_order_id VARCHAR(100) DEFAULT '',
                tp_order_id VARCHAR(100) DEFAULT '',
                sl_order_id VARCHAR(100) DEFAULT '',
                fee_usdt VARCHAR(80) DEFAULT '0',
                error_message TEXT DEFAULT '',
                created_at DATETIME,
                updated_at DATETIME
            );
            INSERT INTO execution_intents (
                intent_id, idempotency_key, client_order_id, exchange, environment, account_id,
                strategy_id, symbol, action, side, order_state, requested_quantity, filled_quantity
            ) VALUES (
                'legacy-open-1', 'idem-legacy-1', 'jxOleg1', 'okx', 'demo', 'LEGACY',
                1, 'BTC-USDT-SWAP', 'open_long', 'long', 'FILLED', '2', '2'
            );
            """
        )
        conn.commit()
        conn.close()

        r1 = run_sqlite_migrations(legacy_db_path)
        r2 = run_sqlite_migrations(legacy_db_path)
        self.assertEqual(r1["version"], SCHEMA_VERSION)
        self.assertIn("execution_intents.position_batch_id", r1["added_columns"])
        self.assertEqual(r2["added_columns"], [])

        conn = sqlite3.connect(legacy_db_path)
        try:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            self.assertIn("intent_fills", tables)
            old_row = conn.execute(
                "SELECT intent_id, account_id, position_batch_id FROM execution_intents WHERE intent_id='legacy-open-1'"
            ).fetchone()
            self.assertEqual(old_row, ("legacy-open-1", "LEGACY", ""))
        finally:
            conn.close()

        # LEGACY scope NEVER authorizes strategy auto-close!
        db = self.Session()
        try:
            attr = compute_strategy_position_attribution(
                db, exchange="okx", environment="demo", account_id="LEGACY",
                strategy_id=self.s1_id, symbol="BTC-USDT-SWAP", side="long",
                live_positions=[{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 2.0}],
            )
            self.assertEqual(attr.status, "invalid_scope")
            self.assertEqual(attr.closeable_qty, Decimal("0"))
        finally:
            db.close()

    # ──────────────── 8. Codex Review Counterexamples ────────────────

    def test_11_external_close_and_manual_reopen_blocks_strategy_auto_close(self):
        """Strategy opens 2; external ExecutionFill sells 2 then buys 2 (no local close intent).
        Live position is 2 long -> strategy batch is settled, manual reopen MUST NOT be auto-closed!
        Also verifies ambiguous external partial close on mixed strategy + manual fails closed.
        """
        db = self.Session()
        try:
            t0 = utc_now_naive() - timedelta(minutes=10)
            it = self._seed_open_intent(db, strategy_id=self.s1_id, qty="2")
            it.created_at = t0
            db.add(ExecutionFill(
                exchange="okx", environment="demo", account_key="acct-demo-1",
                symbol="BTC-USDT-SWAP", order_id="ext-close-ord-1", fill_id="ext-fill-sell-1",
                side="sell", position_side="long", subtype="5",
                price="105", contracts="2", filled_at=t0 + timedelta(minutes=2),
            ))
            db.add(ExecutionFill(
                exchange="okx", environment="demo", account_key="acct-demo-1",
                symbol="BTC-USDT-SWAP", order_id="ext-reopen-ord-1", fill_id="ext-fill-buy-1",
                side="buy", position_side="long", subtype="3",
                price="106", contracts="2", filled_at=t0 + timedelta(minutes=5),
            ))
            db.commit()

            ctx = self._ctx(self.s1_id, execution_id="exec-reopen")
            adapter = _MockCloseExchangeAdapter(
                ctx, self._creds(),
                positions=[{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 2.0}],
            )
            s1 = db.query(Strategy).filter(Strategy.id == self.s1_id).one()
            log = StrategyLog(strategy_id=s1.id, symbol="BTC-USDT-SWAP")
            res = execute_close_with_adapter(
                db, context=ctx, adapter=adapter, strategy=s1,
                symbol="BTC-USDT-SWAP", side="long", live_positions=list(adapter.positions),
                log=log, signal_candle_ts=2000,
            )
            self.assertEqual(res.status, ExecutionStatus.RISK_REJECTED)
            self.assertEqual(log.risk_result, "ATTRIBUTION_UNPROVEN")
            self.assertEqual(len(adapter.close_calls), 0, "MUST NOT auto-close manually reopened position!")
            self.assertEqual(adapter.positions[0]["contracts"], 2.0)

            # Ambiguous external partial close on mixed strategy (ETH 2) + manual (ETH 2) -> external sell 1
            it_eth = self._seed_open_intent(db, strategy_id=self.s1_id, symbol="ETH-USDT-SWAP", qty="2")
            it_eth.created_at = t0
            db.add(ExecutionFill(
                exchange="okx", environment="demo", account_key="acct-demo-1",
                symbol="ETH-USDT-SWAP", order_id="ext-eth-buy", fill_id="ext-eth-f1",
                side="buy", position_side="long", subtype="3",
                price="2000", contracts="2", filled_at=t0 + timedelta(minutes=1),
            ))
            db.add(ExecutionFill(
                exchange="okx", environment="demo", account_key="acct-demo-1",
                symbol="ETH-USDT-SWAP", order_id="ext-eth-sell", fill_id="ext-eth-f2",
                side="sell", position_side="long", subtype="5",
                price="2010", contracts="1", filled_at=t0 + timedelta(minutes=2),
            ))
            db.commit()
            attr_eth = compute_strategy_position_attribution(
                db, exchange="okx", environment="demo", account_id="acct-demo-1",
                strategy_id=self.s1_id, symbol="ETH-USDT-SWAP", side="long",
                live_positions=[{"symbol": "ETH-USDT-SWAP", "side": "long", "contracts": 3.0}],
            )
            self.assertEqual(attr_eth.status, "ambiguous")
            self.assertEqual(attr_eth.closeable_qty, Decimal("0"))
        finally:
            db.close()

    def test_12_out_of_order_cumulative_receipt_never_overwrites_average_price(self):
        """Without `trades`, receipt 1 reports cumulative 1.2 @ 110; stale receipt 2 reports 0.4 @ 90.
        Quantity stays 1.2 AND average price MUST stay 110 (never corrupted to 90!).
        """
        db = self.Session()
        try:
            self._seed_open_intent(db, strategy_id=self.s1_id, qty="2")
            ctx = self._ctx(self.s1_id, execution_id="exec-ooo-1")
            s1 = db.query(Strategy).filter(Strategy.id == self.s1_id).one()

            def _partial_12(ad, sym, side, amt, cid):
                ad._reduce_position(sym, side, Decimal("1.2"))
                resp = {
                    "id": "ex-ooo-1",
                    "clientOrderId": cid,
                    "status": "open",
                    "filled": 1.2,
                    "amount": 2.0,
                    "average": 110.0,
                    "fee": {"cost": 0.02},
                }
                ad.orders_by_cid[cid] = resp
                ad.orders_by_oid["ex-ooo-1"] = resp
                return resp

            adapter = _MockCloseExchangeAdapter(
                ctx, self._creds(),
                positions=[{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 2.0}],
                close_handler=_partial_12,
            )
            res1 = execute_close_with_adapter(
                db, context=ctx, adapter=adapter, strategy=s1,
                symbol="BTC-USDT-SWAP", side="long", live_positions=list(adapter.positions),
                log=StrategyLog(strategy_id=s1.id, symbol="BTC-USDT-SWAP"), signal_candle_ts=2100,
            )
            self.assertEqual(res1.status, ExecutionStatus.PARTIAL_SUCCESS)

            # Now exchange returns an older/stale snapshot: filled=0.4, average=90.0 (no trades)
            stale_resp = {
                "id": "ex-ooo-1",
                "clientOrderId": res1.client_order_id,
                "status": "open",
                "filled": 0.4,
                "amount": 2.0,
                "average": 90.0,
                "fee": {"cost": 0.005},
            }
            adapter.orders_by_oid["ex-ooo-1"] = stale_resp
            adapter.orders_by_cid[res1.client_order_id] = stale_resp

            res2 = execute_close_with_adapter(
                db, context=self._ctx(self.s1_id, execution_id="exec-ooo-2"), adapter=adapter, strategy=s1,
                symbol="BTC-USDT-SWAP", side="long", live_positions=list(adapter.positions),
                log=StrategyLog(strategy_id=s1.id, symbol="BTC-USDT-SWAP"), signal_candle_ts=2200,
            )
            self.assertEqual(res2.status, ExecutionStatus.PARTIAL_SUCCESS)
            self.assertEqual(len(adapter.close_calls), 1)

            intent = db.query(ExecutionIntent).filter(ExecutionIntent.action == "close_long").one()
            self.assertEqual(Decimal(intent.filled_quantity), Decimal("1.2"))
            self.assertEqual(Decimal(intent.average_fill_price), Decimal("110.0"))

            trade = db.query(Trade).filter(Trade.action == "close").one()
            self.assertAlmostEqual(trade.quantity, 1.2)
            self.assertAlmostEqual(trade.price, 110.0)
        finally:
            db.close()

    def test_13_cross_signal_concurrent_closes_atomically_reserve_and_protect_manual_share(self):
        """Strategy 2 + Manual 2 = 4 live; two threads with signal_candle_ts 1 and 2 race on execute_close_with_adapter.
        Attribution + live refresh inside close_lock MUST guarantee only 2 is closed and manual 2 stays intact!
        """
        db = self.Session()
        try:
            self._seed_open_intent(db, strategy_id=self.s1_id, qty="2")
        finally:
            db.close()

        adapter = _MockCloseExchangeAdapter(
            self._ctx(self.s1_id), self._creds(),
            positions=[{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 4.0}],
        )
        barrier = threading.Barrier(2)
        outcomes: list[ExecutionStatus] = []
        errors: list[Exception] = []
        out_lock = threading.Lock()

        def _worker(sig_ts: int):
            s = self.Session()
            try:
                strat = s.query(Strategy).filter(Strategy.id == self.s1_id).one()
                log = StrategyLog(strategy_id=strat.id, symbol="BTC-USDT-SWAP")
                ctx = self._ctx(self.s1_id, execution_id=f"exec-race-{sig_ts}")
                barrier.wait(timeout=5)
                res = execute_close_with_adapter(
                    s, context=ctx, adapter=adapter, strategy=strat,
                    symbol="BTC-USDT-SWAP", side="long",
                    live_positions=[{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 4.0}],
                    log=log, signal_candle_ts=sig_ts,
                )
                with out_lock:
                    outcomes.append(res.status)
            except Exception as exc:
                with out_lock:
                    errors.append(exc)
            finally:
                s.close()

        t1 = threading.Thread(target=_worker, args=(1,))
        t2 = threading.Thread(target=_worker, args=(2,))
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        self.assertEqual(errors, [])
        self.assertEqual(sorted(s.value for s in outcomes), ["RISK_REJECTED", "SUCCESS"])
        self.assertEqual(len(adapter.close_calls), 1, "MUST only submit ONE close order across racing signals!")
        self.assertEqual(adapter.close_calls[0]["amount"], Decimal("2"))
        self.assertEqual(adapter.positions, [{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 2.0}])

    def test_14_bybit_unified_account_fetch_order_passes_acknowledged_offline(self):
        """Offline reproduction of CCXT 4.4.26 Bybit UTA fetch_order(acknowledged=True) requirement."""
        from app.adapters.bybit import BybitAdapter

        ctx = ExecutionContext("bybit", "demo", "acct-bybit-1", self.s1_id, "exec-bybit", "v1", utc_now())
        creds = VenueCredentials("bybit", "demo", "k", "s", "", "", "acct-bybit-1", "v1")
        adapter = BybitAdapter(ctx, creds, public_only=False)

        fake_market = {
            "id": "BTCUSDT",
            "symbol": "BTC/USDT:USDT",
            "base": "BTC",
            "quote": "USDT",
            "settle": "USDT",
            "type": "swap",
            "swap": True,
            "linear": True,
            "inverse": False,
            "spot": False,
            "future": False,
            "option": False,
            "contract": True,
            "contractSize": 1,
            "precision": {"price": 0.1, "amount": 0.001},
            "limits": {"amount": {"min": 0.001}},
            "info": {},
        }
        client = adapter._client
        client.markets = {"BTC/USDT:USDT": fake_market}
        client.markets_by_id = {"BTCUSDT": [fake_market]}
        client.load_markets = lambda *a, **kw: client.markets
        client.is_unified_enabled = lambda: (False, True)

        captured_reqs: list[dict] = []

        def _fake_realtime(req):
            captured_reqs.append(dict(req))
            return {
                "retCode": "0",
                "retMsg": "OK",
                "result": {
                    "list": [{
                        "orderId": req.get("orderId") or "bybit-ord-99",
                        "orderLinkId": req.get("orderLinkId") or "jxCbybit123",
                        "symbol": "BTCUSDT",
                        "side": "Sell",
                        "orderType": "Market",
                        "orderStatus": "Filled",
                        "qty": "2",
                        "cumExecQty": "2",
                        "avgPrice": "105.5",
                        "cumExecFee": "0.02",
                        "createdTime": "1700000000000",
                        "updatedTime": "1700000001000",
                    }]
                },
            }

        client.privateGetV5OrderRealtime = _fake_realtime

        # Query by order_id AND by client_order_id (orderLinkId) must both succeed without ArgumentsRequired!
        ord1 = adapter.fetch_order("bybit-ord-99", "BTC-USDT-SWAP")
        self.assertEqual(ord1["id"], "bybit-ord-99")
        self.assertEqual(ord1["status"], "closed")
        self.assertAlmostEqual(float(ord1["filled"]), 2.0)

        ord2 = adapter.fetch_order("", "BTC-USDT-SWAP", client_order_id="jxCbybit123")
        self.assertEqual(ord2["clientOrderId"], "jxCbybit123")
        self.assertEqual(captured_reqs[1].get("orderLinkId"), "jxCbybit123")

    def test_15_run_strategy_for_symbol_without_context_blocks_legacy_close_fallback(self):
        """Missing context/adapter in _run_strategy_for_symbol MUST fail-closed instead of calling legacy _execute_close."""
        from app.engine import _run_strategy_for_symbol

        db = self.Session()
        try:
            s1 = db.query(Strategy).filter(Strategy.id == self.s1_id).one()
            candles = [[1700000000000 + i * 900_000, 100.0, 101.0, 99.0, 100.0, 1000.0] for i in range(30)]
            with patch("app.engine.fetch_ohlcv", return_value=candles), \
                 patch("app.engine.fetch_ticker", return_value={"last": 100.0}), \
                 patch("app.engine.call_ai", return_value={"action": "close_long", "confidence": 80, "reasoning": "exit"}), \
                 patch("app.engine._execute_close", side_effect=AssertionError("legacy _execute_close MUST NOT be called")):
                res = _run_strategy_for_symbol(
                    db, s1, "BTC-USDT-SWAP", 10000.0, 10000.0,
                    [{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 2.0}],
                    context=None, adapter=None,
                )
            self.assertEqual(res.status, ExecutionStatus.RISK_REJECTED)
        finally:
            db.close()

    # ──────────────── 9. Round-3 Blocker B1-B4 Regression Tests ────────────────

    def test_unsettled_open_with_linked_fill_syncs_before_exit(self):
        symbol = "BTC-USDT-SWAP"
        ctx = self._ctx(self.s1_id)
        with self.Session() as db:
            it = self._seed_open_intent(db, strategy_id=self.s1_id, order_state="UNKNOWN")
            it.created_at = utc_now_naive() - timedelta(minutes=10)
            db.add(ExecutionFill(
                exchange="okx", environment="demo", account_key=ctx.account_id, symbol=symbol,
                order_id=it.exchange_order_id, fill_id="linked", side="buy", position_side="long",
                subtype="3", price="100", contracts="2", filled_at=it.created_at,
            ))
            db.commit()
            adapter = _MockCloseExchangeAdapter(
                ctx, self._creds(), positions=[dict(symbol=symbol, side="long", contracts=2)],
                fetch_recent_fills_error=ExchangeConnectionError("offline"),
            )

            def close():
                return execute_close_with_adapter(
                    db, context=ctx, adapter=adapter, strategy=db.get(Strategy, self.s1_id),
                    symbol=symbol, side="long", live_positions=adapter.positions,
                    log=StrategyLog(strategy_id=self.s1_id, symbol=symbol), signal_candle_ts=4010,
                ).status

            self.assertEqual(close(), ExecutionStatus.DATA_ERROR)
            adapter.fetch_recent_fills_error = None
            adapter.recent_fills = [
                dict(instId=symbol, ordId=str(i), tradeId=str(i), side=side, posSide="long",
                     fillPx="100", fillSz="2", ts=str(int(utc_now().timestamp()*1000) - 5000 + i))
                for i, side in enumerate(("sell", "buy"))
            ]
            self.assertEqual(close(), ExecutionStatus.RISK_REJECTED)
            self.assertEqual(len(adapter.fetch_recent_fills_calls), 2)
            self.assertEqual(adapter.close_calls, [])
            self.assertEqual(db.query(ExecutionFill).count(), 3)

    def test_submitted_intent_fill_requires_coverage_and_allows_proven_exit(self):
        ctx = self._ctx(self.s1_id)
        with self.Session() as db:
            it = self._seed_open_intent(db, strategy_id=self.s1_id, order_state="SUBMITTED")
            db.add(IntentFill(
                intent_id=it.intent_id, exchange="okx", environment="demo", account_id=ctx.account_id,
                strategy_id=self.s1_id, symbol=it.symbol, side="long", action="open_long",
                exchange_order_id=it.exchange_order_id, fill_id="linked", quantity="1", price="100",
            ))
            db.commit()
            adapter = _MockCloseExchangeAdapter(
                ctx, self._creds(), positions=[dict(symbol=it.symbol, side="long", contracts=1)],
                fetch_recent_fills_error=ExchangeUnsupportedCapabilityError("unsupported"),
            )
            for expected in (ExecutionStatus.RISK_REJECTED, ExecutionStatus.SUCCESS):
                result = execute_close_with_adapter(
                    db, context=ctx, adapter=adapter, strategy=db.get(Strategy, self.s1_id),
                    symbol=it.symbol, side="long", live_positions=adapter.positions,
                    log=StrategyLog(strategy_id=self.s1_id, symbol=it.symbol), signal_candle_ts=4012,
                )
                self.assertEqual(result.status, expected, result.error_message)
                adapter.fetch_recent_fills_error = None
            self.assertEqual(len(adapter.fetch_recent_fills_calls), 2)
            self.assertEqual([c["amount"] for c in adapter.close_calls], [Decimal("1")])

    def _okx_coverage_case(self, case):
        from app.adapters.okx import OKXAdapter
        from app.execution.position_ledger import sync_symbol_fills_before_close
        from app.fill_ledger import store_fills

        class OfflineOKX(_MockCloseExchangeAdapter, OKXAdapter):
            pass

        symbol = "BTC-USDT-SWAP"
        ctx = self._ctx(self.s1_id)
        adapter = OfflineOKX(ctx, self._creds(), positions=[dict(symbol=symbol, side="long", contracts=2)])
        start = utc_now_naive() - timedelta(minutes=20)
        start_ms = int(start.replace(tzinfo=timezone.utc).timestamp() * 1000)

        def fill(n, minute, oid, side="buy", pos="long"):
            return dict(instId=symbol, ordId=oid, tradeId=str(n), billId=str(n), side=side,
                        posSide=pos, fillPx="100", fillSz="2", ts=str(start_ms + minute * 60000))

        history = []

        def request(path, api, method, params):
            return {"code": "0", "data": [r for r in history if int(r["ts"]) >= int(params["begin"])]}

        adapter._client.request = request
        with self.Session() as db:
            it = self._seed_open_intent(db, strategy_id=self.s1_id, order_state="UNKNOWN")
            it.created_at = start
            opening = fill(1, 0, it.exchange_order_id)
            store_fills(db, [opening], ctx.account_id)
            db.commit()
            if case == "late":
                history.extend([fill(4, 15, "other", "sell", "short"), opening])
                ok, _, reason = sync_symbol_fills_before_close(
                    db, context=ctx, adapter=adapter, symbol=symbol, side="long",
                )
                self.assertTrue(ok, reason)
                history[1:1] = [fill(3, 5, "reopen"), fill(2, 3, "external", "sell")]
                db.expire_all()
            elif case == "complete":
                history.append(opening)
            elif case == "unrelated":
                history.append(fill(4, 15, "other", "sell", "short"))

            result = execute_close_with_adapter(
                db, context=ctx, adapter=adapter, strategy=db.get(Strategy, self.s1_id),
                symbol=symbol, side="long", live_positions=adapter.positions,
                log=StrategyLog(strategy_id=self.s1_id, symbol=symbol), signal_candle_ts=4013,
            )
            amounts = [c["amount"] for c in adapter.close_calls]
            self.assertEqual(amounts, [Decimal("2")] if case == "complete" else [])
            expected = {"complete": ExecutionStatus.SUCCESS, "late": ExecutionStatus.RISK_REJECTED}
            self.assertEqual(result.status, expected.get(case, ExecutionStatus.DATA_ERROR), result.error_message)

    def test_okx_coverage_empty_first_page_cannot_reuse_cache(self):
        self._okx_coverage_case("empty")

    def test_okx_coverage_unrelated_page_cannot_reuse_cache(self):
        self._okx_coverage_case("unrelated")

    def test_okx_coverage_late_external_close_below_previous_head(self):
        self._okx_coverage_case("late")

    def test_okx_coverage_complete_history_allows_exit(self):
        self._okx_coverage_case("complete")

    def test_okx_coverage_legacy_incremental_checkpoint_restarts_at_open(self):
        from app.models import CloseFillCheckpoint

        with self.Session() as db:
            now_ms = int(utc_now().timestamp() * 1000)
            db.add(CloseFillCheckpoint(
                exchange="okx", environment="demo", account_id=self._ctx(self.s1_id).account_id,
                symbol="BTC-USDT-SWAP", origin_ms=now_ms - 3600000, begin_ms=now_ms - 30000,
                verified_head="999", pending_ms=now_ms - 10000, pending_head="1999", after="1500",
            ))
            db.commit()
        self._okx_coverage_case("complete")

    def _scheduled_okx_exit(self, *, broken):
        from apscheduler.schedulers.background import BackgroundScheduler
        from app import engine
        from app.adapters.okx import OKXAdapter

        class OfflineOKX(_MockCloseExchangeAdapter, OKXAdapter):
            pass

        symbol = "BTC-USDT-SWAP"
        ctx = self._ctx(self.s1_id)
        with self.Session() as db:
            it = self._seed_open_intent(db, strategy_id=self.s1_id, intent_id="schedule")
            it.created_at = utc_now_naive() - timedelta(minutes=10)
            db.commit()
        adapter = OfflineOKX(ctx, self._creds(), positions=[dict(symbol=symbol, side="long", contracts=2)])
        now_ms = int(utc_now().timestamp() * 1000)
        requests = []

        def request(path, api, method, params):
            requests.append(params.get("after"))
            if broken:
                raise OSError("offline failure")
            first = int(params.get("after", 5001)) - 1
            return {"code": "0", "data": [
                dict(instId=symbol, ordId="ex-schedule" if n == 1 else str(n),
                     tradeId=str(n), billId=str(n), side="buy" if n == 1 else "sell",
                     posSide="long" if n == 1 else "short", fillPx="100", fillSz="2",
                     ts=str(now_ms - 5001 + n))
                for n in range(first, max(0, first - 100), -1)
            ]}

        def decide(db, strategy, symbol, equity, available, positions, *, context, adapter):
            return execute_close_with_adapter(
                db, strategy=strategy, context=context, adapter=adapter, symbol=symbol, side="long",
                live_positions=positions, log=StrategyLog(strategy_id=strategy.id, symbol=symbol),
                signal_candle_ts=5010,
            )

        adapter._client.request = request
        scheduler = BackgroundScheduler()
        job_id = f"strategy_{self.s1_id}"
        with patch.object(engine, "scheduler", scheduler), patch.object(engine, "SessionLocal", self.Session), \
             patch.object(engine, "build_execution_context", return_value=(ctx, self._creds())), \
             patch.object(engine, "get_adapter", return_value=adapter), \
             patch.object(engine, "_run_strategy_for_symbol", side_effect=decide), \
             patch("app.telegram_notify.send_alert_notification"):
            engine.update_strategy_job(self.s1_id)
            statuses = []
            # 手动触发真实注册的回调，不启动后台线程或等待墙钟。
            for _ in range(5):
                job = scheduler.get_job(job_id)
                statuses.append(job.func(*job.args).status)
                self.assertEqual(adapter.close_calls, [])
            with self.Session() as db:
                strategy = db.get(Strategy, self.s1_id)
                self.assertEqual(strategy.enabled, not broken, statuses)
                self.assertEqual(strategy.consecutive_errors, 5 if broken else 0)
            if broken:
                self.assertEqual(statuses, [ExecutionStatus.DATA_ERROR] * 5)
                self.assertIsNone(scheduler.get_job(job_id))
                return
            self.assertEqual(statuses, [ExecutionStatus.PENDING] * 5)
            self.assertEqual(len(requests), 50)
            job = scheduler.get_job(job_id)
            self.assertEqual(job.func(*job.args).status, ExecutionStatus.SUCCESS)
            self.assertEqual([c["amount"] for c in adapter.close_calls], [Decimal("2")])

    def test_scheduled_okx_pagination_reaches_sixth_round(self):
        self._scheduled_okx_exit(broken=False)

    def test_scheduled_okx_real_failure_trips_breaker(self):
        self._scheduled_okx_exit(broken=True)

    def _aged_okx_exit(self, proof):
        from app.adapters.okx import OKXAdapter
        from app.fill_ledger import store_fills

        class OfflineOKX(_MockCloseExchangeAdapter, OKXAdapter):
            pass

        symbol = "BTC-USDT-SWAP"
        ctx = self._ctx(self.s1_id)
        now = utc_now_naive().replace(microsecond=0)
        from app.models import VerifiedFlatHistory
        VerifiedFlatHistory.__table__.drop(self.engine)
        run_sqlite_migrations(self.db_path)
        old = now - timedelta(days=92)
        closed = now - timedelta(days=91)
        new = now - timedelta(minutes=10)

        def fill(n, oid, at, side):
            return dict(instId=symbol, ordId=oid, tradeId=str(n), billId=str(n), side=side,
                        posSide="long", subType="3" if side == "buy" else "5", fillPx="100",
                        fillSz="2", ts=str(int(at.replace(tzinfo=timezone.utc).timestamp()*1000)))

        rows = [fill(2, "external", closed, "sell"), fill(1, "ex-old", old, "buy")]

        def close(db, adapter):
            adapter._client.request = lambda *args: {"code": "0", "data": rows}
            return execute_close_with_adapter(
                db, context=ctx, adapter=adapter, strategy=db.get(Strategy, self.s1_id),
                symbol=symbol, side="long", live_positions=adapter.positions,
                log=StrategyLog(strategy_id=self.s1_id, symbol=symbol), signal_candle_ts=5011,
            )

        with self.Session() as db:
            it = self._seed_open_intent(db, strategy_id=self.s1_id, intent_id="old")
            it.created_at = old
            db.commit()
            if proof == "cache":
                store_fills(db, rows, ctx.account_id)
                db.commit()
            else:
                flat = OfflineOKX(ctx, self._creds(), positions=[])
                with patch("app.execution.position_ledger.utc_now_naive", return_value=closed + timedelta(hours=1)):
                    self.assertEqual(close(db, flat).status, ExecutionStatus.HOLD)
                self.assertEqual(flat.close_calls, [])
        self.engine.dispose()
        run_sqlite_migrations(self.db_path)
        with self.Session() as db:
            if proof == "changed":
                db.query(ExecutionFill).filter_by(order_id="external").one().contracts = "1"
            it = self._seed_open_intent(db, strategy_id=self.s1_id, intent_id="new")
            it.created_at = new
            db.commit()
            rows[:] = [fill(3, "ex-new", new, "buy")]
            pos = dict(symbol=symbol, side="long", contracts=2)
            if proof != "no_start":
                stamp = str(int(rows[0]["ts"]) - 1000) if proof == "wrong_start" else rows[0]["ts"]
                pos["info"] = dict(instId=symbol, posSide="long", pos="2", cTime=stamp)
            adapter = OfflineOKX(ctx, self._creds(), positions=[pos])
            result = close(db, adapter)
            if proof == "verified":
                self.assertEqual(result.status, ExecutionStatus.SUCCESS, result.error_message)
                self.assertEqual([c["amount"] for c in adapter.close_calls], [Decimal("2")])
            else:
                self.assertEqual(adapter.close_calls, [])
                self.assertEqual(result.status, ExecutionStatus.DATA_ERROR)

    def test_aged_okx_verified_flat_and_new_start(self):
        self._aged_okx_exit("verified")

    def test_aged_okx_cache_is_not_flat_proof(self):
        self._aged_okx_exit("cache")

    def test_aged_okx_changed_history_invalidates_proof(self):
        self._aged_okx_exit("changed")

    def test_aged_okx_wrong_new_start_fails_closed(self):
        self._aged_okx_exit("wrong_start")

    def test_aged_okx_missing_new_start_fails_closed(self):
        self._aged_okx_exit("no_start")

    def test_okx_legacy_history_resumes_and_refreshes_before_legal_exit(self):
        from app.adapters.okx import OKXAdapter
        from app.models import CloseFillCheckpoint

        class OfflineOKX(_MockCloseExchangeAdapter, OKXAdapter):
            pass

        symbol = "BTC-USDT-SWAP"
        ctx = self._ctx(self.s1_id)
        now = utc_now_naive()
        with self.Session() as db:
            old = self._seed_open_intent(db, strategy_id=self.s1_id, intent_id="old")
            old.created_at = now - timedelta(days=10)
            current = self._seed_open_intent(db, strategy_id=self.s1_id, intent_id="new")
            current.created_at = now - timedelta(minutes=5)
            db.commit()
        CloseFillCheckpoint.__table__.drop(self.engine)
        run_sqlite_migrations(self.db_path)
        run_sqlite_migrations(self.db_path)
        calls = []
        history = []
        for n in range(1003, 0, -1):
            # 一分钟内超过十页，单靠时间重叠会重复读到相同的十个满页。
            stamp = now - (timedelta(minutes=5, milliseconds=1003-n) if n > 2 else timedelta(days=9, seconds=2-n))
            history.append(dict(
                instId=symbol, ordId={1: "ex-old", 1003: "ex-new"}.get(n, str(n)),
                tradeId=str(n), billId=str(n), side="sell" if n == 2 else "buy",
                posSide="long" if n in (1, 2, 1003) else "short",
                fillPx="100", fillSz="2", ts=str(int(stamp.replace(tzinfo=timezone.utc).timestamp()*1000)),
            ))

        def request(path, api, method, params):
            calls.append(params)
            if len(calls) == 11:
                # 断点之后的新增成交只能由恢复后的最新页查询取回。
                history.insert(0, dict(history[0], ordId="late", tradeId="1004", billId="1004",
                                       posSide="short", ts=str(int(utc_now().timestamp()*1000))))
                raise OSError("interrupted")
            if len(calls) == 13:
                return {"code": "0", "data": []}  # 重查前段失败，不能放行
            return {"code": "0", "data": [
                row for row in history if int(row["billId"]) < int(params.get("after", 9999))
                and int(row["ts"]) >= int(params["begin"])
            ][:100]}

        for attempt, expected in enumerate([ExecutionStatus.PENDING] + [ExecutionStatus.DATA_ERROR] * 2 + [ExecutionStatus.SUCCESS]):
            adapter = OfflineOKX(ctx, self._creds(), positions=[dict(symbol=symbol, side="long", contracts=2)])
            adapter._client.request = request
            with self.Session() as db:
                self.assertEqual(db.query(ExecutionIntent).count(), 2)
                result = execute_close_with_adapter(
                    db, context=ctx, adapter=adapter, strategy=db.get(Strategy, self.s1_id),
                    symbol=symbol, side="long", live_positions=adapter.positions,
                    log=StrategyLog(strategy_id=self.s1_id, symbol=symbol), signal_candle_ts=4011,
                )
                self.assertEqual(result.status, expected, result.error_message)
                state = db.query(CloseFillCheckpoint).one()
                if expected != ExecutionStatus.SUCCESS:
                    # 请求失败或前段重查缺页时不推进断点。
                    self.assertEqual(state.after, "4")
                    self.assertEqual(adapter.close_calls, [])
                else:
                    self.assertIsNone(state.after)
                    self.assertEqual(db.query(ExecutionFill).count(), 1004)
                    self.assertEqual([c["amount"] for c in adapter.close_calls], [Decimal("2")])
        self.assertEqual(calls[10], calls[11])
        self.assertNotIn("after", calls[12])
        self.assertEqual(calls[12]["begin"], calls[0]["begin"])

    def test_16_b1_unsynced_external_close_and_manual_reopen_synced_on_demand_blocks_close(self):
        """B1a: External sell 2 + manual buy 2 are NOT in local ExecutionFill yet, only returned by
        adapter.fetch_recent_fills on demand. Pre-close sync MUST pull them, settle old batch, and block close!
        """
        db = self.Session()
        try:
            t0 = utc_now_naive() - timedelta(minutes=10)
            it = self._seed_open_intent(db, strategy_id=self.s1_id, qty="2")
            it.created_at = t0
            db.commit()

            ctx = self._ctx(self.s1_id, execution_id="exec-b1a")
            t1_ms = int((t0 + timedelta(minutes=2)).replace(tzinfo=timezone.utc).timestamp() * 1000)
            t2_ms = int((t0 + timedelta(minutes=5)).replace(tzinfo=timezone.utc).timestamp() * 1000)
            adapter = _MockCloseExchangeAdapter(
                ctx, self._creds(),
                positions=[{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 2.0}],
                recent_fills=[
                    {
                        "instId": "BTC-USDT-SWAP", "ordId": "ext-s1", "tradeId": "ext-t1",
                        "side": "sell", "posSide": "long", "subType": "5",
                        "fillPx": "105", "fillSz": "2", "ts": str(t1_ms),
                    },
                    {
                        "instId": "BTC-USDT-SWAP", "ordId": "ext-b1", "tradeId": "ext-t2",
                        "side": "buy", "posSide": "long", "subType": "3",
                        "fillPx": "106", "fillSz": "2", "ts": str(t2_ms),
                    },
                ],
            )
            s1 = db.query(Strategy).filter(Strategy.id == self.s1_id).one()
            log = StrategyLog(strategy_id=s1.id, symbol="BTC-USDT-SWAP")
            res = execute_close_with_adapter(
                db, context=ctx, adapter=adapter, strategy=s1,
                symbol="BTC-USDT-SWAP", side="long", live_positions=list(adapter.positions),
                log=log, signal_candle_ts=3001,
            )
            self.assertEqual(res.status, ExecutionStatus.RISK_REJECTED)
            self.assertEqual(log.risk_result, "ATTRIBUTION_UNPROVEN")
            self.assertEqual(len(adapter.fetch_recent_fills_calls), 1)
            self.assertEqual(len(adapter.close_calls), 0, "MUST NOT close manually reopened 2 contracts!")
            self.assertEqual(db.query(ExecutionFill).count(), 2)
        finally:
            db.close()

    def test_17_b1_unsupported_or_failed_fill_sync_fails_closed_and_ctime_defense(self):
        """B1b/c/d: Unsupported adapter or sync error fails closed; cTime newer than open blocks close;
        OKXAdapter.fetch_recent_fills works offline for both demo and live and fails closed on incomplete pagination.
        """
        db = self.Session()
        try:
            t0 = utc_now_naive() - timedelta(minutes=10)
            it = self._seed_open_intent(db, strategy_id=self.s1_id, qty="2")
            it.created_at = t0
            db.commit()
            s1 = db.query(Strategy).filter(Strategy.id == self.s1_id).one()

            # (a) Adapter does not support fetch_recent_fills & no fresh LedgerSyncState -> RISK_REJECTED
            ctx_unsup = self._ctx(self.s1_id, execution_id="exec-b1-unsup")
            ad_unsup = _MockCloseExchangeAdapter(
                ctx_unsup, self._creds(),
                positions=[{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 2.0}],
                fetch_recent_fills_error=ExchangeUnsupportedCapabilityError("no fills API"),
            )
            res_unsup = execute_close_with_adapter(
                db, context=ctx_unsup, adapter=ad_unsup, strategy=s1,
                symbol="BTC-USDT-SWAP", side="long", live_positions=list(ad_unsup.positions),
                log=StrategyLog(strategy_id=s1.id, symbol="BTC-USDT-SWAP"), signal_candle_ts=3010,
            )
            self.assertEqual(res_unsup.status, ExecutionStatus.RISK_REJECTED)
            self.assertEqual(len(ad_unsup.close_calls), 0)
            self.assertGreaterEqual(
                db.query(RiskEvent).filter(RiskEvent.event_type == "close_fill_sync_unsupported").count(), 1
            )

            # (b) Adapter fetch_recent_fills raises network error -> DATA_ERROR
            ctx_err = self._ctx(self.s1_id, execution_id="exec-b1-err")
            ad_err = _MockCloseExchangeAdapter(
                ctx_err, self._creds(),
                positions=[{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 2.0}],
                fetch_recent_fills_error=ExchangeConnectionError("fills timeout"),
            )
            res_err = execute_close_with_adapter(
                db, context=ctx_err, adapter=ad_err, strategy=s1,
                symbol="BTC-USDT-SWAP", side="long", live_positions=list(ad_err.positions),
                log=StrategyLog(strategy_id=s1.id, symbol="BTC-USDT-SWAP"), signal_candle_ts=3011,
            )
            self.assertEqual(res_err.status, ExecutionStatus.DATA_ERROR)
            self.assertEqual(len(ad_err.close_calls), 0)
            self.assertGreaterEqual(
                db.query(RiskEvent).filter(RiskEvent.event_type == "close_fill_sync_failed").count(), 1
            )

            # (c) Defense-in-depth: info.cTime is 5 minutes newer than strategy open -> RISK_REJECTED
            ctime_ms = int((t0 + timedelta(minutes=5)).replace(tzinfo=timezone.utc).timestamp() * 1000)
            ctx_ct = self._ctx(self.s1_id, execution_id="exec-b1-ct")
            ad_ct = _MockCloseExchangeAdapter(
                ctx_ct, self._creds(),
                positions=[{
                    "symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 2.0,
                    "info": {"cTime": str(ctime_ms)},
                }],
            )
            res_ct = execute_close_with_adapter(
                db, context=ctx_ct, adapter=ad_ct, strategy=s1,
                symbol="BTC-USDT-SWAP", side="long", live_positions=list(ad_ct.positions),
                log=StrategyLog(strategy_id=s1.id, symbol="BTC-USDT-SWAP"), signal_candle_ts=3012,
            )
            self.assertEqual(res_ct.status, ExecutionStatus.RISK_REJECTED)
            self.assertEqual(len(ad_ct.close_calls), 0)

            # (d) Real OKXAdapter.fetch_recent_fills offline test (demo + live + incomplete pagination)
            from app.adapters.okx import OKXAdapter
            for env_name in ("demo", "live"):
                okx_ctx = ExecutionContext("okx", env_name, f"acct-{env_name}", s1.id, "exec-okx", "v1", utc_now())
                okx_creds = VenueCredentials("okx", env_name, "k", "s", "p", "", f"acct-{env_name}", "v1")
                okx_ad = OKXAdapter(okx_ctx, okx_creds, public_only=False)
                now_ms = int(utc_now().timestamp() * 1000)
                okx_ad._client.request = lambda path, api, method, params: {
                    "code": "0",
                    "data": [{
                        "instId": "BTC-USDT-SWAP", "ordId": "o1", "tradeId": "t1", "billId": "b1",
                        "side": "sell", "posSide": "long", "subType": "5",
                        "fillPx": "105", "fillSz": "2", "ts": str(now_ms),
                    }],
                }
                fills = okx_ad.fetch_recent_fills("BTC-USDT-SWAP", since_ms=now_ms - 60_000)
                self.assertEqual(len(fills), 1)
                self.assertEqual(fills[0]["environment"], env_name)
                self.assertEqual(fills[0]["account_key"], f"acct-{env_name}")

                # Incomplete pagination (100 rows on every page) MUST raise ExchangeConnectionError
                okx_ad._client.request = lambda path, api, method, params: {
                    "code": "0",
                    "data": [{"billId": f"b-{i}", "instId": "BTC-USDT-SWAP"} for i in range(100)],
                }
                with self.assertRaises(ExchangeConnectionError):
                    okx_ad.fetch_recent_fills("BTC-USDT-SWAP", since_ms=now_ms - 60_000)
        finally:
            db.close()

    def test_18_b2_multi_instance_cross_signal_race_blocked_by_sqlite_immediate_and_partial_index(self):
        """B2 (`race2`): Two independent OrderService instances sharing one SQLite DB race with
        signal_candle_ts=1 and signal_candle_ts=2 on Strategy 2 + Manual 2 = 4 live.
        BEGIN IMMEDIATE + uq_intents_one_active_close MUST allow only 1 close of 2 and keep manual 2 intact!
        """
        db = self.Session()
        try:
            self._seed_open_intent(db, strategy_id=self.s1_id, qty="2")
            # Verify partial unique index physically blocks a second active close intent in SQLite
            db.add(ExecutionIntent(
                intent_id="idx-test-1", idempotency_key="idem-idx-1", client_order_id="jxCidx1",
                exchange="okx", environment="demo", account_id="acct-demo-1", strategy_id=self.s1_id,
                symbol="ETH-USDT-SWAP", action="close_long", side="long",
                order_state=OrderState.SUBMITTING.value, requested_quantity="1", filled_quantity="0",
            ))
            db.commit()
            db.add(ExecutionIntent(
                intent_id="idx-test-2", idempotency_key="idem-idx-2", client_order_id="jxCidx2",
                exchange="okx", environment="demo", account_id="acct-demo-1", strategy_id=self.s1_id,
                symbol="ETH-USDT-SWAP", action="close_long", side="long",
                order_state=OrderState.SUBMITTING.value, requested_quantity="1", filled_quantity="0",
            ))
            with self.assertRaises(IntegrityError):
                db.commit()
            db.rollback()
        finally:
            db.close()

        adapter = _MockCloseExchangeAdapter(
            self._ctx(self.s1_id), self._creds(),
            positions=[{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 4.0}],
        )
        svc_a = OrderService()
        svc_b = OrderService()
        barrier = threading.Barrier(2)
        outcomes: list[tuple[bool, OrderState]] = []
        errors: list[Exception] = []
        out_lock = threading.Lock()

        def _race_worker(svc: OrderService, sig_ts: int):
            s = self.Session()
            try:
                ctx = self._ctx(self.s1_id, execution_id=f"race2-{sig_ts}")
                barrier.wait(timeout=5)
                out = svc.execute_close_order(
                    s, context=ctx, adapter=adapter, symbol="BTC-USDT-SWAP", side="long",
                    quantity=Decimal("2"), position_batch_id="", signal_candle_ts=sig_ts,
                    live_positions=[{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 4.0}],
                )
                with out_lock:
                    outcomes.append((out.attribution_blocked, out.order_state))
            except Exception as exc:
                with out_lock:
                    errors.append(exc)
            finally:
                s.close()

        t1 = threading.Thread(target=_race_worker, args=(svc_a, 1))
        t2 = threading.Thread(target=_race_worker, args=(svc_b, 2))
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        self.assertEqual(errors, [])
        self.assertEqual(len(adapter.close_calls), 1, "Two independent OrderService instances MUST NOT double-close!")
        self.assertEqual(adapter.close_calls[0]["amount"], Decimal("2"))
        self.assertEqual(adapter.positions, [{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 2.0}])

    def test_19_b3_missing_avg_then_stale_small_receipt_then_corrected_receipt(self):
        """B3 (`avg.py`):
        (a) 1.2 @ None -> stale 0.4 @ 90 -> corrected 1.2 @ 110: intermediate avg MUST stay None/0 (never 90),
            and final avg MUST become 110.0!
        (b) execute_close_order returning SUBMITTED (1.2 @ None) immediately followed by fetch_order (0.4 @ 90):
            avg MUST stay None (never 90)!
        """
        db = self.Session()
        try:
            self._seed_open_intent(db, strategy_id=self.s1_id, qty="2")
            ctx = self._ctx(self.s1_id, execution_id="exec-b3-1")
            s1 = db.query(Strategy).filter(Strategy.id == self.s1_id).one()

            def _submit_missing_avg(ad, sym, side, amt, cid):
                ad._reduce_position(sym, side, Decimal("1.2"))
                resp = {"id": "ex-b3-1", "clientOrderId": cid, "status": "open", "filled": 1.2, "amount": 2.0, "average": None}
                ad.orders_by_cid[cid] = resp
                ad.orders_by_oid["ex-b3-1"] = resp
                return resp

            adapter = _MockCloseExchangeAdapter(
                ctx, self._creds(),
                positions=[{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 2.0}],
                close_handler=_submit_missing_avg,
            )
            res1 = execute_close_with_adapter(
                db, context=ctx, adapter=adapter, strategy=s1,
                symbol="BTC-USDT-SWAP", side="long", live_positions=list(adapter.positions),
                log=StrategyLog(strategy_id=s1.id, symbol="BTC-USDT-SWAP"), signal_candle_ts=3100,
            )
            self.assertEqual(res1.status, ExecutionStatus.PARTIAL_SUCCESS)

            # Stale smaller receipt: 0.4 @ 90 -> MUST NOT pollute average_fill_price or Trade.price!
            stale = {"id": "ex-b3-1", "clientOrderId": res1.client_order_id, "status": "open", "filled": 0.4, "amount": 2.0, "average": 90.0}
            adapter.orders_by_oid["ex-b3-1"] = stale
            adapter.orders_by_cid[res1.client_order_id] = stale
            res2 = execute_close_with_adapter(
                db, context=self._ctx(self.s1_id, execution_id="exec-b3-2"), adapter=adapter, strategy=s1,
                symbol="BTC-USDT-SWAP", side="long", live_positions=list(adapter.positions),
                log=StrategyLog(strategy_id=s1.id, symbol="BTC-USDT-SWAP"), signal_candle_ts=3101,
            )
            self.assertEqual(res2.status, ExecutionStatus.PARTIAL_SUCCESS)
            intent = db.query(ExecutionIntent).filter(ExecutionIntent.action == "close_long").one()
            self.assertEqual(Decimal(intent.filled_quantity), Decimal("1.2"))
            self.assertEqual(intent.average_fill_price, "")
            trade = db.query(Trade).filter(Trade.action == "close").one()
            self.assertAlmostEqual(trade.quantity, 1.2)
            self.assertAlmostEqual(trade.price, 0.0)

            # Corrected receipt: 1.2 @ 110 -> MUST now populate 110.0!
            corrected = {"id": "ex-b3-1", "clientOrderId": res1.client_order_id, "status": "open", "filled": 1.2, "amount": 2.0, "average": 110.0}
            adapter.orders_by_oid["ex-b3-1"] = corrected
            adapter.orders_by_cid[res1.client_order_id] = corrected
            res3 = execute_close_with_adapter(
                db, context=self._ctx(self.s1_id, execution_id="exec-b3-3"), adapter=adapter, strategy=s1,
                symbol="BTC-USDT-SWAP", side="long", live_positions=list(adapter.positions),
                log=StrategyLog(strategy_id=s1.id, symbol="BTC-USDT-SWAP"), signal_candle_ts=3102,
            )
            self.assertEqual(res3.status, ExecutionStatus.PARTIAL_SUCCESS)
            db.refresh(intent)
            db.refresh(trade)
            self.assertEqual(Decimal(intent.average_fill_price), Decimal("110.0"))
            self.assertAlmostEqual(trade.price, 110.0)

            # (b) Immediate second fetch_order in execute_close_order: SUBMITTED (1.2 @ None) -> fetch_order (0.4 @ 90)
            self._seed_open_intent(db, strategy_id=self.s2_id, symbol="ETH-USDT-SWAP", qty="2")
            s2 = db.query(Strategy).filter(Strategy.id == self.s2_id).one()
            ctx2 = self._ctx(self.s2_id, execution_id="exec-b3-imm")

            def _submit_unknown_12_none(ad, sym, side, amt, cid):
                return {
                    "id": "ex-b3-eth", "clientOrderId": cid, "status": "closed",
                    "filled": None, "amount": 2.0, "average": None,
                    "trades": [{"id": "t-eth-1", "amount": 1.2, "price": 0}],
                }

            ad2 = _MockCloseExchangeAdapter(
                ctx2, self._creds(),
                positions=[{"symbol": "ETH-USDT-SWAP", "side": "long", "contracts": 2.0}],
                close_handler=_submit_unknown_12_none,
                fetch_order_handler=lambda oid, sym, cid: {
                    "id": "ex-b3-eth", "clientOrderId": cid, "status": "open",
                    "filled": 0.4, "amount": 2.0, "average": 90.0,
                },
            )
            res_imm = execute_close_with_adapter(
                db, context=ctx2, adapter=ad2, strategy=s2,
                symbol="ETH-USDT-SWAP", side="long", live_positions=list(ad2.positions),
                log=StrategyLog(strategy_id=s2.id, symbol="ETH-USDT-SWAP"), signal_candle_ts=3105,
            )
            self.assertEqual(res_imm.status, ExecutionStatus.PARTIAL_SUCCESS)
            eth_intent = db.query(ExecutionIntent).filter(
                ExecutionIntent.symbol == "ETH-USDT-SWAP", ExecutionIntent.action == "close_long"
            ).one()
            self.assertEqual(Decimal(eth_intent.filled_quantity), Decimal("1.2"))
            self.assertEqual(eth_intent.average_fill_price, "")
        finally:
            db.close()

    def test_20_b4_reverse_close_unified_sync_and_concurrency_safety(self):
        """B4: execute_open_with_adapter reverse-close runs pre-close fill sync and serializes under close_lock."""
        db = self.Session()
        try:
            t0 = utc_now_naive() - timedelta(minutes=10)
            it = self._seed_open_intent(db, strategy_id=self.s1_id, side="short", qty="1")
            it.created_at = t0
            db.commit()
            s1 = db.query(Strategy).filter(Strategy.id == self.s1_id).one()

            # Unsynced external buy 1 (close short) + external sell 1 (manual reopen short)
            t1_ms = int((t0 + timedelta(minutes=2)).replace(tzinfo=timezone.utc).timestamp() * 1000)
            t2_ms = int((t0 + timedelta(minutes=4)).replace(tzinfo=timezone.utc).timestamp() * 1000)
            ctx = self._ctx(self.s1_id, execution_id="exec-b4-rev")
            adapter = _MockCloseExchangeAdapter(
                ctx, self._creds(),
                positions=[{"symbol": "BTC-USDT-SWAP", "side": "short", "contracts": 1.0}],
                recent_fills=[
                    {
                        "instId": "BTC-USDT-SWAP", "ordId": "ext-cs", "tradeId": "ext-cs-1",
                        "side": "buy", "posSide": "short", "subType": "6",
                        "fillPx": "99", "fillSz": "1", "ts": str(t1_ms),
                    },
                    {
                        "instId": "BTC-USDT-SWAP", "ordId": "ext-os", "tradeId": "ext-os-1",
                        "side": "sell", "posSide": "short", "subType": "4",
                        "fillPx": "98", "fillSz": "1", "ts": str(t2_ms),
                    },
                ],
            )
            res = execute_open_with_adapter(
                db, context=ctx, adapter=adapter, strategy=s1,
                symbol="BTC-USDT-SWAP", side="long", current_price=100.0, equity=10000.0,
                live_positions=list(adapter.positions),
                log=StrategyLog(strategy_id=s1.id, symbol="BTC-USDT-SWAP"),
                ai_tp_price=110.0, ai_sl_price=95.0, confidence=90, signal_candle_ts=3200,
            )
            self.assertEqual(res.status, ExecutionStatus.RISK_REJECTED)
            self.assertEqual(len(adapter.close_calls), 0, "Reverse-open MUST NOT auto-close manually reopened short!")
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
