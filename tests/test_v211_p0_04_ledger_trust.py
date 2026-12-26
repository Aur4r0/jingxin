"""Tests for P0-04: Ledger sync failure, staleness, missing fields, and non-USDT fee trust checks."""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import timedelta
from decimal import Decimal

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.accounting.pnl_service import compute_scoped_pnl, compute_today_pnl_for_risk
from app.adapters.base import ExchangeAdapter, MarketSpecs
from app.execution.context import ExecutionContext, VenueCredentials
from app.execution.result import ExecutionStatus
from app.execution.runner import execute_open_with_adapter
from app.models import Base, ExecutionFill, Strategy, StrategyLog, SystemConfig
from app.reports import build_ledger_report
from app.risk.account_limits import account_risk_coordinator
from app.time_utils import utc_now, utc_now_naive


class _SimpleFakeAdapter(ExchangeAdapter):
    exchange_name = "okx"

    def __init__(self, ctx, creds):
        super().__init__(ctx, creds)
        self.placed_orders = []

    def fetch_balance(self):
        return {"total": {"USDT": 10000.0}, "free": {"USDT": 10000.0}}

    def fetch_positions(self, symbol=None):
        return []

    def fetch_open_orders(self, symbol=None):
        return []

    def fetch_order(self, order_id, symbol, *, client_order_id=""):
        return {"id": order_id, "status": "closed", "filled": 1.0, "amount": 1.0, "average": 100.0}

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
        self.placed_orders.append({"symbol": symbol, "side": side, "amount": amount})
        return {"id": "o1", "status": "closed", "filled": float(amount), "amount": float(amount), "average": 100.0}

    def close_position(self, symbol, side, amount, *, client_order_id=""):
        return {"id": "c1", "status": "closed", "filled": float(amount)}

    def place_tp_sl(self, symbol, side, size, tp_price, sl_price):
        return {"tp_order_id": "tp1", "sl_order_id": "sl1", "errors": []}

    def cancel_position_tpsl(self, symbol, side):
        return 0

    def cancel_open_orders(self, symbol=None, *, entry_only=False):
        return 0


class LedgerTrustTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        db_path = os.path.join(self._tmp.name, "ledger.db")
        self.engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(bind=self.engine)
        self.Session = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        account_risk_coordinator.clear_all()

    def tearDown(self):
        account_risk_coordinator.clear_all()
        self.engine.dispose()
        self._tmp.cleanup()

    def test_01_sync_failed_with_existing_fills_and_non_usdt_fee_never_returns_ok_or_confirmed(self):
        db = self.Session()
        now = utc_now_naive()
        db.add(ExecutionFill(
            exchange="okx", environment="live", account_key="acct-live-1",
            symbol="BTC-USDT-SWAP", order_id="o1", fill_id="f1", side="sell",
            price="100", contracts="1", realized_pnl="10", fee_signed="-0.001",
            fee_currency="BTC", filled_at=now,
        ))
        db.commit()

        summary = compute_today_pnl_for_risk(
            db, exchange="okx", environment="live", account_id="acct-live-1",
            now_utc=now, ledger_sync_confirmed=False,
        )
        self.assertEqual(summary.data_status, "SYNC_FAILED")
        self.assertFalse(summary.confirmed)
        self.assertTrue(summary.unknown_reason)
        db.close()

    def test_02_non_usdt_unconverted_fee_marks_partial_and_unconfirmed(self):
        db = self.Session()
        now = utc_now_naive()
        db.add(ExecutionFill(
            exchange="okx", environment="live", account_key="acct-live-2",
            symbol="BTC-USDT-SWAP", order_id="o2", fill_id="f2", side="sell",
            price="100", contracts="1", realized_pnl="25", fee_signed="-0.01",
            fee_currency="BNB", filled_at=now,
        ))
        db.commit()

        summary = compute_today_pnl_for_risk(
            db, exchange="okx", environment="live", account_id="acct-live-2",
            now_utc=now, ledger_sync_confirmed=True,
        )
        self.assertEqual(summary.data_status, "PARTIAL")
        self.assertFalse(summary.confirmed)
        self.assertIn("BNB", summary.non_usdt_fees)
        db.close()

    def test_03_missing_required_fill_fields_not_silently_zeroed_marks_partial(self):
        db = self.Session()
        now = utc_now_naive()
        db.add(ExecutionFill(
            exchange="okx", environment="demo", account_key="acct-demo-1",
            symbol="BTC-USDT-SWAP", order_id="o3", fill_id="f3", side="sell",
            price="100", contracts="1", realized_pnl=None, fee_signed=None,
            fee_currency="USDT", filled_at=now,
        ))
        db.commit()

        summary = compute_today_pnl_for_risk(
            db, exchange="okx", environment="demo", account_id="acct-demo-1",
            now_utc=now, ledger_sync_confirmed=True,
        )
        self.assertEqual(summary.data_status, "PARTIAL")
        self.assertFalse(summary.confirmed)
        self.assertGreater(summary.missing_fields_count, 0)
        db.close()

    def test_04_stale_sync_timestamp_marks_stale_and_unconfirmed(self):
        db = self.Session()
        now = utc_now_naive()
        db.add(ExecutionFill(
            exchange="okx", environment="live", account_key="acct-live-3",
            symbol="BTC-USDT-SWAP", order_id="o4", fill_id="f4", side="sell",
            price="100", contracts="1", realized_pnl="50", fee_signed="-1",
            fee_currency="USDT", filled_at=now,
        ))
        db.commit()

        stale_ts = now - timedelta(minutes=45)
        summary = compute_today_pnl_for_risk(
            db, exchange="okx", environment="live", account_id="acct-live-3",
            now_utc=now, ledger_sync_confirmed=True, last_sync_at=stale_ts,
        )
        self.assertEqual(summary.data_status, "STALE")
        self.assertFalse(summary.confirmed)
        db.close()

    def test_05_daily_loss_enabled_blocks_new_open_when_ledger_untrusted(self):
        db = self.Session()
        now = utc_now_naive()
        db.add(SystemConfig(id=1, emergency_stop_active=False))
        strat = Strategy(
            name="DailyLossGuard", enabled=True, exchange="okx",
            execution_environment="demo", live_enabled=False,
            prompt_template="t", symbols_json='["BTC-USDT-SWAP"]',
            position_usdt=100.0, leverage=2, max_daily_loss_pct=5.0,
        )
        db.add(strat)
        db.add(ExecutionFill(
            exchange="okx", environment="demo", account_key="acct-guard-1",
            symbol="BTC-USDT-SWAP", order_id="o5", fill_id="f5", side="sell",
            price="100", contracts="1", realized_pnl="10", fee_signed="-0.5",
            fee_currency="USDT", filled_at=now,
        ))
        db.commit()

        ctx = ExecutionContext("okx", "demo", "acct-guard-1", strat.id, "ex-g1", "v1", utc_now())
        creds = VenueCredentials("okx", "demo", "k", "s", "p", "", "acct-guard-1", "v1")
        adapter = _SimpleFakeAdapter(ctx, creds)
        log = StrategyLog(strategy_id=strat.id, symbol="BTC-USDT-SWAP")

        res = execute_open_with_adapter(
            db, context=ctx, adapter=adapter, strategy=strat,
            symbol="BTC-USDT-SWAP", side="long", current_price=100.0, equity=10000.0,
            live_positions=[], log=log, ai_tp_price=110.0, ai_sl_price=95.0,
            confidence=90, signal_candle_ts=1700000100,
            ledger_sync_confirmed=False,
        )
        self.assertEqual(res.status, ExecutionStatus.RISK_REJECTED)
        self.assertEqual(len(adapter.placed_orders), 0)
        db.close()

    def test_06_report_displays_incomplete_data_with_explicit_status(self):
        db = self.Session()
        now = utc_now_naive()
        db.add(ExecutionFill(
            exchange="okx", environment="live", account_key="acct-rep-1",
            symbol="BTC-USDT-SWAP", order_id="o6", fill_id="f6", side="sell",
            price="100", contracts="1", realized_pnl="30", fee_signed="-0.02",
            fee_currency="ETH", filled_at=now,
        ))
        db.commit()

        rep = build_ledger_report(
            db, days=7, exchange="okx", environment="live", account_id="acct-rep-1",
            aggregate=False, ledger_sync_confirmed=False,
        )
        self.assertEqual(rep["fills_count"], 1)
        self.assertEqual(rep["data_status"], "SYNC_FAILED")
        self.assertFalse(rep["confirmed"])
        self.assertTrue(rep["trust_warning"])
        db.close()


if __name__ == "__main__":
    unittest.main()
