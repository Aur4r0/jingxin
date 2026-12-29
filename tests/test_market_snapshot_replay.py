"""Tests for StrategyLog market_snapshot persistence, migration, and read-only replay API."""

from __future__ import annotations

import json
import math
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.engine import (
    MARKET_SNAPSHOT_MAX_BYTES,
    MARKET_SNAPSHOT_MAX_CANDLES,
    _run_strategy_for_symbol,
    build_market_snapshot,
)
from app.execution.context import ExecutionContext
from app.main import AuthRequiredMiddleware, app
from app.migrations import SCHEMA_VERSION, run_sqlite_migrations
from app.models import Base, Strategy, StrategyLog, SystemConfig, get_db
from app.time_utils import utc_now_naive
from tests.helpers import authenticated_client


def _make_candles(count: int, *, base_price: float = 65000.0, start_ts: int = 1700000000000, step_ms: int = 900000) -> list[list]:
    rows = []
    for i in range(count):
        ts = start_ts + i * step_ms
        drift = math.sin(i / 5.0) * 120.0 + i * 2.5
        o = round(base_price + drift, 2)
        h = round(o + 45.0, 2)
        l = round(o - 40.0, 2)
        c = round(o + 15.0, 2)
        v = round(1200.0 + (i % 7) * 85.5, 2)
        rows.append([ts, o, h, l, c, v])
    return rows


def _strict_json_loads(raw: str):
    def _reject(token: str):
        raise ValueError(f"Non-finite JSON constant: {token}")
    return json.loads(raw, parse_constant=_reject)


class MarketSnapshotMigrationTests(unittest.TestCase):
    def test_strategy_logs_market_snapshot_migration_is_idempotent_and_rollback_safe(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy_logs.db"
            conn = sqlite3.connect(db_path)
            conn.executescript(
                """
                CREATE TABLE strategy_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    strategy_id INTEGER NOT NULL,
                    symbol VARCHAR(50) NOT NULL,
                    prompt_sent TEXT DEFAULT '',
                    ai_raw_response TEXT DEFAULT '',
                    parsed_action VARCHAR(20) DEFAULT '',
                    parsed_confidence INTEGER DEFAULT 0,
                    parsed_reasoning TEXT DEFAULT '',
                    order_placed INTEGER DEFAULT 0,
                    order_id VARCHAR(100) DEFAULT '',
                    error_message TEXT DEFAULT '',
                    created_at DATETIME
                );
                INSERT INTO strategy_logs (strategy_id, symbol, parsed_action, parsed_confidence)
                VALUES (1, 'BTC-USDT-SWAP', 'hold', 55);
                """
            )
            conn.commit()
            conn.close()

            r1 = run_sqlite_migrations(db_path)
            self.assertEqual(r1["version"], SCHEMA_VERSION)
            self.assertIn("strategy_logs.market_snapshot", r1["added_columns"])

            # Repeated migration is strictly idempotent
            r2 = run_sqlite_migrations(db_path)
            self.assertEqual(r2["added_columns"], [])

            conn = sqlite3.connect(db_path)
            cols = {row[1]: row for row in conn.execute("PRAGMA table_info(strategy_logs)").fetchall()}
            self.assertIn("market_snapshot", cols)
            # Column is nullable (notnull == 0)
            self.assertEqual(cols["market_snapshot"][3], 0)

            # Historical row preserved with NULL market_snapshot
            row = conn.execute(
                "SELECT symbol, parsed_action, market_snapshot FROM strategy_logs WHERE id = 1"
            ).fetchone()
            self.assertEqual(row, ("BTC-USDT-SWAP", "hold", None))

            # Code rollback compatibility: old code inserting without market_snapshot still succeeds
            conn.execute(
                "INSERT INTO strategy_logs (strategy_id, symbol, parsed_action) VALUES (1, 'ETH-USDT-SWAP', 'hold')"
            )
            conn.commit()
            row2 = conn.execute(
                "SELECT symbol, market_snapshot FROM strategy_logs WHERE id = 2"
            ).fetchone()
            self.assertEqual(row2, ("ETH-USDT-SWAP", None))
            conn.close()


class MarketSnapshotBuilderTests(unittest.TestCase):
    def test_builder_sanitizes_nan_and_inf_and_caps_candles_to_120(self):
        candles = _make_candles(150)
        # Inject non-finite values into candles and indicators
        candles[140] = [candles[140][0], float("nan"), 65100.0, 64900.0, 65050.0, 500.0]  # invalid OHLC -> dropped
        candles[141] = [candles[141][0], 65000.0, float("inf"), 64900.0, 65050.0, 500.0]  # invalid OHLC -> dropped
        candles[142] = [candles[142][0], 65000.0, 65100.0, 64900.0, 65050.0, float("nan")]  # invalid vol -> 0.0
        candles[143] = [candles[143][0], 65000.0, 65100.0, 64900.0, 65050.0, float("-inf")]  # invalid vol -> 0.0

        indicators = {
            "rsi": float("nan"),
            "bb_upper": float("inf"),
            "bb_middle": 65000.0,
            "bb_lower": float("-inf"),
            "bb_position": 48.5,
            "macd_cross": "金叉",
            "secret_leak_should_be_ignored": "top-secret-api-key",
        }

        raw = build_market_snapshot(
            symbol="BTC-USDT-SWAP",
            timeframe="15m",
            exchange="okx",
            environment="demo",
            current_price=float("nan"),
            indicators=indicators,
            candles=candles,
            candle_ts=candles[-1][0],
        )
        self.assertIsNotNone(raw)
        self.assertLessEqual(len(raw.encode("utf-8")), MARKET_SNAPSHOT_MAX_BYTES)
        self.assertNotIn("NaN", raw)
        self.assertNotIn("Infinity", raw)
        self.assertNotIn("top-secret-api-key", raw)

        parsed = _strict_json_loads(raw)
        self.assertEqual(parsed["symbol"], "BTC-USDT-SWAP")
        self.assertEqual(parsed["timeframe"], "15m")
        self.assertEqual(parsed["exchange"], "okx")
        self.assertEqual(parsed["environment"], "demo")
        self.assertIsNone(parsed["current_price"])
        self.assertIsNone(parsed["indicators"]["rsi"])
        self.assertIsNone(parsed["indicators"]["bb_upper"])
        self.assertEqual(parsed["indicators"]["bb_middle"], 65000.0)
        self.assertIsNone(parsed["indicators"]["bb_lower"])
        self.assertEqual(parsed["indicators"]["macd_cross"], "金叉")
        self.assertNotIn("secret_leak_should_be_ignored", parsed["indicators"])

        # 120 tail candles minus 2 dropped invalid-OHLC candles = 118
        self.assertEqual(len(parsed["candles"]), MARKET_SNAPSHOT_MAX_CANDLES - 2)
        # Check volume sanitization on candles[142] and [143]
        vol_by_ts = {row[0]: row[5] for row in parsed["candles"]}
        self.assertEqual(vol_by_ts[candles[142][0]], 0.0)
        self.assertEqual(vol_by_ts[candles[143][0]], 0.0)

    def test_builder_enforces_strict_byte_cap_preserving_latest_candles(self):
        candles = _make_candles(120)
        indicators = {"rsi": 52.3, "bb_upper": 66000.0, "bb_middle": 65000.0, "bb_lower": 64000.0}

        # Default cap holds 120 candles cleanly
        full_raw = build_market_snapshot(
            symbol="BTC-USDT-SWAP",
            timeframe="15m",
            exchange="okx",
            environment="demo",
            current_price=candles[-1][4],
            indicators=indicators,
            candles=candles,
            candle_ts=candles[-1][0],
        )
        self.assertIsNotNone(full_raw)
        self.assertLessEqual(len(full_raw.encode("utf-8")), MARKET_SNAPSHOT_MAX_BYTES)
        self.assertEqual(len(_strict_json_loads(full_raw)["candles"]), 120)

        # Tight byte cap trims oldest candles while retaining latest bars
        tight_cap = 1024
        trimmed_raw = build_market_snapshot(
            symbol="BTC-USDT-SWAP",
            timeframe="15m",
            exchange="okx",
            environment="demo",
            current_price=candles[-1][4],
            indicators=indicators,
            candles=candles,
            candle_ts=candles[-1][0],
            max_bytes=tight_cap,
        )
        self.assertIsNotNone(trimmed_raw)
        self.assertLessEqual(len(trimmed_raw.encode("utf-8")), tight_cap)
        trimmed = _strict_json_loads(trimmed_raw)
        self.assertGreater(len(trimmed["candles"]), 0)
        self.assertLess(len(trimmed["candles"]), 120)
        # Most recent candle is preserved at the tail
        self.assertEqual(trimmed["candles"][-1][0], candles[-1][0])

        # Impossibly small byte cap degrades cleanly to None
        impossible = build_market_snapshot(
            symbol="BTC-USDT-SWAP",
            timeframe="15m",
            exchange="okx",
            environment="demo",
            current_price=65000.0,
            indicators=indicators,
            candles=candles,
            max_bytes=16,
        )
        self.assertIsNone(impossible)

    def test_builder_degrades_to_none_on_unexpected_exception(self):
        with patch("app.engine._compact_closed_candles", side_effect=RuntimeError("boom")):
            res = build_market_snapshot(
                symbol="BTC-USDT-SWAP",
                timeframe="15m",
                exchange="okx",
                environment="demo",
                current_price=65000.0,
                indicators={"rsi": 50.0},
                candles=_make_candles(30),
            )
        self.assertIsNone(res)


class EngineDecisionSnapshotPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        self.db = self.Session()
        self.strategy = Strategy(
            name="Snapshot Test Strategy",
            enabled=True,
            exchange="okx",
            execution_environment="demo",
            prompt_template="Symbol={symbol} Price={current_price}",
            symbols_json=json.dumps(["BTC-USDT-SWAP"]),
            timeframe="15m",
            use_ai=False,
        )
        self.db.add(self.strategy)
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def _ctx(self) -> ExecutionContext:
        return ExecutionContext(
            exchange="okx",
            environment="demo",
            account_id="acct_demo_test",
            execution_id="exec_snap_001",
            strategy_id=self.strategy.id,
            config_version="v1",
            started_at=utc_now_naive(),
        )

    def test_strategy_evaluation_persists_closed_candle_snapshot(self):
        raw_candles = _make_candles(150)  # 149 closed + 1 unclosed tail bar
        adapter = MagicMock()
        adapter.fetch_ohlcv.return_value = raw_candles
        adapter.fetch_ticker.return_value = {"last": raw_candles[-2][4]}

        with patch(
            "app.engine._rules_engine",
            return_value={"action": "hold", "confidence": 55, "reasoning": "test hold", "tp_price": None, "sl_price": None},
        ):
            res = _run_strategy_for_symbol(
                self.db,
                self.strategy,
                "BTC-USDT-SWAP",
                equity=1000.0,
                available=900.0,
                all_positions=[],
                context=self._ctx(),
                adapter=adapter,
            )
        self.assertEqual(res.action, "hold")

        log = self.db.query(StrategyLog).filter(StrategyLog.strategy_id == self.strategy.id).first()
        self.assertIsNotNone(log)
        self.assertIsNotNone(log.market_snapshot)
        self.assertLessEqual(len(log.market_snapshot.encode("utf-8")), MARKET_SNAPSHOT_MAX_BYTES)

        snap = _strict_json_loads(log.market_snapshot)
        self.assertEqual(snap["symbol"], "BTC-USDT-SWAP")
        self.assertEqual(snap["timeframe"], "15m")
        self.assertEqual(snap["exchange"], "okx")
        self.assertEqual(snap["environment"], "demo")
        self.assertGreater(snap["current_price"], 0)
        self.assertIn("rsi", snap["indicators"])
        self.assertIn("bb_upper", snap["indicators"])
        self.assertEqual(len(snap["candles"]), 120)
        # Tail candle must be the last CLOSED bar (raw_candles[-2]), NOT unclosed raw_candles[-1]
        self.assertEqual(snap["candles"][-1][0], raw_candles[-2][0])
        self.assertEqual(snap["candle_ts"], raw_candles[-2][0])

    def test_snapshot_builder_failure_never_blocks_decision_or_log_write(self):
        raw_candles = _make_candles(60)
        adapter = MagicMock()
        adapter.fetch_ohlcv.return_value = raw_candles
        adapter.fetch_ticker.return_value = {"last": raw_candles[-2][4]}

        with patch("app.engine._compact_closed_candles", side_effect=RuntimeError("snapshot crash")), patch(
            "app.engine._rules_engine",
            return_value={"action": "hold", "confidence": 55, "reasoning": "test hold", "tp_price": None, "sl_price": None},
        ):
            res = _run_strategy_for_symbol(
                self.db,
                self.strategy,
                "BTC-USDT-SWAP",
                equity=1000.0,
                available=900.0,
                all_positions=[],
                context=self._ctx(),
                adapter=adapter,
            )

        self.assertEqual(res.action, "hold")
        log = self.db.query(StrategyLog).filter(StrategyLog.strategy_id == self.strategy.id).first()
        self.assertIsNotNone(log)
        self.assertEqual(log.parsed_action, "hold")
        self.assertIsNone(log.market_snapshot)


class MarketSnapshotReplayApiTests(unittest.TestCase):
    def setUp(self):
        AuthRequiredMiddleware.login_attempts.clear()
        self.tmp = tempfile.TemporaryDirectory()
        db_file = Path(self.tmp.name) / "api_snapshot_test.db"
        self.engine = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)

        def _override_get_db():
            db = self.Session()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = _override_get_db

        db = self.Session()
        try:
            db.add(SystemConfig(id=1))
            strat = Strategy(
                name="Replay API Strategy",
                enabled=False,
                exchange="okx",
                execution_environment="demo",
                prompt_template="test",
                symbols_json='["BTC-USDT-SWAP"]',
            )
            db.add(strat)
            db.commit()

            candles = _make_candles(30)
            snap_json = build_market_snapshot(
                symbol="BTC-USDT-SWAP",
                timeframe="15m",
                exchange="okx",
                environment="demo",
                current_price=candles[-1][4],
                indicators={"rsi": 61.2, "bb_position": 72.5, "macd_cross": "金叉"},
                candles=candles,
                candle_ts=candles[-1][0],
            )
            log_with_snap = StrategyLog(
                strategy_id=strat.id,
                symbol="BTC-USDT-SWAP",
                prompt_sent="INTERNAL_PROMPT_SECRET",
                ai_raw_response='{"action":"hold"}',
                parsed_action="hold",
                parsed_confidence=60,
                parsed_reasoning="等待突破",
                exchange="okx",
                environment="demo",
                account_id="acct_internal_hash",
                execution_id="exec_replay_1",
                execution_status="HOLD",
                candle_ts=candles[-1][0],
                market_snapshot=snap_json,
            )
            log_legacy_null = StrategyLog(
                strategy_id=strat.id,
                symbol="ETH-USDT-SWAP",
                parsed_action="hold",
                parsed_confidence=50,
                parsed_reasoning="旧日志无快照",
                exchange="LEGACY",
                environment="LEGACY",
                account_id="LEGACY",
                market_snapshot=None,
            )
            log_corrupt = StrategyLog(
                strategy_id=strat.id,
                symbol="SOL-USDT-SWAP",
                parsed_action="hold",
                market_snapshot="{corrupt-json",
            )
            log_nan_raw = StrategyLog(
                strategy_id=strat.id,
                symbol="SOL-USDT-SWAP",
                parsed_action="hold",
                market_snapshot='{"current_price": NaN}',
            )
            db.add_all([log_with_snap, log_legacy_null, log_corrupt, log_nan_raw])
            db.commit()
            self.log_with_snap_id = log_with_snap.id
            self.log_legacy_id = log_legacy_null.id
            self.log_corrupt_id = log_corrupt.id
            self.log_nan_id = log_nan_raw.id
        finally:
            db.close()

    def tearDown(self):
        app.dependency_overrides.pop(get_db, None)
        self.engine.dispose()
        self.tmp.cleanup()

    def _authed_client(self) -> TestClient:
        from app.config import settings
        import app.routers.pages as pages_mod

        if not (pages_mod.LOGIN_USERNAME and settings.app_username):
            p1 = patch.object(pages_mod, "LOGIN_USERNAME", "test-admin")
            p2 = patch.object(settings, "app_username", "test-admin")
            p1.start()
            p2.start()
            self.addCleanup(p1.stop)
            self.addCleanup(p2.stop)
        return authenticated_client()

    def test_snapshot_endpoint_requires_authentication(self):
        client = TestClient(app)
        resp = client.get(f"/api/logs/{self.log_with_snap_id}/snapshot")
        self.assertEqual(resp.status_code, 401)

    def test_snapshot_endpoint_returns_404_for_missing_log(self):
        client = self._authed_client()
        resp = client.get("/api/logs/999999/snapshot")
        self.assertEqual(resp.status_code, 404)

    def test_snapshot_endpoint_returns_parsed_snapshot_without_credential_leak(self):
        client = self._authed_client()
        resp = client.get(f"/api/logs/{self.log_with_snap_id}/snapshot")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["log_id"], self.log_with_snap_id)
        self.assertEqual(body["symbol"], "BTC-USDT-SWAP")
        self.assertEqual(body["parsed_action"], "hold")
        self.assertTrue(body["has_snapshot"])
        self.assertIsInstance(body["snapshot"], dict)
        self.assertEqual(len(body["snapshot"]["candles"]), 30)
        self.assertEqual(body["snapshot"]["indicators"]["rsi"], 61.2)
        # Zero credential or internal prompt/account leakage
        raw_text = resp.text
        self.assertNotIn("INTERNAL_PROMPT_SECRET", raw_text)
        self.assertNotIn("acct_internal_hash", raw_text)
        self.assertNotIn("account_id", body)
        self.assertNotIn("prompt_sent", body)

    def test_snapshot_endpoint_returns_valid_empty_state_for_legacy_or_corrupt_logs(self):
        client = self._authed_client()
        for lid in (self.log_legacy_id, self.log_corrupt_id, self.log_nan_id):
            resp = client.get(f"/api/logs/{lid}/snapshot")
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertEqual(body["log_id"], lid)
            self.assertFalse(body["has_snapshot"])
            self.assertIsNone(body["snapshot"])

    def test_logs_list_endpoint_excludes_market_snapshot_payload(self):
        client = self._authed_client()
        resp = client.get("/api/logs?page=1&page_size=20")
        self.assertEqual(resp.status_code, 200)
        items = resp.json()
        self.assertGreaterEqual(len(items), 4)
        for item in items:
            self.assertNotIn("market_snapshot", item)
            self.assertNotIn("snapshot", item)


if __name__ == "__main__":
    unittest.main()
