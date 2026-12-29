"""Tests for Loop 5: Rules engine anti-trend, bandwidth friction filter, and configurable SL multiplier.

Covers:
1. min_bb_width_pct blocks narrow-band entries but NEVER blocks closing existing positions.
2. trend_filter + trend_ema_period blocks counter-trend entries in strong trends, allows
   ranging/transitional states, and NEVER blocks closing existing positions.
3. sl_band_multiplier exact SL calculation (0.15 vs 0.20 vs 0.30 vs 2.0).
4. Strict parameter validation (rejects bool, NaN, Inf, out-of-range, wrong types).
5. Default configuration 100% backward compatibility (live rules engine & offline backtest).
6. Backtest warmup window extension (max(warmup_bars, trend_ema_period + 5)), no lookahead,
   and live-engine / backtest consistency.
"""

from __future__ import annotations

import math
import os
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pandas as pd
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.adapters.base import ExchangeAdapter, MarketSpecs
from app.backtest import BacktestError, run_symbol_backtest, simulate_candles
from app.config import encrypt_value
from app.engine import _resolve_trend_direction, _rules_engine, run_strategy
from app.execution.result import ExecutionStatus
from app.indicators import calc_indicators
from app.models import Base, Strategy, StrategyLog, SystemConfig
from app.risk.account_limits import account_risk_coordinator
from app.strategy_docs import (
    DEFAULT_MIN_BB_WIDTH_PCT,
    DEFAULT_RULE_THRESHOLDS,
    DEFAULT_SL_BAND_MULTIPLIER,
    DEFAULT_TREND_EMA_PERIOD,
    DEFAULT_TREND_FILTER,
    DEFAULT_TREND_SLOPE_BARS,
    DEFAULT_TREND_SLOPE_THRESHOLD_PCT,
    DocError,
    StrategyDoc,
    load_doc,
    normalize_rule_thresholds,
    parse_doc_text,
    save_doc,
)


def _make_candles(closes: list[float], *, start_ts: int = 1700000000000, step_ms: int = 900_000) -> list[list[float]]:
    out: list[list[float]] = []
    for i, c in enumerate(closes):
        o = closes[i - 1] if i > 0 else c
        h = max(o, c) * 1.005
        l = min(o, c) * 0.995
        out.append([start_ts + i * step_ms, round(o, 6), round(h, 6), round(l, 6), round(c, 6), 1000.0])
    return out


def _oscillating_candles(n: int = 160) -> list[list[float]]:
    ts = 1700000000000
    candles = []
    for i in range(n):
        wave = math.sin(i * 0.45) * 12.0 + math.sin(i * 0.12) * 5.0
        c = 100.0 + wave
        o = 100.0 + (math.sin((i - 1) * 0.45) * 12.0 + math.sin((i - 1) * 0.12) * 5.0)
        h = max(o, c) + 1.5
        l = min(o, c) - 1.5
        candles.append([ts + i * 900_000, round(o, 4), round(h, 4), round(l, 4), round(c, 4), 1000.0])
    return candles


def _downtrend_with_dips_candles(n: int = 160) -> list[list[float]]:
    """Steady downtrend with periodic sharp selloffs that trigger BB oversold + RSI <= 40."""
    closes = []
    price = 200.0
    for i in range(n):
        price -= 0.45
        dip = -6.0 if (i >= 65 and i % 18 == 0) else 0.0
        closes.append(max(20.0, price + dip))
    return _make_candles(closes)


def _uptrend_with_spikes_candles(n: int = 160) -> list[list[float]]:
    """Steady uptrend with periodic sharp spikes that trigger BB overbought + RSI >= 60."""
    closes = []
    price = 100.0
    for i in range(n):
        price += 0.45
        spike = 6.0 if (i >= 65 and i % 18 == 0) else 0.0
        closes.append(price + spike)
    return _make_candles(closes)


class _RecordingAdapter(ExchangeAdapter):
    exchange_name = "okx"

    def __init__(self, ctx, creds, candles):
        super().__init__(ctx, creds)
        self.candles = candles
        self.fetch_limits: list[int] = []

    def fetch_balance(self):
        return {"total": {"USDT": 10000.0}, "free": {"USDT": 10000.0}}

    def fetch_positions(self, symbol=None):
        return []

    def fetch_open_orders(self, symbol=None):
        return []

    def fetch_order(self, order_id, symbol, *, client_order_id=""):
        return {"id": order_id, "status": "closed", "filled": 1.0, "amount": 1.0, "average": 100.0}

    def fetch_ticker(self, symbol):
        return {"last": self.candles[-1][4]}

    def fetch_ohlcv(self, symbol, timeframe="15m", limit=200, since=None):
        self.fetch_limits.append(int(limit))
        return self.candles[-int(limit):]

    def get_market_specs(self, symbol):
        return MarketSpecs(
            "okx", symbol, symbol, symbol.split("-")[0], "USDT", "USDT",
            "linear", Decimal("1"), Decimal("0.01"), Decimal("0.1"), Decimal("0.1"),
        )

    def set_leverage(self, symbol, leverage, side="long"):
        return None

    def place_order(self, symbol, side, amount, leverage, *, client_order_id="", reduce_only=False):
        return {"id": "ord-1", "status": "closed", "filled": float(amount), "amount": float(amount), "average": 100.0}

    def close_position(self, symbol, side, amount, *, client_order_id=""):
        return {"id": "cls-1", "status": "closed", "filled": float(amount), "amount": float(amount), "average": 100.0}

    def place_tp_sl(self, symbol, side, size, tp_price, sl_price):
        return {"tp_order_id": "tp-1", "sl_order_id": "sl-1", "errors": []}

    def cancel_position_tpsl(self, symbol, side):
        return 0

    def cancel_open_orders(self, symbol=None, *, entry_only=False):
        return 0


class TestRulesConfigValidation(unittest.TestCase):
    def _doc_md(self, rules_yaml: str = "") -> str:
        return (
            "---\n"
            "apiVersion: 1\n"
            "slug: loop5-test\n"
            "name: Loop 5 测试\n"
            "exchange: okx\n"
            "symbols:\n"
            "  - BTC-USDT-SWAP\n"
            "schedule:\n"
            "  interval_minutes: 15\n"
            "  timeframe: 15m\n"
            "engine:\n"
            "  mode: rules\n"
            f"{rules_yaml}"
            "---\n"
        )

    def test_defaults_constants_and_legacy_roundtrip(self):
        self.assertEqual(DEFAULT_MIN_BB_WIDTH_PCT, 0.0)
        self.assertIs(DEFAULT_TREND_FILTER, False)
        self.assertEqual(DEFAULT_TREND_EMA_PERIOD, 50)
        self.assertEqual(DEFAULT_TREND_SLOPE_BARS, 5)
        self.assertEqual(DEFAULT_TREND_SLOPE_THRESHOLD_PCT, 0.5)
        self.assertEqual(DEFAULT_SL_BAND_MULTIPLIER, 0.30)

        # Legacy doc without new fields stays 100% identical to DEFAULT_RULE_THRESHOLDS
        doc = parse_doc_text(self._doc_md(), fallback_slug="loop5-test")
        self.assertEqual(doc.rules, DEFAULT_RULE_THRESHOLDS)

    def test_valid_new_fields_parse_and_roundtrip(self):
        md = self._doc_md(
            "rules:\n"
            "  min_bb_width_pct: 1.25\n"
            "  trend_filter: true\n"
            "  trend_ema_period: 80\n"
            "  trend_slope_bars: 12\n"
            "  trend_slope_threshold_pct: 0.75\n"
            "  sl_band_multiplier: 0.15\n"
        )
        doc = parse_doc_text(md, fallback_slug="loop5-test")
        self.assertEqual(doc.rules["min_bb_width_pct"], 1.25)
        self.assertIs(doc.rules["trend_filter"], True)
        self.assertEqual(doc.rules["trend_ema_period"], 80)
        self.assertEqual(doc.rules["trend_slope_bars"], 12)
        self.assertEqual(doc.rules["trend_slope_threshold_pct"], 0.75)
        self.assertEqual(doc.rules["sl_band_multiplier"], 0.15)
        # Core thresholds still filled with defaults
        self.assertEqual(doc.rules["bb_high"], 80.0)
        self.assertEqual(doc.rules["bb_low"], 20.0)

        with tempfile.TemporaryDirectory() as tmp:
            docs_dir = Path(tmp)
            save_doc(doc, docs_dir=docs_dir)
            reloaded = load_doc("loop5-test", docs_dir=docs_dir)
            self.assertEqual(reloaded.rules, doc.rules)

    def test_valid_boundary_values_accepted(self):
        # Lower & upper valid bounds
        low_cfg = normalize_rule_thresholds({
            "min_bb_width_pct": 0.0,
            "trend_filter": False,
            "trend_ema_period": 10,
            "trend_slope_bars": 2,
            "trend_slope_threshold_pct": 0.0,
            "sl_band_multiplier": 0.001,
        })
        self.assertEqual(low_cfg["min_bb_width_pct"], 0.0)
        self.assertIs(low_cfg["trend_filter"], False)
        self.assertEqual(low_cfg["trend_ema_period"], 10)
        self.assertEqual(low_cfg["trend_slope_bars"], 2)
        self.assertEqual(low_cfg["trend_slope_threshold_pct"], 0.0)
        self.assertEqual(low_cfg["sl_band_multiplier"], 0.001)

        high_cfg = normalize_rule_thresholds({
            "min_bb_width_pct": 100.0,
            "trend_filter": True,
            "trend_ema_period": 400,
            "trend_slope_bars": 50,
            "trend_slope_threshold_pct": 20.0,
            "sl_band_multiplier": 2.0,
        })
        self.assertEqual(high_cfg["min_bb_width_pct"], 100.0)
        self.assertIs(high_cfg["trend_filter"], True)
        self.assertEqual(high_cfg["trend_ema_period"], 400)
        self.assertEqual(high_cfg["trend_slope_bars"], 50)
        self.assertEqual(high_cfg["trend_slope_threshold_pct"], 20.0)
        self.assertEqual(high_cfg["sl_band_multiplier"], 2.0)

    def test_invalid_new_fields_strictly_rejected(self):
        invalid_cases = [
            # min_bb_width_pct
            {"min_bb_width_pct": True},
            {"min_bb_width_pct": False},
            {"min_bb_width_pct": float("nan")},
            {"min_bb_width_pct": float("inf")},
            {"min_bb_width_pct": float("-inf")},
            {"min_bb_width_pct": -0.01},
            {"min_bb_width_pct": 100.01},
            {"min_bb_width_pct": "wide"},
            # trend_filter
            {"trend_filter": 1},
            {"trend_filter": 0},
            {"trend_filter": "true"},
            {"trend_filter": "false"},
            {"trend_filter": 1.0},
            {"trend_filter": []},
            # trend_ema_period
            {"trend_ema_period": True},
            {"trend_ema_period": False},
            {"trend_ema_period": 9},
            {"trend_ema_period": 401},
            {"trend_ema_period": 50.0},
            {"trend_ema_period": 50.5},
            {"trend_ema_period": float("nan")},
            {"trend_ema_period": float("inf")},
            {"trend_ema_period": "50"},
            # trend_slope_bars
            {"trend_slope_bars": True},
            {"trend_slope_bars": False},
            {"trend_slope_bars": 1},
            {"trend_slope_bars": 0},
            {"trend_slope_bars": -5},
            {"trend_slope_bars": 51},
            {"trend_slope_bars": 5.0},
            {"trend_slope_bars": 5.5},
            {"trend_slope_bars": float("nan")},
            {"trend_slope_bars": float("inf")},
            {"trend_slope_bars": "5"},
            # trend_slope_threshold_pct
            {"trend_slope_threshold_pct": True},
            {"trend_slope_threshold_pct": False},
            {"trend_slope_threshold_pct": -0.01},
            {"trend_slope_threshold_pct": 20.01},
            {"trend_slope_threshold_pct": float("nan")},
            {"trend_slope_threshold_pct": float("inf")},
            {"trend_slope_threshold_pct": float("-inf")},
            {"trend_slope_threshold_pct": "0.5"},
            # sl_band_multiplier
            {"sl_band_multiplier": True},
            {"sl_band_multiplier": False},
            {"sl_band_multiplier": 0},
            {"sl_band_multiplier": 0.0},
            {"sl_band_multiplier": -0.15},
            {"sl_band_multiplier": 2.01},
            {"sl_band_multiplier": float("nan")},
            {"sl_band_multiplier": float("inf")},
            {"sl_band_multiplier": float("-inf")},
            {"sl_band_multiplier": "0.15"},
        ]
        for bad in invalid_cases:
            with self.subTest(bad=bad):
                with self.assertRaises(DocError):
                    normalize_rule_thresholds(bad)
                with self.assertRaises(DocError):
                    _rules_engine("BTC-USDT-SWAP", {}, [], rules=bad)

        # Also rejected through simulate_candles as BacktestError
        candles = _oscillating_candles(80)
        for bad in (
            {"min_bb_width_pct": -1},
            {"trend_filter": "yes"},
            {"trend_ema_period": 5},
            {"trend_slope_bars": 1},
            {"trend_slope_bars": True},
            {"trend_slope_threshold_pct": -0.1},
            {"trend_slope_threshold_pct": float("nan")},
            {"trend_slope_threshold_pct": float("inf")},
            {"sl_band_multiplier": 0.0},
        ):
            with self.subTest(backtest_bad=bad):
                with self.assertRaises(BacktestError):
                    simulate_candles(candles, rules=bad)


class TestMinBBWidthFilter(unittest.TestCase):
    def _ind(self, *, bb_pos: float, rsi: float, bb_width_pct: float | None = None,
             bb_upper: float = 100.5, bb_middle: float = 100.0, bb_lower: float = 99.5) -> dict:
        ind = {
            "current_price": 100.0,
            "bb_upper": bb_upper,
            "bb_middle": bb_middle,
            "bb_lower": bb_lower,
            "bb_position": bb_pos,
            "rsi": rsi,
        }
        if bb_width_pct is not None:
            ind["bb_width_pct"] = bb_width_pct
        return ind

    def test_blocks_long_and_short_entries_when_band_too_narrow(self):
        rules = {"min_bb_width_pct": 1.5}
        # bb_width_pct = 1.0 < 1.5 -> both long & short entries forced to hold
        res_long = _rules_engine("BTC-USDT-SWAP", self._ind(bb_pos=10.0, rsi=30.0, bb_width_pct=1.0), [], rules=rules)
        res_short = _rules_engine("BTC-USDT-SWAP", self._ind(bb_pos=90.0, rsi=70.0, bb_width_pct=1.0), [], rules=rules)
        self.assertEqual(res_long["action"], "hold")
        self.assertEqual(res_short["action"], "hold")
        self.assertIn("低于最小开仓阈值", res_long["reasoning"])
        self.assertIn("低于最小开仓阈值", res_short["reasoning"])

        # Fallback derivation when bb_width_pct not in indicators: (100.5 - 99.5) / 100 * 100 = 1.0% < 1.5%
        res_derived = _rules_engine("BTC-USDT-SWAP", self._ind(bb_pos=10.0, rsi=30.0, bb_width_pct=None), [], rules=rules)
        self.assertEqual(res_derived["action"], "hold")

        # Wide enough (1.5% >= 1.5%) -> entries allowed
        res_long_ok = _rules_engine("BTC-USDT-SWAP", self._ind(bb_pos=10.0, rsi=30.0, bb_width_pct=1.5), [], rules=rules)
        res_short_ok = _rules_engine("BTC-USDT-SWAP", self._ind(bb_pos=90.0, rsi=70.0, bb_width_pct=2.0), [], rules=rules)
        self.assertEqual(res_long_ok["action"], "long")
        self.assertEqual(res_short_ok["action"], "short")

    def test_never_blocks_closing_existing_long_or_short_positions(self):
        # Extreme min_bb_width_pct=50.0 vs tiny bb_width_pct=0.01 must NEVER block close signals!
        rules = {"min_bb_width_pct": 50.0}
        long_pos = [{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 2.0}]
        short_pos = [{"symbol": "BTC-USDT-SWAP", "side": "short", "contracts": 2.0}]

        res_close_long = _rules_engine(
            "BTC-USDT-SWAP",
            self._ind(bb_pos=70.0, rsi=55.0, bb_width_pct=0.01),
            long_pos,
            rules=rules,
        )
        res_close_short = _rules_engine(
            "BTC-USDT-SWAP",
            self._ind(bb_pos=30.0, rsi=45.0, bb_width_pct=0.01),
            short_pos,
            rules=rules,
        )
        self.assertEqual(res_close_long["action"], "close_long")
        self.assertEqual(res_close_short["action"], "close_short")


class TestTrendFilterAndIndicators(unittest.TestCase):
    def _ind(self, *, price: float, bb_pos: float, rsi: float, trend_ema: float, trend_ema_prev: float) -> dict:
        return {
            "current_price": price,
            "bb_upper": 110.0,
            "bb_middle": 100.0,
            "bb_lower": 90.0,
            "bb_position": bb_pos,
            "bb_width_pct": 20.0,
            "rsi": rsi,
            "trend_ema": trend_ema,
            "trend_ema_prev": trend_ema_prev,
        }

    def test_calc_indicators_trend_ema_accuracy_and_direction(self):
        # Strong uptrend -> trend_direction == "up"
        up_closes = [100.0 + i * 1.2 for i in range(60)]
        up_ind = calc_indicators(_make_candles(up_closes), trend_ema_period=20)
        expected_ema = pd.Series(up_closes, dtype=float).ewm(span=20, adjust=False).mean()
        self.assertEqual(up_ind["trend_ema_period"], 20)
        self.assertEqual(up_ind["trend_ema"], round(float(expected_ema.iloc[-1]), 8))
        self.assertEqual(up_ind["trend_ema_prev"], round(float(expected_ema.iloc[-2]), 8))
        self.assertTrue(up_ind["trend_ema_ready"])
        self.assertGreater(up_ind["trend_ema_slope"], 0.0)
        self.assertEqual(up_ind["trend_direction"], "up")

        # Strong downtrend -> trend_direction == "down"
        down_closes = [200.0 - i * 1.2 for i in range(60)]
        down_ind = calc_indicators(_make_candles(down_closes), trend_ema_period=20)
        self.assertLess(down_ind["trend_ema_slope"], 0.0)
        self.assertEqual(down_ind["trend_direction"], "down")

        # Flat series -> trend_direction == "neutral"
        flat_ind = calc_indicators(_make_candles([100.0] * 60), trend_ema_period=50)
        self.assertEqual(flat_ind["trend_ema_slope"], 0.0)
        self.assertEqual(flat_ind["trend_direction"], "neutral")

        # Short series < trend_ema_period marks trend_ema_ready=False and stays finite
        short_ind = calc_indicators(_make_candles([100.0 + i for i in range(15)]), trend_ema_period=50)
        self.assertFalse(short_ind["trend_ema_ready"])
        self.assertTrue(math.isfinite(short_ind["trend_ema"]))

    def test_strong_downtrend_blocks_long_allows_short(self):
        rules = {"trend_filter": True, "trend_ema_period": 50}
        # price=92 < ema=100 and ema falling (100 < 101)
        ind_long = self._ind(price=92.0, bb_pos=10.0, rsi=30.0, trend_ema=100.0, trend_ema_prev=101.0)
        ind_short = self._ind(price=92.0, bb_pos=90.0, rsi=70.0, trend_ema=100.0, trend_ema_prev=101.0)

        # Disabled -> long allowed
        self.assertEqual(_rules_engine("BTC-USDT-SWAP", ind_long, [], rules={"trend_filter": False})["action"], "long")
        # Enabled -> counter-trend long blocked, trend-following short allowed
        res_long = _rules_engine("BTC-USDT-SWAP", ind_long, [], rules=rules)
        res_short = _rules_engine("BTC-USDT-SWAP", ind_short, [], rules=rules)
        self.assertEqual(res_long["action"], "hold")
        self.assertIn("趋势过滤拦截逆势做多", res_long["reasoning"])
        self.assertEqual(res_short["action"], "short")

    def test_strong_uptrend_blocks_short_allows_long(self):
        rules = {"trend_filter": True, "trend_ema_period": 50}
        # price=108 > ema=100 and ema rising (100 > 99)
        ind_short = self._ind(price=108.0, bb_pos=90.0, rsi=70.0, trend_ema=100.0, trend_ema_prev=99.0)
        ind_long = self._ind(price=108.0, bb_pos=10.0, rsi=30.0, trend_ema=100.0, trend_ema_prev=99.0)

        self.assertEqual(_rules_engine("BTC-USDT-SWAP", ind_short, [], rules={"trend_filter": False})["action"], "short")
        res_short = _rules_engine("BTC-USDT-SWAP", ind_short, [], rules=rules)
        res_long = _rules_engine("BTC-USDT-SWAP", ind_long, [], rules=rules)
        self.assertEqual(res_short["action"], "hold")
        self.assertIn("趋势过滤拦截逆势做空", res_short["reasoning"])
        self.assertEqual(res_long["action"], "long")

    def test_transitional_and_ranging_states_allow_both_directions(self):
        rules = {"trend_filter": True}
        # Transitional 1: price < ema, but ema still rising -> neutral -> both allowed
        t1_long = self._ind(price=95.0, bb_pos=10.0, rsi=30.0, trend_ema=100.0, trend_ema_prev=99.0)
        t1_short = self._ind(price=95.0, bb_pos=90.0, rsi=70.0, trend_ema=100.0, trend_ema_prev=99.0)
        self.assertEqual(_rules_engine("BTC-USDT-SWAP", t1_long, [], rules=rules)["action"], "long")
        self.assertEqual(_rules_engine("BTC-USDT-SWAP", t1_short, [], rules=rules)["action"], "short")

        # Transitional 2: price > ema, but ema still falling -> neutral -> both allowed
        t2_long = self._ind(price=105.0, bb_pos=10.0, rsi=30.0, trend_ema=100.0, trend_ema_prev=101.0)
        t2_short = self._ind(price=105.0, bb_pos=90.0, rsi=70.0, trend_ema=100.0, trend_ema_prev=101.0)
        self.assertEqual(_rules_engine("BTC-USDT-SWAP", t2_long, [], rules=rules)["action"], "long")
        self.assertEqual(_rules_engine("BTC-USDT-SWAP", t2_short, [], rules=rules)["action"], "short")

        # Flat EMA (slope == 0) -> neutral -> both allowed
        flat_long = self._ind(price=95.0, bb_pos=10.0, rsi=30.0, trend_ema=100.0, trend_ema_prev=100.0)
        flat_short = self._ind(price=105.0, bb_pos=90.0, rsi=70.0, trend_ema=100.0, trend_ema_prev=100.0)
        self.assertEqual(_rules_engine("BTC-USDT-SWAP", flat_long, [], rules=rules)["action"], "long")
        self.assertEqual(_rules_engine("BTC-USDT-SWAP", flat_short, [], rules=rules)["action"], "short")

    def test_trend_filter_never_blocks_closing_existing_positions(self):
        rules = {"trend_filter": True}
        long_pos = [{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 1.0}]
        short_pos = [{"symbol": "BTC-USDT-SWAP", "side": "short", "contracts": 1.0}]

        # Strong uptrend & strong downtrend must NEVER block close_long or close_short
        up_close_long = self._ind(price=108.0, bb_pos=75.0, rsi=65.0, trend_ema=100.0, trend_ema_prev=98.0)
        down_close_long = self._ind(price=92.0, bb_pos=75.0, rsi=45.0, trend_ema=100.0, trend_ema_prev=102.0)
        up_close_short = self._ind(price=108.0, bb_pos=25.0, rsi=55.0, trend_ema=100.0, trend_ema_prev=98.0)
        down_close_short = self._ind(price=92.0, bb_pos=25.0, rsi=30.0, trend_ema=100.0, trend_ema_prev=102.0)

        self.assertEqual(_rules_engine("BTC-USDT-SWAP", up_close_long, long_pos, rules=rules)["action"], "close_long")
        self.assertEqual(_rules_engine("BTC-USDT-SWAP", down_close_long, long_pos, rules=rules)["action"], "close_long")
        self.assertEqual(_rules_engine("BTC-USDT-SWAP", up_close_short, short_pos, rules=rules)["action"], "close_short")
        self.assertEqual(_rules_engine("BTC-USDT-SWAP", down_close_short, short_pos, rules=rules)["action"], "close_short")


class TestSLBandMultiplier(unittest.TestCase):
    def test_sl_band_multiplier_exact_prices_015_vs_030(self):
        # bb_upper=110, bb_middle=100, bb_lower=90 => band_width = 20.0
        long_ind = {
            "current_price": 91.0,
            "bb_upper": 110.0,
            "bb_middle": 100.0,
            "bb_lower": 90.0,
            "bb_position": 5.0,
            "rsi": 30.0,
        }
        short_ind = {
            "current_price": 109.0,
            "bb_upper": 110.0,
            "bb_middle": 100.0,
            "bb_lower": 90.0,
            "bb_position": 95.0,
            "rsi": 70.0,
        }

        # Default (0.30): Long SL = 90 - 20 * 0.30 = 84.0; Short SL = 110 + 20 * 0.30 = 116.0
        res_long_def = _rules_engine("BTC-USDT-SWAP", long_ind, [])
        res_short_def = _rules_engine("BTC-USDT-SWAP", short_ind, [])
        self.assertAlmostEqual(res_long_def["tp_price"], 100.0, places=8)
        self.assertAlmostEqual(res_long_def["sl_price"], 84.0, places=8)
        self.assertAlmostEqual(res_short_def["tp_price"], 100.0, places=8)
        self.assertAlmostEqual(res_short_def["sl_price"], 116.0, places=8)

        # Explicit 0.30 matches default
        res_long_030 = _rules_engine("BTC-USDT-SWAP", long_ind, [], rules={"sl_band_multiplier": 0.30})
        res_short_030 = _rules_engine("BTC-USDT-SWAP", short_ind, [], rules={"sl_band_multiplier": 0.30})
        self.assertAlmostEqual(res_long_030["sl_price"], 84.0, places=8)
        self.assertAlmostEqual(res_short_030["sl_price"], 116.0, places=8)

        # Tighter 0.15: Long SL = 90 - 20 * 0.15 = 87.0; Short SL = 110 + 20 * 0.15 = 113.0
        res_long_015 = _rules_engine("BTC-USDT-SWAP", long_ind, [], rules={"sl_band_multiplier": 0.15})
        res_short_015 = _rules_engine("BTC-USDT-SWAP", short_ind, [], rules={"sl_band_multiplier": 0.15})
        self.assertAlmostEqual(res_long_015["tp_price"], 100.0, places=8)
        self.assertAlmostEqual(res_long_015["sl_price"], 87.0, places=8)
        self.assertAlmostEqual(res_short_015["tp_price"], 100.0, places=8)
        self.assertAlmostEqual(res_short_015["sl_price"], 113.0, places=8)

        # 0.20: Long SL = 90 - 4 = 86.0; Short SL = 110 + 4 = 114.0
        res_long_020 = _rules_engine("BTC-USDT-SWAP", long_ind, [], rules={"sl_band_multiplier": 0.20})
        res_short_020 = _rules_engine("BTC-USDT-SWAP", short_ind, [], rules={"sl_band_multiplier": 0.20})
        self.assertAlmostEqual(res_long_020["sl_price"], 86.0, places=8)
        self.assertAlmostEqual(res_short_020["sl_price"], 114.0, places=8)


class TestBacktestAndLiveIntegration(unittest.TestCase):
    def test_default_config_100_percent_backward_compatible_in_backtest(self):
        candles = _oscillating_candles(140)
        res_none = simulate_candles(candles, symbol="BTC-USDT-SWAP")
        res_legacy = simulate_candles(candles, symbol="BTC-USDT-SWAP", rules=dict(DEFAULT_RULE_THRESHOLDS))
        res_explicit_defaults = simulate_candles(
            candles,
            symbol="BTC-USDT-SWAP",
            rules={
                **DEFAULT_RULE_THRESHOLDS,
                "min_bb_width_pct": 0.0,
                "trend_filter": False,
                "trend_ema_period": 50,
                "sl_band_multiplier": 0.30,
            },
        )
        self.assertEqual(res_none["trades"], res_legacy["trades"])
        self.assertEqual(res_none["trades"], res_explicit_defaults["trades"])
        self.assertEqual(res_none["final_equity"], res_explicit_defaults["final_equity"])
        self.assertEqual(res_none["execution_model"]["warmup_bars"], 25)
        self.assertEqual(res_explicit_defaults["execution_model"]["warmup_bars"], 25)

    def test_backtest_warmup_window_and_no_lookahead(self):
        # trend_filter=True, trend_ema_period=50 => effective_warmup_bars = max(25, 55) = 55 => needs >= 57 bars
        candles_56 = _oscillating_candles(56)
        with self.assertRaises(BacktestError):
            simulate_candles(candles_56, rules={"trend_filter": True, "trend_ema_period": 50})

        candles_57 = _oscillating_candles(57)
        res_57 = simulate_candles(candles_57, rules={"trend_filter": True, "trend_ema_period": 50})
        self.assertEqual(res_57["execution_model"]["warmup_bars"], 55)
        self.assertEqual(res_57["equity_curve"][0]["ts"], candles_57[55][0])

        # trend_filter=True, trend_ema_period=100 => effective_warmup_bars = 105 => needs >= 107 bars
        candles_106 = _oscillating_candles(106)
        with self.assertRaises(BacktestError):
            simulate_candles(candles_106, rules={"trend_filter": True, "trend_ema_period": 100})

        candles_112 = _oscillating_candles(112)
        res_112 = simulate_candles(candles_112, rules={"trend_filter": True, "trend_ema_period": 100})
        self.assertEqual(res_112["execution_model"]["warmup_bars"], 105)
        self.assertEqual(res_112["equity_curve"][0]["ts"], candles_112[105][0])

        # Verify no lookahead: mutating candles after bar 85 must NOT alter equity_curve up to bar 85
        base_candles = _oscillating_candles(120)
        mutated_candles = [list(c) for c in base_candles]
        for idx in range(86, 120):
            mutated_candles[idx][1] *= 2.5
            mutated_candles[idx][2] *= 2.5
            mutated_candles[idx][3] *= 2.5
            mutated_candles[idx][4] *= 2.5

        res_base = simulate_candles(base_candles, rules={"trend_filter": True, "trend_ema_period": 50})
        res_mut = simulate_candles(mutated_candles, rules={"trend_filter": True, "trend_ema_period": 50})
        # Bar 55..85 correspond to indices 0..30 in equity_curve
        self.assertEqual(res_base["equity_curve"][:31], res_mut["equity_curve"][:31])

    def test_backtest_trend_filter_blocks_counter_trend_entries(self):
        down_candles = _downtrend_with_dips_candles(160)
        res_no_filter = simulate_candles(
            down_candles,
            rules={"trend_filter": False, "trend_ema_period": 50},
            warmup_bars=55,
        )
        res_with_filter = simulate_candles(
            down_candles,
            rules={"trend_filter": True, "trend_ema_period": 50},
            warmup_bars=55,
        )
        longs_no_filter = [t for t in res_no_filter["trades"] if t["side"] == "long"]
        longs_with_filter = [t for t in res_with_filter["trades"] if t["side"] == "long"]
        self.assertGreater(len(longs_no_filter), 0, "Expected counter-trend longs without trend_filter")
        self.assertEqual(len(longs_with_filter), 0, "Strong downtrend should block counter-trend longs")

        up_candles = _uptrend_with_spikes_candles(160)
        res_up_no_filter = simulate_candles(
            up_candles,
            rules={"trend_filter": False, "trend_ema_period": 50},
            warmup_bars=55,
        )
        res_up_with_filter = simulate_candles(
            up_candles,
            rules={"trend_filter": True, "trend_ema_period": 50},
            warmup_bars=55,
        )
        shorts_no_filter = [t for t in res_up_no_filter["trades"] if t["side"] == "short"]
        shorts_with_filter = [t for t in res_up_with_filter["trades"] if t["side"] == "short"]
        self.assertGreater(len(shorts_no_filter), 0, "Expected counter-trend shorts without trend_filter")
        self.assertEqual(len(shorts_with_filter), 0, "Strong uptrend should block counter-trend shorts")

    def test_backtest_min_bb_width_filter_and_run_symbol_backtest_doc_inheritance(self):
        candles = _oscillating_candles(140)
        res_open = simulate_candles(candles, rules={"min_bb_width_pct": 0.0})
        res_strict_width = simulate_candles(candles, rules={"min_bb_width_pct": 95.0})
        self.assertGreater(res_open["total_trades"], 0)
        self.assertEqual(res_strict_width["total_trades"], 0)

        # run_symbol_backtest inherits new rules fields from doc_slug
        with tempfile.TemporaryDirectory() as tmp:
            docs_dir = Path(tmp)
            save_doc(
                StrategyDoc(
                    slug="bt-filtered",
                    name="过滤回测",
                    mode="rules",
                    symbols=["BTC-USDT-SWAP"],
                    rules={
                        **DEFAULT_RULE_THRESHOLDS,
                        "min_bb_width_pct": 95.0,
                        "trend_filter": True,
                        "trend_ema_period": 60,
                        "sl_band_multiplier": 0.15,
                    },
                ),
                docs_dir=docs_dir,
            )
            with patch("app.venues.fetch_public_ohlcv_venue", return_value=candles), \
                 patch("app.strategy_docs.load_doc", side_effect=lambda slug: load_doc(slug, docs_dir=docs_dir)):
                bt_res = run_symbol_backtest(
                    exchange="okx",
                    symbol="BTC-USDT-SWAP",
                    timeframe="15m",
                    doc_slug="bt-filtered",
                )
            self.assertEqual(bt_res["total_trades"], 0)
            self.assertEqual(bt_res["execution_model"]["warmup_bars"], 65)

    def test_live_engine_fetches_sufficient_history_for_large_trend_ema_period(self):
        candles = _downtrend_with_dips_candles(280)
        with tempfile.TemporaryDirectory() as tmp:
            docs_dir = Path(tmp) / "docs"
            db_path = Path(tmp) / "live_ema.db"
            save_doc(
                StrategyDoc(
                    slug="ema200-rules",
                    name="EMA200 趋势过滤",
                    mode="rules",
                    symbols=["BTC-USDT-SWAP"],
                    rules={
                        **DEFAULT_RULE_THRESHOLDS,
                        "trend_filter": True,
                        "trend_ema_period": 200,
                        "sl_band_multiplier": 0.15,
                    },
                ),
                docs_dir=docs_dir,
            )

            engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
            Base.metadata.create_all(bind=engine)
            Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
            account_risk_coordinator.clear_all()
            adapter_holder: dict[str, _RecordingAdapter] = {}
            try:
                db = Session()
                db.add(SystemConfig(
                    id=1,
                    okx_simulated=True,
                    okx_sim_api_key_enc=encrypt_value("sim-k"),
                    okx_sim_secret_key_enc=encrypt_value("sim-s"),
                    okx_sim_passphrase_enc=encrypt_value("sim-p"),
                ))
                s = Strategy(
                    name="LiveEma200",
                    enabled=True,
                    exchange="okx",
                    execution_environment="demo",
                    prompt_template="rules-only",
                    timeframe="15m",
                    position_usdt=100.0,
                    leverage=3,
                    use_ai=False,
                    doc_slug="ema200-rules",
                )
                s.symbols = ["BTC-USDT-SWAP"]
                db.add(s)
                db.commit()
                sid = s.id
                db.close()

                def _make_adapter(ctx, creds, public_only=False):
                    ad = _RecordingAdapter(ctx, creds, candles)
                    adapter_holder["adapter"] = ad
                    return ad

                with patch("app.engine.SessionLocal", Session), \
                     patch("app.engine.get_adapter", side_effect=_make_adapter), \
                     patch("app.strategy_docs.load_doc", side_effect=lambda slug: load_doc(slug, docs_dir=docs_dir)):
                    res = run_strategy(sid)

                self.assertIsNotNone(res)
                self.assertEqual(res.status, ExecutionStatus.HOLD)
                self.assertEqual(adapter_holder["adapter"].fetch_limits, [250])

                db = Session()
                log = db.query(StrategyLog).filter(StrategyLog.strategy_id == sid).first()
                self.assertIsNotNone(log)
                # In strong downtrend, counter-trend long is blocked -> hold
                self.assertEqual(log.parsed_action, "hold")
                db.close()
            finally:
                account_risk_coordinator.clear_all()
                engine.dispose()


class TestTrendSlopeDeadzoneRegression(unittest.TestCase):
    """Loop 7 regression tests: multi-bar EMA slope deadzone eliminates P0 tautology starvation."""

    @staticmethod
    def _mixed_regime_candles() -> tuple[list[list[float]], dict[str, tuple[int, int]]]:
        """Build a continuous multi-regime series:
        - [0..199]  : ranging oscillation around 100.0 (slow EMA -> slope inside deadzone -> neutral)
        - [200..319]: strong uptrend with periodic sharp spikes (overbought counter-trend shorts)
        - [320..439]: strong downtrend with periodic sharp dips (oversold counter-trend longs)
        """
        closes: list[float] = []
        # Segment A: ranging oscillation (bars 0..199)
        for i in range(200):
            wave = math.sin(i * 0.55) * 4.5 + math.sin(i * 0.13) * 1.2
            closes.append(100.0 + wave)

        # Segment B: strong uptrend (bars 200..319) with periodic sharp spikes
        price = closes[-1]
        for j in range(120):
            price += 0.75
            spike = 5.5 if (j >= 20 and j % 15 == 0) else 0.0
            closes.append(price + spike)

        # Segment C: strong downtrend (bars 320..439) with periodic sharp dips
        price = closes[-1]
        for k in range(120):
            price -= 0.75
            dip = -5.5 if (k >= 20 and k % 15 == 0) else 0.0
            closes.append(max(25.0, price + dip))

        candles = _make_candles(closes)
        segments = {
            "ranging": (55, 199),
            "uptrend": (200, 319),
            "downtrend": (320, 439),
        }
        return candles, segments

    def test_calc_indicators_multi_bar_slope_formula_and_edge_cases(self):
        closes = [100.0 + i * 0.8 for i in range(80)]
        candles = _make_candles(closes)
        ind = calc_indicators(
            candles,
            trend_ema_period=20,
            trend_slope_bars=7,
            trend_slope_threshold_pct=0.5,
        )
        ema_series = pd.Series(closes, dtype=float).ewm(span=20, adjust=False).mean()
        expected_pct = round(
            (float(ema_series.iloc[-1]) - float(ema_series.iloc[-8])) / float(ema_series.iloc[-8]) * 100.0,
            6,
        )
        self.assertEqual(ind["trend_slope_bars"], 7)
        self.assertEqual(ind["ema_slope_pct"], expected_pct)
        self.assertEqual(ind["trend_ema_slope_pct"], expected_pct)
        self.assertEqual(ind["trend_direction"], "up")

        # Insufficient bars (len == trend_slope_bars) -> ema_slope_pct is None -> neutral
        short_candles = _make_candles([100.0 + i for i in range(8)])
        short_ind = calc_indicators(short_candles, trend_ema_period=20, trend_slope_bars=8)
        self.assertIsNone(short_ind["ema_slope_pct"])
        self.assertIsNone(short_ind["trend_ema_slope_pct"])
        self.assertEqual(short_ind["trend_direction"], "neutral")
        self.assertEqual(_resolve_trend_direction(short_ind, short_ind["current_price"]), "neutral")

        # Non-positive denominator (zero prices -> ema base == 0.0) -> ema_slope_pct is None -> neutral
        zero_candles = [[1700000000000 + i * 900_000, 0.0, 0.0, 0.0, 0.0, 100.0] for i in range(15)]
        zero_ind = calc_indicators(zero_candles, trend_ema_period=5, trend_slope_bars=5)
        self.assertIsNone(zero_ind["ema_slope_pct"])
        self.assertEqual(zero_ind["trend_direction"], "neutral")

    def test_resolve_trend_direction_deadzone_and_boundaries(self):
        # Within deadzone -> neutral (even though price > ema and slope > 0!)
        self.assertEqual(
            _resolve_trend_direction({"trend_ema": 100.0, "ema_slope_pct": 0.49}, 105.0, trend_slope_threshold_pct=0.5),
            "neutral",
        )
        self.assertEqual(
            _resolve_trend_direction({"trend_ema": 100.0, "ema_slope_pct": -0.49}, 95.0, trend_slope_threshold_pct=0.5),
            "neutral",
        )
        # Exact threshold boundary -> up / down
        self.assertEqual(
            _resolve_trend_direction({"trend_ema": 100.0, "ema_slope_pct": 0.5}, 105.0, trend_slope_threshold_pct=0.5),
            "up",
        )
        self.assertEqual(
            _resolve_trend_direction({"trend_ema": 100.0, "ema_slope_pct": -0.5}, 95.0, trend_slope_threshold_pct=0.5),
            "down",
        )
        # EMA crossover transition -> neutral
        self.assertEqual(
            _resolve_trend_direction({"trend_ema": 100.0, "ema_slope_pct": 1.5}, 98.0, trend_slope_threshold_pct=0.5),
            "neutral",
        )
        self.assertEqual(
            _resolve_trend_direction({"trend_ema": 100.0, "ema_slope_pct": -1.5}, 102.0, trend_slope_threshold_pct=0.5),
            "neutral",
        )
        # Explicit ema_slope_pct=None must NOT fall back to single-bar trend_ema_prev
        self.assertEqual(
            _resolve_trend_direction(
                {"trend_ema": 100.0, "trend_ema_prev": 90.0, "ema_slope_pct": None},
                105.0,
                trend_slope_threshold_pct=0.5,
            ),
            "neutral",
        )

    def test_mixed_regime_simulate_candles_no_starvation_and_precise_counter_trend_blocking(self):
        candles, segments = self._mixed_regime_candles()
        rules_on = {
            "trend_filter": True,
            "trend_ema_period": 50,
            "trend_slope_bars": 5,
            "trend_slope_threshold_pct": 0.5,
        }
        rules_off = {
            "trend_filter": False,
            "trend_ema_period": 50,
            "trend_slope_bars": 5,
            "trend_slope_threshold_pct": 0.5,
        }

        # Inspect trend_direction distribution across all post-warmup bars
        dir_by_open_ts: dict[int, str] = {}
        counts = {"up": 0, "down": 0, "neutral": 0}
        for i in range(55, len(candles) - 1):
            window = candles[max(0, i - 199): i + 1]
            ind = calc_indicators(
                window,
                trend_ema_period=50,
                trend_slope_bars=5,
                trend_slope_threshold_pct=0.5,
            )
            direction = _resolve_trend_direction(ind, ind["current_price"], trend_slope_threshold_pct=0.5)
            counts[direction] += 1
            # Signal decided on bar i executes on bar i + 1 open_ts
            dir_by_open_ts[int(candles[i + 1][0])] = direction

        total_eval = sum(counts.values())
        neutral_ratio = counts["neutral"] / total_eval
        self.assertGreater(neutral_ratio, 0.20, f"Expected substantial neutral ratio in mixed series, got {counts}")
        self.assertGreater(counts["up"], 20, f"Expected strong uptrend bars, got {counts}")
        self.assertGreater(counts["down"], 20, f"Expected strong downtrend bars, got {counts}")

        res_on = simulate_candles(candles, symbol="BTC-USDT-SWAP", rules=rules_on, warmup_bars=55)
        res_off = simulate_candles(candles, symbol="BTC-USDT-SWAP", rules=rules_off, warmup_bars=55)

        # Must NOT starve: total_trades > 0 when trend_filter=True
        self.assertGreater(res_on["total_trades"], 0, "trend_filter=True must not starve trades in ranging market")

        # Ranging segment trades occur even with trend_filter=True
        r_start_ts = int(candles[segments["ranging"][0]][0])
        r_end_ts = int(candles[segments["ranging"][1]][0])
        ranging_trades_on = [t for t in res_on["trades"] if r_start_ts <= t["open_ts"] <= r_end_ts]
        self.assertGreater(len(ranging_trades_on), 0, "Expected trades during ranging/neutral regime")

        # Strong uptrend: counter-trend shorts occur when filter is OFF, and ZERO occur on 'up' bars when ON
        up_shorts_off = [t for t in res_off["trades"] if t["side"] == "short" and dir_by_open_ts.get(t["open_ts"]) == "up"]
        up_shorts_on = [t for t in res_on["trades"] if t["side"] == "short" and dir_by_open_ts.get(t["open_ts"]) == "up"]
        self.assertGreater(len(up_shorts_off), 0, "Expected counter-trend shorts in uptrend when trend_filter=False")
        self.assertEqual(len(up_shorts_on), 0, "trend_filter=True must block counter-trend shorts during 'up' bars")

        # Strong downtrend: counter-trend longs occur when filter is OFF, and ZERO occur on 'down' bars when ON
        down_longs_off = [t for t in res_off["trades"] if t["side"] == "long" and dir_by_open_ts.get(t["open_ts"]) == "down"]
        down_longs_on = [t for t in res_on["trades"] if t["side"] == "long" and dir_by_open_ts.get(t["open_ts"]) == "down"]
        self.assertGreater(len(down_longs_off), 0, "Expected counter-trend longs in downtrend when trend_filter=False")
        self.assertEqual(len(down_longs_on), 0, "trend_filter=True must block counter-trend longs during 'down' bars")

    def test_large_trend_slope_bars_warmup_and_no_lookahead(self):
        # trend_ema_period=30, trend_slope_bars=25 => effective_warmup_bars = 55 => needs >= 57 bars
        rules = {
            "trend_filter": True,
            "trend_ema_period": 30,
            "trend_slope_bars": 25,
            "trend_slope_threshold_pct": 0.4,
        }
        with self.assertRaises(BacktestError):
            simulate_candles(_oscillating_candles(56), rules=rules)

        base_candles = _oscillating_candles(120)
        mutated_candles = [list(c) for c in base_candles]
        for idx in range(86, 120):
            mutated_candles[idx][1] *= 2.2
            mutated_candles[idx][2] *= 2.2
            mutated_candles[idx][3] *= 2.2
            mutated_candles[idx][4] *= 2.2

        res_base = simulate_candles(base_candles, rules=rules)
        res_mut = simulate_candles(mutated_candles, rules=rules)
        self.assertEqual(res_base["execution_model"]["warmup_bars"], 55)
        self.assertEqual(res_base["equity_curve"][:31], res_mut["equity_curve"][:31])


if __name__ == "__main__":
    unittest.main()
