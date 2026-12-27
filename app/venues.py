"""Unified multi-exchange adapter facade (OKX, Binance USDT-M, Bybit Linear Perpetual).

All operations delegate to the isolated ExchangeAdapter layer in app.adapters.*
with strict exchange and demo/live environment isolation.
"""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Any

from app.adapters.base import to_ccxt_swap_symbol
from app.adapters.factory import get_adapter
from app.config import decrypt_value
from app.decimal_utils import to_decimal
from app.execution.context import (
    VALID_EXCHANGES as VALID_VENUES,
    build_execution_context,
    normalize_exchange as _normalize_ex,
)
from app.models import SessionLocal, SystemConfig

logger = logging.getLogger(__name__)


def normalize_exchange(exchange: str | None) -> str:
    ex = str(exchange or "okx").strip().lower()
    if ex not in VALID_VENUES:
        raise ValueError(f"不支持的交易所: {ex}（支持 okx / binance / bybit）")
    return ex


def to_ccxt_symbol(exchange: str, symbol: str) -> str:
    """Convert BTC-USDT-SWAP (or BTC/USDT:USDT) into the exchange's ccxt swap symbol."""
    return to_ccxt_swap_symbol(symbol)


def _load_venue_creds(exchange: str, simulated: bool | None = None) -> dict[str, Any]:
    """Load strictly isolated credentials for Binance or Bybit."""
    db = SessionLocal()
    try:
        cfg = db.query(SystemConfig).first()
        if not cfg:
            return {"api_key": "", "secret": "", "simulated": True, "proxy": ""}
        use_sim = bool(cfg.okx_simulated) if simulated is None else bool(simulated)
        prefix = f"{exchange}_{'sim' if use_sim else 'live'}"
        api_key = decrypt_value(getattr(cfg, f"{prefix}_api_key_enc", "") or "")
        secret = decrypt_value(getattr(cfg, f"{prefix}_secret_key_enc", "") or "")
        proxy = getattr(cfg, f"{exchange}_proxy", "") or ""
        return {"api_key": api_key, "secret": secret, "simulated": use_sim, "proxy": proxy}
    finally:
        db.close()


def _resolve_venue_adapter(exchange: str, *, public_only: bool = False, simulated: bool | None = None):
    ex = _normalize_ex(exchange)
    db = SessionLocal()
    try:
        cfg = db.query(SystemConfig).first()
        use_sim = True if cfg is None else (bool(cfg.okx_simulated) if simulated is None else bool(simulated))
        env = "demo" if use_sim else "live"
        ctx, creds = build_execution_context(cfg, exchange=ex, environment=env)
        return get_adapter(ctx, creds, public_only=public_only)
    finally:
        db.close()


def fetch_public_ohlcv_venue(
    exchange: str,
    symbol: str,
    timeframe: str = "15m",
    limit: int = 200,
    since: int | None = None,
) -> list:
    ex = normalize_exchange(exchange)
    if ex == "okx":
        from app.exchange import fetch_public_ohlcv
        return fetch_public_ohlcv(symbol, timeframe=timeframe, limit=limit, since=since)
    adapter = _resolve_venue_adapter(ex, public_only=True, simulated=True)
    return adapter.fetch_ohlcv(symbol, timeframe=timeframe, limit=limit, since=since)


def fetch_balance_venue(exchange: str, simulated: bool | None = None) -> dict:
    ex = normalize_exchange(exchange)
    adapter = _resolve_venue_adapter(ex, public_only=False, simulated=simulated)
    return adapter.fetch_balance()


def fetch_positions_venue(exchange: str, simulated: bool | None = None) -> list:
    ex = normalize_exchange(exchange)
    adapter = _resolve_venue_adapter(ex, public_only=False, simulated=simulated)
    return adapter.fetch_positions()


def fetch_open_orders_venue(exchange: str, symbol: str | None = None, simulated: bool | None = None) -> list:
    ex = normalize_exchange(exchange)
    adapter = _resolve_venue_adapter(ex, public_only=False, simulated=simulated)
    return adapter.fetch_open_orders(symbol)


def place_order_venue(
    exchange: str,
    symbol: str,
    side: str,
    amount: float | Decimal,
    leverage: int,
    client_order_id: str = "",
    simulated: bool | None = None,
) -> dict:
    ex = normalize_exchange(exchange)
    adapter = _resolve_venue_adapter(ex, public_only=False, simulated=simulated)
    return adapter.place_order(
        symbol, side, to_decimal(amount), leverage, client_order_id=client_order_id
    )


def close_position_venue(
    exchange: str,
    symbol: str,
    side: str,
    amount: float | Decimal,
    client_order_id: str = "",
    simulated: bool | None = None,
) -> dict:
    ex = normalize_exchange(exchange)
    adapter = _resolve_venue_adapter(ex, public_only=False, simulated=simulated)
    return adapter.close_position(
        symbol, side, to_decimal(amount), client_order_id=client_order_id
    )


def place_tp_sl_venue(
    exchange: str,
    symbol: str,
    side: str,
    size: float | Decimal,
    tp_price: float | Decimal,
    sl_price: float | Decimal,
    simulated: bool | None = None,
) -> dict:
    ex = normalize_exchange(exchange)
    adapter = _resolve_venue_adapter(ex, public_only=False, simulated=simulated)
    return adapter.place_tp_sl(
        symbol, side, to_decimal(size), to_decimal(tp_price), to_decimal(sl_price)
    )


def cancel_position_tpsl_venue(
    exchange: str,
    symbol: str,
    side: str,
    simulated: bool | None = None,
) -> int:
    ex = normalize_exchange(exchange)
    adapter = _resolve_venue_adapter(ex, public_only=False, simulated=simulated)
    return adapter.cancel_position_tpsl(symbol, side)


def test_venue_connection(exchange: str, simulated: bool = True) -> dict[str, Any]:
    """Read-only connection test for OKX, Binance, or Bybit in sim or live mode."""
    ex = normalize_exchange(exchange)
    mode_label = "模拟盘" if simulated else "实盘"
    env = "demo" if simulated else "live"

    db = SessionLocal()
    try:
        cfg = db.query(SystemConfig).first()
        ctx, creds = build_execution_context(cfg, exchange=ex, environment=env)
    finally:
        db.close()

    if not creds.is_complete:
        raise ValueError(f"{ex.upper()} {mode_label} 缺少完整 API 凭据，请先保存配置（严禁跨环境回退）")

    adapter = get_adapter(ctx, creds, public_only=False)
    balance = adapter.fetch_balance()
    if ex == "okx":
        from app.engine import _extract_usdt_balance
        equity, available = _extract_usdt_balance(balance)
    else:
        equity = float((balance.get("total") or {}).get("USDT") or 0.0)
        available = float((balance.get("free") or {}).get("USDT") or 0.0)

    return {
        "ok": True,
        "exchange": ex,
        "environment": env,
        "mode": mode_label,
        "equity": round(equity, 2),
        "available": round(available, 2),
        "message": f"{ex.upper()} {mode_label} 连接成功，USDT 权益 {equity:.2f}，可用 {available:.2f}",
    }
