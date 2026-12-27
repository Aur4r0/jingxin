"""Unified domain exception hierarchy and sensitive data redaction."""

from __future__ import annotations

import re


class JingxinError(RuntimeError):
    """Base domain error for Jingxin trading workbench."""


class ExchangeConnectionError(JingxinError):
    """Network, timeout, rate-limit, or upstream exchange availability error."""


class ExchangeAuthenticationError(JingxinError):
    """Missing, invalid, or unauthorized exchange API credentials."""


class ExchangeUnsupportedCapabilityError(JingxinError):
    """Requested operation is not supported by the target exchange adapter."""


class MarketDataError(JingxinError):
    """Missing, stale, malformed, or insufficient market data."""


class RiskRejectedError(JingxinError):
    """Normal pre-trade risk check rejection (not a system malfunction)."""


class OrderSubmissionError(JingxinError):
    """Order submission definitely failed before or at exchange rejection."""


class OrderUnknownError(JingxinError):
    """Order submission outcome is uncertain (e.g. network timeout after send)."""


class ProtectionError(JingxinError):
    """Take-profit / stop-loss protection order failed or could not be confirmed."""


class ReconciliationError(JingxinError):
    """Local state and exchange state could not be reconciled."""


class ConfigurationError(JingxinError):
    """Invalid or missing system/strategy configuration."""


class EmergencyStopActiveError(RiskRejectedError):
    """New risk-increasing orders are blocked by persistent emergency stop."""


_SECRET_PATTERNS = (
    re.compile(r"(api[_-]?key|secret|passphrase|password|token|signature|authorization)\s*[=:]\s*['\"]?[^\s&'\",;]+", re.IGNORECASE),
    re.compile(r"(https?://)[^@\s/]+:[^@\s/]+@", re.IGNORECASE),
    re.compile(r"\bbot\d+:[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9]{16,}\b"),
)


def redact_sensitive(text: object) -> str:
    """Mask secrets, tokens, and proxy credentials from error/log text."""
    raw = str(text or "")
    for pat in _SECRET_PATTERNS:
        if pat.pattern.startswith("(https?://)"):
            raw = pat.sub(r"\1***:***@", raw)
        elif pat.pattern.startswith("(api"):
            raw = pat.sub(r"\1=***", raw)
        else:
            raw = pat.sub("***", raw)
    return raw


def mask_account_id(account_id: str | None) -> str:
    """Return a non-sensitive masked display identifier for an account."""
    val = str(account_id or "").strip()
    if not val or val in ("LEGACY", "UNKNOWN"):
        return val or "UNKNOWN"
    if len(val) <= 8:
        return val[:2] + "****"
    return f"{val[:6]}…{val[-4:]}"
