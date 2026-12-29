"""Technical indicators calculation"""

import math

import numpy as np
import pandas as pd


def _safe_float(val, default: float = 0.0) -> float:
    """Convert value to a finite float, returning default on NaN/Inf/error."""
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    return num if math.isfinite(num) else default


def _price_fmt(val) -> str:
    """
    Format price/indicator values dynamically so low-price coins (e.g. 0.00001234)
    retain enough significant digits without scientific notation.
    """
    if val is None:
        return "N/A"
    try:
        v = float(val)
    except (TypeError, ValueError):
        return "N/A"
    if not math.isfinite(v):
        return "N/A"
    if v == 0.0:
        return "0.00"

    abs_v = abs(v)
    if abs_v >= 100.0:
        return f"{v:.2f}"
    if abs_v >= 1.0:
        return f"{v:.4f}"
    if abs_v >= 0.01:
        return f"{v:.6f}"
    if abs_v >= 0.0001:
        return f"{v:.8f}"
    decimals = min(12, max(8, int(-math.floor(math.log10(abs_v))) + 3))
    return f"{v:.{decimals}f}"


def calc_indicators(
    candles: list,
    *,
    trend_ema_period: int = 50,
    trend_slope_bars: int = 5,
    trend_slope_threshold_pct: float = 0.5,
) -> dict:
    """
    Calculate technical indicators from OHLCV candles.
    candles: list of [timestamp, open, high, low, close, volume]
    trend_ema_period: EMA span for trend direction filter (default 50).
    trend_slope_bars: Multi-bar lookback window for EMA slope percentage (default 5).
    trend_slope_threshold_pct: Deadzone threshold (%) for EMA slope trend classification (default 0.5).
    Returns dict with indicator values.
    """
    if not candles or len(candles) < 5:
        return {}

    df = pd.DataFrame(candles, columns=["timestamp", "open", "high", "low", "close", "volume"])
    for col in ("open", "high", "low", "close"):
        df[col] = pd.to_numeric(df[col], errors="coerce").replace([np.inf, -np.inf], np.nan)
    df["volume"] = (
        pd.to_numeric(df["volume"], errors="coerce")
        .replace([np.inf, -np.inf], np.nan)
        .fillna(0.0)
        .clip(lower=0.0)
    )
    df = df.dropna(subset=["open", "high", "low", "close"]).reset_index(drop=True)
    if len(df) < 5:
        return {}

    result = {}

    # Current price
    current_price = float(df["close"].iloc[-1])
    result["current_price"] = current_price

    # Bollinger Bands (20-period, 2 population std, 8-decimal precision)
    window = min(20, len(df))
    sma = df["close"].rolling(window=window).mean()
    std = df["close"].rolling(window=window).std(ddof=0)
    middle_raw = _safe_float(sma.iloc[-1], current_price)
    std_raw = max(0.0, _safe_float(std.iloc[-1], 0.0))
    upper_raw = middle_raw + 2.0 * std_raw
    lower_raw = middle_raw - 2.0 * std_raw
    result["bb_upper"] = round(upper_raw, 8)
    result["bb_middle"] = round(middle_raw, 8)
    result["bb_lower"] = round(lower_raw, 8)

    # Bollinger Band position: (price - lower) / (upper - lower) * 100
    bb_range = upper_raw - lower_raw
    if bb_range > 0:
        result["bb_position"] = round(
            _safe_float((current_price - lower_raw) / bb_range * 100.0, 50.0), 2
        )
    else:
        result["bb_position"] = 50.0

    # Bollinger Band width percentage: (upper - lower) / middle * 100
    if middle_raw > 0 and bb_range > 0:
        result["bb_width_pct"] = round(_safe_float(bb_range / middle_raw * 100.0, 0.0), 4)
    else:
        result["bb_width_pct"] = 0.0

    # RSI (14-period, standard Wilder smoothing)
    rsi_period = min(14, len(df) - 1)
    delta = df["close"].diff()
    gain = delta.where(delta > 0, 0.0).ewm(alpha=1.0 / rsi_period, adjust=False).mean()
    loss = (-delta.where(delta < 0, 0.0)).ewm(alpha=1.0 / rsi_period, adjust=False).mean()
    last_gain = _safe_float(gain.iloc[-1], 0.0)
    last_loss = _safe_float(loss.iloc[-1], 0.0)
    if last_loss == 0.0:
        rsi_val = 100.0 if last_gain > 0.0 else 50.0
    else:
        rs = last_gain / last_loss
        rsi_val = 100.0 - (100.0 / (1.0 + rs))
    result["rsi"] = round(min(100.0, max(0.0, _safe_float(rsi_val, 50.0))), 2)

    # MACD (12, 26, 9) with 8-decimal precision and cross detection
    if len(df) >= 12:
        ema12 = df["close"].ewm(span=12, adjust=False).mean()
        ema26 = df["close"].ewm(span=min(26, len(df)), adjust=False).mean()
        macd_line = ema12 - ema26
        signal_line = macd_line.ewm(span=9, adjust=False).mean()
        histogram = macd_line - signal_line
        curr_macd = _safe_float(macd_line.iloc[-1], 0.0)
        curr_sig = _safe_float(signal_line.iloc[-1], 0.0)
        curr_hist = _safe_float(histogram.iloc[-1], 0.0)
        result["macd"] = round(curr_macd, 8)
        result["macd_signal"] = round(curr_sig, 8)
        result["macd_histogram"] = round(curr_hist, 8)

        prev_macd = _safe_float(macd_line.iloc[-2], 0.0)
        prev_sig = _safe_float(signal_line.iloc[-2], 0.0)
        if prev_macd <= prev_sig and curr_macd > curr_sig:
            result["macd_cross"] = "金叉"
        elif prev_macd >= prev_sig and curr_macd < curr_sig:
            result["macd_cross"] = "死叉"
        else:
            result["macd_cross"] = "无"
    else:
        result["macd"] = 0.0
        result["macd_signal"] = 0.0
        result["macd_histogram"] = 0.0
        result["macd_cross"] = "无"

    # Volume & volume_ratio
    avg_vol_raw = _safe_float(df["volume"].mean(), 0.0)
    last_vol_raw = _safe_float(df["volume"].iloc[-1], 0.0)
    result["avg_volume"] = round(avg_vol_raw, 2)
    result["last_volume"] = round(last_vol_raw, 2)

    # Volume change ratio: (last_volume - avg_volume) / avg_volume * 100
    if avg_vol_raw > 0:
        result["volume_change"] = round(
            _safe_float((last_vol_raw - avg_vol_raw) / avg_vol_raw * 100.0, 0.0), 2
        )
        result["volume_ratio"] = round(_safe_float(last_vol_raw / avg_vol_raw, 1.0), 2)
    else:
        result["volume_change"] = 0.0
        result["volume_ratio"] = 1.0

    # Upper / lower shadow ratios: shadow / (high - low) * 100
    last = df.iloc[-1]
    last_open = float(last["open"])
    last_high = float(last["high"])
    last_low = float(last["low"])
    last_close = float(last["close"])
    hl_range = last_high - last_low
    if hl_range > 0:
        upper_shadow = max(0.0, last_high - max(last_open, last_close))
        lower_shadow = max(0.0, min(last_open, last_close) - last_low)
        result["upper_shadow_ratio"] = round(_safe_float(upper_shadow / hl_range * 100.0, 0.0), 2)
        result["lower_shadow_ratio"] = round(_safe_float(lower_shadow / hl_range * 100.0, 0.0), 2)
    else:
        upper_shadow = 0.0
        result["upper_shadow_ratio"] = 0.0
        result["lower_shadow_ratio"] = 0.0

    # Upper shadow / body ratio (for long upper shadow detection, >2 = long upper shadow)
    body = abs(last_close - last_open)
    if body > 0:
        result["upper_shadow_body_ratio"] = round(_safe_float(upper_shadow / body, 0.0), 2)
    else:
        result["upper_shadow_body_ratio"] = 99.0 if upper_shadow > 0 else 0.0

    # Volume trend of last 3 candles
    if len(df) >= 3:
        v1, v2, v3 = float(df["volume"].iloc[-3]), float(df["volume"].iloc[-2]), float(df["volume"].iloc[-1])
        if v3 > v2 > v1:
            result["volume_trend"] = "放量"
        elif v3 < v2 < v1:
            result["volume_trend"] = "缩量"
        else:
            result["volume_trend"] = "持平"
    else:
        result["volume_trend"] = "数据不足"

    # 20-period price change & trend
    base_price = _safe_float(df["close"].iloc[-window], 0.0)
    if base_price > 0:
        change_20_pct = round(_safe_float((current_price - base_price) / base_price * 100.0, 0.0), 2)
    else:
        change_20_pct = 0.0
    result["change_20_pct"] = change_20_pct
    if change_20_pct > 1.0:
        result["trend_20"] = "上涨"
    elif change_20_pct < -1.0:
        result["trend_20"] = "下跌"
    else:
        result["trend_20"] = "震荡"

    # Trend EMA for directional filter (default EMA-50, multi-bar slope deadzone)
    ema_period = max(2, int(trend_ema_period))
    slope_bars = max(2, int(trend_slope_bars))
    slope_thresh = max(0.0, _safe_float(trend_slope_threshold_pct, 0.5))
    trend_ema_series = df["close"].ewm(span=ema_period, adjust=False).mean()
    ema_curr_val = float(trend_ema_series.iloc[-1])
    ema_curr_raw = _safe_float(ema_curr_val, current_price)
    ema_prev_raw = _safe_float(trend_ema_series.iloc[-2], ema_curr_raw)

    ema_slope_pct: float | None = None
    ema_slope_diff: float | None = None
    if len(trend_ema_series) > slope_bars:
        ema_base_val = float(trend_ema_series.iloc[-1 - slope_bars])
        if math.isfinite(ema_curr_val) and math.isfinite(ema_base_val) and ema_base_val > 0.0:
            raw_diff = ema_curr_val - ema_base_val
            raw_pct = (raw_diff / ema_base_val) * 100.0
            if math.isfinite(raw_pct):
                ema_slope_diff = round(raw_diff, 8)
                ema_slope_pct = round(raw_pct, 6)

    result["trend_ema"] = round(ema_curr_raw, 8)
    result["trend_ema_prev"] = round(ema_prev_raw, 8)
    result["trend_ema_period"] = ema_period
    result["trend_slope_bars"] = slope_bars
    result["trend_ema_slope"] = ema_slope_diff
    result["trend_ema_slope_pct"] = ema_slope_pct
    result["ema_slope_pct"] = ema_slope_pct
    result["trend_ema_ready"] = bool(len(df) >= max(ema_period, slope_bars + 1))
    if ema_slope_pct is not None and ema_curr_raw > 0.0:
        if ema_slope_pct >= slope_thresh and current_price > ema_curr_raw:
            result["trend_direction"] = "up"
        elif ema_slope_pct <= -slope_thresh and current_price < ema_curr_raw:
            result["trend_direction"] = "down"
        else:
            result["trend_direction"] = "neutral"
    else:
        result["trend_direction"] = "neutral"

    return result


def format_klines(candles: list) -> str:
    """Format OHLCV candles as a readable table string for AI prompt."""
    if not candles:
        return "无K线数据"

    lines = ["时间 | 开 | 高 | 低 | 收 | 量"]
    lines.append("-" * 60)
    for c in candles[-20:]:
        try:
            ts = pd.Timestamp(c[0], unit="ms").strftime("%m-%d %H:%M")
        except Exception:
            ts = "N/A"
        vol = _safe_float(c[5], float("nan"))
        vol_str = f"{vol:.2f}" if math.isfinite(vol) else "N/A"
        lines.append(
            f"{ts} | {_price_fmt(c[1])} | {_price_fmt(c[2])} | "
            f"{_price_fmt(c[3])} | {_price_fmt(c[4])} | {vol_str}"
        )
    return "\n".join(lines)
