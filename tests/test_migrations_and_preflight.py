"""Phase 4 & Phase 5 tests: idempotent SQLite migrations and read-only Preflight Check."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.adapters.base import MarketSpecs
from app.config import encrypt_value
from app.execution.order_state import OrderState, ProtectionState
from app.migrations import SCHEMA_VERSION, run_sqlite_migrations
from app.models import Base, ExecutionIntent, SystemConfig
from app.risk.preflight import run_preflight_check


class MigrationAndPreflightTests(unittest.TestCase):
    def test_legacy_v20_sqlite_upgrades_cleanly_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy_v20.db"
            conn = sqlite3.connect(db_path)
            conn.executescript(
                """
                CREATE TABLE system_config (id INTEGER PRIMARY KEY, okx_simulated INTEGER DEFAULT 1);
                INSERT INTO system_config (id, okx_simulated) VALUES (1, 1);
                CREATE TABLE strategies (id INTEGER PRIMARY KEY, name TEXT, enabled INTEGER DEFAULT 0);
                INSERT INTO strategies (id, name, enabled) VALUES (1, 'OldStrat', 1);
                CREATE TABLE trades (id INTEGER PRIMARY KEY, strategy_id INTEGER, symbol TEXT, side TEXT, action TEXT, price REAL, quantity REAL);
                INSERT INTO trades (id, strategy_id, symbol, side, action, price, quantity)
                VALUES (1, 1, 'BTC-USDT-SWAP', 'long', 'open', 50000, 1);
                CREATE TABLE positions (id INTEGER PRIMARY KEY, symbol TEXT, side TEXT, size REAL);
                INSERT INTO positions (id, symbol, side, size) VALUES (1, 'BTC-USDT-SWAP', 'long', 1);
                CREATE TABLE equity_snapshots (id INTEGER PRIMARY KEY, total_equity REAL);
                INSERT INTO equity_snapshots (id, total_equity) VALUES (1, 1000);
                """
            )
            conn.commit()
            conn.close()

            # First migration run
            r1 = run_sqlite_migrations(db_path)
            self.assertEqual(r1["version"], SCHEMA_VERSION)
            self.assertIn("trades.account_id", r1["added_columns"])
            self.assertIn("system_config.emergency_stop_active", r1["added_columns"])

            # Verify existing row preserved with explicit LEGACY attribution
            conn = sqlite3.connect(db_path)
            row = conn.execute("SELECT symbol, exchange, environment, account_id FROM trades WHERE id=1").fetchone()
            self.assertEqual(row, ("BTC-USDT-SWAP", "LEGACY", "LEGACY", "LEGACY"))
            conn.close()

            # Second migration run is strictly idempotent
            r2 = run_sqlite_migrations(db_path)
            self.assertEqual(r2["added_columns"], [])

    def test_preflight_check_read_only_blocks_on_failures_and_passes_when_healthy(self):
        engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
        Base.metadata.create_all(engine)
        Session = sessionmaker(bind=engine)
        db = Session()
        db.add(SystemConfig(
            id=1,
            okx_simulated=False,
            okx_api_key_enc=encrypt_value("live-k"),
            okx_secret_key_enc=encrypt_value("live-s"),
            okx_passphrase_enc=encrypt_value("live-p"),
        ))
        db.commit()
        from app.accounting.pnl_service import LedgerSyncStatus, record_ledger_sync_state
        from app.execution.context import compute_account_id
        from app.time_utils import utc_now_naive
        record_ledger_sync_state(
            db, exchange="okx", environment="live", account_id=compute_account_id("okx", "live", "live-k"),
            status=LedgerSyncStatus.OK, success_at=utc_now_naive(), is_complete=True,
        )

        healthy_adapter = MagicMock()
        healthy_adapter.fetch_balance.return_value = {"total": {"USDT": 1000.0}, "free": {"USDT": 900.0}}
        healthy_adapter.get_position_mode.return_value = "long_short_mode"
        healthy_adapter.fetch_positions.return_value = []
        healthy_adapter.fetch_open_orders.return_value = []
        healthy_adapter.get_market_specs.return_value = MarketSpecs(
            "okx", "BTC-USDT-SWAP", "BTC/USDT:USDT", "BTC", "USDT", "USDT",
            "linear", Decimal("0.01"), Decimal("0.1"), Decimal("1"), Decimal("1"),
        )
        healthy_adapter.fetch_ticker.return_value = {"last": 60000.0}

        res_ok = run_preflight_check(
            db, exchange="okx", environment="live", symbols=["BTC-USDT-SWAP"],
            adapter_override=healthy_adapter,
        )
        self.assertTrue(res_ok["ok"])
        self.assertTrue(res_ok["read_only"])
        self.assertEqual(res_ok["blocker_failures"], 0)
        # Strictly read-only: NEVER places orders!
        healthy_adapter.place_order.assert_not_called()

        # Activate emergency stop -> Preflight MUST block live enabling!
        cfg = db.query(SystemConfig).first()
        cfg.emergency_stop_active = True
        cfg.emergency_stop_reason = "halt"
        db.commit()

        res_blocked = run_preflight_check(
            db, exchange="okx", environment="live", symbols=["BTC-USDT-SWAP"],
            adapter_override=healthy_adapter,
        )
        self.assertFalse(res_blocked["ok"])
        self.assertFalse(res_blocked["can_enable_live"])
        self.assertGreaterEqual(res_blocked["blocker_failures"], 1)
        db.close()
        engine.dispose()


if __name__ == "__main__":
    unittest.main()
