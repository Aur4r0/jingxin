"""v2.1.2 P1-01 tests: Independent TP/SL multi-order tracking, gap-only recovery, unknown blocking, concurrency."""

from __future__ import annotations

import os
import tempfile
import threading
import unittest
from decimal import Decimal
from unittest.mock import patch

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from app.adapters.base import ExchangeAdapter, MarketSpecs
from app.adapters.factory import clear_adapter_factory_overrides, register_adapter_factory_override
from app.config import encrypt_value
from app.exceptions import ExchangeConnectionError, OrderUnknownError
from app.execution.context import ExecutionContext, VenueCredentials, compute_account_id
from app.execution.order_service import order_service
from app.execution.order_state import OrderState, ProtectionState
from app.execution.result import ExecutionStatus
from app.execution.runner import execute_open_with_adapter
from app.models import Base, ExecutionIntent, ProtectionOrder, Strategy, StrategyLog, SystemConfig
from app.risk.account_limits import account_risk_coordinator
from app.risk.preflight import check_live_execution_gate, run_preflight_check
from app.time_utils import utc_now


class _StatefulTpSlFakeAdapter(ExchangeAdapter):
    """Stateful fake exchange tracking live positions and active TP/SL protection orders."""

    exchange_name = "okx"

    def __init__(self, ctx, creds):
        super().__init__(ctx, creds)
        self.lock = threading.Lock()
        self.positions: list[dict] = [{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 2.0}]
        self.protection_orders: list[dict] = []
        self.place_order_calls: list[dict] = []
        self.place_tp_sl_calls: list[dict] = []
        self.single_protection_calls: list[dict] = []
        self.fetch_order_result: dict = {
            "id": "ord-1", "status": "closed", "filled": 2.0, "amount": 2.0, "average": 100.0, "fee": {"cost": 0.05},
        }
        self.next_tp_sl_behavior = "both_ok"  # both_ok | tp_only | sl_only | both_fail | timeout_accepted | timeout_unaccepted
        self.next_single_behavior = "ok"      # ok | fail | timeout_accepted | timeout_unaccepted
        self.fail_fetch_positions = False
        self.fail_fetch_protection_orders = False
        self._seq = 0
        self.on_single_hook = None

    def fetch_balance(self):
        return {"total": {"USDT": 10000.0}, "free": {"USDT": 10000.0}}

    def fetch_positions(self, symbol=None):
        if self.fail_fetch_positions:
            raise ExchangeConnectionError("positions query timeout")
        with self.lock:
            return [dict(p) for p in self.positions]

    def fetch_open_orders(self, symbol=None):
        return []

    def fetch_order(self, order_id, symbol, *, client_order_id=""):
        return dict(self.fetch_order_result)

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
        with self.lock:
            self._seq += 1
            oid = f"ord-{self._seq}"
            self.place_order_calls.append({"symbol": symbol, "side": side, "amount": amount})
            self.positions.append({"symbol": symbol, "side": side, "contracts": float(amount)})
        return {"id": oid, "status": "closed", "filled": float(amount), "amount": float(amount), "average": 100.0}

    def close_position(self, symbol, side, amount, *, client_order_id=""):
        return {"id": "c1", "status": "closed", "filled": float(amount)}

    def fetch_protection_orders(self, symbol, side):
        if self.fail_fetch_protection_orders:
            raise ExchangeConnectionError("protection orders query timeout")
        with self.lock:
            return [dict(o) for o in self.protection_orders]

    def place_tp_sl(self, symbol, side, size, tp_price, sl_price, *, tp_client_order_id="", sl_client_order_id=""):
        with self.lock:
            self._seq += 1
            n = self._seq
            self.place_tp_sl_calls.append({"size": size, "tp": tp_price, "sl": sl_price})
            beh = self.next_tp_sl_behavior
            if beh == "both_ok":
                tp_id, sl_id = f"tp-{n}", f"sl-{n}"
                self.protection_orders.append({"order_id": tp_id, "client_order_id": tp_client_order_id, "leg": "tp", "quantity": size, "trigger_price": str(tp_price), "status": "active"})
                self.protection_orders.append({"order_id": sl_id, "client_order_id": sl_client_order_id, "leg": "sl", "quantity": size, "trigger_price": str(sl_price), "status": "active"})
                return {"tp_order_id": tp_id, "sl_order_id": sl_id, "errors": []}
            if beh == "tp_only":
                tp_id = f"tp-{n}"
                self.protection_orders.append({"order_id": tp_id, "client_order_id": tp_client_order_id, "leg": "tp", "quantity": size, "trigger_price": str(tp_price), "status": "active"})
                return {"tp_order_id": tp_id, "sl_order_id": "", "errors": ["SL rejected"]}
            if beh == "sl_only":
                sl_id = f"sl-{n}"
                self.protection_orders.append({"order_id": sl_id, "client_order_id": sl_client_order_id, "leg": "sl", "quantity": size, "trigger_price": str(sl_price), "status": "active"})
                return {"tp_order_id": "", "sl_order_id": sl_id, "errors": ["TP rejected"]}
            if beh == "both_fail":
                return {"tp_order_id": "", "sl_order_id": "", "errors": ["TP failed", "SL failed"]}
            if beh == "timeout_accepted":
                # Exchange actually accepted both orders with verifiable client_order_ids, but response timed out!
                self.protection_orders.append({"order_id": f"tp-acc-{n}", "client_order_id": tp_client_order_id, "leg": "tp", "quantity": size, "trigger_price": str(tp_price), "status": "active"})
                self.protection_orders.append({"order_id": f"sl-acc-{n}", "client_order_id": sl_client_order_id, "leg": "sl", "quantity": size, "trigger_price": str(sl_price), "status": "active"})
                raise OrderUnknownError("timeout after exchange accepted TP/SL")
            if beh == "timeout_unaccepted":
                raise OrderUnknownError("timeout before exchange accepted TP/SL")
            return {"tp_order_id": "", "sl_order_id": "", "errors": ["unknown behavior"]}

    def place_single_protection(self, symbol, side, leg, size, trigger_price, *, client_order_id=""):
        if self.on_single_hook:
            self.on_single_hook(leg, size)
        with self.lock:
            self._seq += 1
            n = self._seq
            self.single_protection_calls.append({"leg": leg, "size": size, "price": trigger_price, "cid": client_order_id})
            beh = self.next_single_behavior
            if beh == "ok":
                oid = f"{leg}-single-{n}"
                self.protection_orders.append({
                    "order_id": oid, "client_order_id": client_order_id, "leg": leg,
                    "quantity": size, "trigger_price": str(trigger_price), "status": "active",
                })
                return {"order_id": oid, "status": "active", "error": ""}
            if beh == "timeout_accepted":
                oid = f"{leg}-acc-{n}"
                self.protection_orders.append({
                    "order_id": oid, "client_order_id": client_order_id, "leg": leg,
                    "quantity": size, "trigger_price": str(trigger_price), "status": "active",
                })
                raise OrderUnknownError(f"{leg} timeout but accepted on exchange")
            if beh == "timeout_unaccepted":
                raise OrderUnknownError(f"{leg} timeout and not accepted")
            return {"order_id": "", "status": "failed", "error": f"{leg} rejected"}

    def cancel_position_tpsl(self, symbol, side):
        return 0

    def cancel_open_orders(self, symbol=None, *, entry_only=False):
        return 0


class TpSlRecoveryP101Tests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "p101.db")
        self.engine = create_engine(
            f"sqlite:///{self.db_path}",
            connect_args={"check_same_thread": False, "timeout": 15},
        )

        @event.listens_for(self.engine, "connect")
        def _pragma(dbapi_conn, _rec):
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA busy_timeout=10000")
            cur.close()

        Base.metadata.create_all(bind=self.engine)
        self.Session = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        account_risk_coordinator.clear_all()
        clear_adapter_factory_overrides()

        db = self.Session()
        db.add(SystemConfig(
            id=1,
            okx_simulated=True,
            okx_sim_api_key_enc=encrypt_value("okx-sim-k"),
            okx_sim_secret_key_enc=encrypt_value("okx-sim-s"),
            okx_sim_passphrase_enc=encrypt_value("okx-sim-p"),
            okx_api_key_enc=encrypt_value("okx-live-k"),
            okx_secret_key_enc=encrypt_value("okx-live-s"),
            okx_passphrase_enc=encrypt_value("okx-live-p"),
        ))
        self.strat = Strategy(
            name="P101-Live", enabled=True, exchange="okx", execution_environment="live",
            live_enabled=True, prompt_template="t", symbols_json='["BTC-USDT-SWAP"]',
            position_usdt=200.0, leverage=2,
        )
        db.add(self.strat)
        db.commit()
        self.strat_id = self.strat.id
        db.close()

        self.live_acct = compute_account_id("okx", "live", "okx-live-k")
        self.ctx = ExecutionContext("okx", "live", self.live_acct, self.strat_id, "ex-p101", "v1", utc_now())
        self.creds = VenueCredentials("okx", "live", "okx-live-k", "okx-live-s", "okx-live-p", "", self.live_acct, "v1")

    def tearDown(self):
        clear_adapter_factory_overrides()
        account_risk_coordinator.clear_all()
        self.engine.dispose()
        self._tmp.cleanup()

    def _seed_intent(self, db, *, intent_id: str = "int-1", filled: str = "2", state: str = "FILLED", prot: str = "PENDING") -> ExecutionIntent:
        intent = ExecutionIntent(
            intent_id=intent_id,
            idempotency_key=f"idem-{intent_id}",
            client_order_id=f"jx{intent_id}"[:32],
            exchange="okx",
            environment="live",
            account_id=self.live_acct,
            strategy_id=self.strat_id,
            symbol="BTC-USDT-SWAP",
            action="open_long",
            side="long",
            order_state=state,
            protection_state=prot,
            requested_quantity=filled,
            filled_quantity=filled,
            protected_quantity="0",
            tp_protected_quantity="0",
            sl_protected_quantity="0",
            planned_price="100",
            tp_price="110",
            sl_price="95",
            exchange_order_id="ord-1",
        )
        db.add(intent)
        db.commit()
        db.refresh(intent)
        return intent

    def test_01_tp_only_success_recovery_fills_sl_only_and_preserves_historical_tp_id(self):
        db = self.Session()
        ad = _StatefulTpSlFakeAdapter(self.ctx, self.creds)
        ad.next_tp_sl_behavior = "tp_only"
        intent = self._seed_intent(db, intent_id="int-tp-only")

        st1 = order_service.attach_protection(db, intent, ad, size=Decimal("2"), tp_price=Decimal("110"), sl_price=Decimal("95"))
        self.assertEqual(st1, ProtectionState.PARTIAL)
        orig_tp_id = intent.tp_order_id
        self.assertTrue(orig_tp_id)
        self.assertEqual(intent.sl_order_id, "")
        self.assertEqual(Decimal(intent.tp_protected_quantity), Decimal("2"))
        self.assertEqual(Decimal(intent.sl_protected_quantity), Decimal("0"))
        self.assertEqual(Decimal(intent.protected_quantity), Decimal("0"))

        # Recovery MUST place ONLY SL via place_single_protection (NOT place_tp_sl again!)
        reports = order_service.recover_unfinished_intents(db, lambda *_: ad)
        self.assertEqual(reports[0]["protection_state"], ProtectionState.PROTECTED.value)
        self.assertEqual(len(ad.place_tp_sl_calls), 1)
        self.assertEqual(len(ad.single_protection_calls), 1)
        self.assertEqual(ad.single_protection_calls[0]["leg"], "sl")
        self.assertEqual(ad.single_protection_calls[0]["size"], Decimal("2"))
        db.refresh(intent)
        self.assertEqual(intent.tp_order_id, orig_tp_id)  # Historical TP ID preserved!
        self.assertTrue(intent.sl_order_id)
        self.assertEqual(Decimal(intent.protected_quantity), Decimal("2"))
        db.close()

    def test_02_sl_only_success_recovery_fills_tp_only_and_preserves_historical_sl_id(self):
        db = self.Session()
        ad = _StatefulTpSlFakeAdapter(self.ctx, self.creds)
        ad.next_tp_sl_behavior = "sl_only"
        intent = self._seed_intent(db, intent_id="int-sl-only")

        st1 = order_service.attach_protection(db, intent, ad, size=Decimal("2"), tp_price=Decimal("110"), sl_price=Decimal("95"))
        self.assertEqual(st1, ProtectionState.PARTIAL)
        orig_sl_id = intent.sl_order_id
        self.assertTrue(orig_sl_id)
        self.assertEqual(intent.tp_order_id, "")

        reports = order_service.recover_unfinished_intents(db, lambda *_: ad)
        self.assertEqual(reports[0]["protection_state"], ProtectionState.PROTECTED.value)
        self.assertEqual(len(ad.place_tp_sl_calls), 1)
        self.assertEqual(len(ad.single_protection_calls), 1)
        self.assertEqual(ad.single_protection_calls[0]["leg"], "tp")
        db.refresh(intent)
        self.assertEqual(intent.sl_order_id, orig_sl_id)
        self.assertTrue(intent.tp_order_id)
        db.close()

    def test_03_both_failed_then_recovered_and_both_already_exist_places_zero(self):
        db = self.Session()
        ad = _StatefulTpSlFakeAdapter(self.ctx, self.creds)
        ad.next_tp_sl_behavior = "both_fail"
        intent = self._seed_intent(db, intent_id="int-both-fail")

        st1 = order_service.attach_protection(db, intent, ad, size=Decimal("2"), tp_price=Decimal("110"), sl_price=Decimal("95"))
        self.assertEqual(st1, ProtectionState.UNPROTECTED)

        # Still failing on recovery -> account MUST be recovery-blocked & live gate MUST reject!
        order_service.recover_unfinished_intents(db, lambda *_: ad)
        blocked, _ = account_risk_coordinator.is_account_recovery_blocked(self.ctx.account_scope_key)
        self.assertTrue(blocked)
        strat = db.query(Strategy).filter(Strategy.id == self.strat_id).one()
        live_ok, _ = check_live_execution_gate(db, strategy=strat, context=self.ctx, require_credentials=False)
        self.assertFalse(live_ok)

        # Now exchange accepts both -> recovery succeeds & clears account block + live gate!
        ad.next_tp_sl_behavior = "both_ok"
        reports = order_service.recover_unfinished_intents(db, lambda *_: ad)
        self.assertEqual(reports[0]["protection_state"], ProtectionState.PROTECTED.value)
        blocked2, _ = account_risk_coordinator.is_account_recovery_blocked(self.ctx.account_scope_key)
        self.assertFalse(blocked2)

        # Both already exist on exchange (unclaimed by any other intent) -> adopts them & places ZERO new orders!
        ad2 = _StatefulTpSlFakeAdapter(self.ctx, self.creds)
        ad2.positions = [{"symbol": "ETH-USDT-SWAP", "side": "long", "contracts": 2.0}]
        ad2.protection_orders = [
            {"order_id": "eth-tp-exist", "leg": "tp", "quantity": Decimal("2"), "trigger_price": "110", "status": "active"},
            {"order_id": "eth-sl-exist", "leg": "sl", "quantity": Decimal("2"), "trigger_price": "95", "status": "active"},
        ]
        intent2 = self._seed_intent(db, intent_id="int-already-exist")
        intent2.symbol = "ETH-USDT-SWAP"
        intent2.tp_order_id = "eth-tp-exist"
        intent2.sl_order_id = "eth-sl-exist"
        db.commit()
        st_ex = order_service.reconcile_protection(db, intent2, ad2)
        self.assertEqual(st_ex, ProtectionState.PROTECTED)
        self.assertEqual(len(ad2.place_tp_sl_calls), 0)
        self.assertEqual(len(ad2.single_protection_calls), 0)
        db.close()

    def test_04_multi_orders_partial_fill_and_100_idempotent_recoveries(self):
        db = self.Session()
        ad = _StatefulTpSlFakeAdapter(self.ctx, self.creds)
        ad.positions = [{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 3.0}]
        ad.fetch_order_result = {"id": "ord-1", "status": "open", "filled": 1.0, "amount": 3.0, "average": 100.0}
        intent = self._seed_intent(db, intent_id="int-multi", filled="1", state=OrderState.PARTIALLY_FILLED.value)

        # First partial fill 1.0 protected
        st1 = order_service.attach_protection(db, intent, ad, size=Decimal("1"), tp_price=Decimal("110"), sl_price=Decimal("95"))
        self.assertEqual(st1, ProtectionState.PROTECTED)
        first_tp = intent.tp_order_id
        first_sl = intent.sl_order_id

        # Second partial fill brings total filled to 3.0 -> recovery tops up ONLY delta 2.0!
        ad.fetch_order_result = {"id": "ord-1", "status": "closed", "filled": 3.0, "amount": 3.0, "average": 100.0}
        reports = order_service.recover_unfinished_intents(db, lambda *_: ad)
        self.assertEqual(reports[0]["protection_state"], ProtectionState.PROTECTED.value)
        self.assertEqual(len(ad.place_tp_sl_calls), 2)
        self.assertEqual(ad.place_tp_sl_calls[1]["size"], Decimal("2"))

        db.refresh(intent)
        # Historical IDs preserved; 2 TP + 2 SL rows in protection_orders!
        self.assertEqual(intent.tp_order_id, first_tp)
        self.assertEqual(intent.sl_order_id, first_sl)
        pos_rows = db.query(ProtectionOrder).filter_by(intent_id="int-multi", status="ACTIVE").all()
        self.assertEqual(len([r for r in pos_rows if r.leg == "tp"]), 2)
        self.assertEqual(len([r for r in pos_rows if r.leg == "sl"]), 2)

        # Run recovery 100 consecutive times -> ZERO additional orders!
        for _ in range(100):
            order_service.reconcile_protection(db, intent, ad)
        self.assertEqual(len(ad.place_tp_sl_calls), 2)
        self.assertEqual(len(ad.single_protection_calls), 0)
        db.close()

    def test_05_timeout_but_accepted_and_unknown_state_blocking_live_gate(self):
        db = self.Session()
        ad = _StatefulTpSlFakeAdapter(self.ctx, self.creds)
        ad.next_tp_sl_behavior = "timeout_accepted"
        intent = self._seed_intent(db, intent_id="int-timeout-acc")

        st1 = order_service.attach_protection(db, intent, ad, size=Decimal("2"), tp_price=Decimal("110"), sl_price=Decimal("95"))
        self.assertEqual(st1, ProtectionState.UNKNOWN)

        # Live gate & preflight MUST block while protection is UNKNOWN!
        strat = db.query(Strategy).filter(Strategy.id == self.strat_id).one()
        live_ok, _ = check_live_execution_gate(db, strategy=strat, context=self.ctx, require_credentials=False)
        self.assertFalse(live_ok)
        pf = run_preflight_check(db, exchange="okx", environment="live", strategy=strat, adapter_override=ad)
        unprot_item = [i for i in pf["items"] if i["key"] == "unprotected_positions"][0]
        self.assertFalse(unprot_item["passed"])

        # Simulate restart + exchange query failure -> stays UNKNOWN and blocks account recovery!
        account_risk_coordinator.clear_all()
        ad.fail_fetch_protection_orders = True
        order_service.recover_unfinished_intents(db, lambda *_: ad)
        blocked, _ = account_risk_coordinator.is_account_recovery_blocked(self.ctx.account_scope_key)
        self.assertTrue(blocked)

        # Exchange recovers -> finds the timeout-but-accepted orders -> adopts them with ZERO duplicates!
        ad.fail_fetch_protection_orders = False
        before_tpsl = len(ad.place_tp_sl_calls)
        before_single = len(ad.single_protection_calls)
        reports = order_service.recover_unfinished_intents(db, lambda *_: ad)
        self.assertEqual(reports[0]["protection_state"], ProtectionState.PROTECTED.value)
        self.assertEqual(len(ad.place_tp_sl_calls), before_tpsl)
        self.assertEqual(len(ad.single_protection_calls), before_single)
        blocked2, _ = account_risk_coordinator.is_account_recovery_blocked(self.ctx.account_scope_key)
        self.assertFalse(blocked2)
        db.close()

    def test_06_position_reduced_or_closed_before_recovery(self):
        db = self.Session()
        ad = _StatefulTpSlFakeAdapter(self.ctx, self.creds)
        # Position already closed on exchange!
        ad.positions = []
        intent_closed = self._seed_intent(db, intent_id="int-closed", filled="2", prot=ProtectionState.UNPROTECTED.value)
        st_closed = order_service.reconcile_protection(db, intent_closed, ad)
        self.assertEqual(st_closed, ProtectionState.CANCELLED)
        self.assertEqual(len(ad.place_tp_sl_calls), 0)
        self.assertEqual(len(ad.single_protection_calls), 0)

        # Position reduced from 2.0 to 0.7 -> fill gap ONLY for 0.7!
        ad.positions = [{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 0.7}]
        intent_red = self._seed_intent(db, intent_id="int-reduced", filled="2", prot=ProtectionState.UNPROTECTED.value)
        st_red = order_service.reconcile_protection(db, intent_red, ad)
        self.assertEqual(st_red, ProtectionState.PROTECTED)
        self.assertEqual(len(ad.place_tp_sl_calls), 1)
        self.assertEqual(ad.place_tp_sl_calls[0]["size"], Decimal("0.7"))
        db.close()

    def test_07_concurrent_recovery_and_normal_execution_serialized_without_duplicates(self):
        from app.engine import reconcile_unfinished_intents_job

        db0 = self.Session()
        ad = _StatefulTpSlFakeAdapter(self.ctx, self.creds)
        ad.next_tp_sl_behavior = "tp_only"
        intent = self._seed_intent(db0, intent_id="int-conc", filled="2", prot=ProtectionState.PENDING.value)
        # Initial open succeeded TP only, SL failed
        order_service.attach_protection(db0, intent, ad, size=Decimal("2"), tp_price=Decimal("110"), sl_price=Decimal("95"))
        db0.close()

        register_adapter_factory_override("okx", lambda ctx, creds, pub=False: ad)

        barrier = threading.Barrier(2)
        errors: list[BaseException] = []
        normal_results: list[ExecutionStatus] = []

        def run_recovery():
            try:
                barrier.wait(timeout=5.0)
                with patch("app.engine.SessionLocal", self.Session):
                    reconcile_unfinished_intents_job()
            except BaseException as exc:
                errors.append(exc)
                barrier.abort()

        def run_normal_open():
            db = self.Session()
            try:
                strat = db.query(Strategy).filter(Strategy.id == self.strat_id).one()
                log = StrategyLog(strategy_id=strat.id, symbol="BTC-USDT-SWAP")
                barrier.wait(timeout=5.0)
                res = execute_open_with_adapter(
                    db, context=self.ctx, adapter=ad, strategy=strat,
                    symbol="BTC-USDT-SWAP", side="long", current_price=100.0, equity=10000.0,
                    live_positions=[], log=log, ai_tp_price=110.0, ai_sl_price=95.0,
                    confidence=90, signal_candle_ts=1700099999,
                    ledger_sync_confirmed=True,
                )
                normal_results.append(res.status)
            except BaseException as exc:
                errors.append(exc)
                barrier.abort()
            finally:
                db.close()

        t1 = threading.Thread(target=run_recovery)
        t2 = threading.Thread(target=run_normal_open)
        t1.start()
        t2.start()
        t1.join(timeout=10.0)
        t2.join(timeout=10.0)

        self.assertFalse(t1.is_alive())
        self.assertFalse(t2.is_alive())
        self.assertEqual(errors, [], f"Concurrent threads raised: {errors}")
        self.assertEqual(len(normal_results), 1)
        self.assertEqual(normal_results[0], ExecutionStatus.RISK_REJECTED)
        self.assertEqual(len(ad.place_order_calls), 0)
        # SL gap filled at most once for int-conc (no duplicate SL!)
        self.assertEqual(len(ad.single_protection_calls), 1)
        self.assertEqual(ad.single_protection_calls[0]["leg"], "sl")

        db = self.Session()
        refreshed = db.query(ExecutionIntent).filter_by(intent_id="int-conc").one()
        self.assertEqual(refreshed.protection_state, ProtectionState.PROTECTED.value)
        db.close()


if __name__ == "__main__":
    unittest.main()
