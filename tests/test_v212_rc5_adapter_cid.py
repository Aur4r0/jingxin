"""Offline tests for v2.1.2-rc5: OKX/Binance place_tp_sl timeout UNKNOWN + client_order_id preservation, and Bybit client_order_id propagation."""

from __future__ import annotations

import os
import tempfile
import unittest
from decimal import Decimal
from unittest.mock import MagicMock

import ccxt
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.adapters.binance import BinanceAdapter
from app.adapters.bybit import BybitAdapter
from app.adapters.okx import OKXAdapter
from app.execution.order_service import order_service
from app.execution.order_state import OrderState, ProtectionState
from app.models import Base, ExecutionIntent, ProtectionOrder


class Rc5AdapterClientOrderIdTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "rc5.db")
        self.engine = create_engine(f"sqlite:///{self.db_path}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(bind=self.engine)
        self.Session = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)

    def tearDown(self):
        self.engine.dispose()
        self._tmp.cleanup()

    def _seed_intent(self, db, *, exchange: str, intent_id: str) -> ExecutionIntent:
        intent = ExecutionIntent(
            intent_id=intent_id,
            idempotency_key=f"idem-{intent_id}",
            client_order_id=f"jx{intent_id}"[:32],
            exchange=exchange,
            environment="live",
            account_id=f"acct-{exchange}",
            strategy_id=1,
            symbol="BTC-USDT-SWAP",
            action="open_long",
            side="long",
            order_state=OrderState.FILLED.value,
            protection_state=ProtectionState.PENDING.value,
            requested_quantity="2",
            filled_quantity="2",
            protected_quantity="0",
            tp_protected_quantity="0",
            sl_protected_quantity="0",
            planned_price="100",
            tp_price="110",
            sl_price="95",
            exchange_order_id=f"ord-{intent_id}",
        )
        db.add(intent)
        db.commit()
        db.refresh(intent)
        return intent

    def test_01_okx_place_tp_sl_timeout_preserves_client_order_id_and_reconciles_without_duplicates(self):
        db = self.Session()
        intent = self._seed_intent(db, exchange="okx", intent_id="rc5-okx-1")

        okx = object.__new__(OKXAdapter)
        okx._client = MagicMock()
        okx._ensure_markets = MagicMock()
        okx.fetch_positions = MagicMock(return_value=[{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 2.0}])

        accepted_algos: list[dict] = []
        create_calls: list[dict] = []

        def fake_order_algo(params):
            params = dict(params)
            create_calls.append(params)
            # Exchange actually accepts the order with algoClOrdId, then response times out!
            algo_id = f"okx-algo-{len(create_calls)}"
            entry = {
                "algoId": algo_id,
                "algoClOrdId": params.get("algoClOrdId", ""),
                "posSide": "long",
                "sz": params["sz"],
                "actualSz": "0",
                "state": "live",
            }
            if "tpTriggerPx" in params:
                entry["tpTriggerPx"] = params["tpTriggerPx"]
            if "slTriggerPx" in params:
                entry["slTriggerPx"] = params["slTriggerPx"]
            accepted_algos.append(entry)
            raise ccxt.RequestTimeout("simulated OKX timeout after accept")

        okx._client.amount_to_precision.side_effect = lambda _symbol, amount: str(amount)
        okx._client.privatePostTradeOrderAlgo.side_effect = fake_order_algo
        okx._client.privateGetTradePendingAlgoOrders.side_effect = lambda q: (
            {"data": list(accepted_algos)} if q.get("ordType") == "oco" else {"data": []}
        )

        # 1. attach_protection hits RequestTimeout -> MUST enter UNKNOWN & persist both client_order_ids!
        st1 = order_service.attach_protection(
            db, intent, okx, size=Decimal("2"), tp_price=Decimal("110"), sl_price=Decimal("95")
        )
        self.assertEqual(st1, ProtectionState.UNKNOWN, "OKX RequestTimeout MUST mark ProtectionState.UNKNOWN!")
        po_rows = db.query(ProtectionOrder).filter_by(intent_id=intent.intent_id).all()
        self.assertEqual(len(po_rows), 2, "Both TP and SL UNKNOWN ProtectionOrder rows MUST be persisted!")
        self.assertTrue(all(r.status == "UNKNOWN" and r.client_order_id for r in po_rows))
        self.assertEqual({r.client_order_id for r in po_rows}, {create_calls[0]["algoClOrdId"]})
        self.assertEqual(len(create_calls), 1, "TP and SL MUST be submitted as one OCO!")

        # 2. reconcile_protection finds accepted orders by algoClOrdId -> adopts them with ZERO duplicate orders!
        st2 = order_service.reconcile_protection(db, intent, okx)
        self.assertEqual(st2, ProtectionState.PROTECTED)
        self.assertEqual(len(create_calls), 1, "MUST NOT submit duplicate OKX protection orders on recovery!")
        db.close()

    def test_02_binance_place_tp_sl_timeout_preserves_client_order_id_and_reconciles_without_duplicates(self):
        db = self.Session()
        intent = self._seed_intent(db, exchange="binance", intent_id="rc5-bn-1")

        bn = object.__new__(BinanceAdapter)
        bn._client = MagicMock()
        bn.fetch_positions = MagicMock(return_value=[{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 2.0}])

        accepted_orders: list[dict] = []
        create_calls: list[dict] = []

        def fake_create_order(symbol, order_type, side, amount, params=None):
            params = dict(params or {})
            create_calls.append(params)
            oid = f"bn-ord-{len(create_calls)}"
            accepted_orders.append({
                "id": oid,
                "type": order_type,
                "side": side,
                "remaining": amount,
                "amount": amount,
                "stopPrice": params.get("stopPrice", ""),
                "clientOrderId": params.get("newClientOrderId", ""),
                "status": "open",
            })
            raise ccxt.RequestTimeout("simulated Binance timeout after accept")

        bn._client.create_order.side_effect = fake_create_order
        bn.fetch_open_orders = MagicMock(side_effect=lambda sym=None: list(accepted_orders))

        # 1. attach_protection hits RequestTimeout -> MUST enter UNKNOWN & persist both newClientOrderIds!
        st1 = order_service.attach_protection(
            db, intent, bn, size=Decimal("2"), tp_price=Decimal("110"), sl_price=Decimal("95")
        )
        self.assertEqual(st1, ProtectionState.UNKNOWN, "Binance RequestTimeout MUST mark ProtectionState.UNKNOWN!")
        po_rows = db.query(ProtectionOrder).filter_by(intent_id=intent.intent_id).all()
        self.assertEqual(len(po_rows), 2)
        self.assertTrue(all(r.status == "UNKNOWN" and r.client_order_id for r in po_rows))
        self.assertEqual(len(create_calls), 2)

        # 2. reconcile_protection adopts by clientOrderId -> PROTECTED with ZERO duplicates!
        st2 = order_service.reconcile_protection(db, intent, bn)
        self.assertEqual(st2, ProtectionState.PROTECTED)
        self.assertEqual(len(create_calls), 2, "MUST NOT submit duplicate Binance protection orders on recovery!")
        db.close()

    def test_03_bybit_place_tp_sl_and_single_propagate_order_link_id_and_handle_timeout_reconcile(self):
        db = self.Session()
        intent = self._seed_intent(db, exchange="bybit", intent_id="rc5-by-1")

        by = object.__new__(BybitAdapter)
        by._client = MagicMock()
        by.fetch_positions = MagicMock(return_value=[{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 2.0}])

        accepted_orders: list[dict] = []
        create_calls: list[dict] = []
        fail_first_two = {"remaining": 2}

        def fake_create_order(symbol, order_type, side, amount, params=None):
            params = dict(params or {})
            create_calls.append(params)
            oid = f"by-ord-{len(create_calls)}"
            accepted_orders.append({
                "id": oid,
                "side": side,
                "remaining": amount,
                "amount": amount,
                "clientOrderId": params.get("orderLinkId", ""),
                "status": "open",
                "info": {
                    "stopOrderType": params.get("stopOrderType", ""),
                    "triggerPrice": params.get("triggerPrice", ""),
                    "orderLinkId": params.get("orderLinkId", ""),
                },
            })
            if fail_first_two["remaining"] > 0:
                fail_first_two["remaining"] -= 1
                raise ccxt.RequestTimeout("simulated Bybit timeout after accept")
            return {"id": oid, "clientOrderId": params.get("orderLinkId", "")}

        by._client.create_order.side_effect = fake_create_order
        by.fetch_open_orders = MagicMock(side_effect=lambda sym=None: list(accepted_orders))

        # 1. attach_protection passes tp_client_order_id/sl_client_order_id -> Bybit sends orderLinkId!
        st1 = order_service.attach_protection(
            db, intent, by, size=Decimal("2"), tp_price=Decimal("110"), sl_price=Decimal("95")
        )
        self.assertEqual(st1, ProtectionState.UNKNOWN, "Bybit RequestTimeout MUST mark ProtectionState.UNKNOWN!")
        self.assertEqual(len(create_calls), 2, "Bybit place_tp_sl MUST create conditional TP/SL orders with orderLinkId!")
        self.assertTrue(all(c.get("orderLinkId") for c in create_calls), "Bybit MUST pass orderLinkId!")
        self.assertNotEqual(create_calls[0]["orderLinkId"], create_calls[1]["orderLinkId"])

        # 2. reconcile_protection adopts by orderLinkId -> PROTECTED with real exchange IDs (NOT 'bybit-tpsl') & ZERO duplicates!
        st2 = order_service.reconcile_protection(db, intent, by)
        self.assertEqual(st2, ProtectionState.PROTECTED)
        self.assertEqual(len(create_calls), 2, "MUST NOT duplicate Bybit protection orders on recovery!")
        db.refresh(intent)
        self.assertEqual(intent.tp_order_id, "by-ord-1")
        self.assertEqual(intent.sl_order_id, "by-ord-2")

        # 3. Single-leg placement also propagates orderLinkId and returns real exchange order_id!
        single_res = by.place_single_protection(
            "BTC-USDT-SWAP", "long", "sl", Decimal("1"), Decimal("94"), client_order_id="jSbybitsingle1"
        )
        self.assertEqual(single_res["status"], "active")
        self.assertEqual(single_res["order_id"], "by-ord-3")
        self.assertEqual(create_calls[-1].get("orderLinkId"), "jSbybitsingle1")
        db.close()


if __name__ == "__main__":
    unittest.main()
