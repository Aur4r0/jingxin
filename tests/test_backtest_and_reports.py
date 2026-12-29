"""Tests for Phase 4: offline backtest simulation and exact-decimal ledger review reports."""

import math
import unittest
from datetime import datetime, timedelta, timezone

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.backtest import BACKTEST_ASSUMPTIONS, BacktestError, simulate_candles
from app.models import Base, EquitySnapshot, ExecutionFill
from app.reports import build_ledger_report


def _oscillating_candles(count: int = 160) -> list[list[float]]:
    """Generate deterministic oscillating OHLCV series that triggers BB/RSI oversold & overbought."""
    base_ts = 1700000000000
    candles = []
    for i in range(count):
        # Smooth wave with sharp peaks & troughs
        wave = math.sin(i / 5.5) * 18.0 + math.sin(i / 2.2) * 5.0
        close = 100.0 + wave
        open_p = 100.0 + (math.sin((i - 1) / 5.5) * 18.0 if i > 0 else 0.0)
        high = max(open_p, close) + 1.5
        low = min(open_p, close) - 1.5
        vol = 1000.0 + (i % 7) * 50.0
        candles.append([base_ts + i * 900_000, round(open_p, 4), round(high, 4), round(low, 4), round(close, 4), vol])
    return candles


class BacktestUnitTests(unittest.TestCase):
    def test_simulate_candles_runs_and_includes_assumptions(self):
        candles = _oscillating_candles(160)
        res = simulate_candles(
            candles,
            symbol="BTC-USDT-SWAP",
            position_usdt=100.0,
            leverage=3,
            initial_equity=1000.0,
            fee_rate=0.0005,
            slippage_bps=2.0,
        )
        self.assertEqual(res["symbol"], "BTC-USDT-SWAP")
        self.assertEqual(res["assumptions"], BACKTEST_ASSUMPTIONS)
        self.assertGreater(res["total_trades"], 0)
        self.assertGreaterEqual(res["max_drawdown_pct"], 0.0)
        self.assertEqual(len(res["equity_curve"]) > 0, True)

    def test_simulate_candles_rejects_excessive_leverage_or_short_data(self):
        candles = _oscillating_candles(10)
        with self.assertRaises(BacktestError):
            simulate_candles(candles)
        with self.assertRaises(BacktestError):
            simulate_candles(_oscillating_candles(60), leverage=50)

    def test_simulate_candles_respects_min_rr_filter(self):
        candles = _oscillating_candles(160)
        # With ddof=0 BB + Wilder RSI, 2 extreme trough bars reach RR ~10.x; use 20.0 to verify full rejection.
        strict = simulate_candles(candles, min_rr_ratio=20.0)
        self.assertEqual(strict["total_trades"], 0)
        self.assertGreater(strict["rejected_counts"].get("low_rr_ratio", 0), 0)


class LedgerReportTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)

    def tearDown(self):
        self.engine.dispose()

    def test_build_ledger_report_exact_decimal_math(self):
        db = self.Session()
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        db.add_all([
            ExecutionFill(
                environment="demo", account_key="k1", symbol="BTC-USDT-SWAP",
                order_id="o1", fill_id="f1", side="sell", price="100", contracts="1",
                realized_pnl="12.5000", fee_signed="-0.5000", fee_currency="USDT",
                filled_at=now - timedelta(hours=3),
            ),
            ExecutionFill(
                environment="demo", account_key="k1", symbol="ETH-USDT-SWAP",
                order_id="o2", fill_id="f2", side="buy", price="50", contracts="2",
                realized_pnl="-4.0000", fee_signed="-0.2500", fee_currency="USDT",
                filled_at=now - timedelta(hours=2),
            ),
            EquitySnapshot(total_equity=1000.0, available_balance=900.0, timestamp=now - timedelta(hours=3)),
            EquitySnapshot(total_equity=920.0, available_balance=850.0, timestamp=now - timedelta(hours=1)),
        ])
        db.commit()

        report = build_ledger_report(db, days=7)
        self.assertEqual(report["fills_count"], 2)
        self.assertEqual(report["win_count"], 1)
        self.assertEqual(report["loss_count"], 1)
        self.assertAlmostEqual(report["win_rate_pct"], 50.0)
        self.assertEqual(report["realized_pnl_usdt"], "8.5000")
        self.assertEqual(report["usdt_fee_signed"], "-0.7500")
        self.assertEqual(report["net_pnl_usdt"], "7.7500")
        self.assertAlmostEqual(report["equity_max_drawdown_pct"], 8.0)
        self.assertEqual(len(report["by_symbol"]), 2)
        db.close()


class ResearchRoutesTests(unittest.TestCase):
    def test_all_new_workbench_pages_and_apis(self):
        from helpers import authenticated_client

        client = authenticated_client()
        for path, marker in [
            ("/strategy-docs", "策略文档库"),
            ("/backtest", "策略回测工作台"),
            ("/report", "业绩复盘报告"),
            ("/risk", "风险控制中心"),
            ("/research", "策略回测工作台"),
        ]:
            page = client.get(path)
            self.assertEqual(page.status_code, 200, f"{path} failed")
            self.assertIn("apple-studio.css", page.text)
            self.assertIn(marker, page.text)

        docs_res = client.get("/api/strategy-docs")
        self.assertEqual(docs_res.status_code, 200)
        slugs = {d["slug"] for d in docs_res.json()["docs"]}
        self.assertTrue({"simple", "scalping", "reversal-scalp", "md"}.issubset(slugs))

        rep_res = client.get("/api/reports/summary?days=30")
        self.assertEqual(rep_res.status_code, 200)
        rep_json = rep_res.json()
        self.assertIn("net_pnl_usdt", rep_json)
        self.assertIn("monthly_returns", rep_json)
        self.assertIn("cumulative_curve", rep_json)

        risk_res = client.get("/api/risk/overview")
        self.assertEqual(risk_res.status_code, 200)
        self.assertIn("hard_leverage_cap", risk_res.json())

        runs_res = client.get("/api/backtest/runs")
        self.assertEqual(runs_res.status_code, 200)
        self.assertIsInstance(runs_res.json(), list)


if __name__ == "__main__":
    unittest.main()
