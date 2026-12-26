"""P1-03 & P1-04 tests: order lifecycle, cross-minute idempotency, partial fill, protection failure, recovery."""

from __future__ import annotations

import unittest
from decimal import Decimal
from unittest.mock import MagicMock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.exceptions import OrderUnknownError
from app.execution.context import ExecutionContext
from app.execution.order_service import OrderService, build_idempotency_key, make_exchange_client_order_id
from app.execution.order_state import OrderState, ProtectionState
from app.models import Base, ExecutionIntent, RiskEvent, Strategy, Trade
from app.time_utils import utc_now


class OrderLifecycleAndIdempotencyTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        self.svc = OrderService()

    def tearDown(self):
        self.engine.dispose()

    def _ctx(self, strategy_id: int = 1) -> ExecutionContext:
        return ExecutionContext("okx", "demo", "acct-1", strategy_id, "exec-1", "v1", utc_now())

    def test_cross_minute_boundary_retry_reuses_intent_and_reconciles_instead_of_duplicating(self):
        """10:00:59 first attempt (timeout -> UNKNOWN), 10:01:01 retry -> MUST reuse intent & reconcile!"""
        db = self.Session()
        s = Strategy(name="Idem", prompt_template="t")
        db.add(s)
        db.commit()
        ctx = self._ctx(s.id)

        adapter = MagicMock()
        # Attempt 1 at 10:00:59: timeout after exchange accepted
        adapter.place_order.side_effect = OrderUnknownError("timeout at 10:00:59")
        out1 = self.svc.execute_open_order(
            db, context=ctx, adapter=adapter, symbol="BTC-USDT-SWAP", side="long",
            quantity=Decimal("2"), leverage=3, planned_price=Decimal("100"),
            tp_price=Decimal("110"), sl_price=Decimal("95"), signal_candle_ts=1700000400000,
        )
        self.assertEqual(out1.order_state, OrderState.UNKNOWN)
        self.assertEqual(adapter.place_order.call_count, 1)

        # Attempt 2 at 10:01:01 (same signal candle): MUST NOT call place_order again; MUST fetch_order & protect!
        adapter.fetch_positions.return_value = [{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 2.0}]
        adapter.fetch_protection_orders.return_value = None
        adapter.fetch_order.return_value = {"id": "ex-ord-99", "status": "closed", "filled": 2, "average": 100.5, "fee": {"cost": 0.1}}
        adapter.place_tp_sl.return_value = {"tp_order_id": "tp-99", "sl_order_id": "sl-99"}
        out2 = self.svc.execute_open_order(
            db, context=ctx, adapter=adapter, symbol="BTC-USDT-SWAP", side="long",
            quantity=Decimal("2"), leverage=3, planned_price=Decimal("100"),
            tp_price=Decimal("110"), sl_price=Decimal("95"), signal_candle_ts=1700000400000,
        )
        self.assertTrue(out2.reused_existing)
        self.assertEqual(out2.client_order_id, out1.client_order_id)
        self.assertEqual(adapter.place_order.call_count, 1)  # Never duplicated!
        adapter.fetch_order.assert_called_once()
        self.assertEqual(out2.order_state, OrderState.FILLED)
        self.assertEqual(out2.protection_state, ProtectionState.PROTECTED)
        db.close()

    def test_manual_nonce_allows_intentional_repeated_manual_trades(self):
        k1 = build_idempotency_key(
            exchange="okx", environment="demo", account_id="a", strategy_id=1,
            symbol="BTC-USDT-SWAP", signal_candle_ts=1700000400000, action="open_long", manual_nonce="m1",
        )
        k2 = build_idempotency_key(
            exchange="okx", environment="demo", account_id="a", strategy_id=1,
            symbol="BTC-USDT-SWAP", signal_candle_ts=1700000400000, action="open_long", manual_nonce="m2",
        )
        self.assertNotEqual(k1, k2)
        for ex in ("okx", "binance", "bybit"):
            cid = make_exchange_client_order_id(ex, k1)
            self.assertTrue(cid.isalnum())
            self.assertLessEqual(len(cid), 32)

    def test_partial_fill_places_protection_for_actual_filled_qty_only(self):
        db = self.Session()
        s = Strategy(name="Partial", prompt_template="t")
        db.add(s)
        db.commit()
        ctx = self._ctx(s.id)

        adapter = MagicMock()
        adapter.place_order.return_value = {"id": "ex-p1", "status": "open", "amount": 10, "filled": 4, "average": 100.0}
        adapter.place_tp_sl.return_value = {"tp_order_id": "tp-p1", "sl_order_id": "sl-p1"}

        out = self.svc.execute_open_order(
            db, context=ctx, adapter=adapter, symbol="BTC-USDT-SWAP", side="long",
            quantity=Decimal("10"), leverage=3, planned_price=Decimal("100"),
            tp_price=Decimal("110"), sl_price=Decimal("95"), signal_candle_ts=1700000900000,
        )
        self.assertEqual(out.order_state, OrderState.PARTIALLY_FILLED)
        self.assertEqual(out.filled_quantity, Decimal("4"))
        # TP/SL MUST be placed for actual filled quantity (4), not requested (10)!
        adapter.place_tp_sl.assert_called_once_with("BTC-USDT-SWAP", "long", Decimal("4"), Decimal("110"), Decimal("95"))
        db.close()

    def test_protection_failure_still_persists_trade_and_recovers_on_restart(self):
        db = self.Session()
        s = Strategy(name="ProtFail", prompt_template="t")
        db.add(s)
        db.commit()
        ctx = self._ctx(s.id)

        adapter = MagicMock()
        adapter.place_order.return_value = {"id": "ex-pf1", "status": "closed", "filled": 3, "average": 100.0}
        adapter.place_tp_sl.return_value = {"tp_order_id": "tp-only", "sl_order_id": "", "errors": ["SL rejected"]}

        out = self.svc.execute_open_order(
            db, context=ctx, adapter=adapter, symbol="BTC-USDT-SWAP", side="long",
            quantity=Decimal("3"), leverage=3, planned_price=Decimal("100"),
            tp_price=Decimal("110"), sl_price=Decimal("95"), signal_candle_ts=1700001200000,
        )
        self.assertEqual(out.protection_state, ProtectionState.PARTIAL)
        # Trade MUST be saved even when protection partially failed!
        self.assertEqual(db.query(Trade).count(), 1)
        self.assertEqual(db.query(RiskEvent).filter(RiskEvent.event_type == "protection_failed").count(), 1)

        # Restart recovery reconciles and fills ONLY the missing SL gap without overwriting tp-only!
        adapter.fetch_positions.return_value = [{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 3.0}]
        adapter.fetch_protection_orders.return_value = [
            {"order_id": "tp-only", "leg": "tp", "quantity": Decimal("3"), "trigger_price": "110", "status": "active"}
        ]
        adapter.fetch_order.return_value = {"id": "ex-pf1", "status": "closed", "filled": 3, "average": 100.0}
        adapter.place_single_protection.return_value = {"order_id": "sl-rec", "status": "active", "error": ""}
        reports = self.svc.recover_unfinished_intents(db, lambda ex, env, acct: adapter)
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0]["protection_state"], ProtectionState.PROTECTED.value)
        adapter.place_single_protection.assert_called_once()
        db.close()


if __name__ == "__main__":
    unittest.main()
