"""v2.1.2 P0-01 tests: Persistent scoped LedgerSyncState, 7 states, migration, and real run_strategy isolation."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.accounting.pnl_service import (
    LedgerSyncStatus,
    compute_today_pnl_for_risk,
    get_scoped_ledger_sync_state,
    record_ledger_sync_state,
)
from app.adapters.base import ExchangeAdapter, MarketSpecs
from app.adapters.factory import clear_adapter_factory_overrides, register_adapter_factory_override
from app.config import encrypt_value
from app.execution.context import compute_account_id
from app.migrations import run_sqlite_migrations
from app.models import Base, ExecutionFill, LedgerSyncState, Strategy, StrategyLog, SystemConfig
from app.reports import build_ledger_report
from app.risk.account_limits import account_risk_coordinator
from app.risk.preflight import run_preflight_check
from app.risk_overview import build_risk_overview
from app.runtime_status import _status as runtime_status_dict, record as runtime_record
from app.time_utils import utc_day_start_naive, utc_now_naive


class _RunStrategyFakeAdapter(ExchangeAdapter):
    exchange_name = "okx"

    def __init__(self, ctx, creds):
        super().__init__(ctx, creds)
        self.exchange_name = ctx.exchange
        self.placed_orders: list[dict] = []

    def fetch_balance(self):
        return {"total": {"USDT": 10000.0}, "free": {"USDT": 10000.0}}

    def fetch_positions(self, symbol=None):
        return []

    def fetch_open_orders(self, symbol=None):
        return []

    def fetch_order(self, order_id, symbol, *, client_order_id=""):
        return {"id": order_id or "ord-1", "status": "closed", "filled": 1.0, "amount": 1.0, "average": 100.0}

    def fetch_ticker(self, symbol):
        return {"last": 100.0}

    def fetch_ohlcv(self, symbol, timeframe="15m", limit=200, since=None):
        # 40 deterministic candles so indicator calculation succeeds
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
        self.placed_orders.append({
            "exchange": self.context.exchange,
            "environment": self.context.environment,
            "account_id": self.context.account_id,
            "symbol": symbol,
            "side": side,
            "amount": amount,
        })
        return {"id": f"ord-{len(self.placed_orders)}", "status": "closed", "filled": float(amount), "amount": float(amount), "average": 100.0}

    def close_position(self, symbol, side, amount, *, client_order_id=""):
        return {"id": "c1", "status": "closed", "filled": float(amount)}

    def place_tp_sl(self, symbol, side, size, tp_price, sl_price):
        return {"tp_order_id": "tp-1", "sl_order_id": "sl-1", "errors": []}

    def cancel_position_tpsl(self, symbol, side):
        return 0

    def cancel_open_orders(self, symbol=None, *, entry_only=False):
        return 0


class LedgerSyncStateP001Tests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "p001.db")
        self.engine = create_engine(f"sqlite:///{self.db_path}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(bind=self.engine)
        self.Session = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)
        account_risk_coordinator.clear_all()
        clear_adapter_factory_overrides()
        runtime_status_dict.clear()

        db = self.Session()
        db.add(SystemConfig(
            id=1,
            okx_simulated=True,
            okx_sim_api_key_enc=encrypt_value("okx-demo-key-A"),
            okx_sim_secret_key_enc=encrypt_value("okx-demo-sec-A"),
            okx_sim_passphrase_enc=encrypt_value("okx-demo-pass-A"),
            okx_api_key_enc=encrypt_value("okx-live-key-1"),
            okx_secret_key_enc=encrypt_value("okx-live-sec-1"),
            okx_passphrase_enc=encrypt_value("okx-live-pass-1"),
            binance_sim_api_key_enc=encrypt_value("bn-demo-key-1"),
            binance_sim_secret_key_enc=encrypt_value("bn-demo-sec-1"),
            ai_default_api_key_enc=encrypt_value("fake-ai-key"),
        ))
        db.commit()
        db.close()

        self.okx_demo_acct_a = compute_account_id("okx", "demo", "okx-demo-key-A")
        self.okx_demo_acct_b = compute_account_id("okx", "demo", "okx-demo-key-B")
        self.okx_live_acct = compute_account_id("okx", "live", "okx-live-key-1")
        self.bn_demo_acct = compute_account_id("binance", "demo", "bn-demo-key-1")

    def tearDown(self):
        clear_adapter_factory_overrides()
        account_risk_coordinator.clear_all()
        runtime_status_dict.clear()
        self.engine.dispose()
        self._tmp.cleanup()

    def _run_real_strategy(self, strategy_id: int) -> tuple[_RunStrategyFakeAdapter | None, list[StrategyLog]]:
        from app.engine import run_strategy

        created: list[_RunStrategyFakeAdapter] = []

        def _factory(ctx, creds, public_only=False):
            ad = _RunStrategyFakeAdapter(ctx, creds)
            created.append(ad)
            return ad

        for ex in ("okx", "binance", "bybit"):
            register_adapter_factory_override(ex, _factory)

        ai_decision = {
            "action": "long",
            "confidence": 90,
            "tp_price": 110.0,
            "sl_price": 95.0,
            "reasoning": "test signal",
        }
        with patch("app.engine.SessionLocal", self.Session), \
             patch("app.engine.call_ai", return_value=ai_decision):
            run_strategy(strategy_id)

        db = self.Session()
        logs = db.query(StrategyLog).filter(StrategyLog.strategy_id == strategy_id).order_by(StrategyLog.id.asc()).all()
        db.close()
        return (created[-1] if created else None), logs

    def _create_strategy(self, db, *, name: str, exchange: str = "okx", env: str = "demo", live_enabled: bool = False) -> Strategy:
        s = Strategy(
            name=name,
            enabled=True,
            exchange=exchange,
            execution_environment=env,
            live_enabled=live_enabled,
            prompt_template="test {symbol} {current_price}",
            symbols_json='["BTC-USDT-SWAP"]',
            position_usdt=100.0,
            leverage=2,
            max_daily_loss_pct=5.0,
            use_ai=True,
        )
        db.add(s)
        db.commit()
        db.refresh(s)
        return s

    def test_01_seven_states_persistence_and_utc_window_fields(self):
        db = self.Session()
        now = utc_now_naive()
        day_start = utc_day_start_naive(now)

        # 1. NEVER_SYNCED (no row)
        info = get_scoped_ledger_sync_state(db, exchange="okx", environment="demo", account_id="acct-7", now_utc=now)
        self.assertEqual(info.status, LedgerSyncStatus.NEVER_SYNCED)
        self.assertFalse(info.trusted)

        # 2. SYNCING
        record_ledger_sync_state(db, exchange="okx", environment="demo", account_id="acct-7", status=LedgerSyncStatus.SYNCING, attempt_at=now)
        info = get_scoped_ledger_sync_state(db, exchange="okx", environment="demo", account_id="acct-7", now_utc=now)
        self.assertEqual(info.status, LedgerSyncStatus.SYNCING)
        self.assertFalse(info.trusted)
        self.assertIsNotNone(info.last_attempt_at)

        # 3. OK (complete + covers UTC day window)
        record_ledger_sync_state(
            db, exchange="okx", environment="demo", account_id="acct-7",
            status=LedgerSyncStatus.OK, attempt_at=now, success_at=now,
            covered_utc_day_start=day_start, covered_utc_day_end=now, is_complete=True,
        )
        info = get_scoped_ledger_sync_state(db, exchange="okx", environment="demo", account_id="acct-7", now_utc=now)
        self.assertEqual(info.status, LedgerSyncStatus.OK)
        self.assertTrue(info.trusted)
        self.assertTrue(info.is_complete)
        self.assertEqual(info.covered_utc_day_start, day_start)
        self.assertEqual(info.covered_utc_day_end, now)

        # 4. STALE (age exceeds max_sync_age_minutes)
        future = now + timedelta(minutes=30)
        info_stale = get_scoped_ledger_sync_state(db, exchange="okx", environment="demo", account_id="acct-7", now_utc=future)
        self.assertEqual(info_stale.status, LedgerSyncStatus.STALE)
        self.assertFalse(info_stale.trusted)

        # 4b. STALE (UTC day rolled over -> yesterday window does not cover today)
        next_day = day_start + timedelta(days=1, minutes=1)
        info_rollover = get_scoped_ledger_sync_state(
            db, exchange="okx", environment="demo", account_id="acct-7",
            now_utc=next_day, max_sync_age_minutes=2000,
        )
        self.assertEqual(info_rollover.status, LedgerSyncStatus.STALE)
        self.assertFalse(info_rollover.trusted)

        # 5. PARTIAL
        record_ledger_sync_state(
            db, exchange="okx", environment="demo", account_id="acct-7",
            status=LedgerSyncStatus.PARTIAL, is_complete=False, error_message="pagination truncated",
        )
        info_partial = get_scoped_ledger_sync_state(db, exchange="okx", environment="demo", account_id="acct-7", now_utc=now)
        self.assertEqual(info_partial.status, LedgerSyncStatus.PARTIAL)
        self.assertFalse(info_partial.trusted)
        self.assertIn("pagination", info_partial.error_message)

        # 6. FAILED
        record_ledger_sync_state(
            db, exchange="okx", environment="demo", account_id="acct-7",
            status=LedgerSyncStatus.FAILED, is_complete=False, error_message="network timeout",
        )
        info_failed = get_scoped_ledger_sync_state(db, exchange="okx", environment="demo", account_id="acct-7", now_utc=now)
        self.assertEqual(info_failed.status, LedgerSyncStatus.FAILED)
        self.assertFalse(info_failed.trusted)

        # 7. UNSUPPORTED
        record_ledger_sync_state(
            db, exchange="binance", environment="live", account_id="acct-bn",
            status=LedgerSyncStatus.UNSUPPORTED, is_complete=False, error_message="not implemented",
        )
        info_unsup = get_scoped_ledger_sync_state(db, exchange="binance", environment="live", account_id="acct-bn", now_utc=now)
        self.assertEqual(info_unsup.status, LedgerSyncStatus.UNSUPPORTED)
        self.assertFalse(info_unsup.trusted)

        # Unique key enforced: only 1 row for okx/demo/acct-7
        self.assertEqual(
            db.query(LedgerSyncState).filter_by(exchange="okx", environment="demo", account_id="acct-7").count(),
            1,
        )
        db.close()

    def test_02_legacy_db_migration_and_never_trust_historical_fills_or_global_runtime(self):
        legacy_path = os.path.join(self._tmp.name, "legacy_v210.db")
        conn = sqlite3.connect(legacy_path)
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE execution_fills (
                id INTEGER PRIMARY KEY,
                exchange VARCHAR(20) DEFAULT 'okx',
                environment VARCHAR(10) NOT NULL,
                account_key VARCHAR(64) NOT NULL,
                strategy_id INTEGER,
                symbol VARCHAR(50) NOT NULL,
                order_id VARCHAR(100) NOT NULL,
                fill_id VARCHAR(100) NOT NULL,
                bill_id VARCHAR(100) DEFAULT '',
                side VARCHAR(10) NOT NULL,
                position_side VARCHAR(10) DEFAULT '',
                subtype VARCHAR(20) DEFAULT '',
                price VARCHAR(80) NOT NULL,
                contracts VARCHAR(80) NOT NULL,
                realized_pnl VARCHAR(80),
                fee_signed VARCHAR(80),
                funding_fee VARCHAR(80),
                fee_currency VARCHAR(20) DEFAULT 'USDT',
                filled_at DATETIME NOT NULL,
                source VARCHAR(30) DEFAULT 'okx_fills_history'
            )
        """)
        now = utc_now_naive()
        cur.execute(
            "INSERT INTO execution_fills (exchange, environment, account_key, symbol, order_id, fill_id, side, price, contracts, realized_pnl, fee_signed, fee_currency, filled_at) "
            "VALUES ('okx', 'live', 'legacy-acct', 'BTC-USDT-SWAP', 'o1', 'f1', 'sell', '100', '1', '50', '-0.1', 'USDT', ?)",
            (now.isoformat(sep=" "),),
        )
        conn.commit()
        conn.close()

        # Run idempotent migration (twice to verify idempotency)
        run_sqlite_migrations(legacy_path)
        run_sqlite_migrations(legacy_path)

        # Even if process-global runtime_status['fills'] is True AND historical fills exist,
        # migrated DB MUST return NEVER_SYNCED & confirmed=False!
        runtime_record("fills", True, "global fake ok")
        eng = create_engine(f"sqlite:///{legacy_path}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(eng)
        Sess = sessionmaker(bind=eng)
        db = Sess()
        summary = compute_today_pnl_for_risk(
            db, exchange="okx", environment="live", account_id="legacy-acct", now_utc=now,
        )
        self.assertEqual(summary.data_status, LedgerSyncStatus.NEVER_SYNCED.value)
        self.assertFalse(summary.confirmed)
        self.assertEqual(summary.fills_count, 1)
        db.close()
        eng.dispose()

    def test_03_run_strategy_okx_demo_live_cross_exchange_and_account_isolation(self):
        db = self.Session()
        now = utc_now_naive()
        # Mark ONLY okx/demo/acct-A as OK (even with 0 fills!)
        record_ledger_sync_state(
            db, exchange="okx", environment="demo", account_id=self.okx_demo_acct_a,
            status=LedgerSyncStatus.OK, success_at=now, is_complete=True,
        )
        # Also set global runtime_status['fills'] = True to prove it NEVER leaks!
        runtime_record("fills", True, "okx demo ok")

        s_okx_demo_id = self._create_strategy(db, name="OKX-Demo", exchange="okx", env="demo").id
        s_okx_live_id = self._create_strategy(db, name="OKX-Live", exchange="okx", env="live", live_enabled=True).id
        s_bn_demo_id = self._create_strategy(db, name="BN-Demo", exchange="binance", env="demo").id
        db.close()

        # 1. OKX demo with zero fills + OK LedgerSyncState -> ALLOWED to open!
        ad_demo, logs_demo = self._run_real_strategy(s_okx_demo_id)
        self.assertIsNotNone(ad_demo)
        self.assertEqual(len(ad_demo.placed_orders), 1)
        self.assertEqual(logs_demo[-1].execution_status, "SUCCESS")

        # 2. OKX live (never synced) -> BLOCKED by daily loss Fail Closed!
        ad_live, logs_live = self._run_real_strategy(s_okx_live_id)
        self.assertEqual(len(ad_live.placed_orders) if ad_live else 0, 0)
        self.assertEqual(logs_live[-1].execution_status, "RISK_REJECTED")

        # 3. Cross-exchange Binance demo (never synced) -> BLOCKED!
        ad_bn, logs_bn = self._run_real_strategy(s_bn_demo_id)
        self.assertEqual(len(ad_bn.placed_orders) if ad_bn else 0, 0)
        self.assertEqual(logs_bn[-1].execution_status, "RISK_REJECTED")

        # 4. Different OKX demo account (rotate API key to acct-B) -> BLOCKED even though acct-A was OK!
        db = self.Session()
        cfg = db.query(SystemConfig).first()
        cfg.okx_sim_api_key_enc = encrypt_value("okx-demo-key-B")
        db.commit()
        s_okx_demo_b_id = self._create_strategy(db, name="OKX-Demo-B", exchange="okx", env="demo").id
        db.close()

        ad_b, logs_b = self._run_real_strategy(s_okx_demo_b_id)
        self.assertEqual(len(ad_b.placed_orders) if ad_b else 0, 0)
        self.assertEqual(logs_b[-1].execution_status, "RISK_REJECTED")

    def test_04_run_strategy_restart_ui_switch_stale_failed_partial_and_unified_reports(self):
        from app.engine import sync_fills_job

        db = self.Session()
        now = utc_now_naive()
        record_ledger_sync_state(
            db, exchange="okx", environment="demo", account_id=self.okx_demo_acct_a,
            status=LedgerSyncStatus.OK, success_at=now, is_complete=True,
        )
        s_demo_id = self._create_strategy(db, name="OKX-Demo-Persist", exchange="okx", env="demo").id
        db.close()

        # 1. Simulate restart: wipe runtime_status completely, reopen fresh engine/Session
        runtime_status_dict.clear()
        account_risk_coordinator.clear_all()

        # 2. Simulate UI switch to live view + sync_fills_job running
        db = self.Session()
        cfg = db.query(SystemConfig).first()
        cfg.okx_simulated = False  # UI switched to live
        db.commit()
        db.close()

        with patch("app.engine.SessionLocal", self.Session):
            sync_fills_job()

        # Verify okx/live was marked UNSUPPORTED while okx/demo remained OK!
        db = self.Session()
        live_st = get_scoped_ledger_sync_state(db, exchange="okx", environment="live", account_id=self.okx_live_acct)
        demo_st = get_scoped_ledger_sync_state(db, exchange="okx", environment="demo", account_id=self.okx_demo_acct_a)
        self.assertEqual(live_st.status, LedgerSyncStatus.UNSUPPORTED)
        self.assertEqual(demo_st.status, LedgerSyncStatus.OK)
        self.assertTrue(demo_st.trusted)

        # Unified health/risk overview & ledger report & preflight agree for both scopes!
        ov_live = build_risk_overview(db, exchange="okx", environment="live", account_id=self.okx_live_acct)
        rep_live = build_ledger_report(db, days=7, exchange="okx", environment="live", account_id=self.okx_live_acct, aggregate=False)
        s_demo_obj = db.query(Strategy).filter(Strategy.id == s_demo_id).one()
        pf_live = run_preflight_check(db, exchange="okx", environment="live", strategy=s_demo_obj, adapter_override=_RunStrategyFakeAdapter(
            type("C", (), {"exchange": "okx", "environment": "live", "account_id": self.okx_live_acct})(), None
        ))
        self.assertFalse(ov_live["today_pnl_confirmed"])
        self.assertEqual(ov_live["today_pnl_status"], "UNSUPPORTED")
        self.assertEqual(ov_live["health_status"], "UNKNOWN")
        self.assertFalse(rep_live["confirmed"])
        self.assertEqual(rep_live["data_status"], "UNSUPPORTED")
        fill_item = [i for i in pf_live["items"] if i["key"] == "fill_ledger"][0]
        self.assertFalse(fill_item["passed"])
        self.assertEqual(fill_item["level"], "blocker")
        db.close()

        # Demo strategy STILL succeeds after restart & UI switch!
        ad_ok, logs_ok = self._run_real_strategy(s_demo_id)
        self.assertEqual(len(ad_ok.placed_orders), 1)
        self.assertEqual(logs_ok[-1].execution_status, "SUCCESS")

        # 3. STALE -> blocked in real run_strategy
        db = self.Session()
        old_ts = utc_now_naive() - timedelta(minutes=30)
        record_ledger_sync_state(
            db, exchange="okx", environment="demo", account_id=self.okx_demo_acct_a,
            status=LedgerSyncStatus.OK, success_at=old_ts,
            covered_utc_day_start=utc_day_start_naive(old_ts), covered_utc_day_end=old_ts,
            is_complete=True,
        )
        s_stale_id = self._create_strategy(db, name="OKX-Stale", exchange="okx", env="demo").id
        db.close()
        ad_st, logs_st = self._run_real_strategy(s_stale_id)
        self.assertEqual(len(ad_st.placed_orders), 0)
        self.assertEqual(logs_st[-1].execution_status, "RISK_REJECTED")

        # 4. FAILED (even with historical fill present) -> blocked in real run_strategy
        db = self.Session()
        db.add(ExecutionFill(
            exchange="okx", environment="demo", account_key=self.okx_demo_acct_a,
            symbol="BTC-USDT-SWAP", order_id="o-hist", fill_id="f-hist", side="sell",
            price="100", contracts="1", realized_pnl="10", fee_signed="-0.1",
            fee_currency="USDT", filled_at=utc_now_naive(),
        ))
        record_ledger_sync_state(
            db, exchange="okx", environment="demo", account_id=self.okx_demo_acct_a,
            status=LedgerSyncStatus.FAILED, is_complete=False, error_message="sync boom",
        )
        s_fail_id = self._create_strategy(db, name="OKX-Failed", exchange="okx", env="demo").id
        db.close()
        ad_fl, logs_fl = self._run_real_strategy(s_fail_id)
        self.assertEqual(len(ad_fl.placed_orders), 0)
        self.assertEqual(logs_fl[-1].execution_status, "RISK_REJECTED")

        # 5. PARTIAL -> blocked in real run_strategy
        db = self.Session()
        record_ledger_sync_state(
            db, exchange="okx", environment="demo", account_id=self.okx_demo_acct_a,
            status=LedgerSyncStatus.PARTIAL, is_complete=False, error_message="incomplete pages",
        )
        s_part_id = self._create_strategy(db, name="OKX-Partial", exchange="okx", env="demo").id
        db.close()
        ad_pt, logs_pt = self._run_real_strategy(s_part_id)
        self.assertEqual(len(ad_pt.placed_orders), 0)
        self.assertEqual(logs_pt[-1].execution_status, "RISK_REJECTED")


if __name__ == "__main__":
    unittest.main()
