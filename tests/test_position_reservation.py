"""P1-01 tests: account-level risk budget reservations and multi-strategy concurrency."""

from __future__ import annotations

import threading
import time
import unittest
from decimal import Decimal
from unittest.mock import MagicMock

from sqlalchemy import create_engine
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
        # Use file-backed temp SQLite or shared memory? StaticPool allows multi-thread in-memory SQLite!
        from sqlalchemy.pool import StaticPool
        eng = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(eng)
        Sess = sessionmaker(bind=eng)

        db0 = Sess()
        s1 = Strategy(name="S1", enabled=True, exchange="okx", prompt_template="t", position_usdt=100.0, leverage=3, max_open_positions=1)
        s2 = Strategy(name="S2", enabled=True, exchange="okx", prompt_template="t", position_usdt=100.0, leverage=3, max_open_positions=1)
        db0.add_all([s1, s2])
        db0.commit()
        s1_id, s2_id = s1.id, s2.id
        db0.close()

        adapter = MagicMock()
        adapter.get_market_specs.side_effect = self._make_specs
        adapter.fetch_open_orders.return_value = []

        def slow_place(symbol, side, amount, leverage, *, client_order_id="", reduce_only=False):
            time.sleep(0.03)
            return {"id": f"ord-{symbol}", "status": "open", "filled": 0}

        adapter.place_order.side_effect = slow_place
        adapter.fetch_order.return_value = {"id": "ord-x", "status": "open", "filled": 0}

        results = []
        barrier = threading.Barrier(2)

        def run_one(sid: int, sym: str):
            db = Sess()
            strat = db.query(Strategy).filter(Strategy.id == sid).one()
            ctx = ExecutionContext("okx", "demo", "shared-concurrent-acct", sid, f"exec-{sid}", "v1", utc_now())
            log = StrategyLog(strategy_id=sid, symbol=sym)
            barrier.wait()
            r = execute_open_with_adapter(
                db, context=ctx, adapter=adapter, strategy=strat,
                symbol=sym, side="long", current_price=100.0, equity=1000.0,
                live_positions=[], log=log, ai_tp_price=110.0, ai_sl_price=95.0,
                confidence=80, signal_candle_ts=1700000000000,
            )
            results.append(r.status)
            db.close()

        t1 = threading.Thread(target=run_one, args=(s1_id, "BTC-USDT-SWAP"))
        t2 = threading.Thread(target=run_one, args=(s2_id, "ETH-USDT-SWAP"))
        t1.start(); t2.start(); t1.join(); t2.join()

        # v2.1.1 P1-02: open/unfilled order (status="open", filled=0) maps explicitly to PENDING, not SUCCESS
        self.assertEqual(results.count(ExecutionStatus.PENDING), 1)
        self.assertEqual(results.count(ExecutionStatus.RISK_REJECTED), 1)
        eng.dispose()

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
