"""OKX USDT-M perpetual swap adapter (P0-01, P0-02, P1-02)."""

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
)
from app.decimal_utils import decimal_str, to_decimal
from app.exceptions import (
    ExchangeConnectionError,
    MarketDataError,
    OrderSubmissionError,
    OrderUnknownError,
    ProtectionError,
    redact_sensitive,
)
from app.execution.context import ExecutionContext, VenueCredentials

logger = logging.getLogger(__name__)


def _is_pos_side_error(error: Exception) -> bool:
    message = str(error)
    return "Parameter posSide error" in message or '"sCode":"51000"' in message


class OKXAdapter(ExchangeAdapter):
    exchange_name = "okx"

    def __init__(self, context: ExecutionContext, creds: VenueCredentials, *, public_only: bool = False):
        super().__init__(context, creds, public_only=public_only)
        if not public_only:
            creds.require_complete()
        self._client = self._create_client()
        self._markets_loaded = False

    def _create_client(self) -> ccxt.okx:
        headers: dict[str, str] = {}
        if not self.public_only and self.context.is_demo:
            headers["x-simulated-trading"] = "1"
        cfg: dict[str, Any] = {
            "options": {"defaultType": "swap"},
            "headers": headers,
            "enableRateLimit": True,
            "timeout": 15000,
        }
        if not self.public_only:
            cfg["apiKey"] = self.creds.api_key
            cfg["secret"] = self.creds.secret
            cfg["password"] = self.creds.passphrase
        client = ccxt.okx(cfg)
        client.has["fetchCurrencies"] = False
        client.session.verify = True
        if self.creds.proxy:
            client.session.proxies = {"http": self.creds.proxy, "https": self.creds.proxy}
        return client

    @property
    def client(self) -> ccxt.okx:
        return self._client

    def _ensure_markets(self) -> None:
        if self._markets_loaded:
            return
        try:
            resp = self._client.publicGetPublicInstruments({"instType": "SWAP"})
            raw_markets = resp.get("data", []) if isinstance(resp, dict) else []
            parsed = []
            for item in raw_markets:
                try:
                    parsed.append(self._client.parse_market(item))
                except Exception:
                    continue
            if not parsed:
                raise MarketDataError("OKX SWAP 市场列表为空")
            self._client.set_markets(parsed)
            self._markets_loaded = True
        except MarketDataError:
            raise
        except Exception as exc:
            raise classify_ccxt_error(exc, operation="load_markets") from None

    def fetch_balance(self) -> dict[str, Any]:
        try:
            self._ensure_markets()
            balance = self._client.fetch_balance({"type": "swap"})
            if not isinstance(balance, dict) or not balance:
                raise ExchangeConnectionError("OKX 余额返回为空")
            return balance
        except ExchangeConnectionError:
            raise
        except Exception as exc:
            raise classify_ccxt_error(exc, operation="fetch_balance") from None

    def fetch_positions(self, symbol: str | None = None) -> list[dict[str, Any]]:
        try:
            self._ensure_markets()
            symbols = [to_canonical_swap_symbol(symbol)] if symbol else None
            positions = self._client.fetch_positions(symbols) if symbols else self._client.fetch_positions()
            if not isinstance(positions, list):
                raise ExchangeConnectionError("OKX 持仓返回格式错误")
            result = []
            for p in positions:
                contracts = abs(float(p.get("contracts") or 0))
                if contracts > 0:
                    result.append(p)
            return result
        except ExchangeConnectionError:
            raise
        except Exception as exc:
            raise classify_ccxt_error(exc, operation="fetch_positions") from None

    def fetch_open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        try:
            self._ensure_markets()
            target = to_canonical_swap_symbol(symbol) if symbol else None
            orders = self._client.fetch_open_orders(target) if target else self._client.fetch_open_orders()
            if not isinstance(orders, list):
                raise ExchangeConnectionError("OKX 未成交挂单返回格式错误")
            return orders
        except ExchangeConnectionError:
            raise
        except Exception as exc:
            raise classify_ccxt_error(exc, operation="fetch_open_orders") from None

    def fetch_order(self, order_id: str, symbol: str, *, client_order_id: str = "") -> dict[str, Any]:
        try:
            self._ensure_markets()
            target = to_canonical_swap_symbol(symbol)
            params: dict[str, Any] = {}
            if client_order_id and not order_id:
                params["clOrdId"] = client_order_id
            order = self._client.fetch_order(order_id or None, target, params=params)
            if not isinstance(order, dict):
                raise ExchangeConnectionError("OKX 订单查询返回格式错误")
            return order
        except ExchangeConnectionError:
            raise
        except Exception as exc:
            raise classify_ccxt_error(exc, operation="fetch_order") from None

    def fetch_ticker(self, symbol: str) -> dict[str, Any]:
        try:
            self._ensure_markets()
            target = to_canonical_swap_symbol(symbol)
            ticker = self._client.fetch_ticker(target)
            if not isinstance(ticker, dict) or not ticker:
                raise MarketDataError(f"OKX 行情返回为空: {target}")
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
            target = to_canonical_swap_symbol(symbol)
            candles = self._client.fetch_ohlcv(target, timeframe=timeframe, since=since, limit=limit)
            if not isinstance(candles, list):
                raise MarketDataError(f"OKX K 线返回格式错误: {target}")
            return candles
        except MarketDataError:
            raise
        except Exception as exc:
            raise classify_ccxt_error(exc, operation="fetch_ohlcv") from None

    def get_market_specs(self, symbol: str) -> MarketSpecs:
        self._ensure_markets()
        target = to_canonical_swap_symbol(symbol)
        try:
            market = self._client.market(target)
        except Exception as exc:
            raise MarketDataError(f"OKX 缺少合约规格 {target}: {redact_sensitive(exc)}") from None
        return market_specs_from_ccxt("okx", target, market)

    def set_leverage(self, symbol: str, leverage: int, side: str = "long") -> None:
        self._ensure_markets()
        target = to_canonical_swap_symbol(symbol)
        try:
            self._client.set_leverage(leverage, target, params={"mgnMode": "isolated", "posSide": side})
        except Exception as exc:
            if _is_pos_side_error(exc):
                try:
                    self._client.set_leverage(leverage, target, params={"mgnMode": "isolated"})
                    return
                except Exception as exc2:
                    logger.warning("OKX set_leverage net-mode fallback warning on %s: %s", target, redact_sensitive(exc2))
                    return
            logger.warning("OKX set_leverage warning on %s %s: %s", target, side, redact_sensitive(exc))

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
        self._ensure_markets()
        target = to_canonical_swap_symbol(symbol)
        if not reduce_only:
            self.set_leverage(target, leverage, "long")
            self.set_leverage(target, leverage, "short")

        order_side = "buy" if side == "long" else "sell"
        pos_side = "long" if side == "long" else "short"
        params: dict[str, Any] = {"tdMode": "isolated", "posSide": pos_side}
        if client_order_id:
            params["clOrdId"] = client_order_id[:32]
        if reduce_only:
            params["reduceOnly"] = True

        qty = float(amount)
        try:
            return self._client.create_market_order(target, order_side, qty, params=params)
        except Exception as exc:
            if _is_pos_side_error(exc):
                fallback_params: dict[str, Any] = {"tdMode": "isolated"}
                if client_order_id:
                    fallback_params["clOrdId"] = client_order_id[:32]
                if reduce_only:
                    fallback_params["reduceOnly"] = True
                try:
                    return self._client.create_market_order(target, order_side, qty, params=fallback_params)
                except Exception as exc2:
                    raise classify_ccxt_error(exc2, operation="place_order") from None
            raise classify_ccxt_error(exc, operation="place_order") from None

    def close_position(
        self,
        symbol: str,
        side: str,
        amount: Decimal,
        *,
        client_order_id: str = "",
    ) -> dict[str, Any]:
        self._ensure_markets()
        target = to_canonical_swap_symbol(symbol)
        order_side = "sell" if side == "long" else "buy"
        pos_side = "long" if side == "long" else "short"
        params: dict[str, Any] = {"tdMode": "isolated", "posSide": pos_side}
        if client_order_id:
            params["clOrdId"] = client_order_id[:32]

        qty = float(amount)
        try:
            return self._client.create_market_order(target, order_side, qty, params=params)
        except Exception as exc:
            if _is_pos_side_error(exc):
                fallback_params: dict[str, Any] = {"tdMode": "isolated", "reduceOnly": True}
                if client_order_id:
                    fallback_params["clOrdId"] = client_order_id[:32]
                try:
                    return self._client.create_market_order(target, order_side, qty, params=fallback_params)
                except Exception as exc2:
                    raise classify_ccxt_error(exc2, operation="close_position") from None
            raise classify_ccxt_error(exc, operation="close_position") from None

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
        self._ensure_markets()
        target = to_canonical_swap_symbol(symbol)
        close_side = "sell" if side == "long" else "buy"
        qty = float(size)
        tp_str = decimal_str(tp_price)
        sl_str = decimal_str(sl_price)
        result: dict[str, Any] = {
            "tp_order_id": "",
            "sl_order_id": "",
            "tp_unknown": False,
            "sl_unknown": False,
            "errors": [],
        }

        # TP
        tp_params = {
            "tdMode": "isolated",
            "posSide": side,
            "ordType": "conditional",
            "tpTriggerPx": tp_str,
            "tpOrdPx": "-1",
            "triggerPxType": "last",
        }
        if tp_client_order_id:
            tp_params["algoClOrdId"] = tp_client_order_id[:32]
        try:
            tp_ord = self._client.create_order(target, "market", close_side, qty, params=tp_params)
            result["tp_order_id"] = str((tp_ord or {}).get("id") or "")
        except Exception as exc:
            if _is_pos_side_error(exc):
                fb_tp = dict(tp_params)
                fb_tp.pop("posSide", None)
                try:
                    tp_ord = self._client.create_order(target, "market", close_side, qty, params=fb_tp)
                    result["tp_order_id"] = str((tp_ord or {}).get("id") or "")
                except Exception as exc2:
                    classified2 = classify_ccxt_error(exc2, operation="place_order")
                    if isinstance(classified2, OrderUnknownError):
                        result["tp_unknown"] = True
                    result["errors"].append(f"TP: {redact_sensitive(exc2)}")
            else:
                classified = classify_ccxt_error(exc, operation="place_order")
                if isinstance(classified, OrderUnknownError):
                    result["tp_unknown"] = True
                result["errors"].append(f"TP: {redact_sensitive(exc)}")

        # SL
        sl_params = {
            "tdMode": "isolated",
            "posSide": side,
            "ordType": "conditional",
            "slTriggerPx": sl_str,
            "slOrdPx": "-1",
            "triggerPxType": "last",
        }
        if sl_client_order_id:
            sl_params["algoClOrdId"] = sl_client_order_id[:32]
        try:
            sl_ord = self._client.create_order(target, "market", close_side, qty, params=sl_params)
            result["sl_order_id"] = str((sl_ord or {}).get("id") or "")
        except Exception as exc:
            if _is_pos_side_error(exc):
                fb_sl = dict(sl_params)
                fb_sl.pop("posSide", None)
                try:
                    sl_ord = self._client.create_order(target, "market", close_side, qty, params=fb_sl)
                    result["sl_order_id"] = str((sl_ord or {}).get("id") or "")
                except Exception as exc2:
                    classified2 = classify_ccxt_error(exc2, operation="place_order")
                    if isinstance(classified2, OrderUnknownError):
                        result["sl_unknown"] = True
                    result["errors"].append(f"SL: {redact_sensitive(exc2)}")
            else:
                classified = classify_ccxt_error(exc, operation="place_order")
                if isinstance(classified, OrderUnknownError):
                    result["sl_unknown"] = True
                result["errors"].append(f"SL: {redact_sensitive(exc)}")

        return result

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
        self._ensure_markets()
        target = to_canonical_swap_symbol(symbol)
        close_side = "sell" if side == "long" else "buy"
        qty = float(size)
        px_str = decimal_str(trigger_price)
        leg_norm = str(leg or "").strip().lower()
        if leg_norm not in ("tp", "sl"):
            raise ValueError(f"无效保护单类型: {leg!r}")

        params: dict[str, Any] = {
            "tdMode": "isolated",
            "posSide": side,
            "ordType": "conditional",
            "triggerPxType": "last",
        }
        if leg_norm == "tp":
            params["tpTriggerPx"] = px_str
            params["tpOrdPx"] = "-1"
        else:
            params["slTriggerPx"] = px_str
            params["slOrdPx"] = "-1"
        if client_order_id:
            params["algoClOrdId"] = client_order_id[:32]

        try:
            ord_res = self._client.create_order(target, "market", close_side, qty, params=params)
            oid = str((ord_res or {}).get("id") or "")
            return {"order_id": oid, "status": "active" if oid else "failed", "error": "" if oid else "交易所未返回保护单 ID"}
        except Exception as exc:
            if _is_pos_side_error(exc):
                fallback = dict(params)
                fallback.pop("posSide", None)
                try:
                    ord_res = self._client.create_order(target, "market", close_side, qty, params=fallback)
                    oid = str((ord_res or {}).get("id") or "")
                    return {"order_id": oid, "status": "active" if oid else "failed", "error": "" if oid else "交易所未返回保护单 ID"}
                except Exception as exc2:
                    classified = classify_ccxt_error(exc2, operation="place_order")
                    if isinstance(classified, OrderUnknownError):
                        raise classified from None
                    return {"order_id": "", "status": "failed", "error": f"{leg_norm.upper()}: {redact_sensitive(exc2)}"}
            classified = classify_ccxt_error(exc, operation="place_order")
            if isinstance(classified, OrderUnknownError):
                raise classified from None
            return {"order_id": "", "status": "failed", "error": f"{leg_norm.upper()}: {redact_sensitive(exc)}"}

    def fetch_protection_orders(self, symbol: str, side: str) -> list[dict[str, Any]]:
        target = to_canonical_swap_symbol(symbol)
        items: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for ord_type in ("conditional", "oco"):
            try:
                resp = self._client.privateGetTradePendingAlgoOrders({
                    "instType": "SWAP",
                    "instId": target,
                    "ordType": ord_type,
                })
            except Exception as exc:
                raise classify_ccxt_error(exc, operation="fetch_protection_orders") from None
            for order in (resp.get("data") or []) if isinstance(resp, dict) else []:
                state = str(order.get("state") or "").strip().lower()
                if state and state not in ("live", "effective", "partially_effective"):
                    continue
                pos_side = str(order.get("posSide", "")).lower()
                if pos_side and pos_side != side.lower() and pos_side != "net":
                    continue
                algo_id = str(order.get("algoId") or "")
                cl_id = str(order.get("algoClOrdId") or "")
                total_sz = to_decimal(order.get("sz"), default=Decimal("0"))
                actual_sz = to_decimal(order.get("actualSz"), default=Decimal("0"))
                rem_sz = max(Decimal("0"), total_sz - actual_sz)
                if rem_sz <= 0:
                    continue
                if order.get("tpTriggerPx"):
                    dedup_key = ("tp", algo_id)
                    if not algo_id or dedup_key not in seen:
                        if algo_id:
                            seen.add(dedup_key)
                        items.append({
                            "order_id": algo_id,
                            "client_order_id": cl_id,
                            "leg": "tp",
                            "quantity": rem_sz,
                            "trigger_price": str(order.get("tpTriggerPx")),
                            "status": "active",
                        })
                if order.get("slTriggerPx"):
                    dedup_key = ("sl", algo_id)
                    if not algo_id or dedup_key not in seen:
                        if algo_id:
                            seen.add(dedup_key)
                        items.append({
                            "order_id": algo_id,
                            "client_order_id": cl_id,
                            "leg": "sl",
                            "quantity": rem_sz,
                            "trigger_price": str(order.get("slTriggerPx")),
                            "status": "active",
                        })
        return items

    def cancel_position_tpsl(self, symbol: str, side: str) -> int:
        target = to_canonical_swap_symbol(symbol)
        to_cancel = []
        for ord_type in ("conditional", "oco"):
            try:
                resp = self._client.privateGetTradePendingAlgoOrders({
                    "instType": "SWAP",
                    "instId": target,
                    "ordType": ord_type,
                })
                for order in (resp.get("data") or []) if isinstance(resp, dict) else []:
                    pos_side = str(order.get("posSide", "")).lower()
                    if pos_side and pos_side != side.lower() and pos_side != "net":
                        continue
                    algo_id = order.get("algoId")
                    if algo_id:
                        to_cancel.append({"algoId": str(algo_id), "instId": target})
            except Exception as exc:
                raise ProtectionError(f"OKX 查询保护单失败 ({target}): {redact_sensitive(exc)}") from None
        if not to_cancel:
            return 0
        try:
            self._client.privatePostTradeCancelAlgos(to_cancel)
            return len(to_cancel)
        except Exception as exc:
            raise ProtectionError(f"OKX 取消保护单失败 ({target}): {redact_sensitive(exc)}") from None

    def cancel_open_orders(self, symbol: str | None = None, *, entry_only: bool = False) -> int:
        orders = self.fetch_open_orders(symbol)
        canceled = 0
        for o in orders:
            if entry_only and bool(o.get("reduceOnly") or (o.get("info") or {}).get("reduceOnly") in (True, "true", "True")):
                continue
            oid = o.get("id")
            sym = o.get("symbol") or (to_canonical_swap_symbol(symbol) if symbol else "")
            if not oid or not sym:
                continue
            try:
                self._client.cancel_order(oid, sym)
                canceled += 1
            except Exception as exc:
                raise classify_ccxt_error(exc, operation="cancel_open_orders") from None
        return canceled

    def fetch_pending_tpsl_map(self) -> dict[tuple[str, str], tuple[float | None, float | None]]:
        """Batch-fetch pending SWAP conditional TP/SL prices using this adapter's bound client."""
        result: dict[tuple[str, str], tuple[float | None, float | None]] = {}
        try:
            resp = self._client.privateGetTradePendingAlgoOrders({
                "instType": "SWAP",
                "ordType": "conditional",
            })
        except Exception as exc:
            logger.debug("OKX fetch_pending_tpsl_map error: %s", redact_sensitive(exc))
            return result
        for order in (resp.get("data") or []) if isinstance(resp, dict) else []:
            state = str(order.get("state") or "").strip().lower()
            if state and state not in ("live", "effective", "partially_effective"):
                continue
            inst_id = to_canonical_swap_symbol(str(order.get("instId") or ""))
            if not inst_id:
                continue
            pos_side = str(order.get("posSide") or "").strip().lower()
            sides = ("long", "short") if pos_side in ("", "net") else (pos_side,)
            tp_val = float(order["tpTriggerPx"]) if order.get("tpTriggerPx") else None
            sl_val = float(order["slTriggerPx"]) if order.get("slTriggerPx") else None
            for s in sides:
                cur_tp, cur_sl = result.get((inst_id, s), (None, None))
                result[(inst_id, s)] = (
                    tp_val if tp_val is not None else cur_tp,
                    sl_val if sl_val is not None else cur_sl,
                )
        return result

    def fetch_position_tpsl(self, symbol: str, side: str) -> tuple[float | None, float | None]:
        target = to_canonical_swap_symbol(symbol)
        try:
            resp = self._client.privateGetTradePendingAlgoOrders({
                "instType": "SWAP",
                "instId": target,
                "ordType": "conditional",
            })
            tp_price = None
            sl_price = None
            for order in (resp.get("data") or []) if isinstance(resp, dict) else []:
                order_side = str(order.get("posSide", "")).lower()
                if order_side and order_side != side.lower() and order_side != "net":
                    continue
                if order.get("tpTriggerPx"):
                    tp_price = float(order["tpTriggerPx"])
                if order.get("slTriggerPx"):
                    sl_price = float(order["slTriggerPx"])
            return tp_price, sl_price
        except Exception as exc:
            logger.debug("OKX fetch_position_tpsl error on %s: %s", target, redact_sensitive(exc))
            return None, None

    def get_position_mode(self) -> str:
        try:
            resp = self._client.privateGetAccountConfig()
            data = resp.get("data", []) if isinstance(resp, dict) else []
            if data and isinstance(data[0], dict):
                return str(data[0].get("posMode") or "net_mode")
            return "net_mode"
        except Exception as exc:
            raise classify_ccxt_error(exc, operation="get_position_mode") from None

    def set_position_mode(self, mode: str) -> str:
        try:
            resp = self._client.privatePostAccountSetPositionMode({"posMode": mode})
            code = str(resp.get("code", "")) if isinstance(resp, dict) else ""
            if code not in ("0", ""):
                raise OrderSubmissionError(f"切换持仓模式失败: {redact_sensitive(resp)}")
            return self.get_position_mode()
        except OrderSubmissionError:
            raise
        except Exception as exc:
            raise classify_ccxt_error(exc, operation="set_position_mode") from None

    def close(self) -> None:
        try:
            self._client.session.close()
        except Exception:
            pass
