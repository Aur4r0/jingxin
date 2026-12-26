"""Offline regression tests for workbench preview & risk display improvements.

Uses isolated in-memory SQLite DB only; never reads secrets, calls exchanges, or starts scheduler.
"""

from __future__ import annotations

import inspect
import re
import subprocess
import unittest
from datetime import datetime
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app as app_pkg
from app.accounting.pnl_service import LedgerSyncStatus, record_ledger_sync_state
from app.config import encrypt_value
from app.main import AuthRequiredMiddleware, app, health_check
from app.migrations import SCHEMA_VERSION
from app.models import Base, EquitySnapshot, Position, Strategy, SystemConfig, get_db
from app.risk_overview import build_risk_overview
from app.runtime_status import record as record_runtime_status
from app.time_utils import utc_day_start_naive, utc_now_naive
from helpers import authenticated_client
from test_phase_two import Scripts


class PreviewAndRiskDisplayTests(unittest.TestCase):
    def setUp(self):
        AuthRequiredMiddleware.login_attempts.clear()
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.db = sessionmaker(bind=self.engine)()
        app.dependency_overrides[get_db] = lambda: self.db
        self.client = authenticated_client()

    def tearDown(self):
        app.dependency_overrides.pop(get_db, None)
        self.db.close()
        self.engine.dispose()

    def test_health_distinguishes_release_version_and_migration_target(self):
        public_client = TestClient(app)
        resp = public_client.get("/api/health")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["version"], app_pkg.__version__)
        self.assertEqual(body["release_version"], app_pkg.__version__)
        self.assertEqual(body["version"], app.version)
        self.assertEqual(body["migration_target_version"], SCHEMA_VERSION)
        self.assertNotIn("schema_version", body)

        # Verify health_check does not hardcode a literal version string
        src = inspect.getsource(health_check)
        self.assertIn("app.version", src)
        self.assertNotIn('"2.1.0"', src)
        self.assertNotIn('"2.1.1"', src)

        # Verify canonical version matches latest released CHANGELOG entry without unauthorized bump
        changelog = (Path(__file__).resolve().parents[1] / "CHANGELOG.md").read_text(encoding="utf-8")
        m = re.search(r"^##\s+\d{4}-\d{2}-\d{2}\s+·\s+v(\d+\.\d+\.\d+)\b", changelog, re.MULTILINE)
        self.assertIsNotNone(m)
        self.assertEqual(app_pkg.__version__, m.group(1))

    def test_overview_marks_aggregate_scope_and_unconfigured_default_demo_as_unknown(self):
        # 1. Absent SystemConfig -> aggregate scope + OKX switch unknown
        html_absent = self.client.get("/overview").text
        self.assertIn("全环境汇总", html_absent)
        self.assertIn("OKX 切换：未知", html_absent)
        self.assertIn(f"静心 · v{app_pkg.__version__}", html_absent)
        self.assertNotIn("静心 · v2.0", html_absent)

        # 2. Default SystemConfig(okx_simulated=True) with NO credentials -> MUST NOT be confirmed demo
        cfg = SystemConfig(id=1, okx_simulated=True)
        self.db.add(cfg)
        self.db.commit()
        html_default_unconfigured = self.client.get("/overview").text
        self.assertIn("全环境汇总", html_default_unconfigured)
        self.assertIn("OKX 切换：未配置（默认模拟）", html_default_unconfigured)

        # 3. Configured simulated credentials -> OKX switch shows 模拟盘, page still shows 全环境汇总
        cfg.okx_sim_api_key_enc = encrypt_value("sim-key")
        cfg.okx_sim_secret_key_enc = encrypt_value("sim-secret")
        cfg.okx_sim_passphrase_enc = encrypt_value("sim-pass")
        self.db.commit()
        html_sim = self.client.get("/overview").text
        self.assertIn("全环境汇总", html_sim)
        self.assertIn("OKX 切换：模拟盘", html_sim)

        # 4. Mixed live + demo positions -> explicitly notes multi-environment aggregate
        self.db.add_all([
            Position(exchange="okx", environment="demo", account_id="acct-d", symbol="BTC-USDT-SWAP", side="long", size=1.0, unrealized_pnl=5.0),
            Position(exchange="okx", environment="live", account_id="acct-l", symbol="ETH-USDT-SWAP", side="short", size=1.0, unrealized_pnl=-2.0),
        ])
        cfg.okx_simulated = False
        self.db.commit()
        html_live_mixed = self.client.get("/overview").text
        self.assertIn("全环境汇总 · 含多环境/未归属数据", html_live_mixed)
        self.assertIn("OKX 切换：实盘 · 真实资金", html_live_mixed)

        # 5. Topbar initial HTML never pre-selects simulated before config loads
        self.assertIn('id="envOptSim" role="radio" aria-checked="false"', html_live_mixed)
        self.assertIn('id="envOptLive" role="radio" aria-checked="false"', html_live_mixed)
        self.assertIn('class="pp-env-hint" id="environmentLabel"', html_live_mixed)
        self.assertIn("交易环境 · 未知", html_live_mixed)

    def test_risk_overview_preserves_numeric_types_and_distinguishes_unsynced_vs_real_zero(self):
        cfg = SystemConfig(
            id=1,
            okx_simulated=True,
            okx_sim_api_key_enc=encrypt_value("sim-key-for-scope"),
            okx_sim_secret_key_enc=encrypt_value("sim-sec-for-scope"),
            okx_sim_passphrase_enc=encrypt_value("sim-pass-for-scope"),
        )
        self.db.add(cfg)
        self.db.add(EquitySnapshot(total_equity=5000.0, available_balance=4800.0, timestamp=datetime(2026, 12, 26)))
        self.db.commit()

        # Overview with no synced positions must show explicit unsynced hint
        html = self.client.get("/overview").text
        self.assertIn("尚未同步持仓盈亏（不按零计）", html)

        # Risk overview API with unsynced ledger & no positions keeps float types AND explicit status flags
        ov = build_risk_overview(self.db, exchange="okx", environment="demo")
        self.assertFalse(ov["today_pnl_confirmed"])
        self.assertFalse(ov["today_pnl_pct_confirmed"])
        self.assertIsInstance(ov["today_net_pnl"], float)
        self.assertIsInstance(ov["today_pnl_pct"], float)
        self.assertIsInstance(ov["total_unrealized_pnl"], float)
        self.assertFalse(ov["total_unrealized_pnl_known"])
        self.assertIn(ov["total_unrealized_pnl_status"], ("NO_POSITIONS", "UNSYNCED"))

        # Position with SQL NULL unrealized_pnl in matching scope keeps float 0.0 AND unrealized_pnl_known=False
        from app.execution.context import build_execution_context
        ctx, _ = build_execution_context(cfg, exchange="okx", environment="demo")
        pos = Position(
            exchange="okx",
            environment="demo",
            account_id=ctx.account_id,
            symbol="BTC-USDT-SWAP",
            side="long",
            size=1.0,
            avg_price=90000.0,
            margin=100.0,
            leverage=5,
        )
        self.db.add(pos)
        self.db.flush()
        self.db.query(Position).filter(Position.id == pos.id).update({"unrealized_pnl": None})
        self.db.commit()

        # Position with SQL NULL unrealized_pnl in matching scope without sync provenance -> filtered as untrusted
        ov_pos = build_risk_overview(self.db, exchange="okx", environment="demo")
        self.assertIsInstance(ov_pos["total_unrealized_pnl"], float)
        self.assertFalse(ov_pos["total_unrealized_pnl_known"])
        self.assertFalse(ov_pos["positions_source_confirmed"])
        self.assertEqual(ov_pos["positions_source_status"], "UNKNOWN")
        self.assertEqual(ov_pos["concentration"], [])
        self.assertEqual(ov_pos["total_notional_est"], 0.0)
        self.assertEqual(ov_pos["untrusted_positions_count"], 1)

        # Confirmed ledger with 0 fills today -> genuine 0.0 with today_pnl_confirmed=True
        # Global-only record("positions", True) without scoped sync provenance MUST NOT mark positions CONFIRMED!
        now = utc_now_naive()
        record_ledger_sync_state(
            self.db,
            exchange="okx",
            environment="demo",
            account_id=ctx.account_id,
            status=LedgerSyncStatus.OK,
            success_at=now,
            covered_utc_day_start=utc_day_start_naive(now),
            covered_utc_day_end=now,
            is_complete=True,
        )
        record_runtime_status("positions", True)
        self.db.query(Position).filter(Position.id == pos.id).update({"unrealized_pnl": 0.0})
        self.db.commit()

        ov_global_only = build_risk_overview(self.db, exchange="okx", environment="demo")
        self.assertTrue(ov_global_only["today_pnl_confirmed"])
        self.assertEqual(ov_global_only["today_net_pnl"], 0.0)
        self.assertFalse(ov_global_only["positions_source_confirmed"])
        self.assertFalse(ov_global_only["total_unrealized_pnl_known"])
        self.assertEqual(ov_global_only["concentration"], [])

    def test_sync_positions_provenance_distinguishes_omitted_explicit_zero_mixed_stale_and_scope(self):
        from unittest.mock import patch
        from app.engine import sync_positions
        from app.exchange import invalidate_exchange_cache
        from app.runtime_status import clear_position_sync_provenance

        clear_position_sync_provenance()
        invalidate_exchange_cache()
        cfg = SystemConfig(
            id=1,
            okx_simulated=True,
            okx_sim_api_key_enc=encrypt_value("sim-prov-key"),
            okx_sim_secret_key_enc=encrypt_value("sim-prov-secret"),
            okx_sim_passphrase_enc=encrypt_value("sim-prov-pass"),
        )
        self.db.add(cfg)
        self.db.commit()

        SessionFactory = sessionmaker(bind=self.engine)

        def _make_fake_okx(rows_or_exc):
            class _FakeClient:
                def __init__(self, params):
                    self.params = params
                    self.has = {}
                    self.session = type("S", (), {"close": lambda self: None})()
                def publicGetPublicInstruments(self, params):
                    return {"data": []}
                def set_markets(self, markets):
                    return None
                def fetch_positions(self):
                    if isinstance(rows_or_exc, Exception):
                        raise rows_or_exc
                    return rows_or_exc
            return _FakeClient

        def _run_sync(rows_or_exc):
            from app.adapters.factory import (
                clear_adapter_factory_overrides,
                invalidate_adapter_cache,
                register_adapter_factory_override,
            )

            class _FakeAdapter:
                def fetch_positions(self):
                    if isinstance(rows_or_exc, Exception):
                        raise rows_or_exc
                    return rows_or_exc

                def fetch_pending_tpsl_map(self):
                    return {}

                def close(self):
                    pass

            invalidate_adapter_cache()
            register_adapter_factory_override("okx", lambda ctx, creds, pub: _FakeAdapter())
            try:
                with patch("app.engine.SessionLocal", SessionFactory):
                    return sync_positions()
            finally:
                clear_adapter_factory_overrides()
                invalidate_adapter_cache()

        # 1. Omitted unrealizedPnl -> DB stores 0.0, source_trusted=True (exposure shown), pnl_known=False (MISSING_VALUE)
        omitted_payload = [{
            "symbol": "BTC/USDT:USDT", "side": "long", "contracts": 1,
            "entryPrice": 90000.0, "leverage": 5, "initialMargin": 100.0,
        }]
        self.assertTrue(_run_sync(omitted_payload))

        self.db.expire_all()
        ov_omitted = build_risk_overview(self.db, exchange="okx", environment="demo")
        self.assertEqual(ov_omitted["total_unrealized_pnl"], 0.0)
        self.assertTrue(ov_omitted["positions_source_confirmed"])
        self.assertFalse(ov_omitted["total_unrealized_pnl_known"])
        self.assertEqual(ov_omitted["total_unrealized_pnl_status"], "MISSING_VALUE")
        self.assertFalse(ov_omitted["concentration"][0]["unrealized_pnl_known"])
        html_omitted = self.client.get("/overview").text
        self.assertIn("未确认", html_omitted)
        self.assertNotIn("持仓未实现盈亏，不是已结算收益", html_omitted)

        # 2. Explicit unrealizedPnl: 0 -> CONFIRMED genuine 0.0 on BOTH overview & risk_overview
        explicit_zero_payload = [{
            "symbol": "BTC/USDT:USDT", "side": "long", "contracts": 1,
            "entryPrice": 90000.0, "unrealizedPnl": 0, "leverage": 5, "initialMargin": 100.0,
        }]
        self.assertTrue(_run_sync(explicit_zero_payload))

        self.db.expire_all()
        ov_zero = build_risk_overview(self.db, exchange="okx", environment="demo")
        self.assertEqual(ov_zero["total_unrealized_pnl"], 0.0)
        self.assertTrue(ov_zero["total_unrealized_pnl_known"])
        self.assertEqual(ov_zero["total_unrealized_pnl_status"], "CONFIRMED")
        self.assertTrue(ov_zero["concentration"][0]["unrealized_pnl_known"])
        html_zero = self.client.get("/overview").text
        self.assertIn("0.00", html_zero)
        self.assertIn("持仓未实现盈亏，不是已结算收益", html_zero)

        # 3. Partial batch deletion (BTC +7, ETH +11 -> delete ETH): scoped, aggregate, AND overview MUST revoke confirmation!
        pair_payload = [
            {"symbol": "BTC/USDT:USDT", "side": "long", "contracts": 1, "entryPrice": 90000.0, "unrealizedPnl": 7.0, "leverage": 5, "initialMargin": 10.0},
            {"symbol": "ETH/USDT:USDT", "side": "short", "contracts": 2, "entryPrice": 3000.0, "unrealizedPnl": 11.0, "leverage": 3, "initialMargin": 20.0},
        ]
        self.assertTrue(_run_sync(pair_payload))
        self.db.query(Position).filter(Position.symbol == "ETH-USDT-SWAP").delete()
        self.db.commit()
        self.db.expire_all()

        for agg in (False, True):
            ov_partial = build_risk_overview(self.db, exchange="okx", environment="demo", aggregate=agg)
            self.assertFalse(ov_partial["positions_source_confirmed"])
            self.assertEqual(ov_partial["positions_source_status"], "UNKNOWN")
            self.assertFalse(ov_partial["total_unrealized_pnl_known"])
            self.assertEqual(ov_partial["concentration"], [])
            self.assertEqual(ov_partial["total_notional_est"], 0.0)
        html_partial = self.client.get("/overview").text
        self.assertNotIn("+7.00", html_partial)
        self.assertIn("未确认", html_partial)

        # 4. Mixed aggregate: one explicit (+12.5) + one omitted -> aggregate known=False (never treat missing as 0)
        mixed_payload = [
            {"symbol": "BTC/USDT:USDT", "side": "long", "contracts": 1, "entryPrice": 90000.0, "unrealizedPnl": 12.5, "leverage": 5, "initialMargin": 100.0},
            {"symbol": "ETH/USDT:USDT", "side": "short", "contracts": 2, "entryPrice": 3000.0, "leverage": 3, "initialMargin": 50.0},
        ]
        self.assertTrue(_run_sync(mixed_payload))

        self.db.expire_all()
        ov_mixed = build_risk_overview(self.db, exchange="okx", environment="demo")
        self.assertFalse(ov_mixed["total_unrealized_pnl_known"])
        self.assertEqual(ov_mixed["total_unrealized_pnl_status"], "MISSING_VALUE")
        self.assertEqual(ov_mixed["total_unrealized_pnl"], 0.0)
        conc_by_sym = {c["symbol"]: c for c in ov_mixed["concentration"]}
        self.assertTrue(conc_by_sym["BTC-USDT-SWAP"]["unrealized_pnl_known"])
        self.assertFalse(conc_by_sym["ETH-USDT-SWAP"]["unrealized_pnl_known"])

        # 5. Subsequent sync_positions() failure retains old positions -> SYNC_FAILED on BOTH overview & risk_overview
        self.assertFalse(_run_sync(RuntimeError("simulated sync failure")))

        self.db.expire_all()
        ov_failed = build_risk_overview(self.db, exchange="okx", environment="demo")
        self.assertFalse(ov_failed["positions_source_confirmed"])
        self.assertEqual(ov_failed["positions_source_status"], "SYNC_FAILED")
        self.assertFalse(ov_failed["total_unrealized_pnl_known"])
        self.assertEqual(ov_failed["total_unrealized_pnl_status"], "SYNC_FAILED")
        self.assertEqual(ov_failed["concentration"], [])
        self.assertEqual(ov_failed["total_notional_est"], 0.0)
        html_failed = self.client.get("/overview").text
        self.assertIn("同步失败", html_failed)

        # 6. Verified empty sync -> positions_source_confirmed=True and NO_POSITIONS
        self.assertTrue(_run_sync([]))
        self.db.expire_all()
        ov_flat = build_risk_overview(self.db, exchange="okx", environment="demo")
        self.assertTrue(ov_flat["positions_source_confirmed"])
        self.assertEqual(ov_flat["positions_source_status"], "NO_POSITIONS")
        self.assertEqual(ov_flat["concentration"], [])

        # 7. Item E: Infinity and bool True in unrealizedPnl must return HTTP 200 valid JSON (never inf or 1.0)
        bad_vals_payload = [
            {"symbol": "BTC/USDT:USDT", "side": "long", "contracts": 1, "entryPrice": 90000.0, "unrealizedPnl": "Infinity", "leverage": 5, "initialMargin": 10.0},
            {"symbol": "ETH/USDT:USDT", "side": "short", "contracts": 1, "entryPrice": 3000.0, "unrealizedPnl": True, "leverage": 3, "initialMargin": 10.0},
        ]
        self.assertTrue(_run_sync(bad_vals_payload))
        for agg_q in ("false", "true"):
            resp_bad = self.client.get(f"/api/risk/overview?exchange=okx&environment=demo&aggregate={agg_q}")
            self.assertEqual(resp_bad.status_code, 200)
            body_bad = resp_bad.json()
            self.assertFalse(body_bad["total_unrealized_pnl_known"])
            self.assertEqual(body_bad["total_unrealized_pnl"], 0.0)
            for item in body_bad["concentration"]:
                self.assertFalse(item["unrealized_pnl_known"])
                self.assertEqual(item["unrealized_pnl"], 0.0)

    def test_base_html_serializes_env_writes_and_requeries_on_failure(self):
        html = self.client.get("/overview").text
        self.assertIn("_envInitController", html)
        self.assertIn("_drainEnvironmentSwitches", html)
        self.assertIn("applyConfigToPill", html)
        self.assertIn("data-okx-env-badge", html)
        self.assertIn("syncEnvironmentBadges", html)
        # Must NOT abort in-flight PUT writes
        self.assertNotIn("_envSwitchController", html)
        risk_html = self.client.get("/risk").text
        self.assertIn("positions_source_confirmed", risk_html)
        self.assertIn("当前已确认空仓", risk_html)
        self.assertNotIn("空仓状态下风险敞口为 0", risk_html)

    def test_midflight_demo_to_live_switch_and_legacy_demo_not_claimed_by_live(self):
        from unittest.mock import patch
        from app.engine import sync_positions
        from app.exchange import invalidate_exchange_cache
        from app.runtime_status import clear_position_sync_provenance, snapshot

        clear_position_sync_provenance()
        invalidate_exchange_cache()
        cfg = SystemConfig(
            id=1,
            okx_simulated=True,
            okx_sim_api_key_enc=encrypt_value("sim-ce2-key"),
            okx_sim_secret_key_enc=encrypt_value("sim-ce2-secret"),
            okx_sim_passphrase_enc=encrypt_value("sim-ce2-pass"),
            okx_api_key_enc=encrypt_value("live-ce2-key"),
            okx_secret_key_enc=encrypt_value("live-ce2-secret"),
            okx_passphrase_enc=encrypt_value("live-ce2-pass"),
        )
        self.db.add(cfg)
        self.db.commit()

        SessionFactory = sessionmaker(bind=self.engine)

        # Counterexample 2a: demo fetch starts, switches to live mid-flight, returns 99.0
        # Under v2.1.3 config-drift protection, sync_positions() MUST abort the batch (return False),
        # record ABORTED_CONFIG_CHANGED, and NEVER write demo rows into live!
        from app.adapters.factory import (
            clear_adapter_factory_overrides,
            invalidate_adapter_cache,
            register_adapter_factory_override,
        )
        from app.models import PositionSyncBatch

        class _FakeMidflightAdapter:
            def fetch_positions(self):
                # Mid-flight switch from demo -> live!
                s2 = SessionFactory()
                try:
                    c2 = s2.query(SystemConfig).first()
                    c2.okx_simulated = False
                    c2.config_revision = int(getattr(c2, "config_revision", 1) or 1) + 1
                    s2.commit()
                finally:
                    s2.close()
                return [{
                    "symbol": "BTC/USDT:USDT", "side": "long", "contracts": 1,
                    "entryPrice": 90000.0, "unrealizedPnl": 99.0, "leverage": 5, "initialMargin": 100.0,
                }]

            def fetch_pending_tpsl_map(self):
                return {}

            def close(self):
                pass

        invalidate_adapter_cache()
        register_adapter_factory_override("okx", lambda ctx, creds, pub: _FakeMidflightAdapter())
        try:
            with patch("app.engine.SessionLocal", SessionFactory):
                self.assertFalse(sync_positions())
        finally:
            clear_adapter_factory_overrides()
            invalidate_adapter_cache()

        self.db.expire_all()
        # Live must have zero positions written from demo, and batch must record ABORTED_CONFIG_CHANGED
        self.assertEqual(self.db.query(Position).count(), 0)
        aborted_batch = self.db.query(PositionSyncBatch).order_by(PositionSyncBatch.id.desc()).first()
        self.assertIsNotNone(aborted_batch)
        self.assertEqual(aborted_batch.status, "ABORTED_CONFIG_CHANGED")

        for agg in (False, True):
            ov_live = build_risk_overview(self.db, exchange="okx", environment="live", aggregate=agg)
            self.assertFalse(ov_live["positions_source_confirmed"])
            self.assertFalse(ov_live["total_unrealized_pnl_known"])
            self.assertEqual(ov_live["concentration"], [])
            self.assertEqual(ov_live["total_unrealized_pnl"], 0.0)
            self.assertEqual(ov_live["total_notional_est"], 0.0)

        # Simulate process restart (clearing in-memory provenance): scoped live MUST NOT resurrect 99 or exposure!
        clear_position_sync_provenance()
        ov_restart = build_risk_overview(self.db, exchange="okx", environment="live", aggregate=False)
        self.assertFalse(ov_restart["positions_source_confirmed"])
        self.assertFalse(ov_restart["total_unrealized_pnl_known"])
        self.assertEqual(ov_restart["concentration"], [])
        self.assertEqual(ov_restart["total_unrealized_pnl"], 0.0)
        self.assertEqual(ov_restart["total_notional_est"], 0.0)

        # Counterexample 2b: unconfigured demo LEGACY position (9.0) must NOT be claimed by live query
        self.db.query(Position).delete()
        self.db.add(Position(
            exchange="okx", environment="demo", account_id="LEGACY",
            symbol="ETH-USDT-SWAP", side="long", size=1.0, avg_price=3000.0,
            unrealized_pnl=9.0, margin=50.0, leverage=3,
        ))
        self.db.commit()
        ov_live_legacy = build_risk_overview(self.db, exchange="okx", environment="live")
        self.assertEqual(ov_live_legacy["concentration"], [])
        self.assertEqual(ov_live_legacy["total_unrealized_pnl"], 0.0)
        self.assertFalse(ov_live_legacy["total_unrealized_pnl_known"])

        # Counterexample 2c: normal live sync commits positions + provenance atomically in one transaction
        # and NEVER deletes the demo LEGACY row!
        class _FakeLiveAdapter:
            def fetch_positions(self):
                return [{
                    "symbol": "BTC/USDT:USDT", "side": "long", "contracts": 1,
                    "entryPrice": 90000.0, "unrealizedPnl": 5.0, "leverage": 5, "initialMargin": 100.0,
                }]

            def fetch_pending_tpsl_map(self):
                return {}

            def close(self):
                pass

        register_adapter_factory_override("okx", lambda ctx, creds, pub: _FakeLiveAdapter())
        try:
            with patch("app.engine.SessionLocal", SessionFactory):
                self.assertTrue(sync_positions())
        finally:
            clear_adapter_factory_overrides()
            invalidate_adapter_cache()
        self.assertTrue(snapshot()["positions"]["ok"])
        self.db.expire_all()
        # LEGACY row must still be preserved!
        self.assertEqual(self.db.query(Position).filter(Position.account_id == "LEGACY").count(), 1)

    def test_system_review_a_to_j_display_guarantees(self):
        from datetime import timedelta
        from app.execution.context import build_execution_context
        from app.runtime_status import (
            clear_position_sync_provenance,
            evaluate_positions_pnl_trust,
            record_position_sync_provenance,
        )

        # Item B: only live creds set while okx_simulated=True -> still unconfigured_default_demo
        cfg = SystemConfig(
            id=1,
            okx_simulated=True,
            okx_api_key_enc=encrypt_value("only-live-k"),
            okx_secret_key_enc=encrypt_value("only-live-s"),
            okx_passphrase_enc=encrypt_value("only-live-p"),
        )
        self.db.add(cfg)
        self.db.commit()
        html_only_live_creds = self.client.get("/overview").text
        self.assertIn("OKX 切换：未配置（默认模拟）", html_only_live_creds)

        # Item B: okx_simulated=False without live creds -> live_unconfigured (keeps live warning)
        cfg.okx_simulated = False
        cfg.okx_api_key_enc = ""
        cfg.okx_secret_key_enc = ""
        cfg.okx_passphrase_enc = ""
        self.db.commit()
        html_live_unconf = self.client.get("/overview").text
        self.assertIn("OKX 切换：实盘（未配置凭据）", html_live_unconf)

        # Item D: unverified empty batch (source_scope=None, UNCONFIGURED, LEGACY) MUST NOT confirm NO_POSITIONS
        clear_position_sync_provenance()
        for bad_scope, bad_src in [
            (("okx", "demo", "UNCONFIGURED:okx:demo"), ("okx", "demo", "UNCONFIGURED:okx:demo")),
            (("okx", "demo", "LEGACY"), ("okx", "demo", "LEGACY")),
            (("okx", "demo", "acct-no-src"), None),
        ]:
            record_position_sync_provenance(bad_scope, ok=True, batch_id="b0", positions_meta={}, source_scope=bad_src)
            ev = evaluate_positions_pnl_trust([], scope=bad_scope)
            self.assertFalse(ev["source_confirmed"], f"must not confirm empty for {bad_scope}/{bad_src}")
            self.assertNotEqual(ev["source_status"], "NO_POSITIONS")

        # Item D: TTL expiry + complete batch key-set check (external delete cannot confirm empty)
        scope = ("okx", "demo", "acct-d-batch")
        record_position_sync_provenance(
            scope,
            ok=True,
            batch_id="b1",
            positions_meta={(101, "BTC-USDT-SWAP", "long"): {"unrealized_pnl_explicit": True, "updated_at": None}},
            source_scope=scope,
        )
        # DB now empty even though batch expected 1 row -> MUST NOT confirm NO_POSITIONS!
        empty_after_nonempty = evaluate_positions_pnl_trust([], scope=scope)
        self.assertFalse(empty_after_nonempty["source_confirmed"])
        self.assertEqual(empty_after_nonempty["source_status"], "UNKNOWN")

        # Expired TTL on empty batch -> STALE, not NO_POSITIONS
        record_position_sync_provenance(scope, ok=True, batch_id="b2", positions_meta={}, source_scope=scope)
        import app.runtime_status as rs
        with rs._lock:
            rs._position_provenance[scope]["checked_at"] = (datetime.now().astimezone() - timedelta(minutes=20)).isoformat()
        expired_empty = evaluate_positions_pnl_trust([], scope=scope)
        self.assertFalse(expired_empty["source_confirmed"])
        self.assertEqual(expired_empty["source_status"], "STALE")

        # Item F: scoped query never borrows LEGACY EquitySnapshot; aggregate never uses single-account equity as denominator
        self.db.add(EquitySnapshot(exchange="LEGACY", environment="LEGACY", account_id="LEGACY", total_equity=9999.0, available_balance=9999.0, timestamp=utc_now_naive()))
        self.db.commit()
        ov_no_legacy_eq = build_risk_overview(self.db, exchange="okx", environment="live")
        self.assertFalse(ov_no_legacy_eq["equity_known"])
        self.assertEqual(ov_no_legacy_eq["equity"], 0.0)

        self.db.add(EquitySnapshot(exchange="okx", environment="live", account_id="acct-B", total_equity=200.0, available_balance=200.0, timestamp=utc_now_naive()))
        self.db.commit()
        ov_agg_eq = build_risk_overview(self.db, exchange="okx", environment="demo", aggregate=True)
        self.assertFalse(ov_agg_eq["equity_known"])
        self.assertFalse(ov_agg_eq["today_pnl_pct_confirmed"])

        # Item G: live-only tripped strategy MUST NOT trip healthy demo scope; aliases match execution/context.py
        cfg.okx_sim_api_key_enc = encrypt_value("g-sim-k")
        cfg.okx_sim_secret_key_enc = encrypt_value("g-sim-s")
        cfg.okx_sim_passphrase_enc = encrypt_value("g-sim-p")
        self.db.commit()
        ctx_g, _ = build_execution_context(cfg, exchange="okx", environment="demo")
        now = utc_now_naive()
        self.db.add(EquitySnapshot(exchange="okx", environment="demo", account_id=ctx_g.account_id, total_equity=5000.0, available_balance=5000.0, timestamp=now))
        record_ledger_sync_state(
            self.db, exchange="okx", environment="demo", account_id=ctx_g.account_id,
            status=LedgerSyncStatus.OK, success_at=now,
            covered_utc_day_start=utc_day_start_naive(now), covered_utc_day_end=now, is_complete=True,
        )
        record_position_sync_provenance(("okx", "demo", ctx_g.account_id), ok=True, batch_id="b-g", positions_meta={}, source_scope=("okx", "demo", ctx_g.account_id))
        self.db.add_all([
            Strategy(
                name="空绑定实盘授权策略", exchange="okx", execution_environment="",
                live_enabled=True, enabled=False, max_daily_loss_pct=0.0,
                daily_loss_protection_enabled=None, prompt_template="test",
            ),
            Strategy(
                name="实盘熔断策略", exchange="okx", execution_environment="live",
                live_enabled=True, enabled=True, consecutive_errors=5, max_consecutive_errors=5,
                prompt_template="test",
            ),
            Strategy(
                name="别名sim策略", exchange="okx", execution_environment="sim",
                live_enabled=True, enabled=False, prompt_template="test",
            ),
            Strategy(
                name="别名prod策略", exchange="okx", execution_environment="prod",
                live_enabled=False, enabled=False, prompt_template="test",
            ),
        ])
        self.db.commit()
        ov_g = build_risk_overview(self.db, exchange="okx", environment="demo")
        self.assertEqual(ov_g["health_status"], "NORMAL")
        self.assertEqual(ov_g["tripped_strategies_count"], 0)
        self.assertEqual(ov_g["global_tripped_strategies_count"], 1)
        g_map = {g["name"]: g for g in ov_g["strategy_guards"]}
        self.assertEqual(g_map["空绑定实盘授权策略"]["execution_environment"], "unknown")
        self.assertEqual(g_map["空绑定实盘授权策略"]["resolved_execution_environment"], "live")
        self.assertTrue(g_map["空绑定实盘授权策略"]["daily_loss_protection_active"])
        self.assertEqual(g_map["别名sim策略"]["resolved_execution_environment"], "demo")
        self.assertEqual(g_map["别名prod策略"]["resolved_execution_environment"], "live")

        # Item A/H: risk.html resetRiskViewState + _preflightSeq + manualAttentionBox + settings.js shared queue
        risk_html = self.client.get("/risk").text
        self.assertIn("_preflightSeq", risk_html)
        self.assertIn("resetRiskViewState", risk_html)
        self.assertIn('id="manualAttentionBox"', risk_html)
        settings_js = (Path(__file__).resolve().parents[1] / "static/settings.js").read_text(encoding="utf-8")
        self.assertIn("submitSystemConfigUpdate", settings_js)
        self.assertIn("syncSavedEnvironmentFromConfig", settings_js)

    def test_whole_scope_disappearance_blocks_aggregate_and_overview_until_confirmed_empty(self):
        from unittest.mock import patch
        from app.engine import sync_positions
        from app.exchange import invalidate_exchange_cache
        from app.runtime_status import clear_position_sync_provenance

        clear_position_sync_provenance()
        invalidate_exchange_cache()
        cfg = SystemConfig(
            id=1,
            okx_simulated=True,
            okx_sim_api_key_enc=encrypt_value("ws-demo-k"),
            okx_sim_secret_key_enc=encrypt_value("ws-demo-s"),
            okx_sim_passphrase_enc=encrypt_value("ws-demo-p"),
            okx_api_key_enc=encrypt_value("ws-live-k"),
            okx_secret_key_enc=encrypt_value("ws-live-s"),
            okx_passphrase_enc=encrypt_value("ws-live-p"),
        )
        self.db.add(cfg)
        self.db.commit()
        SessionFactory = sessionmaker(bind=self.engine)

        def _run_sync(simulated: bool, rows):
            from app.adapters.factory import (
                clear_adapter_factory_overrides,
                invalidate_adapter_cache,
                register_adapter_factory_override,
            )

            cfg_row = self.db.query(SystemConfig).first()
            cfg_row.okx_simulated = simulated
            self.db.commit()
            invalidate_adapter_cache()

            class _FakeAdapter:
                def fetch_positions(self):
                    return rows

                def fetch_pending_tpsl_map(self):
                    return {}

                def close(self):
                    pass

            register_adapter_factory_override("okx", lambda ctx, creds, pub: _FakeAdapter())
            try:
                with patch("app.engine.SessionLocal", SessionFactory):
                    self.assertTrue(sync_positions())
            finally:
                clear_adapter_factory_overrides()
                invalidate_adapter_cache()
            self.db.expire_all()

        demo_row = [{"symbol": "BTC/USDT:USDT", "side": "long", "contracts": 1, "entryPrice": 90000.0, "unrealizedPnl": 7.0, "leverage": 5, "initialMargin": 10.0}]
        live_row = [{"symbol": "BTC/USDT:USDT", "side": "long", "contracts": 1, "entryPrice": 90000.0, "unrealizedPnl": 11.0, "leverage": 5, "initialMargin": 10.0}]

        _run_sync(True, demo_row)
        _run_sync(False, live_row)

        # Baseline: both demo (+7) and live (+11) present -> aggregate CONFIRMED 18.0, notional 100.0
        ov_both = build_risk_overview(self.db, exchange="okx", environment="demo", aggregate=True)
        self.assertTrue(ov_both["positions_source_confirmed"])
        self.assertTrue(ov_both["total_unrealized_pnl_known"])
        self.assertEqual(ov_both["total_unrealized_pnl"], 18.0)
        self.assertEqual(ov_both["total_notional_est"], 100.0)

        # 1. Delete ALL live rows without confirmed empty live batch
        self.db.query(Position).filter(Position.environment == "live").delete()
        self.db.commit()
        self.db.expire_all()

        ov_live_gone = build_risk_overview(self.db, exchange="okx", environment="live", aggregate=False)
        self.assertFalse(ov_live_gone["positions_source_confirmed"])
        self.assertEqual(ov_live_gone["positions_source_status"], "UNKNOWN")

        ov_demo_ok = build_risk_overview(self.db, exchange="okx", environment="demo", aggregate=False)
        self.assertTrue(ov_demo_ok["positions_source_confirmed"])
        self.assertTrue(ov_demo_ok["total_unrealized_pnl_known"])
        self.assertEqual(ov_demo_ok["total_unrealized_pnl"], 7.0)

        ov_agg_partial = build_risk_overview(self.db, exchange="okx", environment="demo", aggregate=True)
        self.assertFalse(ov_agg_partial["positions_source_confirmed"])
        self.assertEqual(ov_agg_partial["positions_source_status"], "PARTIAL")
        self.assertFalse(ov_agg_partial["total_unrealized_pnl_known"])
        self.assertEqual(ov_agg_partial["total_unrealized_pnl"], 0.0)
        self.assertEqual(ov_agg_partial["total_notional_est"], 0.0)
        self.assertEqual(len(ov_agg_partial["concentration"]), 1)
        self.assertEqual(ov_agg_partial["concentration"][0]["share_pct"], 0.0)

        html_one_gone = self.client.get("/overview").text
        self.assertIn("部分作用域持仓记录缺失", html_one_gone)
        self.assertNotIn("持仓未实现盈亏，不是已结算收益", html_one_gone)

        # 2. Confirmed empty live sync -> aggregate recovers CONFIRMED 7.0
        _run_sync(False, [])
        ov_agg_recovered = build_risk_overview(self.db, exchange="okx", environment="demo", aggregate=True)
        self.assertTrue(ov_agg_recovered["positions_source_confirmed"])
        self.assertTrue(ov_agg_recovered["total_unrealized_pnl_known"])
        self.assertEqual(ov_agg_recovered["total_unrealized_pnl"], 7.0)
        self.assertEqual(ov_agg_recovered["total_notional_est"], 50.0)

        # 3. Reverse direction: re-sync live +11, delete ALL demo rows -> aggregate PARTIAL, live scoped CONFIRMED +11
        _run_sync(False, live_row)
        self.db.query(Position).filter(Position.environment == "demo").delete()
        self.db.commit()
        self.db.expire_all()
        ov_rev_partial = build_risk_overview(self.db, exchange="okx", environment="live", aggregate=True)
        self.assertFalse(ov_rev_partial["positions_source_confirmed"])
        self.assertEqual(ov_rev_partial["positions_source_status"], "PARTIAL")
        self.assertEqual(ov_rev_partial["total_unrealized_pnl"], 0.0)
        ov_live_ok = build_risk_overview(self.db, exchange="okx", environment="live", aggregate=False)
        self.assertTrue(ov_live_ok["total_unrealized_pnl_known"])
        self.assertEqual(ov_live_ok["total_unrealized_pnl"], 11.0)

        # 4. Delete ALL rows (both demo and live) without confirmed empty batches -> aggregate UNKNOWN
        self.db.query(Position).delete()
        self.db.commit()
        self.db.expire_all()
        ov_all_gone = build_risk_overview(self.db, exchange="okx", environment="live", aggregate=True)
        self.assertFalse(ov_all_gone["positions_source_confirmed"])
        self.assertEqual(ov_all_gone["positions_source_status"], "UNKNOWN")

    def test_credentials_decrypt_failed_status_consistent_between_ssr_and_api(self):
        cfg = SystemConfig(
            id=1,
            okx_simulated=False,
            okx_api_key_enc="not-valid-fernet-token",
            okx_secret_key_enc=encrypt_value("live-s"),
            okx_passphrase_enc=encrypt_value("live-p"),
            okx_sim_api_key_enc=encrypt_value("sim-k"),
            okx_sim_secret_key_enc=encrypt_value("sim-s"),
            okx_sim_passphrase_enc=encrypt_value("sim-p"),
        )
        self.db.add(cfg)
        self.db.commit()

        # Live decrypt_failed, sim configured
        api_live = self.client.get("/api/system/config").json()
        self.assertEqual(api_live["okx_live_credentials_status"], "decrypt_failed")
        self.assertEqual(api_live["okx_sim_credentials_status"], "configured")
        self.assertIn("OKX 切换：实盘（凭据解密异常）", self.client.get("/overview").text)

        # Sim decrypt_failed, live configured
        cfg.okx_simulated = True
        cfg.okx_api_key_enc = encrypt_value("live-k")
        cfg.okx_sim_api_key_enc = "not-valid-fernet-token"
        self.db.commit()
        api_sim = self.client.get("/api/system/config").json()
        self.assertEqual(api_sim["okx_sim_credentials_status"], "decrypt_failed")
        self.assertEqual(api_sim["okx_live_credentials_status"], "configured")
        self.assertIn("OKX 切换：模拟盘（凭据解密异常）", self.client.get("/overview").text)

        # AI key broken only while OKX sim genuinely unconfigured -> OKX sim stays unconfigured (no misattribution!)
        cfg.okx_sim_api_key_enc = ""
        cfg.okx_sim_secret_key_enc = ""
        cfg.okx_sim_passphrase_enc = ""
        cfg.ai_default_api_key_enc = "not-valid-fernet-token"
        self.db.commit()
        api_ai = self.client.get("/api/system/config").json()
        self.assertTrue(bool(api_ai["encryption_warning"]))
        self.assertEqual(api_ai["okx_sim_credentials_status"], "unconfigured")
        self.assertIn("OKX 切换：未配置（默认模拟）", self.client.get("/overview").text)

    def test_unknown_env_strategy_not_counted_in_demo_alerts_and_soft_refresh_hooks_present(self):
        self.db.add(SystemConfig(id=1, okx_simulated=True))
        s_off_demo = Strategy(
            name="模拟无日亏保护策略",
            exchange="okx",
            execution_environment="demo",
            enabled=True,
            max_daily_loss_pct=0.0,
            daily_loss_protection_enabled=False,
            prompt_template="test",
        )
        s_on_demo = Strategy(
            name="模拟有日亏保护策略",
            exchange="okx",
            execution_environment="demo",
            enabled=True,
            max_daily_loss_pct=5.0,
            daily_loss_protection_enabled=True,
            prompt_template="test",
        )
        s_live_default = Strategy(
            name="实盘默认FailClosed策略",
            exchange="okx",
            execution_environment="live",
            enabled=False,
            max_daily_loss_pct=0.0,
            daily_loss_protection_enabled=None,
            prompt_template="test",
        )
        s_unknown_enabled = Strategy(
            name="未知环境运行中策略",
            exchange="okx",
            execution_environment="",
            enabled=True,
            max_daily_loss_pct=0.0,
            daily_loss_protection_enabled=False,
            prompt_template="test",
        )
        self.db.add_all([s_off_demo, s_on_demo, s_live_default, s_unknown_enabled])
        self.db.commit()

        ov = build_risk_overview(self.db, exchange="okx", environment="demo")
        self.assertEqual(ov["daily_loss_protection_enabled_count"], 1)
        self.assertEqual(ov["daily_loss_protection_disabled_count"], 1)
        self.assertEqual(ov["daily_loss_protection_disabled_names"], ["模拟无日亏保护策略"])
        self.assertNotIn("未知环境运行中策略", ov["daily_loss_protection_disabled_names"])
        self.assertEqual(ov["unknown_environment_strategies_count"], 1)

        guards = {g["name"]: g for g in ov["strategy_guards"]}
        self.assertFalse(guards["模拟无日亏保护策略"]["daily_loss_protection_active"])
        self.assertTrue(guards["模拟有日亏保护策略"]["daily_loss_protection_active"])
        self.assertTrue(guards["实盘默认FailClosed策略"]["daily_loss_protection_active"])
        self.assertEqual(guards["未知环境运行中策略"]["execution_environment"], "unknown")

        # Risk page template includes warning banner, unsynced PnL label, env formatter, request seq guard, and valid JS
        risk_html = self.client.get("/risk").text
        self.assertIn('id="dailyLossWarningBanner"', risk_html)
        self.assertIn("已关闭 · 无日亏保护", risk_html)
        self.assertIn("未知环境", risk_html)
        self.assertIn("未同步", risk_html)
        self.assertIn("_riskLoadSeq", risk_html)
        self.assertIn("rebindMonitor", (Path(__file__).resolve().parents[1] / "static/monitor.js").read_text(encoding="utf-8"))
        self.assertIn("rebindMonitor", risk_html)

        parser = Scripts()
        parser.feed(risk_html)
        res = subprocess.run(
            ["node", "--check"],
            input="\n".join(parser.code),
            text=True,
            encoding="utf-8",
            capture_output=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr)


if __name__ == "__main__":
    unittest.main()
