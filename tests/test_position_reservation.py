"""P1-01 tests: account-level risk budget reservations and multi-strategy concurrency."""

from __future__ import annotations

import os
import tempfile
import threading
import unittest
from decimal import Decimal
from unittest.mock import MagicMock

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from app.adapters.base import MarketSpecs
from app.exceptions import OrderUnknownError
from app.execution.context import ExecutionContext
from app.execution.result import ExecutionStatus
from app.execution.runner import execute_open_with_adapter
from app.models import Base, ExecutionIntent, Strategy, StrategyLog
from app.risk.account_limits import account_risk_coordinator
from app.time_utils import utc_now


class PositionReservationTests(unittest.TestCase):
    def setUp(self):
        account_risk_coordinator.clear_all()
        self.engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)

    def tearDown(self):
        account_risk_coordinator.clear_all()
        self.engine.dispose()

    def _make_specs(self, sym: str) -> MarketSpecs:
        return MarketSpecs(
            "okx", sym, f"{sym.split('-')[0]}/USDT:USDT", sym.split("-")[0], "USDT", "USDT",
            "linear", Decimal("1"), Decimal("0.1"), Decimal("0.1"), Decimal("0.1"),
        )

    def test_max_open_positions_one_allows_only_one_across_btc_eth_sol(self):
        db = self.Session()
        strat = Strategy(
            name="Max1", enabled=True, exchange="okx", execution_environment="demo",
            prompt_template="t", symbols_json='["BTC-USDT-SWAP","ETH-USDT-SWAP","SOL-USDT-SWAP"]',
            position_usdt=100.0, leverage=3, max_open_positions=1,
        )
        db.add(strat)
        db.commit()

        opened_positions: list[dict] = []
        adapter = MagicMock()
        adapter.get_market_specs.side_effect = self._make_specs
        adapter.fetch_open_orders.return_value = []

        def fake_place(symbol, side, amount, leverage, *, client_order_id="", reduce_only=False):
            opened_positions.append({"symbol": symbol, "side": side, "contracts": float(amount)})
            return {"id": f"ord-{symbol}", "status": "open", "filled": 0}

        adapter.place_order.side_effect = fake_place
        adapter.fetch_order.return_value = {"id": "ord-x", "status": "open", "filled": 0}

        ctx = ExecutionContext("okx", "demo", "shared-acct", strat.id, "exec-max1", "v1", utc_now())
        statuses = []
        # Pass stale empty live_positions to all 3 symbols; reservation MUST block ETH & SOL!
        for sym in ("BTC-USDT-SWAP", "ETH-USDT-SWAP", "SOL-USDT-SWAP"):
            log = StrategyLog(strategy_id=strat.id, symbol=sym)
            res = execute_open_with_adapter(
                db, context=ctx, adapter=adapter, strategy=strat,
                symbol=sym, side="long", current_price=100.0, equity=1000.0,
                live_positions=[], log=log, ai_tp_price=110.0, ai_sl_price=95.0,
                confidence=80, signal_candle_ts=1700000000000,
            )
            statuses.append(res.status)

        # v2.1.1 P1-02: open/unfilled order (status="open", filled=0) maps explicitly to PENDING, not SUCCESS
        self.assertEqual(statuses.count(ExecutionStatus.PENDING), 1)
        self.assertEqual(statuses.count(ExecutionStatus.RISK_REJECTED), 2)
        self.assertEqual(len(opened_positions), 1)
        db.close()

    def test_two_strategies_concurrent_open_serialized_by_account_lock(self):
        # P1-02: Use isolated temp-file SQLite (WAL + busy_timeout) with per-thread Session,
        # Barrier + Event synchronization (no StaticPool, no random sleep, full exception capture).
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, "concurrent_reservation.db")
            eng = create_engine(
                f"sqlite:///{db_path}",
                connect_args={"check_same_thread": False, "timeout": 15},
            )

            @event.listens_for(eng, "connect")
            def _set_pragma(dbapi_conn, _conn_rec):
                cur = dbapi_conn.cursor()
                cur.execute("PRAGMA journal_mode=WAL")
                cur.execute("PRAGMA busy_timeout=10000")
                cur.close()

            Base.metadata.create_all(eng)
            Sess = sessionmaker(autocommit=False, autoflush=False, bind=eng)

            db0 = Sess()
            try:
                s1 = Strategy(
                    name="S1", enabled=True, exchange="okx", execution_environment="demo",
                    prompt_template="t", position_usdt=100.0, leverage=3, max_open_positions=1,
                )
                s2 = Strategy(
                    name="S2", enabled=True, exchange="okx", execution_environment="demo",
                    prompt_template="t", position_usdt=100.0, leverage=3, max_open_positions=1,
                )
                db0.add_all([s1, s2])
                db0.commit()
                s1_id, s2_id = s1.id, s2.id
            finally:
                db0.close()

            adapter = MagicMock()
            adapter.get_market_specs.side_effect = self._make_specs
            adapter.fetch_positions.return_value = []
            adapter.fetch_open_orders.return_value = []

            entered_place = threading.Event()
            release_place = threading.Event()
            release_signaled: list[bool] = []
            placed_symbols: list[str] = []
            placed_lock = threading.Lock()

            def deterministic_place(symbol, side, amount, leverage, *, client_order_id="", reduce_only=False):
                with placed_lock:
                    placed_symbols.append(symbol)
                entered_place.set()
                # Hold deterministically until the second strategy finishes its concurrent attempt
                # (reservation protects max_open_positions=1 even while place_order is in flight!).
                signaled = release_place.wait(timeout=5.0)
                with placed_lock:
                    release_signaled.append(signaled)
                return {"id": f"ord-{symbol}", "status": "open", "filled": 0}

            adapter.place_order.side_effect = deterministic_place
            adapter.fetch_order.return_value = {"id": "ord-x", "status": "open", "filled": 0}

            results: list[ExecutionStatus] = []
            results_lock = threading.Lock()
            errors: list[BaseException] = []
            barrier = threading.Barrier(2)

            def run_one(sid: int, sym: str):
                db = Sess()
                try:
                    strat = db.query(Strategy).filter(Strategy.id == sid).one()
                    ctx = ExecutionContext(
                        "okx", "demo", "shared-concurrent-acct", sid, f"exec-{sid}", "v1", utc_now()
                    )
                    log = StrategyLog(strategy_id=sid, symbol=sym)
                    barrier.wait(timeout=5.0)
                    r = execute_open_with_adapter(
                        db, context=ctx, adapter=adapter, strategy=strat,
                        symbol=sym, side="long", current_price=100.0, equity=1000.0,
                        live_positions=[], log=log, ai_tp_price=110.0, ai_sl_price=95.0,
                        confidence=80, signal_candle_ts=1700000000000,
                    )
                    with results_lock:
                        results.append(r.status)
                    if r.status == ExecutionStatus.RISK_REJECTED:
                        # Losing thread was rejected while winner was in-flight -> release winner deterministically
                        release_place.set()
                except BaseException as exc:
                    errors.append(exc)
                    barrier.abort()
                    release_place.set()
                finally:
                    db.close()

            t1 = threading.Thread(target=run_one, args=(s1_id, "BTC-USDT-SWAP"))
            t2 = threading.Thread(target=run_one, args=(s2_id, "ETH-USDT-SWAP"))
            t1.start()
            t2.start()
            t1.join(timeout=10.0)
            t2.join(timeout=10.0)
            release_place.set()

            eng.dispose()

            self.assertFalse(t1.is_alive(), "Thread 1 deadlocked or timed out")
            self.assertFalse(t2.is_alive(), "Thread 2 deadlocked or timed out")
            self.assertEqual(errors, [], f"Thread raised unexpected exception(s): {errors}")
            self.assertTrue(entered_place.is_set(), "Winning strategy never entered place_order")
            self.assertEqual(release_signaled, [True], "Concurrent rejection did not signal release_place before timeout")
            self.assertEqual(len(placed_symbols), 1)
            self.assertEqual(results.count(ExecutionStatus.PENDING), 1)
            self.assertEqual(results.count(ExecutionStatus.RISK_REJECTED), 1)

    def test_timeout_preserves_reservation_and_restart_recovers_from_db(self):
        db = self.Session()
        s = Strategy(name="TO", enabled=True, exchange="okx", prompt_template="t", position_usdt=100.0, leverage=3, max_open_positions=1)
        db.add(s)
        db.commit()

        adapter = MagicMock()
        adapter.get_market_specs.side_effect = self._make_specs
        adapter.fetch_open_orders.return_value = []
        adapter.place_order.side_effect = OrderUnknownError("network timeout after send")

        ctx = ExecutionContext("okx", "demo", "acct-timeout", s.id, "exec-to", "v1", utc_now())
        log = StrategyLog(strategy_id=s.id, symbol="BTC-USDT-SWAP")
        res = execute_open_with_adapter(
            db, context=ctx, adapter=adapter, strategy=s,
            symbol="BTC-USDT-SWAP", side="long", current_price=100.0, equity=1000.0,
            live_positions=[], log=log, ai_tp_price=110.0, ai_sl_price=95.0,
            confidence=80, signal_candle_ts=1700000000000,
        )
        self.assertEqual(res.status, ExecutionStatus.UNKNOWN)
        # Reservation must remain active while order is UNKNOWN
        self.assertEqual(len(account_risk_coordinator.active_reservations(ctx.account_scope_key)), 1)

        # Simulate restart: clear memory reservations, recover from DB ExecutionIntent
        account_risk_coordinator.clear_all()
        restored = account_risk_coordinator.recover_from_db(db)
        self.assertEqual(restored, 1)
        self.assertEqual(len(account_risk_coordinator.active_reservations(ctx.account_scope_key)), 1)
        db.close()


if __name__ == "__main__":
    unittest.main()
