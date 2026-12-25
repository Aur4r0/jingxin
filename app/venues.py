"""Unified multi-exchange adapter (OKX, Binance USDT-M, Bybit Linear Perpetual).

Design principles (fixing PointPivot's dual-stack issues):
- OKX routes directly to app.exchange (single client cache, zero duplication).
- Binance and Bybit use isolated, clean ccxt swap clients with strict demo/live separation.
- Demo mode NEVER falls back to live credentials on any exchange.
- Public OHLCV fetching never requires private API keys.
"""

from __future__ import annotations

import logging
import re
from typing import Any

import ccxt

from app.config import decrypt_value
from app.models import SessionLocal, SystemConfig

logger = logging.getLogger(__name__)

VALID_VENUES = ("okx", "binance", "bybit")


def normalize_exchange(exchange: str | None) -> str:
    ex = str(exchange or "okx").strip().lower()
    if ex not in VALID_VENUES:
        raise ValueError(f"不支持的交易所: {ex}（支持 okx / binance / bybit）")
    return ex


def to_ccxt_symbol(exchange: str, symbol: str) -> str:
    """Convert BTC-USDT-SWAP (or BTC/USDT:USDT) into the exchange's ccxt swap symbol."""
    raw = str(symbol or "").strip().upper()
    m = re.fullmatch(r"([A-Z0-9]+)-USDT-SWAP", raw)
    if m:
        return f"{m[1]}/USDT:USDT"
    m2 = re.fullmatch(r"([A-Z0-9]+)/USDT:USDT", raw)
    if m2:
        return raw
    m3 = re.fullmatch(r"([A-Z0-9]+)USDT", raw)
    if m3:
        return f"{m3[1]}/USDT:USDT"
    return raw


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


def _build_ccxt_client(exchange: str, *, public_only: bool = False, simulated: bool | None = None):
    ex = normalize_exchange(exchange)
    creds = _load_venue_creds(ex, simulated=simulated)
    proxy = creds.get("proxy", "")

    if ex == "binance":
        cfg: dict[str, Any] = {
            "enableRateLimit": True,
            "options": {"defaultType": "future"},
        }
        if not public_only:
            cfg["apiKey"] = creds.get("api_key", "")
            cfg["secret"] = creds.get("secret", "")
        client = ccxt.binanceusdm(cfg)
        if not public_only and creds.get("simulated"):
            client.set_sandbox_mode(True)
    elif ex == "bybit":
        cfg = {
            "enableRateLimit": True,
            "options": {"defaultType": "linear"},
        }
        if not public_only:
            cfg["apiKey"] = creds.get("api_key", "")
            cfg["secret"] = creds.get("secret", "")
        client = ccxt.bybit(cfg)
        if not public_only and creds.get("simulated"):
            # Bybit demo/testnet mode
            client.enable_demo_trading(True) if hasattr(client, "enable_demo_trading") else client.set_sandbox_mode(True)
    else:
        raise ValueError(f"Unexpected venue {ex}")

    if proxy:
        client.session.proxies = {"http": proxy, "https": proxy}
        client.session.verify = True
    return client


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
    client = _build_ccxt_client(ex, public_only=True)
    ccxt_sym = to_ccxt_symbol(ex, symbol)
    return client.fetch_ohlcv(ccxt_sym, timeframe=timeframe, since=since, limit=limit)


def fetch_balance_venue(exchange: str, simulated: bool | None = None) -> dict:
    ex = normalize_exchange(exchange)
    if ex == "okx":
        from app.exchange import fetch_balance
        return fetch_balance()
    client = _build_ccxt_client(ex, public_only=False, simulated=simulated)
    return client.fetch_balance()


def fetch_positions_venue(exchange: str, simulated: bool | None = None) -> list:
    ex = normalize_exchange(exchange)
    if ex == "okx":
        from app.exchange import fetch_positions
        return fetch_positions()
    client = _build_ccxt_client(ex, public_only=False, simulated=simulated)
    positions = client.fetch_positions()
    return [p for p in (positions or []) if p.get("contracts") and abs(float(p["contracts"])) > 0]


def place_order_venue(
    exchange: str,
    symbol: str,
    side: str,
    amount: float,
    leverage: int,
    client_order_id: str = "",
    simulated: bool | None = None,
) -> dict:
    ex = normalize_exchange(exchange)
    if ex == "okx":
        from app.exchange import place_order
        return place_order(symbol, side, amount, leverage, client_order_id=client_order_id)

    client = _build_ccxt_client(ex, public_only=False, simulated=simulated)
    ccxt_sym = to_ccxt_symbol(ex, symbol)
    try:
        client.set_leverage(leverage, ccxt_sym)
    except Exception as exc:
        logger.warning(f"Set leverage on {ex} {ccxt_sym} warning: {exc}")

    order_side = "buy" if side == "long" else "sell"
    params: dict[str, Any] = {}
    if client_order_id:
        params["clientOrderId" if ex == "binance" else "orderLinkId"] = client_order_id
    return client.create_market_order(ccxt_sym, order_side, amount, params=params)


def close_position_venue(
    exchange: str,
    symbol: str,
    side: str,
    amount: float,
    client_order_id: str = "",
    simulated: bool | None = None,
) -> dict:
    ex = normalize_exchange(exchange)
    if ex == "okx":
        from app.exchange import close_position
        return close_position(symbol, side, amount, client_order_id=client_order_id)

    client = _build_ccxt_client(ex, public_only=False, simulated=simulated)
    ccxt_sym = to_ccxt_symbol(ex, symbol)
    order_side = "sell" if side == "long" else "buy"
    params: dict[str, Any] = {"reduceOnly": True}
    if client_order_id:
        params["clientOrderId" if ex == "binance" else "orderLinkId"] = client_order_id
    return client.create_market_order(ccxt_sym, order_side, amount, params=params)


def place_tp_sl_venue(
    exchange: str,
    symbol: str,
    side: str,
    size: float,
    tp_price: float,
    sl_price: float,
    simulated: bool | None = None,
) -> dict:
    ex = normalize_exchange(exchange)
    if ex == "okx":
        from app.exchange import place_tp_sl
        return place_tp_sl(symbol, side, size, tp_price, sl_price)

    client = _build_ccxt_client(ex, public_only=False, simulated=simulated)
    ccxt_sym = to_ccxt_symbol(ex, symbol)
    close_side = "sell" if side == "long" else "buy"
    res = {"tp_order_id": "", "sl_order_id": ""}

    if ex == "bybit":
        try:
            client.set_trading_stop(ccxt_sym, params={
                "takeProfit": str(tp_price),
                "stopLoss": str(sl_price),
                "tpslMode": "Full",
            })
            res["tp_order_id"] = "bybit-tpsl"
            res["sl_order_id"] = "bybit-tpsl"
        except Exception as exc:
            logger.error(f"Bybit TP/SL failed for {ccxt_sym}: {exc}")
        return res

    # Binance USDT-M conditional TP/SL
    try:
        tp_ord = client.create_order(
            ccxt_sym, "TAKE_PROFIT_MARKET", close_side, size,
            params={"stopPrice": str(tp_price), "reduceOnly": True},
        )
        res["tp_order_id"] = str(tp_ord.get("id", ""))
    except Exception as exc:
        logger.error(f"Binance TP order failed for {ccxt_sym}: {exc}")
    try:
        sl_ord = client.create_order(
            ccxt_sym, "STOP_MARKET", close_side, size,
            params={"stopPrice": str(sl_price), "reduceOnly": True},
        )
        res["sl_order_id"] = str(sl_ord.get("id", ""))
    except Exception as exc:
        logger.error(f"Binance SL order failed for {ccxt_sym}: {exc}")
    return res


def cancel_position_tpsl_venue(
    exchange: str,
    symbol: str,
    side: str,
    simulated: bool | None = None,
) -> int:
    ex = normalize_exchange(exchange)
    if ex == "okx":
        from app.exchange import cancel_position_tpsl
        return cancel_position_tpsl(symbol, side)
    try:
        client = _build_ccxt_client(ex, public_only=False, simulated=simulated)
        ccxt_sym = to_ccxt_symbol(ex, symbol)
        client.cancel_all_orders(ccxt_sym)
        return 1
    except Exception as exc:
        logger.warning(f"Cancel TP/SL on {ex} {symbol} warning: {exc}")
        return 0


def test_venue_connection(exchange: str, simulated: bool = True) -> dict[str, Any]:
    """Read-only connection test for OKX, Binance, or Bybit in sim or live mode."""
    ex = normalize_exchange(exchange)
    mode_label = "模拟盘" if simulated else "实盘"
    if ex == "okx":
        from app.exchange import get_exchange
        from app.engine import _extract_usdt_balance
        balance = get_exchange().fetch_balance({"type": "swap"})
        equity, available = _extract_usdt_balance(balance)
        return {
            "ok": True,
            "exchange": "okx",
            "mode": mode_label,
            "equity": round(equity, 2),
            "available": round(available, 2),
            "message": f"OKX {mode_label} 连接成功，权益 {equity:.2f} USDT",
        }

    creds = _load_venue_creds(ex, simulated=simulated)
    if not creds["api_key"] or not creds["secret"]:
        raise ValueError(f"{ex.upper()} {mode_label} 缺少 API Key 或 Secret Key，请先保存配置")

    client = _build_ccxt_client(ex, public_only=False, simulated=simulated)
    balance = client.fetch_balance()
    total_usdt = float((balance.get("total") or {}).get("USDT") or 0.0)
    free_usdt = float((balance.get("free") or {}).get("USDT") or 0.0)
    return {
        "ok": True,
        "exchange": ex,
        "mode": mode_label,
        "equity": round(total_usdt, 2),
        "available": round(free_usdt, 2),
        "message": f"{ex.upper()} {mode_label} 连接成功，USDT 权益 {total_usdt:.2f}，可用 {free_usdt:.2f}",
    }
