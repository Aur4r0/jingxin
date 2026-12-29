"""Tests for Loop 1 strategy indicator upgrades (Wilder RSI, ddof=0 BB, 8-dec precision, _price_fmt, extended fields, edge cases)."""

from __future__ import annotations

import math
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd

from app.indicators import _price_fmt, calc_indicators, format_klines


def _make_candles(
    closes: list[float],
    *,
    volumes: list[float] | None = None,
    start_ts: int = 1700000000000,
    step_ms: int = 900_000,
    spread_pct: float = 0.005,
) -> list[list[float]]:
    vols = volumes if volumes is not None else [1000.0] * len(closes)
    out = []
    for i, c in enumerate(closes):
        o = closes[i - 1] if i > 0 else c
        hi = max(o, c) * (1.0 + spread_pct)
        lo = min(o, c) * (1.0 - spread_pct)
        out.append([start_ts + i * step_ms, o, hi, lo, c, vols[i]])
    return out


class TestIndicatorsUpgrade(unittest.TestCase):
    ORIGINAL_FLOAT_KEYS = (
        "current_price",
        "bb_upper",
        "bb_middle",
        "bb_lower",
        "bb_position",
        "rsi",
        "macd",
        "macd_signal",
        "macd_histogram",
        "avg_volume",
        "last_volume",
        "volume_change",
        "upper_shadow_ratio",
        "upper_shadow_body_ratio",
    )
    ORIGINAL_STR_KEYS = ("volume_trend",)
    EXTENDED_FLOAT_KEYS = (
        "bb_width_pct",
        "volume_ratio",
        "lower_shadow_ratio",
        "change_20_pct",
    )
    EXTENDED_STR_KEYS = ("macd_cross", "trend_20")

    def _assert_all_numeric_finite(self, result: dict) -> None:
        for k, v in result.items():
            if isinstance(v, (int, float)):
                self.assertTrue(math.isfinite(v), f"Non-finite value for {k}: {v}")

    def test_backward_compatible_keys_and_types(self):
        closes = [100.0 + math.sin(i * 0.4) * 5.0 + i * 0.2 for i in range(40)]
        res = calc_indicators(_make_candles(closes))
        for k in self.ORIGINAL_FLOAT_KEYS + self.EXTENDED_FLOAT_KEYS:
            self.assertIn(k, res)
            self.assertIsInstance(res[k], float, f"{k} should be float")
        for k in self.ORIGINAL_STR_KEYS + self.EXTENDED_STR_KEYS:
            self.assertIn(k, res)
            self.assertIsInstance(res[k], str, f"{k} should be str")
        self._assert_all_numeric_finite(res)

    def test_rsi_uses_wilder_smoothing(self):
        closes = [
            100.0, 102.0, 101.0, 104.0, 103.5, 106.0, 105.0, 108.0, 107.0, 109.0,
            108.5, 111.0, 110.0, 112.0, 111.5, 114.0, 112.0, 115.0, 113.0, 116.0,
            114.5, 117.0, 115.0, 118.0, 116.0, 119.0, 117.5, 120.0, 118.0, 121.0,
        ]
        res = calc_indicators(_make_candles(closes))

        s = pd.Series(closes, dtype=float)
        delta = s.diff()
        w_gain = delta.where(delta > 0, 0.0).ewm(alpha=1 / 14, adjust=False).mean().iloc[-1]
        w_loss = (-delta.where(delta < 0, 0.0)).ewm(alpha=1 / 14, adjust=False).mean().iloc[-1]
        expected_wilder = round(100.0 - 100.0 / (1.0 + w_gain / w_loss), 2)

        sma_gain = delta.where(delta > 0, 0.0).rolling(14).mean().iloc[-1]
        sma_loss = (-delta.where(delta < 0, 0.0)).rolling(14).mean().iloc[-1]
        old_sma = round(100.0 - 100.0 / (1.0 + sma_gain / sma_loss), 2)

        self.assertEqual(res["rsi"], expected_wilder)
        self.assertNotEqual(expected_wilder, old_sma)

    def test_rsi_pure_uptrend_and_downtrend(self):
        up = _make_candles([100.0 + i for i in range(25)])
        down = _make_candles([200.0 - i for i in range(25)])
        self.assertEqual(calc_indicators(up)["rsi"], 100.0)
        self.assertEqual(calc_indicators(down)["rsi"], 0.0)

    def test_bollinger_bands_ddof0_and_8_decimal_precision(self):
        # Low-price coin around 0.00001234 (PEPE-like)
        closes = [0.00001234 + (i % 5 - 2) * 0.00000015 + i * 0.00000003 for i in range(30)]
        res = calc_indicators(_make_candles(closes))

        window = pd.Series(closes[-20:], dtype=float)
        mean_val = float(window.mean())
        std_pop = float(window.std(ddof=0))
        std_sample = float(window.std(ddof=1))

        self.assertEqual(res["bb_middle"], round(mean_val, 8))
        self.assertEqual(res["bb_upper"], round(mean_val + 2 * std_pop, 8))
        self.assertEqual(res["bb_lower"], round(mean_val - 2 * std_pop, 8))
        # Ensure population std is distinct from sample std at 8 decimals
        self.assertNotEqual(round(mean_val + 2 * std_pop, 8), round(mean_val + 2 * std_sample, 8))
        # Ensure low-price values are NOT truncated to 0.0
        self.assertGreater(res["bb_middle"], 0.0)
        self.assertGreater(res["bb_upper"], res["bb_middle"])
        self.assertLess(res["bb_lower"], res["bb_middle"])
        self.assertNotEqual(res["macd"], 0.0)
        expected_width = round(((mean_val + 2 * std_pop) - (mean_val - 2 * std_pop)) / mean_val * 100.0, 4)
        self.assertEqual(res["bb_width_pct"], expected_width)

    def test_price_fmt_all_ranges_and_edge_cases(self):
        self.assertEqual(_price_fmt(65432.126), "65432.13")
        self.assertEqual(_price_fmt(123.456), "123.46")
        self.assertEqual(_price_fmt(12.34567), "12.3457")
        self.assertEqual(_price_fmt(1.23456), "1.2346")
        self.assertEqual(_price_fmt(0.1234567), "0.123457")
        self.assertEqual(_price_fmt(0.0123456), "0.012346")
        self.assertEqual(_price_fmt(0.00123456), "0.00123456")
        self.assertEqual(_price_fmt(0.00001234), "0.00001234")
        self.assertEqual(_price_fmt(0.000001234), "0.000001234")
        self.assertEqual(_price_fmt(-0.00001234), "-0.00001234")
        self.assertEqual(_price_fmt(0.0), "0.00")
        self.assertEqual(_price_fmt(None), "N/A")
        self.assertEqual(_price_fmt(float("nan")), "N/A")
        self.assertEqual(_price_fmt(float("inf")), "N/A")
        self.assertEqual(_price_fmt(float("-inf")), "N/A")
        self.assertEqual(_price_fmt("not-a-number"), "N/A")
        # Never emits scientific notation
        self.assertNotIn("e-", _price_fmt(0.00001234).lower())
        self.assertNotIn("e-", _price_fmt(0.0000001234).lower())

    def test_format_klines_low_price_and_edge_cases(self):
        self.assertEqual(format_klines([]), "无K线数据")
        candles = [[1700000000000 + i * 900_000, 0.00001234, 0.00001280, 0.00001210, 0.00001256, 50000.0] for i in range(5)]
        table = format_klines(candles)
        self.assertIn("0.00001234", table)
        self.assertIn("0.00001256", table)
        self.assertNotIn("0.00 | 0.00", table)
        self.assertNotIn("e-05", table.lower())

        # Non-finite values in candles must not raise
        bad_candles = [[1700000000000, float("nan"), float("inf"), 1.0, 2.0, float("nan")]]
        bad_table = format_klines(bad_candles)
        self.assertIn("N/A", bad_table)

    def test_macd_cross_golden_death_and_none(self):
        # Construct downtrend then sharp rebound to trigger golden cross on the last bar
        base = [100.0 - i * 0.8 for i in range(25)]
        golden_series = list(base)
        found_golden = False
        for step in range(1, 20):
            golden_series.append(golden_series[-1] + step * 0.9)
            r = calc_indicators(_make_candles(golden_series))
            if r["macd_cross"] == "金叉":
                found_golden = True
                break
        self.assertTrue(found_golden, "Expected to detect MACD golden cross")

        # Construct uptrend then sharp drop to trigger death cross on the last bar
        up_base = [100.0 + i * 0.8 for i in range(25)]
        death_series = list(up_base)
        found_death = False
        for step in range(1, 20):
            death_series.append(death_series[-1] - step * 0.9)
            r = calc_indicators(_make_candles(death_series))
            if r["macd_cross"] == "死叉":
                found_death = True
                break
        self.assertTrue(found_death, "Expected to detect MACD death cross")

        # Flat series has no cross
        flat_res = calc_indicators(_make_candles([100.0] * 30))
        self.assertEqual(flat_res["macd_cross"], "无")

    def test_extended_volume_ratio_lower_shadow_and_trend20(self):
        # 20 bars: rises from 100 to 110 (+10% -> 上涨), last volume 3x avg
        closes = [100.0 + i * (10.0 / 19.0) for i in range(20)]
        vols = [100.0] * 19 + [300.0]
        candles = _make_candles(closes, volumes=vols)
        # Hammer last candle: open=110, close=110, high=111, low=101 -> lower_shadow=9, hl=10 -> 90%
        candles[-1] = [candles[-1][0], 110.0, 111.0, 101.0, 110.0, 300.0]
        res = calc_indicators(candles)
        self.assertEqual(res["change_20_pct"], 10.0)
        self.assertEqual(res["trend_20"], "上涨")
        self.assertEqual(res["lower_shadow_ratio"], 90.0)
        self.assertEqual(res["upper_shadow_ratio"], 10.0)
        expected_vr = round(300.0 / ((19 * 100.0 + 300.0) / 20.0), 2)
        self.assertEqual(res["volume_ratio"], expected_vr)

        # Downtrend
        down_closes = [100.0 - i * (10.0 / 19.0) for i in range(20)]
        down_res = calc_indicators(_make_candles(down_closes))
        self.assertEqual(down_res["change_20_pct"], -10.0)
        self.assertEqual(down_res["trend_20"], "下跌")

        # Sideways (within +-1%)
        side_closes = [100.0 + (0.2 if i % 2 == 0 else -0.2) for i in range(20)]
        side_res = calc_indicators(_make_candles(side_closes))
        self.assertEqual(side_res["trend_20"], "震荡")

    def test_edge_cases_short_flat_zero_volume_and_non_finite(self):
        # Too short
        self.assertEqual(calc_indicators([]), {})
        self.assertEqual(calc_indicators(_make_candles([100.0] * 4)), {})

        # Short valid lengths (5, 11, 12, 14, 19)
        for n in (5, 11, 12, 14, 19):
            res = calc_indicators(_make_candles([100.0 + i * 0.5 for i in range(n)]))
            self.assertTrue(res)
            self._assert_all_numeric_finite(res)
            if n < 12:
                self.assertEqual(res["macd"], 0.0)
                self.assertEqual(res["macd_cross"], "无")

        # Flat price (std == 0) & zero volume & high == low
        flat_zero = [[1700000000000 + i * 900_000, 50.0, 50.0, 50.0, 50.0, 0.0] for i in range(25)]
        res = calc_indicators(flat_zero)
        self.assertEqual(res["bb_upper"], 50.0)
        self.assertEqual(res["bb_middle"], 50.0)
        self.assertEqual(res["bb_lower"], 50.0)
        self.assertEqual(res["bb_position"], 50.0)
        self.assertEqual(res["bb_width_pct"], 0.0)
        self.assertEqual(res["rsi"], 50.0)
        self.assertEqual(res["avg_volume"], 0.0)
        self.assertEqual(res["volume_change"], 0.0)
        self.assertEqual(res["volume_ratio"], 1.0)
        self.assertEqual(res["upper_shadow_ratio"], 0.0)
        self.assertEqual(res["lower_shadow_ratio"], 0.0)
        self.assertEqual(res["upper_shadow_body_ratio"], 0.0)
        self.assertEqual(res["change_20_pct"], 0.0)
        self.assertEqual(res["trend_20"], "震荡")
        self._assert_all_numeric_finite(res)

        # Mixed NaN / Inf / None rows
        mixed = _make_candles([100.0 + i for i in range(22)])
        mixed.insert(3, [1700000000000, float("nan"), 101.0, 99.0, 100.0, 1000.0])
        mixed.insert(7, [1700000000000, 100.0, float("inf"), 99.0, 100.0, float("-inf")])
        mixed[-1][5] = float("nan")
        res_mixed = calc_indicators(mixed)
        self.assertTrue(res_mixed)
        self._assert_all_numeric_finite(res_mixed)

        # All non-finite -> empty dict
        all_bad = [[1700000000000 + i * 900_000, float("nan"), float("inf"), None, float("-inf"), 0.0] for i in range(10)]
        self.assertEqual(calc_indicators(all_bad), {})

    def test_engine_prompt_formatting_low_price_and_extended_vars(self):
        from app.engine import _run_strategy_for_symbol

        low_closes = [0.00001234 + (i % 5 - 2) * 0.00000010 + i * 0.00000002 for i in range(30)]
        raw_candles = _make_candles(low_closes)

        adapter = MagicMock()
        adapter.fetch_ohlcv.return_value = raw_candles
        adapter.fetch_ticker.return_value = {"last": low_closes[-1]}

        prompt_tpl = (
            "P={current_price} BB={bb_upper}/{bb_middle}/{bb_lower} "
            "W={bb_width_pct:.2f}% VR={volume_ratio:.2f}x "
            "CROSS={macd_cross} LS={lower_shadow_ratio} "
            "T20={trend_20} C20={change_20_pct:.2f}%\n{klines}"
        )
        strategy = SimpleNamespace(
            id=1,
            exchange="okx",
            timeframe="15m",
            prompt_template=prompt_tpl,
            use_ai=True,
            position_usdt=100.0,
        )
        context = SimpleNamespace(
            exchange="okx",
            environment="demo",
            account_id="acct-1",
            execution_id="exec-1",
        )
        db = MagicMock()
        captured = {}

        def fake_call_ai(_strategy, prompt):
            captured["prompt"] = prompt
            return {"action": "hold", "confidence": 50, "reasoning": "ok", "tp_price": None, "sl_price": None}

        with patch("app.engine.call_ai", side_effect=fake_call_ai):
            res = _run_strategy_for_symbol(
                db, strategy, "PEPE-USDT-SWAP", 1000.0, 1000.0, [], context=context, adapter=adapter
            )

        self.assertEqual(res.action, "hold")
        sent = captured["prompt"]
        self.assertIn("P=0.00001", sent)
        self.assertNotIn("e-05", sent.lower())
        self.assertIn("CROSS=", sent)
        self.assertIn("T20=", sent)
        self.assertIn("LS=", sent)

        # Also verify KeyError fallback handles float template vars safely (no TypeError)
        strategy.prompt_template = "P={current_price} W={bb_width_pct} VR={volume_ratio} UNK={unknown_var}"
        with patch("app.engine.call_ai", side_effect=fake_call_ai):
            res2 = _run_strategy_for_symbol(
                db, strategy, "PEPE-USDT-SWAP", 1000.0, 1000.0, [], context=context, adapter=adapter
            )
        self.assertEqual(res2.action, "hold")
        self.assertIn("P=0.00001", captured["prompt"])


if __name__ == "__main__":
    unittest.main()
