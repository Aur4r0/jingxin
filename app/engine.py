"""Strategy execution engine and scheduler"""

import json
import logging
import math
import os
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from threading import Lock

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger

from app.models import (
    SessionLocal, Strategy, StrategyLog, Trade, Position, EquitySnapshot, ExecutionFill,
    ExecutionIntent, PositionSyncScope, PositionSyncBatch, SystemConfig, RiskEvent,
)
from app.exchange import (
    fetch_ohlcv, fetch_ticker, fetch_balance, fetch_positions,
    place_order, close_position, place_tp_sl, fetch_top_gainers, get_exchange,
    cancel_position_tpsl, fetch_open_orders,
)
from app.adapters.factory import get_adapter
from app.exceptions import ConfigurationError, redact_sensitive
from app.execution.context import (
    build_execution_context,
    normalize_environment,
    normalize_exchange,
    resolve_strategy_environment,
)
from app.execution.result import (
    ExecutionStatus,
    StrategyExecutionResult,
    SymbolExecutionResult,
)
from app.decimal_utils import to_decimal
from app.execution.runner import (
    compute_risk_based_notional,
    execute_close_with_adapter,
    execute_open_with_adapter,
)
from app.risk.account_limits import account_risk_coordinator
from app.time_utils import utc_day_start_naive, utc_now, utc_now_naive
from app.indicators import _price_fmt, calc_indicators, format_klines
from app.ai_client import call_ai
from app.runtime_status import snapshot as runtime_snapshot
from app.risk_guard import check_open_risk, make_client_order_id, size_order_with_contract

logger = logging.getLogger(__name__)

scheduler = BackgroundScheduler(daemon=True)


AI_TPSL_APPENDIX = """

【硬性输出要求（系统附加）】：
- 当 action 为 \"long\" 或 \"short\" 时，必须返回 tp_price 和 sl_price，且为数字。
- 当 action 为 \"close_long\"、\"close_short\" 或 \"hold\" 时，tp_price 和 sl_price 返回 null。
- 仅输出 JSON，不要输出其他文本。
"""

MARKET_SNAPSHOT_SCHEMA_VERSION = 1
MARKET_SNAPSHOT_MAX_CANDLES = 120
MARKET_SNAPSHOT_MAX_BYTES = 16384

_SNAPSHOT_CORE_INDICATOR_KEYS = (
    "rsi",
    "bb_upper",
    "bb_middle",
    "bb_lower",
    "bb_position",
    "bb_width_pct",
    "macd",
    "macd_signal",
    "macd_histogram",
    "macd_cross",
    "avg_volume",
    "last_volume",
    "volume_change",
    "volume_ratio",
    "volume_trend",
    "upper_shadow_ratio",
    "lower_shadow_ratio",
    "upper_shadow_body_ratio",
    "change_20_pct",
    "trend_20",
)


def _sanitize_finite_number(value):
    """Return finite float, or None for NaN/Inf/booleans/invalid values."""
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _sanitize_snapshot_indicator(value):
    """Sanitize an indicator value for strict JSON serialization."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value if math.isfinite(float(value)) else None
    if isinstance(value, str):
        return value[:64]
    return _sanitize_finite_number(value)


def _compact_closed_candles(candles, max_candles: int = MARKET_SNAPSHOT_MAX_CANDLES) -> list[list]:
    """Convert closed OHLCV candles to compact finite [ts, o, h, l, c, v] rows (up to max_candles)."""
    if not candles or max_candles <= 0:
        return []
    tail = list(candles)[-max_candles:]
    compact: list[list] = []
    for row in tail:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            continue
        ts_num = _sanitize_finite_number(row[0])
        o_num = _sanitize_finite_number(row[1])
        h_num = _sanitize_finite_number(row[2])
        l_num = _sanitize_finite_number(row[3])
        c_num = _sanitize_finite_number(row[4])
        if None in (ts_num, o_num, h_num, l_num, c_num):
            continue
        v_num = _sanitize_finite_number(row[5])
        compact.append([
            int(ts_num),
            o_num,
            h_num,
            l_num,
            c_num,
            0.0 if v_num is None else v_num,
        ])
    return compact


def build_market_snapshot(
    *,
    symbol: str,
    timeframe: str,
    exchange: str,
    environment: str,
    current_price,
    indicators: dict | None,
    candles: list | None,
    candle_ts=None,
    max_candles: int = MARKET_SNAPSHOT_MAX_CANDLES,
    max_bytes: int = MARKET_SNAPSHOT_MAX_BYTES,
) -> str | None:
    """Safely build compact, strict-JSON market snapshot for StrategyLog replay.

    - Cleans NaN/Inf non-finite numbers (serializes with allow_nan=False).
    - Keeps at most max_candles (default 120) closed [ts, o, h, l, c, v] rows.
    - Strictly enforces max_bytes UTF-8 cap by trimming oldest candles if needed.
    - Never raises: degrades to None on any construction error.
    """
    try:
        if max_bytes <= 0:
            return None

        clean_price = _sanitize_finite_number(current_price)
        clean_candle_ts_num = _sanitize_finite_number(candle_ts)
        clean_candle_ts = int(clean_candle_ts_num) if clean_candle_ts_num is not None else None

        clean_indicators: dict = {}
        if isinstance(indicators, dict):
            for key in _SNAPSHOT_CORE_INDICATOR_KEYS:
                if key in indicators:
                    clean_indicators[key] = _sanitize_snapshot_indicator(indicators.get(key))

        compact_candles = _compact_closed_candles(candles, max_candles=max_candles)

        payload = {
            "version": MARKET_SNAPSHOT_SCHEMA_VERSION,
            "symbol": str(symbol or ""),
            "timeframe": str(timeframe or ""),
            "exchange": str(exchange or ""),
            "environment": str(environment or ""),
            "candle_ts": clean_candle_ts,
            "current_price": clean_price,
            "indicators": clean_indicators,
            "candles": compact_candles,
        }

        def _dump(obj: dict) -> str:
            return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False)

        raw = _dump(payload)
        if len(raw.encode("utf-8")) <= max_bytes:
            return raw

        # Trim oldest candles (keep most recent) via binary search for exact max fit
        if compact_candles:
            lo, hi = 0, len(compact_candles) - 1
            best_raw = None
            while lo <= hi:
                mid = (lo + hi) // 2
                payload["candles"] = compact_candles[-mid:] if mid > 0 else []
                candidate = _dump(payload)
                if len(candidate.encode("utf-8")) <= max_bytes:
                    best_raw = candidate
                    lo = mid + 1
                else:
                    hi = mid - 1
            if best_raw is not None:
                return best_raw

        # Still over budget even with empty candles: drop indicators as last resort
        payload["candles"] = []
        payload["indicators"] = {}
        raw = _dump(payload)
        if len(raw.encode("utf-8")) <= max_bytes:
            return raw

        return None
    except Exception as exc:
        logger.warning("Failed to build market_snapshot: %s", redact_sensitive(exc))
        return None


def _to_float(value, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _fee_cost(order) -> float:
    fee = _as_dict(_as_dict(order).get("fee"))
    return _to_float(fee.get("cost"), 0.0)


def _with_tpsl_instruction(prompt: str) -> str:
    """Append strict TP/SL output requirement for all strategies."""
    base = prompt or ""
    return f"{base.rstrip()}\n{AI_TPSL_APPENDIX}" if base.strip() else AI_TPSL_APPENDIX.strip()


def _extract_usdt_balance(balance: dict) -> tuple[float, float]:
    """Extract USDT total/free from different ccxt/OKX balance structures."""
    if not isinstance(balance, dict):
        return 0.0, 0.0

    total_candidates = [
        balance.get("total", {}).get("USDT"),
        balance.get("USDT", {}).get("total"),
    ]
    free_candidates = [
        balance.get("free", {}).get("USDT"),
        balance.get("USDT", {}).get("free"),
    ]

    info = balance.get("info", {})
    if isinstance(info, dict):
        data = info.get("data", [])
        if isinstance(data, list) and data:
            d0 = data[0] if isinstance(data[0], dict) else {}
            # Unified account may only expose totalEq/adjEq at account level.
            total_candidates.extend([d0.get("totalEq"), d0.get("adjEq")])
            free_candidates.extend([d0.get("adjEq")])

            details = d0.get("details", [])
            if isinstance(details, list):
                # Prefer USDT detail if present.
                for d in details:
                    if not isinstance(d, dict):
                        continue
                    if d.get("ccy") == "USDT":
                        total_candidates.extend([d.get("eq"), d.get("eqUsd"), d.get("cashBal")])
                        free_candidates.extend([d.get("availEq"), d.get("availBal")])
                        break

                # Fallback: if no USDT detail, aggregate eqUsd from all currencies.
                if not any(_to_float(x) > 0 for x in total_candidates):
                    usd_sum = 0.0
                    for d in details:
                        if isinstance(d, dict):
                            usd_sum += _to_float(d.get("eqUsd"), 0.0)
                    if usd_sum > 0:
                        total_candidates.append(usd_sum)

    equity = 0.0
    for item in total_candidates:
        v = _to_float(item)
        if v > 0:
            equity = v
            break

    available = 0.0
    for item in free_candidates:
        v = _to_float(item)
        if v > 0:
            available = v
            break

    return equity, available


def _normalize_symbol(symbol: str) -> str:
    s = (symbol or "").upper().strip()
    if not s:
        return ""
    # ccxt position symbol may be like BTC/USDT:USDT, normalize to BTC-USDT-SWAP
    if "/" in s and ":" in s:
        base_quote = s.split(":", 1)[0].replace("/", "-")
        return f"{base_quote}-SWAP"
    return s


def _normalize_side(side: str) -> str:
    s = (side or "").lower().strip()
    if s in ("buy", "long"):
        return "long"
    if s in ("sell", "short"):
        return "short"
    return s


def _get_market_specs(symbol: str) -> tuple[float, object, float]:
    """Return (min_amount, precision, contract_size) for a symbol.

    For OKX SWAP, `amount` is contract size (number of contracts), not base coin amount.
    """
    exchange = get_exchange()
    min_amount = 0.0
    precision = None
    contract_size = 1.0

    try:
        market = exchange.market(symbol)
        if isinstance(market, dict):
            min_amount = _to_float((market.get("limits", {}).get("amount", {}) or {}).get("min"), 0.0)
            precision = (market.get("precision", {}) or {}).get("amount")
            contract_size = _to_float(
                market.get("contractSize")
                or (market.get("info", {}) or {}).get("ctVal"),
                1.0,
            )
    except Exception:
        # Fallback defaults when market metadata is unavailable.
        pass

    if contract_size <= 0:
        contract_size = 1.0

    return min_amount, precision, contract_size


def _get_price_tick_size(symbol: str) -> float:
    """Return the minimum price increment for a symbol."""
    exchange = get_exchange()
    tick_size = 0.0001

    try:
        market = exchange.market(symbol)
        if isinstance(market, dict):
            raw_precision = (market.get("precision", {}) or {}).get("price")
            if isinstance(raw_precision, int):
                tick_size = 10 ** (-raw_precision) if raw_precision >= 0 else tick_size
            else:
                precision_value = _to_float(raw_precision, 0.0)
                if precision_value > 0:
                    tick_size = precision_value if precision_value < 1 else 10 ** (-int(precision_value))
    except Exception:
        pass

    return tick_size if tick_size > 0 else 0.0001


def _adjust_tpsl_prices(symbol: str, side: str, current_price: float, tp_price: float, sl_price: float) -> tuple[float, float] | None:
    """Validate and nudge borderline TP/SL values. Returns None if direction is fundamentally wrong."""
    tick_size = _get_price_tick_size(symbol)

    # For short: TP should be < current_price, SL should be > current_price.
    # For long: TP should be > current_price, SL should be < current_price.
    # Only nudge if within ~0.5% of boundary (a few ticks worth), reject if direction is fundamentally wrong.
    boundary_tolerance = current_price * 0.005  # 0.5%

    if side == "long":
        # TP must be > current_price for long (profit when price goes up)
        if tp_price < current_price - boundary_tolerance:
            return None  # Fundamentally wrong direction
        if tp_price <= current_price:
            tp_price = current_price + tick_size  # Nudge up by one tick

        # SL must be < current_price for long (loss when price goes down)
        if sl_price > current_price + boundary_tolerance:
            return None  # Fundamentally wrong direction
        if sl_price >= current_price:
            sl_price = current_price - tick_size  # Nudge down by one tick

    elif side == "short":
        # TP must be < current_price for short (profit when price goes down)
        if tp_price > current_price + boundary_tolerance:
            return None  # Fundamentally wrong direction
        if tp_price >= current_price:
            tp_price = current_price - tick_size  # Nudge down by one tick

        # SL must be > current_price for short (loss when price goes up)
        if sl_price < current_price - boundary_tolerance:
            return None  # Fundamentally wrong direction
        if sl_price <= current_price:
            sl_price = current_price + tick_size  # Nudge up by one tick

    try:
        exchange = get_exchange()
        tp_price = float(exchange.price_to_precision(symbol, tp_price))
        sl_price = float(exchange.price_to_precision(symbol, sl_price))
    except Exception:
        tp_price = round(tp_price, 8)
        sl_price = round(sl_price, 8)

    return tp_price, sl_price


def _normalize_order_amount(symbol: str, amount: float) -> tuple[float, float, object]:
    """Normalize contract amount by exchange precision and return (normalized, min_amount, precision)."""
    exchange = get_exchange()
    min_amount, precision, _ = _get_market_specs(symbol)

    normalized = amount
    try:
        normalized = float(exchange.amount_to_precision(symbol, amount))
    except Exception:
        # Fallback rounding when precision conversion is unavailable.
        normalized = round(amount, 8)

    return normalized, min_amount, precision


def reconcile_unfinished_intents_job() -> list[dict]:
    """Reconcile all unfinished or unprotected ExecutionIntents across configured accounts (P1-04)."""
    from app.execution.order_service import order_service
    from app.runtime_status import record

    db = SessionLocal()
    touched_scopes: set[tuple[str, str, str]] = set()
    try:
        cfg = db.query(SystemConfig).first()

        def _resolve_adapter(exchange: str, environment: str, account_id: str):
            ctx, creds = build_execution_context(cfg, exchange=exchange, environment=environment)
            touched_scopes.add((ctx.exchange, ctx.environment, account_id or ctx.account_id))
            if account_id and ctx.account_id != account_id:
                raise ConfigurationError(
                    f"账户凭据与未完成意图不匹配 ({exchange}/{environment})，拒绝盲目对账"
                )
            creds.require_complete()
            return get_adapter(ctx, creds, public_only=False)

        reports = order_service.recover_unfinished_intents(db, _resolve_adapter)
        failed = [r for r in reports if r.get("error")]
        if failed:
            msg = f"未完成订单对账存在 {len(failed)} 项异常，已阻断相关账户开仓"
            record("reconciliation", False, msg)
            severity = "warning"
        else:
            msg = f"未完成订单对账正常（处理 {len(reports)} 笔）"
            record("reconciliation", True, msg)
            severity = "info"

        try:
            if touched_scopes:
                for ex, env, acct in sorted(touched_scopes):
                    db.add(RiskEvent(
                        exchange=ex,
                        environment=env,
                        account_id=acct,
                        event_type="reconciliation",
                        severity=severity,
                        message=msg,
                    ))
            else:
                db.add(RiskEvent(
                    exchange="ALL",
                    environment="ALL",
                    account_id="ALL",
                    event_type="reconciliation",
                    severity=severity,
                    message=msg,
                ))
            db.commit()
        except Exception:
            db.rollback()
            logger.debug("记录对账 RiskEvent 失败（不影响对账结果）", exc_info=True)

        return reports
    except Exception as exc:
        logger.warning("Unfinished intent reconciliation warning: %s", redact_sensitive(exc))
        record("reconciliation", False, f"未完成订单对账异常: {redact_sensitive(exc)}")
        return []
    finally:
        db.close()


def start_scheduler():
    """Initialize and start the scheduler: recover reservations -> reconcile intents -> start jobs."""
    if scheduler.running:
        return
    db = SessionLocal()
    try:
        restored = account_risk_coordinator.recover_from_db(db)
        if restored:
            logger.info("Restored %d active/unknown order risk reservations", restored)
    except Exception as exc:
        logger.warning("Reservation recovery warning: %s", redact_sensitive(exc))
    finally:
        db.close()

    # P1-04: Reconcile unfinished intents BEFORE scheduling any automatic strategy opens!
    reconcile_unfinished_intents_job()

    scheduler.start()
    reload_all_jobs()
    logger.info("Scheduler started")


def stop_scheduler():
    if scheduler.running:
        scheduler.shutdown(wait=True)


_TIMEFRAME_MINUTES: dict[str, int] = {
    "1m": 1,
    "3m": 3,
    "5m": 5,
    "15m": 15,
    "30m": 30,
    "1h": 60,
    "2h": 120,
    "4h": 240,
    "6h": 360,
    "12h": 720,
    "1d": 1440,
}


def _resolve_utc_aligned_period_minutes(
    timeframe: str | None,
    interval_minutes: int | None,
) -> tuple[int, bool]:
    """Return (effective_minutes, is_utc_aligned) for scheduling and missed-close catchup."""
    tf = str(timeframe or "15m").strip().lower()
    tf_minutes = _TIMEFRAME_MINUTES.get(tf)

    if interval_minutes is not None and not isinstance(interval_minutes, bool):
        try:
            parsed = int(interval_minutes)
        except (TypeError, ValueError):
            parsed = 0
        effective = parsed if parsed > 0 else (tf_minutes or 15)
    else:
        effective = tf_minutes or 15

    if effective < 60:
        return effective, (60 % effective == 0)
    if effective == 60:
        return effective, True
    if effective < 1440:
        return effective, (effective % 60 == 0 and 1440 % effective == 0)
    if effective == 1440:
        return effective, True
    return effective, False


def build_strategy_schedule_trigger(
    timeframe: str | None,
    interval_minutes: int | None,
    *,
    close_offset_seconds: int = 20,
):
    """Build a UTC clock-aligned APScheduler CronTrigger for K-line close execution.

    - When interval_minutes aligns cleanly with UTC 60m (<60m) or 1440m (hourly multiples),
      returns CronTrigger(timezone="UTC") firing at UTC boundary + close_offset_seconds.
    - When interval_minutes cannot evenly divide 60/1440, safely falls back to
      IntervalTrigger(minutes=effective_minutes) and logs a clear warning.
    """
    if isinstance(close_offset_seconds, bool):
        offset = 20
    else:
        offset = max(0, min(59, int(close_offset_seconds)))

    effective, aligned = _resolve_utc_aligned_period_minutes(timeframe, interval_minutes)

    if not aligned:
        logger.warning(
            "Strategy schedule interval_minutes=%s (timeframe=%s) cannot align cleanly to UTC "
            "60m/1440m boundaries; falling back to IntervalTrigger(minutes=%d)",
            interval_minutes,
            timeframe,
            effective,
        )
        return IntervalTrigger(minutes=effective)

    if effective == 1:
        return CronTrigger(minute="*", second=offset, timezone="UTC")
    if effective < 60:
        minutes_expr = ",".join(str(m) for m in range(0, 60, effective))
        return CronTrigger(minute=minutes_expr, second=offset, timezone="UTC")
    if effective == 60:
        return CronTrigger(minute=0, second=offset, timezone="UTC")
    if effective < 1440:
        hour_step = effective // 60
        hours_expr = ",".join(str(h) for h in range(0, 24, hour_step))
        return CronTrigger(hour=hours_expr, minute=0, second=offset, timezone="UTC")
    return CronTrigger(hour=0, minute=0, second=offset, timezone="UTC")


def should_catchup_missed_close(
    strategy,
    now_utc: datetime,
    *,
    grace_seconds: int = 300,
    last_log_at: datetime | None = None,
    close_offset_seconds: int = 20,
) -> bool:
    """Return True if now_utc is within [close_offset_seconds, grace_seconds] after the most
    recent theoretical UTC close boundary (i.e. after the scheduled CronTrigger fire time has
    already passed) and the strategy has no execution log at or after that close.
    """
    if strategy is None or now_utc is None:
        return False
    if getattr(strategy, "enabled", True) is False:
        return False
    if isinstance(grace_seconds, bool) or grace_seconds < 0:
        return False

    offset = 20 if isinstance(close_offset_seconds, bool) else max(0, min(59, int(close_offset_seconds)))

    tf = getattr(strategy, "timeframe", None)
    interval_min = getattr(strategy, "interval_minutes", None)
    effective, aligned = _resolve_utc_aligned_period_minutes(tf, interval_min)
    if not aligned:
        return False

    now_dt = (
        now_utc.replace(tzinfo=timezone.utc)
        if now_utc.tzinfo is None
        else now_utc.astimezone(timezone.utc)
    )
    day_start = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    period_sec = effective * 60
    elapsed_day_sec = (now_dt - day_start).total_seconds()
    slot_idx = int(elapsed_day_sec // period_sec)
    latest_close_utc = day_start + timedelta(seconds=slot_idx * period_sec)

    elapsed_since_close = (now_dt - latest_close_utc).total_seconds()
    if elapsed_since_close < offset or elapsed_since_close > grace_seconds:
        return False

    if last_log_at is not None:
        log_dt = (
            last_log_at.replace(tzinfo=timezone.utc)
            if last_log_at.tzinfo is None
            else last_log_at.astimezone(timezone.utc)
        )
        if log_dt >= latest_close_utc:
            return False

    return True


def reload_all_jobs():
    """Reload jobs for all strategies from DB."""
    # Remove existing strategy jobs (including one-shot catchups)
    for job in scheduler.get_jobs():
        if job.id.startswith("strategy_"):
            job.remove()

    db = SessionLocal()
    try:
        from app.risk.preflight import check_live_execution_gate
        cfg = db.query(SystemConfig).first()
        strategies = db.query(Strategy).filter(Strategy.enabled == True).all()
        scheduled = 0
        now_utc = utc_now()
        for s in strategies:
            env = resolve_strategy_environment(s, cfg)
            if env == "live":
                live_ok, live_reason = check_live_execution_gate(db, strategy=s, environment="live", require_credentials=True)
                if not live_ok:
                    logger.warning("Skipping unauthorized live strategy %s (%s) on startup: %s", s.id, s.name, live_reason)
                    db.add(RiskEvent(
                        exchange=getattr(s, "exchange", "okx") or "okx",
                        environment="live",
                        account_id="",
                        strategy_id=s.id,
                        event_type="live_gate_blocked",
                        severity="critical",
                        message=f"启动加载拦截实盘策略调度：{live_reason}",
                    ))
                    db.commit()
                    continue
            _add_strategy_job(s)
            scheduled += 1

            # Short-window catchup on restart: only within [close_offset_seconds, 300]s of latest UTC close with no post-close log
            last_log_row = (
                db.query(StrategyLog.created_at)
                .filter(StrategyLog.strategy_id == s.id)
                .order_by(StrategyLog.created_at.desc())
                .first()
            )
            last_log_at = last_log_row[0] if last_log_row else None
            if should_catchup_missed_close(
                s,
                now_utc,
                grace_seconds=300,
                last_log_at=last_log_at,
                close_offset_seconds=20,
            ):
                catchup_id = f"strategy_catchup_{s.id}"
                scheduler.add_job(
                    run_strategy,
                    DateTrigger(run_date=now_utc + timedelta(seconds=2)),
                    id=catchup_id,
                    args=[s.id],
                    replace_existing=True,
                    max_instances=1,
                )
                logger.info(
                    "Scheduled missed-close catchup %s for strategy %s (timeframe=%s, interval=%smin)",
                    catchup_id,
                    s.id,
                    getattr(s, "timeframe", None) or "15m",
                    s.interval_minutes,
                )
        logger.info(f"Loaded {scheduled}/{len(strategies)} strategy jobs")
    finally:
        db.close()

    # Add periodic unfinished order reconciliation job (every 1 minute, P1-04)
    if not scheduler.get_job("reconcile_unfinished_intents"):
        scheduler.add_job(
            reconcile_unfinished_intents_job,
            IntervalTrigger(minutes=1),
            id="reconcile_unfinished_intents",
            replace_existing=True,
            max_instances=1,
        )

    # Add position sync job (every 2 minutes)
    if not scheduler.get_job("sync_positions"):
        scheduler.add_job(
            sync_positions,
            IntervalTrigger(minutes=2),
            id="sync_positions",
            replace_existing=True,
            max_instances=1,
        )

    if not scheduler.get_job("sync_fills"):
        scheduler.add_job(sync_fills_job, IntervalTrigger(minutes=2), id="sync_fills",
                          replace_existing=True, max_instances=1)

    # Add equity snapshot job (every 5 minutes)
    if not scheduler.get_job("equity_snapshot"):
        scheduler.add_job(
            record_equity_snapshot,
            IntervalTrigger(minutes=5),
            id="equity_snapshot",
            replace_existing=True,
            max_instances=1,
        )


def _add_strategy_job(strategy: Strategy):
    """Add a UTC-aligned scheduled job for a strategy."""
    job_id = f"strategy_{strategy.id}"
    tf = getattr(strategy, "timeframe", None) or "15m"
    trigger = build_strategy_schedule_trigger(tf, strategy.interval_minutes)
    scheduler.add_job(
        run_strategy,
        trigger,
        id=job_id,
        args=[strategy.id],
        replace_existing=True,
        max_instances=1,
    )
    logger.info(
        "Added job %s (timeframe=%s, interval=%smin, trigger=%s)",
        job_id,
        tf,
        strategy.interval_minutes,
        trigger,
    )


def update_strategy_job(strategy_id: int):
    """Update or remove a strategy's scheduled job."""
    db = SessionLocal()
    try:
        strategy = db.query(Strategy).filter(Strategy.id == strategy_id).first()
        job_id = f"strategy_{strategy_id}"

        if not strategy or not strategy.enabled:
            for jid in (job_id, f"strategy_catchup_{strategy_id}"):
                existing = scheduler.get_job(jid)
                if existing:
                    existing.remove()
                    logger.info(f"Removed job {jid}")
            return

        cfg = db.query(SystemConfig).first()
        env = resolve_strategy_environment(strategy, cfg)
        if env == "live":
            from app.risk.preflight import check_live_execution_gate
            live_ok, live_reason = check_live_execution_gate(db, strategy=strategy, environment="live", require_credentials=True)
            if not live_ok:
                existing = scheduler.get_job(job_id)
                if existing:
                    existing.remove()
                logger.warning("Refused to schedule unauthorized live strategy %s: %s", strategy_id, live_reason)
                return

        _add_strategy_job(strategy)
    finally:
        db.close()


from threading import Lock
_strategy_execution_locks = {}
_strategy_execution_guard = Lock()


def run_strategy(strategy_id: int):
    """立即执行与定时任务共享互斥，不重叠执行同一策略。"""
    with _strategy_execution_guard:
        lock = _strategy_execution_locks.setdefault(strategy_id, Lock())
    if not lock.acquire(blocking=False):
        logger.warning("策略 %s 已在执行，跳过重复任务", strategy_id)
        return
    try:
        return _run_strategy_impl(strategy_id)
    finally:
        lock.release()


def _run_strategy_impl(strategy_id: int) -> StrategyExecutionResult | None:
    """Execute a strategy with frozen ExecutionContext, strict adapter isolation, and unified results."""
    db = SessionLocal()
    try:
        strategy = db.query(Strategy).filter(Strategy.id == strategy_id).first()
        if not strategy:
            logger.error(f"Strategy {strategy_id} not found")
            return None

        # Freeze ExecutionContext at run start (P0-02: never re-read global mode mid-run)
        cfg = db.query(SystemConfig).first()
        raw_exchange = getattr(strategy, "exchange", None) or "okx"
        try:
            venue = normalize_exchange(raw_exchange)
            env = resolve_strategy_environment(strategy, cfg)
            ctx, creds = build_execution_context(cfg, exchange=venue, environment=env, strategy_id=strategy.id)
        except Exception as exc:
            err_msg = redact_sensitive(exc)
            logger.error("Strategy %s context error: %s", strategy_id, err_msg)
            _record_strategy_outcome(db, strategy, True, err_msg)
            return StrategyExecutionResult(
                execution_id="",
                strategy_id=strategy.id,
                exchange=str(raw_exchange),
                environment="unknown",
                account_id="UNKNOWN",
                status=ExecutionStatus.DATA_ERROR,
                error_message=err_msg,
            )

        # 确定交易对列表：扫描模式 vs 固定模式
        if strategy.scan_enabled:
            if venue != "okx":
                err_msg = f"{venue.upper()} 暂不支持涨幅榜扫描，请配置固定交易对"
                _record_strategy_outcome(db, strategy, True, err_msg)
                return StrategyExecutionResult(
                    execution_id=ctx.execution_id, strategy_id=strategy.id,
                    exchange=ctx.exchange, environment=ctx.environment, account_id=ctx.account_id,
                    status=ExecutionStatus.DATA_ERROR, error_message=err_msg,
                )
            symbols = _scan_symbols_for_strategy(strategy)
            if symbols is None:
                err_msg = "涨幅榜扫描失败，已跳过本轮"
                logger.warning(f"Strategy {strategy_id}: {err_msg}")
                _record_strategy_outcome(db, strategy, True, err_msg)
                return StrategyExecutionResult(
                    execution_id=ctx.execution_id, strategy_id=strategy.id,
                    exchange=ctx.exchange, environment=ctx.environment, account_id=ctx.account_id,
                    status=ExecutionStatus.DATA_ERROR, error_message=err_msg,
                )
        else:
            symbols = list(strategy.symbols or [])

        # 自动并入当前同作用域且明确归属本策略的活跃持仓币种（去重保序），避免跌出扫描榜后失去平仓评估机会
        symbols = _merge_held_position_symbols(db, strategy, ctx, symbols)

        if not symbols:
            if strategy.scan_enabled:
                logger.info(f"Strategy {strategy_id}: 涨幅榜扫描未找到符合条件的币种")
            else:
                logger.warning(f"Strategy {strategy_id} has no symbols configured")
            return StrategyExecutionResult(
                execution_id=ctx.execution_id, strategy_id=strategy.id,
                exchange=ctx.exchange, environment=ctx.environment, account_id=ctx.account_id,
                status=ExecutionStatus.HOLD,
            )

        # Obtain isolated ExchangeAdapter (P0-01 & P0-02)
        try:
            adapter = get_adapter(ctx, creds, public_only=False)
            balance = adapter.fetch_balance()
        except Exception as exc:
            err_msg = f"读取账户权益失败：{redact_sensitive(exc)}"
            for symbol in symbols:
                db.add(StrategyLog(
                    strategy_id=strategy_id,
                    symbol=symbol,
                    exchange=ctx.exchange,
                    environment=ctx.environment,
                    account_id=ctx.account_id,
                    execution_id=ctx.execution_id,
                    execution_status=ExecutionStatus.DATA_ERROR.value,
                    error_message=err_msg,
                ))
            db.commit()
            _record_strategy_outcome(db, strategy, True, err_msg)
            return StrategyExecutionResult(
                execution_id=ctx.execution_id, strategy_id=strategy.id,
                exchange=ctx.exchange, environment=ctx.environment, account_id=ctx.account_id,
                status=ExecutionStatus.DATA_ERROR, error_message=err_msg,
            )

        equity, available = _extract_usdt_balance(balance)
        if equity <= 0:
            dbg_keys = list(balance.keys()) if isinstance(balance, dict) else []
            err_msg = f"读取到权益为0，请检查账户资金是否在合约账户。balance keys={dbg_keys}"
            for symbol in symbols:
                db.add(StrategyLog(
                    strategy_id=strategy_id,
                    symbol=symbol,
                    exchange=ctx.exchange,
                    environment=ctx.environment,
                    account_id=ctx.account_id,
                    execution_id=ctx.execution_id,
                    execution_status=ExecutionStatus.DATA_ERROR.value,
                    error_message=err_msg,
                ))
            db.commit()
            _record_strategy_outcome(db, strategy, True, err_msg)
            return StrategyExecutionResult(
                execution_id=ctx.execution_id, strategy_id=strategy.id,
                exchange=ctx.exchange, environment=ctx.environment, account_id=ctx.account_id,
                status=ExecutionStatus.DATA_ERROR, error_message=err_msg,
            )

        symbol_results: list[SymbolExecutionResult] = []
        for symbol in symbols:
            try:
                # Refresh live positions per symbol so earlier opens in this loop are visible (P1-01)
                live_positions = adapter.fetch_positions()
                res = _run_strategy_for_symbol(
                    db, strategy, symbol, equity, available, live_positions,
                    context=ctx, adapter=adapter,
                )
                symbol_results.append(res)
            except Exception as e:
                err_text = redact_sensitive(e)
                logger.error("Strategy %s error on %s: %s", strategy_id, symbol, err_text, exc_info=True)
                db.add(StrategyLog(
                    strategy_id=strategy_id,
                    symbol=symbol,
                    exchange=ctx.exchange,
                    environment=ctx.environment,
                    account_id=ctx.account_id,
                    execution_id=ctx.execution_id,
                    execution_status=ExecutionStatus.ORDER_FAILED.value,
                    error_message=err_text,
                ))
                db.commit()
                symbol_results.append(SymbolExecutionResult(
                    symbol=symbol, status=ExecutionStatus.ORDER_FAILED, error_message=err_text,
                ))

        agg = StrategyExecutionResult.aggregate(
            execution_id=ctx.execution_id,
            strategy_id=strategy.id,
            exchange=ctx.exchange,
            environment=ctx.environment,
            account_id=ctx.account_id,
            symbol_results=symbol_results,
        )
        # 续页不增加也不清零错误计数；同轮其他标的的真实错误仍按聚合结果处理。
        if not agg.is_system_error and any(r.fill_sync_pending for r in symbol_results):
            return agg
        _record_strategy_outcome(
            db, strategy, agg.is_system_error, agg.error_message,
            execution_status=agg.status,
            needs_manual_attention=agg.needs_manual_attention,
        )
        return agg

    except Exception as e:
        logger.error(f"Strategy {strategy_id} execution failed: {redact_sensitive(e)}", exc_info=True)
        return None
    finally:
        db.close()


def _get_today_realized_pnl(db, *, exchange: str = "okx", environment: str = "demo", account_id: str = "") -> float:
    """Return today's (UTC) scoped realized net PnL in USDT."""
    from app.accounting.pnl_service import compute_today_pnl_for_risk
    if account_id:
        summary = compute_today_pnl_for_risk(
            db, exchange=exchange, environment=environment, account_id=account_id
        )
        return float(summary.net_pnl)
    # Legacy fallback when caller passes no account_id
    today_start = utc_day_start_naive()
    fills = db.query(ExecutionFill).filter(
        ExecutionFill.exchange == exchange,
        ExecutionFill.environment == environment,
        ExecutionFill.filled_at >= today_start,
    ).all()
    if fills:
        return sum(_to_float(f.realized_pnl, 0.0) for f in fills if f.realized_pnl not in (None, ""))
    return 0.0


def _record_strategy_outcome(
    db,
    strategy: Strategy,
    had_error: bool,
    error_reason: str = "",
    *,
    execution_status: ExecutionStatus | None = None,
    needs_manual_attention: bool = False,
) -> None:
    """Update consecutive error counter and trigger circuit breaker if threshold exceeded (P0-04)."""
    try:
        max_errors = int(getattr(strategy, "max_consecutive_errors", 5) or 5)
        if not had_error:
            if getattr(strategy, "consecutive_errors", 0):
                strategy.consecutive_errors = 0
                db.commit()
            return

        current = int(getattr(strategy, "consecutive_errors", 0) or 0) + 1
        strategy.consecutive_errors = current
        strategy.last_error_reason = redact_sensitive(error_reason or "未知错误")[:500]
        strategy.last_error_at = utc_now_naive()
        tripped = current >= max_errors
        if tripped and strategy.enabled:
            strategy.enabled = False
        db.add(RiskEvent(
            exchange=getattr(strategy, "exchange", "okx") or "okx",
            environment=getattr(strategy, "execution_environment", "demo") or "demo",
            account_id="",
            strategy_id=strategy.id,
            event_type="circuit_breaker" if tripped else (
                "protection_failed" if execution_status == ExecutionStatus.PROTECTION_FAILED else "execution_error"
            ),
            severity="critical" if (tripped or needs_manual_attention) else "warning",
            message=strategy.last_error_reason,
        ))
        db.commit()

        if tripped:
            logger.error(
                "Strategy %s (%s) tripped circuit breaker after %s consecutive errors",
                strategy.id, strategy.name, current,
            )
            update_strategy_job(strategy.id)
            try:
                from app.telegram_notify import send_alert_notification
                send_alert_notification(
                    title="策略连续异常熔断",
                    message=f"连续执行失败 {current} 次，已自动暂停该策略。最近错误：{strategy.last_error_reason}",
                    strategy_name=strategy.name,
                )
            except Exception:
                logger.warning("Failed to send circuit breaker Telegram alert (breaker already enforced)")
        elif needs_manual_attention:
            try:
                from app.telegram_notify import send_alert_notification
                send_alert_notification(
                    title="高优先级交易告警（需人工核对）",
                    message=f"状态={execution_status.value if execution_status else 'UNKNOWN'}：{strategy.last_error_reason}",
                    strategy_name=strategy.name,
                )
            except Exception:
                logger.warning("Failed to send high-priority Telegram alert")
    except Exception:
        db.rollback()


def _scan_symbols_for_strategy(strategy: Strategy) -> list[str]:
    """扫描涨幅榜，根据策略配置返回符合条件的交易对列表。"""
    import json as _json
    try:
        exclude = _json.loads(strategy.scan_exclude_symbols or "[]")
    except (ValueError, TypeError):
        exclude = []

    # 固定排除主流币（BTC/ETH 通常不算山寨币）
    default_exclude = ["BTC-USDT-SWAP", "ETH-USDT-SWAP"]
    all_exclude = list(set(exclude + default_exclude))

    gainers = fetch_top_gainers(
        top_n=strategy.scan_top_n or 5,
        min_volume_usdt=strategy.scan_min_volume_usdt or 500000,
        exclude_symbols=all_exclude,
    )
    if gainers is None:
        return None

    # 额外过滤：只保留涨幅 >= 最低涨幅的
    min_change = strategy.scan_min_change_pct or 3.0
    filtered = [g for g in gainers if g["change_pct_1h"] >= min_change]

    # 也把手动配置的 symbols 加进来（不重复）
    manual_symbols = strategy.symbols or []
    result_symbols = [g["symbol"] for g in filtered]
    for s in manual_symbols:
        if s not in result_symbols:
            result_symbols.append(s)

    return result_symbols


def _is_valid_position_scope_value(value: str | None) -> bool:
    v = str(value or "").strip()
    if not v:
        return False
    upper = v.upper()
    if upper in ("LEGACY", "UNKNOWN") or upper.startswith("UNCONFIGURED:"):
        return False
    return True


def _merge_held_position_symbols(
    db,
    strategy: Strategy,
    ctx,
    base_symbols: list[str] | None,
) -> list[str]:
    """Merge active held-position symbols belonging to this strategy and scope (deduped, order-preserving).

    Strictly isolates by (ctx.exchange, ctx.environment, ctx.account_id) and strategy_id == strategy.id,
    excluding LEGACY / UNKNOWN / UNCONFIGURED scopes, other strategies, and zero-size positions.
    """
    merged: list[str] = []
    seen: set[str] = set()

    for raw in base_symbols or []:
        sym = str(raw or "").strip()
        if not sym:
            continue
        norm = _normalize_symbol(sym)
        if not norm or norm in seen:
            continue
        seen.add(norm)
        merged.append(sym)

    strategy_id = getattr(strategy, "id", None)
    exchange = str(getattr(ctx, "exchange", "") or "").strip().lower()
    environment = str(getattr(ctx, "environment", "") or "").strip().lower()
    account_id = str(getattr(ctx, "account_id", "") or "").strip()

    if (
        strategy_id is None
        or not _is_valid_position_scope_value(exchange)
        or not _is_valid_position_scope_value(environment)
        or not _is_valid_position_scope_value(account_id)
    ):
        return merged

    rows = (
        db.query(Position)
        .filter(
            Position.strategy_id == strategy_id,
            Position.exchange == exchange,
            Position.environment == environment,
            Position.account_id == account_id,
            Position.exchange != "LEGACY",
            Position.environment != "LEGACY",
            Position.account_id != "LEGACY",
            Position.size > 0,
        )
        .order_by(Position.id.asc())
        .all()
    )

    added_symbols: list[str] = []
    for pos in rows:
        size_val = _to_float(getattr(pos, "size", 0.0), 0.0)
        if not math.isfinite(size_val) or size_val <= 0:
            continue
        if (
            not _is_valid_position_scope_value(getattr(pos, "exchange", ""))
            or not _is_valid_position_scope_value(getattr(pos, "environment", ""))
            or not _is_valid_position_scope_value(getattr(pos, "account_id", ""))
        ):
            continue
        raw_sym = str(getattr(pos, "symbol", "") or "").strip()
        norm = _normalize_symbol(raw_sym)
        if not norm or norm in seen:
            continue
        seen.add(norm)
        merged.append(norm)
        added_symbols.append(norm)

    # Also merge symbols where this strategy has provable remaining contracts in the same scope
    # (covers shared/mixed positions where Position.strategy_id is intentionally None).
    from app.execution.position_ledger import get_strategy_provable_symbols
    for prov_sym in get_strategy_provable_symbols(
        db,
        exchange=exchange,
        environment=environment,
        account_id=account_id,
        strategy_id=strategy_id,
    ):
        norm = _normalize_symbol(prov_sym)
        if not norm or norm in seen:
            continue
        seen.add(norm)
        merged.append(norm)
        added_symbols.append(norm)

    if added_symbols:
        logger.info(
            "Strategy %s merged %d same-scope held position symbol(s) into evaluation: %s",
            strategy_id,
            len(added_symbols),
            added_symbols,
        )
    return merged


def _resolve_strategy_rule_thresholds(strategy: Strategy) -> dict | None:
    """Load optional pure-rules threshold config from the strategy's linked strategy doc (zero DDL)."""
    doc_slug = str(getattr(strategy, "doc_slug", "") or "").strip()
    if not doc_slug:
        return None
    try:
        from app.strategy_docs import load_doc
        doc = load_doc(doc_slug)
        return dict(doc.rules)
    except Exception as exc:
        logger.warning(
            "Strategy %s failed to load rules thresholds from doc '%s', falling back to defaults: %s",
            getattr(strategy, "id", "?"),
            doc_slug,
            redact_sensitive(exc),
        )
        return None


def _resolve_trend_direction(
    indicators: dict,
    price: float,
    *,
    trend_slope_threshold_pct: float = 0.5,
) -> str:
    """Resolve EMA trend direction from indicators: 'up', 'down', or 'neutral'.

    Definition (multi-bar slope deadzone to avoid EMA single-bar tautology):
    - 'up'   (strong uptrend)  : ema_slope_pct >= trend_slope_threshold_pct and price > trend_ema
    - 'down' (strong downtrend): ema_slope_pct <= -trend_slope_threshold_pct and price < trend_ema
    - 'neutral'                : slope within deadzone, crossover transition, or EMA/slope unavailable
    """
    import math

    ema = _to_float(indicators.get("trend_ema"), 0.0)
    px = _to_float(price, 0.0)
    thresh = _to_float(trend_slope_threshold_pct, 0.5)
    if not (math.isfinite(ema) and ema > 0.0 and math.isfinite(px) and px > 0.0):
        return "neutral"
    if not math.isfinite(thresh) or thresh < 0.0:
        return "neutral"

    slope_pct: float | None = None
    if "ema_slope_pct" in indicators:
        raw_slope = indicators["ema_slope_pct"]
        if raw_slope is None:
            return "neutral"
        try:
            val = float(raw_slope)
        except (TypeError, ValueError):
            return "neutral"
        if not math.isfinite(val):
            return "neutral"
        slope_pct = val
    elif "trend_ema_slope_pct" in indicators:
        raw_slope = indicators["trend_ema_slope_pct"]
        if raw_slope is None:
            return "neutral"
        try:
            val = float(raw_slope)
        except (TypeError, ValueError):
            return "neutral"
        if not math.isfinite(val):
            return "neutral"
        slope_pct = val
    elif indicators.get("trend_ema_prev") is not None:
        prev = _to_float(indicators.get("trend_ema_prev"), 0.0)
        if math.isfinite(prev) and prev > 0.0:
            val = (ema - prev) / prev * 100.0
            if math.isfinite(val):
                slope_pct = val

    if slope_pct is None:
        return "neutral"

    if slope_pct >= thresh and px > ema:
        return "up"
    if slope_pct <= -thresh and px < ema:
        return "down"
    return "neutral"


def _rules_engine(
    symbol: str,
    indicators: dict,
    all_positions: list,
    rules: dict | None = None,
) -> dict:
    """
    Pure rule-based grid-like strategy. No AI required.

    Logic (Bollinger Band grid):
    - BB position 0–100 maps the price between lower and upper band.
    - Zones (default thresholds 80/20/60/40/65/35, customizable via `rules`):
        * bb_pos <= bb_low   → oversold zone → look to LONG (or close short)
        * bb_pos >= bb_high  → overbought zone → look to SHORT (or close long)
        * neutral zone       → hold
    - RSI confirmation: RSI <= rsi_low for long entries, RSI >= rsi_high for short entries.
    - Optional entry filters (NEVER block closing signals for existing positions):
        * min_bb_width_pct (default 0.0): require bb_width_pct >= min_bb_width_pct to open.
        * trend_filter (default False) + trend_ema_period (default 50):
            - strong downtrend (price < EMA and EMA sloping down) blocks counter-trend long.
            - strong uptrend (price > EMA and EMA sloping up) blocks counter-trend short.
            - ranging / transitional allows both directions.
    - TP/SL derived from Bollinger Bands (band_width = bb_upper - bb_lower,
      multiplier = sl_band_multiplier, default 0.30):
        Long : TP = bb_middle, SL = bb_lower - (bb_upper - bb_lower) * sl_band_multiplier
        Short: TP = bb_middle, SL = bb_upper + (bb_upper - bb_lower) * sl_band_multiplier
    - If already holding a position:
        * Long and bb_pos >= close_bb_pos_long → close_long
        * Short and bb_pos <= close_bb_pos_short → close_short
    """
    from app.strategy_docs import (
        DEFAULT_MIN_BB_WIDTH_PCT,
        DEFAULT_RULE_THRESHOLDS,
        DEFAULT_SL_BAND_MULTIPLIER,
        DEFAULT_TREND_EMA_PERIOD,
        DEFAULT_TREND_FILTER,
        DEFAULT_TREND_SLOPE_BARS,
        DEFAULT_TREND_SLOPE_THRESHOLD_PCT,
        normalize_rule_thresholds,
    )

    cfg = normalize_rule_thresholds(rules) if rules is not None else DEFAULT_RULE_THRESHOLDS
    bb_high = cfg["bb_high"]
    bb_low = cfg["bb_low"]
    rsi_high = cfg["rsi_high"]
    rsi_low = cfg["rsi_low"]
    close_bb_pos_long = cfg["close_bb_pos_long"]
    close_bb_pos_short = cfg["close_bb_pos_short"]
    min_bb_width_pct = float(cfg.get("min_bb_width_pct", DEFAULT_MIN_BB_WIDTH_PCT))
    trend_filter = bool(cfg.get("trend_filter", DEFAULT_TREND_FILTER))
    trend_ema_period = int(cfg.get("trend_ema_period", DEFAULT_TREND_EMA_PERIOD))
    trend_slope_bars = int(cfg.get("trend_slope_bars", DEFAULT_TREND_SLOPE_BARS))
    trend_slope_threshold_pct = float(
        cfg.get("trend_slope_threshold_pct", DEFAULT_TREND_SLOPE_THRESHOLD_PCT)
    )
    sl_band_multiplier = float(cfg.get("sl_band_multiplier", DEFAULT_SL_BAND_MULTIPLIER))

    bb_pos    = _to_float(indicators.get("bb_position"), 50.0)
    rsi       = _to_float(indicators.get("rsi"), 50.0)
    bb_upper  = _to_float(indicators.get("bb_upper"), 0.0)
    bb_middle = _to_float(indicators.get("bb_middle"), 0.0)
    bb_lower  = _to_float(indicators.get("bb_lower"), 0.0)
    price     = _to_float(indicators.get("current_price"), 0.0)

    # Check existing position for this symbol
    cur_side = None
    norm_symbol = _normalize_symbol(symbol)
    for p in all_positions:
        if _normalize_symbol(p.get("symbol", "")) == norm_symbol and abs(_to_float(p.get("contracts"), 0)) > 0:
            cur_side = _normalize_side(p.get("side", ""))
            break

    # Close signals take priority (NEVER blocked by min_bb_width_pct or trend_filter)
    if cur_side == "long" and bb_pos >= close_bb_pos_long:
        return {"action": "close_long", "confidence": 70,
                "reasoning": f"布林带位置 {bb_pos:.1f} 回到中轨上方，多单止盈平仓",
                "tp_price": None, "sl_price": None}
    if cur_side == "short" and bb_pos <= close_bb_pos_short:
        return {"action": "close_short", "confidence": 70,
                "reasoning": f"布林带位置 {bb_pos:.1f} 回到中轨下方，空单止盈平仓",
                "tp_price": None, "sl_price": None}

    # Don't open a new position if already holding one on this symbol
    if cur_side is not None:
        return {"action": "hold", "confidence": 60,
                "reasoning": f"已有 {cur_side} 仓位，等待平仓信号",
                "tp_price": None, "sl_price": None}

    # Band must be valid before computing TP/SL
    if bb_upper <= 0 or bb_lower <= 0 or bb_middle <= 0 or price <= 0:
        return {"action": "hold", "confidence": 50,
                "reasoning": "布林带数据不足，跳过本轮",
                "tp_price": None, "sl_price": None}

    band_width = bb_upper - bb_lower
    derived_width_pct = (band_width / bb_middle * 100.0) if bb_middle > 0 and band_width > 0 else 0.0
    if indicators.get("bb_width_pct") is not None:
        bb_width_pct = _to_float(indicators.get("bb_width_pct"), derived_width_pct)
    else:
        bb_width_pct = derived_width_pct

    # Minimum Bollinger Band width filter (entry only; closes already handled above)
    if min_bb_width_pct > 0.0 and bb_width_pct < min_bb_width_pct:
        return {
            "action": "hold",
            "confidence": 55,
            "reasoning": (
                f"布林带宽度 {bb_width_pct:.4f}% 低于最小开仓阈值 {min_bb_width_pct:g}%，"
                "波动过窄不足以覆盖摩擦成本，禁止开新仓"
            ),
            "tp_price": None,
            "sl_price": None,
        }

    # Short entry: overbought zone (preserve full precision; tick-size quantization happens at execution)
    if bb_pos >= bb_high and rsi >= rsi_high:
        if trend_filter and _resolve_trend_direction(
            indicators, price, trend_slope_threshold_pct=trend_slope_threshold_pct
        ) == "up":
            ema_val = _to_float(indicators.get("trend_ema"), 0.0)
            slope_val = indicators.get("ema_slope_pct")
            if slope_val is None:
                slope_val = indicators.get("trend_ema_slope_pct")
            slope_str = f", slope={_to_float(slope_val, 0.0):.3f}%" if slope_val is not None else ""
            return {
                "action": "hold",
                "confidence": 55,
                "reasoning": (
                    f"趋势过滤拦截逆势做空：当前处于 EMA({trend_ema_period}) 强上行趋势"
                    f"（price={price:g}, ema={ema_val:g}{slope_str}, 阈值={trend_slope_threshold_pct:g}%/{trend_slope_bars}根），禁止开空"
                ),
                "tp_price": None,
                "sl_price": None,
            }
        tp = bb_middle
        sl = bb_upper + band_width * sl_band_multiplier
        return {"action": "short", "confidence": 75,
                "reasoning": f"布林带位置 {bb_pos:.1f} ≥ {bb_high:g}，RSI={rsi:.1f} 超买，网格做空，TP={tp} SL={sl}",
                "tp_price": tp, "sl_price": sl}

    # Long entry: oversold zone
    if bb_pos <= bb_low and rsi <= rsi_low:
        if trend_filter and _resolve_trend_direction(
            indicators, price, trend_slope_threshold_pct=trend_slope_threshold_pct
        ) == "down":
            ema_val = _to_float(indicators.get("trend_ema"), 0.0)
            slope_val = indicators.get("ema_slope_pct")
            if slope_val is None:
                slope_val = indicators.get("trend_ema_slope_pct")
            slope_str = f", slope={_to_float(slope_val, 0.0):.3f}%" if slope_val is not None else ""
            return {
                "action": "hold",
                "confidence": 55,
                "reasoning": (
                    f"趋势过滤拦截逆势做多：当前处于 EMA({trend_ema_period}) 强下行趋势"
                    f"（price={price:g}, ema={ema_val:g}{slope_str}, 阈值={trend_slope_threshold_pct:g}%/{trend_slope_bars}根），禁止开多"
                ),
                "tp_price": None,
                "sl_price": None,
            }
        tp = bb_middle
        sl = bb_lower - band_width * sl_band_multiplier
        return {"action": "long", "confidence": 75,
                "reasoning": f"布林带位置 {bb_pos:.1f} ≤ {bb_low:g}，RSI={rsi:.1f} 超卖，网格做多，TP={tp} SL={sl}",
                "tp_price": tp, "sl_price": sl}

    return {"action": "hold", "confidence": 55,
            "reasoning": f"布林带位置 {bb_pos:.1f}，RSI={rsi:.1f}，无明确信号",
            "tp_price": None, "sl_price": None}


def _run_strategy_for_symbol(
    db,
    strategy: Strategy,
    symbol: str,
    equity: float,
    available: float,
    all_positions: list,
    *,
    context=None,
    adapter=None,
) -> SymbolExecutionResult:
    """Run strategy logic for a single symbol and return explicit SymbolExecutionResult."""
    venue = context.exchange if context is not None else (getattr(strategy, "exchange", None) or "okx").strip().lower()
    timeframe = getattr(strategy, "timeframe", None) or "15m"
    use_ai = getattr(strategy, "use_ai", True)
    if use_ai is None:
        use_ai = True

    from app.strategy_docs import (
        DEFAULT_TREND_EMA_PERIOD,
        DEFAULT_TREND_SLOPE_BARS,
        DEFAULT_TREND_SLOPE_THRESHOLD_PCT,
    )
    rule_thresholds = _resolve_strategy_rule_thresholds(strategy) if not use_ai else None
    trend_ema_period = (
        int(rule_thresholds.get("trend_ema_period", DEFAULT_TREND_EMA_PERIOD))
        if isinstance(rule_thresholds, dict)
        else DEFAULT_TREND_EMA_PERIOD
    )
    trend_slope_bars = (
        int(rule_thresholds.get("trend_slope_bars", DEFAULT_TREND_SLOPE_BARS))
        if isinstance(rule_thresholds, dict)
        else DEFAULT_TREND_SLOPE_BARS
    )
    trend_slope_threshold_pct = (
        float(rule_thresholds.get("trend_slope_threshold_pct", DEFAULT_TREND_SLOPE_THRESHOLD_PCT))
        if isinstance(rule_thresholds, dict)
        else DEFAULT_TREND_SLOPE_THRESHOLD_PCT
    )
    ohlcv_limit = max(200, trend_ema_period + max(50, trend_slope_bars + 10))

    try:
        if adapter is not None:
            raw_candles = adapter.fetch_ohlcv(symbol, timeframe=timeframe, limit=ohlcv_limit)
            ticker = adapter.fetch_ticker(symbol)
        elif venue == "okx":
            raw_candles = fetch_ohlcv(symbol, timeframe, ohlcv_limit)
            ticker = fetch_ticker(symbol)
        else:
            from app.venues import fetch_public_ohlcv_venue
            raw_candles = fetch_public_ohlcv_venue(venue, symbol, timeframe=timeframe, limit=ohlcv_limit)
            ticker = {"last": raw_candles[-1][4]} if raw_candles else {}
    except Exception as exc:
        err_msg = f"行情获取失败: {redact_sensitive(exc)}"
        db.add(StrategyLog(
            strategy_id=strategy.id,
            symbol=symbol,
            exchange=venue,
            environment=context.environment if context else "LEGACY",
            account_id=context.account_id if context else "LEGACY",
            execution_id=context.execution_id if context else "",
            execution_status=ExecutionStatus.DATA_ERROR.value,
            error_message=err_msg,
        ))
        db.commit()
        return SymbolExecutionResult(symbol=symbol, status=ExecutionStatus.DATA_ERROR, error_message=err_msg)

    candles = raw_candles[:-1] if len(raw_candles) > 20 else raw_candles
    signal_candle_ts = int(candles[-1][0]) if candles else None
    if (
        trend_ema_period != DEFAULT_TREND_EMA_PERIOD
        or trend_slope_bars != DEFAULT_TREND_SLOPE_BARS
        or trend_slope_threshold_pct != DEFAULT_TREND_SLOPE_THRESHOLD_PCT
    ):
        indicators = calc_indicators(
            candles,
            trend_ema_period=trend_ema_period,
            trend_slope_bars=trend_slope_bars,
            trend_slope_threshold_pct=trend_slope_threshold_pct,
        )
    else:
        indicators = calc_indicators(candles)
    klines_str = format_klines(candles)
    current_price = indicators.get("current_price", (ticker or {}).get("last", 0))

    # 数据缺失时停止本轮，不依赖模型自行识别无效行情。
    import math
    if len(candles) < 20 or not math.isfinite(_to_float(current_price)) or _to_float(current_price) <= 0:
        err_msg = "行情数据不足或价格无效，本轮已跳过，未调用 AI 或下单"
        db.add(StrategyLog(
            strategy_id=strategy.id,
            symbol=symbol,
            exchange=venue,
            environment=context.environment if context else "LEGACY",
            account_id=context.account_id if context else "LEGACY",
            execution_id=context.execution_id if context else "",
            execution_status=ExecutionStatus.DATA_ERROR.value,
            candle_ts=signal_candle_ts,
            error_message=err_msg,
        ))
        db.commit()
        return SymbolExecutionResult(symbol=symbol, status=ExecutionStatus.DATA_ERROR, error_message=err_msg)

    # 2. Get strategy-scoped provable position info for this symbol (never expose manual/other-strategy holdings as own!)
    if context is not None:
        from app.execution.position_ledger import build_strategy_scoped_positions
        decision_positions = build_strategy_scoped_positions(
            db,
            exchange=context.exchange,
            environment=context.environment,
            account_id=context.account_id,
            strategy_id=strategy.id,
            live_positions=all_positions,
            symbol=symbol,
        )
    else:
        decision_positions = all_positions

    pos_info = "无持仓"
    for p in decision_positions:
        if _normalize_symbol(p.get("symbol", "")) == _normalize_symbol(symbol):
            side = p.get("side", "")
            contracts = p.get("contracts", 0)
            entry_price = p.get("entryPrice", 0)
            unrealized_pnl = p.get("unrealizedPnl", 0)
            pos_info = f"方向: {side}, 数量: {contracts}, 均价: {entry_price}, 未实现盈亏: {unrealized_pnl}"
            break

    # 3. Build prompt from template
    from datetime import datetime as _dt
    template_vars = {
        "symbol": symbol,
        "timeframe": timeframe,
        "klines": klines_str,
        "current_time": _dt.now().strftime("%Y-%m-%d %H:%M:%S"),
        "current_price": _price_fmt(current_price),
        "bb_upper": _price_fmt(indicators["bb_upper"]) if "bb_upper" in indicators else "N/A",
        "bb_middle": _price_fmt(indicators["bb_middle"]) if "bb_middle" in indicators else "N/A",
        "bb_lower": _price_fmt(indicators["bb_lower"]) if "bb_lower" in indicators else "N/A",
        "bb_position": str(indicators.get("bb_position", "N/A")),
        "rsi": str(indicators.get("rsi", "N/A")),
        "macd": _price_fmt(indicators["macd"]) if "macd" in indicators else "N/A",
        "macd_signal": _price_fmt(indicators["macd_signal"]) if "macd_signal" in indicators else "N/A",
        "macd_histogram": _price_fmt(indicators["macd_histogram"]) if "macd_histogram" in indicators else "N/A",
        "macd_cross": str(indicators.get("macd_cross", "无")),
        "avg_volume": str(indicators.get("avg_volume", "N/A")),
        "last_volume": str(indicators.get("last_volume", "N/A")),
        "volume_change": str(indicators.get("volume_change", "N/A")),
        "volume_trend": str(indicators.get("volume_trend", "N/A")),
        "upper_shadow_ratio": str(indicators.get("upper_shadow_body_ratio", "N/A")),
        "lower_shadow_ratio": str(indicators.get("lower_shadow_ratio", "N/A")),
        "trend_20": str(indicators.get("trend_20", "震荡")),
        "change_20_pct": _to_float(indicators.get("change_20_pct"), 0.0),
        "equity": str(round(equity, 2)),
        "available_balance": str(round(available, 2)),
        "position_info": pos_info,
        "indicators": json.dumps(indicators, ensure_ascii=False),
        # 衍生指标：带宽百分比 & 成交量放量倍数（供剥头皮模板使用）
        "bb_width_pct": _to_float(
            indicators.get("bb_width_pct"),
            _to_float(
                (indicators.get("bb_upper", 0) - indicators.get("bb_lower", 0))
                / indicators.get("bb_middle", 1) * 100
                if indicators.get("bb_middle") else 0,
                0.0,
            ),
        ),
        "volume_ratio": _to_float(
            indicators.get("volume_ratio"),
            _to_float(
                indicators.get("last_volume", 0) / indicators.get("avg_volume", 1)
                if indicators.get("avg_volume") else 1.0,
                1.0,
            ),
        ),
        "account_balance": str(round(equity, 2)),
        "position_notional_usdt": str(round(_to_float(getattr(strategy, "position_usdt", 0.0), 0.0), 2)),
    }

    try:
        prompt = strategy.prompt_template.format(**template_vars)
    except KeyError as e:
        prompt = strategy.prompt_template
        for k, v in template_vars.items():
            prompt = prompt.replace("{" + k + "}", str(v))

    prompt = _with_tpsl_instruction(prompt)

    # 4. Call AI or use rules engine (strictly using strategy-scoped provable positions!)
    if not use_ai:
        ai_result = _rules_engine(symbol, indicators, decision_positions, rules=rule_thresholds)
        prompt = ""  # 纯规则模式不发送 Prompt
    else:
        ai_result = call_ai(strategy, prompt)

    # 5. Create log entry with full scope & decision trace metadata
    indicators_summary = {
        "rsi": indicators.get("rsi"),
        "bb_position": indicators.get("bb_position"),
        "bb_upper": indicators.get("bb_upper"),
        "bb_middle": indicators.get("bb_middle"),
        "bb_lower": indicators.get("bb_lower"),
        "current_price": current_price,
    }
    market_snapshot_json = build_market_snapshot(
        symbol=symbol,
        timeframe=timeframe,
        exchange=venue,
        environment=context.environment if context else "LEGACY",
        current_price=current_price,
        indicators=indicators,
        candles=candles,
        candle_ts=signal_candle_ts,
    )
    log = StrategyLog(
        strategy_id=strategy.id,
        symbol=symbol,
        prompt_sent=prompt,
        exchange=venue,
        environment=context.environment if context else "LEGACY",
        account_id=context.account_id if context else "LEGACY",
        execution_id=context.execution_id if context else "",
        candle_ts=signal_candle_ts,
        indicators_summary_json=json.dumps(indicators_summary, ensure_ascii=False),
        market_snapshot=market_snapshot_json,
    )

    if ai_result is None:
        log.error_message = "AI返回格式错误或超时"
        log.execution_status = ExecutionStatus.AI_ERROR.value
        db.add(log)
        db.commit()
        return SymbolExecutionResult(symbol=symbol, status=ExecutionStatus.AI_ERROR, error_message=log.error_message)

    log.ai_raw_response = json.dumps(ai_result, ensure_ascii=False)
    log.parsed_action = ai_result["action"]
    log.parsed_confidence = ai_result["confidence"]
    log.parsed_reasoning = ai_result["reasoning"]

    # 6. Execute trade based on AI/rules decision
    action = ai_result["action"]

    if action == "hold":
        log.execution_status = ExecutionStatus.HOLD.value
        db.add(log)
        db.commit()
        return SymbolExecutionResult(symbol=symbol, status=ExecutionStatus.HOLD, action="hold")

    res = SymbolExecutionResult(symbol=symbol, status=ExecutionStatus.HOLD, action=action)
    try:
        if action in ("long", "short"):
            ai_tp = ai_result.get("tp_price")
            ai_sl = ai_result.get("sl_price")
            if context is not None and adapter is not None:
                res = execute_open_with_adapter(
                    db,
                    context=context,
                    adapter=adapter,
                    strategy=strategy,
                    symbol=symbol,
                    side=action,
                    current_price=current_price,
                    equity=equity,
                    live_positions=all_positions,
                    log=log,
                    ai_tp_price=ai_tp,
                    ai_sl_price=ai_sl,
                    confidence=int(ai_result.get("confidence") or 0),
                    signal_candle_ts=signal_candle_ts,
                )
            else:
                _execute_open(
                    db, strategy, symbol, action, current_price, equity, all_positions, log,
                    ai_tp_price=ai_tp, ai_sl_price=ai_sl,
                    confidence=int(ai_result.get("confidence") or 0),
                )
                res = SymbolExecutionResult(
                    symbol=symbol,
                    status=ExecutionStatus.SUCCESS if log.order_placed else ExecutionStatus.RISK_REJECTED,
                    action=action,
                    order_id=log.order_id or "",
                    error_message=log.error_message or "",
                )
        elif action in ("close_long", "close_short"):
            close_side = "long" if action == "close_long" else "short"
            if context is not None and adapter is not None:
                res = execute_close_with_adapter(
                    db,
                    context=context,
                    adapter=adapter,
                    strategy=strategy,
                    symbol=symbol,
                    side=close_side,
                    live_positions=all_positions,
                    log=log,
                    signal_candle_ts=signal_candle_ts,
                )
            else:
                msg = "缺少执行上下文或适配器，已阻断旧路径自动平仓（禁止无归属校验平仓），请人工核对"
                log.risk_result = "MISSING_EXECUTION_CONTEXT"
                log.error_message = msg
                log.execution_status = ExecutionStatus.RISK_REJECTED.value
                res = SymbolExecutionResult(
                    symbol=symbol,
                    status=ExecutionStatus.RISK_REJECTED,
                    action=action,
                    error_message=msg,
                )
    except Exception as e:
        err_text = f"交易执行失败: {redact_sensitive(e)}"
        log.error_message = err_text
        log.execution_status = ExecutionStatus.ORDER_FAILED.value
        logger.error("Trade execution error: %s", err_text, exc_info=True)
        res = SymbolExecutionResult(symbol=symbol, status=ExecutionStatus.ORDER_FAILED, action=action, error_message=err_text)

    db.add(log)
    db.commit()
    return res


def _execute_open(db, strategy: Strategy, symbol: str, side: str,
                   current_price: float, equity: float, all_positions: list, log: StrategyLog,
                   ai_tp_price=None, ai_sl_price=None, confidence: int = 0):
    """Execute an open position order with pre-trade risk checks, contract sizing, and idempotency."""
    if current_price <= 0 or equity <= 0:
        log.error_message = f"价格或权益数据无效: price={current_price}, equity={equity}"
        return

    # Mandatory live authorization & emergency stop guard even on legacy path (v2.1.1)
    from app.execution.context import check_live_open_authorization
    from app.risk.emergency_service import is_emergency_stopped
    legacy_ex = (getattr(strategy, "exchange", None) or "okx").strip().lower()
    legacy_env = (getattr(strategy, "execution_environment", None) or "demo").strip().lower()
    live_auth = check_live_open_authorization(strategy, environment=legacy_env)
    if not live_auth.authorized:
        log.error_message = live_auth.reason
        log.risk_result = "LIVE_NOT_AUTHORIZED"
        log.execution_status = ExecutionStatus.RISK_REJECTED.value
        return
    stopped, stop_reason = is_emergency_stopped(db, exchange=legacy_ex, environment=legacy_env)
    if stopped:
        log.error_message = stop_reason
        log.risk_result = "EMERGENCY_STOPPED"
        log.execution_status = ExecutionStatus.RISK_REJECTED.value
        return

    # 1. Validate TP/SL BEFORE any risk/order action so RR ratio and direction are verified upfront.
    try:
        tp_price = float(ai_tp_price)
        sl_price = float(ai_sl_price)
    except (TypeError, ValueError):
        log.error_message = "AI未返回有效止盈止损价格，本次不开仓"
        return

    adjusted = _adjust_tpsl_prices(symbol, side, current_price, tp_price, sl_price)
    if adjusted is None:
        log.error_message = f"AI止盈止损方向错误: {side} 现价={current_price}, AI TP={ai_tp_price}, SL={ai_sl_price}，超出容差范围"
        return
    tp_price, sl_price = adjusted

    if side == "long" and not (tp_price > current_price and sl_price < current_price):
        log.error_message = f"AI止盈止损方向无效: long 需 TP>现价>SL，当前 TP={tp_price}, 现价={current_price}, SL={sl_price}"
        return
    if side == "short" and not (tp_price < current_price and sl_price > current_price):
        log.error_message = f"AI止盈止损方向无效: short 需 TP<现价<SL，当前 TP={tp_price}, 现价={current_price}, SL={sl_price}"
        return

    # 2. Pre-open risk guard (leverage cap, confidence, cooldown, max positions, daily loss, min RR)
    recent_open = (
        db.query(Trade)
        .filter(Trade.strategy_id == strategy.id, Trade.symbol == symbol, Trade.action == "open")
        .order_by(Trade.created_at.desc())
        .first()
    )
    today_pnl = _get_today_realized_pnl(db)
    risk_decision = check_open_risk(
        strategy=strategy,
        symbol=symbol,
        side=side,
        confidence=confidence,
        entry_price=current_price,
        tp_price=tp_price,
        sl_price=sl_price,
        equity=equity,
        all_positions=all_positions,
        recent_open_time=recent_open.created_at if recent_open else None,
        today_realized_pnl=today_pnl,
    )
    if not risk_decision.allowed:
        log.error_message = risk_decision.reason
        return

    # 3. Idempotency check: prevent duplicate submission within the same execution window
    client_order_id = make_client_order_id("jxO", strategy.id, symbol, side)
    existing_idem = db.query(Trade).filter(Trade.client_order_id == client_order_id).first()
    if existing_idem:
        log.error_message = f"检测到重复开仓请求（幂等键 {client_order_id} 已提交），已跳过"
        return

    # 4. Check if there's an opposite position - close it and cancel its stale TP/SL first
    norm_symbol = _normalize_symbol(symbol)
    for p in all_positions:
        if _normalize_symbol(p.get("symbol", "")) == norm_symbol:
            p_side = _normalize_side(p.get("side", ""))
            p_contracts = abs(_to_float(p.get("contracts", 0)))
            if p_contracts > 0 and p_side != side:
                logger.info(f"Closing opposite position: {symbol} {p_side} {p_contracts}")
                close_cid = make_client_order_id("jxC", strategy.id, symbol, p_side)
                close_order = close_position(symbol, p_side, p_contracts, client_order_id=close_cid)
                cleanup_error = _cancel_tpsl_after_close(cancel_position_tpsl, symbol, p_side)
                close_order_dict = _as_dict(close_order)
                trade = Trade(
                    strategy_id=strategy.id,
                    symbol=symbol,
                    side=p_side,
                    action="close",
                    price=current_price,
                    quantity=p_contracts,
                    order_id=close_order_dict.get("id", ""),
                    client_order_id=close_cid,
                    pnl=None,
                    status="submitted",
                    fee=_fee_cost(close_order_dict),
                )
                db.add(trade)
                if cleanup_error:
                    db.commit()
                    log.error_message = f"{cleanup_error}，已中止反向开仓"
                    return

    # 5. Calculate remaining contract capacity (prefer strict contracts.py when OKX metadata is available)
    raw_risk_pct = getattr(strategy, "risk_per_trade_pct", 0.0)
    try:
        risk_pct_dec = (
            Decimal("0")
            if raw_risk_pct is None
            else to_decimal(raw_risk_pct, field_name="risk_per_trade_pct")
        )
        if risk_pct_dec < 0:
            raise ValueError(f"risk_per_trade_pct 不能为负数: {risk_pct_dec}")
    except ValueError as exc:
        log.error_message = f"风险仓位参数无效: {exc}"
        log.risk_result = "REJECTED"
        log.execution_status = ExecutionStatus.RISK_REJECTED.value
        return

    if risk_pct_dec > 0:
        try:
            computed_notional = compute_risk_based_notional(
                equity=equity,
                entry_price=current_price,
                sl_price=sl_price,
                risk_per_trade_pct=risk_pct_dec,
                leverage=max(int(getattr(strategy, "leverage", 1) or 1), 1),
                max_position_pct=getattr(strategy, "max_position_pct", 10.0),
            )
            position_usdt = float(computed_notional)
        except ValueError as exc:
            log.error_message = f"风险仓位计算拦截: {exc}"
            log.risk_result = "REJECTED"
            log.execution_status = ExecutionStatus.RISK_REJECTED.value
            return
    else:
        position_usdt = _to_float(getattr(strategy, 'position_usdt', None) or 0)
        if position_usdt <= 0:
            position_usdt = equity * (strategy.max_position_pct / 100) * max(strategy.leverage, 1)

    held_contracts = 0.0
    for p in all_positions:
        if _normalize_symbol(p.get("symbol", "")) == norm_symbol and _normalize_side(p.get("side", "")) == side:
            held_contracts += abs(_to_float(p.get("contracts", 0)))

    pending_contracts = 0.0
    for o in fetch_open_orders(symbol):
        o_side = _normalize_side(o.get("side", ""))
        if o_side == side:
            pending_contracts += abs(_to_float(o.get("remaining") or o.get("amount"), 0.0))

    market_meta = None
    try:
        market_meta = get_exchange().market(symbol)
    except Exception:
        market_meta = None

    strict_qty, strict_contract = size_order_with_contract(
        market_meta, position_usdt, current_price, held_contracts, pending_contracts
    )
    if strict_contract is not None and strict_qty is not None:
        if strict_qty <= 0:
            log.error_message = (
                f"剩余可开额度不足（预算 {position_usdt:.2f}U，已有持仓 {held_contracts} 张，"
                f"挂单 {pending_contracts} 张，最小下单 {strict_contract.minimum} 张）"
            )
            return
        quantity = float(strict_qty)
    else:
        _, _, contract_size = _get_market_specs(symbol)
        existing_pos_notional = (held_contracts + pending_contracts) * current_price * contract_size
        remaining_notional = position_usdt - existing_pos_notional
        if remaining_notional <= 0:
            log.error_message = f"已达到最大名义仓位限制 ({position_usdt:.2f} USDT)"
            return

        trade_notional = min(remaining_notional, position_usdt)
        trade_margin = trade_notional / max(strategy.leverage, 1)
        denom = current_price * contract_size
        if denom <= 0:
            log.error_message = f"合约参数无效: price={current_price}, contract_size={contract_size}"
            return

        raw_quantity = trade_notional / denom
        quantity, min_amount, precision = _normalize_order_amount(symbol, raw_quantity)

        if quantity <= 0:
            log.error_message = "计算开仓数量为0"
            return

        if min_amount > 0 and quantity < min_amount:
            min_notional = min_amount * current_price * contract_size
            log.error_message = (
                f"下单数量过小: 名义金额={trade_notional:.2f}U, 预估保证金={trade_margin:.2f}U, "
                f"计算张数={quantity}, 最小张数={min_amount}, 合约面值={contract_size}, "
                f"最小名义约={min_notional:.2f}U, 精度={precision}; "
                f"请提高开仓名义金额或更换价格更低/面值更小的交易对"
            )
            return

    logger.info(f"Using AI-determined TP={tp_price} SL={sl_price} for {symbol}")

    # 6. Place order with client_order_id (dispatch non-OKX via unified venues adapter)
    venue = (getattr(strategy, "exchange", None) or "okx").strip().lower()
    if venue == "okx":
        order = place_order(symbol, side, quantity, strategy.leverage, client_order_id=client_order_id)
    else:
        from app.venues import place_order_venue
        order = place_order_venue(venue, symbol, side, quantity, strategy.leverage, client_order_id=client_order_id)
    order_dict = _as_dict(order)
    log.order_placed = True
    log.order_id = order_dict.get("id", "")

    # 7. Place TP/SL orders
    if venue == "okx":
        tpsl = place_tp_sl(symbol, side, quantity, tp_price, sl_price)
    else:
        from app.venues import place_tp_sl_venue
        tpsl = place_tp_sl_venue(venue, symbol, side, quantity, tp_price, sl_price)
    tpsl_dict = _as_dict(tpsl)
    protection_ok = bool(tpsl_dict.get("tp_order_id") and tpsl_dict.get("sl_order_id"))
    if not protection_ok:
        log.error_message = "已提交开仓订单，但止盈或止损保护单未确认成功，请立即在交易所检查"
        from app.runtime_status import record
        record('protection:' + symbol, False, log.error_message)

    # Record trade
    trade = Trade(
        strategy_id=strategy.id,
        symbol=symbol,
        side=side,
        action="open",
        price=current_price,
        quantity=quantity,
        order_id=order_dict.get("id", ""),
        client_order_id=client_order_id,
        tp_price=tp_price,
        sl_price=sl_price,
        tp_order_id=tpsl_dict.get("tp_order_id", ""),
        sl_order_id=tpsl_dict.get("sl_order_id", ""),
        fee=_fee_cost(order_dict),
    )
    db.add(trade)
    db.commit()

    logger.info(f"Opened {side} {symbol} qty={quantity} price={current_price} TP={tp_price} SL={sl_price}")

    # Send Telegram open-position notification (non-blocking, errors are swallowed)
    try:
        from app.telegram_notify import send_open_notification
        send_open_notification(
            symbol=symbol,
            side=side,
            open_price=current_price,
            tp_price=tp_price,
            sl_price=sl_price,
            reason=(log.parsed_reasoning or "") + ("；警告：保护单未确认成功，请到交易所检查" if not protection_ok else ""),
            strategy_name=strategy.name,
        )
    except Exception as _tg_err:
        logger.warning(f"Telegram notification error: {_tg_err}")


def _cancel_tpsl_after_close(cancel_fn, *args) -> str:
    """Run a post-close TP/SL cleanup, returning an error message instead of raising.

    The close has already been sent, so a cleanup failure must not stop it from being recorded.
    """
    try:
        cancel_fn(*args)
        return ""
    except Exception as exc:
        message = f"已提交平仓，但清理保护单失败，请人工核对: {redact_sensitive(exc)}"
        logger.warning(message)
        return message


def _execute_close(db, strategy: Strategy, symbol: str, side: str,
                    all_positions: list, log: StrategyLog):
    """Execute a close position order."""
    def _norm_side(p: dict) -> str:
        raw = str(p.get("side", "")).lower()
        if raw in ("long", "buy"):
            return "long"
        if raw in ("short", "sell"):
            return "short"
        info = p.get("info", {}) if isinstance(p, dict) else {}
        pos_side = str(info.get("posSide", "")).lower() if isinstance(info, dict) else ""
        if pos_side in ("long", "short"):
            return pos_side
        return raw

    def _pos_amount(p: dict) -> float:
        return abs(_to_float(
            p.get("contracts")
            or p.get("positionAmt")
            or (p.get("info", {}) or {}).get("pos")
            or 0
        ))

    target_pos = None
    for p in all_positions:
        if p.get("symbol") == symbol and _norm_side(p) == side:
            target_pos = p
            break

    if not target_pos or _pos_amount(target_pos) <= 0:
        # No position to close is a harmless no-op; record as hold to avoid noisy errors.
        log.parsed_action = "hold"
        base_reason = log.parsed_reasoning or ""
        extra = f"当前无{side}方向持仓，已忽略平仓指令"
        log.parsed_reasoning = f"{base_reason}；{extra}" if base_reason else extra
        log.error_message = ""
        return

    amount = _pos_amount(target_pos)
    close_cid = make_client_order_id("jxC", strategy.id, symbol, side)
    venue = (getattr(strategy, "exchange", None) or "okx").strip().lower()
    if venue == "okx":
        order = close_position(symbol, side, amount, client_order_id=close_cid)
        # 平仓后同步清理该仓位残留的止盈止损条件单
        cleanup_error = _cancel_tpsl_after_close(cancel_position_tpsl, symbol, side)
    else:
        from app.venues import cancel_position_tpsl_venue, close_position_venue
        order = close_position_venue(venue, symbol, side, amount, client_order_id=close_cid)
        cleanup_error = _cancel_tpsl_after_close(cancel_position_tpsl_venue, venue, symbol, side)
    if cleanup_error:
        log.error_message = cleanup_error
    order_dict = _as_dict(order)
    log.order_placed = True
    log.order_id = order_dict.get("id", "")

    close_price = _to_float(order_dict.get("average"), 0.0) or _to_float(order_dict.get("price"), 0.0)

    trade = Trade(
        strategy_id=strategy.id,
        symbol=symbol,
        side=side,
        action="close",
        price=close_price,
        quantity=amount,
        order_id=order_dict.get("id", ""),
        client_order_id=close_cid,
        pnl=None,
        status="submitted",
        fee=_fee_cost(order_dict),
    )
    db.add(trade)
    db.commit()

    logger.info(f"Submitted close {side} {symbol} qty={amount}; awaiting fills")


_position_sync_locks: dict[tuple[str, str, str], Lock] = {}
_position_sync_locks_guard = Lock()


def _get_position_sync_lock(scope: tuple[str, str, str]) -> Lock:
    with _position_sync_locks_guard:
        lock = _position_sync_locks.get(scope)
        if lock is None:
            lock = Lock()
            _position_sync_locks[scope] = lock
        return lock


def _begin_sqlite_immediate(db) -> None:
    """Acquire SQLite RESERVED write lock via BEGIN IMMEDIATE on a fresh session."""
    try:
        conn = db.connection()
        if conn.dialect.name != "sqlite":
            return
        raw = getattr(conn.connection, "dbapi_connection", None)
        if raw is not None and getattr(raw, "in_transaction", False):
            conn.exec_driver_sql("ROLLBACK")
        conn.exec_driver_sql("BEGIN IMMEDIATE")
    except Exception:
        # Fallback for mock/non-SQLite sessions
        pass


def _is_scope_config_drifted(
    cur_cfg: SystemConfig | None,
    *,
    exchange: str,
    target_env: str,
    explicit_env: bool,
    expected_account_id: str,
) -> bool:
    """Return True if target environment or target account_id drifted since sync started."""
    if cur_cfg is None or not isinstance(cur_cfg, SystemConfig):
        return True
    if not explicit_env:
        cur_active_env = "demo" if bool(cur_cfg.okx_simulated) else "live"
        if cur_active_env != target_env:
            return True
    try:
        cur_ctx, cur_creds = build_execution_context(cur_cfg, exchange=exchange, environment=target_env)
    except Exception:
        return True
    if not cur_creds.is_complete:
        return True
    if cur_ctx.account_id != expected_account_id:
        return True
    return False


def _get_or_create_sync_scope(db, ex: str, env: str, acct: str) -> PositionSyncScope:
    row = db.query(PositionSyncScope).filter(
        PositionSyncScope.exchange == ex,
        PositionSyncScope.environment == env,
        PositionSyncScope.account_id == acct,
    ).first()
    if row is None:
        row = PositionSyncScope(
            exchange=ex,
            environment=env,
            account_id=acct,
            current_generation=0,
            last_ok_batch_id="",
            last_ok_generation=0,
            last_ok_keys_hash="",
            last_ok_config_revision=0,
            last_attempt_batch_id="",
            last_attempt_status="NEVER_SYNCED",
            last_error_message="",
        )
        db.add(row)
        db.flush()
    return row


def _record_position_sync_non_ok_attempt(
    *,
    scope: tuple[str, str, str],
    batch_id: str,
    start_revision: int,
    started_at: datetime,
    status: str,
    error_message: str,
) -> None:
    """Persist FAILED or ABORTED_CONFIG_CHANGED attempt without touching positions table."""
    ex, env, acct = scope
    now = utc_now_naive()
    db = SessionLocal()
    try:
        _begin_sqlite_immediate(db)
        scope_row = _get_or_create_sync_scope(db, ex, env, acct)
        new_gen = int(scope_row.current_generation or 0) + 1
        scope_row.current_generation = new_gen
        scope_row.last_attempt_batch_id = batch_id
        scope_row.last_attempt_status = status
        scope_row.last_attempt_at = now
        scope_row.last_error_message = error_message
        scope_row.updated_at = now
        db.add(PositionSyncBatch(
            batch_id=batch_id,
            exchange=ex,
            environment=env,
            account_id=acct,
            source_exchange=ex,
            source_environment=env,
            source_account_id=acct,
            config_revision=start_revision,
            generation=new_gen,
            status=status,
            expected_count=None,
            expected_keys_hash="",
            started_at=started_at,
            completed_at=now,
            writer_pid=os.getpid(),
            error_message=error_message,
        ))
        db.commit()
    except Exception:
        db.rollback()
        logger.warning("持久化持仓同步异常批次失败", exc_info=True)
    finally:
        db.close()


def _prune_old_sync_batches(db, ex: str, env: str, acct: str, keep: int = 200) -> None:
    """Keep at most `keep` most recent PositionSyncBatch rows per scope."""
    cutoff_rows = (
        db.query(PositionSyncBatch.id)
        .filter(
            PositionSyncBatch.exchange == ex,
            PositionSyncBatch.environment == env,
            PositionSyncBatch.account_id == acct,
        )
        .order_by(PositionSyncBatch.generation.desc())
        .offset(keep)
        .all()
    )
    if cutoff_rows:
        ids = [r[0] for r in cutoff_rows]
        db.query(PositionSyncBatch).filter(PositionSyncBatch.id.in_(ids)).delete(synchronize_session=False)


def _has_explicit_equity(balance: dict) -> bool:
    """Return True if raw balance payload explicitly includes a finite numeric USDT/totalEq value."""
    from app.runtime_status import has_explicit_finite_number

    if not isinstance(balance, dict) or not balance:
        return False
    candidates = [
        (balance.get("total") or {}).get("USDT") if isinstance(balance.get("total"), dict) else None,
        (balance.get("USDT") or {}).get("total") if isinstance(balance.get("USDT"), dict) else None,
    ]
    info = balance.get("info", {})
    if isinstance(info, dict):
        data = info.get("data", [])
        if isinstance(data, list) and data and isinstance(data[0], dict):
            d0 = data[0]
            candidates.extend([d0.get("totalEq"), d0.get("adjEq")])
            details = d0.get("details", [])
            if isinstance(details, list):
                for d in details:
                    if isinstance(d, dict) and d.get("ccy") == "USDT":
                        candidates.extend([d.get("eq"), d.get("eqUsd"), d.get("cashBal")])
                        break
    return any(has_explicit_finite_number(c) for c in candidates)


def sync_positions(*, exchange: str = "okx", environment: str | None = None) -> bool:
    """Sync positions from exchange to local DB using immutable ExecutionContext + atomic SQLite provenance."""
    from app.runtime_status import (
        compute_positions_keys_hash,
        has_explicit_finite_number,
        record,
    )

    started_at = utc_now_naive()
    batch_id = uuid.uuid4().hex
    writer_pid = os.getpid()

    # Step 1: Short read-only transaction to freeze target scope, credentials, and config_revision
    cfg_db = SessionLocal()
    try:
        cfg = cfg_db.query(SystemConfig).first()
        if cfg is None or not isinstance(cfg, SystemConfig):
            msg = "系统配置未初始化，已拒绝同步持仓（保留原记录）"
            record("positions", False, msg)
            return False
        target_exchange = normalize_exchange(exchange or "okx")
        explicit_env = environment is not None
        target_env = normalize_environment(environment) if explicit_env else ("demo" if bool(cfg.okx_simulated) else "live")
        start_revision = int(getattr(cfg, "config_revision", 1) or 1)
        try:
            ctx, creds = build_execution_context(cfg, exchange=target_exchange, environment=target_env)
        except Exception as exc:
            msg = f"凭据解密失败，已拒绝同步持仓（保留原记录）: {redact_sensitive(exc)}"
            logger.error("持仓同步前置解密失败，保留原记录")
            record("positions", False, msg)
            return False
        if not creds.is_complete:
            env_label = "模拟盘" if target_env == "demo" else "实盘"
            msg = f"{target_exchange.upper()} {env_label} 凭据未配置完整，已拒绝同步持仓（保留原记录）"
            record("positions", False, msg)
            return False
    except Exception as exc:
        msg = f"读取持仓同步配置失败: {redact_sensitive(exc)}"
        logger.error("持仓同步读取配置失败，保留原记录")
        record("positions", False, msg)
        return False
    finally:
        cfg_db.close()

    scope = (ctx.exchange, ctx.environment, ctx.account_id)
    ex, env, acct = scope

    # Step 2: Serialize same-scope syncs in-process; all HTTP IO stays outside SQLite write transactions
    scope_lock = _get_position_sync_lock(scope)
    with scope_lock:
        try:
            adapter = get_adapter(ctx, creds, public_only=False)
            exchange_positions = adapter.fetch_positions()
            if not isinstance(exchange_positions, list):
                raise RuntimeError("交易所持仓返回格式无效")

            # Batch-fetch pending TP/SL on the SAME bound adapter (eliminates N+1 and W-03 cross-scope drift)
            tpsl_map: dict[tuple[str, str], tuple[float | None, float | None]] | None = None
            if hasattr(adapter, "fetch_pending_tpsl_map"):
                tpsl_map = adapter.fetch_pending_tpsl_map()

            normalized_items = []
            for p in exchange_positions:
                raw_symbol = p.get("symbol", "")
                symbol = _normalize_symbol(raw_symbol) or raw_symbol
                side = _normalize_side(p.get("side", ""))
                contracts = abs(_to_float(p.get("contracts"), 0.0))
                if contracts <= 0:
                    continue

                if tpsl_map is not None:
                    tp_price, sl_price = tpsl_map.get((symbol, side), (None, None))
                elif hasattr(adapter, "fetch_position_tpsl"):
                    tp_price, sl_price = adapter.fetch_position_tpsl(symbol, side)
                else:
                    tp_price, sl_price = (None, None)

                raw_pnl = p.get("unrealizedPnl")
                pnl_explicit = 1 if has_explicit_finite_number(raw_pnl) else 0
                pnl_val = _to_float(raw_pnl, 0.0) if pnl_explicit else 0.0
                if not math.isfinite(pnl_val):
                    pnl_explicit = 0
                    pnl_val = 0.0

                normalized_items.append({
                    "symbol": symbol,
                    "side": side,
                    "size": contracts,
                    "avg_price": _to_float(p.get("entryPrice"), 0.0),
                    "unrealized_pnl": pnl_val,
                    "unrealized_pnl_explicit": pnl_explicit,
                    "leverage": max(1, int(_to_float(p.get("leverage"), 1) or 1)),
                    "margin": _to_float(p.get("initialMargin"), 0.0),
                    "tp_price": tp_price,
                    "sl_price": sl_price,
                })
        except Exception as exc:
            err_msg = redact_sensitive(exc) or "持仓拉取失败，原记录已保留"
            logger.error("持仓同步失败，保留原记录")
            _record_position_sync_non_ok_attempt(
                scope=scope,
                batch_id=batch_id,
                start_revision=start_revision,
                started_at=started_at,
                status="FAILED",
                error_message=err_msg,
            )
            record("positions", False, err_msg)
            return False

        # Step 3: Atomic BEGIN IMMEDIATE write transaction (config drift check + scoped replace + provenance)
        db = SessionLocal()
        try:
            _begin_sqlite_immediate(db)
            cur_cfg = db.query(SystemConfig).first()
            drifted = _is_scope_config_drifted(
                cur_cfg,
                exchange=ex,
                target_env=env,
                explicit_env=explicit_env,
                expected_account_id=acct,
            )
            now = utc_now_naive()
            if drifted:
                abort_msg = "同步期间配置已变更，已放弃旧批次写入，请重试"
                scope_row = _get_or_create_sync_scope(db, ex, env, acct)
                new_gen = int(scope_row.current_generation or 0) + 1
                scope_row.current_generation = new_gen
                scope_row.last_attempt_batch_id = batch_id
                scope_row.last_attempt_status = "ABORTED_CONFIG_CHANGED"
                scope_row.last_attempt_at = now
                scope_row.last_error_message = abort_msg
                scope_row.updated_at = now
                db.add(PositionSyncBatch(
                    batch_id=batch_id,
                    exchange=ex,
                    environment=env,
                    account_id=acct,
                    source_exchange=ex,
                    source_environment=env,
                    source_account_id=acct,
                    config_revision=start_revision,
                    generation=new_gen,
                    status="ABORTED_CONFIG_CHANGED",
                    expected_count=None,
                    expected_keys_hash="",
                    started_at=started_at,
                    completed_at=now,
                    writer_pid=writer_pid,
                    error_message=abort_msg,
                ))
                db.commit()
                record("positions", False, abort_msg)
                return False

            scope_row = _get_or_create_sync_scope(db, ex, env, acct)
            new_gen = int(scope_row.current_generation or 0) + 1
            scope_row.current_generation = new_gen

            # Strictly scoped delete: NEVER full-table delete, NEVER touch other scopes or LEGACY
            db.query(Position).filter(
                Position.exchange == ex,
                Position.environment == env,
                Position.account_id == acct,
            ).delete(synchronize_session=False)

            from app.decimal_utils import to_decimal as _to_dec
            from app.execution.position_ledger import resolve_synced_position_strategy_id
            new_positions: list[Position] = []
            for item in normalized_items:
                sym = item["symbol"]
                side = item["side"]
                strategy_id = resolve_synced_position_strategy_id(
                    db,
                    exchange=ex,
                    environment=env,
                    account_id=acct,
                    symbol=sym,
                    side=side,
                    live_size=_to_dec(item["size"], default=Decimal("0")),
                )

                pos = Position(
                    strategy_id=strategy_id,
                    symbol=sym,
                    side=side,
                    size=item["size"],
                    avg_price=item["avg_price"],
                    unrealized_pnl=item["unrealized_pnl"],
                    leverage=item["leverage"],
                    margin=item["margin"],
                    tp_price=item["tp_price"],
                    sl_price=item["sl_price"],
                    exchange=ex,
                    environment=env,
                    account_id=acct,
                    sync_batch_id=batch_id,
                    sync_generation=new_gen,
                    unrealized_pnl_explicit=item["unrealized_pnl_explicit"],
                    synced_at=now,
                )
                db.add(pos)
                new_positions.append(pos)

            db.flush()
            keys_hash = compute_positions_keys_hash(
                (p.id, p.symbol, p.side) for p in new_positions
            )

            db.add(PositionSyncBatch(
                batch_id=batch_id,
                exchange=ex,
                environment=env,
                account_id=acct,
                source_exchange=ex,
                source_environment=env,
                source_account_id=acct,
                config_revision=start_revision,
                generation=new_gen,
                status="OK",
                expected_count=len(new_positions),
                expected_keys_hash=keys_hash,
                started_at=started_at,
                completed_at=now,
                writer_pid=writer_pid,
                error_message="",
            ))

            scope_row.last_ok_batch_id = batch_id
            scope_row.last_ok_generation = new_gen
            scope_row.last_ok_at = now
            scope_row.last_ok_expected_count = len(new_positions)
            scope_row.last_ok_keys_hash = keys_hash
            scope_row.last_ok_config_revision = start_revision
            scope_row.last_attempt_batch_id = batch_id
            scope_row.last_attempt_status = "OK"
            scope_row.last_attempt_at = now
            scope_row.last_error_message = ""
            scope_row.updated_at = now

            _prune_old_sync_batches(db, ex, env, acct, keep=200)
            db.commit()
            record("positions", True)
            return True
        except Exception as exc:
            logger.error("持仓同步写库失败，保留原记录")
            db.rollback()
            err_msg = redact_sensitive(exc) or "持仓保存失败，原记录已保留"
            _record_position_sync_non_ok_attempt(
                scope=scope,
                batch_id=batch_id,
                start_revision=start_revision,
                started_at=started_at,
                status="FAILED",
                error_message=err_msg,
            )
            record("positions", False, err_msg)
            return False
        finally:
            db.close()


def record_equity_snapshot(*, exchange: str = "okx", environment: str | None = None) -> bool:
    """Record equity snapshot with frozen ExecutionContext and pre-commit config drift check."""
    from app.runtime_status import record

    batch_id = uuid.uuid4().hex

    # Step 1: Short read-only transaction to freeze scope & credentials
    cfg_db = SessionLocal()
    try:
        cfg = cfg_db.query(SystemConfig).first()
        if cfg is None or not isinstance(cfg, SystemConfig):
            record("equity", False, "系统配置未初始化，已跳过权益快照")
            return False
        target_exchange = normalize_exchange(exchange or "okx")
        explicit_env = environment is not None
        target_env = normalize_environment(environment) if explicit_env else ("demo" if bool(cfg.okx_simulated) else "live")
        start_revision = int(getattr(cfg, "config_revision", 1) or 1)
        ctx, creds = build_execution_context(cfg, exchange=target_exchange, environment=target_env)
        if not creds.is_complete:
            record("equity", False, f"{target_exchange.upper()} {target_env} 凭据未配置完整，已跳过权益快照")
            return False
    except Exception as exc:
        logger.error("Equity snapshot config error: %s", redact_sensitive(exc))
        record("equity", False, f"权益快照配置异常: {redact_sensitive(exc)}")
        return False
    finally:
        cfg_db.close()

    # Step 2: Fetch balance outside DB write transaction using bound immutable adapter
    try:
        adapter = get_adapter(ctx, creds, public_only=False)
        balance = adapter.fetch_balance()
        if not balance or not _has_explicit_equity(balance):
            record("equity", False, "余额返回缺少有效权益字段，已跳过权益快照")
            return False
        equity, available = _extract_usdt_balance(balance)
        if not (math.isfinite(equity) and equity >= 0.0):
            record("equity", False, "余额权益值无效，已跳过权益快照")
            return False
        if not (math.isfinite(available) and available >= 0.0):
            available = 0.0
    except Exception as exc:
        logger.error("Equity snapshot fetch error: %s", redact_sensitive(exc))
        record("equity", False, f"权益快照拉取失败: {redact_sensitive(exc)}")
        return False

    # Step 3: BEGIN IMMEDIATE + config drift check before insert
    db = SessionLocal()
    try:
        _begin_sqlite_immediate(db)
        cur_cfg = db.query(SystemConfig).first()
        if _is_scope_config_drifted(
            cur_cfg,
            exchange=ctx.exchange,
            target_env=ctx.environment,
            explicit_env=explicit_env,
            expected_account_id=ctx.account_id,
        ):
            db.rollback()
            msg = "同步期间配置已变更，已放弃旧权益快照写入"
            logger.warning(msg)
            record("equity", False, msg)
            return False

        snap = EquitySnapshot(
            total_equity=equity,
            available_balance=available,
            exchange=ctx.exchange,
            environment=ctx.environment,
            account_id=ctx.account_id,
            sync_batch_id=batch_id,
            config_revision=start_revision,
        )
        db.add(snap)
        db.commit()
        record("equity", True)
        return True
    except Exception as exc:
        logger.error("Equity snapshot commit error: %s", redact_sensitive(exc))
        db.rollback()
        record("equity", False, f"权益快照保存失败: {redact_sensitive(exc)}")
        return False
    finally:
        db.close()


def sync_fills_job():
    from app.accounting.pnl_service import LedgerSyncStatus, record_ledger_sync_state
    from app.execution.context import load_venue_credentials
    from app.fill_ledger import sync_demo_fills
    from app.runtime_status import record
    db = SessionLocal()
    try:
        from app.models import SystemConfig
        cfg = db.query(SystemConfig).first()
        if cfg is None:
            record('fills', False, '系统配置未初始化，成交同步未运行')
            return
        if not cfg.okx_simulated:
            # UI switched to live view: mark okx/live as UNSUPPORTED if configured,
            # and NEVER overwrite okx/demo's persisted LedgerSyncState!
            live_creds = load_venue_credentials(cfg, 'okx', 'live')
            if live_creds.is_complete:
                record_ledger_sync_state(
                    db,
                    exchange='okx',
                    environment='live',
                    account_id=live_creds.account_id,
                    status=LedgerSyncStatus.UNSUPPORTED,
                    is_complete=False,
                    error_message='OKX 实盘自动成交同步尚未启用（UNSUPPORTED）',
                    commit=True,
                )
            record('fills', False, '成交同步仅支持模拟盘，当前未运行')
            return
        result = sync_demo_fills(db)
        record('fills', True, result['message'])
    except Exception:
        db.rollback()
        record('fills', False, '成交同步失败，已保留本地历史；请检查模拟盘配置和连接')
    finally:
        db.close()
