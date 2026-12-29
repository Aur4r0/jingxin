"""Database models and initialization"""

import json
from app.time_utils import utc_now_naive
from sqlalchemy import (
    Column, Integer, String, Float, Boolean, Text, DateTime,
    ForeignKey, Index, create_engine, event, text, UniqueConstraint
)
from sqlalchemy.orm import declarative_base, relationship, sessionmaker

DATABASE_URL = "sqlite:///trading.db"

engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False})

# Enable WAL mode for better concurrent access
@event.listens_for(engine, "connect")
def set_sqlite_pragma(dbapi_connection, connection_record):
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA busy_timeout=10000")
    cursor.close()

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# ──────────────────── Models ────────────────────

class SystemConfig(Base):
    """Global system configuration (single row)"""
    __tablename__ = "system_config"

    id = Column(Integer, primary_key=True, default=1)
    # 实盘凭证
    okx_api_key_enc = Column(Text, default="")
    okx_secret_key_enc = Column(Text, default="")
    okx_passphrase_enc = Column(Text, default="")
    # 模拟盘凭证
    okx_sim_api_key_enc = Column(Text, default="")
    okx_sim_secret_key_enc = Column(Text, default="")
    okx_sim_passphrase_enc = Column(Text, default="")
    okx_simulated = Column(Boolean, default=True)
    okx_proxy = Column(String(500), default="")

    binance_live_api_key_enc = Column(Text, default="")
    binance_live_secret_key_enc = Column(Text, default="")
    binance_sim_api_key_enc = Column(Text, default="")
    binance_sim_secret_key_enc = Column(Text, default="")
    binance_proxy = Column(String(500), default="")

    bybit_live_api_key_enc = Column(Text, default="")
    bybit_live_secret_key_enc = Column(Text, default="")
    bybit_sim_api_key_enc = Column(Text, default="")
    bybit_sim_secret_key_enc = Column(Text, default="")
    bybit_proxy = Column(String(500), default="")

    ai_default_provider = Column(String(50), default="deepseek")
    ai_default_api_key_enc = Column(Text, default="")
    ai_default_base_url = Column(String(500), default="https://api.deepseek.com/v1")
    ai_default_model = Column(String(100), default="deepseek-chat")

    # Telegram notification (open position only)
    tg_bot_token_enc = Column(Text, default="")
    tg_chat_id = Column(String(200), default="")
    tg_proxy = Column(String(500), default="")

    # Global persistent emergency stop (P0-05)
    emergency_stop_active = Column(Boolean, default=False)
    emergency_stop_reason = Column(Text, default="")
    emergency_stop_scope = Column(Text, default="{}")
    emergency_stop_at = Column(DateTime, nullable=True)

    # Monotonic configuration revision for conditional sync writes (v2.1.3)
    config_revision = Column(Integer, default=1, nullable=False)

    updated_at = Column(DateTime, default=utc_now_naive, onupdate=utc_now_naive)


class Strategy(Base):
    """AI trading strategy"""
    __tablename__ = "strategies"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(200), nullable=False)
    enabled = Column(Boolean, default=False)
    exchange = Column(String(20), default="okx")
    execution_environment = Column(String(10), default="demo")  # demo | live
    live_enabled = Column(Boolean, default=False)

    # AI config (override global)
    ai_provider = Column(String(50), default="")  # empty = use global
    ai_api_key_enc = Column(Text, default="")
    ai_base_url = Column(String(500), default="")
    ai_model = Column(String(100), default="")

    # Prompt template
    prompt_template = Column(Text, nullable=False)

    # Trading pairs JSON array, e.g. ["BTC-USDT-SWAP","ETH-USDT-SWAP"]
    symbols_json = Column(Text, nullable=False, default="[]")

    # Schedule
    interval_minutes = Column(Integer, default=15)
    timeframe = Column(String(20), default="15m")

    # Risk parameters
    max_position_pct = Column(Float, default=10.0)  # % of equity per trade (legacy)
    position_usdt = Column(Float, default=100.0)    # Fixed USDT notional amount per trade
    risk_per_trade_pct = Column(Float, default=0.0) # 0 = off (legacy position_usdt); >0 = % of equity risked per trade
    leverage = Column(Integer, default=3)
    take_profit_pct = Column(Float, default=3.0)    # legacy, TP/SL now AI-determined
    stop_loss_pct = Column(Float, default=2.0)      # legacy
    min_confidence = Column(Integer, default=0)     # 0 = off
    cooldown_minutes = Column(Integer, default=0)   # 0 = off
    max_open_positions = Column(Integer, default=0) # 0 = unlimited
    max_daily_loss_pct = Column(Float, default=0.0) # > 0 = percentage cap; 0 does NOT bypass live ledger check unless daily_loss_protection_enabled is explicitly False
    daily_loss_protection_enabled = Column(Boolean, nullable=True, default=None) # None = Fail Closed in live; False = explicitly disabled (only when max_daily_loss_pct == 0); True = explicitly enabled
    min_rr_ratio = Column(Float, default=0.0)       # 0 = off
    max_consecutive_errors = Column(Integer, default=5)
    consecutive_errors = Column(Integer, default=0)
    last_error_reason = Column(Text, default="")
    last_error_at = Column(DateTime, nullable=True)
    doc_slug = Column(String(120), default="")      # optional linked strategies/*.md slug

    # 涨幅榜自动扫描
    scan_enabled = Column(Boolean, default=False)         # 是否启用涨幅榜扫描
    scan_top_n = Column(Integer, default=5)               # 扫描前N个涨幅币
    scan_min_change_pct = Column(Float, default=3.0)      # 最低涨幅%才纳入
    scan_min_volume_usdt = Column(Float, default=500000)  # 最低24h成交额
    scan_exclude_symbols = Column(Text, default="[]")     # 排除的币种JSON
    use_ai = Column(Boolean, default=True)                # False = 纯规则网格模式

    created_at = Column(DateTime, default=utc_now_naive)
    updated_at = Column(DateTime, default=utc_now_naive, onupdate=utc_now_naive)

    # Relationships
    logs = relationship("StrategyLog", back_populates="strategy", cascade="all, delete-orphan")
    trades = relationship("Trade", back_populates="strategy", cascade="all, delete-orphan")

    @property
    def symbols(self) -> list:
        try:
            return json.loads(self.symbols_json)
        except (json.JSONDecodeError, TypeError):
            return []

    @symbols.setter
    def symbols(self, value: list):
        self.symbols_json = json.dumps(value)


class StrategyLog(Base):
    """Execution log for each strategy run"""
    __tablename__ = "strategy_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    strategy_id = Column(Integer, ForeignKey("strategies.id"), nullable=False)
    symbol = Column(String(50), nullable=False)

    prompt_sent = Column(Text, default="")
    ai_raw_response = Column(Text, default="")
    parsed_action = Column(String(20), default="")  # long/short/hold/close_long/close_short
    parsed_confidence = Column(Integer, default=0)
    parsed_reasoning = Column(Text, default="")

    order_placed = Column(Boolean, default=False)
    order_id = Column(String(100), default="")
    error_message = Column(Text, default="")

    # Scope & decision tracing (P0-03, P0-04, Phase 5)
    exchange = Column(String(20), default="LEGACY")
    environment = Column(String(10), default="LEGACY")
    account_id = Column(String(80), default="LEGACY")
    execution_id = Column(String(64), default="")
    execution_status = Column(String(30), default="")
    candle_ts = Column(Integer, nullable=True)
    indicators_summary_json = Column(Text, default="")
    market_snapshot = Column(Text, nullable=True)
    risk_result = Column(String(30), default="")
    planned_price = Column(Float, nullable=True)
    fill_price = Column(Float, nullable=True)
    planned_quantity = Column(Float, nullable=True)
    filled_quantity = Column(Float, nullable=True)
    slippage_bps = Column(Float, nullable=True)
    fee_usdt = Column(Float, nullable=True)
    protection_status = Column(String(30), default="")
    order_lifecycle = Column(String(30), default="")
    duration_ms = Column(Integer, nullable=True)

    created_at = Column(DateTime, default=utc_now_naive)

    strategy = relationship("Strategy", back_populates="logs")


class Trade(Base):
    """Trade records"""
    __tablename__ = "trades"

    id = Column(Integer, primary_key=True, autoincrement=True)
    strategy_id = Column(Integer, ForeignKey("strategies.id"), nullable=False)
    symbol = Column(String(50), nullable=False)

    side = Column(String(20), nullable=False)  # long / short
    action = Column(String(20), nullable=False)  # open / close
    price = Column(Float, nullable=False)
    quantity = Column(Float, nullable=False)
    order_id = Column(String(100), default="")
    client_order_id = Column(String(64), default="")

    # TP/SL
    tp_price = Column(Float, nullable=True)
    sl_price = Column(Float, nullable=True)
    tp_order_id = Column(String(100), default="")
    sl_order_id = Column(String(100), default="")

    pnl = Column(Float, nullable=True)  # realized P&L for close trades
    fee = Column(Float, default=0.0)
    status = Column(String(20), default="submitted")  # 订单确认不代表已成交

    # Scope attribution (P0-03)
    exchange = Column(String(20), default="LEGACY")
    environment = Column(String(10), default="LEGACY")
    account_id = Column(String(80), default="LEGACY")
    execution_id = Column(String(64), default="")
    protection_state = Column(String(30), default="NONE")

    created_at = Column(DateTime, default=utc_now_naive)

    strategy = relationship("Strategy", back_populates="trades")


class ExecutionFill(Base):
    """交易所原始成交账本，与旧订单记录分离，避免重复统计。"""
    __tablename__ = "execution_fills"
    __table_args__ = (UniqueConstraint("environment", "account_key", "symbol", "order_id", "fill_id", name="uq_execution_fill"),)
    id = Column(Integer, primary_key=True)
    exchange = Column(String(20), default="okx")
    environment = Column(String(10), nullable=False)
    account_key = Column(String(64), nullable=False, index=True)
    strategy_id = Column(Integer, ForeignKey("strategies.id"), nullable=True)
    symbol = Column(String(50), nullable=False)
    order_id = Column(String(100), nullable=False)
    fill_id = Column(String(100), nullable=False)
    bill_id = Column(String(100), default="")
    side = Column(String(10), nullable=False)
    position_side = Column(String(10), default="")
    subtype = Column(String(20), default="")
    price = Column(String(80), nullable=False)
    contracts = Column(String(80), nullable=False)
    realized_pnl = Column(String(80), nullable=True)
    fee_signed = Column(String(80), nullable=True)
    funding_fee = Column(String(80), nullable=True)
    fee_currency = Column(String(20), default="")
    filled_at = Column(DateTime, nullable=False)
    # 旧订单未保存账户环境，不能仅凭 symbol 将成交归入某策略。
    source = Column(String(30), default="okx_fills_history")


class Position(Base):
    """Current positions (synced from OKX)"""
    __tablename__ = "positions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    strategy_id = Column(Integer, ForeignKey("strategies.id"), nullable=True)
    symbol = Column(String(50), nullable=False)
    side = Column(String(20), nullable=False)  # long / short
    size = Column(Float, default=0.0)
    avg_price = Column(Float, default=0.0)
    unrealized_pnl = Column(Float, default=0.0)
    leverage = Column(Integer, default=1)
    margin = Column(Float, default=0.0)

    tp_price = Column(Float, nullable=True)
    sl_price = Column(Float, nullable=True)

    exchange = Column(String(20), default="LEGACY")
    environment = Column(String(10), default="LEGACY")
    account_id = Column(String(80), default="LEGACY")

    sync_batch_id = Column(String(64), default="", nullable=False)
    sync_generation = Column(Integer, default=0, nullable=False)
    unrealized_pnl_explicit = Column(Integer, default=0, nullable=False)
    synced_at = Column(DateTime, nullable=True)

    updated_at = Column(DateTime, default=utc_now_naive, onupdate=utc_now_naive)


class EquitySnapshot(Base):
    """Periodic equity snapshots for chart"""
    __tablename__ = "equity_snapshots"

    id = Column(Integer, primary_key=True, autoincrement=True)
    total_equity = Column(Float, nullable=False)
    available_balance = Column(Float, default=0.0)
    exchange = Column(String(20), default="LEGACY")
    environment = Column(String(10), default="LEGACY")
    account_id = Column(String(80), default="LEGACY")
    sync_batch_id = Column(String(64), default="", nullable=False)
    config_revision = Column(Integer, default=0, nullable=False)
    timestamp = Column(DateTime, default=utc_now_naive)


class PositionSyncScope(Base):
    """Persistent per-scope position sync provenance & generation anchor (v2.1.3)."""
    __tablename__ = "position_sync_scopes"
    __table_args__ = (
        UniqueConstraint("exchange", "environment", "account_id", name="uq_position_sync_scope"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    exchange = Column(String(20), nullable=False)
    environment = Column(String(10), nullable=False)
    account_id = Column(String(80), nullable=False)
    current_generation = Column(Integer, nullable=False, default=0)
    last_ok_batch_id = Column(String(64), nullable=False, default="")
    last_ok_generation = Column(Integer, nullable=False, default=0)
    last_ok_at = Column(DateTime, nullable=True)
    last_ok_expected_count = Column(Integer, nullable=True)
    last_ok_keys_hash = Column(String(64), nullable=False, default="")
    last_ok_config_revision = Column(Integer, nullable=False, default=0)
    last_attempt_batch_id = Column(String(64), nullable=False, default="")
    last_attempt_status = Column(String(30), nullable=False, default="NEVER_SYNCED")
    last_attempt_at = Column(DateTime, nullable=True)
    last_error_message = Column(Text, nullable=False, default="")
    updated_at = Column(DateTime, default=utc_now_naive, onupdate=utc_now_naive)


class PositionSyncBatch(Base):
    """Persistent audit log of position sync attempts and committed batches (v2.1.3)."""
    __tablename__ = "position_sync_batches"
    __table_args__ = (
        UniqueConstraint("exchange", "environment", "account_id", "generation", name="uq_position_sync_batch_scope_gen"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    batch_id = Column(String(64), unique=True, nullable=False)
    exchange = Column(String(20), nullable=False)
    environment = Column(String(10), nullable=False)
    account_id = Column(String(80), nullable=False)
    source_exchange = Column(String(20), nullable=False)
    source_environment = Column(String(10), nullable=False)
    source_account_id = Column(String(80), nullable=False)
    config_revision = Column(Integer, nullable=False, default=0)
    generation = Column(Integer, nullable=False)
    status = Column(String(30), nullable=False)  # OK | FAILED | ABORTED_CONFIG_CHANGED
    expected_count = Column(Integer, nullable=True)
    expected_keys_hash = Column(String(64), nullable=False, default="")
    started_at = Column(DateTime, default=utc_now_naive)
    completed_at = Column(DateTime, default=utc_now_naive)
    writer_pid = Column(Integer, nullable=False, default=0)
    error_message = Column(Text, nullable=False, default="")


class PromptTemplate(Base):
    """Reusable prompt templates"""
    __tablename__ = "prompt_templates"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(200), nullable=False)
    description = Column(String(500), default="")
    content = Column(Text, nullable=False)
    is_default = Column(Boolean, default=False)
    created_at = Column(DateTime, default=utc_now_naive)
    updated_at = Column(DateTime, default=utc_now_naive, onupdate=utc_now_naive)


class BacktestRun(Base):
    """Persisted offline backtest runs for comparison and K-line replay."""
    __tablename__ = "backtest_runs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    doc_slug = Column(String(120), default="")
    symbol = Column(String(50), nullable=False)
    timeframe = Column(String(20), default="15m")
    bars_tested = Column(Integer, default=0)
    net_pnl = Column(Float, default=0.0)
    return_pct = Column(Float, default=0.0)
    win_rate_pct = Column(Float, default=0.0)
    max_drawdown_pct = Column(Float, default=0.0)
    total_trades = Column(Integer, default=0)
    params_json = Column(Text, default="{}")
    result_json = Column(Text, default="{}")
    created_at = Column(DateTime, default=utc_now_naive)


class ExecutionIntent(Base):
    """Persistent trade intent and dual-dimension order/protection state machine (P1-03 & P1-04)."""
    __tablename__ = "execution_intents"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_execution_intent_idempotency"),
        Index(
            "uq_intents_one_active_close",
            "exchange", "environment", "account_id", "strategy_id", "symbol", "side", "action",
            unique=True,
            sqlite_where=text(
                "action IN ('close_long', 'close_short') "
                "AND order_state IN ('RISK_APPROVED', 'SUBMITTING', 'SUBMITTED', 'PARTIALLY_FILLED', 'UNKNOWN')"
            ),
        ),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    intent_id = Column(String(64), unique=True, nullable=False)
    idempotency_key = Column(String(128), nullable=False)
    client_order_id = Column(String(64), nullable=False, index=True)

    exchange = Column(String(20), nullable=False)
    environment = Column(String(10), nullable=False)
    account_id = Column(String(80), nullable=False)
    strategy_id = Column(Integer, ForeignKey("strategies.id"), nullable=True)
    execution_id = Column(String(64), default="")

    symbol = Column(String(50), nullable=False)
    action = Column(String(20), nullable=False)  # open_long / open_short / close_long / close_short
    side = Column(String(10), nullable=False)    # long / short
    signal_candle_ts = Column(Integer, nullable=True)
    position_batch_id = Column(String(64), default="", nullable=False)

    order_state = Column(String(30), nullable=False, default="CREATED")
    protection_state = Column(String(30), nullable=False, default="NONE")

    requested_quantity = Column(String(80), default="0")
    filled_quantity = Column(String(80), default="0")
    protected_quantity = Column(String(80), default="0")
    tp_protected_quantity = Column(String(80), default="0")
    sl_protected_quantity = Column(String(80), default="0")
    planned_price = Column(String(80), default="0")
    average_fill_price = Column(String(80), default="")
    tp_price = Column(String(80), default="")
    sl_price = Column(String(80), default="")

    exchange_order_id = Column(String(100), default="")
    tp_order_id = Column(String(100), default="")
    sl_order_id = Column(String(100), default="")
    fee_usdt = Column(String(80), default="0")
    error_message = Column(Text, default="")

    created_at = Column(DateTime, default=utc_now_naive)
    updated_at = Column(DateTime, default=utc_now_naive, onupdate=utc_now_naive)


class IntentFill(Base):
    """Deduplicated fill ledger correlated to ExecutionIntent for provable fill accumulation."""
    __tablename__ = "intent_fills"
    __table_args__ = (
        UniqueConstraint(
            "exchange", "environment", "account_id", "symbol", "exchange_order_id", "fill_id",
            name="uq_intent_fill_dedup",
        ),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    intent_id = Column(String(64), ForeignKey("execution_intents.intent_id"), nullable=False, index=True)
    exchange = Column(String(20), nullable=False)
    environment = Column(String(10), nullable=False)
    account_id = Column(String(80), nullable=False)
    strategy_id = Column(Integer, ForeignKey("strategies.id"), nullable=True)
    symbol = Column(String(50), nullable=False)
    side = Column(String(10), nullable=False)       # long / short
    action = Column(String(20), nullable=False)     # open_long / open_short / close_long / close_short
    exchange_order_id = Column(String(100), nullable=False)
    fill_id = Column(String(100), nullable=False)
    quantity = Column(String(80), nullable=False)
    price = Column(String(80), default="0", nullable=False)
    fee_usdt = Column(String(80), default="0", nullable=False)
    filled_at = Column(DateTime, default=utc_now_naive)
    created_at = Column(DateTime, default=utc_now_naive)


class ProtectionOrder(Base):
    """Independent TP/SL multi-order tracking linked to an ExecutionIntent (v2.1.2 P1-01)."""
    __tablename__ = "protection_orders"

    id = Column(Integer, primary_key=True, autoincrement=True)
    intent_id = Column(String(64), ForeignKey("execution_intents.intent_id"), nullable=False, index=True)
    exchange = Column(String(20), nullable=False)
    environment = Column(String(10), nullable=False)
    account_id = Column(String(80), nullable=False)
    symbol = Column(String(50), nullable=False)
    side = Column(String(10), nullable=False)           # position side: long / short
    leg = Column(String(10), nullable=False)            # "tp" | "sl"
    exchange_order_id = Column(String(100), default="", nullable=False)
    client_order_id = Column(String(64), default="", nullable=False)
    trigger_price = Column(String(80), default="", nullable=False)
    quantity = Column(String(80), default="0", nullable=False)
    status = Column(String(20), default="ACTIVE", nullable=False)  # ACTIVE | UNKNOWN | CANCELLED | FILLED | FAILED
    error_message = Column(Text, default="", nullable=False)
    created_at = Column(DateTime, default=utc_now_naive)
    updated_at = Column(DateTime, default=utc_now_naive, onupdate=utc_now_naive)


class VerifiedFlatHistory(Base):
    """只在实际回查成交并核对空仓后生成，旧库不得推导填充。"""
    __tablename__ = "verified_flat_history"
    exchange = Column(String(20), primary_key=True)
    environment = Column(String(10), primary_key=True)
    account_id = Column(String(80), primary_key=True)
    symbol = Column(String(50), primary_key=True)
    side = Column(String(10), primary_key=True)
    cutoff = Column(DateTime, nullable=False)
    digest = Column(String(64), nullable=False)


class CloseFillCheckpoint(Base):
    """OKX 合约成交连续覆盖区间及尚未完成的向前翻页进度。"""
    __tablename__ = "close_fill_checkpoints"

    exchange = Column(String(20), primary_key=True)
    environment = Column(String(10), primary_key=True)
    account_id = Column(String(80), primary_key=True)
    symbol = Column(String(50), primary_key=True)
    origin_ms = Column(Integer, nullable=False)
    begin_ms = Column(Integer, nullable=False)
    pending_ms = Column(Integer, nullable=True)
    pending_head = Column(String(80), nullable=True)
    verified_head = Column(String(80), nullable=True)
    after = Column(String(80), nullable=True)
    version = Column(Integer, nullable=False)
    __mapper_args__ = {"version_id_col": version}


class LedgerSyncState(Base):
    """Persistent scoped ledger sync state per (exchange, environment, account_id) (v2.1.2 P0-01)."""
    __tablename__ = "ledger_sync_states"
    __table_args__ = (
        UniqueConstraint("exchange", "environment", "account_id", name="uq_ledger_sync_state_scope"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    exchange = Column(String(20), nullable=False)
    environment = Column(String(10), nullable=False)
    account_id = Column(String(80), nullable=False)
    status = Column(String(20), nullable=False, default="NEVER_SYNCED")
    last_attempt_at = Column(DateTime, nullable=True)
    last_success_at = Column(DateTime, nullable=True)
    covered_utc_day_start = Column(DateTime, nullable=True)
    covered_utc_day_end = Column(DateTime, nullable=True)
    is_complete = Column(Boolean, default=False, nullable=False)
    error_message = Column(Text, default="", nullable=False)
    updated_at = Column(DateTime, default=utc_now_naive, onupdate=utc_now_naive)


class RiskEvent(Base):
    """Structured audit log of risk events, circuit breakers, and manual interventions."""
    __tablename__ = "risk_events"

    id = Column(Integer, primary_key=True, autoincrement=True)
    exchange = Column(String(20), default="LEGACY")
    environment = Column(String(10), default="LEGACY")
    account_id = Column(String(80), default="LEGACY")
    strategy_id = Column(Integer, ForeignKey("strategies.id"), nullable=True)
    execution_id = Column(String(64), default="")
    event_type = Column(String(40), nullable=False)
    severity = Column(String(20), default="warning")  # info | warning | critical
    symbol = Column(String(50), default="")
    message = Column(Text, default="")
    details_json = Column(Text, default="{}")
    created_at = Column(DateTime, default=utc_now_naive)


class EmergencyOperation(Base):
    """Persistent idempotent record of emergency stop / close-all operations (P0-05)."""
    __tablename__ = "emergency_operations"

    id = Column(Integer, primary_key=True, autoincrement=True)
    operation_id = Column(String(64), unique=True, nullable=False)
    idempotency_key = Column(String(128), unique=True, nullable=False)
    action = Column(String(30), nullable=False)  # pause | close_all | resume
    scope_json = Column(Text, default="{}")
    status = Column(String(30), nullable=False, default="SUBMITTED")
    result_json = Column(Text, default="{}")
    created_at = Column(DateTime, default=utc_now_naive)
    updated_at = Column(DateTime, default=utc_now_naive, onupdate=utc_now_naive)


class CandleCache(Base):
    """Cached public OHLCV bars for fast date-range backtesting."""
    __tablename__ = "candle_cache"
    __table_args__ = (UniqueConstraint("exchange", "symbol", "timeframe", "ts", name="uq_candle_cache"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    exchange = Column(String(20), nullable=False, default="okx")
    symbol = Column(String(50), nullable=False, index=True)
    timeframe = Column(String(20), nullable=False)
    ts = Column(Integer, nullable=False, index=True)
    o = Column(Float, nullable=False)
    h = Column(Float, nullable=False)
    l = Column(Float, nullable=False)
    c = Column(Float, nullable=False)
    v = Column(Float, nullable=False)


def init_db():
    Base.metadata.create_all(bind=engine)
    # 简单迁移：为已有表添加新列
    _migrate_add_columns()
    db = SessionLocal()
    try:
        cfg = db.query(SystemConfig).first()
        if not cfg:
            db.add(SystemConfig(id=1))
            db.commit()
        # 种子：内置模板
        _seed_prompt_templates(db)
    finally:
        db.close()


def _seed_prompt_templates(db):
    """Seed built-in prompt templates; add any missing ones by name."""
    from app.routers.strategies import DEFAULT_PROMPT_TEMPLATE

    _SIMPLE_TEMPLATE = (
        "你是一位加密货币交易分析师。\n\n"
        "交易对: {symbol}\n当前价格: {current_price}\n\n"
        "最近K线数据:\n{klines}\n\n"
        "技术指标:\n- RSI(14): {rsi}\n"
        "- 布林带: 上轨={bb_upper}, 中轨={bb_middle}, 下轨={bb_lower}\n"
        "- MACD: {macd}, Signal: {macd_signal}, Histogram: {macd_histogram}\n"
        "- 成交量均值: {avg_volume}, 最新: {last_volume}\n\n"
        "持仓信息: {position_info}\n账户权益: {equity}\n\n"
        '请根据以上信息给出交易建议，只输出JSON：\n'
        '{{"action":"long/short/close_long/close_short/hold",'
        '"symbol":"{symbol}","confidence":0-100,"reasoning":"理由"}}'
    )

    _SCALPING_TEMPLATE = (
        "你是一位专注于高频合约网格剥头皮的交易机器人。\n\n"
        "交易对: {symbol}  当前价格: {current_price}\n\n"
        "=== 技术指标 ===\n"
        "RSI(14): {rsi}\n"
        "布林带: 上轨={bb_upper}  中轨={bb_middle}  下轨={bb_lower}\n"
        "布林带位置(0-100): {bb_position}  带宽(占价格%): {bb_width_pct:.2f}%\n"
        "MACD: {macd}  Signal: {macd_signal}  柱: {macd_histogram}\n"
        "成交量: 均值={avg_volume}  最新={last_volume}（放量比={volume_ratio:.2f}x）\n\n"
        "=== 最近5根K线(高,低,收,量) ===\n"
        "{klines}\n\n"
        "=== 持仓 ===\n"
        "{position_info}\n账户权益: {equity}\n\n"
        "=== 剥头皮决策规则（严格执行） ===\n"
        "1. 优先看布林带位置(bb_position)和带宽：\n"
        "   - bb_position ≥ 80 且 RSI ≥ 60：强超买，开空(short)，TP=中轨，SL=上轨+带宽*0.25\n"
        "   - bb_position ≤ 20 且 RSI ≤ 40：强超卖，开多(long)，TP=中轨，SL=下轨-带宽*0.25\n"
        "   - bb_position ≥ 70 且 RSI ≥ 55 且带宽<1%：中超买但带宽窄，谨慎开空，confidence≤55\n"
        "   - bb_position ≤ 30 且 RSI ≤ 45 且带宽<1%：中超卖但带宽窄，谨慎开多，confidence≤55\n"
        "2. 持仓管理：\n"
        "   - 持多仓：bb_position ≥ 60 → close_long（已到中轨上方止盈）\n"
        "   - 持空仓：bb_position ≤ 40 → close_short（已到中轨下方止盈）\n"
        "3. 带宽 < 0.5% 时市场极度盘整，所有方向输出 hold，confidence=0\n"
        "4. 成交量放量(volume_ratio ≥ 1.5)可适当提高confidence(+10)\n"
        "5. TP/SL 必须合理：多仓 tp > current_price > sl；空仓 tp < current_price < sl\n\n"
        "只输出纯JSON，不要markdown代码块，格式严格如下：\n"
        '{{"action":"long/short/close_long/close_short/hold",'
        '"symbol":"{symbol}",'
        '"confidence":0-100,'
        '"tp_price":数字或null,'
        '"sl_price":数字或null,'
        '"reasoning":"一句话理由"}}'
    )

    templates_data = [
        {
            "name": "增强版短线反转策略",
            "description": "包含布林带位置、成交量趋势、上影线分析的完整策略模板（推荐）",
            "content": DEFAULT_PROMPT_TEMPLATE,
            "is_default": True,
        },
        {
            "name": "基础分析模板",
            "description": "简洁的基础技术分析模板，适合快速测试",
            "content": _SIMPLE_TEMPLATE,
            "is_default": False,
        },
        {
            "name": "高频剥头皮·合约网格",
            "description": "短频快进快出，依据布林带位置自动剥头皮，TP=中轨，适合震荡行情",
            "content": _SCALPING_TEMPLATE,
            "is_default": False,
        },
    ]

    existing_names = {r.name for r in db.query(PromptTemplate.name).all()}
    added = False
    for td in templates_data:
        if td["name"] not in existing_names:
            # 新模板不抢占 is_default 标志
            if db.query(PromptTemplate).count() > 0:
                td = dict(td, is_default=False)
            db.add(PromptTemplate(**td))
            added = True
    if added:
        db.commit()


def _migrate_add_columns():
    """Run idempotent SQLite migrations via app.migrations."""
    from app.migrations import run_sqlite_migrations
    db_path = DATABASE_URL.replace("sqlite:///", "")
    run_sqlite_migrations(db_path)
