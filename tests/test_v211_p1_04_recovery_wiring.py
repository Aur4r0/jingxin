"""Lifecycle integration tests for P1-04: Startup & periodic unfinished order recovery."""

from __future__ import annotations

import os
import tempfile
import unittest
from decimal import Decimal
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.adapters.base import ExchangeAdapter, MarketSpecs
from app.adapters.factory import clear_adapter_factory_overrides, register_adapter_factory_override
from app.config import encrypt_value
from app.exceptions import ExchangeConnectionError
from app.execution.context import ExecutionContext, VenueCredentials, compute_account_id
from app.execution.order_state import OrderState, ProtectionState
from app.execution.result import ExecutionStatus
from app.execution.runner import execute_open_with_adapter
from app.models import Base, ExecutionIntent, RiskEvent, Strategy, StrategyLog, SystemConfig
from app.risk.account_limits import account_risk_coordinator
from app.time_utils import utc_now


class _RecoveryFakeAdapter(ExchangeAdapter):
    exchange_name = "okx"

    def __init__(self, ctx, creds, *, fetch_order_result=None, fail_fetch_order=False, positions=None):
        super().__init__(ctx, creds)
        self.fetch_order_result = fetch_order_result
        self.fail_fetch_order = fail_fetch_order
        self._positions = list(positions) if positions is not None else []
        self.place_calls = 0
        self.tpsl_calls: list[dict] = []

    def fetch_balance(self):
        return {"total": {"USDT": 10000.0}, "free": {"USDT": 10000.0}}

    def fetch_positions(self, symbol=None):
        return list(self._positions)

    def fetch_open_orders(self, symbol=None):
        return []

    def fetch_order(self, order_id, symbol, *, client_order_id=""):
        if self.fail_fetch_order:
            raise ExchangeConnectionError("exchange unreachable during recovery")
        return dict(self.fetch_order_result or {
            "id": order_id or "ord-rec-1",
            "status": "closed",
            "filled": 2.0,
            "amount": 2.0,
            "average": 100.0,
            "fee": {"cost": 0.05},
        })

    def fetch_ticker(self, symbol):
        return {"last": 100.0}

    def fetch_ohlcv(self, symbol, timeframe="15m", limit=200, since=None):
        return []

    def get_market_specs(self, symbol):
        return MarketSpecs(
            self.context.exchange, "BTC-USDT-SWAP", "BTC/USDT:USDT", "BTC", "USDT", "USDT",
            "linear", Decimal("1"), Decimal("0.1"), Decimal("0.1"), Decimal("0.1"),
        )

    def set_leverage(self, symbol, leverage, side="long"):
        return None

    def place_order(self, symbol, side, amount, leverage, *, client_order_id="", reduce_only=False):
        self.place_calls += 1
        return {"id": f"new-{self.place_calls}", "status": "closed", "filled": float(amount), "amount": float(amount), "average": 100.0}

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


class RecoveryLifecycleTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        db_path = os.path.join(self._tmp.name, "rec.db")
        self.engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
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
            binance_sim_api_key_enc=encrypt_value("bn-sim-k"),
            binance_sim_secret_key_enc=encrypt_value("bn-sim-s"),
        ))
        s = Strategy(
            name="RecStrat", enabled=True, exchange="okx", execution_environment="demo",
            prompt_template="t", symbols_json='["BTC-USDT-SWAP"]',
            position_usdt=200.0, leverage=2,
        )
        db.add(s)
        db.commit()
        self.strategy_id = s.id
        db.close()

        self.okx_acct = compute_account_id("okx", "demo", "okx-sim-k")
        self.bn_acct = compute_account_id("binance", "demo", "bn-sim-k")

    def tearDown(self):
        from app.engine import stop_scheduler
        stop_scheduler()
        clear_adapter_factory_overrides()
        account_risk_coordinator.clear_all()
        self.engine.dispose()
        self._tmp.cleanup()

    def test_01_startup_lifecycle_recovers_unfinished_intents_before_scheduling_and_registers_periodic_job(self):
        from app.engine import start_scheduler, stop_scheduler, scheduler
        from app.execution.order_service import order_service

        db = self.Session()
        db.add(ExecutionIntent(
            intent_id="int-startup-1",
            idempotency_key="idem-startup-1",
            client_order_id="jxst1",
            exchange="okx",
            environment="demo",
            account_id=self.okx_acct,
            strategy_id=self.strategy_id,
            symbol="BTC-USDT-SWAP",
            action="open_long",
            side="long",
            order_state=OrderState.UNKNOWN.value,
            protection_state=ProtectionState.PENDING.value,
            requested_quantity="2",
            filled_quantity="0",
            protected_quantity="0",
            planned_price="100",
            tp_price="110",
            sl_price="95",
        ))
        db.commit()
        db.close()

        call_order: list[str] = []
        created_adapters: list[_RecoveryFakeAdapter] = []

        def fake_adapter_factory(ctx, creds, pub):
            ad = _RecoveryFakeAdapter(
                ctx, creds,
                positions=[{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 2.0}],
            )
            created_adapters.append(ad)
            return ad

        register_adapter_factory_override("okx", fake_adapter_factory)

        orig_recover = order_service.recover_unfinished_intents
        orig_reload = None

        def tracked_recover(*args, **kwargs):
            call_order.append("recover")
            return orig_recover(*args, **kwargs)

        import app.engine as eng_mod
        orig_reload = eng_mod.reload_all_jobs

        def tracked_reload(*args, **kwargs):
            call_order.append("reload_jobs")
            return orig_reload(*args, **kwargs)

        with patch("app.engine.SessionLocal", self.Session), \
             patch.object(order_service, "recover_unfinished_intents", side_effect=tracked_recover), \
             patch.object(eng_mod, "reload_all_jobs", side_effect=tracked_reload):
            start_scheduler()
            periodic_job = scheduler.get_job("reconcile_unfinished_intents")
            stop_scheduler()

        self.assertEqual(call_order[:2], ["recover", "reload_jobs"], "Recovery MUST run before scheduling jobs!")
        self.assertIsNotNone(periodic_job, "Periodic unfinished order reconciliation job MUST be scheduled!")
        self.assertEqual(len(created_adapters), 1)
        self.assertEqual(created_adapters[0].place_calls, 0, "Recovery MUST NOT resubmit orders!")
        self.assertEqual(len(created_adapters[0].tpsl_calls), 1)

        # Verify DB intent reconciled to FILLED + PROTECTED and reservation released!
        db = self.Session()
        intent = db.query(ExecutionIntent).filter(ExecutionIntent.intent_id == "int-startup-1").one()
        self.assertEqual(intent.order_state, OrderState.FILLED.value)
        self.assertEqual(intent.protection_state, ProtectionState.PROTECTED.value)
        self.assertEqual(account_risk_coordinator.reserved_notional(("okx", "demo", self.okx_acct)), Decimal("0"))
        db.close()

    def test_02_recovery_failure_blocks_only_affected_account_and_allows_independent_account(self):
        from app.engine import start_scheduler, stop_scheduler

        db = self.Session()
        db.add(ExecutionIntent(
            intent_id="int-fail-1",
            idempotency_key="idem-fail-1",
            client_order_id="jxfail1",
            exchange="okx",
            environment="demo",
            account_id=self.okx_acct,
            strategy_id=self.strategy_id,
            symbol="BTC-USDT-SWAP",
            action="open_long",
            side="long",
            order_state=OrderState.UNKNOWN.value,
            protection_state=ProtectionState.PENDING.value,
            requested_quantity="2",
            filled_quantity="0",
            protected_quantity="0",
            planned_price="100",
            tp_price="110",
            sl_price="95",
        ))
        db.commit()
        db.close()

        okx_adapter_holder = []

        def failing_okx_factory(ctx, creds, pub):
            ad = _RecoveryFakeAdapter(ctx, creds, fail_fetch_order=True)
            okx_adapter_holder.append(ad)
            return ad

        register_adapter_factory_override("okx", failing_okx_factory)

        with patch("app.engine.SessionLocal", self.Session), \
             patch("app.telegram_notify.send_alert_notification"):
            start_scheduler()
            stop_scheduler()

        # 1. Affected OKX account MUST be blocked from new opens and preserve reservation!
        self.assertEqual(account_risk_coordinator.reserved_notional(("okx", "demo", self.okx_acct)), Decimal("200"))

        db = self.Session()
        strat_okx = db.query(Strategy).filter(Strategy.id == self.strategy_id).one()
        okx_ctx = ExecutionContext("okx", "demo", self.okx_acct, strat_okx.id, "ex-blk", "v1", utc_now())
        okx_creds = VenueCredentials("okx", "demo", "okx-sim-k", "okx-sim-s", "okx-sim-p", "", self.okx_acct, "v1")
        okx_ad = _RecoveryFakeAdapter(okx_ctx, okx_creds)
        log1 = StrategyLog(strategy_id=strat_okx.id, symbol="BTC-USDT-SWAP")
        res_okx = execute_open_with_adapter(
            db, context=okx_ctx, adapter=okx_ad, strategy=strat_okx,
            symbol="BTC-USDT-SWAP", side="long", current_price=100.0, equity=10000.0,
            live_positions=[], log=log1, ai_tp_price=110.0, ai_sl_price=95.0,
            confidence=90, signal_candle_ts=1700005001,
        )
        self.assertEqual(res_okx.status, ExecutionStatus.RISK_REJECTED)
        self.assertEqual(okx_ad.place_calls, 0)

        # Verify RiskEvent logged for recovery failure
        rec_events = db.query(RiskEvent).filter(RiskEvent.event_type == "recovery_failed").all()
        self.assertGreaterEqual(len(rec_events), 1)

        # 2. Independent Binance account MUST NOT be affected!
        strat_bn = Strategy(
            name="BnStrat", enabled=True, exchange="binance", execution_environment="demo",
            prompt_template="t", symbols_json='["BTC-USDT-SWAP"]',
            position_usdt=200.0, leverage=2,
        )
        db.add(strat_bn)
        db.commit()
        bn_ctx = ExecutionContext("binance", "demo", self.bn_acct, strat_bn.id, "ex-bn", "v1", utc_now())
        bn_creds = VenueCredentials("binance", "demo", "bn-sim-k", "bn-sim-s", "", "", self.bn_acct, "v1")
        bn_ad = _RecoveryFakeAdapter(bn_ctx, bn_creds)
        log2 = StrategyLog(strategy_id=strat_bn.id, symbol="BTC-USDT-SWAP")
        res_bn = execute_open_with_adapter(
            db, context=bn_ctx, adapter=bn_ad, strategy=strat_bn,
            symbol="BTC-USDT-SWAP", side="long", current_price=100.0, equity=10000.0,
            live_positions=[], log=log2, ai_tp_price=110.0, ai_sl_price=95.0,
            confidence=90, signal_candle_ts=1700005002,
        )
        self.assertEqual(res_bn.status, ExecutionStatus.SUCCESS)
        self.assertEqual(bn_ad.place_calls, 1)
        db.close()


if __name__ == "__main__":
    unittest.main()
