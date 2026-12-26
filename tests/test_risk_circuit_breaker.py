"""P0-04 & P1-02 tests: consecutive error circuit breaker and Fail-Closed risk checks."""

from __future__ import annotations

import unittest
from decimal import Decimal
from unittest.mock import MagicMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.adapters.base import MarketSpecs
from app.adapters.factory import clear_adapter_factory_overrides, register_adapter_factory_override
from app.config import encrypt_value
from app.engine import _record_strategy_outcome, _run_strategy_impl
from app.exceptions import ExchangeConnectionError, OrderSubmissionError
from app.execution.result import ExecutionStatus, StrategyExecutionResult, SymbolExecutionResult
from app.execution.runner import execute_open_with_adapter
from app.execution.context import ExecutionContext, VenueCredentials
from app.models import Base, Strategy, StrategyLog, SystemConfig
from app.risk.account_limits import account_risk_coordinator
from app.time_utils import utc_now


class RiskCircuitBreakerTests(unittest.TestCase):
    def setUp(self):
        account_risk_coordinator.clear_all()
        self.engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)

    def tearDown(self):
        clear_adapter_factory_overrides()
        account_risk_coordinator.clear_all()
        self.engine.dispose()

    def test_five_consecutive_order_failures_pause_strategy_even_when_telegram_fails(self):
        db = self.Session()
        db.add(SystemConfig(
            id=1, okx_simulated=True,
            okx_sim_api_key_enc=encrypt_value("k"),
            okx_sim_secret_key_enc=encrypt_value("s"),
            okx_sim_passphrase_enc=encrypt_value("p"),
        ))
        strat = Strategy(
            name="Breaker Strat", enabled=True, exchange="okx", execution_environment="demo",
            prompt_template="t", symbols_json='["BTC-USDT-SWAP"]',
            position_usdt=100.0, leverage=3, max_consecutive_errors=5, use_ai=True,
        )
        db.add(strat)
        db.commit()
        sid = strat.id
        db.close()

        failing_adapter = MagicMock()
        failing_adapter.fetch_balance.side_effect = ExchangeConnectionError("exchange down")
        register_adapter_factory_override("okx", lambda ctx, creds, pub: failing_adapter)

        with patch("app.engine.SessionLocal", self.Session), \
             patch("app.engine.update_strategy_job") as mock_job, \
             patch("app.telegram_notify.send_alert_notification", side_effect=RuntimeError("tg down")):
            for _ in range(5):
                res = _run_strategy_impl(sid)
                self.assertEqual(res.status, ExecutionStatus.DATA_ERROR)

        db = self.Session()
        s = db.query(Strategy).filter(Strategy.id == sid).one()
        self.assertFalse(s.enabled)
        self.assertEqual(s.consecutive_errors, 5)
        self.assertIn("exchange down", s.last_error_reason)
        self.assertIsNotNone(s.last_error_at)
        mock_job.assert_called_once_with(sid)
        db.close()

    def test_hold_and_risk_rejected_do_not_increment_errors_and_partial_counts_once(self):
        agg_hold = StrategyExecutionResult.aggregate(
            execution_id="e1", strategy_id=1, exchange="okx", environment="demo", account_id="a",
            symbol_results=[
                SymbolExecutionResult("BTC-USDT-SWAP", ExecutionStatus.HOLD),
                SymbolExecutionResult("ETH-USDT-SWAP", ExecutionStatus.RISK_REJECTED, error_message="cooldown"),
            ],
        )
        self.assertEqual(agg_hold.status, ExecutionStatus.RISK_REJECTED)
        self.assertFalse(agg_hold.is_system_error)

        agg_partial = StrategyExecutionResult.aggregate(
            execution_id="e2", strategy_id=1, exchange="okx", environment="demo", account_id="a",
            symbol_results=[
                SymbolExecutionResult("BTC-USDT-SWAP", ExecutionStatus.SUCCESS),
                SymbolExecutionResult("ETH-USDT-SWAP", ExecutionStatus.ORDER_FAILED, error_message="err1"),
                SymbolExecutionResult("SOL-USDT-SWAP", ExecutionStatus.ORDER_FAILED, error_message="err2"),
            ],
        )
        self.assertEqual(agg_partial.status, ExecutionStatus.PARTIAL_SUCCESS)
        self.assertTrue(agg_partial.is_system_error)

        db = self.Session()
        s = Strategy(name="S", enabled=True, prompt_template="t", max_consecutive_errors=5, consecutive_errors=2)
        db.add(s)
        db.commit()
        _record_strategy_outcome(db, s, had_error=agg_partial.is_system_error, error_reason=agg_partial.error_message)
        self.assertEqual(s.consecutive_errors, 3)  # Incremented by 1 for the round, not 2!
        _record_strategy_outcome(db, s, had_error=agg_hold.is_system_error)
        self.assertEqual(s.consecutive_errors, 0)  # Reset on non-error round
        db.close()

    def test_fail_closed_when_fetch_open_orders_fails(self):
        db = self.Session()
        s = Strategy(name="FC", enabled=True, exchange="okx", prompt_template="t", position_usdt=100.0, leverage=3)
        db.add(s)
        db.commit()

        ctx = ExecutionContext("okx", "demo", "acct", s.id, "exec-fc", "v1", utc_now())
        adapter = MagicMock()
        adapter.get_market_specs.return_value = MarketSpecs(
            "okx", "BTC-USDT-SWAP", "BTC/USDT:USDT", "BTC", "USDT", "USDT",
            "linear", Decimal("0.01"), Decimal("0.1"), Decimal("1"), Decimal("1"),
        )
        adapter.fetch_open_orders.side_effect = ExchangeConnectionError("timeout")

        log = StrategyLog(strategy_id=s.id, symbol="BTC-USDT-SWAP")
        res = execute_open_with_adapter(
            db, context=ctx, adapter=adapter, strategy=s,
            symbol="BTC-USDT-SWAP", side="long", current_price=100.0, equity=1000.0,
            live_positions=[], log=log, ai_tp_price=110.0, ai_sl_price=95.0, confidence=80,
        )
        self.assertEqual(res.status, ExecutionStatus.DATA_ERROR)
        adapter.place_order.assert_not_called()
        db.close()


if __name__ == "__main__":
    unittest.main()
