"""OKX exchange client via ccxt (with immutable-key client cache and strict sim/live isolation)."""

import hashlib
import logging
from threading import Lock, local
import urllib3
import ccxt
from app.config import decrypt_value
from app.exceptions import ExchangeConnectionError, MarketDataError, redact_sensitive
from app.models import SessionLocal, SystemConfig

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
logger = logging.getLogger(__name__)
_fetch_positions_scope_tls = local()


def clear_last_fetched_positions_scope() -> None:
    _fetch_positions_scope_tls.scope = None


def consume_last_fetched_positions_scope() -> tuple[str, str, str] | None:
    scope = getattr(_fetch_positions_scope_tls, "scope", None)
    _fetch_positions_scope_tls.scope = None
    return scope


def _is_pos_side_error(error: Exception) -> bool:
    message = str(error)
    return "Parameter posSide error" in message or '"sCode":"51000"' in message


def _load_okx_config(simulated: bool | None = None) -> dict:
    """Load OKX credentials from DB (encrypted). Strictly isolates demo vs live."""
    db = SessionLocal()
    try:
        cfg = db.query(SystemConfig).first()
        if not cfg:
            return {}

        use_sim = bool(cfg.okx_simulated) if simulated is None else bool(simulated)
        if use_sim:
            # 严格隔离模拟盘与实盘凭据，禁止回退到实盘密钥
            api_key = decrypt_value(cfg.okx_sim_api_key_enc)
            secret = decrypt_value(cfg.okx_sim_secret_key_enc)
            password = decrypt_value(cfg.okx_sim_passphrase_enc)
        else:
            api_key = decrypt_value(cfg.okx_api_key_enc)
            secret = decrypt_value(cfg.okx_secret_key_enc)
            password = decrypt_value(cfg.okx_passphrase_enc)

        return {
            "api_key": api_key,
            "secret": secret,
            "password": password,
            "simulated": use_sim,
            "proxy": cfg.okx_proxy or "",
        }
    finally:
        db.close()


# 按 (simulated, account_fingerprint, config_version) 严格隔离缓存，绝不原地修改已创建的客户端凭据或请求头
_exchange_cache_lock = Lock()
_exchange_cache: dict[tuple[bool, str, str], ccxt.okx] = {}


def invalidate_exchange_cache() -> int:
    """Safely invalidate and close all cached OKX ccxt clients."""
    with _exchange_cache_lock:
        clients = list(_exchange_cache.values())
        _exchange_cache.clear()
    for client in clients:
        try:
            client.session.close()
        except Exception:
            pass
    return len(clients)


def get_exchange(load_markets: bool = True, simulated: bool | None = None) -> ccxt.okx:
    """Create or reuse an OKX exchange instance isolated by (environment, account, config_version)."""
    creds = _load_okx_config(simulated=simulated)
    use_sim = bool(creds.get("simulated", True))
    api_key = creds.get("api_key", "")
    secret = creds.get("secret", "")
    password = creds.get("password", "")
    proxy = creds.get("proxy", "")

    acct_fp = hashlib.sha256(f"okx:{'demo' if use_sim else 'live'}:{api_key}".encode("utf-8")).hexdigest()[:16]
    cfg_ver = hashlib.sha256(f"{use_sim}|{api_key}|{secret}|{password}|{proxy}".encode("utf-8")).hexdigest()[:16]
    cache_key = (use_sim, acct_fp, cfg_ver)

    if load_markets:
        with _exchange_cache_lock:
            cached = _exchange_cache.get(cache_key)
            if cached is not None:
                return cached

    options = {"defaultType": "swap"}
    headers = {}
    if use_sim:
        headers["x-simulated-trading"] = "1"

    config = {
        "apiKey": api_key,
        "secret": secret,
        "password": password,
        "options": options,
        "headers": headers,
        "enableRateLimit": True,
    }

    from app.execution.context import compute_account_id
    env_name = "demo" if use_sim else "live"
    exchange_scope = ("okx", env_name, compute_account_id("okx", env_name, api_key))

    exchange = ccxt.okx(config)
    exchange._jx_scope = exchange_scope
    # 跳过私有 currencies 端点，避免无 API Key 时 load_markets 失败
    exchange.has["fetchCurrencies"] = False

    # 通过底层 requests.Session 设置代理，绕过 ccxt 自身代理冲突问题
    if proxy:
        exchange.session.proxies = {
            "http": proxy,
            "https": proxy,
        }
        # 代理不应关闭 TLS 证书校验
        exchange.session.verify = True

    if not load_markets:
        return exchange

    # 只加载 SWAP 市场，避免 ccxt 解析 SPOT 市场时的 NoneType bug
    try:
        resp = exchange.publicGetPublicInstruments({"instType": "SWAP"})
        raw_markets = resp.get("data", [])
        parsed = []
        for item in raw_markets:
            try:
                parsed.append(exchange.parse_market(item))
            except Exception:
                continue
        exchange.set_markets(parsed)
        logger.info(f"Loaded {len(parsed)} SWAP markets")
    except Exception as e:
        logger.error(f"Failed to load SWAP markets: {redact_sensitive(e)}")
        return exchange

    with _exchange_cache_lock:
        existing = _exchange_cache.get(cache_key)
        if existing is not None:
            try:
                exchange.session.close()
            except Exception:
                pass
            return existing
        _exchange_cache[cache_key] = exchange
        return exchange


def _get_public_exchange() -> ccxt.okx:
    """Create a lightweight public-only OKX client (no private API keys required)."""
    proxy = ""
    db = SessionLocal()
    try:
        cfg = db.query(SystemConfig).first()
        if cfg and cfg.okx_proxy:
            proxy = cfg.okx_proxy
    finally:
        db.close()

    exchange = ccxt.okx({"options": {"defaultType": "swap"}, "enableRateLimit": True})
    exchange.has["fetchCurrencies"] = False
    if proxy:
        exchange.session.proxies = {"http": proxy, "https": proxy}
        exchange.session.verify = True
    return exchange


def fetch_public_ohlcv(symbol: str, timeframe: str = "15m", limit: int = 200, since: int | None = None) -> list:
    """Fetch public OHLCV candles without requiring private trading credentials."""
    try:
        exchange = _get_public_exchange()
        return exchange.fetch_ohlcv(symbol, timeframe=timeframe, since=since, limit=limit)
    except Exception as e:
        logger.error(f"Failed to fetch public OHLCV for {symbol}: {e}")
        return []


def fetch_ohlcv(symbol: str, timeframe: str = "15m", limit: int = 20) -> list:
    """Fetch OHLCV candles. Returns list of [timestamp, open, high, low, close, volume]."""
    try:
        exchange = get_exchange()
        candles = exchange.fetch_ohlcv(symbol, timeframe=timeframe, limit=limit)
        return candles
    except Exception as e:
        logger.warning(f"Authenticated OHLCV fetch failed for {symbol}, trying public endpoint: {e}")
        return fetch_public_ohlcv(symbol, timeframe=timeframe, limit=limit)


def fetch_ticker(symbol: str) -> dict:
    """Fetch current ticker info (Fail Closed: raises MarketDataError on failure)."""
    try:
        exchange = get_exchange()
        ticker = exchange.fetch_ticker(symbol)
        if not isinstance(ticker, dict) or not ticker:
            raise MarketDataError(f"行情返回为空: {symbol}")
        return ticker
    except MarketDataError:
        raise
    except Exception as e:
        logger.error(f"Failed to fetch ticker for {symbol}: {redact_sensitive(e)}")
        raise MarketDataError(f"获取 {symbol} 行情失败: {redact_sensitive(e)}") from None


def fetch_balance() -> dict:
    """Fetch account balance"""
    from app.runtime_status import record
    from app.exchange_errors import explain
    try:
        exchange = get_exchange()
        balance = exchange.fetch_balance({"type": "swap"})
        if not balance:
            raise RuntimeError("账户返回为空")
        record('balance', True)
        return balance
    except Exception as error:
        record('balance', False, explain(error))
        return {}


def fetch_positions() -> list:
    """Fetch all open positions"""
    from app.exchange_errors import explain
    try:
        exchange = get_exchange()
        _fetch_positions_scope_tls.scope = getattr(exchange, "_jx_scope", None)
        positions = exchange.fetch_positions()
        if not isinstance(positions, list):
            raise RuntimeError("持仓返回格式错误")
        return [p for p in positions if p.get("contracts", 0) and float(p["contracts"]) > 0]
    except Exception as error:
        raise RuntimeError(explain(error)) from None


def fetch_position_tpsl(symbol: str, side: str) -> tuple[float | None, float | None]:
    """Fetch current TP/SL prices for a specific position from OKX algo orders.
    Returns (tp_price, sl_price) or (None, None) if not found.
    """
    try:
        exchange = get_exchange(load_markets=False)
        # Fetch pending algo orders (TP/SL orders)
        resp = exchange.privateGetTradePendingAlgoOrders({
            "instType": "SWAP",
            "instId": symbol,
            "ordType": "conditional",
        })
        data = resp.get("data", []) or []

        # Match by symbol and position side
        tp_price = None
        sl_price = None
        for order in data:
            order_side = order.get("posSide", "")
            if order_side.lower() != side.lower():
                continue

            # Check if this is TP or SL based on tpTriggerPx/slTriggerPx
            if order.get("tpTriggerPx"):
                tp_price = float(order.get("tpTriggerPx", 0))
            if order.get("slTriggerPx"):
                sl_price = float(order.get("slTriggerPx", 0))

        return tp_price, sl_price
    except Exception as e:
        logger.debug(f"Failed to fetch TP/SL for {symbol} {side}: {e}")
        return None, None


def set_leverage(symbol: str, leverage: int, side: str = "long"):
    """Set leverage for a symbol"""
    try:
        exchange = get_exchange()
        exchange.set_leverage(leverage, symbol, params={"mgnMode": "isolated", "posSide": side})
    except Exception as e:
        if _is_pos_side_error(e):
            try:
                exchange = get_exchange()
                exchange.set_leverage(leverage, symbol, params={"mgnMode": "isolated"})
                return
            except Exception as e2:
                logger.warning(f"Set leverage for {symbol} failed in net mode fallback: {e2}")
                return
        logger.warning(f"Set leverage for {symbol} {side} failed (may already be set): {e}")


def fetch_open_orders(symbol: str) -> list:
    """Fetch pending open orders for a symbol (Fail Closed: raises on error, never fakes [])."""
    try:
        exchange = get_exchange()
        orders = exchange.fetch_open_orders(symbol)
        if not isinstance(orders, list):
            raise ExchangeConnectionError(f"挂单返回格式错误: {symbol}")
        return orders
    except ExchangeConnectionError:
        raise
    except Exception as e:
        logger.error(f"Failed to fetch open orders for {symbol}: {redact_sensitive(e)}")
        raise ExchangeConnectionError(f"获取 {symbol} 未成交挂单失败: {redact_sensitive(e)}") from None


def cancel_position_tpsl(symbol: str, side: str) -> int:
    """Cancel pending conditional/OCO TP/SL algo orders for a symbol and side. Returns canceled count."""
    canceled = 0
    try:
        exchange = get_exchange(load_markets=False)
        to_cancel = []
        for ord_type in ("conditional", "oco"):
            try:
                resp = exchange.privateGetTradePendingAlgoOrders({
                    "instType": "SWAP",
                    "instId": symbol,
                    "ordType": ord_type,
                })
                for order in resp.get("data", []) or []:
                    pos_side = str(order.get("posSide", "")).lower()
                    if pos_side and pos_side != side.lower():
                        continue
                    algo_id = order.get("algoId")
                    if algo_id:
                        to_cancel.append({"algoId": str(algo_id), "instId": symbol})
            except Exception as inner:
                logger.debug(f"Query pending {ord_type} algo orders failed for {symbol}: {inner}")
        if to_cancel:
            exchange.privatePostTradeCancelAlgos(to_cancel)
            canceled = len(to_cancel)
            logger.info(f"Canceled {canceled} stale TP/SL algo orders for {symbol} {side}")
    except Exception as e:
        logger.warning(f"Failed to cancel TP/SL algo orders for {symbol} {side}: {e}")
    return canceled


def place_order(symbol: str, side: str, amount: float, leverage: int, client_order_id: str = "") -> dict:
    """
    Place a market order for perpetual swap.
    side: 'long' or 'short'
    Returns order dict from ccxt.
    """
    exchange = get_exchange()

    # Set leverage for both sides
    set_leverage(symbol, leverage, "long")
    set_leverage(symbol, leverage, "short")

    # Map side to ccxt params
    if side == "long":
        order_side = "buy"
        pos_side = "long"
    else:
        order_side = "sell"
        pos_side = "short"

    params = {
        "tdMode": "isolated",
        "posSide": pos_side,
    }
    if client_order_id:
        params["clOrdId"] = client_order_id

    try:
        order = exchange.create_market_order(symbol, order_side, amount, params=params)
    except Exception as e:
        if not _is_pos_side_error(e):
            raise
        logger.warning(f"Place order fallback to net mode for {symbol}: {e}")
        fallback_params = {"tdMode": "isolated"}
        if client_order_id:
            fallback_params["clOrdId"] = client_order_id
        order = exchange.create_market_order(
            symbol,
            order_side,
            amount,
            params=fallback_params,
        )
    logger.info(f"Order placed: {symbol} {side} amount={amount} -> {order.get('id')}")
    return order


def close_position(symbol: str, side: str, amount: float, client_order_id: str = "") -> dict:
    """
    Close a position by placing a counter order.
    side: 'long' or 'short' (the position side to close)
    """
    exchange = get_exchange()

    if side == "long":
        order_side = "sell"
        pos_side = "long"
    else:
        order_side = "buy"
        pos_side = "short"

    params = {
        "tdMode": "isolated",
        "posSide": pos_side,
    }
    if client_order_id:
        params["clOrdId"] = client_order_id

    try:
        order = exchange.create_market_order(symbol, order_side, amount, params=params)
    except Exception as e:
        if not _is_pos_side_error(e):
            raise
        logger.warning(f"Close position fallback to net mode for {symbol}: {e}")
        fallback_params = {"tdMode": "isolated", "reduceOnly": True}
        if client_order_id:
            fallback_params["clOrdId"] = client_order_id
        order = exchange.create_market_order(
            symbol,
            order_side,
            amount,
            params=fallback_params,
        )
    logger.info(f"Close position: {symbol} {side} amount={amount} -> {order.get('id')}")
    return order


def place_tp_sl(symbol: str, side: str, size: float, tp_price: float, sl_price: float) -> dict:
    """
    Place take-profit and stop-loss orders (OKX algo order).
    Returns dict with tp_order_id and sl_order_id.
    """
    exchange = get_exchange()
    result = {"tp_order_id": "", "sl_order_id": ""}

    pos_side = side  # "long" or "short"

    # Take Profit
    try:
        if side == "long":
            tp_side = "sell"
        else:
            tp_side = "buy"
        tp_order = exchange.create_order(
            symbol, "market", tp_side, size,
            params={
                "tdMode": "isolated",
                "posSide": pos_side,
                "ordType": "conditional",
                "tpTriggerPx": str(tp_price),
                "tpOrdPx": "-1",  # market price
                "triggerPxType": "last",
            }
        )
        result["tp_order_id"] = tp_order.get("id", "")
    except Exception as e:
        logger.error(f"TP order failed for {symbol}: {e}")
        # Fallback: use ccxt's native TP/SL if available
        try:
            tp_params = {
                "tdMode": "isolated",
                "tpTriggerPx": str(tp_price),
                "tpOrdPx": "-1",
            }
            if not _is_pos_side_error(e):
                tp_params["posSide"] = pos_side
            if side == "long":
                tp_order = exchange.create_order(symbol, "market", "sell", size, params=tp_params)
            else:
                tp_order = exchange.create_order(symbol, "market", "buy", size, params=tp_params)
            result["tp_order_id"] = tp_order.get("id", "")
        except Exception as e2:
            logger.error(f"TP order fallback also failed: {e2}")

    # Stop Loss
    try:
        if side == "long":
            sl_side = "sell"
        else:
            sl_side = "buy"
        sl_order = exchange.create_order(
            symbol, "market", sl_side, size,
            params={
                "tdMode": "isolated",
                "posSide": pos_side,
                "ordType": "conditional",
                "slTriggerPx": str(sl_price),
                "slOrdPx": "-1",
                "triggerPxType": "last",
            }
        )
        result["sl_order_id"] = sl_order.get("id", "")
    except Exception as e:
        logger.error(f"SL order failed for {symbol}: {e}")
        if _is_pos_side_error(e):
            try:
                sl_params = {
                    "tdMode": "isolated",
                    "ordType": "conditional",
                    "slTriggerPx": str(sl_price),
                    "slOrdPx": "-1",
                    "triggerPxType": "last",
                }
                if side == "long":
                    sl_order = exchange.create_order(symbol, "market", "sell", size, params=sl_params)
                else:
                    sl_order = exchange.create_order(symbol, "market", "buy", size, params=sl_params)
                result["sl_order_id"] = sl_order.get("id", "")
            except Exception as e2:
                logger.error(f"SL order fallback also failed: {e2}")

    return result


# ──────────── 涨幅榜扫描 ────────────

def fetch_top_gainers(top_n: int = 10, min_volume_usdt: float = 500_000,
                      exclude_symbols: list | None = None) -> list[dict] | None:
    """
    扫描 OKX SWAP 市场 1 小时涨幅榜。
    返回按涨幅降序排列的 top_n 个币种信息:
    [{"symbol": "XXX-USDT-SWAP", "price": ..., "change_pct_1h": ..., "volume_24h": ...}, ...]

    Args:
        top_n: 返回前 N 个涨幅最大的
        min_volume_usdt: 最低 24h 成交额（USDT），过滤低流动性山寨币
        exclude_symbols: 排除的交易对列表（如 BTC/ETH 等主流币）
    """
    if exclude_symbols is None:
        exclude_symbols = []

    exchange = get_exchange(load_markets=False)
    ticker_rows: list[dict] | None = None
    request_url = "https://www.okx.com/api/v5/market/tickers"
    last_error = None

    for attempt in range(1, 4):
        try:
            response = exchange.session.get(
                request_url,
                params={"instType": "SWAP"},
                headers=exchange.headers,
                timeout=10,
            )
            response.raise_for_status()
            payload = response.json()
            code = payload.get("code")
            if code not in (None, 0, "0"):
                raise RuntimeError(f"OKX返回错误 code={code} msg={payload.get('msg', '')}")
            ticker_rows = payload.get("data", []) or []
            break
        except Exception as error:
            last_error = error
            logger.warning(f"Fetch SWAP tickers attempt {attempt}/3 failed: {error}")

    if ticker_rows is None:
        logger.error(f"Failed to fetch tickers for gainers scan after 3 attempts: {last_error}")
        return None

    results = []
    for t in ticker_rows:
        symbol = t.get("instId", "")

        # 只看 USDT 永续合约
        if not symbol.endswith("-USDT-SWAP") and not symbol.endswith("/USDT:USDT"):
            continue
        if symbol in exclude_symbols:
            continue

        # 规范化 symbol 名称为 OKX 格式
        # ccxt 可能返回 "BTC/USDT:USDT"，需要转为 "BTC-USDT-SWAP"
        normalized = symbol
        if "/" in symbol:
            base = symbol.split("/")[0]
            normalized = f"{base}-USDT-SWAP"
        if normalized in exclude_symbols:
            continue

        open_price = t.get("open24h") or t.get("open")
        last_price = t.get("last")
        quote_volume = t.get("volCcy24h") or t.get("quoteVolume") or 0

        open_price = float(open_price) if open_price is not None else 0
        last_price = float(last_price) if last_price is not None else 0
        quote_volume = float(quote_volume) if quote_volume is not None else 0

        if not open_price or not last_price or open_price <= 0:
            continue

        # 过滤低流动性
        if quote_volume < min_volume_usdt:
            continue

        change_pct = ((last_price - open_price) / open_price) * 100

        # 只要涨的（> 1%才有意义）
        if change_pct < 1.0:
            continue

        results.append({
            "symbol": normalized,
            "price": last_price,
            "change_pct_24h": round(change_pct, 2),
            "change_pct_1h": round(change_pct, 2),  # 兼容旧字段名，实际口径为 24h 涨跌幅
            "volume_24h": round(quote_volume, 2),
        })

    # 按涨幅降序排列
    results.sort(key=lambda x: x["change_pct_1h"], reverse=True)
    return results[:top_n]
