"""Isolated, immutable-key adapter cache and factory (P0-01 & P0-02)."""

from __future__ import annotations

from threading import Lock
from typing import Callable

from app.adapters.base import ExchangeAdapter
from app.adapters.binance import BinanceAdapter
from app.adapters.bybit import BybitAdapter
from app.adapters.okx import OKXAdapter
from app.exceptions import ConfigurationError
from app.execution.context import ExecutionContext, VenueCredentials

AdapterBuilder = Callable[[ExecutionContext, VenueCredentials, bool], ExchangeAdapter]

_ADAPTER_CLASSES: dict[str, type[ExchangeAdapter]] = {
    "okx": OKXAdapter,
    "binance": BinanceAdapter,
    "bybit": BybitAdapter,
}

_cache_lock = Lock()
# Cache key: (exchange, environment, account_id, config_version, public_only)
# Credentials and headers are NEVER mutated in place; any credential/env/proxy change
# produces a new config_version and therefore a new isolated adapter instance.
_adapter_cache: dict[tuple[str, str, str, str, bool], ExchangeAdapter] = {}
_factory_overrides: dict[str, AdapterBuilder] = {}


def register_adapter_factory_override(exchange: str, builder: AdapterBuilder) -> None:
    """Register a test/fake adapter builder for a specific exchange."""
    with _cache_lock:
        _factory_overrides[exchange.strip().lower()] = builder


def clear_adapter_factory_overrides() -> None:
    with _cache_lock:
        _factory_overrides.clear()


def get_adapter(
    context: ExecutionContext,
    creds: VenueCredentials,
    *,
    public_only: bool = False,
) -> ExchangeAdapter:
    """Return an ExchangeAdapter isolated by (exchange, environment, account_id, config_version)."""
    ex = context.exchange.strip().lower()
    if ex not in _ADAPTER_CLASSES:
        raise ConfigurationError(f"未知交易所，禁止进入交易流程: {context.exchange!r}")
    if creds.exchange != ex or creds.environment != context.environment:
        raise ConfigurationError(
            f"执行上下文与凭据不匹配: ctx=({ex},{context.environment}) vs creds=({creds.exchange},{creds.environment})"
        )

    cache_key = (ex, context.environment, context.account_id, context.config_version, bool(public_only))
    with _cache_lock:
        override = _factory_overrides.get(ex)
        if override is not None:
            return override(context, creds, public_only)
        existing = _adapter_cache.get(cache_key)
        if existing is not None:
            return existing

    adapter_cls = _ADAPTER_CLASSES[ex]
    adapter = adapter_cls(context, creds, public_only=public_only)

    with _cache_lock:
        # Another thread may have populated the exact same immutable key concurrently.
        existing = _adapter_cache.get(cache_key)
        if existing is not None:
            adapter.close()
            return existing
        _adapter_cache[cache_key] = adapter
        return adapter


def invalidate_adapter_cache(
    *,
    exchange: str | None = None,
    environment: str | None = None,
    account_id: str | None = None,
) -> int:
    """Safely remove matching cached adapters and close their HTTP sessions."""
    ex_filter = exchange.strip().lower() if exchange else None
    env_filter = environment.strip().lower() if environment else None
    removed: list[ExchangeAdapter] = []

    with _cache_lock:
        keys_to_drop = [
            k for k in _adapter_cache
            if (ex_filter is None or k[0] == ex_filter)
            and (env_filter is None or k[1] == env_filter)
            and (account_id is None or k[2] == account_id)
        ]
        for k in keys_to_drop:
            removed.append(_adapter_cache.pop(k))

    for adapter in removed:
        try:
            adapter.close()
        except Exception:
            pass
    return len(removed)
