"""Pydantic schemas for API request/response"""

from datetime import datetime
from pydantic import BaseModel, Field
from typing import Optional


# ──────────── Strategy ────────────

class StrategyCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    enabled: bool = False
    exchange: str = "okx"
    execution_environment: str = "demo"
    live_enabled: bool = False
    ai_provider: str = ""
    ai_api_key: str = ""
    ai_base_url: str = ""
    ai_model: str = ""
    prompt_template: str
    symbols: list[str] = []
    interval_minutes: int = Field(15, ge=1, le=1440)
    timeframe: str = "15m"
    position_usdt: float = Field(100.0, ge=1)       # Fixed USDT notional per trade
    max_position_pct: float = Field(10.0, ge=0.1, le=100)  # legacy
    risk_per_trade_pct: float = Field(0.0, ge=0.0, le=5.0)
    leverage: int = Field(3, ge=1, le=20)
    take_profit_pct: float = Field(3.0, ge=0.1, le=100)    # legacy
    stop_loss_pct: float = Field(2.0, ge=0.1, le=100)      # legacy
    min_confidence: int = Field(0, ge=0, le=100)
    cooldown_minutes: int = Field(0, ge=0, le=10080)
    max_open_positions: int = Field(0, ge=0, le=50)
    max_daily_loss_pct: float = Field(0.0, ge=0.0, le=100.0)
    daily_loss_protection_enabled: Optional[bool] = None
    min_rr_ratio: float = Field(0.0, ge=0.0, le=20.0)
    max_consecutive_errors: int = Field(5, ge=1, le=50)
    doc_slug: str = ""
    scan_enabled: bool = False
    scan_top_n: int = Field(5, ge=1, le=50)
    scan_min_change_pct: float = Field(3.0, ge=0.5, le=100)
    scan_min_volume_usdt: float = Field(500000, ge=0)
    scan_exclude_symbols: list[str] = []
    use_ai: bool = True


class StrategyUpdate(BaseModel):
    name: Optional[str] = None
    enabled: Optional[bool] = None
    exchange: Optional[str] = None
    execution_environment: Optional[str] = None
    live_enabled: Optional[bool] = None
    ai_provider: Optional[str] = None
    ai_api_key: Optional[str] = None
    ai_base_url: Optional[str] = None
    ai_model: Optional[str] = None
    prompt_template: Optional[str] = None
    symbols: Optional[list[str]] = None
    interval_minutes: Optional[int] = None
    timeframe: Optional[str] = None
    position_usdt: Optional[float] = None
    max_position_pct: Optional[float] = None
    risk_per_trade_pct: Optional[float] = Field(None, ge=0.0, le=5.0)
    leverage: Optional[int] = Field(None, ge=1, le=20)
    take_profit_pct: Optional[float] = None
    stop_loss_pct: Optional[float] = None
    min_confidence: Optional[int] = Field(None, ge=0, le=100)
    cooldown_minutes: Optional[int] = Field(None, ge=0, le=10080)
    max_open_positions: Optional[int] = Field(None, ge=0, le=50)
    max_daily_loss_pct: Optional[float] = Field(None, ge=0.0, le=100.0)
    daily_loss_protection_enabled: Optional[bool] = None
    min_rr_ratio: Optional[float] = Field(None, ge=0.0, le=20.0)
    max_consecutive_errors: Optional[int] = Field(None, ge=1, le=50)
    doc_slug: Optional[str] = None
    scan_enabled: Optional[bool] = None
    scan_top_n: Optional[int] = None
    scan_min_change_pct: Optional[float] = None
    scan_min_volume_usdt: Optional[float] = None
    scan_exclude_symbols: Optional[list[str]] = None
    use_ai: Optional[bool] = None


class StrategyOut(BaseModel):
    id: int
    name: str
    enabled: bool
    exchange: str = "okx"
    execution_environment: str = "demo"
    live_enabled: bool = False
    ai_provider: str
    ai_base_url: str
    ai_model: str
    prompt_template: str
    symbols: list[str]
    interval_minutes: int
    timeframe: str = "15m"
    position_usdt: float
    max_position_pct: float
    risk_per_trade_pct: float = 0.0
    leverage: int
    take_profit_pct: float
    stop_loss_pct: float
    min_confidence: int = 0
    cooldown_minutes: int = 0
    max_open_positions: int = 0
    max_daily_loss_pct: float = 0.0
    daily_loss_protection_enabled: Optional[bool] = None
    min_rr_ratio: float = 0.0
    max_consecutive_errors: int = 5
    consecutive_errors: int = 0
    last_error_reason: str = ""
    last_error_at: Optional[datetime] = None
    doc_slug: str = ""
    scan_enabled: bool
    scan_top_n: int
    scan_min_change_pct: float
    scan_min_volume_usdt: float
    scan_exclude_symbols: list[str]
    use_ai: bool
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


# ──────────── Strategy Log ────────────

class StrategyLogOut(BaseModel):
    id: int
    strategy_id: int
    symbol: str
    prompt_sent: str
    ai_raw_response: str
    parsed_action: str
    parsed_confidence: int
    parsed_reasoning: str
    order_placed: bool
    order_id: str
    error_message: str
    created_at: datetime

    class Config:
        from_attributes = True


# ──────────── Trade ────────────

class TradeOut(BaseModel):
    id: int
    strategy_id: int
    symbol: str
    side: str
    action: str
    price: float
    quantity: float
    order_id: str
    tp_price: Optional[float]
    sl_price: Optional[float]
    pnl: Optional[float]
    fee: float
    status: str
    created_at: datetime

    class Config:
        from_attributes = True


# ──────────── Position ────────────

class PositionOut(BaseModel):
    id: int
    strategy_id: Optional[int]
    symbol: str
    side: str
    size: float
    avg_price: float
    unrealized_pnl: float
    leverage: int
    margin: float
    tp_price: Optional[float]
    sl_price: Optional[float]
    exchange: str = "LEGACY"
    environment: str = "LEGACY"
    source_trusted: Optional[bool] = None
    source_status: Optional[str] = None
    updated_at: datetime

    class Config:
        from_attributes = True


# ──────────── Prompt Templates ────────────

class PromptTemplateCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    description: str = ""
    content: str = Field(..., min_length=1)
    is_default: bool = False


class PromptTemplateUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    content: Optional[str] = None
    is_default: Optional[bool] = None


class PromptTemplateOut(BaseModel):
    id: int
    name: str
    description: str
    content: str
    is_default: bool
    created_at: Optional[datetime]
    updated_at: Optional[datetime]

    class Config:
        from_attributes = True


# ──────────── System Config ────────────

class SystemConfigUpdate(BaseModel):
    binance_live_api_key: Optional[str] = None
    binance_live_secret_key: Optional[str] = None
    binance_sim_api_key: Optional[str] = None
    binance_sim_secret_key: Optional[str] = None
    binance_proxy: Optional[str] = None
    bybit_live_api_key: Optional[str] = None
    bybit_live_secret_key: Optional[str] = None
    bybit_sim_api_key: Optional[str] = None
    bybit_sim_secret_key: Optional[str] = None
    bybit_proxy: Optional[str] = None
    okx_live_api_key: Optional[str] = None
    okx_live_secret_key: Optional[str] = None
    okx_live_passphrase: Optional[str] = None
    okx_sim_api_key: Optional[str] = None
    okx_sim_secret_key: Optional[str] = None
    okx_sim_passphrase: Optional[str] = None
    okx_simulated: Optional[bool] = None
    okx_proxy: Optional[str] = None
    ai_default_provider: Optional[str] = None
    ai_default_api_key: Optional[str] = None
    ai_default_base_url: Optional[str] = None
    ai_default_model: Optional[str] = None
    tg_bot_token: Optional[str] = None
    tg_chat_id: Optional[str] = None
    tg_proxy: Optional[str] = None


class SystemConfigOut(BaseModel):
    binance_live_api_key_set: bool = False
    binance_live_secret_key_set: bool = False
    binance_sim_api_key_set: bool = False
    binance_sim_secret_key_set: bool = False
    binance_proxy: str = ""
    bybit_live_api_key_set: bool = False
    bybit_live_secret_key_set: bool = False
    bybit_sim_api_key_set: bool = False
    bybit_sim_secret_key_set: bool = False
    bybit_proxy: str = ""
    okx_live_api_key_set: bool
    okx_live_secret_key_set: bool
    okx_live_passphrase_set: bool
    okx_sim_api_key_set: bool
    okx_sim_secret_key_set: bool
    okx_sim_passphrase_set: bool
    okx_live_credentials_status: str = "unconfigured"
    okx_sim_credentials_status: str = "unconfigured"
    okx_simulated: bool
    okx_proxy: str
    ai_default_provider: str
    ai_default_api_key_set: bool
    ai_default_base_url: str
    ai_default_model: str
    tg_bot_token_set: bool
    tg_chat_id: str
    tg_proxy: str
    encryption_warning: str = ""
    config_revision: int = 1
    updated_at: Optional[datetime]


# ──────────── Equity ────────────

class EquitySnapshotOut(BaseModel):
    total_equity: float
    available_balance: float
    timestamp: datetime

    class Config:
        from_attributes = True


# ──────────── Manual Actions ────────────

class ManualCloseRequest(BaseModel):
    symbol: str
    side: str  # 服务端严格归一化并校验仅允许 "long" | "short"
    exchange: Optional[str] = None
    environment: Optional[str] = None
    account_id: Optional[str] = None
    position_id: Optional[int] = None
    expected_config_revision: Optional[int] = None
    confirm_live: Optional[bool] = None
    idempotency_key: Optional[str] = None
    cancel_tpsl_if_flat: bool = True


class RunStrategyRequest(BaseModel):
    strategy_id: int
