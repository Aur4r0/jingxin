"""Tests for full PointPivot feature parity: close-all, CSV export, raw/GitHub sync, CandleCache, Bybit venues."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.backtest import ensure_cached_candles
from app.config import encrypt_value
from app.models import Base, CandleCache, SystemConfig
from app.strategy_docs import get_raw_doc
from app.venues import _load_venue_creds, normalize_exchange, to_ccxt_symbol


class FullParityUnitTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)

    def tearDown(self):
        self.engine.dispose()

    def test_venues_symbol_normalization_and_strict_bybit_isolation(self):
        self.assertEqual(normalize_exchange("Bybit"), "bybit")
        self.assertEqual(to_ccxt_symbol("bybit", "BTC-USDT-SWAP"), "BTC/USDT:USDT")
        self.assertEqual(to_ccxt_symbol("binance", "ETHUSDT"), "ETH/USDT:USDT")

        db = self.Session()
        db.add(SystemConfig(
            id=1,
            okx_simulated=True,
            bybit_live_api_key_enc=encrypt_value("bybit-live-k"),
            bybit_live_secret_key_enc=encrypt_value("bybit-live-s"),
            bybit_sim_api_key_enc="",
            bybit_sim_secret_key_enc="",
        ))
        db.commit()
        db.close()

        with patch("app.venues.SessionLocal", self.Session):
            sim_creds = _load_venue_creds("bybit", simulated=True)
            live_creds = _load_venue_creds("bybit", simulated=False)

        self.assertEqual(sim_creds["api_key"], "")
        self.assertEqual(sim_creds["secret"], "")
        self.assertEqual(live_creds["api_key"], "bybit-live-k")
        self.assertEqual(live_creds["secret"], "bybit-live-s")

    def test_candle_cache_persists_and_reuses_cached_bars(self):
        db = self.Session()
        # 2026-12-01 UTC+8 -> start_ms = 2026-11-30 16:00:00 UTC
        from app.backtest import _parse_date_ms
        start_ms = _parse_date_ms("2026-12-01", end_of_day=False)
        fake_bars = [
            [start_ms + i * 3_600_000, 100.0, 102.0, 99.0, 101.0, 500.0]
            for i in range(24)
        ]

        with patch("app.venues.fetch_public_ohlcv_venue", return_value=fake_bars) as mock_fetch:
            first = ensure_cached_candles(
                db, exchange="bybit", symbol="BTC-USDT-SWAP",
                timeframe="1h", start_date="2026-12-01", end_date="2026-12-01",
            )
            self.assertEqual(len(first), 24)
            self.assertEqual(db.query(CandleCache).count(), 24)
            self.assertGreaterEqual(mock_fetch.call_count, 1)

        with patch("app.venues.fetch_public_ohlcv_venue") as mock_fetch_again:
            second = ensure_cached_candles(
                db, exchange="bybit", symbol="BTC-USDT-SWAP",
                timeframe="1h", start_date="2026-12-01", end_date="2026-12-01",
            )
            self.assertEqual(len(second), 24)
            mock_fetch_again.assert_not_called()
        db.close()

    def test_raw_doc_and_route_endpoints(self):
        from helpers import authenticated_client

        raw = get_raw_doc("simple")
        self.assertIn("slug: simple", raw)
        self.assertIn("exchange: okx", raw)

        client = authenticated_client()
        r_raw = client.get("/api/strategy-docs/simple/raw")
        self.assertEqual(r_raw.status_code, 200)
        self.assertIn("slug: simple", r_raw.json()["raw"])

        r_csv1 = client.get("/api/reports/trades.csv?days=30")
        self.assertEqual(r_csv1.status_code, 200)
        self.assertIn("text/csv", r_csv1.headers.get("content-type", ""))
        self.assertIn("成交时间", r_csv1.text)

        r_csv2 = client.get("/api/reports/strategies.csv")
        self.assertEqual(r_csv2.status_code, 200)
        self.assertIn("策略名称", r_csv2.text)

        from unittest.mock import MagicMock
        from app.adapters.factory import register_adapter_factory_override, clear_adapter_factory_overrides
        fake_adapter = MagicMock()
        fake_adapter.cancel_open_orders.return_value = 0
        fake_adapter.fetch_positions.side_effect = [
            [{"symbol": "BTC-USDT-SWAP", "side": "long", "contracts": 1}],
            [],
        ]
        fake_adapter.close_position.return_value = {"id": "emg-1", "status": "closed", "filled": 1}
        fake_adapter.fetch_order.return_value = {"id": "emg-1", "status": "closed", "filled": 1}
        fake_adapter.cancel_position_tpsl.return_value = 2
        register_adapter_factory_override("okx", lambda ctx, creds, pub: fake_adapter)
        try:
            r_close = client.post("/api/risk/close-all")
            self.assertEqual(r_close.status_code, 200)
            body = r_close.json()
            self.assertTrue(body["ok"])
            self.assertEqual(body["closed_count"], 1)
            fake_adapter.close_position.assert_called_once()
            fake_adapter.cancel_position_tpsl.assert_called_once_with("BTC-USDT-SWAP", "long")
        finally:
            clear_adapter_factory_overrides()
            client.post("/api/risk/resume")


if __name__ == "__main__":
    unittest.main()
