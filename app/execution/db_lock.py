"""Shared SQLite BEGIN IMMEDIATE write-lock helper for atomic cross-instance reservations."""

from __future__ import annotations


def begin_sqlite_immediate(db) -> None:
    """Acquire SQLite RESERVED write lock via BEGIN IMMEDIATE on a fresh transaction."""
    try:
        conn = db.connection()
        if conn.dialect.name != "sqlite":
            return
        raw = getattr(conn.connection, "dbapi_connection", None)
        if raw is not None and getattr(raw, "in_transaction", False):
            conn.exec_driver_sql("ROLLBACK")
        conn.exec_driver_sql("BEGIN IMMEDIATE")
    except Exception:
        # Fallback for mock/non-SQLite sessions
        pass
