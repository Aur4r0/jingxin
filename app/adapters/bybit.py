"""Bybit linear perpetual swap adapter (P0-01, P0-02, P1-02)."""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Any

import ccxt

from app.adapters.base import (
    ExchangeAdapter,
    MarketSpecs,
    classify_ccxt_error,
    market_specs_from_ccxt,
    to_canonical_swap_symbol,
    to_ccxt_swap_symbol,
)
from app.decimal_utils import decimal_str, to_decimal
from app.exceptions import (
    ExchangeConnectionError,
    MarketDataError,
    OrderUnknownError,
    ProtectionError,
    redact_sensitive,
)
from app.execution.context import ExecutionContext, VenueCredentials

logger = logging.getLogger(__name__)


class BybitAdapter(ExchangeAdapter):
    exchange_name = "bybit"

    def __init__(self, context: ExecutionContext, creds: VenueCredentials, *, public_only: bool = False):
        super().__init__(context, creds, public_only=public_only)
        if not public_only:
            creds.require_complete()
        self._client = self._create_client()
        self._markets_loaded = False

    def _create_client(self) -> ccxt.bybit:
        cfg: dict[str, Any] = {
            "enableRateLimit": True,
            "timeout": 15000,
            "options": {"defaultType": "linear"},
        }
        if not self.public_only:
            cfg["apiKey"] = self.creds.api_key
            cfg["secret"] = self.creds.secret
        client = ccxt.bybit(cfg)
        if not self.public_only and self.context.is_demo:
            if hasattr(client, "enable_demo_trading"):
                client.enable_demo_trading(True)
            else:
                client.set_sandbox_mode(True)
        client.session.verify = True
        if self.creds.proxy:
            client.session.proxies = {"http": self.creds.proxy, "https": self.creds.proxy}
        return client

    @property
    def client(self) -> ccxt.bybit:
        return self._client

    def _ensure_markets(self) -> None:
        if self._markets_loaded:
            return
        try:
            self._client.load_markets()
            self._markets_loaded = True
        except Exception as exc:
            raise classify_ccxt_error(exc, operation="load_markets") from None

    def fetch_balance(self) -> dict[str, Any]:
        try:
            balance = self._client.fetch_balance()
            if not isinstance(balance, dict) or not balance:
                raise ExchangeConnectionError("Bybit 余额返回为空")
            return balance
        except ExchangeConnectionError:
            raise
        except Exception as exc:
            raise classify_ccxt_error(exc, operation="fetch_balance") from None

    def fetch_positions(self, symbol: str | None = None) -> list[dict[str, Any]]:
        try:
            symbols = [to_ccxt_swap_symbol(symbol)] if symbol else None
            positions = self._client.fetch_positions(symbols) if symbols else self._client.fetch_positions()
            if not isinstance(positions, list):
                raise ExchangeConnectionError("Bybit 持仓返回格式错误")
            return [p for p in positions if p.get("contracts") and abs(float(p["contracts"])) > 0]
        except ExchangeConnectionError:
            raise
        except Exception as exc:
            raise classify_ccxt_error(exc, operation="fetch_positions") from None

    def fetch_open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        try:
            ccxt_sym = to_ccxt_swap_symbol(symbol) if symbol else None
            orders = self._client.fetch_open_orders(ccxt_sym) if ccxt_sym else self._client.fetch_open_orders()
            if not isinstance(orders, list):
                raise ExchangeConnectionError("Bybit 挂单返回格式错误")
            return orders
        except ExchangeConnectionError:
            raise
        except Exception as exc:
            raise classify_ccxt_error(exc, operation="fetch_open_orders") from None

    def fetch_order(self, order_id: str, symbol: str, *, client_order_id: str = "") -> dict[str, Any]:
        try:
            ccxt_sym = to_ccxt_swap_symbol(symbol)
            params: dict[str, Any] = {"acknowledged": True}
            if client_order_id and not order_id:
                params["orderLinkId"] = client_order_id
            order = self._client.fetch_order(order_id or None, ccxt_sym, params=params)
            if not isinstance(order, dict):
                raise ExchangeConnectionError("Bybit 订单查询返回格式错误")
            return order
        except ExchangeConnectionError:
            raise
        except Exception as exc:
            raise classify_ccxt_error(exc, operation="fetch_order") from None

    def fetch_ticker(self, symbol: str) -> dict[str, Any]:
        try:
            ccxt_sym = to_ccxt_swap_symbol(symbol)
            ticker = self._client.fetch_ticker(ccxt_sym)
            if not isinstance(ticker, dict) or not ticker:
                raise MarketDataError(f"Bybit 行情返回为空: {ccxt_sym}")
            return ticker
        except MarketDataError:
            raise
        except Exception as exc:
            raise classify_ccxt_error(exc, operation="fetch_ticker") from None

    def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str = "15m",
        limit: int = 200,
        since: int | None = None,
    ) -> list[list[float]]:
        try:
            ccxt_sym = to_ccxt_swap_symbol(symbol)
            candles = self._client.fetch_ohlcv(ccxt_sym, timeframe=timeframe, since=since, limit=limit)
            if not isinstance(candles, list):
                raise MarketDataError(f"Bybit K 线返回格式错误: {ccxt_sym}")
            return candles
        except MarketDataError:
            raise
        except Exception as exc:
            raise classify_ccxt_error(exc, operation="fetch_ohlcv") from None

    def get_market_specs(self, symbol: str) -> MarketSpecs:
        self._ensure_markets()
        ccxt_sym = to_ccxt_swap_symbol(symbol)
        try:
            market = self._client.market(ccxt_sym)
        except Exception as exc:
            raise MarketDataError(f"Bybit 缺少合约规格 {ccxt_sym}: {redact_sensitive(exc)}") from None
        return market_specs_from_ccxt("bybit", to_canonical_swap_symbol(symbol), market)

    def set_leverage(self, symbol: str, leverage: int, side: str = "long") -> None:
        ccxt_sym = to_ccxt_swap_symbol(symbol)
        try:
            self._client.set_leverage(leverage, ccxt_sym)
        except Exception as exc:
            logger.warning("Bybit set_leverage warning on %s: %s", ccxt_sym, redact_sensitive(exc))

    def place_order(
        self,
        symbol: str,
        side: str,
        amount: Decimal,
        leverage: int,
        *,
        client_order_id: str = "",
        reduce_only: bool = False,
    ) -> dict[str, Any]:
        ccxt_sym = to_ccxt_swap_symbol(symbol)
        if not reduce_only:
            self.set_leverage(symbol, leverage, side)
        order_side = "buy" if side == "long" else "sell"
        params: dict[str, Any] = {}
        if client_order_id:
            params["orderLinkId"] = client_order_id[:36]
        if reduce_only:
            params["reduceOnly"] = True
        try:
            return self._client.create_market_order(ccxt_sym, order_side, float(amount), params=params)
        except Exception as exc:
            raise classify_ccxt_error(exc, operation="place_order") from None

    def close_position(
        self,
        symbol: str,
        side: str,
        amount: Decimal,
        *,
        client_order_id: str = "",
    ) -> dict[str, Any]:
        ccxt_sym = to_ccxt_swap_symbol(symbol)
        order_side = "sell" if side == "long" else "buy"
        params: dict[str, Any] = {"reduceOnly": True}
        if client_order_id:
            params["orderLinkId"] = client_order_id[:36]
        try:
            return self._client.create_market_order(ccxt_sym, order_side, float(amount), params=params)
        except Exception as exc:
            raise classify_ccxt_error(exc, operation="close_position") from None

    def _build_bybit_protection_params(
        self,
        *,
        side: str,
        leg: str,
        trigger_price: Decimal,
        client_order_id: str = "",
    ) -> dict[str, Any]:
        # Bybit linear conditional reduce-only stop order params with verifiable orderLinkId (v2.1.2-rc5)
        is_long = str(side or "").strip().lower() == "long"
        is_tp = leg == "tp"
        # triggerDirection: 1 = rises to triggerPrice, 2 = falls to triggerPrice
        trigger_dir = 1 if (is_long and is_tp) or ((not is_long) and (not is_tp)) else 2
        params: dict[str, Any] = {
            "reduceOnly": True,
            "triggerPrice": decimal_str(trigger_price),
            "triggerDirection": trigger_dir,
            "stopOrderType": "TakeProfit" if is_tp else "StopLoss",
        }
        if client_order_id:
            params["orderLinkId"] = client_order_id[:36]
        return params

    def place_tp_sl(
        self,
        symbol: str,
        side: str,
        size: Decimal,
        tp_price: Decimal,
        sl_price: Decimal,
        *,
        tp_client_order_id: str = "",
        sl_client_order_id: str = "",
    ) -> dict[str, Any]:
        ccxt_sym = to_ccxt_swap_symbol(symbol)
        close_side = "sell" if side == "long" else "buy"
        qty = float(size)
        res: dict[str, Any] = {
            "tp_order_id": "",
            "sl_order_id": "",
            "tp_unknown": False,
            "sl_unknown": False,
            "errors": [],
        }

        # TP conditional reduce-only order
        try:
            tp_params = self._build_bybit_protection_params(
                side=side, leg="tp", trigger_price=tp_price, client_order_id=tp_client_order_id
            )
            tp_ord = self._client.create_order(ccxt_sym, "market", close_side, qty, params=tp_params)
            res["tp_order_id"] = str((tp_ord or {}).get("id") or "")
        except Exception as exc:
            classified = classify_ccxt_error(exc, operation="place_order")
            if isinstance(classified, OrderUnknownError):
                res["tp_unknown"] = True
            res["errors"].append(f"Bybit TP: {redact_sensitive(exc)}")

        # SL conditional reduce-only order
        try:
            sl_params = self._build_bybit_protection_params(
                side=side, leg="sl", trigger_price=sl_price, client_order_id=sl_client_order_id
            )
            sl_ord = self._client.create_order(ccxt_sym, "market", close_side, qty, params=sl_params)
            res["sl_order_id"] = str((sl_ord or {}).get("id") or "")
        except Exception as exc:
            classified = classify_ccxt_error(exc, operation="place_order")
            if isinstance(classified, OrderUnknownError):
                res["sl_unknown"] = True
            res["errors"].append(f"Bybit SL: {redact_sensitive(exc)}")

        return res

    def place_single_protection(
        self,
        symbol: str,
        side: str,
        leg: str,
        size: Decimal,
        trigger_price: Decimal,
        *,
        client_order_id: str = "",
    ) -> dict[str, Any]:
        ccxt_sym = to_ccxt_swap_symbol(symbol)
        close_side = "sell" if side == "long" else "buy"
        leg_norm = str(leg or "").strip().lower()
        if leg_norm not in ("tp", "sl"):
            raise ValueError(f"无效保护单类型: {leg!r}")
        params = self._build_bybit_protection_params(
            side=side, leg=leg_norm, trigger_price=trigger_price, client_order_id=client_order_id
        )
        try:
            ord_res = self._client.create_order(ccxt_sym, "market", close_side, float(size), params=params)
            oid = str((ord_res or {}).get("id") or "")
            return {
                "order_id": oid,
                "status": "active" if oid else "failed",
                "error": "" if oid else "Bybit 未返回保护单 ID",
            }
        except Exception as exc:
            classified = classify_ccxt_error(exc, operation="place_order")
            if isinstance(classified, OrderUnknownError):
                raise classified from None
            return {"order_id": "", "status": "failed", "error": f"Bybit {leg_norm.upper()}: {redact_sensitive(exc)}"}

    def fetch_protection_orders(self, symbol: str, side: str) -> list[dict[str, Any]]:
        close_side = "sell" if side == "long" else "buy"
        orders = self.fetch_open_orders(symbol)
        items: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for o in orders:
            ostatus = str(o.get("status") or "").strip().lower()
            if ostatus in ("closed", "canceled", "cancelled", "expired", "rejected"):
                continue
            info = o.get("info") if isinstance(o.get("info"), dict) else {}
            stop_type = str(info.get("stopOrderType") or "").lower()
            oside = str(o.get("side") or "").lower()
            if oside and oside != close_side:
                continue
            if "takeprofit" in stop_type:
                leg = "tp"
            elif "stoploss" in stop_type:
                leg = "sl"
            else:
                continue
            if o.get("remaining") not in (None, ""):
                rem_qty = to_decimal(o.get("remaining"), default=Decimal("0"))
            else:
                amt = to_decimal(o.get("amount"), default=Decimal("0"))
                filled = to_decimal(o.get("filled"), default=Decimal("0"))
                rem_qty = max(Decimal("0"), amt - filled)
            if rem_qty <= 0:
                continue
            oid = str(o.get("id") or "")
            if oid:
                if (leg, oid) in seen:
                    continue
                seen.add((leg, oid))
            items.append({
                "order_id": oid,
                "client_order_id": str(o.get("clientOrderId") or info.get("orderLinkId") or ""),
                "leg": leg,
                "quantity": rem_qty,
                "trigger_price": str(info.get("triggerPrice") or o.get("stopPrice") or ""),
                "status": "active",
            })
        return items

    def cancel_position_tpsl(self, symbol: str, side: str) -> int:
        ccxt_sym = to_ccxt_swap_symbol(symbol)
        try:
            self._client.set_trading_stop(ccxt_sym, params={
                "takeProfit": "0",
                "stopLoss": "0",
            })
            return 1
        except Exception as exc:
            raise ProtectionError(f"Bybit 清理保护单失败 ({ccxt_sym}): {redact_sensitive(exc)}") from None

    def cancel_open_orders(self, symbol: str | None = None, *, entry_only: bool = False) -> int:
        orders = self.fetch_open_orders(symbol)
        canceled = 0
        for o in orders:
            is_reduce = bool(o.get("reduceOnly") or (o.get("info") or {}).get("reduceOnly") in (True, "true", "True"))
            if entry_only and is_reduce:
                continue
            oid = o.get("id")
            sym = o.get("symbol") or (to_ccxt_swap_symbol(symbol) if symbol else "")
            if not oid or not sym:
                continue
            try:
                self._client.cancel_order(oid, sym)
                canceled += 1
            except Exception as exc:
                raise classify_ccxt_error(exc, operation="cancel_open_orders") from None
        return canceled

    def close(self) -> None:
        try:
            self._client.session.close()
        except Exception:
            pass
