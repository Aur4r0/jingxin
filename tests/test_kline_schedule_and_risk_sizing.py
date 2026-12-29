"""Tests for Loop 10: UTC K-line close schedule alignment & risk-based position sizing."""

from __future__ import annotations

import math
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger
from pydantic import ValidationError

from app.adapters.base import MarketSpecs
from app.backtest import BacktestError, simulate_candles
from app.engine import (
    _execute_open,
    build_strategy_schedule_trigger,
    reload_all_jobs,
    scheduler,
    should_catchup_missed_close,
)
from app.execution.context import ExecutionContext
from app.execution.order_state import OrderState, ProtectionState
from app.execution.result import ExecutionStatus
from app.execution.runner import compute_risk_based_notional, execute_open_with_adapter
from app.migrations import run_sqlite_migrations
from app.models import Base, SessionLocal, Strategy, StrategyLog, SystemConfig, init_db
from app.schemas import StrategyCreate, StrategyOut, StrategyUpdate
from app.strategy_docs import DocError, import_doc_to_strategy, parse_doc_text, render_doc


def _make_candles(n: int = 80, start_ts: int = 1_700_000_000_000, step_ms: int = 900_000, price: float = 100.0):
    rows = []
    for i in range(n):
        ts = start_ts + i * step_ms
        rows.append([ts, price, price * 1.005, price * 0.995, price, 1000.0])
    return rows


class TestKlineScheduleAlignment(unittest.TestCase):
    """Feature A1: build_strategy_schedule_trigger UTC CronTrigger alignment."""

    def test_matching_timeframes_align_to_utc_close_plus_offset(self):
        cases = [
            # (timeframe, interval_minutes, reference_utc, expected_next_utc)
            ("5m", 5, datetime(2026, 1, 1, 0, 0, 21, tzinfo=timezone.utc), datetime(2026, 1, 1, 0, 5, 20, tzinfo=timezone.utc)),
            ("15m", 15, datetime(2026, 1, 1, 0, 1, 0, tzinfo=timezone.utc), datetime(2026, 1, 1, 0, 15, 20, tzinfo=timezone.utc)),
            ("30m", 30, datetime(2026, 1, 1, 0, 1, 0, tzinfo=timezone.utc), datetime(2026, 1, 1, 0, 30, 20, tzinfo=timezone.utc)),
            ("1h", 60, datetime(2026, 1, 1, 0, 1, 0, tzinfo=timezone.utc), datetime(2026, 1, 1, 1, 0, 20, tzinfo=timezone.utc)),
            ("2h", 120, datetime(2026, 1, 1, 0, 1, 0, tzinfo=timezone.utc), datetime(2026, 1, 1, 2, 0, 20, tzinfo=timezone.utc)),
            ("4h", 240, datetime(2026, 1, 1, 0, 1, 0, tzinfo=timezone.utc), datetime(2026, 1, 1, 4, 0, 20, tzinfo=timezone.utc)),
            ("6h", 360, datetime(2026, 1, 1, 0, 1, 0, tzinfo=timezone.utc), datetime(2026, 1, 1, 6, 0, 20, tzinfo=timezone.utc)),
            ("12h", 720, datetime(2026, 1, 1, 0, 1, 0, tzinfo=timezone.utc), datetime(2026, 1, 1, 12, 0, 20, tzinfo=timezone.utc)),
            ("1d", 1440, datetime(2026, 1, 1, 0, 1, 0, tzinfo=timezone.utc), datetime(2026, 1, 2, 0, 0, 20, tzinfo=timezone.utc)),
        ]
        for tf, interval, ref, expected in cases:
            with self.subTest(timeframe=tf, interval=interval):
                trig = build_strategy_schedule_trigger(tf, interval)
                self.assertIsInstance(trig, CronTrigger)
                self.assertEqual(str(trig.timezone), "UTC")
                next_fire = trig.get_next_fire_time(None, ref)
                self.assertEqual(next_fire, expected)

    def test_4h_6h_1d_15m_full_cycle_slots(self):
        # 4h: 0,4,8,12,16,20 UTC
        t4 = build_strategy_schedule_trigger("4h", 240, close_offset_seconds=20)
        cur = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
        hours_4h = []
        for _ in range(6):
            cur = t4.get_next_fire_time(None, cur)
            hours_4h.append((cur.hour, cur.minute, cur.second))
            cur = cur + timedelta(seconds=1)
        self.assertEqual(hours_4h, [(0, 0, 20), (4, 0, 20), (8, 0, 20), (12, 0, 20), (16, 0, 20), (20, 0, 20)])

        # 6h: 0,6,12,18 UTC
        t6 = build_strategy_schedule_trigger("6h", 360, close_offset_seconds=20)
        cur = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
        hours_6h = []
        for _ in range(4):
            cur = t6.get_next_fire_time(None, cur)
            hours_6h.append((cur.hour, cur.minute, cur.second))
            cur = cur + timedelta(seconds=1)
        self.assertEqual(hours_6h, [(0, 0, 20), (6, 0, 20), (12, 0, 20), (18, 0, 20)])

        # 15m: 0,15,30,45
        t15 = build_strategy_schedule_trigger("15m", 15, close_offset_seconds=20)
        cur = datetime(2026, 1, 1, 3, 0, 0, tzinfo=timezone.utc)
        mins_15m = []
        for _ in range(4):
            cur = t15.get_next_fire_time(None, cur)
            mins_15m.append((cur.hour, cur.minute, cur.second))
            cur = cur + timedelta(seconds=1)
        self.assertEqual(mins_15m, [(3, 0, 20), (3, 15, 20), (3, 30, 20), (3, 45, 20)])

    def test_interval_mismatch_aligned_uses_interval_utc_multiples(self):
        # 15m kline executed every 30m -> aligns to 0,30 + 20s UTC
        trig = build_strategy_schedule_trigger("15m", 30, close_offset_seconds=20)
        self.assertIsInstance(trig, CronTrigger)
        self.assertEqual(str(trig.timezone), "UTC")
        ref = datetime(2026, 1, 1, 5, 1, 0, tzinfo=timezone.utc)
        self.assertEqual(trig.get_next_fire_time(None, ref), datetime(2026, 1, 1, 5, 30, 20, tzinfo=timezone.utc))

        # 1h kline executed every 240m (4h) -> aligns to 0,4,8,12,16,20 UTC
        trig2 = build_strategy_schedule_trigger("1h", 240, close_offset_seconds=15)
        self.assertIsInstance(trig2, CronTrigger)
        self.assertEqual(trig2.get_next_fire_time(None, ref), datetime(2026, 1, 1, 8, 0, 15, tzinfo=timezone.utc))

    def test_non_divisible_interval_falls_back_to_interval_trigger_with_warning(self):
        for tf, bad_interval in [("15m", 7), ("1h", 90), ("4h", 300), ("1d", 1500)]:
            with self.subTest(timeframe=tf, interval=bad_interval):
                with self.assertLogs("app.engine", level="WARNING") as cm:
                    trig = build_strategy_schedule_trigger(tf, bad_interval)
                self.assertIsInstance(trig, IntervalTrigger)
                self.assertEqual(trig.interval, timedelta(minutes=bad_interval))
                self.assertTrue(any("IntervalTrigger" in line for line in cm.output))


class TestMissedCloseCatchup(unittest.TestCase):
    """Feature A2: should_catchup_missed_close & startup reload_all_jobs integration."""

    def test_catchup_within_5min_window_without_recent_log(self):
        strat = SimpleNamespace(enabled=True, timeframe="4h", interval_minutes=240)
        # Before the +20s CronTrigger settling offset -> False (let normal :20 CronTrigger fire)
        self.assertFalse(should_catchup_missed_close(strat, datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)))
        self.assertFalse(should_catchup_missed_close(strat, datetime(2026, 1, 1, 0, 0, 15, tzinfo=timezone.utc)))
        self.assertFalse(should_catchup_missed_close(strat, datetime(2026, 1, 1, 4, 0, 0, tzinfo=timezone.utc)))
        self.assertFalse(should_catchup_missed_close(strat, datetime(2026, 1, 1, 4, 0, 15, tzinfo=timezone.utc)))
        self.assertFalse(should_catchup_missed_close(strat, datetime(2026, 1, 1, 4, 0, 19, tzinfo=timezone.utc)))
        # At/after +20s offset and within 300s grace window -> True (genuinely missed CronTrigger)
        self.assertTrue(should_catchup_missed_close(strat, datetime(2026, 1, 1, 0, 0, 20, tzinfo=timezone.utc)))
        self.assertTrue(should_catchup_missed_close(strat, datetime(2026, 1, 1, 0, 0, 25, tzinfo=timezone.utc)))
        self.assertTrue(should_catchup_missed_close(strat, datetime(2026, 1, 1, 4, 0, 20, tzinfo=timezone.utc)))
        self.assertTrue(should_catchup_missed_close(strat, datetime(2026, 1, 1, 4, 0, 25, tzinfo=timezone.utc)))
        # 2m30s after close
        self.assertTrue(should_catchup_missed_close(strat, datetime(2026, 1, 1, 4, 2, 30, tzinfo=timezone.utc)))
        # Exactly 300s (5m) after close
        self.assertTrue(should_catchup_missed_close(strat, datetime(2026, 1, 1, 4, 5, 0, tzinfo=timezone.utc)))
        # Last log was BEFORE the 04:00 close -> should still catch up
        self.assertTrue(
            should_catchup_missed_close(
                strat,
                datetime(2026, 1, 1, 4, 2, 0, tzinfo=timezone.utc),
                last_log_at=datetime(2026, 1, 1, 0, 0, 25),  # naive UTC
            )
        )

    def test_no_catchup_after_grace_window_or_already_logged(self):
        strat = SimpleNamespace(enabled=True, timeframe="4h", interval_minutes=240)
        # 301s after close -> outside 5m window
        self.assertFalse(should_catchup_missed_close(strat, datetime(2026, 1, 1, 4, 5, 1, tzinfo=timezone.utc)))
        # 2 hours after close -> never chase
        self.assertFalse(should_catchup_missed_close(strat, datetime(2026, 1, 1, 6, 0, 0, tzinfo=timezone.utc)))
        # Already ran after 04:00 close
        self.assertFalse(
            should_catchup_missed_close(
                strat,
                datetime(2026, 1, 1, 4, 2, 0, tzinfo=timezone.utc),
                last_log_at=datetime(2026, 1, 1, 4, 0, 22),
            )
        )
        # Disabled strategy -> False
        disabled = SimpleNamespace(enabled=False, timeframe="4h", interval_minutes=240)
        self.assertFalse(should_catchup_missed_close(disabled, datetime(2026, 1, 1, 4, 1, 0, tzinfo=timezone.utc)))
        # Non-aligned interval -> False
        non_aligned = SimpleNamespace(enabled=True, timeframe="15m", interval_minutes=7)
        self.assertFalse(should_catchup_missed_close(non_aligned, datetime(2026, 1, 1, 4, 0, 10, tzinfo=timezone.utc)))

    def test_reload_all_jobs_schedules_cron_and_conditional_catchup(self):
        init_db()
        db = SessionLocal()
        try:
            db.query(StrategyLog).delete()
            db.query(Strategy).delete()
            db.commit()

            s_catch = Strategy(
                name="Catchup 4h",
                enabled=True,
                exchange="okx",
                execution_environment="demo",
                prompt_template="test",
                symbols_json='["BTC-USDT-SWAP"]',
                interval_minutes=240,
                timeframe="4h",
            )
            s_logged = Strategy(
                name="Already Logged 4h",
                enabled=True,
                exchange="okx",
                execution_environment="demo",
                prompt_template="test",
                symbols_json='["ETH-USDT-SWAP"]',
                interval_minutes=240,
                timeframe="4h",
            )
            db.add_all([s_catch, s_logged])
            db.commit()
            db.refresh(s_catch)
            db.refresh(s_logged)

            # Log for s_logged after 04:00 UTC close
            db.add(
                StrategyLog(
                    strategy_id=s_logged.id,
                    symbol="ETH-USDT-SWAP",
                    created_at=datetime(2026, 1, 1, 4, 0, 25),
                )
            )
            db.commit()

            # Startup at 00:00:15 UTC (before +20s CronTrigger) -> no premature catchup
            with patch("app.engine.utc_now", return_value=datetime(2026, 1, 1, 0, 0, 15, tzinfo=timezone.utc)):
                reload_all_jobs()
            self.assertIsNone(scheduler.get_job(f"strategy_catchup_{s_catch.id}"))
            self.assertIsNone(scheduler.get_job(f"strategy_catchup_{s_logged.id}"))

            # Startup at 00:00:25 UTC (after +20s CronTrigger) -> s_catch gets catchup
            with patch("app.engine.utc_now", return_value=datetime(2026, 1, 1, 0, 0, 25, tzinfo=timezone.utc)):
                reload_all_jobs()
            self.assertIsNotNone(scheduler.get_job(f"strategy_catchup_{s_catch.id}"))

            # Startup at 04:02:00 UTC -> s_catch gets catchup, s_logged does not
            with patch("app.engine.utc_now", return_value=datetime(2026, 1, 1, 4, 2, 0, tzinfo=timezone.utc)):
                reload_all_jobs()

            job_catch = scheduler.get_job(f"strategy_{s_catch.id}")
            self.assertIsNotNone(job_catch)
            self.assertIsInstance(job_catch.trigger, CronTrigger)
            catchup_job = scheduler.get_job(f"strategy_catchup_{s_catch.id}")
            self.assertIsNotNone(catchup_job)
            self.assertIsInstance(catchup_job.trigger, DateTrigger)
            self.assertIsNone(scheduler.get_job(f"strategy_catchup_{s_logged.id}"))

            # Startup at 04:10:00 UTC (outside 5m window) -> neither gets catchup
            with patch("app.engine.utc_now", return_value=datetime(2026, 1, 1, 4, 10, 0, tzinfo=timezone.utc)):
                reload_all_jobs()
            self.assertIsNone(scheduler.get_job(f"strategy_catchup_{s_catch.id}"))
            self.assertIsNone(scheduler.get_job(f"strategy_catchup_{s_logged.id}"))
        finally:
            for j in list(scheduler.get_jobs()):
                if j.id.startswith("strategy_"):
                    j.remove()
            db.query(StrategyLog).delete()
            db.query(Strategy).delete()
            db.commit()
            db.close()


class TestRiskBasedSizingConfigAndMigration(unittest.TestCase):
    """Feature B1: models, idempotent migration, schemas, and strategy_docs validation."""

    def test_migration_adds_risk_per_trade_pct_idempotently(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.db"
            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE strategies (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name VARCHAR(200) NOT NULL,
                    position_usdt REAL DEFAULT 100.0
                )
                """
            )
            conn.execute("INSERT INTO strategies (name, position_usdt) VALUES ('Legacy Strat', 250.0)")
            conn.commit()
            conn.close()

            res1 = run_sqlite_migrations(db_path)
            self.assertIn("strategies.risk_per_trade_pct", res1["added_columns"])

            # Existing row preserved and defaults to 0.0
            conn = sqlite3.connect(db_path)
            row = conn.execute("SELECT name, position_usdt, risk_per_trade_pct FROM strategies").fetchone()
            conn.close()
            self.assertEqual(row, ("Legacy Strat", 250.0, 0.0))

            # Second run is completely idempotent
            res2 = run_sqlite_migrations(db_path)
            self.assertEqual(res2["added_columns"], [])

    def test_schemas_validate_risk_per_trade_pct_bounds(self):
        default_create = StrategyCreate(name="Default", prompt_template="hello")
        self.assertEqual(default_create.risk_per_trade_pct, 0.0)

        valid_create = StrategyCreate(name="Risk1", prompt_template="hello", risk_per_trade_pct=1.5)
        self.assertEqual(valid_create.risk_per_trade_pct, 1.5)

        valid_max = StrategyCreate(name="Risk5", prompt_template="hello", risk_per_trade_pct=5.0)
        self.assertEqual(valid_max.risk_per_trade_pct, 5.0)

        with self.assertRaises(ValidationError):
            StrategyCreate(name="Neg", prompt_template="hello", risk_per_trade_pct=-0.1)
        with self.assertRaises(ValidationError):
            StrategyCreate(name="TooHigh", prompt_template="hello", risk_per_trade_pct=5.1)
        with self.assertRaises(ValidationError):
            StrategyUpdate(risk_per_trade_pct=5.01)
        with self.assertRaises(ValidationError):
            StrategyUpdate(risk_per_trade_pct=-1.0)

    def test_strategy_docs_yaml_risk_per_trade_pct_validation_and_roundtrip(self):
        base_doc = """---
slug: risk-test
name: Risk Test
exchange: okx
symbols: [BTC-USDT-SWAP]
schedule:
  interval_minutes: 240
  timeframe: 4h
engine:
  mode: rules
risk:
  position_usdt: 100
  leverage: 3
{risk_line}
---

Test body
"""
        # Default when omitted
        doc_default = parse_doc_text(base_doc.format(risk_line=""))
        self.assertEqual(doc_default.risk_per_trade_pct, 0.0)

        # Valid value + round-trip
        doc_valid = parse_doc_text(base_doc.format(risk_line="  risk_per_trade_pct: 1.25"))
        self.assertEqual(doc_valid.risk_per_trade_pct, 1.25)
        self.assertEqual(doc_valid.to_dict()["risk"]["risk_per_trade_pct"], 1.25)
        reparsed = parse_doc_text(render_doc(doc_valid))
        self.assertEqual(reparsed.risk_per_trade_pct, 1.25)

        # Reject bool, NaN, Inf, -Inf, out-of-range, string
        bad_lines = [
            "  risk_per_trade_pct: true",
            "  risk_per_trade_pct: false",
            "  risk_per_trade_pct: .nan",
            "  risk_per_trade_pct: .inf",
            "  risk_per_trade_pct: -.inf",
            "  risk_per_trade_pct: -0.5",
            "  risk_per_trade_pct: 5.01",
            "  risk_per_trade_pct: '1.0'",
        ]
        for line in bad_lines:
            with self.subTest(line=line):
                with self.assertRaises(DocError):
                    parse_doc_text(base_doc.format(risk_line=line))

        # Import to DB preserves risk_per_trade_pct and keeps strategy disabled/demo
        init_db()
        db = SessionLocal()
        try:
            strat = import_doc_to_strategy(db, doc_valid)
            self.assertEqual(strat.risk_per_trade_pct, 1.25)
            self.assertFalse(strat.enabled)
            self.assertFalse(strat.live_enabled)
            self.assertEqual(strat.execution_environment, "demo")
            db.delete(strat)
            db.commit()
        finally:
            db.close()


class TestRiskBasedSizingMathAndConsistency(unittest.TestCase):
    """Feature B2: Decimal math, double safety cap, Fail Closed, runner/engine/backtest consistency."""

    def test_exact_decimal_math_and_equal_risk_across_stop_distances(self):
        # Equity 1000, risk 1% -> risk_budget = 10 USDT
        # Case 1: 2% SL (100 -> 98) => raw_notional = 10 / 0.02 = 500 USDT
        n_2pct = compute_risk_based_notional(
            equity=Decimal("1000"),
            entry_price=Decimal("100"),
            sl_price=Decimal("98"),
            risk_per_trade_pct=Decimal("1.0"),
            leverage=3,
            max_position_pct=100.0,
        )
        self.assertEqual(n_2pct, Decimal("500"))

        # Case 2: 5% SL (100 -> 95) => raw_notional = 10 / 0.05 = 200 USDT
        n_5pct = compute_risk_based_notional(
            equity=Decimal("1000"),
            entry_price=Decimal("100"),
            sl_price=Decimal("95"),
            risk_per_trade_pct=Decimal("1.0"),
            leverage=3,
            max_position_pct=100.0,
        )
        self.assertEqual(n_5pct, Decimal("200"))

        # Both risk exactly 10 USDT at stop loss
        self.assertEqual(n_2pct * Decimal("0.02"), Decimal("10"))
        self.assertEqual(n_5pct * Decimal("0.05"), Decimal("10"))

        # Short side: entry 100, SL 104 (4% SL) => raw_notional = 10 / 0.04 = 250 USDT
        n_short = compute_risk_based_notional(
            equity=Decimal("1000"),
            entry_price=Decimal("100"),
            sl_price=Decimal("104"),
            risk_per_trade_pct=Decimal("1.0"),
            leverage=3,
            max_position_pct=100.0,
        )
        self.assertEqual(n_short, Decimal("250"))

    def test_double_safety_cap_prevents_extreme_notional_on_tight_sl(self):
        # Ultra-tight 0.1% SL => raw_notional = 10 / 0.001 = 10,000 USDT
        # Cap with max_position_pct=20, leverage=3 => 1000 * 3 * 0.20 = 600 USDT
        capped = compute_risk_based_notional(
            equity=1000,
            entry_price=100,
            sl_price=99.9,
            risk_per_trade_pct=1.0,
            leverage=3,
            max_position_pct=20.0,
        )
        self.assertEqual(capped, Decimal("600"))

        # When max_position_pct <= 0 or None, cap_pct falls back to 10.0 => 1000 * 3 * 0.10 = 300 USDT
        capped_zero = compute_risk_based_notional(
            equity=1000,
            entry_price=100,
            sl_price=99.9,
            risk_per_trade_pct=1.0,
            leverage=3,
            max_position_pct=0.0,
        )
        capped_none = compute_risk_based_notional(
            equity=1000,
            entry_price=100,
            sl_price=99.9,
            risk_per_trade_pct=1.0,
            leverage=3,
            max_position_pct=None,
        )
        self.assertEqual(capped_zero, Decimal("300"))
        self.assertEqual(capped_none, Decimal("300"))

    def test_fail_closed_on_invalid_or_zero_stop_distance(self):
        invalid_kwargs_list = [
            dict(equity=0, entry_price=100, sl_price=98, risk_per_trade_pct=1.0, leverage=3),
            dict(equity=-100, entry_price=100, sl_price=98, risk_per_trade_pct=1.0, leverage=3),
            dict(equity=float("nan"), entry_price=100, sl_price=98, risk_per_trade_pct=1.0, leverage=3),
            dict(equity=float("inf"), entry_price=100, sl_price=98, risk_per_trade_pct=1.0, leverage=3),
            dict(equity=1000, entry_price=0, sl_price=98, risk_per_trade_pct=1.0, leverage=3),
            dict(equity=1000, entry_price=100, sl_price=0, risk_per_trade_pct=1.0, leverage=3),
            dict(equity=1000, entry_price=100, sl_price=100, risk_per_trade_pct=1.0, leverage=3),  # stop_distance == 0
            dict(equity=1000, entry_price=100, sl_price=98, risk_per_trade_pct=0, leverage=3),
            dict(equity=1000, entry_price=100, sl_price=98, risk_per_trade_pct=True, leverage=3),
            dict(equity=1000, entry_price=100, sl_price=98, risk_per_trade_pct=1.0, leverage=0),
            dict(equity=1000, entry_price=100, sl_price=98, risk_per_trade_pct=1.0, leverage=3, max_position_pct=float("nan")),
        ]
        for kwargs in invalid_kwargs_list:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    compute_risk_based_notional(**kwargs)

    def test_backtest_and_runner_sizing_consistency_and_legacy_compat(self):
        candles = _make_candles(n=60, price=100.0)
        fired = {"done": False}

        def _one_shot_long(sym, ind, positions):
            if not fired["done"] and not positions:
                fired["done"] = True
                return {"action": "long", "confidence": 90, "tp_price": 106.0, "sl_price": 98.0}
            return {"action": "hold", "confidence": 0, "tp_price": None, "sl_price": None}

        # 1) Backtest with risk_per_trade_pct=0.0 (legacy default) uses position_usdt=120
        res_legacy = simulate_candles(
            candles,
            symbol="BTC-USDT-SWAP",
            timeframe="15m",
            position_usdt=120.0,
            risk_per_trade_pct=0.0,
            leverage=3,
            initial_equity=1000.0,
            fee_rate=0.0,
            slippage_bps=0.0,
            signal_fn=_one_shot_long,
        )
        self.assertEqual(len(res_legacy["trades"]), 1)
        self.assertAlmostEqual(res_legacy["trades"][0]["entry_notional"], 120.0, places=4)

        # 2) Backtest with risk_per_trade_pct=1.0, equity=1000, entry=100, sl=98 (2% SL), max_pos=100 => 500 USDT
        fired["done"] = False
        res_risk = simulate_candles(
            candles,
            symbol="BTC-USDT-SWAP",
            timeframe="15m",
            position_usdt=120.0,
            risk_per_trade_pct=1.0,
            max_position_pct=100.0,
            leverage=3,
            initial_equity=1000.0,
            fee_rate=0.0,
            slippage_bps=0.0,
            signal_fn=_one_shot_long,
        )
        self.assertEqual(len(res_risk["trades"]), 1)
        bt_notional = res_risk["trades"][0]["entry_notional"]
        self.assertAlmostEqual(bt_notional, 500.0, places=4)

        # 3) Live runner.execute_open_with_adapter with identical inputs produces exact same 500 USDT notional
        init_db()
        db = SessionLocal()
        try:
            strat = Strategy(
                name="Runner Risk Sizing",
                enabled=True,
                exchange="okx",
                execution_environment="demo",
                live_enabled=False,
                prompt_template="test",
                symbols_json='["BTC-USDT-SWAP"]',
                interval_minutes=15,
                timeframe="15m",
                position_usdt=120.0,
                max_position_pct=100.0,
                risk_per_trade_pct=1.0,
                leverage=3,
            )
            db.add(strat)
            db.commit()
            db.refresh(strat)

            ctx = ExecutionContext(
                execution_id="exec-risk-sizing-1",
                strategy_id=strat.id,
                exchange="okx",
                environment="demo",
                account_id="demo-acc-1",
                config_version="v1",
                started_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
            )
            specs = MarketSpecs(
                exchange="okx",
                symbol="BTC-USDT-SWAP",
                ccxt_symbol="BTC/USDT:USDT",
                base_currency="BTC",
                quote_currency="USDT",
                settle_currency="USDT",
                contract_type="linear",
                contract_size=Decimal("1"),
                tick_size=Decimal("0.01"),
                step_size=Decimal("0.01"),
                min_amount=Decimal("0.01"),
            )
            adapter = MagicMock()
            adapter.get_market_specs.return_value = specs
            adapter.fetch_open_orders.return_value = []

            captured = {}

            def _fake_execute_open_order(db_arg, **kwargs):
                captured["quantity"] = kwargs["quantity"]
                captured["planned_price"] = kwargs["planned_price"]
                return SimpleNamespace(
                    order_state=OrderState.FILLED,
                    protection_state=ProtectionState.ACTIVE,
                    order_id="ord-1",
                    filled_quantity=kwargs["quantity"],
                    fee_usdt=Decimal("0"),
                    average_price=kwargs["planned_price"],
                    emergency_blocked=False,
                    error_message="",
                    already_submitted=False,
                )

            log = StrategyLog(strategy_id=strat.id, symbol="BTC-USDT-SWAP")
            with patch("app.execution.runner.order_service.cleanup_orphan_protection", return_value=[]), \
                 patch("app.execution.runner.order_service.execute_open_order", side_effect=_fake_execute_open_order), \
                 patch("app.execution.runner.account_risk_coordinator.reserve", return_value=SimpleNamespace(reservation_id="res-1")), \
                 patch("app.execution.runner.account_risk_coordinator.reserved_contracts", return_value=Decimal("0")):
                execute_open_with_adapter(
                    db,
                    context=ctx,
                    adapter=adapter,
                    strategy=strat,
                    symbol="BTC-USDT-SWAP",
                    side="long",
                    current_price=100.0,
                    equity=1000.0,
                    live_positions=[],
                    log=log,
                    ai_tp_price=106.0,
                    ai_sl_price=98.0,
                    confidence=90,
                    signal_candle_ts=1_700_000_000_000,
                )

            runner_notional = float(captured["quantity"] * captured["planned_price"])
            self.assertAlmostEqual(runner_notional, bt_notional, places=4)
            self.assertAlmostEqual(runner_notional, 500.0, places=4)

            # 4) Fail Closed in runner when risk_per_trade_pct is malformed (NaN)
            strat_bad = SimpleNamespace(
                id=strat.id,
                name="Bad Risk",
                exchange="okx",
                execution_environment="demo",
                live_enabled=False,
                position_usdt=120.0,
                max_position_pct=100.0,
                risk_per_trade_pct=float("nan"),
                leverage=3,
                min_confidence=0,
                cooldown_minutes=0,
                max_open_positions=0,
                max_daily_loss_pct=0.0,
                daily_loss_protection_enabled=False,
                min_rr_ratio=0.0,
            )
            log_bad = StrategyLog(strategy_id=strat.id, symbol="BTC-USDT-SWAP")
            res_bad = execute_open_with_adapter(
                db,
                context=ctx,
                adapter=adapter,
                strategy=strat_bad,
                symbol="BTC-USDT-SWAP",
                side="long",
                current_price=100.0,
                equity=1000.0,
                live_positions=[],
                log=log_bad,
                ai_tp_price=106.0,
                ai_sl_price=98.0,
                confidence=90,
                signal_candle_ts=1_700_000_000_001,
            )
            self.assertEqual(res_bad.status, ExecutionStatus.RISK_REJECTED)
            self.assertEqual(log_bad.risk_result, "REJECTED")

            db.delete(strat)
            db.commit()
        finally:
            db.close()

    def test_backtest_rejects_invalid_risk_per_trade_pct(self):
        candles = _make_candles(n=60, price=100.0)
        for bad in [-0.1, 5.1, float("nan"), float("inf"), True]:
            with self.subTest(bad=bad):
                with self.assertRaises(BacktestError):
                    simulate_candles(candles, risk_per_trade_pct=bad)


if __name__ == "__main__":
    unittest.main()
