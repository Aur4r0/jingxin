"""Offline tests: OKX OCO TP/SL, net-mode reduceOnly, and orphaned protection order cleanup."""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import ccxt
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.adapters.base import MarketSpecs
from app.adapters.okx import OKXAdapter
from app.exceptions import ExchangeConnectionError, ProtectionError
from app.execution.context import ExecutionContext
from app.execution.order_service import order_service
from app.execution.order_state import OrderState, ProtectionState
from app.execution.result import ExecutionStatus
from app.execution.runner import execute_open_with_adapter
from app.models import Base, ExecutionIntent, ProtectionOrder, RiskEvent, Strategy, StrategyLog, SystemConfig, Trade
from app.risk.account_limits import account_risk_coordinator
from app.risk.emergency_service import EmergencyScope, EmergencyService
from app.time_utils import utc_now, utc_now_naive

SYMBOL = "BTC-USDT-SWAP"
SCOPE = ("okx", "demo", "acct")


class FakeOkxClient:
    """In-memory OKX algo endpoint; `net` rejects posSide, `reject` fails matching payloads."""

    def __init__(self, *, net=False, reject=None):
        self.net = net
        self.reject = reject or (lambda p: None)
        self.sent: list[dict] = []
        self.algos: list[dict] = []
        self.cancel_requests: list[list[dict]] = []
        self.uncancellable: set[str] = set()

    def amount_to_precision(self, symbol, amount):
        return f"{amount:g}"

    def privatePostTradeOrderAlgo(self, payload):
        self.sent.append(dict(payload))
        if self.net and "posSide" in payload:
            raise ccxt.BadRequest('okx {"code":"1","data":[{"sCode":"51000","sMsg":"Parameter posSide error"}]}')
        exc = self.reject(payload)
        if exc is not None:
            raise exc
        algo_id = f"algo-{len(self.sent)}"
        self.add(algo_id, **payload)
        return {"code": "0", "data": [{"algoId": algo_id, "sCode": "0"}]}

    def add(self, algo_id, **fields):
        self.algos.append({"instId": SYMBOL, "posSide": "net", "state": "live", "actualSz": "0", **fields, "algoId": algo_id})

    def privateGetTradeOrdersAlgoPending(self, query):
        return {"data": [
            a for a in self.algos
            if a["ordType"] == query["ordType"] and query.get("instId", a["instId"]) == a["instId"]
        ]}

    def privatePostTradeCancelAlgos(self, items):
        self.cancel_requests.append(items)
        if len(items) > 10:
            raise ccxt.BadRequest("too many orders in one request")
        if all(i["algoId"] in self.uncancellable for i in items):
            raise ccxt.ExchangeError('okx {"code":"1","data":[{"sCode":"51400"}]}')
        data = []
        for item in items:
            ok = item["algoId"] not in self.uncancellable
            data.append({"algoId": item["algoId"], "sCode": "0" if ok else "51400"})
            if ok:
                self.algos = [a for a in self.algos if a["algoId"] != item["algoId"]]
        return {"code": "0" if all(d["sCode"] == "0" for d in data) else "2", "data": data}


def make_adapter(client, positions=()):
    adapter = object.__new__(OKXAdapter)
    adapter._client = client
    adapter._ensure_markets = MagicMock()
    adapter.fetch_positions = MagicMock(return_value=list(positions))
    return adapter


class OkxOcoPayloadTests(unittest.TestCase):
    def place(self, client, side="long"):
        return make_adapter(client).place_tp_sl(
            SYMBOL, side, Decimal("2"), Decimal("110"), Decimal("95"),
            tp_client_order_id="cidT", sl_client_order_id="cidS",
        )

    def test_hedge_mode_sends_one_oco_with_pos_side(self):
        client = FakeOkxClient()
        res = self.place(client)
        self.assertEqual(client.sent, [{
            "instId": SYMBOL, "tdMode": "isolated", "side": "sell", "posSide": "long", "ordType": "oco", "sz": "2",
            "tpTriggerPx": "110", "tpOrdPx": "-1", "tpTriggerPxType": "last",
            "slTriggerPx": "95", "slOrdPx": "-1", "slTriggerPxType": "last", "algoClOrdId": "cidT",
        }])
        self.assertEqual((res["tp_order_id"], res["sl_order_id"]), ("algo-1", "algo-1"))
        self.assertEqual((res["tp_client_order_id"], res["sl_client_order_id"]), ("cidT", "cidT"))

    def test_net_mode_oco_is_reduce_only(self):
        client = FakeOkxClient(net=True)
        self.place(client, side="short")
        accepted = client.sent[-1]
        self.assertEqual(len(client.algos), 1)
        self.assertNotIn("posSide", accepted)
        self.assertIs(accepted["reduceOnly"], True)
        self.assertEqual((accepted["ordType"], accepted["side"]), ("oco", "buy"))

    def test_net_mode_single_leg_is_reduce_only(self):
        client = FakeOkxClient(net=True)
        res = make_adapter(client).place_single_protection(SYMBOL, "long", "sl", Decimal("1"), Decimal("95"))
        self.assertEqual(res["status"], "active")
        accepted = client.sent[-1]
        self.assertIs(accepted["reduceOnly"], True)
        self.assertEqual(accepted["ordType"], "conditional")
        self.assertNotIn("tpTriggerPx", accepted)

    def test_rejected_take_profit_still_leaves_a_stop_loss(self):
        client = FakeOkxClient(reject=lambda p: ccxt.InvalidOrder("51279 bad TP") if "tpTriggerPx" in p else None)
        res = self.place(client)
        self.assertEqual(res["tp_order_id"], "")
        self.assertTrue(res["sl_order_id"])
        self.assertEqual(res["sl_client_order_id"], "cidS")
        self.assertFalse(res["tp_unknown"] or res["sl_unknown"])

    def test_missing_algo_id_is_unknown_and_not_resubmitted(self):
        client = FakeOkxClient()
        client.privatePostTradeOrderAlgo = MagicMock(return_value={"code": "0", "data": [{"sCode": "0"}]})
        res = self.place(client)
        self.assertTrue(res["tp_unknown"] and res["sl_unknown"])
        client.privatePostTradeOrderAlgo.assert_called_once()

    def test_position_display_reads_oco_prices(self):
        client = FakeOkxClient()
        self.place(client)
        adapter = make_adapter(client)
        self.assertEqual(adapter.fetch_pending_tpsl_map(), {(SYMBOL, "long"): (110.0, 95.0)})
        self.assertEqual(adapter.fetch_position_tpsl(SYMBOL, "long"), (110.0, 95.0))

    def test_legacy_module_uses_oco_and_does_not_resubmit_on_timeout(self):
        from app import exchange

        client = FakeOkxClient(net=True)
        with patch.object(exchange, "get_exchange", return_value=client):
            res = exchange.place_tp_sl(SYMBOL, "long", 2, 110, 95)
            self.assertEqual(res["tp_order_id"], res["sl_order_id"])
            self.assertIs(client.sent[-1]["reduceOnly"], True)
            self.assertEqual(exchange.fetch_position_tpsl(SYMBOL, "long"), (110.0, 95.0))

            client = FakeOkxClient(reject=lambda p: ccxt.RequestTimeout("timeout"))
            exchange.get_exchange.return_value = client
            self.assertEqual(exchange.place_tp_sl(SYMBOL, "long", 2, 110, 95), {"tp_order_id": "", "sl_order_id": ""})
            self.assertEqual(len(client.sent), 1)


    def test_other_51000_errors_are_not_mistaken_for_pos_side(self):
        error = ccxt.BadRequest('okx {"code":"1","data":[{"sCode":"51000","sMsg":"Parameter slTriggerPx error"}]}')
        client = FakeOkxClient(reject=lambda p: error)
        res = make_adapter(client).place_single_protection(SYMBOL, "long", "sl", Decimal("1"), Decimal("95"))
        self.assertEqual(len(client.sent), 1)
        self.assertIn("slTriggerPx", res["error"])

    def test_side_is_normalized_and_invalid_side_sends_nothing(self):
        client = FakeOkxClient()
        self.place(client, side="LONG")
        self.assertEqual((client.sent[0]["side"], client.sent[0]["posSide"]), ("sell", "long"))

        client = FakeOkxClient()
        res = self.place(client, side="up")
        self.assertEqual(client.sent, [])
        self.assertEqual((res["tp_order_id"], res["sl_order_id"]), ("", ""))
        self.assertTrue(res["errors"])

    def test_legacy_module_accepts_ccxt_symbol(self):
        from app import exchange

        client = FakeOkxClient()
        with patch.object(exchange, "get_exchange", return_value=client):
            exchange.place_tp_sl("BTC/USDT:USDT", "long", 2, 110, 95)
        self.assertEqual(client.sent[0]["instId"], SYMBOL)


class NetModeSideIsolationTests(unittest.TestCase):
    """Net-mode orders all have posSide=net; sell closes a long and buy closes a short."""

    def setUp(self):
        self.client = FakeOkxClient()
        self.client.add("L", ordType="oco", side="sell", sz="2", tpTriggerPx="110", slTriggerPx="95")
        self.client.add("S", ordType="oco", side="buy", sz="2", tpTriggerPx="80", slTriggerPx="105")
        self.adapter = make_adapter(self.client)

    def test_queries_do_not_mix_sides(self):
        self.assertEqual({o["order_id"] for o in self.adapter.fetch_protection_orders(SYMBOL, "long")}, {"L"})
        self.assertEqual({o["order_id"] for o in self.adapter.fetch_protection_orders(SYMBOL, "short")}, {"S"})
        self.assertEqual(
            self.adapter.fetch_pending_tpsl_map(), {(SYMBOL, "long"): (110.0, 95.0), (SYMBOL, "short"): (80.0, 105.0)}
        )

    def test_cancel_only_touches_the_requested_side(self):
        self.assertEqual(self.adapter.cancel_position_tpsl(SYMBOL, "long"), 1)
        self.assertEqual([a["algoId"] for a in self.client.algos], ["S"])

    def test_legacy_module_does_not_mix_sides(self):
        from app import exchange

        with patch.object(exchange, "get_exchange", return_value=self.client):
            self.assertEqual(exchange.fetch_position_tpsl(SYMBOL, "long"), (110.0, 95.0))
            self.assertEqual(exchange.cancel_position_tpsl(SYMBOL, "short"), 1)
        self.assertEqual([a["algoId"] for a in self.client.algos], ["L"])


class CancelPositionTpslTests(unittest.TestCase):
    def setUp(self):
        self.client = FakeOkxClient()
        for i in range(12):
            self.client.add(f"a{i:02d}", ordType="conditional", posSide="long", sz="1", slTriggerPx="95")

    def cancellers(self):
        from app import exchange

        return {
            "adapter": lambda: make_adapter(self.client).cancel_position_tpsl(SYMBOL, "long"),
            "legacy": lambda: exchange.cancel_position_tpsl(SYMBOL, "long"),
        }

    def test_more_than_ten_orders_are_cancelled(self):
        for name in ("adapter", "legacy"):
            with self.subTest(name):
                self.setUp()
                with patch("app.exchange.get_exchange", return_value=self.client):
                    self.assertEqual(self.cancellers()[name](), 12)
                self.assertEqual(self.client.algos, [])

    def test_partial_failure_is_reported(self):
        for name in ("adapter", "legacy"):
            with self.subTest(name):
                self.setUp()
                self.client.uncancellable = {"a03"}
                with patch("app.exchange.get_exchange", return_value=self.client):
                    with self.assertRaisesRegex(ProtectionError, "1/12"):
                        self.cancellers()[name]()

    def test_failed_batch_does_not_stop_later_batches(self):
        self.client.uncancellable = {f"a{i:02d}" for i in range(10)}
        with self.assertRaises(ProtectionError):
            make_adapter(self.client).cancel_position_tpsl(SYMBOL, "long")
        self.assertEqual({a["algoId"] for a in self.client.algos}, self.client.uncancellable)


class OrphanProtectionCleanupTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.engine = create_engine(
            f"sqlite:///{os.path.join(self._tmp.name, 'oco.db')}", connect_args={"check_same_thread": False}
        )
        Base.metadata.create_all(bind=self.engine)
        self.db = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)()
        self.client = FakeOkxClient()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()
        self._tmp.cleanup()

    def seed(self, intent_id="old", *, legs=(("tp", "tp-1"), ("sl", "sl-1")), age_seconds=600):
        """A PROTECTED intent holding pre-upgrade separate TP and SL orders."""
        intent = ExecutionIntent(
            intent_id=intent_id, idempotency_key=f"k-{intent_id}", client_order_id=f"c-{intent_id}",
            exchange=SCOPE[0], environment=SCOPE[1], account_id=SCOPE[2], strategy_id=1, symbol=SYMBOL,
            action="open_long", side="long", order_state=OrderState.FILLED.value,
            protection_state=ProtectionState.PROTECTED.value, requested_quantity="2", filled_quantity="2",
            planned_price="100", tp_price="110", sl_price="95",
        )
        self.db.add(intent)
        self.db.flush()
        for leg, oid in legs:
            self.db.add(ProtectionOrder(
                intent_id=intent_id, exchange=SCOPE[0], environment=SCOPE[1], account_id=SCOPE[2],
                symbol=SYMBOL, side="long", leg=leg, exchange_order_id=oid, quantity="2", status="ACTIVE",
                created_at=utc_now_naive() - timedelta(seconds=age_seconds),
            ))
        self.db.commit()
        return intent

    def add_live(self, algo_id, leg="sl"):
        self.client.add(algo_id, ordType="conditional", posSide="long", sz="2", **{f"{leg}TriggerPx": "95"})

    def live_ids(self):
        return {a["algoId"] for a in self.client.algos}

    def cleanup(self, adapter):
        return order_service.cleanup_orphan_protection(self.db, scope=SCOPE, adapter=adapter)

    def statuses(self):
        self.db.expire_all()
        return {r.exchange_order_id: r.status for r in self.db.query(ProtectionOrder).all()}

    def test_recovery_job_cancels_leftover_leg_but_not_manual_orders(self):
        intent = self.seed()
        self.add_live("sl-1")
        self.add_live("manual-sl")
        order_service.recover_unfinished_intents(self.db, lambda *a: make_adapter(self.client))
        self.assertEqual(self.live_ids(), {"manual-sl"})
        self.assertEqual(self.statuses(), {"tp-1": "CANCELLED", "sl-1": "CANCELLED"})
        self.assertEqual(intent.protection_state, ProtectionState.CANCELLED.value)

    def test_open_position_keeps_its_protection(self):
        self.seed()
        self.add_live("sl-1")
        held = [{"symbol": SYMBOL, "side": "long", "contracts": 2}]
        self.assertEqual(self.cleanup(make_adapter(self.client, held)), [])
        self.assertEqual(self.client.cancel_requests, [])

    def test_position_visible_on_second_read_is_not_stripped(self):
        self.seed()
        self.add_live("sl-1")
        adapter = make_adapter(self.client)
        adapter.fetch_positions.side_effect = [[], [{"symbol": SYMBOL, "side": "long", "contracts": 2}]]
        self.assertEqual(self.cleanup(adapter), [])
        self.assertEqual(self.client.cancel_requests, [])
        self.assertEqual(self.statuses()["sl-1"], "ACTIVE")

    def test_recent_protection_is_left_alone(self):
        self.seed(age_seconds=5)
        self.add_live("sl-1")
        adapter = make_adapter(self.client)
        self.assertEqual(self.cleanup(adapter), [])
        self.assertEqual(self.client.cancel_requests, [])
        self.assertEqual(self.statuses()["sl-1"], "ACTIVE")

    def test_query_failure_keeps_rows_open(self):
        self.seed()
        self.add_live("sl-1")
        adapter = make_adapter(self.client)
        adapter.fetch_protection_orders = MagicMock(side_effect=ExchangeConnectionError("down"))
        self.assertEqual(len(self.cleanup(adapter)), 1)
        self.assertEqual(self.statuses(), {"tp-1": "ACTIVE", "sl-1": "ACTIVE"})
        self.assertEqual(self.db.query(RiskEvent).filter_by(event_type="orphan_protection_cleanup_failed").count(), 1)

    def test_unconfirmed_cancel_stays_open_and_is_retried(self):
        intent = self.seed()
        self.add_live("tp-1", leg="tp")
        self.add_live("sl-1")
        self.client.uncancellable = {"sl-1"}
        self.assertEqual(len(self.cleanup(make_adapter(self.client))), 1)
        self.assertEqual(self.statuses(), {"tp-1": "CANCELLED", "sl-1": "ACTIVE"})
        self.assertEqual(intent.protection_state, ProtectionState.PROTECTED.value)

        self.client.uncancellable = set()
        self.assertEqual(self.cleanup(make_adapter(self.client)), [])
        self.assertEqual(self.live_ids(), set())
        self.assertEqual(self.statuses()["sl-1"], "CANCELLED")

    def test_reconcile_on_flat_position_cancels_on_exchange(self):
        intent = self.seed()
        self.add_live("sl-1")
        state = order_service.reconcile_protection(self.db, intent, make_adapter(self.client))
        self.assertEqual(state, ProtectionState.CANCELLED)
        self.assertEqual(self.live_ids(), set())

    def test_reconcile_on_flat_position_blocks_when_cancel_fails(self):
        intent = self.seed()
        self.add_live("sl-1")
        self.client.uncancellable = {"sl-1"}
        state = order_service.reconcile_protection(self.db, intent, make_adapter(self.client))
        self.assertEqual(state, ProtectionState.UNKNOWN)
        self.assertEqual(self.statuses()["sl-1"], "ACTIVE")

    def test_cancels_in_batches_of_ten(self):
        legs = [("sl", f"sl-{i}") for i in range(12)]
        self.seed(legs=legs)
        for _, oid in legs:
            self.add_live(oid)
        self.assertEqual(self.cleanup(make_adapter(self.client)), [])
        self.assertEqual([len(b) for b in self.client.cancel_requests], [10, 2])
        self.assertEqual(self.live_ids(), set())

    def open_new_long(self, adapter):
        strategy = Strategy(
            name="S", enabled=True, exchange="okx", execution_environment="demo", prompt_template="t",
            symbols_json='["BTC-USDT-SWAP"]', position_usdt=200.0, leverage=2,
        )
        self.db.add(strategy)
        self.db.commit()
        adapter.get_market_specs = MagicMock(return_value=MarketSpecs(
            "okx", SYMBOL, "BTC/USDT:USDT", "BTC", "USDT", "USDT", "linear",
            Decimal("1"), Decimal("0.1"), Decimal("0.1"), Decimal("0.1"),
        ))
        adapter.fetch_open_orders = MagicMock(return_value=[])
        adapter.place_order = MagicMock(side_effect=lambda sym, side, qty, *a, **k: {
            "id": "ord-new", "status": "closed", "filled": float(qty), "amount": float(qty), "average": 100.0,
        })
        self.addCleanup(account_risk_coordinator.clear_all)
        return execute_open_with_adapter(
            self.db, context=ExecutionContext(*SCOPE, strategy.id, "ex-1", "v1", utc_now()), adapter=adapter,
            strategy=strategy, symbol=SYMBOL, side="long", current_price=100.0, equity=10000.0, live_positions=[],
            log=StrategyLog(strategy_id=strategy.id, symbol=SYMBOL), ai_tp_price=110.0, ai_sl_price=95.0,
            confidence=90, signal_candle_ts=1700000000, ledger_sync_confirmed=True,
        )

    def test_new_open_first_removes_leftover_order(self):
        self.seed()
        self.add_live("sl-1")
        adapter = make_adapter(self.client)
        res = self.open_new_long(adapter)
        self.assertEqual(res.status, ExecutionStatus.SUCCESS, res.error_message)
        adapter.place_order.assert_called_once()
        self.assertEqual([a["ordType"] for a in self.client.algos], ["oco"])

    def test_new_open_is_refused_while_leftover_order_remains(self):
        self.seed()
        self.add_live("sl-1")
        self.client.uncancellable = {"sl-1"}
        adapter = make_adapter(self.client)
        res = self.open_new_long(adapter)
        self.assertEqual(res.status, ExecutionStatus.DATA_ERROR)
        self.assertIn("残留", res.error_message)
        adapter.place_order.assert_not_called()

    def test_new_open_is_refused_while_recent_leftover_order_is_live(self):
        self.seed(age_seconds=20)
        self.add_live("sl-1")
        adapter = make_adapter(self.client)
        res = self.open_new_long(adapter)
        self.assertEqual(res.status, ExecutionStatus.DATA_ERROR)
        adapter.place_order.assert_not_called()
        self.assertEqual(self.live_ids(), {"sl-1"})

    def test_new_open_is_refused_while_recent_order_state_is_unknown(self):
        self.seed(age_seconds=20)
        self.db.query(ProtectionOrder).update({"status": "UNKNOWN"})
        self.db.commit()
        adapter = make_adapter(self.client)
        self.assertEqual(self.open_new_long(adapter).status, ExecutionStatus.DATA_ERROR)
        adapter.place_order.assert_not_called()

    def test_new_open_proceeds_when_recent_orders_are_already_gone(self):
        self.seed(age_seconds=20)
        adapter = make_adapter(self.client)
        res = self.open_new_long(adapter)
        self.assertEqual(res.status, ExecutionStatus.SUCCESS, res.error_message)

    def test_missing_created_at_does_not_block_cleanup(self):
        self.seed()
        self.db.query(ProtectionOrder).update({"created_at": None})
        self.db.commit()
        self.add_live("sl-1")
        self.assertEqual(self.cleanup(make_adapter(self.client)), [])
        self.assertEqual(self.live_ids(), set())

    def close_all(self, adapter):
        self.db.add(SystemConfig(id=1, okx_simulated=True))
        self.db.commit()
        adapter.cancel_open_orders = MagicMock(return_value=0)
        adapter.close_position = MagicMock(return_value={"id": "c-1"})
        adapter.fetch_order = MagicMock(return_value={"id": "c-1", "status": "closed", "filled": 1})
        ctx = ExecutionContext(*SCOPE, None, "e", "v", utc_now())
        return EmergencyService(adapter_resolver=lambda *a: (ctx, adapter)).close_all_positions(
            self.db, scope=EmergencyScope(exchanges=("okx",), environment="demo")
        )

    def test_emergency_close_clears_leftovers_when_already_flat(self):
        self.seed()
        self.add_live("sl-1")
        self.add_live("manual-sl")
        res = self.close_all(make_adapter(self.client))
        self.assertEqual(res["status"], "CONFIRMED_FLAT")
        self.assertEqual(res["manual_attention_items"], [])
        self.assertEqual(self.live_ids(), {"manual-sl"})

    def test_emergency_close_clears_leftovers_of_other_symbols(self):
        self.seed()
        self.add_live("sl-1")
        adapter = make_adapter(self.client)
        held = [{"symbol": "ETH-USDT-SWAP", "side": "long", "contracts": 1}]
        adapter.fetch_positions = MagicMock(side_effect=lambda sym=None: [] if adapter.close_position.called else held)
        res = self.close_all(adapter)
        self.assertEqual(res["closed_count"], 1)
        self.assertEqual(self.live_ids(), set())

    def test_emergency_close_reports_leftovers_it_cannot_clear(self):
        for age, stuck in ((20, set()), (600, {"sl-1"})):
            with self.subTest(age=age):
                self.tearDown()
                self.setUp()
                self.seed(age_seconds=age)
                self.add_live("sl-1")
                self.client.uncancellable = stuck
                res = self.close_all(make_adapter(self.client))
                self.assertEqual(len(res["manual_attention_items"]), 1)
                self.assertIn("人工核对", res["message"])

    def test_legacy_conditional_and_new_oco_together_cover_a_scaled_position(self):
        intent = self.seed()
        self.add_live("tp-1", leg="tp")
        self.add_live("sl-1")
        intent.requested_quantity = intent.filled_quantity = "3"
        self.db.commit()
        held = [{"symbol": SYMBOL, "side": "long", "contracts": 3}]
        adapter = make_adapter(self.client, held)
        self.assertFalse(order_service.verify_account_protection_coverage(self.db, scope=SCOPE, adapter=adapter)[0])
        self.assertEqual(order_service.reconcile_protection(self.db, intent, adapter), ProtectionState.PROTECTED)
        self.assertEqual([(p["ordType"], p["sz"]) for p in self.client.sent], [("oco", "1")])
        self.assertEqual(
            order_service.verify_account_protection_coverage(self.db, scope=SCOPE, adapter=adapter), (True, "")
        )
        order_service.reconcile_protection(self.db, intent, adapter)
        self.assertEqual(len(self.client.sent), 1)

    def test_legacy_close_is_recorded_when_cleanup_fails(self):
        from app import engine

        strategy = Strategy(name="L", enabled=True, prompt_template="t", symbols_json='["BTC-USDT-SWAP"]')
        self.db.add(strategy)
        self.db.commit()
        log = StrategyLog(strategy_id=strategy.id, symbol=SYMBOL)
        with patch.object(engine, "close_position", return_value={"id": "c-1", "average": 100.0}), \
             patch.object(engine, "cancel_position_tpsl", side_effect=ProtectionError("down")):
            engine._execute_close(
                self.db, strategy, SYMBOL, "long", [{"symbol": SYMBOL, "side": "long", "contracts": 2}], log
            )
        self.assertEqual(self.db.query(Trade).filter_by(action="close").count(), 1)
        self.assertIn("清理保护单失败", log.error_message)

    def test_ccxt_okx_implicit_methods_exist(self):
        client = ccxt.okx()
        for method_name in (
            "publicGetPublicInstruments",
            "privateGetAccountConfig",
            "privatePostAccountSetPositionMode",
            "privateGetTradeOrdersAlgoPending",
            "privatePostTradeOrderAlgo",
            "privatePostTradeCancelAlgos",
        ):
            self.assertTrue(callable(getattr(client, method_name, None)), f"ccxt.okx missing {method_name}")


if __name__ == "__main__":
    unittest.main()
