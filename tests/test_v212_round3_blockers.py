"""Reproducible offline tests for Round 3 Independent Review blockers (D1 same-price manual, D2 wrong-ID terminal, E1 pos=4 only 2 protected)."""

from __future__ import annotations

import os
import tempfile
import threading
import unittest
from decimal import Decimal

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from app.accounting.pnl_service import LedgerSyncStatus, record_ledger_sync_state
from app.adapters.base import ExchangeAdapter, MarketSpecs
from app.config import encrypt_value
from app.exceptions import OrderUnknownError
from app.execution.context import ExecutionContext, VenueCredentials, compute_account_id
from app.execution.order_service import order_service
from app.execution.order_state import OrderState, ProtectionState
from app.execution.result import ExecutionStatus
from app.execution.runner import execute_open_with_adapter
from app.models import Base, ExecutionIntent, ProtectionOrder, Strategy, StrategyLog, SystemConfig
from app.risk.account_limits import account_risk_coordinator
from app.risk.preflight import check_live_execution_gate, run_preflight_check
from app.time_utils import utc_now, utc_now_naive


class _Round3FakeAdapter(ExchangeAdapter):
    exchange_name = "okx"

    def __init__(self, ctx, creds):
        super().__init__(ctx, creds)
        self.lock = threading.Lock()
        self.positions: list[dict] = [{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 2.0}]
        self.protection_orders: list[dict] = []
        self.place_order_calls: list[dict] = []
        self.place_tp_sl_calls: list[dict] = []
        self.single_protection_calls: list[dict] = []
        self.fetch_order_map: dict[str, dict] = {}
        self.default_fetch_order: dict = {"id": "ord-main-1", "status": "closed", "filled": 2.0, "amount": 2.0, "average": 100.0}
        self.next_tp_sl_behavior = "both_ok"
        self._seq = 0

    def fetch_balance(self):
        return {"total": {"USDT": 10000.0}, "free": {"USDT": 10000.0}}

    def fetch_positions(self, symbol=None):
        with self.lock:
            return [dict(p) for p in self.positions]

    def fetch_open_orders(self, symbol=None):
        return []

    def fetch_order(self, order_id, symbol, *, client_order_id=""):
        if order_id in self.fetch_order_map:
            return dict(self.fetch_order_map[order_id])
        return dict(self.default_fetch_order)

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
            self.place_order_calls.append({"symbol": symbol, "side": side, "amount": amount})
        return {"id": f"ord-new-{self._seq}", "status": "closed", "filled": float(amount), "amount": float(amount), "average": 100.0}

    def close_position(self, symbol, side, amount, *, client_order_id=""):
        return {"id": "c1", "status": "closed", "filled": float(amount)}

    def fetch_protection_orders(self, symbol, side):
        with self.lock:
            return [dict(o) for o in self.protection_orders]

    def place_tp_sl(self, symbol, side, size, tp_price, sl_price, *, tp_client_order_id="", sl_client_order_id=""):
        with self.lock:
            self._seq += 1
            n = self._seq
            self.place_tp_sl_calls.append({
                "size": size, "tp": tp_price, "sl": sl_price,
                "tp_cid": tp_client_order_id, "sl_cid": sl_client_order_id,
            })
            if self.next_tp_sl_behavior == "timeout_accepted":
                self.protection_orders.append({
                    "order_id": f"tp-acc-{n}", "client_order_id": tp_client_order_id,
                    "leg": "tp", "quantity": size, "trigger_price": str(tp_price), "status": "active",
                })
                self.protection_orders.append({
                    "order_id": f"sl-acc-{n}", "client_order_id": sl_client_order_id,
                    "leg": "sl", "quantity": size, "trigger_price": str(sl_price), "status": "active",
                })
                raise OrderUnknownError("timeout after exchange accepted TP/SL")
            tp_id, sl_id = f"tp-{n}", f"sl-{n}"
            self.protection_orders.append({
                "order_id": tp_id, "client_order_id": tp_client_order_id,
                "leg": "tp", "quantity": size, "trigger_price": str(tp_price), "status": "active",
            })
            self.protection_orders.append({
                "order_id": sl_id, "client_order_id": sl_client_order_id,
                "leg": "sl", "quantity": size, "trigger_price": str(sl_price), "status": "active",
            })
            return {"tp_order_id": tp_id, "sl_order_id": sl_id, "errors": []}

    def place_single_protection(self, symbol, side, leg, size, trigger_price, *, client_order_id=""):
        with self.lock:
            self._seq += 1
            n = self._seq
            self.single_protection_calls.append({"leg": leg, "size": size, "cid": client_order_id})
            oid = f"{leg}-s-{n}"
            self.protection_orders.append({
                "order_id": oid, "client_order_id": client_order_id, "leg": leg,
                "quantity": size, "trigger_price": str(trigger_price), "status": "active",
            })
            return {"order_id": oid, "status": "active", "error": ""}

    def cancel_position_tpsl(self, symbol, side):
        return 0

    def cancel_open_orders(self, symbol=None, *, entry_only=False):
        return 0


class Round3BlockerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "round3.db")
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

        db = self.Session()
        db.add(SystemConfig(
            id=1,
            okx_simulated=False,
            okx_api_key_enc=encrypt_value("okx-live-k"),
            okx_secret_key_enc=encrypt_value("okx-live-s"),
            okx_passphrase_enc=encrypt_value("okx-live-p"),
        ))
        self.strat = Strategy(
            name="R3Live", enabled=True, exchange="okx", execution_environment="live",
            live_enabled=True, prompt_template="t", symbols_json='["BTC-USDT-SWAP"]',
            position_usdt=600.0, leverage=2, max_daily_loss_pct=5.0,
        )
        db.add(self.strat)
        db.commit()
        self.strat_id = self.strat.id
        self.live_acct = compute_account_id("okx", "live", "okx-live-k")
        record_ledger_sync_state(
            db, exchange="okx", environment="live", account_id=self.live_acct,
            status=LedgerSyncStatus.OK, success_at=utc_now_naive(), is_complete=True,
        )
        db.close()

        self.ctx = ExecutionContext("okx", "live", self.live_acct, self.strat_id, "ex-r3", "v1", utc_now())
        self.creds = VenueCredentials("okx", "live", "okx-live-k", "okx-live-s", "okx-live-p", "", self.live_acct, "v1")

    def tearDown(self):
        account_risk_coordinator.clear_all()
        self.engine.dispose()
        self._tmp.cleanup()

    def _seed_intent(self, db, intent_id: str, filled: str = "2", prot: str = "PENDING") -> ExecutionIntent:
        intent = ExecutionIntent(
            intent_id=intent_id, idempotency_key=f"idem-{intent_id}", client_order_id=f"jx{intent_id}"[:32],
            exchange="okx", environment="live", account_id=self.live_acct, strategy_id=self.strat_id,
            symbol="BTC-USDT-SWAP", action="open_long", side="long",
            order_state=OrderState.FILLED.value, protection_state=prot,
            requested_quantity=filled, filled_quantity=filled, protected_quantity="0",
            tp_protected_quantity="0", sl_protected_quantity="0",
            planned_price="100", tp_price="110", sl_price="95", exchange_order_id=f"ord-{intent_id}",
        )
        db.add(intent)
        db.commit()
        db.refresh(intent)
        return intent

    # ── Blocker 1 (D1): Same-price & same-qty manual order MUST NOT be adopted ──

    def test_blocker1_same_price_manual_order_not_adopted_and_blocks_gate(self):
        db = self.Session()
        ad = _Round3FakeAdapter(self.ctx, self.creds)
        ad.next_tp_sl_behavior = "timeout_accepted"
        intent = self._seed_intent(db, "r3-d1")

        st1 = order_service.attach_protection(db, intent, ad, size=Decimal("2"), tp_price=Decimal("110"), sl_price=Decimal("95"))
        self.assertEqual(st1, ProtectionState.UNKNOWN)

        # Replace exchange snapshot with manual orders that have EXACT SAME trigger prices (110/95) and qty (2),
        # but manual order_ids and manual client_order_ids ("usertp"/"usersl")!
        ad.protection_orders = [
            {"order_id": "manualtp", "client_order_id": "usertp", "leg": "tp", "quantity": Decimal("2"), "trigger_price": "110", "status": "active"},
            {"order_id": "manualsl", "client_order_id": "usersl", "leg": "sl", "quantity": Decimal("2"), "trigger_price": "95", "status": "active"},
        ]
        st2 = order_service.reconcile_protection(db, intent, ad)
        self.assertEqual(st2, ProtectionState.UNKNOWN, "Same-price manual order MUST NOT be adopted without verifiable identity!")
        db.refresh(intent)
        self.assertNotEqual(intent.tp_order_id, "manualtp")
        self.assertNotEqual(intent.sl_order_id, "manualsl")
        self.assertEqual(len(ad.place_tp_sl_calls), 1, "MUST NOT blindly resubmit while UNKNOWN!")

        # Live gate MUST reject even with trusted ledger!
        strat = db.query(Strategy).filter(Strategy.id == self.strat_id).one()
        ok, _ = check_live_execution_gate(db, strategy=strat, context=self.ctx, require_credentials=True)
        self.assertFalse(ok, "Live gate MUST block when protection is UNKNOWN!")
        db.close()

    # ── Blocker 2 (D2): Wrong-ID terminal fetch_order response MUST NOT cause duplicate submission ──

    def test_blocker2_wrong_order_id_terminal_fetch_order_blocks_instead_of_duplicating(self):
        db = self.Session()
        ad = _Round3FakeAdapter(self.ctx, self.creds)
        intent = self._seed_intent(db, "r3-d2")

        st1 = order_service.attach_protection(db, intent, ad, size=Decimal("2"), tp_price=Decimal("110"), sl_price=Decimal("95"))
        self.assertEqual(st1, ProtectionState.PROTECTED)
        orig_orders = list(ad.protection_orders)
        self.assertEqual(len(orig_orders), 2)

        # List temporarily returns empty, AND fetch_order returns a DIFFERENT order ID ("ord-main-1", status="closed")!
        ad.protection_orders = []
        ad.default_fetch_order = {"id": "ord-main-1", "status": "closed", "filled": 2.0, "amount": 2.0}
        st2 = order_service.reconcile_protection(db, intent, ad)
        self.assertEqual(st2, ProtectionState.UNKNOWN, "Wrong-ID closed response from fetch_order MUST NOT confirm cancellation!")
        self.assertEqual(len(ad.place_tp_sl_calls), 1, "MUST NOT duplicate TP/SL from 2 to 4!")
        self.assertEqual(len(ad.single_protection_calls), 0)

        # Live gate MUST reject while UNKNOWN
        strat = db.query(Strategy).filter(Strategy.id == self.strat_id).one()
        ok, _ = check_live_execution_gate(db, strategy=strat, context=self.ctx, require_credentials=True)
        self.assertFalse(ok)
        db.close()

    # ── Blocker 3 (E1): Position=4 with only 2 protected MUST be caught by recovery, restart & live gate ──

    def test_blocker3_position_4_only_2_protected_blocked_across_recovery_restart_and_live_gate(self):
        db = self.Session()
        ad = _Round3FakeAdapter(self.ctx, self.creds)
        ad.positions = [{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 2.0}]

        # 1. Old intent opens 2 and is fully PROTECTED
        old_intent = self._seed_intent(db, "r3-e1-old", filled="2", prot=ProtectionState.PENDING.value)
        st_old = order_service.attach_protection(db, old_intent, ad, size=Decimal("2"), tp_price=Decimal("110"), sl_price=Decimal("95"))
        self.assertEqual(st_old, ProtectionState.PROTECTED)
        self.assertEqual(len(ad.protection_orders), 2)

        # 2. Old protection orders disappear on exchange while position grows to 4 and new intent fills 2!
        ad.protection_orders = []
        ad.positions = [{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 4.0}]
        ad.fetch_order_map["ord-r3-e1-new"] = {"id": "ord-r3-e1-new", "status": "closed", "filled": 2.0, "amount": 2.0, "average": 100.0}
        # Note: fetch_order for old disappeared tp-1/sl-1 does NOT confirm canceled (returns open/unknown or wrong id)
        new_intent = self._seed_intent(db, "r3-e1-new", filled="2", prot=ProtectionState.PENDING.value)

        # 3. Run recover_unfinished_intents -> MUST detect that total position=4 only has 2 protected on exchange!
        order_service.recover_unfinished_intents(db, lambda *_: ad)

        # Account MUST be blocked AND live gate MUST reject even with trusted ledger!
        strat = db.query(Strategy).filter(Strategy.id == self.strat_id).one()
        ok_before_restart, reason1 = check_live_execution_gate(db, strategy=strat, context=self.ctx, require_credentials=True)
        self.assertFalse(ok_before_restart, f"Live gate MUST block when pos=4 only has 2 protected! Got ok=True")

        # 4. Simulate process RESTART (wipe in-memory account_risk_coordinator) -> live gate MUST STILL block from persisted state!
        account_risk_coordinator.clear_all()
        ok_after_restart, reason2 = check_live_execution_gate(db, strategy=strat, context=self.ctx, require_credentials=True)
        self.assertFalse(ok_after_restart, "Live gate MUST STILL block after restart when old PROTECTED intent lost protection!")

        # 5. Live preflight & execute_open_with_adapter MUST also block!
        pf = run_preflight_check(db, exchange="okx", environment="live", strategy=strat, adapter_override=ad)
        self.assertFalse(pf["can_enable_live"], "Preflight MUST block when live position=4 only has 2 protected!")

        log = StrategyLog(strategy_id=strat.id, symbol="BTC-USDT-SWAP")
        res_open = execute_open_with_adapter(
            db, context=self.ctx, adapter=ad, strategy=strat,
            symbol="BTC-USDT-SWAP", side="long", current_price=100.0, equity=10000.0,
            live_positions=[], log=log, ai_tp_price=110.0, ai_sl_price=95.0,
            confidence=90, signal_candle_ts=1700090001,
        )
        self.assertEqual(res_open.status, ExecutionStatus.RISK_REJECTED)
        self.assertEqual(len(ad.place_order_calls), 0)
        db.close()

    def test_blocker3_all_protected_intent_loses_exchange_orders_caught_by_recovery_and_gate(self):
        db = self.Session()
        ad = _Round3FakeAdapter(self.ctx, self.creds)
        ad.positions = [{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 2.0}]

        intent = self._seed_intent(db, "r3-e1-solo", filled="2", prot=ProtectionState.PENDING.value)
        st = order_service.attach_protection(db, intent, ad, size=Decimal("2"), tp_price=Decimal("110"), sl_price=Decimal("95"))
        self.assertEqual(st, ProtectionState.PROTECTED)

        # Exchange protection orders vanish while position=2 remains open, with NO unfinished intents!
        ad.protection_orders = []
        order_service.recover_unfinished_intents(db, lambda *_: ad)

        strat = db.query(Strategy).filter(Strategy.id == self.strat_id).one()
        ok, _ = check_live_execution_gate(db, strategy=strat, context=self.ctx, require_credentials=True)
        self.assertFalse(ok, "Even when NO unfinished intents exist, vanished protection on open pos=2 MUST block live gate!")
        db.close()


if __name__ == "__main__":
    unittest.main()
