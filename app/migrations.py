"""Idempotent SQLite schema migration runner (Phase 4 & P0-03/P0-05/P1-03/P1-04).

Guarantees:
- Never drops existing tables or deletes historical user data.
- Safe to run repeatedly on fresh databases and upgraded v2.0 databases.
- Preserves unattributed legacy rows with explicit 'LEGACY' scope markers.
"""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path
from typing import Iterable

from app.time_utils import utc_now_naive

logger = logging.getLogger(__name__)

SCHEMA_VERSION = "2.1.5"

_TABLE_COLUMN_MIGRATIONS: dict[str, list[tuple[str, str]]] = {
    "system_config": [
        ("binance_live_api_key_enc", "TEXT DEFAULT ''"),
        ("binance_live_secret_key_enc", "TEXT DEFAULT ''"),
        ("binance_sim_api_key_enc", "TEXT DEFAULT ''"),
        ("binance_sim_secret_key_enc", "TEXT DEFAULT ''"),
        ("binance_proxy", "TEXT DEFAULT ''"),
        ("bybit_live_api_key_enc", "TEXT DEFAULT ''"),
        ("bybit_live_secret_key_enc", "TEXT DEFAULT ''"),
        ("bybit_sim_api_key_enc", "TEXT DEFAULT ''"),
        ("bybit_sim_secret_key_enc", "TEXT DEFAULT ''"),
        ("bybit_proxy", "TEXT DEFAULT ''"),
        ("okx_proxy", "TEXT DEFAULT ''"),
        ("okx_sim_api_key_enc", "TEXT DEFAULT ''"),
        ("okx_sim_secret_key_enc", "TEXT DEFAULT ''"),
        ("okx_sim_passphrase_enc", "TEXT DEFAULT ''"),
        ("tg_bot_token_enc", "TEXT DEFAULT ''"),
        ("tg_chat_id", "VARCHAR(200) DEFAULT ''"),
        ("tg_proxy", "VARCHAR(500) DEFAULT ''"),
        ("emergency_stop_active", "INTEGER DEFAULT 0"),
        ("emergency_stop_reason", "TEXT DEFAULT ''"),
        ("emergency_stop_scope", "TEXT DEFAULT '{}'"),
        ("emergency_stop_at", "DATETIME"),
        ("config_revision", "INTEGER NOT NULL DEFAULT 1"),
    ],
    "strategies": [
        ("scan_enabled", "INTEGER DEFAULT 0"),
        ("scan_top_n", "INTEGER DEFAULT 5"),
        ("scan_min_change_pct", "REAL DEFAULT 3.0"),
        ("scan_min_volume_usdt", "REAL DEFAULT 500000"),
        ("scan_exclude_symbols", "TEXT DEFAULT '[]'"),
        ("position_usdt", "REAL DEFAULT 100.0"),
        ("risk_per_trade_pct", "REAL DEFAULT 0.0"),
        ("use_ai", "INTEGER DEFAULT 1"),
        ("timeframe", "VARCHAR(20) DEFAULT '15m'"),
        ("min_confidence", "INTEGER DEFAULT 0"),
        ("cooldown_minutes", "INTEGER DEFAULT 0"),
        ("max_open_positions", "INTEGER DEFAULT 0"),
        ("max_daily_loss_pct", "REAL DEFAULT 0.0"),
        ("daily_loss_protection_enabled", "INTEGER"),
        ("min_rr_ratio", "REAL DEFAULT 0.0"),
        ("max_consecutive_errors", "INTEGER DEFAULT 5"),
        ("consecutive_errors", "INTEGER DEFAULT 0"),
        ("doc_slug", "VARCHAR(120) DEFAULT ''"),
        ("exchange", "VARCHAR(20) DEFAULT 'okx'"),
        ("execution_environment", "VARCHAR(10) DEFAULT 'demo'"),
        ("live_enabled", "INTEGER DEFAULT 0"),
        ("last_error_reason", "TEXT DEFAULT ''"),
        ("last_error_at", "DATETIME"),
    ],
    "strategy_logs": [
        ("exchange", "VARCHAR(20) DEFAULT 'LEGACY'"),
        ("environment", "VARCHAR(10) DEFAULT 'LEGACY'"),
        ("account_id", "VARCHAR(80) DEFAULT 'LEGACY'"),
        ("execution_id", "VARCHAR(64) DEFAULT ''"),
        ("execution_status", "VARCHAR(30) DEFAULT ''"),
        ("candle_ts", "INTEGER"),
        ("indicators_summary_json", "TEXT DEFAULT ''"),
        ("market_snapshot", "TEXT"),
        ("risk_result", "VARCHAR(30) DEFAULT ''"),
        ("planned_price", "REAL"),
        ("fill_price", "REAL"),
        ("planned_quantity", "REAL"),
        ("filled_quantity", "REAL"),
        ("slippage_bps", "REAL"),
        ("fee_usdt", "REAL"),
        ("protection_status", "VARCHAR(30) DEFAULT ''"),
        ("order_lifecycle", "VARCHAR(30) DEFAULT ''"),
        ("duration_ms", "INTEGER"),
    ],
    "trades": [
        ("client_order_id", "VARCHAR(64) DEFAULT ''"),
        ("exchange", "VARCHAR(20) DEFAULT 'LEGACY'"),
        ("environment", "VARCHAR(10) DEFAULT 'LEGACY'"),
        ("account_id", "VARCHAR(80) DEFAULT 'LEGACY'"),
        ("execution_id", "VARCHAR(64) DEFAULT ''"),
        ("protection_state", "VARCHAR(30) DEFAULT 'NONE'"),
    ],
    "execution_fills": [
        ("exchange", "VARCHAR(20) DEFAULT 'okx'"),
        ("strategy_id", "INTEGER"),
        ("funding_fee", "VARCHAR(80)"),
    ],
    "positions": [
        ("exchange", "VARCHAR(20) DEFAULT 'LEGACY'"),
        ("environment", "VARCHAR(10) DEFAULT 'LEGACY'"),
        ("account_id", "VARCHAR(80) DEFAULT 'LEGACY'"),
        ("sync_batch_id", "VARCHAR(64) NOT NULL DEFAULT ''"),
        ("sync_generation", "INTEGER NOT NULL DEFAULT 0"),
        ("unrealized_pnl_explicit", "INTEGER NOT NULL DEFAULT 0"),
        ("synced_at", "DATETIME"),
    ],
    "equity_snapshots": [
        ("exchange", "VARCHAR(20) DEFAULT 'LEGACY'"),
        ("environment", "VARCHAR(10) DEFAULT 'LEGACY'"),
        ("account_id", "VARCHAR(80) DEFAULT 'LEGACY'"),
        ("sync_batch_id", "VARCHAR(64) NOT NULL DEFAULT ''"),
        ("config_revision", "INTEGER NOT NULL DEFAULT 0"),
    ],
    "execution_intents": [
        ("tp_protected_quantity", "VARCHAR(80) DEFAULT '0'"),
        ("sl_protected_quantity", "VARCHAR(80) DEFAULT '0'"),
        ("position_batch_id", "VARCHAR(64) NOT NULL DEFAULT ''"),
    ],
    "ledger_sync_states": [
        ("status", "VARCHAR(20) NOT NULL DEFAULT 'NEVER_SYNCED'"),
        ("last_attempt_at", "DATETIME"),
        ("last_success_at", "DATETIME"),
        ("covered_utc_day_start", "DATETIME"),
        ("covered_utc_day_end", "DATETIME"),
        ("is_complete", "INTEGER NOT NULL DEFAULT 0"),
        ("error_message", "TEXT NOT NULL DEFAULT ''"),
        ("updated_at", "DATETIME"),
    ],
    "protection_orders": [
        ("exchange_order_id", "VARCHAR(100) NOT NULL DEFAULT ''"),
        ("client_order_id", "VARCHAR(64) NOT NULL DEFAULT ''"),
        ("trigger_price", "VARCHAR(80) NOT NULL DEFAULT ''"),
        ("quantity", "VARCHAR(80) NOT NULL DEFAULT '0'"),
        ("status", "VARCHAR(20) NOT NULL DEFAULT 'ACTIVE'"),
        ("error_message", "TEXT NOT NULL DEFAULT ''"),
        ("updated_at", "DATETIME"),
    ],
}

_INDEX_STATEMENTS: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS ix_trades_scope_created ON trades (exchange, environment, account_id, created_at)",
    "CREATE INDEX IF NOT EXISTS ix_trades_client_order_id ON trades (client_order_id)",
    "CREATE INDEX IF NOT EXISTS ix_fills_scope_time ON execution_fills (exchange, environment, account_key, filled_at)",
    "CREATE INDEX IF NOT EXISTS ix_positions_scope ON positions (exchange, environment, account_id, symbol)",
    "CREATE INDEX IF NOT EXISTS ix_equity_scope_time ON equity_snapshots (exchange, environment, account_id, timestamp)",
    "CREATE INDEX IF NOT EXISTS ix_logs_execution_id ON strategy_logs (execution_id)",
    "CREATE INDEX IF NOT EXISTS ix_logs_scope_time ON strategy_logs (exchange, environment, account_id, created_at)",
    "CREATE INDEX IF NOT EXISTS ix_intents_scope_state ON execution_intents (exchange, environment, account_id, order_state)",
    "CREATE INDEX IF NOT EXISTS ix_intents_client_order_id ON execution_intents (client_order_id)",
    "CREATE INDEX IF NOT EXISTS ix_risk_events_scope_time ON risk_events (exchange, environment, account_id, created_at)",
    "CREATE INDEX IF NOT EXISTS ix_ledger_sync_scope ON ledger_sync_states (exchange, environment, account_id)",
    "CREATE INDEX IF NOT EXISTS ix_protection_orders_intent ON protection_orders (intent_id, leg, status)",
    "CREATE INDEX IF NOT EXISTS ix_protection_orders_scope ON protection_orders (exchange, environment, account_id, symbol, side)",
    "CREATE INDEX IF NOT EXISTS ix_positions_scope_batch ON positions (exchange, environment, account_id, sync_batch_id)",
    "CREATE INDEX IF NOT EXISTS ix_pos_sync_scopes_scope ON position_sync_scopes (exchange, environment, account_id)",
    "CREATE INDEX IF NOT EXISTS ix_pos_sync_batches_scope_gen ON position_sync_batches (exchange, environment, account_id, generation)",
    "CREATE INDEX IF NOT EXISTS ix_intent_fills_intent ON intent_fills (intent_id)",
    "CREATE INDEX IF NOT EXISTS ix_intent_fills_scope_strat ON intent_fills (exchange, environment, account_id, strategy_id, symbol, side)",
    (
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_intents_one_active_close "
        "ON execution_intents (exchange, environment, account_id, strategy_id, symbol, side, action) "
        "WHERE action IN ('close_long', 'close_short') "
        "AND order_state IN ('RISK_APPROVED', 'SUBMITTING', 'SUBMITTED', 'PARTIALLY_FILLED', 'UNKNOWN')"
    ),
)


def _existing_tables(cursor: sqlite3.Cursor) -> set[str]:
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
    return {row[0] for row in cursor.fetchall()}


def _existing_columns(cursor: sqlite3.Cursor, table: str) -> set[str]:
    cursor.execute(f"PRAGMA table_info({table})")
    return {row[1] for row in cursor.fetchall()}


def run_sqlite_migrations(db_path: str | Path) -> dict[str, object]:
    """Apply all idempotent column and index migrations to a SQLite database file."""
    path_str = str(db_path)
    conn = sqlite3.connect(path_str)
    added_columns: list[str] = []
    created_indexes: list[str] = []
    warnings: list[str] = []
    try:
        cursor = conn.cursor()
        tables = _existing_tables(cursor)

        for table, cols in _TABLE_COLUMN_MIGRATIONS.items():
            if table not in tables:
                continue
            existing = _existing_columns(cursor, table)
            for col_name, col_def in cols:
                if col_name not in existing:
                    cursor.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}")
                    added_columns.append(f"{table}.{col_name}")

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS verified_flat_history (
                exchange VARCHAR(20) NOT NULL, environment VARCHAR(10) NOT NULL,
                account_id VARCHAR(80) NOT NULL, symbol VARCHAR(50) NOT NULL,
                side VARCHAR(10) NOT NULL, cutoff DATETIME NOT NULL, digest VARCHAR(64) NOT NULL,
                PRIMARY KEY (exchange, environment, account_id, symbol, side)
            )
        """)

        # 旧账本没有逐合约连续覆盖证明，不从已有成交推断初始游标。
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS close_fill_checkpoints (
                exchange VARCHAR(20) NOT NULL, environment VARCHAR(10) NOT NULL,
                account_id VARCHAR(80) NOT NULL, symbol VARCHAR(50) NOT NULL,
                origin_ms INTEGER NOT NULL, begin_ms INTEGER NOT NULL,
                pending_ms INTEGER, after VARCHAR(80), version INTEGER NOT NULL,
                pending_head VARCHAR(80), verified_head VARCHAR(80),
                PRIMARY KEY (exchange, environment, account_id, symbol)
            )
        """)

        # Ensure v2.1.2 tables exist on upgraded legacy SQLite databases
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS ledger_sync_states (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                exchange VARCHAR(20) NOT NULL,
                environment VARCHAR(10) NOT NULL,
                account_id VARCHAR(80) NOT NULL,
                status VARCHAR(20) NOT NULL DEFAULT 'NEVER_SYNCED',
                last_attempt_at DATETIME,
                last_success_at DATETIME,
                covered_utc_day_start DATETIME,
                covered_utc_day_end DATETIME,
                is_complete INTEGER NOT NULL DEFAULT 0,
                error_message TEXT NOT NULL DEFAULT '',
                updated_at DATETIME,
                CONSTRAINT uq_ledger_sync_state_scope UNIQUE (exchange, environment, account_id)
            )
            """
        )
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS protection_orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                intent_id VARCHAR(64) NOT NULL,
                exchange VARCHAR(20) NOT NULL,
                environment VARCHAR(10) NOT NULL,
                account_id VARCHAR(80) NOT NULL,
                symbol VARCHAR(50) NOT NULL,
                side VARCHAR(10) NOT NULL,
                leg VARCHAR(10) NOT NULL,
                exchange_order_id VARCHAR(100) NOT NULL DEFAULT '',
                client_order_id VARCHAR(64) NOT NULL DEFAULT '',
                trigger_price VARCHAR(80) NOT NULL DEFAULT '',
                quantity VARCHAR(80) NOT NULL DEFAULT '0',
                status VARCHAR(20) NOT NULL DEFAULT 'ACTIVE',
                error_message TEXT NOT NULL DEFAULT '',
                created_at DATETIME,
                updated_at DATETIME
            )
            """
        )

        # Ensure v2.1.3 persistent position sync provenance tables exist
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS position_sync_scopes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                exchange VARCHAR(20) NOT NULL,
                environment VARCHAR(10) NOT NULL,
                account_id VARCHAR(80) NOT NULL,
                current_generation INTEGER NOT NULL DEFAULT 0,
                last_ok_batch_id VARCHAR(64) NOT NULL DEFAULT '',
                last_ok_generation INTEGER NOT NULL DEFAULT 0,
                last_ok_at DATETIME,
                last_ok_expected_count INTEGER,
                last_ok_keys_hash VARCHAR(64) NOT NULL DEFAULT '',
                last_ok_config_revision INTEGER NOT NULL DEFAULT 0,
                last_attempt_batch_id VARCHAR(64) NOT NULL DEFAULT '',
                last_attempt_status VARCHAR(30) NOT NULL DEFAULT 'NEVER_SYNCED',
                last_attempt_at DATETIME,
                last_error_message TEXT NOT NULL DEFAULT '',
                updated_at DATETIME,
                CONSTRAINT uq_position_sync_scope UNIQUE (exchange, environment, account_id)
            )
            """
        )
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS position_sync_batches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                batch_id VARCHAR(64) NOT NULL UNIQUE,
                exchange VARCHAR(20) NOT NULL,
                environment VARCHAR(10) NOT NULL,
                account_id VARCHAR(80) NOT NULL,
                source_exchange VARCHAR(20) NOT NULL,
                source_environment VARCHAR(10) NOT NULL,
                source_account_id VARCHAR(80) NOT NULL,
                config_revision INTEGER NOT NULL DEFAULT 0,
                generation INTEGER NOT NULL,
                status VARCHAR(30) NOT NULL,
                expected_count INTEGER,
                expected_keys_hash VARCHAR(64) NOT NULL DEFAULT '',
                started_at DATETIME,
                completed_at DATETIME,
                writer_pid INTEGER NOT NULL DEFAULT 0,
                error_message TEXT NOT NULL DEFAULT '',
                CONSTRAINT uq_position_sync_batch_scope_gen UNIQUE (exchange, environment, account_id, generation)
            )
            """
        )

        # Ensure v2.1.4 deduplicated intent fill ledger exists
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS intent_fills (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                intent_id VARCHAR(64) NOT NULL,
                exchange VARCHAR(20) NOT NULL,
                environment VARCHAR(10) NOT NULL,
                account_id VARCHAR(80) NOT NULL,
                strategy_id INTEGER,
                symbol VARCHAR(50) NOT NULL,
                side VARCHAR(10) NOT NULL,
                action VARCHAR(20) NOT NULL,
                exchange_order_id VARCHAR(100) NOT NULL,
                fill_id VARCHAR(100) NOT NULL,
                quantity VARCHAR(80) NOT NULL,
                price VARCHAR(80) NOT NULL DEFAULT '0',
                fee_usdt VARCHAR(80) NOT NULL DEFAULT '0',
                filled_at DATETIME,
                created_at DATETIME,
                CONSTRAINT uq_intent_fill_dedup UNIQUE (exchange, environment, account_id, symbol, exchange_order_id, fill_id)
            )
            """
        )

        # Ensure schema_migrations tracking table exists
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version VARCHAR(32) PRIMARY KEY,
                applied_at DATETIME NOT NULL
            )
            """
        )

        # Create indexes safely only for tables that exist
        tables = _existing_tables(cursor)
        for stmt in _INDEX_STATEMENTS:
            try:
                # Extract target table name after " ON "
                on_part = stmt.split(" ON ", 1)[1]
                tbl_name = on_part.split("(", 1)[0].strip()
                if tbl_name not in tables:
                    continue
                cursor.execute(stmt)
                created_indexes.append(stmt.split("IF NOT EXISTS ", 1)[1].split(" ON ", 1)[0].strip())
            except sqlite3.OperationalError as exc:
                warnings.append(f"Index skipped ({exc})")

        cursor.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (SCHEMA_VERSION, utc_now_naive().isoformat()),
        )
        conn.commit()
    finally:
        conn.close()

    return {
        "version": SCHEMA_VERSION,
        "added_columns": added_columns,
        "created_indexes": created_indexes,
        "warnings": warnings,
    }
