"""Tests for v2.1.1 Extra Audit items (#4, #6, #10, #11)."""

from __future__ import annotations

import os
import tempfile
import unittest
from decimal import Decimal
from unittest.mock import patch

import ccxt
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.adapters.base import ExchangeAdapter, MarketSpecs, classify_ccxt_error
from app.exceptions import OrderSubmissionError, OrderUnknownError
from app.execution.context import ExecutionContext, VenueCredentials
from app.execution.order_service import order_service
from app.execution.order_state import OrderState, ProtectionState
from app.execution.result import ExecutionStatus
from app.execution.runner import execute_open_with_adapter
from app.models import Base, Strategy, StrategyLog, SystemConfig
from app.risk.account_limits import account_risk_coordinator
from app.risk.emergency_service import EmergencyScope, EmergencyService
from app.time_utils import utc_now


class _AuditFakeAdapter(ExchangeAdapter):
    exchange_name = "okx"

    def __init__(self, ctx, creds, *, place_result=None, fetch_order_result=None):
        super().__init__(ctx, creds)
        self.place_result = place_result
        self.fetch_order_result = fetch_order_result
        self.tpsl_calls: list[dict] = []

    def fetch_balance(self):
        return {"total": {"USDT": 10000.0}, "free": {"USDT": 10000.0}}

    def fetch_positions(self, symbol=None):
        return []

    def fetch_open_orders(self, symbol=None):
        return []

    def fetch_order(self, order_id, symbol, *, client_order_id=""):
        return dict(self.fetch_order_result or self.place_result or {
            "id": order_id or "o1", "status": "closed", "filled": 1.0, "amount": 1.0, "average": 100.0,
        })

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
        if self.place_result is not None:
            return dict(self.place_result)
        return {"id": "o1", "status": "closed", "filled": float(amount), "amount": float(amount), "average": 100.0}

    def close_position(self, symbol, side, amount, *, client_order_id=""):
        return {"id": "c1", "status": "closed", "filled": float(amount)}

    def fetch_protection_orders(self, symbol, side):
        out = []
        for idx, c in enumerate(self.tpsl_calls, 1):
            out.append({"order_id": f"tp-{idx}", "leg": "tp", "quantity": c["size"], "trigger_price": str(c["tp"]), "status": "active"})
            out.append({"order_id": f"sl-{idx}", "leg": "sl", "quantity": c["size"], "trigger_price": str(c["sl"]), "status": "active"})
        return out

    def place_tp_sl(self, symbol, side, size, tp_price, sl_price):
        self.tpsl_calls.append({"size": size, "tp": tp_price, "sl": sl_price})
        return {"tp_order_id": f"tp-{len(self.tpsl_calls)}", "sl_order_id": f"sl-{len(self.tpsl_calls)}", "errors": []}

    def cancel_position_tpsl(self, symbol, side):
        return 0

    def cancel_open_orders(self, symbol=None, *, entry_only=False):
        return 0


class ExtraAuditTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        db_path = os.path.join(self._tmp.name, "audit.db")
        self.engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(bind=self.engine)
        self.Session = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        account_risk_coordinator.clear_all()

        db = self.Session()
        db.add(SystemConfig(id=1, emergency_stop_active=False))
        db.commit()
        db.close()

    def tearDown(self):
        account_risk_coordinator.clear_all()
        self.engine.dispose()
        self._tmp.cleanup()

    def test_audit_04_partial_fill_additional_fill_tops_up_protection_delta_only(self):
        ctx = ExecutionContext("okx", "demo", "acct-a4", 1, "ex-a4", "v1", utc_now())
        creds = VenueCredentials("okx", "demo", "k", "s", "p", "", "acct-a4", "v1")
        adapter = _AuditFakeAdapter(
            ctx, creds,
            place_result={"id": "ord-pf-1", "status": "open", "filled": 0.4, "amount": 1.0, "average": 100.0},
        )
        db = self.Session()
        try:
            s = Strategy(
                name="PFStrat", enabled=True, exchange="okx", execution_environment="demo",
                prompt_template="t", symbols_json='["BTC-USDT-SWAP"]', position_usdt=100.0, leverage=2,
            )
            db.add(s)
            db.commit()
            ctx = ExecutionContext("okx", "demo", "acct-a4", s.id, "ex-a4", "v1", utc_now())
            log = StrategyLog(strategy_id=s.id, symbol="BTC-USDT-SWAP")
            res1 = execute_open_with_adapter(
                db, context=ctx, adapter=adapter, strategy=s,
                symbol="BTC-USDT-SWAP", side="long", current_price=100.0, equity=10000.0,
                live_positions=[], log=log, ai_tp_price=110.0, ai_sl_price=95.0,
                confidence=90, signal_candle_ts=1700009001,
            )
            self.assertEqual(res1.status, ExecutionStatus.PARTIAL_SUCCESS)
            self.assertEqual(len(adapter.tpsl_calls), 1)
            self.assertEqual(adapter.tpsl_calls[0]["size"], Decimal("0.4"))

            # Exchange receives additional 0.6 fill -> total filled 1.0 -> reconcile tops up 0.6 only!
            adapter.fetch_positions = lambda symbol=None: [{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 1.0}]
            adapter.fetch_order_result = {
                "id": "ord-pf-1", "status": "closed", "filled": 1.0, "amount": 1.0, "average": 100.0,
            }
            reports = order_service.recover_unfinished_intents(db, lambda ex, env, acct: adapter)
            self.assertEqual(len(reports), 1)
            self.assertEqual(reports[0]["order_state"], OrderState.FILLED.value)
            self.assertEqual(reports[0]["protection_state"], ProtectionState.PROTECTED.value)
            self.assertEqual(len(adapter.tpsl_calls), 2)
            self.assertEqual(adapter.tpsl_calls[1]["size"], Decimal("0.6"))

            # Running recovery again must NOT create duplicate protection orders!
            order_service.recover_unfinished_intents(db, lambda ex, env, acct: adapter)
            self.assertEqual(len(adapter.tpsl_calls), 2)
        finally:
            db.close()

    def test_audit_06_network_error_on_place_order_classified_as_unknown_not_rejected(self):
        err_net = classify_ccxt_error(ccxt.NetworkError("connection reset by peer"), operation="place_order")
        self.assertIsInstance(err_net, OrderUnknownError)

        err_timeout = classify_ccxt_error(ccxt.RequestTimeout("timed out"), operation="place_order")
        self.assertIsInstance(err_timeout, OrderUnknownError)

        err_reject = classify_ccxt_error(ccxt.InvalidOrder("min size"), operation="place_order")
        self.assertIsInstance(err_reject, OrderSubmissionError)

        err_funds = classify_ccxt_error(ccxt.InsufficientFunds("no margin"), operation="place_order")
        self.assertIsInstance(err_funds, OrderSubmissionError)

    def test_audit_10_legacy_execute_open_cannot_bypass_emergency_stop_or_live_enabled(self):
        from app.engine import _execute_open

        db = self.Session()
        try:
            # 1. Live strategy with live_enabled=False must be blocked even in legacy _execute_open!
            s_live = Strategy(
                name="LegacyLive", enabled=True, exchange="okx",
                execution_environment="live", live_enabled=False,
                prompt_template="t", symbols_json='["BTC-USDT-SWAP"]',
                position_usdt=100.0, leverage=2,
            )
            db.add(s_live)
            db.commit()
            log1 = StrategyLog(strategy_id=s_live.id, symbol="BTC-USDT-SWAP")
            with patch("app.engine.place_order") as mock_place:
                _execute_open(
                    db, s_live, "BTC-USDT-SWAP", "long", 100.0, 10000.0, [], log1,
                    ai_tp_price=110.0, ai_sl_price=95.0, confidence=90,
                )
            mock_place.assert_not_called()
            self.assertIn("live_enabled", log1.error_message)

            # 2. Demo strategy during emergency stop must be blocked even in legacy _execute_open!
            EmergencyService().pause_trading(
                db,
                scope=EmergencyScope(exchanges=("okx",), environment="demo", all_configured_accounts=False),
                reason="全局急停",
            )
            s_demo = Strategy(
                name="LegacyDemo", enabled=True, exchange="okx",
                execution_environment="demo", live_enabled=False,
                prompt_template="t", symbols_json='["BTC-USDT-SWAP"]',
                position_usdt=100.0, leverage=2,
            )
            db.add(s_demo)
            db.commit()
            log2 = StrategyLog(strategy_id=s_demo.id, symbol="BTC-USDT-SWAP")
            with patch("app.engine.place_order") as mock_place2:
                _execute_open(
                    db, s_demo, "BTC-USDT-SWAP", "long", 100.0, 10000.0, [], log2,
                    ai_tp_price=110.0, ai_sl_price=95.0, confidence=90,
                )
            mock_place2.assert_not_called()
            self.assertIn("急停", log2.error_message)
        finally:
            db.close()

    def test_audit_11_two_strategies_same_account_do_not_release_each_others_reservations(self):
        scope = ("okx", "demo", "acct-shared-1")
        r1 = account_risk_coordinator.reserve(
            scope=scope, symbol="BTC-USDT-SWAP", side="long",
            notional_usdt=Decimal("200"), contracts=Decimal("2"),
            strategy_id=101, idempotency_key="idem-s101",
        )
        r2 = account_risk_coordinator.reserve(
            scope=scope, symbol="ETH-USDT-SWAP", side="long",
            notional_usdt=Decimal("300"), contracts=Decimal("3"),
            strategy_id=102, idempotency_key="idem-s102",
        )
        self.assertEqual(account_risk_coordinator.reserved_notional(scope), Decimal("500"))
        account_risk_coordinator.release_by_idempotency_key(scope, "idem-s101")
        self.assertEqual(account_risk_coordinator.reserved_notional(scope), Decimal("300"))
        self.assertEqual(account_risk_coordinator.reserved_contracts(scope, "ETH-USDT-SWAP", "long"), Decimal("3"))
        account_risk_coordinator.release(r2.reservation_id)
        self.assertEqual(account_risk_coordinator.reserved_notional(scope), Decimal("0"))


if __name__ == "__main__":
    unittest.main()
