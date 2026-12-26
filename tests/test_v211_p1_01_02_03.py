"""Tests for P1-01 (idempotency reservation leak), P1-02 (cancel status mapping), P1-03 (missing fill qty)."""

from __future__ import annotations

import os
import tempfile
import threading
import unittest
from decimal import Decimal

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.adapters.base import ExchangeAdapter, MarketSpecs
from app.exceptions import OrderUnknownError
from app.execution.context import ExecutionContext, VenueCredentials
from app.execution.order_state import OrderState, ProtectionState
from app.execution.result import ExecutionStatus
from app.execution.runner import execute_open_with_adapter
from app.models import Base, ExecutionIntent, Strategy, StrategyLog, SystemConfig
from app.risk.account_limits import account_risk_coordinator
from app.time_utils import utc_now


class _P1FakeAdapter(ExchangeAdapter):
    exchange_name = "okx"

    def __init__(self, ctx, creds, *, place_result=None, fetch_order_result=None, raise_on_place=None):
        super().__init__(ctx, creds)
        self.place_result = place_result
        self.fetch_order_result = fetch_order_result
        self.raise_on_place = raise_on_place
        self.place_calls = 0
        self.tpsl_calls: list[dict] = []
        self._lock = threading.Lock()

    def fetch_balance(self):
        return {"total": {"USDT": 10000.0}, "free": {"USDT": 10000.0}}

    def fetch_positions(self, symbol=None):
        return []

    def fetch_open_orders(self, symbol=None):
        return []

    def fetch_order(self, order_id, symbol, *, client_order_id=""):
        if self.fetch_order_result is not None:
            return dict(self.fetch_order_result)
        if self.place_result is not None:
            return dict(self.place_result)
        return {"id": order_id or "ord-1", "status": "closed", "filled": 2.0, "amount": 2.0, "average": 100.0}

    def fetch_ticker(self, symbol):
        return {"last": 100.0}

    def fetch_ohlcv(self, symbol, timeframe="15m", limit=200, since=None):
        return []

    def get_market_specs(self, symbol):
        return MarketSpecs(
            "okx", "BTC-USDT-SWAP", "BTC/USDT:USDT", "BTC", "USDT", "USDT",
            "linear", Decimal("1"), Decimal("0.1"), Decimal("0.1"), Decimal("0.1"),
        )

    def set_leverage(self, symbol, leverage, side="long"):
        return None

    def place_order(self, symbol, side, amount, leverage, *, client_order_id="", reduce_only=False):
        with self._lock:
            self.place_calls += 1
        if self.raise_on_place is not None:
            raise self.raise_on_place
        if self.place_result is not None:
            return dict(self.place_result)
        return {
            "id": f"ord-{self.place_calls}",
            "status": "closed",
            "filled": float(amount),
            "amount": float(amount),
            "average": 100.0,
            "fee": {"cost": 0.05},
        }

    def close_position(self, symbol, side, amount, *, client_order_id=""):
        return {"id": "c1", "status": "closed", "filled": float(amount)}

    def fetch_protection_orders(self, symbol, side):
        return []

    def place_tp_sl(self, symbol, side, size, tp_price, sl_price):
        self.tpsl_calls.append({"size": size, "tp": tp_price, "sl": sl_price})
        return {"tp_order_id": "tp-1", "sl_order_id": "sl-1", "errors": []}

    def cancel_position_tpsl(self, symbol, side):
        return 0

    def cancel_open_orders(self, symbol=None, *, entry_only=False):
        return 0


class P1OrderAndRiskTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        db_path = os.path.join(self._tmp.name, "p1.db")
        self.engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(bind=self.engine)
        self.Session = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        account_risk_coordinator.clear_all()

        db = self.Session()
        db.add(SystemConfig(id=1, emergency_stop_active=False))
        s = Strategy(
            name="P1Strat", enabled=True, exchange="okx", execution_environment="demo",
            prompt_template="t", symbols_json='["BTC-USDT-SWAP"]',
            position_usdt=200.0, leverage=2,
        )
        db.add(s)
        db.commit()
        self.strategy_id = s.id
        db.close()

        self.ctx = ExecutionContext("okx", "demo", "acct-p1", self.strategy_id, "exec-p1", "v1", utc_now())
        self.creds = VenueCredentials("okx", "demo", "k", "s", "p", "", "acct-p1", "v1")

    def tearDown(self):
        account_risk_coordinator.clear_all()
        self.engine.dispose()
        self._tmp.cleanup()

    def _run_open(self, adapter, *, signal_ts=1700002000):
        db = self.Session()
        try:
            strat = db.query(Strategy).filter(Strategy.id == self.strategy_id).one()
            log = StrategyLog(strategy_id=strat.id, symbol="BTC-USDT-SWAP")
            res = execute_open_with_adapter(
                db, context=self.ctx, adapter=adapter, strategy=strat,
                symbol="BTC-USDT-SWAP", side="long", current_price=100.0, equity=10000.0,
                live_positions=[], log=log, ai_tp_price=110.0, ai_sl_price=95.0,
                confidence=90, signal_candle_ts=signal_ts,
            )
            return res, log
        finally:
            db.close()

    # ── P1-01: Idempotent retry reservation leak ──

    def test_p1_01_repeat_same_signal_100_times_zero_reservation_leak(self):
        adapter = _P1FakeAdapter(self.ctx, self.creds)
        for _ in range(100):
            self._run_open(adapter, signal_ts=1700002001)
        self.assertEqual(adapter.place_calls, 1)
        self.assertEqual(account_risk_coordinator.reserved_notional(self.ctx.account_scope_key), Decimal("0"))

    def test_p1_01_duplicate_retry_never_releases_valid_unknown_order_reservation(self):
        adapter = _P1FakeAdapter(
            self.ctx, self.creds,
            raise_on_place=OrderUnknownError("network timeout"),
            fetch_order_result={"id": "", "status": "unknown"},
        )
        res1, _ = self._run_open(adapter, signal_ts=1700002002)
        self.assertEqual(res1.status, ExecutionStatus.UNKNOWN)
        reserved_after_1 = account_risk_coordinator.reserved_notional(self.ctx.account_scope_key)
        self.assertEqual(reserved_after_1, Decimal("200.0"))

        # Retry same signal while original is still UNKNOWN -> must keep EXACTLY 200.0 (no leak, no premature release!)
        res2, _ = self._run_open(adapter, signal_ts=1700002002)
        self.assertEqual(res2.status, ExecutionStatus.UNKNOWN)
        self.assertEqual(account_risk_coordinator.reserved_notional(self.ctx.account_scope_key), Decimal("200.0"))
        self.assertEqual(adapter.place_calls, 1)

    def test_p1_01_concurrent_duplicate_signals_consistent_budget(self):
        adapter = _P1FakeAdapter(self.ctx, self.creds)
        barrier = threading.Barrier(6)
        errors = []

        def worker():
            try:
                barrier.wait(timeout=5)
                self._run_open(adapter, signal_ts=1700002003)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        self.assertTrue(all(not t.is_alive() for t in threads), "One or more worker threads did not exit")

        self.assertEqual(errors, [])
        self.assertEqual(adapter.place_calls, 1)
        self.assertEqual(account_risk_coordinator.reserved_notional(self.ctx.account_scope_key), Decimal("0"))

    def test_p1_01_restart_recovery_preserves_and_reconciles_reservation_consistently(self):
        adapter = _P1FakeAdapter(
            self.ctx, self.creds,
            raise_on_place=OrderUnknownError("timeout"),
        )
        res1, _ = self._run_open(adapter, signal_ts=1700002004)
        self.assertEqual(res1.status, ExecutionStatus.UNKNOWN)

        # Simulate app restart: wipe in-memory coordinator and recover from DB
        account_risk_coordinator.clear_all()
        db = self.Session()
        restored = account_risk_coordinator.recover_from_db(db)
        db.close()
        self.assertEqual(restored, 1)
        self.assertEqual(account_risk_coordinator.reserved_notional(self.ctx.account_scope_key), Decimal("200.0"))

        # Now exchange confirms the order was filled; retrying reconciles & releases reservation cleanly
        adapter.raise_on_place = None
        adapter.fetch_positions = lambda symbol=None: [{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 2.0}]
        adapter.fetch_order_result = {
            "id": "ord-recovered-1",
            "status": "closed",
            "filled": 2.0,
            "amount": 2.0,
            "average": 100.0,
            "fee": {"cost": 0.05},
        }
        res2, _ = self._run_open(adapter, signal_ts=1700002004)
        self.assertEqual(res2.status, ExecutionStatus.SUCCESS)
        self.assertEqual(account_risk_coordinator.reserved_notional(self.ctx.account_scope_key), Decimal("0"))

    # ── P1-02: Cancelled / Submitted / Partial status mapping ──

    def test_p1_02_canceled_zero_fill_maps_to_cancelled_not_success(self):
        adapter = _P1FakeAdapter(
            self.ctx, self.creds,
            place_result={"id": "ord-can-1", "status": "canceled", "filled": 0, "amount": 2.0},
        )
        res, log = self._run_open(adapter, signal_ts=1700002010)
        self.assertEqual(res.status, ExecutionStatus.CANCELLED)
        self.assertEqual(log.execution_status, ExecutionStatus.CANCELLED.value)
        self.assertEqual(log.order_lifecycle, OrderState.CANCELLED.value)
        self.assertFalse(log.order_placed)
        self.assertEqual(len(adapter.tpsl_calls), 0)
        self.assertEqual(account_risk_coordinator.reserved_notional(self.ctx.account_scope_key), Decimal("0"))

    def test_p1_02_submitted_zero_fill_maps_to_pending_not_success(self):
        adapter = _P1FakeAdapter(
            self.ctx, self.creds,
            place_result={"id": "ord-sub-1", "status": "open", "filled": 0, "amount": 2.0},
            fetch_order_result={"id": "ord-sub-1", "status": "open", "filled": 0, "amount": 2.0},
        )
        res, log = self._run_open(adapter, signal_ts=1700002011)
        self.assertEqual(res.status, ExecutionStatus.PENDING)
        self.assertEqual(log.execution_status, ExecutionStatus.PENDING.value)
        self.assertEqual(log.order_lifecycle, OrderState.SUBMITTED.value)
        self.assertEqual(len(adapter.tpsl_calls), 0)

    def test_p1_02_partial_fill_then_canceled_releases_remaining_reservation(self):
        adapter = _P1FakeAdapter(
            self.ctx, self.creds,
            place_result={"id": "ord-pc-1", "status": "canceled", "filled": 0.5, "amount": 2.0, "average": 100.0},
        )
        res, log = self._run_open(adapter, signal_ts=1700002012)
        self.assertEqual(res.status, ExecutionStatus.PARTIAL_SUCCESS)
        self.assertEqual(len(adapter.tpsl_calls), 1)
        self.assertEqual(adapter.tpsl_calls[0]["size"], Decimal("0.5"))
        # Remaining 1.5 was CANCELED on exchange -> reservation MUST be 0!
        self.assertEqual(account_risk_coordinator.reserved_notional(self.ctx.account_scope_key), Decimal("0"))

    # ── P1-03: Missing fill quantity must NEVER be guessed as requested_qty ──

    def test_p1_03_closed_order_missing_filled_qty_enters_unknown_and_no_guessed_tpsl(self):
        adapter = _P1FakeAdapter(
            self.ctx, self.creds,
            place_result={"id": "ord-nofill-1", "status": "closed", "amount": 2.0, "average": 100.0},
            fetch_order_result={"id": "ord-nofill-1", "status": "closed", "amount": 2.0, "average": 100.0},
        )
        res, log = self._run_open(adapter, signal_ts=1700002020)
        self.assertEqual(res.status, ExecutionStatus.UNKNOWN)
        self.assertEqual(log.order_lifecycle, OrderState.UNKNOWN.value)
        self.assertEqual(len(adapter.tpsl_calls), 0, "MUST NOT create TP/SL with guessed requested_qty!")
        # Must preserve risk reservation until reconciled!
        self.assertEqual(account_risk_coordinator.reserved_notional(self.ctx.account_scope_key), Decimal("200.0"))

    def test_p1_03_closed_order_missing_filled_resolved_by_fetch_order_succeeds(self):
        adapter = _P1FakeAdapter(
            self.ctx, self.creds,
            place_result={"id": "ord-reconciled-1", "status": "closed", "amount": 2.0},
            fetch_order_result={"id": "ord-reconciled-1", "status": "closed", "filled": 2.0, "amount": 2.0, "average": 100.0},
        )
        res, log = self._run_open(adapter, signal_ts=1700002021)
        self.assertEqual(res.status, ExecutionStatus.SUCCESS)
        self.assertEqual(len(adapter.tpsl_calls), 1)
        self.assertEqual(adapter.tpsl_calls[0]["size"], Decimal("2.0"))
        self.assertEqual(account_risk_coordinator.reserved_notional(self.ctx.account_scope_key), Decimal("0"))


if __name__ == "__main__":
    unittest.main()
