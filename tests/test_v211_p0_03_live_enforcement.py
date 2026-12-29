"""Integration tests for P0-03: Live trading enablement & preflight enforcement."""

from __future__ import annotations

import os
import tempfile
import unittest
from decimal import Decimal
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.adapters.base import ExchangeAdapter, MarketSpecs
from app.config import encrypt_value
from app.execution.context import ExecutionContext, VenueCredentials, resolve_strategy_environment
from app.execution.order_state import OrderState, ProtectionState
from app.execution.result import ExecutionStatus
from app.models import Base, ExecutionIntent, Strategy, StrategyLog, SystemConfig
from app.risk.account_limits import account_risk_coordinator
from app.risk.preflight import run_preflight_check
from app.time_utils import utc_now


def _candles(n=40, px=100.0):
    ts = 1700000000000
    return [[ts + i * 900_000, px, px + 1.0, px - 1.0, px, 1000.0] for i in range(n)]


class _LiveFakeAdapter(ExchangeAdapter):
    exchange_name = "okx"

    def __init__(self, ctx, creds, *, positions=None):
        super().__init__(ctx, creds)
        self.positions = list(positions or [])
        self.placed_orders: list[dict] = []
        self.closed_orders: list[dict] = []

    def fetch_balance(self):
        return {"total": {"USDT": 10000.0}, "free": {"USDT": 10000.0}}

    def fetch_positions(self, symbol=None):
        return list(self.positions)

    def fetch_open_orders(self, symbol=None):
        return []

    def fetch_order(self, order_id, symbol, *, client_order_id=""):
        return {"id": order_id, "status": "closed", "filled": 1.0, "amount": 1.0, "average": 100.0}

    def fetch_recent_fills(self, symbol, *, since_ms=None, limit=100):
        return []

    def fetch_ticker(self, symbol):
        return {"last": 100.0}

    def fetch_ohlcv(self, symbol, timeframe="15m", limit=200, since=None):
        return _candles(40, 100.0)

    def get_market_specs(self, symbol):
        return MarketSpecs(
            "okx", "BTC-USDT-SWAP", "BTC/USDT:USDT", "BTC", "USDT", "USDT",
            "linear", Decimal("1"), Decimal("0.1"), Decimal("0.1"), Decimal("0.1"),
        )

    def set_leverage(self, symbol, leverage, side="long"):
        return None

    def place_order(self, symbol, side, amount, leverage, *, client_order_id="", reduce_only=False):
        self.placed_orders.append({"env": self.context.environment, "symbol": symbol, "side": side, "amount": amount})
        return {"id": "live-ord-1", "status": "closed", "filled": float(amount), "amount": float(amount), "average": 100.0, "fee": {"cost": 0.05}}

    def close_position(self, symbol, side, amount, *, client_order_id=""):
        self.closed_orders.append({"env": self.context.environment, "symbol": symbol, "side": side, "amount": amount})
        self.positions = []
        return {"id": "live-close-1", "status": "closed", "filled": float(amount), "amount": float(amount), "average": 100.0, "fee": {"cost": 0.02}}

    def place_tp_sl(self, symbol, side, size, tp_price, sl_price):
        return {"tp_order_id": "tp-1", "sl_order_id": "sl-1", "errors": []}

    def cancel_position_tpsl(self, symbol, side):
        return 1

    def cancel_open_orders(self, symbol=None, *, entry_only=False):
        return 0


class LiveEnforcementIntegrationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        db_path = os.path.join(self._tmp.name, "live_enf.db")
        self.engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(bind=self.engine)
        self.Session = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        account_risk_coordinator.clear_all()

        db = self.Session()
        db.add(SystemConfig(
            id=1,
            okx_simulated=True,
            okx_api_key_enc=encrypt_value("live-k"),
            okx_secret_key_enc=encrypt_value("live-s"),
            okx_passphrase_enc=encrypt_value("live-p"),
            okx_sim_api_key_enc=encrypt_value("sim-k"),
            okx_sim_secret_key_enc=encrypt_value("sim-s"),
            okx_sim_passphrase_enc=encrypt_value("sim-p"),
        ))
        db.commit()
        db.close()

    def tearDown(self):
        account_risk_coordinator.clear_all()
        self.engine.dispose()
        self._tmp.cleanup()

    def _create_strategy(self, *, env="live", live_enabled=False, enabled=True):
        db = self.Session()
        s = Strategy(
            name=f"LiveStrat-{env}-{live_enabled}",
            enabled=enabled,
            exchange="okx",
            execution_environment=env,
            live_enabled=live_enabled,
            prompt_template="test {symbol}",
            symbols_json='["BTC-USDT-SWAP"]',
            position_usdt=100.0,
            leverage=2,
            use_ai=True,
        )
        db.add(s)
        db.commit()
        sid = s.id
        db.close()
        return sid

    def test_01_live_strategy_with_live_enabled_false_blocks_open_and_never_falls_back_to_demo(self):
        from app.engine import run_strategy

        sid = self._create_strategy(env="live", live_enabled=False, enabled=True)
        created_adapters: list[_LiveFakeAdapter] = []

        def fake_get_adapter(ctx, creds, public_only=False):
            ad = _LiveFakeAdapter(ctx, creds)
            created_adapters.append(ad)
            return ad

        with patch("app.engine.SessionLocal", self.Session), \
             patch("app.engine.get_adapter", side_effect=fake_get_adapter), \
             patch("app.engine.call_ai", return_value={
                 "action": "long", "confidence": 90, "reasoning": "buy",
                 "tp_price": 110.0, "sl_price": 95.0,
             }):
            res = run_strategy(sid)

        self.assertIsNotNone(res)
        self.assertEqual(res.environment, "live", "Must NOT implicitly switch to demo")
        self.assertEqual(res.status, ExecutionStatus.RISK_REJECTED)
        for ad in created_adapters:
            self.assertEqual(ad.context.environment, "live")
            self.assertEqual(len(ad.placed_orders), 0)

    def test_02_live_strategy_with_live_enabled_false_still_allows_reduce_only_close(self):
        from app.engine import run_strategy
        from app.execution.context import compute_account_id

        sid = self._create_strategy(env="live", live_enabled=False, enabled=True)
        acct_id = compute_account_id("okx", "live", "live-k")
        db = self.Session()
        db.add(ExecutionIntent(
            intent_id="open-live-long-1",
            idempotency_key="idem-live-long-1",
            client_order_id="jxOlivelong1",
            exchange="okx",
            environment="live",
            account_id=acct_id,
            strategy_id=sid,
            symbol="BTC-USDT-SWAP",
            action="open_long",
            side="long",
            order_state="FILLED",
            protection_state="PROTECTED",
            requested_quantity="0.5",
            filled_quantity="0.5",
        ))
        db.commit()
        db.close()
        created_adapters: list[_LiveFakeAdapter] = []

        def fake_get_adapter(ctx, creds, public_only=False):
            ad = _LiveFakeAdapter(ctx, creds, positions=[{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 0.5}])
            created_adapters.append(ad)
            return ad

        with patch("app.engine.SessionLocal", self.Session), \
             patch("app.engine.get_adapter", side_effect=fake_get_adapter), \
             patch("app.engine.call_ai", return_value={
                 "action": "close_long", "confidence": 90, "reasoning": "reduce risk",
                 "tp_price": None, "sl_price": None,
             }):
            res = run_strategy(sid)

        self.assertIsNotNone(res)
        self.assertEqual(res.status, ExecutionStatus.SUCCESS)
        self.assertEqual(len(created_adapters[0].closed_orders), 1)

    def test_03_live_strategy_blocked_when_preflight_unknown_order_exists(self):
        from app.engine import run_strategy
        from app.execution.context import compute_account_id

        sid = self._create_strategy(env="live", live_enabled=True, enabled=True)
        acct_id = compute_account_id("okx", "live", "live-k")
        db = self.Session()
        db.add(ExecutionIntent(
            intent_id="unk-live-1",
            idempotency_key="idem-unk-live-1",
            client_order_id="jxunk1",
            exchange="okx",
            environment="live",
            account_id=acct_id,
            strategy_id=sid,
            symbol="BTC-USDT-SWAP",
            action="open_long",
            side="long",
            order_state=OrderState.UNKNOWN.value,
            protection_state=ProtectionState.PENDING.value,
        ))
        db.commit()
        db.close()

        created_adapters: list[_LiveFakeAdapter] = []

        def fake_get_adapter(ctx, creds, public_only=False):
            ad = _LiveFakeAdapter(ctx, creds)
            created_adapters.append(ad)
            return ad

        with patch("app.engine.SessionLocal", self.Session), \
             patch("app.engine.get_adapter", side_effect=fake_get_adapter), \
             patch("app.engine.call_ai", return_value={
                 "action": "long", "confidence": 90, "reasoning": "buy",
                 "tp_price": 110.0, "sl_price": 95.0,
             }):
            res = run_strategy(sid)

        self.assertEqual(res.status, ExecutionStatus.RISK_REJECTED)
        self.assertEqual(len(created_adapters[0].placed_orders), 0)

    def test_04_live_strategy_allowed_when_live_enabled_true_and_preflight_passes(self):
        from app.accounting.pnl_service import LedgerSyncStatus, record_ledger_sync_state
        from app.engine import run_strategy
        from app.execution.context import compute_account_id
        from app.time_utils import utc_now_naive

        sid = self._create_strategy(env="live", live_enabled=True, enabled=True)
        db = self.Session()
        record_ledger_sync_state(
            db, exchange="okx", environment="live", account_id=compute_account_id("okx", "live", "live-k"),
            status=LedgerSyncStatus.OK, success_at=utc_now_naive(), is_complete=True,
        )
        db.close()
        created_adapters: list[_LiveFakeAdapter] = []

        def fake_get_adapter(ctx, creds, public_only=False):
            ad = _LiveFakeAdapter(ctx, creds)
            created_adapters.append(ad)
            return ad

        with patch("app.engine.SessionLocal", self.Session), \
             patch("app.engine.get_adapter", side_effect=fake_get_adapter), \
             patch("app.engine.call_ai", return_value={
                 "action": "long", "confidence": 90, "reasoning": "buy",
                 "tp_price": 110.0, "sl_price": 95.0,
             }):
            res = run_strategy(sid)

        self.assertEqual(res.status, ExecutionStatus.SUCCESS)
        self.assertEqual(len(created_adapters[0].placed_orders), 1)
        self.assertEqual(created_adapters[0].placed_orders[0]["env"], "live")

    def test_05_startup_reload_all_jobs_does_not_schedule_unauthorized_live_strategy(self):
        from app.engine import reload_all_jobs, scheduler

        sid = self._create_strategy(env="live", live_enabled=False, enabled=True)
        with patch("app.engine.SessionLocal", self.Session):
            reload_all_jobs()
            job = scheduler.get_job(f"strategy_{sid}")
        # Clean up any scheduler jobs
        for j in list(scheduler.get_jobs()):
            j.remove()

        self.assertIsNone(job, "Unauthorized live strategy (live_enabled=False) MUST NOT be scheduled on startup!")

    def test_06_api_rejects_creating_updating_or_toggling_unauthorized_live_strategy(self):
        from fastapi import HTTPException
        from app.routers.strategies import create_strategy, toggle_strategy, update_strategy
        from app.schemas import StrategyCreate, StrategyUpdate

        db = self.Session()
        try:
            # 1. Create with enabled=True, execution_environment='live', live_enabled=False -> MUST reject!
            with self.assertRaises(HTTPException) as ctx1:
                create_strategy(StrategyCreate(
                    name="BadLiveCreate",
                    enabled=True,
                    exchange="okx",
                    execution_environment="live",
                    live_enabled=False,
                    prompt_template="t",
                    symbols=["BTC-USDT-SWAP"],
                ), db=db)
            self.assertIn(ctx1.exception.status_code, (400, 403, 409))

            # 2. Create disabled live strategy (allowed as draft), then try to toggle enabled -> MUST reject!
            created = create_strategy(StrategyCreate(
                name="DraftLive",
                enabled=False,
                exchange="okx",
                execution_environment="live",
                live_enabled=False,
                prompt_template="t",
                symbols=["BTC-USDT-SWAP"],
            ), db=db)
            with self.assertRaises(HTTPException) as ctx2:
                toggle_strategy(created.id, db=db)
            self.assertIn(ctx2.exception.status_code, (400, 403, 409))

            # 3. Try to update enabled=True while live_enabled=False -> MUST reject!
            with self.assertRaises(HTTPException) as ctx3:
                update_strategy(created.id, StrategyUpdate(enabled=True), db=db)
            self.assertIn(ctx3.exception.status_code, (400, 403, 409))
        finally:
            db.close()

    def test_07_preflight_reports_live_strategy_cannot_run_when_live_enabled_false(self):
        db = self.Session()
        try:
            strat = Strategy(
                name="PreflightLiveCheck",
                enabled=False,
                exchange="okx",
                execution_environment="live",
                live_enabled=False,
                prompt_template="t",
                symbols_json='["BTC-USDT-SWAP"]',
                position_usdt=100.0,
                leverage=2,
            )
            db.add(strat)
            db.commit()
            ctx = ExecutionContext("okx", "live", "acct-1", strat.id, "e1", "v1", utc_now())
            creds = VenueCredentials("okx", "live", "live-k", "live-s", "live-p", "", "acct-1", "v1")
            ad = _LiveFakeAdapter(ctx, creds)
            res = run_preflight_check(
                db, exchange="okx", environment="live", symbols=["BTC-USDT-SWAP"],
                strategy=strat, adapter_override=ad,
            )
            self.assertFalse(res["ok"])
            self.assertFalse(res["can_enable_live"])
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
