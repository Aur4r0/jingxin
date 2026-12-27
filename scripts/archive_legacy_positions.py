#!/usr/bin/env python3
"""Offline operator CLI to inventory, archive, and optionally remove LEGACY / unattributed positions.

Default mode is strictly read-only (--dry-run).
Deletion requires explicit `--apply --backup-dir <dir>` and NEVER runs automatically from web/scheduler.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path


def _column_names(cursor: sqlite3.Cursor, table: str) -> list[str]:
    cursor.execute(f"PRAGMA table_info({table})")
    return [row[1] for row in cursor.fetchall()]


def _find_legacy_rows(conn: sqlite3.Connection) -> tuple[list[str], list[dict]]:
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='positions'")
    if cur.fetchone() is None:
        return [], []
    cols = _column_names(cur, "positions")
    has_sync_batch = "sync_batch_id" in cols
    has_account_id = "account_id" in cols

    where_clauses: list[str] = []
    if has_account_id:
        where_clauses.append("account_id = 'LEGACY' OR account_id IS NULL OR account_id = ''")
    if has_sync_batch:
        where_clauses.append("sync_batch_id IS NULL OR sync_batch_id = ''")

    if not where_clauses:
        return cols, []

    sql = f"SELECT * FROM positions WHERE ({') OR ('.join(where_clauses)}) ORDER BY id ASC"
    rows = [dict(r) for r in cur.execute(sql).fetchall()]
    return cols, rows


def archive_legacy_positions(
    db_path: Path,
    *,
    apply: bool = False,
    backup_dir: Path | None = None,
) -> dict:
    if not db_path.exists():
        raise FileNotFoundError(f"Database file not found: {db_path}")
    if apply and backup_dir is None:
        raise ValueError("--apply requires --backup-dir <dir> so rows are archived before deletion")

    conn = sqlite3.connect(str(db_path), timeout=10.0)
    try:
        cols, rows = _find_legacy_rows(conn)
        result = {
            "db_path": str(db_path),
            "mode": "apply" if apply else "dry-run",
            "matched_count": len(rows),
            "archived_path": None,
            "deleted_count": 0,
            "row_ids": [r.get("id") for r in rows],
        }
        if not apply or not rows:
            return result

        backup_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        archive_file = backup_dir / f"legacy_positions_archive_{ts}.json"
        payload = {
            "archived_at_utc": datetime.now(timezone.utc).isoformat(),
            "db_path": str(db_path),
            "columns": cols,
            "count": len(rows),
            "rows": rows,
        }
        archive_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        if not archive_file.exists() or archive_file.stat().st_size == 0:
            raise RuntimeError(f"Archive write verification failed: {archive_file}")

        ids = [r["id"] for r in rows if r.get("id") is not None]
        if ids:
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            placeholders = ",".join("?" for _ in ids)
            cur.execute(f"DELETE FROM positions WHERE id IN ({placeholders})", ids)
            deleted = cur.rowcount
            conn.commit()
            result["deleted_count"] = deleted
        result["archived_path"] = str(archive_file)
        return result
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Inventory, archive, and optionally remove LEGACY/unattributed rows from positions."
    )
    parser.add_argument("--db", type=Path, default=Path("trading.db"), help="Path to SQLite database (default: trading.db)")
    parser.add_argument("--dry-run", action="store_true", default=True, help="Read-only inventory (default)")
    parser.add_argument("--apply", action="store_true", help="Export JSON archive then delete matched rows")
    parser.add_argument("--backup-dir", type=Path, default=None, help="Directory for JSON archive (required with --apply)")
    args = parser.parse_args(argv)

    try:
        res = archive_legacy_positions(args.db, apply=bool(args.apply), backup_dir=args.backup_dir)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
