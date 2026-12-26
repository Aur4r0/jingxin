"""Reproducible offline tests for Round 2 Independent Review counterexamples (A, D, E) and B/C regression."""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime
from decimal import Decimal
from unittest.mock import MagicMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.accounting.pnl_service import (
    LedgerSyncStatus,
    get_scoped_ledger_sync_state,
    record_ledger_sync_state,
)
from app.adapters.base import ExchangeAdapter, MarketSpecs
from app.adapters.binance import BinanceAdapter
from app.adapters.bybit import BybitAdapter
from app.adapters.factory import clear_adapter_factory_overrides, register_adapter_factory_override
from app.adapters.okx import OKXAdapter
from app.config import encrypt_value
from app.exceptions import OrderUnknownError
from app.execution.context import ExecutionContext, VenueCredentials, compute_account_id
from app.execution.order_service import order_service
from app.execution.order_state import OrderState, ProtectionState
from app.models import Base, ExecutionIntent, ProtectionOrder, Strategy, SystemConfig
from app.risk.account_limits import account_risk_coordinator
from app.risk.preflight import check_live_execution_gate
from app.time_utils import utc_day_start_naive, utc_now, utc_now_naive


class _Round2FakeAdapter(ExchangeAdapter):
    exchange_name = "okx"

    def __init__(self, ctx, creds):
        super().__init__(ctx, creds)
        self.exchange_name = ctx.exchange
        self.positions: list[dict] = [{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 2.0}]
        self.protection_orders: list[dict] | None = []
        self.placed_orders: list[dict] = []
        self.place_tp_sl_calls: list[dict] = []
        self.single_protection_calls: list[dict] = []
        self.fetch_order_map: dict[str, dict] = {}
        self.next_tp_sl_behavior = "both_ok"
        self._seq = 0

    def fetch_balance(self):
        return {"total": {"USDT": 10000.0}, "free": {"USDT": 10000.0}}

    def fetch_positions(self, symbol=None):
        return [dict(p) for p in self.positions]

    def fetch_open_orders(self, symbol=None):
        return []

    def fetch_order(self, order_id, symbol, *, client_order_id=""):
        if order_id in self.fetch_order_map:
            return dict(self.fetch_order_map[order_id])
        return {"id": order_id or "ord-1", "status": "open", "filled": 0, "amount": 2.0}

    def fetch_ticker(self, symbol):
        return {"last": 100.0}

    def fetch_ohlcv(self, symbol, timeframe="15m", limit=200, since=None):
        base_ts = 1700000000000
        return [
            [base_ts + i * 900_000, 99.0, 101.0, 98.5, 100.0 + (i % 3) * 0.1, 1000.0]
            for i in range(40)
        ]

    def get_market_specs(self, symbol):
        return MarketSpecs(
            self.context.exchange, "BTC-USDT-SWAP", "BTC/USDT:USDT", "BTC", "USDT", "USDT",
            "linear", Decimal("1"), Decimal("0.1"), Decimal("0.1"), Decimal("0.1"),
        )

    def set_leverage(self, symbol, leverage, side="long"):
        return None

    def place_order(self, symbol, side, amount, leverage, *, client_order_id="", reduce_only=False):
        self._seq += 1
        self.placed_orders.append({"symbol": symbol, "side": side, "amount": amount})
        return {"id": f"ord-{self._seq}", "status": "closed", "filled": float(amount), "amount": float(amount), "average": 100.0}

    def close_position(self, symbol, side, amount, *, client_order_id=""):
        return {"id": "c1", "status": "closed", "filled": float(amount)}

    def fetch_protection_orders(self, symbol, side):
        if self.protection_orders is None:
            return None
        return [dict(o) for o in self.protection_orders]

    def place_tp_sl(self, symbol, side, size, tp_price, sl_price):
        self._seq += 1
        n = self._seq
        self.place_tp_sl_calls.append({"size": size, "tp": tp_price, "sl": sl_price})
        if self.next_tp_sl_behavior == "timeout_accepted":
            self.protection_orders.append({"order_id": f"tp-acc-{n}", "leg": "tp", "quantity": size, "trigger_price": str(tp_price), "status": "active"})
            self.protection_orders.append({"order_id": f"sl-acc-{n}", "leg": "sl", "quantity": size, "trigger_price": str(sl_price), "status": "active"})
            raise OrderUnknownError("timeout after exchange accepted TP/SL")
        tp_id, sl_id = f"tp-{n}", f"sl-{n}"
        if isinstance(self.protection_orders, list):
            self.protection_orders.append({"order_id": tp_id, "leg": "tp", "quantity": size, "trigger_price": str(tp_price), "status": "active"})
            self.protection_orders.append({"order_id": sl_id, "leg": "sl", "quantity": size, "trigger_price": str(sl_price), "status": "active"})
        return {"tp_order_id": tp_id, "sl_order_id": sl_id, "errors": []}

    def place_single_protection(self, symbol, side, leg, size, trigger_price, *, client_order_id=""):
        self._seq += 1
        n = self._seq
        self.single_protection_calls.append({"leg": leg, "size": size, "cid": client_order_id})
        oid = f"{leg}-s-{n}"
        if isinstance(self.protection_orders, list):
            self.protection_orders.append({
                "order_id": oid, "client_order_id": client_order_id, "leg": leg,
                "quantity": size, "trigger_price": str(trigger_price), "status": "active",
            })
        return {"order_id": oid, "status": "active", "error": ""}

    def cancel_position_tpsl(self, symbol, side):
        return 0

    def cancel_open_orders(self, symbol=None, *, entry_only=False):
        return 0


class Round2CounterexampleTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "round2.db")
        self.engine = create_engine(f"sqlite:///{self.db_path}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(bind=self.engine)
        self.Session = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        account_risk_coordinator.clear_all()
        clear_adapter_factory_overrides()

        db = self.Session()
        db.add(SystemConfig(
            id=1,
            okx_simulated=True,
            okx_api_key_enc=encrypt_value("okx-live-k"),
            okx_secret_key_enc=encrypt_value("okx-live-s"),
            okx_passphrase_enc=encrypt_value("okx-live-p"),
            binance_live_api_key_enc=encrypt_value("bn-live-k"),
            binance_live_secret_key_enc=encrypt_value("bn-live-s"),
            ai_default_api_key_enc=encrypt_value("fake-ai-k"),
        ))
        db.commit()
        db.close()

        self.okx_live_acct = compute_account_id("okx", "live", "okx-live-k")
        self.bn_live_acct = compute_account_id("binance", "live", "bn-live-k")
        self.ctx = ExecutionContext("okx", "live", self.okx_live_acct, 1, "ex-r2", "v1", utc_now())
        self.creds = VenueCredentials("okx", "live", "okx-live-k", "okx-live-s", "okx-live-p", "", self.okx_live_acct, "v1")

    def tearDown(self):
        clear_adapter_factory_overrides()
        account_risk_coordinator.clear_all()
        self.engine.dispose()
        self._tmp.cleanup()

    def _seed_intent(self, db, intent_id: str, filled: str = "2", prot: str = "PENDING") -> ExecutionIntent:
        intent = ExecutionIntent(
            intent_id=intent_id, idempotency_key=f"idem-{intent_id}", client_order_id=f"jx{intent_id}"[:32],
            exchange="okx", environment="live", account_id=self.okx_live_acct, strategy_id=1,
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

    # ── Item A: 0% vs explicit disabled contract across all combinations ──

    def test_a_contract_default_zero_blocks_live_when_untrusted_only_explicit_disable_bypasses(self):
        from app.engine import run_strategy

        db = self.Session()
        record_ledger_sync_state(
            db, exchange="okx", environment="live", account_id=self.okx_live_acct,
            status=LedgerSyncStatus.UNSUPPORTED, is_complete=False, error_message="unsupported",
        )
        record_ledger_sync_state(
            db, exchange="binance", environment="live", account_id=self.bn_live_acct,
            status=LedgerSyncStatus.OK, success_at=utc_now_naive(), is_complete=True,
        )

        # 1. Default (daily_loss_protection_enabled=None) + 0% + untrusted live ledger -> MUST BLOCK!
        s_default_zero = Strategy(
            name="DefaultZero", enabled=True, exchange="okx", execution_environment="live",
            live_enabled=True, prompt_template="t {symbol} {current_price}",
            symbols_json='["BTC-USDT-SWAP"]', position_usdt=100.0, leverage=2,
            max_daily_loss_pct=0.0, use_ai=True,
        )
        # 2. Explicitly enabled (True) + 0% + untrusted live ledger -> MUST BLOCK!
        s_explicit_on_zero = Strategy(
            name="ExplicitOnZero", enabled=True, exchange="okx", execution_environment="live",
            live_enabled=True, prompt_template="t {symbol} {current_price}",
            symbols_json='["BTC-USDT-SWAP"]', position_usdt=100.0, leverage=2,
            max_daily_loss_pct=0.0, use_ai=True,
        )
        setattr(s_explicit_on_zero, "daily_loss_protection_enabled", True)

        # 3. Explicitly disabled (False) + 0% + untrusted live ledger -> ALLOWED!
        s_explicit_off_zero = Strategy(
            name="ExplicitOffZero", enabled=True, exchange="okx", execution_environment="live",
            live_enabled=True, prompt_template="t {symbol} {current_price}",
            symbols_json='["BTC-USDT-SWAP"]', position_usdt=100.0, leverage=2,
            max_daily_loss_pct=0.0, use_ai=True,
        )
        setattr(s_explicit_off_zero, "daily_loss_protection_enabled", False)

        # 4. Non-zero (5%) + explicitly disabled (False) contradictory config + untrusted -> Fail Closed BLOCK!
        s_contradict = Strategy(
            name="Contradict", enabled=True, exchange="okx", execution_environment="live",
            live_enabled=True, prompt_template="t {symbol} {current_price}",
            symbols_json='["BTC-USDT-SWAP"]', position_usdt=100.0, leverage=2,
            max_daily_loss_pct=5.0, use_ai=True,
        )
        setattr(s_contradict, "daily_loss_protection_enabled", False)

        # 5. Default (None) + 0% + TRUSTED live ledger (binance) -> ALLOWED!
        s_trusted_zero = Strategy(
            name="TrustedZero", enabled=True, exchange="binance", execution_environment="live",
            live_enabled=True, prompt_template="t {symbol} {current_price}",
            symbols_json='["BTC-USDT-SWAP"]', position_usdt=100.0, leverage=2,
            max_daily_loss_pct=0.0, use_ai=True,
        )

        db.add_all([s_default_zero, s_explicit_on_zero, s_explicit_off_zero, s_contradict, s_trusted_zero])
        db.commit()

        # Verify check_live_execution_gate agrees with run_strategy
        self.assertFalse(check_live_execution_gate(db, strategy=s_default_zero)[0], "Default 0% with untrusted live ledger MUST block!")
        self.assertFalse(check_live_execution_gate(db, strategy=s_explicit_on_zero)[0], "Explicitly enabled 0% with untrusted ledger MUST block!")
        self.assertTrue(check_live_execution_gate(db, strategy=s_explicit_off_zero)[0], "Explicitly disabled 0% MAY bypass ledger check!")
        self.assertFalse(check_live_execution_gate(db, strategy=s_contradict)[0], "Contradictory 5% + disabled MUST Fail Closed!")
        self.assertTrue(check_live_execution_gate(db, strategy=s_trusted_zero)[0], "Trusted live ledger with default 0% MUST pass!")

        ids = [s_default_zero.id, s_explicit_on_zero.id, s_explicit_off_zero.id, s_contradict.id, s_trusted_zero.id]
        db.close()

        created: list[_Round2FakeAdapter] = []

        def _make_empty_pos_adapter(ctx, creds, pub=False):
            ad = _Round2FakeAdapter(ctx, creds)
            ad.positions = []
            created.append(ad)
            return ad

        for ex in ("okx", "binance"):
            register_adapter_factory_override(ex, _make_empty_pos_adapter)

        ai_decision = {"action": "long", "confidence": 90, "tp_price": 110.0, "sl_price": 95.0, "reasoning": "go"}
        with patch("app.engine.SessionLocal", self.Session), patch("app.engine.call_ai", return_value=ai_decision):
            for sid in ids:
                run_strategy(sid)

        counts = [len(ad.placed_orders) for ad in created]
        self.assertEqual(counts, [0, 0, 1, 0, 1], f"Expected [block, block, allow, block, allow], got {counts}")

    # ── Item D-1: Manual order with different trigger price MUST NOT be adopted ──

    def test_d1_manual_order_with_mismatched_trigger_price_not_adopted_and_blocks(self):
        db = self.Session()
        ad = _Round2FakeAdapter(self.ctx, self.creds)
        ad.next_tp_sl_behavior = "timeout_accepted"
        intent = self._seed_intent(db, "d1-manual")

        st1 = order_service.attach_protection(db, intent, ad, size=Decimal("2"), tp_price=Decimal("110"), sl_price=Decimal("95"))
        self.assertEqual(st1, ProtectionState.UNKNOWN)

        # Replace exchange snapshot with unrelated manual orders (same qty 2, wrong trigger prices 190 & 10!)
        ad.protection_orders = [
            {"order_id": "manualtp", "leg": "tp", "quantity": Decimal("2"), "trigger_price": "190", "status": "active"},
            {"order_id": "manualsl", "leg": "sl", "quantity": Decimal("2"), "trigger_price": "10", "status": "active"},
        ]
        st2 = order_service.reconcile_protection(db, intent, ad)
        self.assertEqual(st2, ProtectionState.UNKNOWN, "MUST NOT adopt manual orders with mismatched trigger prices (190/10 vs 110/95)!")
        db.refresh(intent)
        self.assertNotEqual(intent.tp_order_id, "manualtp")
        self.assertNotEqual(intent.sl_order_id, "manualsl")
        self.assertEqual(len(ad.place_tp_sl_calls), 1, "MUST NOT blindly resubmit while UNKNOWN!")
        db.close()

    # ── Item D-2: Confirmed ACTIVE order temporarily absent in empty snapshot MUST block, NOT duplicate ──

    def test_d2_confirmed_active_order_temporarily_absent_blocks_instead_of_duplicating(self):
        db = self.Session()
        ad = _Round2FakeAdapter(self.ctx, self.creds)
        intent = self._seed_intent(db, "d2-active-lag")

        st1 = order_service.attach_protection(db, intent, ad, size=Decimal("2"), tp_price=Decimal("110"), sl_price=Decimal("95"))
        self.assertEqual(st1, ProtectionState.PROTECTED)
        orig_orders = list(ad.protection_orders)
        self.assertEqual(len(orig_orders), 2)

        # Simulate temporary empty list while orders are still open on exchange (fetch_order does not say canceled)
        ad.protection_orders = []
        st2 = order_service.reconcile_protection(db, intent, ad)
        self.assertEqual(st2, ProtectionState.UNKNOWN, "Temporarily absent ACTIVE orders MUST block as UNKNOWN, NOT resubmit!")
        self.assertEqual(len(ad.place_tp_sl_calls), 1, "MUST NOT duplicate TP/SL orders!")
        self.assertEqual(len(ad.single_protection_calls), 0)

        # Orders reappear in next snapshot -> restored to PROTECTED with 0 extra orders!
        ad.protection_orders = orig_orders
        st3 = order_service.reconcile_protection(db, intent, ad)
        self.assertEqual(st3, ProtectionState.PROTECTED)
        self.assertEqual(len(ad.place_tp_sl_calls), 1)
        db.close()

    # ── Item D-3: Adapter returning None (unsupported listing) MUST block, NOT blindly submit ──

    def test_d3_unsupported_fetch_protection_orders_none_blocks_without_submitting(self):
        db = self.Session()
        ad = _Round2FakeAdapter(self.ctx, self.creds)
        ad.protection_orders = None  # Simulates adapter returning None (unsupported)
        intent = self._seed_intent(db, "d3-none")

        st = order_service.reconcile_protection(db, intent, ad)
        self.assertEqual(st, ProtectionState.UNKNOWN, "fetch_protection_orders() returning None MUST block as UNKNOWN!")
        self.assertEqual(len(ad.place_tp_sl_calls), 0, "MUST NOT submit blind protection orders when exchange listing is unsupported!")
        self.assertEqual(len(ad.single_protection_calls), 0)
        db.close()

    # ── Item E-1: Stale other-intent local ACTIVE rows MUST NOT leave new intent unprotected/CANCELLED ──

    def test_e1_stale_other_intent_local_active_does_not_mask_unprotected_live_position(self):
        db = self.Session()
        ad = _Round2FakeAdapter(self.ctx, self.creds)
        ad.positions = [{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 2.0}]

        # Old intent has local ACTIVE protection rows (qty=2), but exchange actually has NO protection orders!
        old_intent = self._seed_intent(db, "e1-old", filled="2", prot=ProtectionState.PROTECTED.value)
        db.add_all([
            ProtectionOrder(
                intent_id=old_intent.intent_id, exchange="okx", environment="live", account_id=self.okx_live_acct,
                symbol="BTC-USDT-SWAP", side="long", leg="tp", exchange_order_id="stale-tp",
                quantity="2", trigger_price="110", status="ACTIVE",
            ),
            ProtectionOrder(
                intent_id=old_intent.intent_id, exchange="okx", environment="live", account_id=self.okx_live_acct,
                symbol="BTC-USDT-SWAP", side="long", leg="sl", exchange_order_id="stale-sl",
                quantity="2", trigger_price="95", status="ACTIVE",
            ),
        ])
        db.commit()

        # Exchange has 0 protection orders, live position is 2, new filled intent is 2
        ad.protection_orders = []
        ad.fetch_order_map["ord-e1-new"] = {"id": "ord-e1-new", "status": "closed", "filled": 2.0, "amount": 2.0, "average": 100.0}
        new_intent = self._seed_intent(db, "e1-new", filled="2", prot=ProtectionState.PENDING.value)
        reports = order_service.recover_unfinished_intents(db, lambda *_: ad)
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0]["protection_state"], ProtectionState.PROTECTED.value,
                         "New intent MUST NOT be marked CANCELLED due to stale local ACTIVE rows absent from exchange!")
        self.assertEqual(len(ad.place_tp_sl_calls), 1)
        self.assertEqual(len(ad.protection_orders), 2)
        db.close()

    # ── Item E-2 & C dedup: Duplicate exchange_order_id MUST NOT be double-counted ──

    def test_e2_duplicate_order_id_in_db_and_okx_pages_never_double_counted(self):
        db = self.Session()
        ad = _Round2FakeAdapter(self.ctx, self.creds)
        ad.positions = [{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 2.0}]
        # Exchange actually only has qty=1 per leg, returned twice (or duplicated in DB)
        ad.protection_orders = [
            {"order_id": "dup-tp-1", "leg": "tp", "quantity": Decimal("1"), "trigger_price": "110", "status": "active"},
            {"order_id": "dup-tp-1", "leg": "tp", "quantity": Decimal("1"), "trigger_price": "110", "status": "active"},
            {"order_id": "dup-sl-1", "leg": "sl", "quantity": Decimal("1"), "trigger_price": "95", "status": "active"},
            {"order_id": "dup-sl-1", "leg": "sl", "quantity": Decimal("1"), "trigger_price": "95", "status": "active"},
        ]
        intent = self._seed_intent(db, "e2-dup", filled="2", prot=ProtectionState.PENDING.value)
        intent.tp_order_id = "dup-tp-1"
        intent.sl_order_id = "dup-sl-1"
        db.commit()
        st = order_service.reconcile_protection(db, intent, ad)
        self.assertEqual(st, ProtectionState.PROTECTED)
        # Actual existing protection was only 1 per leg -> MUST top up the missing gap of 1!
        self.assertEqual(len(ad.place_tp_sl_calls), 1, "Duplicate order_id qty=1 MUST NOT be counted as 2!")
        self.assertEqual(ad.place_tp_sl_calls[0]["size"], Decimal("1"))

        # Also verify OKXAdapter deduplicates identical algoId returned in both conditional & oco queries
        okx = object.__new__(OKXAdapter)
        okx._client = MagicMock()
        same_row = {"algoId": "okx-dup-1", "posSide": "long", "sz": "1", "actualSz": "0", "slTriggerPx": "90", "state": "live"}
        okx._client.privateGetTradePendingAlgoOrders.side_effect = [{"data": [same_row]}, {"data": [same_row]}]
        okx_orders = okx.fetch_protection_orders("BTC-USDT-SWAP", "long")
        self.assertEqual(len(okx_orders), 1, "OKXAdapter MUST deduplicate identical (algoId, leg) across conditional/oco queries!")
        db.close()

    # ── B & C non-regression check ──

    def test_bc_no_regression(self):
        db = self.Session()
        now = datetime(2026, 12, 26, 5, 41, 5)
        day_start = utc_day_start_naive(now)
        record_ledger_sync_state(
            db, exchange="okx", environment="demo", account_id="acct-b",
            status=LedgerSyncStatus.OK, attempt_at=now, success_at=now,
            covered_utc_day_start=day_start, covered_utc_day_end=day_start, is_complete=True,
        )
        info = get_scoped_ledger_sync_state(db, exchange="okx", environment="demo", account_id="acct-b", now_utc=now)
        self.assertFalse(info.trusted)
        self.assertEqual(info.status, LedgerSyncStatus.STALE)

        bn = object.__new__(BinanceAdapter)
        bn._client = MagicMock()
        bn.fetch_open_orders = MagicMock(return_value=[
            {"id": "bn-1", "type": "STOP_MARKET", "side": "sell", "amount": 2, "filled": 0.5, "stopPrice": 90, "status": "open"},
            {"id": "bn-0", "type": "STOP_MARKET", "side": "sell", "remaining": 0, "amount": 2, "stopPrice": 90, "status": "open"},
        ])
        bn_res = bn.fetch_protection_orders("BTC-USDT-SWAP", "long")
        self.assertEqual(len(bn_res), 1)
        self.assertEqual(bn_res[0]["quantity"], Decimal("1.5"))

        by = object.__new__(BybitAdapter)
        by._client = MagicMock()
        by.fetch_open_orders = MagicMock(return_value=[
            {"id": "by-1", "side": "sell", "amount": 2, "filled": 0.5, "info": {"stopOrderType": "StopLoss", "triggerPrice": "90"}, "status": "open"},
        ])
        by_res = by.fetch_protection_orders("BTC-USDT-SWAP", "long")
        self.assertEqual(len(by_res), 1)
        self.assertEqual(by_res[0]["quantity"], Decimal("1.5"))
        db.close()


if __name__ == "__main__":
    unittest.main()
