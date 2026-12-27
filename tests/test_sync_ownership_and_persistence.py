"""Automated, concurrent, and multiprocess verification suite for v2.1.3 sync ownership & persistence.

Covers Section 7.2 acceptance matrix T-01 through T-12 using file-backed temporary SQLite WAL
databases, threading.Barrier, concurrent.futures, and real multiprocessing.Process workers.
Never reads .env, never touches real trading.db, and makes zero external network calls.
"""

from __future__ import annotations

import concurrent.futures
import json
import multiprocessing
import os
import sqlite3
import subprocess
import tempfile
import threading
import unittest
import uuid
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from app.adapters.factory import (
    clear_adapter_factory_overrides,
    invalidate_adapter_cache,
    register_adapter_factory_override,
)
from app.config import encrypt_value
from app.engine import record_equity_snapshot, sync_positions
from app.execution.context import build_execution_context
from app.main import AuthRequiredMiddleware, app
from app.migrations import SCHEMA_VERSION, run_sqlite_migrations
from app.models import (
    Base,
    EquitySnapshot,
    ExecutionIntent,
    Position,
    PositionSyncBatch,
    PositionSyncScope,
    RiskEvent,
    Strategy,
    StrategyLog,
    SystemConfig,
    Trade,
    get_db,
)
from app.risk_overview import build_risk_overview
from app.runtime_status import (
    clear_position_sync_provenance,
    compute_positions_keys_hash,
)
from app.time_utils import utc_now_naive
from helpers import authenticated_client


def _make_wal_engine(db_path: str | Path):
    eng = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": 10.0},
    )

    @event.listens_for(eng, "connect")
    def _set_pragmas(dbapi_conn, _):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA busy_timeout=10000")
        cur.close()

    return eng


# ──────────────────── Top-level multiprocessing worker functions (macOS spawn-safe) ────────────────────

def _mp_worker_sync_positions(db_path: str, environment: str | None, rows: list[dict], result_queue):
    """Independent child process: runs sync_positions() against file-backed SQLite WAL and exits."""
    eng = _make_wal_engine(db_path)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=eng)

    class _StubAdapter:
        def fetch_positions(self):
            return list(rows)

        def fetch_pending_tpsl_map(self):
            return {}

        def close(self):
            pass

    clear_position_sync_provenance()
    invalidate_adapter_cache()
    register_adapter_factory_override("okx", lambda ctx, creds, pub: _StubAdapter())
    try:
        with patch("app.engine.SessionLocal", Session):
            ok = sync_positions(environment=environment)
        result_queue.put({"ok": ok, "pid": os.getpid()})
    except Exception as exc:
        result_queue.put({"ok": False, "error": repr(exc), "pid": os.getpid()})
    finally:
        clear_adapter_factory_overrides()
        invalidate_adapter_cache()
        eng.dispose()


def _mp_worker_read_overview(db_path: str, environment: str, aggregate: bool, result_queue):
    """Independent child process with empty in-memory provenance: reads build_risk_overview() from WAL DB."""
    eng = _make_wal_engine(db_path)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=eng)
    clear_position_sync_provenance()
    db = Session()
    try:
        ov = build_risk_overview(db, exchange="okx", environment=environment, aggregate=aggregate)
        result_queue.put({
            "ok": True,
            "pid": os.getpid(),
            "positions_source_confirmed": ov["positions_source_confirmed"],
            "positions_source_status": ov["positions_source_status"],
            "total_unrealized_pnl": ov["total_unrealized_pnl"],
            "total_unrealized_pnl_known": ov["total_unrealized_pnl_known"],
            "total_unrealized_pnl_status": ov["total_unrealized_pnl_status"],
            "total_notional_est": ov["total_notional_est"],
            "concentration": ov["concentration"],
        })
    except Exception as exc:
        result_queue.put({"ok": False, "error": repr(exc), "pid": os.getpid()})
    finally:
        db.close()
        eng.dispose()


def _run_mp(target, args) -> dict:
    ctx = multiprocessing.get_context("spawn")
    q = ctx.Queue()
    proc = ctx.Process(target=target, args=(*args, q))
    proc.start()
    proc.join(timeout=30)
    if proc.is_alive():
        proc.terminate()
        proc.join(timeout=5)
        raise TimeoutError(f"Child process {target.__name__} timed out")
    if proc.exitcode != 0:
        raise AssertionError(f"Child process {target.__name__} exited with code {proc.exitcode}")
    return q.get(timeout=5)


class SyncOwnershipAndPersistenceTests(unittest.TestCase):
    def setUp(self):
        AuthRequiredMiddleware.login_attempts.clear()
        clear_position_sync_provenance()
        clear_adapter_factory_overrides()
        invalidate_adapter_cache()
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "test_wal.db"
        self.engine = _make_wal_engine(self.db_path)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)

        def _override_db():
            db = self.Session()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = _override_db
        self.client = authenticated_client()

    def tearDown(self):
        app.dependency_overrides.pop(get_db, None)
        clear_adapter_factory_overrides()
        invalidate_adapter_cache()
        clear_position_sync_provenance()
        self.engine.dispose()
        self._tmpdir.cleanup()

    def _seed_dual_env_config(self, *, okx_simulated: bool = True) -> tuple[str, str]:
        db = self.Session()
        try:
            cfg = SystemConfig(
                id=1,
                okx_simulated=okx_simulated,
                okx_sim_api_key_enc=encrypt_value("sim-key-alpha"),
                okx_sim_secret_key_enc=encrypt_value("sim-secret-alpha"),
                okx_sim_passphrase_enc=encrypt_value("sim-pass-alpha"),
                okx_api_key_enc=encrypt_value("live-key-alpha"),
                okx_secret_key_enc=encrypt_value("live-secret-alpha"),
                okx_passphrase_enc=encrypt_value("live-pass-alpha"),
                config_revision=1,
            )
            db.add(cfg)
            db.commit()
            demo_ctx, _ = build_execution_context(cfg, exchange="okx", environment="demo")
            live_ctx, _ = build_execution_context(cfg, exchange="okx", environment="live")
            return demo_ctx.account_id, live_ctx.account_id
        finally:
            db.close()

    # ──────────── T-01: Config drift TOCTOU (demo -> live switch) ────────────
    def test_t01_config_drift_demo_to_live_aborts_and_preserves_live_positions(self):
        demo_acct, live_acct = self._seed_dual_env_config(okx_simulated=True)

        # Pre-populate 10 live positions
        db = self.Session()
        try:
            for i in range(10):
                db.add(Position(
                    exchange="okx", environment="live", account_id=live_acct,
                    symbol=f"LIVE{i}-USDT-SWAP", side="long", size=1.0, avg_price=100.0 + i,
                    unrealized_pnl=1.0, leverage=3, margin=10.0,
                ))
            db.commit()
        finally:
            db.close()

        entered_fetch = threading.Barrier(2, timeout=10)
        proceed_return = threading.Barrier(2, timeout=10)
        demo_99_rows = [
            {
                "symbol": f"DEMO{i}/USDT:USDT", "side": "long", "contracts": 1,
                "entryPrice": 50.0, "unrealizedPnl": 2.0, "leverage": 2, "initialMargin": 5.0,
            }
            for i in range(99)
        ]

        class _BlockingDemoAdapter:
            def fetch_positions(self):
                entered_fetch.wait()
                proceed_return.wait()
                return demo_99_rows

            def fetch_pending_tpsl_map(self):
                return {}

            def close(self):
                pass

        register_adapter_factory_override("okx", lambda ctx, creds, pub: _BlockingDemoAdapter())
        sync_result: dict[str, bool] = {}

        def _run_sync():
            with patch("app.engine.SessionLocal", self.Session):
                sync_result["ok"] = sync_positions()

        t = threading.Thread(target=_run_sync)
        t.start()

        # Wait until demo sync is blocked inside fetch_positions(), then switch to live via PUT /api/system/config
        entered_fetch.wait()
        put_resp = self.client.put("/api/system/config", json={"okx_simulated": False})
        self.assertEqual(put_resp.status_code, 200)
        self.assertGreaterEqual(put_resp.json()["config_revision"], 2)
        proceed_return.wait()
        t.join(timeout=10)

        self.assertFalse(sync_result.get("ok"))

        check = self.Session()
        try:
            live_rows = check.query(Position).filter(Position.environment == "live").all()
            self.assertEqual(len(live_rows), 10)
            self.assertTrue(all(r.symbol.startswith("LIVE") for r in live_rows))
            demo_rows = check.query(Position).filter(Position.environment == "demo").all()
            self.assertEqual(len(demo_rows), 0)

            batch = check.query(PositionSyncBatch).filter(
                PositionSyncBatch.account_id == demo_acct
            ).order_by(PositionSyncBatch.id.desc()).first()
            self.assertIsNotNone(batch)
            self.assertEqual(batch.status, "ABORTED_CONFIG_CHANGED")
            self.assertEqual(batch.config_revision, 1)

            cfg = check.query(SystemConfig).first()
            self.assertGreaterEqual(cfg.config_revision, 2)
        finally:
            check.close()

    # ──────────── T-02: Same-environment API Key rotation drift ────────────
    def test_t02_same_env_key_rotation_aborts_and_protects_new_account(self):
        _, live_acct_a = self._seed_dual_env_config(okx_simulated=False)

        entered_fetch = threading.Barrier(2, timeout=10)
        proceed_return = threading.Barrier(2, timeout=10)

        class _BlockingLiveAAdapter:
            def fetch_positions(self):
                entered_fetch.wait()
                proceed_return.wait()
                return [{
                    "symbol": "ACCTA/USDT:USDT", "side": "long", "contracts": 5,
                    "entryPrice": 100.0, "unrealizedPnl": 10.0, "leverage": 3, "initialMargin": 20.0,
                }]

            def fetch_pending_tpsl_map(self):
                return {}

            def close(self):
                pass

        register_adapter_factory_override("okx", lambda ctx, creds, pub: _BlockingLiveAAdapter())
        sync_result: dict[str, bool] = {}

        def _run_sync():
            with patch("app.engine.SessionLocal", self.Session):
                sync_result["ok"] = sync_positions()

        t = threading.Thread(target=_run_sync)
        t.start()

        entered_fetch.wait()
        # Rotate live API key from account A -> account B (okx_simulated remains False)
        put_resp = self.client.put("/api/system/config", json={
            "okx_live_api_key": "live-key-beta",
            "okx_live_secret_key": "live-secret-beta",
            "okx_live_passphrase": "live-pass-beta",
        })
        self.assertEqual(put_resp.status_code, 200)

        # Seed a position belonging to account B to ensure account A never overwrites it
        db_b = self.Session()
        try:
            cfg_b = db_b.query(SystemConfig).first()
            ctx_b, _ = build_execution_context(cfg_b, exchange="okx", environment="live")
            live_acct_b = ctx_b.account_id
            self.assertNotEqual(live_acct_a, live_acct_b)
            db_b.add(Position(
                exchange="okx", environment="live", account_id=live_acct_b,
                symbol="ACCTB-USDT-SWAP", side="short", size=2.0, avg_price=200.0,
            ))
            db_b.commit()
        finally:
            db_b.close()

        proceed_return.wait()
        t.join(timeout=10)

        self.assertFalse(sync_result.get("ok"))
        check = self.Session()
        try:
            rows_b = check.query(Position).filter(Position.account_id == live_acct_b).all()
            self.assertEqual(len(rows_b), 1)
            self.assertEqual(rows_b[0].symbol, "ACCTB-USDT-SWAP")
            rows_a = check.query(Position).filter(Position.account_id == live_acct_a).all()
            self.assertEqual(len(rows_a), 0)
            batch = check.query(PositionSyncBatch).filter(
                PositionSyncBatch.account_id == live_acct_a
            ).order_by(PositionSyncBatch.id.desc()).first()
            self.assertIsNotNone(batch)
            self.assertEqual(batch.status, "ABORTED_CONFIG_CHANGED")
        finally:
            check.close()

    # ──────────── T-03: Unrelated config change does not abort sync ────────────
    def test_t03_unrelated_config_change_allows_atomic_commit(self):
        demo_acct, _ = self._seed_dual_env_config(okx_simulated=True)

        entered_fetch = threading.Barrier(2, timeout=10)
        proceed_return = threading.Barrier(2, timeout=10)

        class _BlockingAdapter:
            def fetch_positions(self):
                entered_fetch.wait()
                proceed_return.wait()
                return [{
                    "symbol": "BTC/USDT:USDT", "side": "long", "contracts": 1,
                    "entryPrice": 90000.0, "unrealizedPnl": 12.5, "leverage": 5, "initialMargin": 100.0,
                }]

            def fetch_pending_tpsl_map(self):
                return {}

            def close(self):
                pass

        register_adapter_factory_override("okx", lambda ctx, creds, pub: _BlockingAdapter())
        sync_result: dict[str, bool] = {}

        def _run_sync():
            with patch("app.engine.SessionLocal", self.Session):
                sync_result["ok"] = sync_positions()

        t = threading.Thread(target=_run_sync)
        t.start()

        entered_fetch.wait()
        put_resp = self.client.put("/api/system/config", json={
            "tg_chat_id": "123456789",
            "ai_default_model": "gpt-4o-mini",
        })
        self.assertEqual(put_resp.status_code, 200)
        self.assertGreaterEqual(put_resp.json()["config_revision"], 2)
        proceed_return.wait()
        t.join(timeout=10)

        self.assertTrue(sync_result.get("ok"))
        check = self.Session()
        try:
            pos = check.query(Position).filter(Position.account_id == demo_acct).all()
            self.assertEqual(len(pos), 1)
            self.assertEqual(pos[0].symbol, "BTC-USDT-SWAP")
            self.assertEqual(pos[0].unrealized_pnl_explicit, 1)
            self.assertTrue(bool(pos[0].sync_batch_id))
            batch = check.query(PositionSyncBatch).filter(
                PositionSyncBatch.account_id == demo_acct
            ).order_by(PositionSyncBatch.id.desc()).first()
            self.assertIsNotNone(batch)
            self.assertEqual(batch.status, "OK")
        finally:
            check.close()

    # ──────────── T-04: LEGACY preservation & missing/corrupt config fail-closed ────────────
    def test_t04_legacy_preservation_and_missing_or_corrupt_config(self):
        demo_acct, live_acct = self._seed_dual_env_config(okx_simulated=True)

        db = self.Session()
        try:
            for i in range(3):
                db.add(Position(exchange="okx", environment="live", account_id=live_acct, symbol=f"L{i}-USDT-SWAP", side="long", size=1.0))
            for i in range(2):
                db.add(Position(exchange="okx", environment="demo", account_id=demo_acct, symbol=f"D{i}-USDT-SWAP", side="long", size=1.0))
            for i in range(9):
                db.add(Position(exchange="okx", environment="demo", account_id="LEGACY", symbol=f"G{i}-USDT-SWAP", side="long", size=1.0))
            db.commit()
            self.assertEqual(db.query(Position).count(), 14)

            # (a1) Missing SystemConfig -> fail-closed, 0 rows deleted
            db.query(SystemConfig).delete()
            db.commit()
        finally:
            db.close()

        with patch("app.engine.SessionLocal", self.Session):
            self.assertFalse(sync_positions())

        db = self.Session()
        try:
            self.assertEqual(db.query(Position).count(), 14)
            # (a2) Corrupt ciphertext -> fail-closed, 0 rows deleted
            db.add(SystemConfig(
                id=1,
                okx_simulated=True,
                okx_sim_api_key_enc="corrupt-not-fernet",
                okx_sim_secret_key_enc="corrupt-not-fernet",
                okx_sim_passphrase_enc="corrupt-not-fernet",
            ))
            db.commit()
        finally:
            db.close()

        with patch("app.engine.SessionLocal", self.Session):
            self.assertFalse(sync_positions())

        db = self.Session()
        try:
            self.assertEqual(db.query(Position).count(), 14)
            # Restore valid config
            cfg = db.query(SystemConfig).first()
            cfg.okx_sim_api_key_enc = encrypt_value("sim-key-alpha")
            cfg.okx_sim_secret_key_enc = encrypt_value("sim-secret-alpha")
            cfg.okx_sim_passphrase_enc = encrypt_value("sim-pass-alpha")
            db.commit()
        finally:
            db.close()

        # (b) Normal demo sync returning 1 position -> only demo replaced, live 3 + LEGACY 9 untouched!
        class _OneDemoAdapter:
            def fetch_positions(self):
                return [{
                    "symbol": "SOL/USDT:USDT", "side": "long", "contracts": 3,
                    "entryPrice": 150.0, "unrealizedPnl": 4.5, "leverage": 3, "initialMargin": 50.0,
                }]

            def fetch_pending_tpsl_map(self):
                return {}

            def close(self):
                pass

        register_adapter_factory_override("okx", lambda ctx, creds, pub: _OneDemoAdapter())
        with patch("app.engine.SessionLocal", self.Session):
            self.assertTrue(sync_positions())

        db = self.Session()
        try:
            self.assertEqual(db.query(Position).filter(Position.account_id == demo_acct).count(), 1)
            self.assertEqual(db.query(Position).filter(Position.account_id == live_acct).count(), 3)
            self.assertEqual(db.query(Position).filter(Position.account_id == "LEGACY").count(), 9)

            ov_demo = build_risk_overview(db, exchange="okx", environment="demo")
            self.assertEqual(ov_demo["open_positions_count"], 1)
            self.assertTrue(ov_demo["positions_source_confirmed"])

            ov_agg = build_risk_overview(db, exchange="okx", environment="demo", aggregate=True)
            # 3 unsynced live + 9 LEGACY = 12 untrusted rows
            self.assertEqual(ov_agg["untrusted_positions_count"], 12)
            self.assertEqual(ov_agg["open_positions_count"], 1)
        finally:
            db.close()

    # ──────────── T-05: Same-client TP/SL & same-scope strategy attribution ────────────
    def test_t05_same_client_tpsl_and_scoped_strategy_attribution(self):
        demo_acct, live_acct = self._seed_dual_env_config(okx_simulated=True)

        db = self.Session()
        try:
            s_demo = Strategy(name="DemoStrat", exchange="okx", execution_environment="demo", prompt_template="p")
            s_live = Strategy(name="LiveStrat", exchange="okx", execution_environment="live", prompt_template="p")
            db.add_all([s_demo, s_live])
            db.flush()
            # Live trade is newer than demo trade for the same symbol & side!
            now = utc_now_naive()
            db.add(Trade(
                strategy_id=s_demo.id, symbol="BTC-USDT-SWAP", side="long", action="open",
                price=90000.0, quantity=1.0, exchange="okx", environment="demo", account_id=demo_acct,
                created_at=now - timedelta(minutes=10),
            ))
            db.add(Trade(
                strategy_id=s_live.id, symbol="BTC-USDT-SWAP", side="long", action="open",
                price=90000.0, quantity=1.0, exchange="okx", environment="live", account_id=live_acct,
                created_at=now - timedelta(minutes=1),
            ))
            db.commit()
            demo_strat_id = s_demo.id
        finally:
            db.close()

        tpsl_calls = []

        class _BoundAdapter:
            def __init__(self, ctx):
                self.ctx = ctx

            def fetch_positions(self):
                return [{
                    "symbol": "BTC/USDT:USDT", "side": "long", "contracts": 1,
                    "entryPrice": 90000.0, "unrealizedPnl": 15.0, "leverage": 5, "initialMargin": 100.0,
                }]

            def fetch_pending_tpsl_map(self):
                tpsl_calls.append(self.ctx.account_scope_key)
                return {("BTC-USDT-SWAP", "long"): (95000.0, 88000.0)}

            def close(self):
                pass

        register_adapter_factory_override("okx", lambda ctx, creds, pub: _BoundAdapter(ctx))
        with patch("app.engine.SessionLocal", self.Session), \
             patch("app.exchange.get_exchange", side_effect=AssertionError("global get_exchange must not be called")), \
             patch("app.exchange.fetch_position_tpsl", side_effect=AssertionError("global fetch_position_tpsl must not be called")):
            self.assertTrue(sync_positions())

        self.assertEqual(tpsl_calls, [("okx", "demo", demo_acct)])
        db = self.Session()
        try:
            pos = db.query(Position).filter(Position.account_id == demo_acct).one()
            self.assertEqual(pos.strategy_id, demo_strat_id)
            self.assertEqual(pos.tp_price, 95000.0)
            self.assertEqual(pos.sl_price, 88000.0)
        finally:
            db.close()

    # ──────────── T-06: Equity snapshot drift protection & scoped GET /api/equity ────────────
    def test_t06_equity_snapshot_drift_aborts_and_api_is_scoped(self):
        demo_acct, live_acct = self._seed_dual_env_config(okx_simulated=True)

        entered_bal = threading.Barrier(2, timeout=10)
        proceed_bal = threading.Barrier(2, timeout=10)

        class _BlockingBalAdapter:
            def fetch_balance(self):
                entered_bal.wait()
                proceed_bal.wait()
                return {"total": {"USDT": 12345.0}, "free": {"USDT": 10000.0}}

            def close(self):
                pass

        register_adapter_factory_override("okx", lambda ctx, creds, pub: _BlockingBalAdapter())
        res: dict[str, bool] = {}

        def _run_eq():
            with patch("app.engine.SessionLocal", self.Session):
                res["ok"] = record_equity_snapshot()

        t = threading.Thread(target=_run_eq)
        t.start()

        entered_bal.wait()
        self.assertEqual(self.client.put("/api/system/config", json={"okx_simulated": False}).status_code, 200)
        proceed_bal.wait()
        t.join(timeout=10)

        self.assertFalse(res.get("ok"))
        db = self.Session()
        try:
            self.assertEqual(db.query(EquitySnapshot).count(), 0)
        finally:
            db.close()

        # Normal same-scope equity snapshot (including explicit 0.0) + scoped GET /api/equity
        class _ZeroBalAdapter:
            def fetch_balance(self):
                return {"total": {"USDT": 0.0}, "free": {"USDT": 0.0}}

            def close(self):
                pass

        register_adapter_factory_override("okx", lambda ctx, creds, pub: _ZeroBalAdapter())
        with patch("app.engine.SessionLocal", self.Session):
            self.assertTrue(record_equity_snapshot(environment="live"))

        db = self.Session()
        try:
            db.add(EquitySnapshot(total_equity=777.0, available_balance=777.0, exchange="okx", environment="demo", account_id=demo_acct))
            db.add(EquitySnapshot(total_equity=999.0, available_balance=999.0, exchange="okx", environment="demo", account_id="LEGACY"))
            db.commit()
        finally:
            db.close()

        resp_live = self.client.get(f"/api/equity?exchange=okx&environment=live&account_id={live_acct}")
        self.assertEqual(resp_live.status_code, 200)
        live_pts = resp_live.json()
        self.assertEqual(len(live_pts), 1)
        self.assertEqual(live_pts[0]["total_equity"], 0.0)

        resp_demo = self.client.get("/api/equity?exchange=okx&environment=demo")
        self.assertEqual(resp_demo.status_code, 200)
        demo_pts = resp_demo.json()
        self.assertEqual(len(demo_pts), 1)
        self.assertEqual(demo_pts[0]["total_equity"], 777.0)

    # ──────────── T-07: Multiprocess restart persistence & 600s TTL ────────────
    def test_t07_multiprocess_restart_persistence_and_ttl(self):
        demo_acct, _ = self._seed_dual_env_config(okx_simulated=True)

        # Process A syncs 2 positions: 1 explicit 0.0 PnL, 1 omitted PnL
        rows = [
            {"symbol": "BTC/USDT:USDT", "side": "long", "contracts": 1, "entryPrice": 90000.0, "unrealizedPnl": 0.0, "leverage": 5, "initialMargin": 100.0},
            {"symbol": "ETH/USDT:USDT", "side": "short", "contracts": 2, "entryPrice": 3000.0, "leverage": 3, "initialMargin": 50.0},
        ]
        res_a = _run_mp(_mp_worker_sync_positions, (str(self.db_path), "demo", rows))
        self.assertTrue(res_a["ok"], res_a)

        # Independent Process B (empty memory dict) reads overview immediately after restart
        res_b = _run_mp(_mp_worker_read_overview, (str(self.db_path), "demo", False))
        self.assertTrue(res_b["ok"], res_b)
        self.assertNotEqual(res_a["pid"], res_b["pid"])
        self.assertTrue(res_b["positions_source_confirmed"])
        self.assertEqual(res_b["positions_source_status"], "CONFIRMED")
        by_sym = {c["symbol"]: c for c in res_b["concentration"]}
        self.assertTrue(by_sym["BTC-USDT-SWAP"]["unrealized_pnl_known"])
        self.assertEqual(by_sym["BTC-USDT-SWAP"]["unrealized_pnl"], 0.0)
        self.assertEqual(by_sym["BTC-USDT-SWAP"]["unrealized_pnl_status"], "CONFIRMED")
        self.assertTrue(by_sym["ETH-USDT-SWAP"]["source_trusted"])
        self.assertFalse(by_sym["ETH-USDT-SWAP"]["unrealized_pnl_known"])
        self.assertEqual(by_sym["ETH-USDT-SWAP"]["unrealized_pnl_status"], "MISSING_VALUE")

        # Rewind last_ok_at to 601 seconds ago -> independent Process C observes STALE
        db = self.Session()
        try:
            scope_row = db.query(PositionSyncScope).filter(PositionSyncScope.account_id == demo_acct).one()
            scope_row.last_ok_at = utc_now_naive() - timedelta(seconds=601)
            db.commit()
        finally:
            db.close()

        res_c = _run_mp(_mp_worker_read_overview, (str(self.db_path), "demo", False))
        self.assertTrue(res_c["ok"], res_c)
        self.assertFalse(res_c["positions_source_confirmed"])
        self.assertEqual(res_c["positions_source_status"], "STALE")

    # ──────────── T-08: Multiprocess shared empty confirmation & whole-scope disappearance ────────────
    def test_t08_multiprocess_shared_empty_and_whole_scope_disappearance(self):
        self._seed_dual_env_config(okx_simulated=True)

        demo_rows = [
            {"symbol": "BTC/USDT:USDT", "side": "long", "contracts": 1, "entryPrice": 90000.0, "unrealizedPnl": 7.0, "leverage": 5, "initialMargin": 10.0},
            {"symbol": "ETH/USDT:USDT", "side": "short", "contracts": 1, "entryPrice": 3000.0, "unrealizedPnl": 3.0, "leverage": 3, "initialMargin": 10.0},
        ]
        live_rows = [
            {"symbol": "SOL/USDT:USDT", "side": "long", "contracts": 2, "entryPrice": 150.0, "unrealizedPnl": 11.0, "leverage": 4, "initialMargin": 25.0},
        ]
        self.assertTrue(_run_mp(_mp_worker_sync_positions, (str(self.db_path), "demo", demo_rows))["ok"])
        self.assertTrue(_run_mp(_mp_worker_sync_positions, (str(self.db_path), "live", live_rows))["ok"])

        # (a) Process B syncs live -> [] => both parent & Process C read live as NO_POSITIONS (confirmed=True)
        self.assertTrue(_run_mp(_mp_worker_sync_positions, (str(self.db_path), "live", []))["ok"])
        res_live_empty = _run_mp(_mp_worker_read_overview, (str(self.db_path), "live", False))
        self.assertTrue(res_live_empty["positions_source_confirmed"])
        self.assertEqual(res_live_empty["positions_source_status"], "NO_POSITIONS")

        # (b) Re-sync live with 1 position, then external SQL DELETEs all demo rows without confirmed empty batch
        self.assertTrue(_run_mp(_mp_worker_sync_positions, (str(self.db_path), "live", live_rows))["ok"])
        raw_conn = sqlite3.connect(str(self.db_path))
        try:
            raw_conn.execute("DELETE FROM positions WHERE environment = 'demo'")
            raw_conn.commit()
        finally:
            raw_conn.close()

        res_demo_gone = _run_mp(_mp_worker_read_overview, (str(self.db_path), "demo", False))
        self.assertFalse(res_demo_gone["positions_source_confirmed"])
        self.assertEqual(res_demo_gone["positions_source_status"], "UNKNOWN")

        res_agg_partial = _run_mp(_mp_worker_read_overview, (str(self.db_path), "live", True))
        self.assertFalse(res_agg_partial["positions_source_confirmed"])
        self.assertEqual(res_agg_partial["positions_source_status"], "PARTIAL")
        self.assertEqual(res_agg_partial["total_notional_est"], 0.0)
        self.assertFalse(res_agg_partial["total_unrealized_pnl_known"])

    # ──────────── T-09: Concurrent sync + equity + ExecutionIntent writes under WAL ────────────
    def test_t09_concurrent_writes_zero_locked_and_consistent_keys_hash(self):
        demo_acct, _ = self._seed_dual_env_config(okx_simulated=True)
        counter = {"n": 0}
        counter_lock = threading.Lock()

        class _ConcurrentAdapter:
            def fetch_positions(self):
                with counter_lock:
                    counter["n"] += 1
                    idx = counter["n"]
                return [{
                    "symbol": f"COIN{idx}/USDT:USDT", "side": "long", "contracts": 1,
                    "entryPrice": 100.0 + idx, "unrealizedPnl": float(idx), "leverage": 3, "initialMargin": 10.0,
                }]

            def fetch_pending_tpsl_map(self):
                return {}

            def fetch_balance(self):
                return {"total": {"USDT": 5000.0}, "free": {"USDT": 4500.0}}

            def close(self):
                pass

        register_adapter_factory_override("okx", lambda ctx, creds, pub: _ConcurrentAdapter())

        def _do_sync():
            return ("sync", sync_positions())

        def _do_equity():
            return ("equity", record_equity_snapshot())

        def _do_intent(i: int):
            db = self.Session()
            try:
                db.add(ExecutionIntent(
                    intent_id=f"intent-{uuid.uuid4().hex}",
                    idempotency_key=f"idem-{i}-{uuid.uuid4().hex}",
                    client_order_id=f"cid-{i}",
                    exchange="okx", environment="demo", account_id=demo_acct,
                    symbol="BTC-USDT-SWAP", action="open_long", side="long",
                    order_state="CREATED", protection_state="NONE",
                ))
                db.commit()
                return ("intent", True)
            finally:
                db.close()

        with patch("app.engine.SessionLocal", self.Session):
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                futs = [
                    pool.submit(_do_sync),
                    pool.submit(_do_sync),
                    pool.submit(_do_sync),
                    pool.submit(_do_sync),
                    pool.submit(_do_equity),
                    pool.submit(_do_intent, 1),
                    pool.submit(_do_intent, 2),
                ]
                results = [f.result(timeout=20) for f in futs]

        for kind, ok in results:
            self.assertTrue(ok, f"Concurrent task {kind} failed")

        db = self.Session()
        try:
            scope_row = db.query(PositionSyncScope).filter(PositionSyncScope.account_id == demo_acct).one()
            self.assertEqual(scope_row.current_generation, 4)
            self.assertEqual(scope_row.last_attempt_status, "OK")
            pos_rows = db.query(Position).filter(Position.account_id == demo_acct).all()
            self.assertEqual(len(pos_rows), scope_row.last_ok_expected_count)
            self.assertTrue(all(p.sync_batch_id == scope_row.last_ok_batch_id for p in pos_rows))
            self.assertTrue(all(p.sync_generation == scope_row.last_ok_generation for p in pos_rows))
            actual_hash = compute_positions_keys_hash((p.id, p.symbol, p.side) for p in pos_rows)
            self.assertEqual(actual_hash, scope_row.last_ok_keys_hash)

            batches = db.query(PositionSyncBatch).filter(
                PositionSyncBatch.account_id == demo_acct
            ).order_by(PositionSyncBatch.generation.asc()).all()
            self.assertEqual([b.generation for b in batches], [1, 2, 3, 4])
            self.assertEqual(db.query(ExecutionIntent).count(), 2)
        finally:
            db.close()

    # ──────────── T-10: Sync failure does not inherit old OK and does not affect other scope ────────────
    def test_t10_sync_failure_marks_only_failed_scope_and_preserves_other_scope(self):
        self._seed_dual_env_config(okx_simulated=True)

        class _OkAdapter:
            def fetch_positions(self):
                return [{
                    "symbol": "BTC/USDT:USDT", "side": "long", "contracts": 1,
                    "entryPrice": 90000.0, "unrealizedPnl": 25.0, "leverage": 5, "initialMargin": 100.0,
                }]

            def fetch_pending_tpsl_map(self):
                return {}

            def close(self):
                pass

        register_adapter_factory_override("okx", lambda ctx, creds, pub: _OkAdapter())
        with patch("app.engine.SessionLocal", self.Session):
            self.assertTrue(sync_positions(environment="demo"))
            self.assertTrue(sync_positions(environment="live"))

        class _FailAdapter:
            def fetch_positions(self):
                raise RuntimeError("simulated network timeout")

            def close(self):
                pass

        register_adapter_factory_override("okx", lambda ctx, creds, pub: _FailAdapter())
        with patch("app.engine.SessionLocal", self.Session):
            self.assertFalse(sync_positions(environment="demo"))

        db = self.Session()
        try:
            ov_demo = build_risk_overview(db, exchange="okx", environment="demo")
            self.assertFalse(ov_demo["positions_source_confirmed"])
            self.assertEqual(ov_demo["positions_source_status"], "SYNC_FAILED")
            # Original demo position row still preserved in DB
            self.assertEqual(db.query(Position).filter(Position.environment == "demo").count(), 1)

            ov_live = build_risk_overview(db, exchange="okx", environment="live")
            self.assertTrue(ov_live["positions_source_confirmed"])
            self.assertEqual(ov_live["positions_source_status"], "CONFIRMED")
            self.assertTrue(ov_live["total_unrealized_pnl_known"])
            self.assertEqual(ov_live["total_unrealized_pnl"], 25.0)
        finally:
            db.close()

    # ──────────── T-11: Migration idempotency (3x) + rollback safety + archive_legacy_positions CLI ────────────
    def test_t11_migration_idempotency_legacy_preservation_and_archive_cli(self):
        from scripts.archive_legacy_positions import archive_legacy_positions

        legacy_db = Path(self._tmpdir.name) / "v212_legacy.db"
        conn = sqlite3.connect(legacy_db)
        conn.executescript(
            """
            CREATE TABLE system_config (id INTEGER PRIMARY KEY, okx_simulated INTEGER DEFAULT 1);
            INSERT INTO system_config (id, okx_simulated) VALUES (1, 1);
            CREATE TABLE positions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol VARCHAR(50) NOT NULL,
                side VARCHAR(20) NOT NULL,
                size REAL DEFAULT 0,
                exchange VARCHAR(20) DEFAULT 'LEGACY',
                environment VARCHAR(10) DEFAULT 'LEGACY',
                account_id VARCHAR(80) DEFAULT 'LEGACY'
            );
            INSERT INTO positions (symbol, side, size, exchange, environment, account_id)
            VALUES ('BTC-USDT-SWAP', 'long', 2.0, 'okx', 'demo', 'LEGACY');
            CREATE TABLE equity_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                total_equity REAL NOT NULL,
                exchange VARCHAR(20) DEFAULT 'LEGACY',
                environment VARCHAR(10) DEFAULT 'LEGACY',
                account_id VARCHAR(80) DEFAULT 'LEGACY'
            );
            INSERT INTO equity_snapshots (total_equity) VALUES (1000.0);
            """
        )
        conn.commit()
        conn.close()

        r1 = run_sqlite_migrations(legacy_db)
        r2 = run_sqlite_migrations(legacy_db)
        r3 = run_sqlite_migrations(legacy_db)

        self.assertEqual(r1["version"], "2.1.3")
        self.assertEqual(SCHEMA_VERSION, "2.1.3")
        self.assertIn("system_config.config_revision", r1["added_columns"])
        self.assertIn("positions.sync_batch_id", r1["added_columns"])
        self.assertIn("positions.sync_generation", r1["added_columns"])
        self.assertIn("positions.unrealized_pnl_explicit", r1["added_columns"])
        self.assertIn("positions.synced_at", r1["added_columns"])
        self.assertIn("equity_snapshots.sync_batch_id", r1["added_columns"])
        self.assertIn("equity_snapshots.config_revision", r1["added_columns"])
        self.assertEqual(r2["added_columns"], [])
        self.assertEqual(r3["added_columns"], [])

        conn = sqlite3.connect(legacy_db)
        try:
            # Legacy row preserved without forged backfill
            row = conn.execute(
                "SELECT symbol, account_id, sync_batch_id, unrealized_pnl_explicit FROM positions WHERE id=1"
            ).fetchone()
            self.assertEqual(row, ("BTC-USDT-SWAP", "LEGACY", "", 0))
            # Old-style query ignoring new columns still works (code rollback compatibility)
            old_row = conn.execute("SELECT id, symbol, side, size FROM positions WHERE id=1").fetchone()
            self.assertEqual(old_row, (1, "BTC-USDT-SWAP", "long", 2.0))
            ver = conn.execute("SELECT version FROM schema_migrations WHERE version='2.1.3'").fetchone()
            self.assertEqual(ver, ("2.1.3",))
            # Insert a non-legacy synced row to ensure archive CLI does NOT touch it
            conn.execute(
                "INSERT INTO positions (symbol, side, size, exchange, environment, account_id, sync_batch_id, sync_generation, unrealized_pnl_explicit) "
                "VALUES ('ETH-USDT-SWAP', 'short', 1.0, 'okx', 'demo', 'real-acct', 'batch-1', 1, 1)"
            )
            conn.commit()
        finally:
            conn.close()

        # Dry-run leaves all rows untouched
        dry = archive_legacy_positions(legacy_db, apply=False)
        self.assertEqual(dry["mode"], "dry-run")
        self.assertEqual(dry["matched_count"], 1)
        self.assertEqual(dry["deleted_count"], 0)

        # --apply without --backup-dir must raise
        with self.assertRaises(ValueError):
            archive_legacy_positions(legacy_db, apply=True, backup_dir=None)

        # --apply with --backup-dir exports JSON archive then deletes ONLY matched legacy row
        bdir = Path(self._tmpdir.name) / "legacy_backups"
        applied = archive_legacy_positions(legacy_db, apply=True, backup_dir=bdir)
        self.assertEqual(applied["deleted_count"], 1)
        archive_file = Path(applied["archived_path"])
        self.assertTrue(archive_file.exists())
        archived_data = json.loads(archive_file.read_text(encoding="utf-8"))
        self.assertEqual(archived_data["count"], 1)
        self.assertEqual(archived_data["rows"][0]["account_id"], "LEGACY")

        conn = sqlite3.connect(legacy_db)
        try:
            remaining = conn.execute("SELECT symbol, account_id FROM positions").fetchall()
            self.assertEqual(remaining, [("ETH-USDT-SWAP", "real-acct")])
        finally:
            conn.close()

    # ──────────── T-12: Redline zero-change audit + scoped risk_overview alerts/reconcile/positions API ────────────
    def test_t12_redlines_untouched_and_scoped_alerts_reconcile_positions_api(self):
        repo_root = Path(__file__).resolve().parents[1]
        changed = subprocess.check_output(
            ["git", "diff", "--name-only", "HEAD"],
            cwd=str(repo_root),
            text=True,
        ).splitlines()

        forbidden_files = {
            "app/execution/runner.py",
            "app/execution/order_service.py",
            "app/risk_guard.py",
            "app/risk/preflight.py",
            "app/risk/emergency_service.py",
            "app/risk/account_limits.py",
            "app/main.py",
            "app/config.py",
        }
        touched_forbidden = sorted(forbidden_files.intersection(changed))
        self.assertEqual(touched_forbidden, [], f"Redline files modified: {touched_forbidden}")

        # Verify manual_close in app/routers/trading.py is untouched
        trading_diff = subprocess.check_output(
            ["git", "diff", "-U0", "HEAD", "--", "app/routers/trading.py"],
            cwd=str(repo_root),
            text=True,
        )
        self.assertNotIn("def manual_close", trading_diff)
        self.assertNotIn("exchange_close_position", trading_diff)

        # Verify scoped recent_alerts, last_reconcile, and GET /api/positions filtering
        demo_acct, live_acct = self._seed_dual_env_config(okx_simulated=True)
        db = self.Session()
        try:
            s1 = Strategy(name="S-Demo", exchange="okx", execution_environment="demo", prompt_template="p")
            db.add(s1)
            db.flush()
            db.add_all([
                StrategyLog(strategy_id=s1.id, symbol="BTC-USDT-SWAP", error_message="demo-alert", exchange="okx", environment="demo", account_id=demo_acct),
                StrategyLog(strategy_id=s1.id, symbol="ETH-USDT-SWAP", error_message="live-alert", exchange="okx", environment="live", account_id=live_acct),
                RiskEvent(exchange="okx", environment="demo", account_id=demo_acct, event_type="reconciliation", message="demo-reconcile"),
                RiskEvent(exchange="okx", environment="live", account_id=live_acct, event_type="reconciliation", message="live-reconcile"),
                Position(exchange="okx", environment="demo", account_id=demo_acct, symbol="BTC-USDT-SWAP", side="long", size=1.0),
                Position(exchange="okx", environment="live", account_id=live_acct, symbol="ETH-USDT-SWAP", side="short", size=1.0),
                Position(exchange="okx", environment="demo", account_id="LEGACY", symbol="OLD-USDT-SWAP", side="long", size=1.0),
            ])
            db.commit()

            ov_demo = build_risk_overview(db, exchange="okx", environment="demo")
            self.assertEqual([a["message"] for a in ov_demo["recent_alerts"]], ["demo-alert"])
            self.assertEqual(ov_demo["global_recent_alerts_count"], 2)
            self.assertEqual(ov_demo["last_reconciliation"]["message"], "demo-reconcile")
            self.assertEqual(ov_demo["last_reconciliation"]["scope"], "scoped")

            ov_live = build_risk_overview(db, exchange="okx", environment="live")
            self.assertEqual([a["message"] for a in ov_live["recent_alerts"]], ["live-alert"])
            self.assertEqual(ov_live["last_reconciliation"]["message"], "live-reconcile")
        finally:
            db.close()

        resp_scoped = self.client.get(f"/api/positions?exchange=okx&environment=demo&account_id={demo_acct}")
        self.assertEqual(resp_scoped.status_code, 200)
        items = resp_scoped.json()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["symbol"], "BTC-USDT-SWAP")
        self.assertEqual(items[0]["environment"], "demo")
        self.assertIn("source_trusted", items[0])
        self.assertIn("source_status", items[0])


if __name__ == "__main__":
    unittest.main()
