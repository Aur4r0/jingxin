"""Pre-trade risk guard, precise contract sizing, and order idempotency helpers."""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from app.contracts import Contract, inst_id, number

# 硬性安全上限，防止误填导致极端杠杆
MAX_HARD_LEVERAGE = 20


@dataclass(frozen=True)
class RiskDecision:
    allowed: bool
    reason: str = ""


def make_client_order_id(
    prefix: str,
    strategy_id: int,
    symbol: str,
    side: str,
    bucket_seconds: int = 60,
    now_ts: float | None = None,
) -> str:
    """Generate a deterministic OKX-compatible clOrdId (alphanumeric, <= 32 chars).

    Within the same time bucket, retrying the same (strategy, symbol, side, action)
    produces the exact same client_order_id so exchanges and local DB can deduplicate.
    """
    ts = time.time() if now_ts is None else now_ts
    bucket = int(ts // max(1, bucket_seconds))
    raw = f"{prefix}:{strategy_id}:{symbol}:{side}:{bucket}".encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()[:14]
    clean_prefix = "".join(ch for ch in (prefix or "jx") if ch.isalnum())[:4] or "jx"
    cid = f"{clean_prefix}{int(strategy_id)}{digest}"
    return cid[:32]


def calc_risk_reward_ratio(
    side: str,
    entry_price: float,
    tp_price: float,
    sl_price: float,
) -> float | None:
    """Return reward/risk ratio, or None if prices are invalid/wrong-sided."""
    if entry_price <= 0 or tp_price <= 0 or sl_price <= 0:
        return None
    if side == "long":
        reward = tp_price - entry_price
        risk = entry_price - sl_price
    elif side == "short":
        reward = entry_price - tp_price
        risk = sl_price - entry_price
    else:
        return None
    if reward <= 0 or risk <= 0:
        return None
    return reward / risk


def is_daily_loss_protection_active(strategy, *, environment: str = "") -> tuple[bool, str]:
    """Authoritative contract distinguishing explicit disable vs 0% default (v2.1.2-rc3 Item A).

    Rules:
    - max_daily_loss_pct > 0 -> ALWAYS active (even if daily_loss_protection_enabled is False; Fail Closed on conflict).
    - daily_loss_protection_enabled is True -> ALWAYS active (even if max_daily_loss_pct == 0).
    - daily_loss_protection_enabled is False AND max_daily_loss_pct <= 0 -> explicitly disabled.
    - daily_loss_protection_enabled is None AND max_daily_loss_pct <= 0:
      - In 'live' environment: CANNOT infer disabled from 0% -> Fail Closed (active=True).
      - In 'demo' / unset environment: legacy 0 = off fallback (active=False).
    """
    pct = float(getattr(strategy, "max_daily_loss_pct", 0.0) or 0.0)
    explicit = getattr(strategy, "daily_loss_protection_enabled", None)
    env = str(environment or getattr(strategy, "execution_environment", "") or "").strip().lower()

    if pct > 0:
        return True, ""
    if explicit is True:
        return True, "策略已显式启用日亏损保护 (daily_loss_protection_enabled=True)"
    if explicit is False:
        return False, ""
    if env == "live":
        return True, "实盘未显式关闭日亏损保护 (daily_loss_protection_enabled 未设为 False)，不得仅凭 0% 绕过账本可信校验"
    return False, ""


def check_open_risk(
    *,
    strategy,
    symbol: str,
    side: str,
    confidence: int,
    entry_price: float,
    tp_price: float | None,
    sl_price: float | None,
    equity: float,
    all_positions: list[dict],
    recent_open_time: datetime | None = None,
    today_realized_pnl: float | None = 0.0,
    today_pnl_confirmed: bool = True,
    today_pnl_unknown_reason: str = "",
    emergency_stopped: bool = False,
    emergency_stop_reason: str = "",
    environment: str = "",
    now_utc: datetime | None = None,
) -> RiskDecision:
    """Run all pre-open risk checks. Returns RiskDecision(allowed=True) or rejection reason."""
    now = now_utc or datetime.now(timezone.utc).replace(tzinfo=None)

    # 0. Persistent emergency stop blocks all new risk-increasing opens
    if emergency_stopped:
        return RiskDecision(
            False,
            emergency_stop_reason or "系统处于紧急停止状态，禁止新增开仓",
        )

    # 1. Leverage hard cap
    leverage = int(getattr(strategy, "leverage", 1) or 1)
    if leverage < 1 or leverage > MAX_HARD_LEVERAGE:
        return RiskDecision(
            False,
            f"杠杆 {leverage}x 超出系统安全上限（1x–{MAX_HARD_LEVERAGE}x），已拦截开仓",
        )

    # 2. Confidence threshold
    min_conf = int(getattr(strategy, "min_confidence", 0) or 0)
    if min_conf > 0 and int(confidence or 0) < min_conf:
        return RiskDecision(
            False,
            f"信号置信度 {confidence} 低于策略门槛 {min_conf}，已跳过开仓",
        )

    # 3. Cooldown check
    cooldown_min = int(getattr(strategy, "cooldown_minutes", 0) or 0)
    if cooldown_min > 0 and recent_open_time is not None:
        elapsed = now - recent_open_time
        if elapsed < timedelta(minutes=cooldown_min):
            remain = max(1, int((timedelta(minutes=cooldown_min) - elapsed).total_seconds() // 60) + 1)
            return RiskDecision(
                False,
                f"冷却期内（剩余约 {remain} 分钟，规则 {cooldown_min} 分钟），已跳过开仓",
            )

    # 4. Max open positions check (counts distinct open positions not matching same symbol+side)
    max_positions = int(getattr(strategy, "max_open_positions", 0) or 0)
    if max_positions > 0:
        norm_target = _safe_inst_id(symbol)
        open_keys = set()
        for p in all_positions or []:
            contracts = abs(_to_float(p.get("contracts"), 0.0))
            if contracts <= 0:
                continue
            p_sym = _safe_inst_id(p.get("symbol", ""))
            p_side = str(p.get("side", "")).lower()
            open_keys.add((p_sym, p_side))
        if (norm_target, side) not in open_keys and len(open_keys) >= max_positions:
            return RiskDecision(
                False,
                f"当前持仓数 {len(open_keys)} 已达策略上限 {max_positions}，已跳过开仓",
            )

    # 5. Daily loss circuit breaker (explicit disable vs 0% Fail Closed contract, v2.1.2-rc3 Item A)
    max_daily_loss_pct = float(getattr(strategy, "max_daily_loss_pct", 0.0) or 0.0)
    dl_active, dl_default_reason = is_daily_loss_protection_active(strategy, environment=environment)
    if dl_active:
        if not today_pnl_confirmed or today_realized_pnl is None:
            reason_parts = [p for p in (dl_default_reason, today_pnl_unknown_reason) if p]
            return RiskDecision(
                False,
                "；".join(reason_parts) or "日亏损保护处于生效状态但当日盈亏数据无法确认，已 Fail Closed 拦截开仓",
            )
        if max_daily_loss_pct > 0 and equity > 0:
            loss_limit = equity * (max_daily_loss_pct / 100.0)
            if today_realized_pnl <= -loss_limit:
                return RiskDecision(
                    False,
                    f"当日已实现亏损 {abs(today_realized_pnl):.2f} USDT 达到日亏损上限 {max_daily_loss_pct:.1f}%（{loss_limit:.2f} USDT），已熔断拦截",
                )

    # 6. Minimum risk/reward ratio
    min_rr = float(getattr(strategy, "min_rr_ratio", 0.0) or 0.0)
    if min_rr > 0 and tp_price is not None and sl_price is not None:
        rr = calc_risk_reward_ratio(side, entry_price, tp_price, sl_price)
        if rr is None or rr < min_rr:
            rr_text = f"{rr:.2f}" if rr is not None else "无效"
            return RiskDecision(
                False,
                f"盈亏比 {rr_text} 低于最低要求 {min_rr:.2f}，已跳过开仓",
            )

    return RiskDecision(True)


def size_order_with_contract(
    market_info: dict | None,
    budget_usdt: float,
    current_price: float,
    held_contracts: float,
    pending_contracts: float = 0.0,
) -> tuple[Decimal | None, Contract | None]:
    """Use strict OKX linear swap Contract math when full metadata is present.

    Returns (quantity_decimal, contract) or (None, None) if metadata is incomplete
    (e.g. unit test stubs), allowing caller to fall back cleanly.
    """
    if not isinstance(market_info, dict):
        return None, None
    raw_info = market_info.get("info") if isinstance(market_info.get("info"), dict) else market_info
    required = ("instId", "ctType", "settleCcy", "ctValCcy", "ctVal", "lotSz", "minSz")
    if not all(raw_info.get(k) not in (None, "") for k in required):
        return None, None
    contract = Contract.from_okx(raw_info)
    qty = contract.remaining_contracts(
        budget=number(budget_usdt),
        price=number(current_price),
        held=number(max(0.0, held_contracts)),
        pending=number(max(0.0, pending_contracts)),
    )
    return qty, contract


def _safe_inst_id(symbol: str) -> str:
    try:
        return inst_id(symbol)
    except ValueError:
        return str(symbol or "").strip().upper()


def _to_float(value, default: float = 0.0) -> float:
    try:
        return float(value) if value is not None else default
    except (TypeError, ValueError):
        return default
