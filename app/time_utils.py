"""Unified UTC time helpers avoiding deprecated datetime.utcnow()."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone


def utc_now() -> datetime:
    """Return timezone-aware current UTC datetime."""
    return datetime.now(timezone.utc)


def utc_now_naive() -> datetime:
    """Return naive UTC datetime for backward-compatible SQLite DateTime columns."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def to_utc_naive(dt: datetime | None) -> datetime | None:
    """Normalize either aware or naive datetime into naive UTC."""
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def utc_day_start_naive(now: datetime | None = None) -> datetime:
    """Return naive UTC start-of-day (00:00:00) for daily risk cutoffs."""
    base = to_utc_naive(now) or utc_now_naive()
    return base.replace(hour=0, minute=0, second=0, microsecond=0)


def to_beijing_str(dt: datetime | None, fmt: str = "%Y-%m-%d %H:%M") -> str:
    """Format a UTC datetime as UTC+8 (Beijing) string."""
    naive = to_utc_naive(dt)
    if naive is None:
        return "—"
    return (naive + timedelta(hours=8)).strftime(fmt)


def to_utc_iso(dt: datetime | None) -> str:
    """Format a UTC datetime as ISO-8601 string with Z suffix."""
    naive = to_utc_naive(dt)
    if naive is None:
        return ""
    return naive.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
