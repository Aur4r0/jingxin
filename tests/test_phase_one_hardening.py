"""Phase 1 hardening tests: risk guard, contract sizing, idempotency, credential isolation, circuit breaker."""

import unittest
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models import Base, Strategy, StrategyLog, SystemConfig, Trade
from app.risk_guard import (
    MAX_HARD_LEVERAGE,
    calc_risk_reward_ratio,
    check_open_risk,
    make_client_order_id,
    size_order_with_contract,
)


class RiskGuardUnitTests(unittest.TestCase):
    def _strategy(self, **overrides):
        base = dict(
            id=1,
            name="测试策略",
            leverage=3,
            min_confidence=0,
            cooldown_minutes=0,
            max_open_positions=0,
            max_daily_loss_pct=0.0,
            min_rr_ratio=0.0,
            position_usdt=100.0,
            max_position_pct=10.0,
            max_consecutive_errors=3,
            consecutive_errors=0,
            enabled=True,
        )
        base.update(overrides)
        return SimpleNamespace(**base)

    def test_leverage_hard_cap(self):
        s = self._strategy(leverage=MAX_HARD_LEVERAGE + 5)
        decision = check_open_risk(
            strategy=s, symbol="BTC-USDT-SWAP", side="long", confidence=80,
            entry_price=100.0, tp_price=110.0, sl_price=95.0,
            equity=1000.0, all_positions=[],
        )
        self.assertFalse(decision.allowed)
        self.assertIn("安全上限", decision.reason)

    def test_confidence_threshold(self):
        s = self._strategy(min_confidence=70)
        decision = check_open_risk(
            strategy=s, symbol="BTC-USDT-SWAP", side="long", confidence=60,
            entry_price=100.0, tp_price=110.0, sl_price=95.0,
            equity=1000.0, all_positions=[],
        )
        self.assertFalse(decision.allowed)
        self.assertIn("置信度", decision.reason)

    def test_cooldown_blocks_recent_reopen(self):
        now = datetime(2026, 12, 25, 12, 0, 0)
        s = self._strategy(cooldown_minutes=30)
        decision = check_open_risk(
            strategy=s, symbol="BTC-USDT-SWAP", side="long", confidence=80,
            entry_price=100.0, tp_price=110.0, sl_price=95.0,
            equity=1000.0, all_positions=[],
            recent_open_time=now - timedelta(minutes=10),
            now_utc=now,
        )
        self.assertFalse(decision.allowed)
        self.assertIn("冷却期", decision.reason)

    def test_max_open_positions(self):
        s = self._strategy(max_open_positions=2)
        positions = [
            {"symbol": "ETH-USDT-SWAP", "side": "long", "contracts": 1},
            {"symbol": "SOL-USDT-SWAP", "side": "short", "contracts": 2},
        ]
        decision = check_open_risk(
            strategy=s, symbol="BTC-USDT-SWAP", side="long", confidence=80,
            entry_price=100.0, tp_price=110.0, sl_price=95.0,
            equity=1000.0, all_positions=positions,
        )
        self.assertFalse(decision.allowed)
        self.assertIn("持仓数", decision.reason)

    def test_daily_loss_circuit_breaker(self):
        s = self._strategy(max_daily_loss_pct=5.0)
        decision = check_open_risk(
            strategy=s, symbol="BTC-USDT-SWAP", side="long", confidence=80,
            entry_price=100.0, tp_price=110.0, sl_price=95.0,
            equity=1000.0, all_positions=[],
            today_realized_pnl=-55.0,
        )
        self.assertFalse(decision.allowed)
        self.assertIn("日亏损上限", decision.reason)

    def test_min_rr_ratio(self):
        self.assertAlmostEqual(calc_risk_reward_ratio("long", 100.0, 106.0, 96.0), 1.5)
        self.assertAlmostEqual(calc_risk_reward_ratio("short", 100.0, 94.0, 103.0), 2.0)
        s = self._strategy(min_rr_ratio=1.5)
        decision = check_open_risk(
            strategy=s, symbol="BTC-USDT-SWAP", side="long", confidence=80,
            entry_price=100.0, tp_price=105.0, sl_price=95.0,
            equity=1000.0, all_positions=[],
        )
        self.assertFalse(decision.allowed)
        self.assertIn("盈亏比", decision.reason)

    def test_client_order_id_deterministic_and_valid(self):
        c1 = make_client_order_id("jxO", 7, "BTC-USDT-SWAP", "long", bucket_seconds=60, now_ts=1700000045)
        c2 = make_client_order_id("jxO", 7, "BTC-USDT-SWAP", "long", bucket_seconds=60, now_ts=1700000095)
        c3 = make_client_order_id("jxO", 7, "BTC-USDT-SWAP", "long", bucket_seconds=60, now_ts=1700000105)
        self.assertEqual(c1, c2)
        self.assertNotEqual(c1, c3)
        self.assertLessEqual(len(c1), 32)
        self.assertTrue(c1.isalnum())

    def test_strict_contract_sizing_deducts_held_and_pending(self):
        market = {
            "info": {
                "instId": "BTC-USDT-SWAP",
                "ctType": "linear",
                "settleCcy": "USDT",
                "ctValCcy": "BTC",
                "ctVal": "0.01",
                "ctMult": "1",
                "lotSz": "0.01",
                "minSz": "0.01",
            }
        }
        # price=100000 -> 1 contract = 1000 USDT; budget=3000 -> 3 contracts max.
        # held=1.5, pending=0.5 -> remaining=1.00
        qty, contract = size_order_with_contract(market, 3000.0, 100000.0, held_contracts=1.5, pending_contracts=0.5)
        self.assertIsNotNone(contract)
        self.assertEqual(qty, Decimal("1.00"))


class CredentialAndEngineHardeningTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)

    def tearDown(self):
        self.engine.dispose()

    def test_demo_mode_never_falls_back_to_live_credentials(self):
        from app.config import encrypt_value
        from app.exchange import _load_okx_config

        db = self.Session()
        db.add(SystemConfig(
            id=1,
            okx_simulated=True,
            okx_api_key_enc=encrypt_value("live-key"),
            okx_secret_key_enc=encrypt_value("live-secret"),
            okx_passphrase_enc=encrypt_value("live-pass"),
            okx_sim_api_key_enc="",
            okx_sim_secret_key_enc="",
            okx_sim_passphrase_enc="",
        ))
        db.commit()
        db.close()

        with patch("app.exchange.SessionLocal", self.Session):
            creds = _load_okx_config()
        self.assertTrue(creds["simulated"])
        self.assertEqual(creds["api_key"], "")
        self.assertEqual(creds["secret"], "")
        self.assertEqual(creds["password"], "")

    def test_system_config_reports_unreadable_secret_warning(self):
        from app.routers.system import _build_config_out

        cfg = SystemConfig(
            id=1,
            okx_simulated=True,
            okx_sim_api_key_enc="not-a-valid-fernet-token",
        )
        out = _build_config_out(cfg)
        self.assertFalse(out.okx_sim_api_key_set)
        self.assertIn("ENCRYPTION_KEY", out.encryption_warning)

    def test_circuit_breaker_disables_strategy_after_threshold(self):
        from app.engine import _record_strategy_outcome

        db = self.Session()
        s = Strategy(
            name="熔断测试",
            enabled=True,
            prompt_template="test",
            symbols_json='["BTC-USDT-SWAP"]',
            max_consecutive_errors=2,
            consecutive_errors=1,
        )
        db.add(s)
        db.commit()
        db.refresh(s)

        with patch("app.engine.update_strategy_job") as mock_job, \
             patch("app.telegram_notify.send_alert_notification") as mock_alert:
            _record_strategy_outcome(db, s, had_error=True, error_reason="timeout")
            db.refresh(s)
            self.assertFalse(s.enabled)
            self.assertEqual(s.consecutive_errors, 2)
            mock_job.assert_called_once_with(s.id)
            mock_alert.assert_called_once()
        db.close()

    def test_execute_close_cancels_stale_tpsl(self):
        from app.engine import _execute_close

        db = self.Session()
        s = Strategy(name="平仓清理", enabled=True, prompt_template="test", symbols_json='["BTC-USDT-SWAP"]')
        db.add(s)
        db.commit()
        db.refresh(s)
        log = StrategyLog(strategy_id=s.id, symbol="BTC-USDT-SWAP", parsed_action="close_long")

        positions = [{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 2}]
        with patch("app.engine.close_position", return_value={"id": "ord-1", "average": 100.0}) as mock_close, \
             patch("app.engine.cancel_position_tpsl", return_value=2) as mock_cancel:
            _execute_close(db, s, "BTC-USDT-SWAP", "long", positions, log)
            mock_close.assert_called_once()
            mock_cancel.assert_called_once_with("BTC-USDT-SWAP", "long")
            self.assertTrue(log.order_placed)
            trade = db.query(Trade).first()
            self.assertIsNotNone(trade)
            self.assertTrue(trade.client_order_id.startswith("jxC"))
        db.close()


if __name__ == "__main__":
    unittest.main()
