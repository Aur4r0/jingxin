"""Reproducible offline tests for Independent Review items A through E (v2.1.2-rc2)."""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timedelta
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
from app.models import Base, ExecutionIntent, ProtectionOrder, Strategy, StrategyLog, SystemConfig
from app.risk.account_limits import account_risk_coordinator
from app.risk.preflight import check_live_execution_gate
from app.time_utils import utc_day_start_naive, utc_now, utc_now_naive


class _FakeReviewAdapter(ExchangeAdapter):
    exchange_name = "okx"

    def __init__(self, ctx, creds):
        super().__init__(ctx, creds)
        self.exchange_name = ctx.exchange
        self.positions: list[dict] = []
        self.protection_orders: list[dict] = []
        self.hide_protection_orders_once = False
        self.placed_orders: list[dict] = []
        self.place_tp_sl_calls: list[dict] = []
        self.single_protection_calls: list[dict] = []
        self.next_tp_sl_behavior = "both_ok"
        self._seq = 0

    def fetch_balance(self):
        return {"total": {"USDT": 10000.0}, "free": {"USDT": 10000.0}}

    def fetch_positions(self, symbol=None):
        return [dict(p) for p in self.positions]

    def fetch_open_orders(self, symbol=None):
        return []

    def fetch_order(self, order_id, symbol, *, client_order_id=""):
        return {"id": order_id or "ord-1", "status": "closed", "filled": 2.0, "amount": 2.0, "average": 100.0}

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
        if self.hide_protection_orders_once:
            self.hide_protection_orders_once = False
            return []
        return [dict(o) for o in self.protection_orders]

    def place_tp_sl(self, symbol, side, size, tp_price, sl_price, *, tp_client_order_id="", sl_client_order_id=""):
        self._seq += 1
        n = self._seq
        self.place_tp_sl_calls.append({"size": size, "tp": tp_price, "sl": sl_price})
        if self.next_tp_sl_behavior == "timeout_accepted":
            self.protection_orders.append({"order_id": f"tp-acc-{n}", "client_order_id": tp_client_order_id, "leg": "tp", "quantity": size, "trigger_price": str(tp_price), "status": "active"})
            self.protection_orders.append({"order_id": f"sl-acc-{n}", "client_order_id": sl_client_order_id, "leg": "sl", "quantity": size, "trigger_price": str(sl_price), "status": "active"})
            raise OrderUnknownError("timeout after exchange accepted TP/SL")
        tp_id, sl_id = f"tp-{n}", f"sl-{n}"
        self.protection_orders.append({"order_id": tp_id, "client_order_id": tp_client_order_id, "leg": "tp", "quantity": size, "trigger_price": str(tp_price), "status": "active"})
        self.protection_orders.append({"order_id": sl_id, "client_order_id": sl_client_order_id, "leg": "sl", "quantity": size, "trigger_price": str(sl_price), "status": "active"})
        return {"tp_order_id": tp_id, "sl_order_id": sl_id, "errors": []}

    def place_single_protection(self, symbol, side, leg, size, trigger_price, *, client_order_id=""):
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


class IndependentReviewAToETests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "review_ae.db")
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

    def tearDown(self):
        clear_adapter_factory_overrides()
        account_risk_coordinator.clear_all()
        self.engine.dispose()
        self._tmp.cleanup()

    # ── Item A: Daily loss protection enabled vs disabled semantics ──

    def test_a_daily_loss_enabled_blocks_live_gate_and_run_strategy_while_zero_means_disabled(self):
        from app.engine import run_strategy

        db = self.Session()
        record_ledger_sync_state(
            db, exchange="okx", environment="live", account_id=self.okx_live_acct,
            status=LedgerSyncStatus.UNSUPPORTED, is_complete=False, error_message="unsupported",
        )
        record_ledger_sync_state(
            db, exchange="binance", environment="live", account_id=self.bn_live_acct,
            status=LedgerSyncStatus.FAILED, is_complete=False, error_message="failed",
        )

        # Enabled daily loss protection (max_daily_loss_pct=5.0) -> live gate MUST block!
        s_enabled = Strategy(
            name="LiveEnabledDL", enabled=True, exchange="okx", execution_environment="live",
            live_enabled=True, prompt_template="t {symbol} {current_price}",
            symbols_json='["BTC-USDT-SWAP"]', position_usdt=100.0, leverage=2,
            max_daily_loss_pct=5.0, use_ai=True,
        )
        # Explicitly disabled daily loss protection (daily_loss_protection_enabled=False, max_daily_loss_pct=0.0)
        s_disabled = Strategy(
            name="LiveDisabledDL", enabled=True, exchange="binance", execution_environment="live",
            live_enabled=True, prompt_template="t {symbol} {current_price}",
            symbols_json='["BTC-USDT-SWAP"]', position_usdt=100.0, leverage=2,
            max_daily_loss_pct=0.0, daily_loss_protection_enabled=False, use_ai=True,
        )
        db.add_all([s_enabled, s_disabled])
        db.commit()

        ok_en, reason_en = check_live_execution_gate(db, strategy=s_enabled, require_credentials=True)
        self.assertFalse(ok_en, "check_live_execution_gate MUST block when max_daily_loss_pct > 0 and ledger untrusted")
        self.assertIn("账本", reason_en)

        ok_dis, _ = check_live_execution_gate(db, strategy=s_disabled, require_credentials=True)
        self.assertTrue(ok_dis, "check_live_execution_gate MUST NOT block when max_daily_loss_pct == 0 (protection disabled)")

        s_en_id, s_dis_id = s_enabled.id, s_disabled.id
        db.close()

        # Verify through actual run_strategy()
        created: list[_FakeReviewAdapter] = []
        for ex in ("okx", "binance"):
            register_adapter_factory_override(ex, lambda ctx, creds, pub=False: (created.append(_FakeReviewAdapter(ctx, creds)) or created[-1]))

        ai_decision = {"action": "long", "confidence": 90, "tp_price": 110.0, "sl_price": 95.0, "reasoning": "go"}
        with patch("app.engine.SessionLocal", self.Session), patch("app.engine.call_ai", return_value=ai_decision):
            run_strategy(s_en_id)
            run_strategy(s_dis_id)

        self.assertEqual(len(created[0].placed_orders), 0, "Enabled daily loss with untrusted ledger MUST block run_strategy")
        self.assertEqual(len(created[1].placed_orders), 1, "Disabled daily loss (0%) MUST allow run_strategy")

    # ── Item B: UTC coverage end gap behind last_success_at / now_utc ──

    def test_b_utc_window_coverage_end_hours_behind_success_time_is_not_trusted(self):
        db = self.Session()
        now = datetime(2026, 12, 26, 5, 32, 39)
        day_start = utc_day_start_naive(now)  # 2026-12-26 00:00:00

        # Sync succeeded at 05:32:39 UTC, but covered_utc_day_end is 00:00:00 UTC (5.5h gap!)
        record_ledger_sync_state(
            db,
            exchange="okx",
            environment="demo",
            account_id="acct-gap",
            status=LedgerSyncStatus.OK,
            attempt_at=now,
            success_at=now,
            covered_utc_day_start=day_start,
            covered_utc_day_end=day_start,
            is_complete=True,
        )
        info = get_scoped_ledger_sync_state(
            db, exchange="okx", environment="demo", account_id="acct-gap", now_utc=now,
        )
        self.assertFalse(info.trusted, "Coverage ending 5.5h behind now/last_success_at MUST NOT be trusted!")
        self.assertEqual(info.status, LedgerSyncStatus.STALE)
        db.close()

    # ── Item C: Real adapter classes fetch_protection_orders parsing ──

    def test_c_three_adapters_fetch_protection_orders_real_payloads_and_zero_remaining(self):
        okx = object.__new__(OKXAdapter)
        okx._client = MagicMock()
        okx._client.privateGetTradePendingAlgoOrders.side_effect = [
            {
                "data": [
                    {"algoId": "okx-sl-1", "posSide": "long", "sz": "2", "actualSz": "0.5", "slTriggerPx": "90", "state": "live"},
                    {"algoId": "okx-filled", "posSide": "long", "sz": "2", "actualSz": "2", "tpTriggerPx": "120", "state": "live"},
                ]
            },
            {"data": []},
        ]
        okx_orders = okx.fetch_protection_orders("BTC-USDT-SWAP", "long")
        self.assertEqual(len(okx_orders), 1)
        self.assertEqual(okx_orders[0]["order_id"], "okx-sl-1")
        self.assertEqual(okx_orders[0]["leg"], "sl")
        self.assertEqual(okx_orders[0]["quantity"], Decimal("1.5"))

        # Binance: remaining=1 vs remaining=0 (MUST NOT fallback 0 -> amount!)
        bn = object.__new__(BinanceAdapter)
        bn._client = MagicMock()
        bn.fetch_open_orders = MagicMock(return_value=[
            {"id": "bn-sl-1", "type": "STOP_MARKET", "side": "sell", "remaining": 1, "amount": 2, "stopPrice": 90, "status": "open"},
            {"id": "bn-zero", "type": "TAKE_PROFIT_MARKET", "side": "sell", "remaining": 0, "amount": 2, "stopPrice": 120, "status": "open"},
        ])
        bn_orders = bn.fetch_protection_orders("BTC-USDT-SWAP", "long")
        self.assertEqual(len(bn_orders), 1)
        self.assertEqual(bn_orders[0]["order_id"], "bn-sl-1")
        self.assertEqual(bn_orders[0]["quantity"], Decimal("1"))

        # Bybit: remaining=1 vs remaining=0 (MUST NOT fallback 0 -> amount!)
        by = object.__new__(BybitAdapter)
        by._client = MagicMock()
        by.fetch_open_orders = MagicMock(return_value=[
            {"id": "by-sl-1", "side": "sell", "remaining": 1, "amount": 2, "info": {"stopOrderType": "StopLoss", "triggerPrice": "90"}, "status": "open"},
            {"id": "by-zero", "side": "sell", "remaining": 0, "amount": 2, "info": {"stopOrderType": "TakeProfit", "triggerPrice": "120"}, "status": "open"},
        ])
        by_orders = by.fetch_protection_orders("BTC-USDT-SWAP", "long")
        self.assertEqual(len(by_orders), 1)
        self.assertEqual(by_orders[0]["order_id"], "by-sl-1")
        self.assertEqual(by_orders[0]["quantity"], Decimal("1"))

    # ── Item D: UNKNOWN protection order temporarily absent MUST NOT resubmit duplicates ──

    def test_d_unknown_protection_order_temporarily_absent_blocks_instead_of_resubmitting(self):
        db = self.Session()
        ctx = ExecutionContext("okx", "live", self.okx_live_acct, 1, "ex-d", "v1", utc_now())
        creds = VenueCredentials("okx", "live", "okx-live-k", "okx-live-s", "okx-live-p", "", self.okx_live_acct, "v1")
        ad = _FakeReviewAdapter(ctx, creds)
        ad.positions = [{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 2.0}]
        ad.next_tp_sl_behavior = "timeout_accepted"

        intent = ExecutionIntent(
            intent_id="int-d1", idempotency_key="idem-d1", client_order_id="jxd1",
            exchange="okx", environment="live", account_id=self.okx_live_acct, strategy_id=1,
            symbol="BTC-USDT-SWAP", action="open_long", side="long",
            order_state=OrderState.FILLED.value, protection_state=ProtectionState.PENDING.value,
            requested_quantity="2", filled_quantity="2", protected_quantity="0",
            tp_protected_quantity="0", sl_protected_quantity="0",
            planned_price="100", tp_price="110", sl_price="95", exchange_order_id="ord-d1",
        )
        db.add(intent)
        db.commit()

        # 1. Timeout-but-accepted -> enters UNKNOWN (exchange actually has 2 orders)
        st1 = order_service.attach_protection(db, intent, ad, size=Decimal("2"), tp_price=Decimal("110"), sl_price=Decimal("95"))
        self.assertEqual(st1, ProtectionState.UNKNOWN)
        self.assertEqual(len(ad.protection_orders), 2)

        # 2. Next recovery sees temporary empty list (exchange indexing lag) -> MUST stay UNKNOWN and NOT resubmit!
        ad.hide_protection_orders_once = True
        ad.next_tp_sl_behavior = "both_ok"
        st2 = order_service.reconcile_protection(db, intent, ad)
        self.assertEqual(st2, ProtectionState.UNKNOWN, "Temporarily invisible UNKNOWN order MUST block, NOT resubmit!")
        self.assertEqual(len(ad.place_tp_sl_calls), 1, "MUST NOT call place_tp_sl a second time!")
        self.assertEqual(len(ad.protection_orders), 2, "Exchange MUST still have only original 2 orders!")

        # 3. Subsequent recovery sees the delayed orders -> adopts them with ZERO resubmission!
        st3 = order_service.reconcile_protection(db, intent, ad)
        self.assertEqual(st3, ProtectionState.PROTECTED)
        self.assertEqual(len(ad.place_tp_sl_calls), 1)
        self.assertEqual(len(ad.protection_orders), 2)
        db.close()

    # ── Item E: Cross-intent protection order double counting ──

    def test_e_two_intents_same_symbol_side_never_double_count_same_exchange_protection_orders(self):
        db = self.Session()
        ctx = ExecutionContext("okx", "live", self.okx_live_acct, 1, "ex-e", "v1", utc_now())
        creds = VenueCredentials("okx", "live", "okx-live-k", "okx-live-s", "okx-live-p", "", self.okx_live_acct, "v1")
        ad = _FakeReviewAdapter(ctx, creds)
        ad.positions = [{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 2.0}]

        # Intent 1 opens 2 and protects 2
        intent1 = ExecutionIntent(
            intent_id="int-e1", idempotency_key="idem-e1", client_order_id="jxe1",
            exchange="okx", environment="live", account_id=self.okx_live_acct, strategy_id=1,
            symbol="BTC-USDT-SWAP", action="open_long", side="long",
            order_state=OrderState.FILLED.value, protection_state=ProtectionState.PENDING.value,
            requested_quantity="2", filled_quantity="2", protected_quantity="0",
            tp_protected_quantity="0", sl_protected_quantity="0",
            planned_price="100", tp_price="110", sl_price="95", exchange_order_id="ord-e1",
        )
        db.add(intent1)
        db.commit()
        st1 = order_service.attach_protection(db, intent1, ad, size=Decimal("2"), tp_price=Decimal("110"), sl_price=Decimal("95"))
        self.assertEqual(st1, ProtectionState.PROTECTED)
        self.assertEqual(len(ad.protection_orders), 2)

        # Position grows to 4 via a second intent (filled=2, not yet protected)
        ad.positions = [{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 4.0}]
        intent2 = ExecutionIntent(
            intent_id="int-e2", idempotency_key="idem-e2", client_order_id="jxe2",
            exchange="okx", environment="live", account_id=self.okx_live_acct, strategy_id=1,
            symbol="BTC-USDT-SWAP", action="open_long", side="long",
            order_state=OrderState.FILLED.value, protection_state=ProtectionState.PENDING.value,
            requested_quantity="2", filled_quantity="2", protected_quantity="0",
            tp_protected_quantity="0", sl_protected_quantity="0",
            planned_price="100", tp_price="110", sl_price="95", exchange_order_id="ord-e2",
        )
        db.add(intent2)
        db.commit()

        # Reconcile Intent 2: MUST NOT reuse intent1's tp-1/sl-1! MUST place 2 new protection orders so total = 4!
        st2 = order_service.reconcile_protection(db, intent2, ad)
        self.assertEqual(st2, ProtectionState.PROTECTED)
        self.assertEqual(len(ad.place_tp_sl_calls), 2, "Intent 2 MUST place its own TP/SL for its 2 contracts!")
        self.assertEqual(len(ad.protection_orders), 4, "Total exchange protection orders MUST cover all 4 contracts!")
        db.refresh(intent2)
        self.assertNotEqual(intent2.tp_order_id, intent1.tp_order_id)
        self.assertNotEqual(intent2.sl_order_id, intent1.sl_order_id)
        db.close()


if __name__ == "__main__":
    unittest.main()
