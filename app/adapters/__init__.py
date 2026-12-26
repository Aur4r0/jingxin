"""Unified multi-exchange adapter package (P0-01 & P0-02)."""

from app.adapters.base import ExchangeAdapter, MarketSpecs
from app.adapters.factory import (
    get_adapter,
    invalidate_adapter_cache,
    register_adapter_factory_override,
    clear_adapter_factory_overrides,
)

__all__ = [
    "ExchangeAdapter",
    "MarketSpecs",
    "get_adapter",
    "invalidate_adapter_cache",
    "register_adapter_factory_override",
    "clear_adapter_factory_overrides",
]
