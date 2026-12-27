"""Immutable ExecutionContext and strict demo/live credential isolation (P0-02)."""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from app.config import decrypt_value
from app.exceptions import ConfigurationError, ExchangeAuthenticationError
from app.time_utils import utc_now

VALID_EXCHANGES = ("okx", "binance", "bybit")
VALID_ENVIRONMENTS = ("demo", "live")


def normalize_exchange(exchange: str | None) -> str:
    ex = str(exchange or "").strip().lower()
    if ex not in VALID_EXCHANGES:
        raise ConfigurationError(f"不支持的交易所: {exchange!r}（仅支持 okx / binance / bybit）")
    return ex


def normalize_environment(environment: str | None) -> str:
    env = str(environment or "").strip().lower()
    if env in ("sim", "simulated", "testnet", "demo"):
        return "demo"
    if env in ("live", "real", "prod", "production"):
        return "live"
    raise ConfigurationError(f"不支持的执行环境: {environment!r}（仅支持 demo / live）")


@dataclass(frozen=True)
class VenueCredentials:
    exchange: str
    environment: str  # "demo" | "live"
    api_key: str
    secret: str
    passphrase: str
    proxy: str
    account_id: str
    config_version: str

    @property
    def is_complete(self) -> bool:
        if not self.api_key or not self.secret:
            return False
        if self.exchange == "okx" and not self.passphrase:
            return False
        return True

    def require_complete(self) -> None:
        if not self.is_complete:
            env_label = "模拟盘" if self.environment == "demo" else "实盘"
            raise ExchangeAuthenticationError(
                f"{self.exchange.upper()} {env_label} 缺少完整 API 凭据（严禁跨环境回退）"
            )


@dataclass(frozen=True)
class ExecutionContext:
    """Immutable execution scope bound at the start of a strategy run or operation."""
    exchange: str          # "okx" | "binance" | "bybit"
    environment: str       # "demo" | "live"
    account_id: str        # non-secret account fingerprint
    strategy_id: int | None
    execution_id: str
    config_version: str
    started_at: datetime

    @property
    def is_demo(self) -> bool:
        return self.environment == "demo"

    @property
    def is_live(self) -> bool:
        return self.environment == "live"

    @property
    def account_scope_key(self) -> tuple[str, str, str]:
        return (self.exchange, self.environment, self.account_id)

    @property
    def cache_key(self) -> tuple[str, str, str, str]:
        return (self.exchange, self.environment, self.account_id, self.config_version)


def compute_account_id(exchange: str, environment: str, api_key: str) -> str:
    """Deterministic, non-secret account fingerprint."""
    ex = normalize_exchange(exchange)
    env = normalize_environment(environment)
    key = (api_key or "").strip()
    if not key:
        return f"UNCONFIGURED:{ex}:{env}"
    return hashlib.sha256(f"{ex}:{env}:{key}".encode("utf-8")).hexdigest()


def compute_config_version(
    exchange: str,
    environment: str,
    api_key: str,
    secret: str,
    passphrase: str,
    proxy: str,
) -> str:
    raw = f"{exchange}|{environment}|{api_key}|{secret}|{passphrase}|{proxy}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def load_venue_credentials(cfg: Any, exchange: str, environment: str) -> VenueCredentials:
    """Load strictly isolated credentials for (exchange, environment).

    NEVER falls back from demo -> live or live -> demo.
    """
    ex = normalize_exchange(exchange)
    env = normalize_environment(environment)
    if cfg is None:
        return VenueCredentials(
            exchange=ex,
            environment=env,
            api_key="",
            secret="",
            passphrase="",
            proxy="",
            account_id=compute_account_id(ex, env, ""),
            config_version=compute_config_version(ex, env, "", "", "", ""),
        )

    if ex == "okx":
        if env == "demo":
            api_key = decrypt_value(getattr(cfg, "okx_sim_api_key_enc", "") or "").strip()
            secret = decrypt_value(getattr(cfg, "okx_sim_secret_key_enc", "") or "").strip()
            passphrase = decrypt_value(getattr(cfg, "okx_sim_passphrase_enc", "") or "").strip()
        else:
            api_key = decrypt_value(getattr(cfg, "okx_api_key_enc", "") or "").strip()
            secret = decrypt_value(getattr(cfg, "okx_secret_key_enc", "") or "").strip()
            passphrase = decrypt_value(getattr(cfg, "okx_passphrase_enc", "") or "").strip()
        proxy = (getattr(cfg, "okx_proxy", "") or "").strip()
    else:
        prefix = f"{ex}_{'sim' if env == 'demo' else 'live'}"
        api_key = decrypt_value(getattr(cfg, f"{prefix}_api_key_enc", "") or "").strip()
        secret = decrypt_value(getattr(cfg, f"{prefix}_secret_key_enc", "") or "").strip()
        passphrase = ""
        proxy = (getattr(cfg, f"{ex}_proxy", "") or "").strip()

    acct_id = compute_account_id(ex, env, api_key)
    cfg_ver = compute_config_version(ex, env, api_key, secret, passphrase, proxy)
    return VenueCredentials(
        exchange=ex,
        environment=env,
        api_key=api_key,
        secret=secret,
        passphrase=passphrase,
        proxy=proxy,
        account_id=acct_id,
        config_version=cfg_ver,
    )


@dataclass(frozen=True)
class LiveAuthorizationResult:
    environment: str
    authorized: bool
    reason: str = ""


def resolve_strategy_environment(strategy: Any, cfg: Any) -> str:
    """Resolve strategy's bound execution environment.

    Strategy-level execution_environment takes precedence over global UI viewing mode
    so switching UI view mode NEVER silently flips a demo strategy to live.
    NOTE: This function ONLY resolves target environment; it does NOT grant live trading
    authorization. Always call `check_live_open_authorization` before live risk orders.
    """
    explicit = str(getattr(strategy, "execution_environment", "") or "").strip().lower()
    if explicit:
        return normalize_environment(explicit)
    # Legacy fallback when execution_environment is unset: default to demo unless
    # explicitly marked live_enabled=True.
    if getattr(strategy, "live_enabled", False):
        return "live"
    return "demo"


def check_live_open_authorization(
    strategy: Any,
    *,
    context: ExecutionContext | None = None,
    environment: str | None = None,
) -> LiveAuthorizationResult:
    """Enforce explicit live trading authorization separate from environment resolution.

    - Never implicitly switches a live strategy to demo.
    - Blocks risk-increasing live orders when `live_enabled` is not True.
    """
    env = (
        context.environment
        if context is not None
        else normalize_environment(environment or getattr(strategy, "execution_environment", "demo") or "demo")
    )
    if env != "live":
        return LiveAuthorizationResult(environment=env, authorized=True)
    if not bool(getattr(strategy, "live_enabled", False)):
        return LiveAuthorizationResult(
            environment="live",
            authorized=False,
            reason="实盘策略未启用实盘授权 (live_enabled=False)，已禁止实盘新增风险订单（不隐式切换模拟盘）",
        )
    return LiveAuthorizationResult(environment="live", authorized=True)


def build_execution_context(
    cfg: Any,
    *,
    exchange: str,
    environment: str,
    strategy_id: int | None = None,
    execution_id: str | None = None,
) -> tuple[ExecutionContext, VenueCredentials]:
    """Create a frozen ExecutionContext and its strictly isolated VenueCredentials."""
    creds = load_venue_credentials(cfg, exchange, environment)
    ctx = ExecutionContext(
        exchange=creds.exchange,
        environment=creds.environment,
        account_id=creds.account_id,
        strategy_id=strategy_id,
        execution_id=execution_id or uuid.uuid4().hex[:16],
        config_version=creds.config_version,
        started_at=utc_now(),
    )
    return ctx, creds
