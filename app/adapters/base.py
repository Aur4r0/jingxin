"""Abstract ExchangeAdapter interface and MarketSpecs model (P0-01, P1-02, P1-05)."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from typing import Any

from app.decimal_utils import (
    normalize_amount as _norm_amount,
    normalize_price as _norm_price,
    require_positive_decimal,
    step_from_precision,
    to_decimal,
)
from app.exceptions import (
    ExchangeAuthenticationError,
    ExchangeConnectionError,
    ExchangeUnsupportedCapabilityError,
    OrderSubmissionError,
    OrderUnknownError,
    redact_sensitive,
)
from app.execution.context import ExecutionContext, VenueCredentials


def to_canonical_swap_symbol(symbol: str) -> str:
    """Normalize symbol (e.g. BTC/USDT:USDT or BTCUSDT) to BTC-USDT-SWAP."""
    raw = str(symbol or "").strip().upper()
    if not raw:
        return ""
    m = re.fullmatch(r"([A-Z0-9]+)/USDT:USDT", raw)
    if m:
        return f"{m[1]}-USDT-SWAP"
    m2 = re.fullmatch(r"([A-Z0-9]+)-USDT-SWAP", raw)
    if m2:
        return raw
    m3 = re.fullmatch(r"([A-Z0-9]+)USDT", raw)
    if m3:
        return f"{m3[1]}-USDT-SWAP"
    return raw


def to_ccxt_swap_symbol(symbol: str) -> str:
    """Normalize symbol to ccxt linear USDT swap format (BTC/USDT:USDT)."""
    raw = str(symbol or "").strip().upper()
    if not raw:
        return ""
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


def classify_ccxt_error(exc: Exception, *, operation: str = "") -> Exception:
    """Classify a ccxt/network exception into a domain exception with redacted message."""
    import ccxt

    msg = redact_sensitive(str(exc))
    prefix = f"{operation}: " if operation else ""
    if isinstance(exc, (ccxt.AuthenticationError, ccxt.PermissionDenied, ccxt.AccountNotEnabled)):
        return ExchangeAuthenticationError(f"{prefix}{msg}")
    if isinstance(exc, (ccxt.RequestTimeout, ccxt.DDoSProtection, ccxt.NetworkError, ccxt.ExchangeNotAvailable)):
        if operation in ("place_order", "close_position"):
            return OrderUnknownError(f"{prefix}网络异常或请求超时，订单状态未知: {msg}")
        return ExchangeConnectionError(f"{prefix}{msg}")
    if isinstance(exc, ccxt.RateLimitExceeded):
        return ExchangeConnectionError(f"{prefix}{msg}")
    if isinstance(exc, (ccxt.InsufficientFunds, ccxt.InvalidOrder, ccxt.BadRequest, ccxt.BadSymbol)):
        return OrderSubmissionError(f"{prefix}{msg}")
    return ExchangeConnectionError(f"{prefix}{msg}")


@dataclass(frozen=True)
class MarketSpecs:
    exchange: str
    symbol: str           # canonical symbol e.g. BTC-USDT-SWAP
    ccxt_symbol: str      # e.g. BTC/USDT:USDT
    base_currency: str
    quote_currency: str
    settle_currency: str
    contract_type: str    # "linear" | "inverse" | "unknown"
    contract_size: Decimal
    tick_size: Decimal
    step_size: Decimal
    min_amount: Decimal
    min_notional: Decimal = Decimal("0")
    raw: dict[str, Any] = field(default_factory=dict)

    def validate_linear_usdt(self) -> None:
        """Fail closed if contract is not a verified USDT-settled linear perpetual."""
        if self.contract_type != "linear" or self.quote_currency != "USDT" or self.settle_currency != "USDT":
            raise ValueError(
                f"不支持的合约类型: {self.exchange} {self.symbol} "
                f"(type={self.contract_type}, quote={self.quote_currency}, settle={self.settle_currency})"
            )
        if self.contract_size <= 0 or self.tick_size <= 0 or self.step_size <= 0:
            raise ValueError(f"合约规格参数无效: {self.exchange} {self.symbol}")

    def calc_notional_usdt(self, amount: Decimal, price: Decimal) -> Decimal:
        return amount * self.contract_size * price

    def size_for_budget(
        self,
        budget_usdt: Decimal,
        price: Decimal,
        *,
        held_amount: Decimal = Decimal("0"),
        pending_amount: Decimal = Decimal("0"),
    ) -> Decimal:
        """Compute remaining order amount in exchange units (contracts/coins) using exact Decimal."""
        self.validate_linear_usdt()
        cap = require_positive_decimal(budget_usdt, "budget_usdt")
        px = require_positive_decimal(price, "price")
        held = to_decimal(held_amount, field_name="held_amount")
        pending = to_decimal(pending_amount, field_name="pending_amount")
        if held < 0 or pending < 0:
            raise ValueError("已有持仓与挂单数量不能为负")
        denom = px * self.contract_size
        remaining_units = max(Decimal("0"), cap / denom - held - pending)
        snapped = _norm_amount(remaining_units, self.step_size, min_amount=self.min_amount, rounding=ROUND_DOWN)
        if snapped <= 0:
            return Decimal("0")
        if self.min_notional > 0 and self.calc_notional_usdt(snapped, px) < self.min_notional:
            return Decimal("0")
        return snapped


def market_specs_from_ccxt(exchange_name: str, symbol: str, market: dict[str, Any]) -> MarketSpecs:
    """Build MarketSpecs from a ccxt market dict."""
    if not isinstance(market, dict):
        raise ValueError(f"无法解析市场规格: {exchange_name} {symbol}")
    info = market.get("info") if isinstance(market.get("info"), dict) else {}
    canonical = to_canonical_swap_symbol(symbol or market.get("id") or market.get("symbol") or "")
    ccxt_sym = str(market.get("symbol") or to_ccxt_swap_symbol(canonical))

    base = str(market.get("base") or (canonical.split("-")[0] if "-" in canonical else "")).upper()
    quote = str(market.get("quote") or "USDT").upper()
    settle = str(market.get("settle") or info.get("settleCcy") or quote).upper()

    is_linear = market.get("linear")
    ct_type = str(info.get("ctType") or "").lower()
    if is_linear is True or ct_type == "linear":
        contract_type = "linear"
    elif is_linear is False or ct_type == "inverse":
        contract_type = "inverse"
    else:
        contract_type = "linear" if settle == "USDT" and quote == "USDT" else "unknown"

    ct_val = to_decimal(market.get("contractSize") or info.get("ctVal") or "1", default=Decimal("1"))
    ct_mult = to_decimal(info.get("ctMult") or "1", default=Decimal("1"))
    contract_size = ct_val * ct_mult

    prec = market.get("precision") if isinstance(market.get("precision"), dict) else {}
    limits = market.get("limits") if isinstance(market.get("limits"), dict) else {}
    amt_limits = limits.get("amount") if isinstance(limits.get("amount"), dict) else {}
    cost_limits = limits.get("cost") if isinstance(limits.get("cost"), dict) else {}

    tick_size = step_from_precision(info.get("tickSz") or prec.get("price"), default=Decimal("0.0001"))
    step_size = step_from_precision(info.get("lotSz") or prec.get("amount"), default=Decimal("0.001"))
    min_amount = to_decimal(info.get("minSz") or amt_limits.get("min") or step_size, default=step_size)
    min_notional = to_decimal(cost_limits.get("min") or "0", default=Decimal("0"))

    return MarketSpecs(
        exchange=exchange_name,
        symbol=canonical,
        ccxt_symbol=ccxt_sym,
        base_currency=base,
        quote_currency=quote,
        settle_currency=settle,
        contract_type=contract_type,
        contract_size=contract_size,
        tick_size=tick_size,
        step_size=step_size,
        min_amount=min_amount,
        min_notional=min_notional,
        raw=market,
    )


class ExchangeAdapter(ABC):
    """Unified interface for OKX, Binance, and Bybit perpetual swap adapters."""

    exchange_name: str = ""

    def __init__(self, context: ExecutionContext, creds: VenueCredentials, *, public_only: bool = False):
        self.context = context
        self.creds = creds
        self.public_only = public_only

    @abstractmethod
    def fetch_balance(self) -> dict[str, Any]:
        """Fetch account balance. Must raise on error (never return empty dict on failure)."""

    @abstractmethod
    def fetch_positions(self, symbol: str | None = None) -> list[dict[str, Any]]:
        """Fetch open positions. Must raise on error."""

    @abstractmethod
    def fetch_open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        """Fetch pending open orders. Must raise on error (Fail Closed)."""

    @abstractmethod
    def fetch_order(self, order_id: str, symbol: str, *, client_order_id: str = "") -> dict[str, Any]:
        """Fetch order status/fill details from exchange."""

    def fetch_recent_fills(
        self,
        symbol: str,
        *,
        since_ms: int | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Fetch recent exchange fills for `symbol` since `since_ms` (UTC ms) for pre-close sync.

        Returns normalized ExecutionFill-compatible dicts. Raises ExchangeUnsupportedCapabilityError
        when the adapter does not support on-demand fill sync.
        """
        raise ExchangeUnsupportedCapabilityError(
            f"{self.exchange_name.upper()} 适配器暂不支持平仓前增量成交查询"
        )

    @abstractmethod
    def fetch_ticker(self, symbol: str) -> dict[str, Any]:
        """Fetch latest ticker. Must raise on error."""

    @abstractmethod
    def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str = "15m",
        limit: int = 200,
        since: int | None = None,
    ) -> list[list[float]]:
        """Fetch OHLCV candles."""

    @abstractmethod
    def get_market_specs(self, symbol: str) -> MarketSpecs:
        """Return validated MarketSpecs for symbol."""

    def normalize_price(self, symbol: str, price: Any, *, rounding: str = ROUND_HALF_UP) -> Decimal:
        specs = self.get_market_specs(symbol)
        return _norm_price(price, specs.tick_size, rounding=rounding)

    def normalize_amount(self, symbol: str, amount: Any, *, rounding: str = ROUND_DOWN) -> Decimal:
        specs = self.get_market_specs(symbol)
        return _norm_amount(amount, specs.step_size, min_amount=specs.min_amount, rounding=rounding)

    @abstractmethod
    def set_leverage(self, symbol: str, leverage: int, side: str = "long") -> None:
        """Set leverage for symbol."""

    @abstractmethod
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
        """Submit a market order."""

    @abstractmethod
    def close_position(
        self,
        symbol: str,
        side: str,
        amount: Decimal,
        *,
        client_order_id: str = "",
    ) -> dict[str, Any]:
        """Submit a reduce-only counter order to close an existing position."""

    @abstractmethod
    def place_tp_sl(
        self,
        symbol: str,
        side: str,
        size: Decimal,
        tp_price: Decimal,
        sl_price: Decimal,
    ) -> dict[str, Any]:
        """Attach take-profit and stop-loss protection orders."""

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
        """Attach ONLY ONE protection leg ('tp' or 'sl') for the exact gap size (v2.1.2 P1-01).

        Returns dict with keys: order_id (str), status ('active'|'unknown'|'failed'), error (str).
        May raise OrderUnknownError on timeout/network ambiguity.
        """
        raise ExchangeUnsupportedCapabilityError(
            f"{self.exchange_name.upper()} 适配器未实现单边保护单接口 place_single_protection"
        )

    def fetch_protection_orders(self, symbol: str, side: str) -> list[dict[str, Any]] | None:
        """Fetch active TP/SL protection orders on exchange for (symbol, side) (v2.1.2 P1-01).

        Each item: {'order_id': str, 'leg': 'tp'|'sl', 'quantity': Decimal|float|str,
                    'trigger_price': ..., 'status': 'active', 'client_order_id': str}.
        Returns None only if the adapter does not implement structured protection order listing.
        MUST raise on network/exchange errors (never return empty list on failure).
        """
        return None

    # True when cancel_protection_orders is implemented, enabling orphaned TP/SL cleanup.
    supports_protection_cancel_by_id: bool = False

    def cancel_protection_orders(self, symbol: str, order_ids: list[str]) -> set[str]:
        """Cancel exactly the given protection order IDs, never other (e.g. manual) orders.

        Returns the IDs the exchange confirmed cancelled; callers must treat the rest as still live.
        """
        raise ExchangeUnsupportedCapabilityError(
            f"{self.exchange_name.upper()} 适配器未实现按订单 ID 撤销保护单"
        )

    @abstractmethod
    def cancel_position_tpsl(self, symbol: str, side: str) -> int:
        """Cancel pending TP/SL protection orders for a specific symbol and side."""

    @abstractmethod
    def cancel_open_orders(self, symbol: str | None = None, *, entry_only: bool = False) -> int:
        """Cancel pending open orders (optionally only risk-increasing entry orders)."""

    def fetch_position_tpsl(self, symbol: str, side: str) -> tuple[float | None, float | None]:
        """Optional: fetch current TP/SL trigger prices for a position."""
        return None, None

    def get_position_mode(self) -> str:
        """Return exchange position mode (e.g. net_mode / long_short_mode / hedge / oneway)."""
        raise ExchangeUnsupportedCapabilityError(
            f"{self.exchange_name.upper()} 暂不支持查询持仓模式"
        )

    def set_position_mode(self, mode: str) -> str:
        """Update exchange position mode (e.g. net_mode / long_short_mode) and return active mode."""
        raise ExchangeUnsupportedCapabilityError(
            f"{self.exchange_name.upper()} 暂不支持修改持仓模式"
        )

    def close(self) -> None:
        """Release underlying HTTP session resources."""
        return None
