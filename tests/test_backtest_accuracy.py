"""BT-01, BT-02, BT-03, BT-04 tests: backtest last bar TP/SL, MTM drawdown, fees/metrics, doc consistency."""

from __future__ import annotations

import unittest

from app.backtest import BacktestError, simulate_candles


def _flat_warmup(count: int = 26, price: float = 100.0, start_ts: int = 1700000000000) -> list[list[float]]:
    return [
        [start_ts + i * 900_000, price, price + 0.5, price - 0.5, price, 1000.0]
        for i in range(count)
    ]


class BacktestAccuracyTests(unittest.TestCase):
    def test_bt01_last_bar_both_tp_and_sl_hit_uses_stop_loss_not_close(self):
        """Exact deterministic regression test from BT-01 specification."""
        candles = _flat_warmup(26, price=100.0)
        # Final bar (index 26): O=100, H=106, L=94, C=104 -> entry at 100, TP=105, SL=95
        candles.append([1700000000000 + 26 * 900_000, 100.0, 106.0, 94.0, 104.0, 1000.0])

        called = {"n": 0}
        def one_long_signal(symbol, indicators, positions):
            called["n"] += 1
            if called["n"] == 1 and not positions:
                return {"action": "long", "confidence": 90, "tp_price": 105.0, "sl_price": 95.0, "reasoning": "test"}
            return {"action": "hold", "confidence": 50, "tp_price": None, "sl_price": None, "reasoning": "hold"}

        res = simulate_candles(
            candles,
            position_usdt=100.0,
            leverage=3,
            initial_equity=1000.0,
            fee_rate=0.0,
            slippage_bps=0.0,
            warmup_bars=25,
            signal_fn=one_long_signal,
        )
        self.assertEqual(res["total_trades"], 1)
        trade = res["trades"][0]
        self.assertEqual(trade["exit_price"], 95.0)
        self.assertAlmostEqual(trade["net_pnl"], -5.0, places=4)
        self.assertEqual(trade["reason"], "stop_loss")
        self.assertAlmostEqual(res["final_equity"], 995.0, places=4)

    def test_bt01_last_bar_tp_only_short_and_gap_through_sl(self):
        # 1. Short TP-only on final bar
        candles = _flat_warmup(26, price=100.0)
        candles.append([1700000000000 + 26 * 900_000, 100.0, 102.0, 94.0, 98.0, 1000.0])
        called = {"n": 0}
        def short_sig(sym, ind, pos):
            called["n"] += 1
            if called["n"] == 1:
                return {"action": "short", "confidence": 90, "tp_price": 95.0, "sl_price": 105.0}
            return {"action": "hold", "confidence": 50}
        res_tp = simulate_candles(candles, position_usdt=100.0, fee_rate=0.0, slippage_bps=0.0, warmup_bars=25, signal_fn=short_sig)
        self.assertEqual(res_tp["trades"][0]["reason"], "take_profit")
        self.assertEqual(res_tp["trades"][0]["exit_price"], 95.0)
        self.assertAlmostEqual(res_tp["trades"][0]["net_pnl"], 5.0, places=4)

        # 2. Gap through SL on next bar (Long entry 100, SL 95; next bar opens at 90!)
        candles_gap = _flat_warmup(26, price=100.0)
        candles_gap.append([1700000000000 + 26 * 900_000, 100.0, 101.0, 99.0, 100.0, 1000.0])  # Entry bar
        candles_gap.append([1700000000000 + 27 * 900_000, 90.0, 92.0, 89.0, 91.0, 1000.0])    # Gap below SL=95!
        c2 = {"n": 0}
        def long_sig(sym, ind, pos):
            c2["n"] += 1
            if c2["n"] == 1:
                return {"action": "long", "confidence": 90, "tp_price": 110.0, "sl_price": 95.0}
            return {"action": "hold", "confidence": 50}
        res_gap = simulate_candles(candles_gap, position_usdt=100.0, fee_rate=0.0, slippage_bps=0.0, warmup_bars=25, signal_fn=long_sig)
        self.assertEqual(res_gap["trades"][0]["reason"], "stop_loss")
        self.assertEqual(res_gap["trades"][0]["exit_price"], 90.0)  # Filled at gap open, not 95!
        self.assertAlmostEqual(res_gap["trades"][0]["net_pnl"], -10.0, places=4)

    def test_bt02_mtm_drawdown_captures_unrealized_30pct_drop_and_recovery(self):
        """Exact BT-02 test: Initial 1000 -> drops to 700 unrealized -> ends at 1020 -> Max DD = 30%."""
        candles = _flat_warmup(26, price=100.0)
        # Entry at 100 with 1000 USDT notional (10 units):
        # Bar 26: open 100, close 100
        # Bar 27: open 100, low 70, close 70 -> equity = 1000 + 10*(70-100) = 700 (30% drawdown!)
        # Bar 28: open 70, high 103, close 102 -> equity = 1000 + 10*(102-100) = 1020 (recovered!)
        candles.append([1700000000000 + 26 * 900_000, 100.0, 101.0, 99.0, 100.0, 1000.0])
        candles.append([1700000000000 + 27 * 900_000, 100.0, 100.0, 70.0, 70.0, 1000.0])
        candles.append([1700000000000 + 28 * 900_000, 70.0, 103.0, 70.0, 102.0, 1000.0])

        c = {"n": 0}
        def sig(sym, ind, pos):
            c["n"] += 1
            if c["n"] == 1:
                return {"action": "long", "confidence": 90, "tp_price": 150.0, "sl_price": 50.0}
            return {"action": "hold", "confidence": 50}

        res = simulate_candles(
            candles, position_usdt=1000.0, leverage=2, initial_equity=1000.0,
            fee_rate=0.0, slippage_bps=0.0, warmup_bars=25, signal_fn=sig,
        )
        self.assertAlmostEqual(res["max_drawdown_pct"], 30.0, places=2)
        self.assertAlmostEqual(res["final_equity"], 1020.0, places=2)
        self.assertIsNotNone(res["max_drawdown_trough_ts"])
        self.assertIsNotNone(res["max_drawdown_recovery_ts"])

    def test_bt03_exit_fee_uses_actual_exit_notional_and_profit_factor_null_when_no_losses(self):
        candles = _flat_warmup(26, price=100.0)
        candles.append([1700000000000 + 26 * 900_000, 100.0, 125.0, 99.0, 120.0, 1000.0])

        c = {"n": 0}
        def sig(sym, ind, pos):
            c["n"] += 1
            if c["n"] == 1:
                return {"action": "long", "confidence": 90, "tp_price": 120.0, "sl_price": 90.0}
            return {"action": "hold", "confidence": 50}

        res = simulate_candles(
            candles, position_usdt=100.0, initial_equity=1000.0,
            fee_rate=0.001, slippage_bps=0.0, warmup_bars=25, signal_fn=sig,
        )
        t = res["trades"][0]
        # Entry notional = 100 -> entry fee = 0.10; Exit notional = 120 -> exit fee = 0.12 (total 0.22, NOT 0.20!)
        self.assertAlmostEqual(t["entry_fee"], 0.10, places=6)
        self.assertAlmostEqual(t["exit_fee"], 0.12, places=6)
        self.assertAlmostEqual(t["fee"], 0.22, places=6)
        # Zero losing trades -> profit_factor MUST be None (never dollar profit!)
        self.assertIsNone(res["profit_factor"])
        self.assertFalse(res["funding_simulated"])
        self.assertIsNone(res["funding_pnl"])

    def test_bt04_candle_validation_and_ai_doc_notice(self):
        # Out-of-order candles raise BacktestError
        bad = _flat_warmup(30)
        bad[10][0] = bad[5][0] - 1000
        with self.assertRaises(BacktestError):
            simulate_candles(bad)

        # AI doc metadata produces explicit rules-engine notice
        res = simulate_candles(
            _flat_warmup(30),
            signal_fn=lambda s, i, p: {"action": "hold", "confidence": 50},
            doc_metadata={"slug": "simple", "mode": "ai", "version": 1},
        )
        self.assertEqual(res["engine_mode"], "rules")
        self.assertIn("AI", res["engine_notice"])
        self.assertIsNone(res["profit_factor"])
        self.assertIsNone(res["expectancy"])


if __name__ == "__main__":
    unittest.main()
