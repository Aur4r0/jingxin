---
apiVersion: 1
slug: rules-4h-trend
name: 4H趋势过滤均值回归·纯规则
version: 1
exchange: okx
description: 4小时级别确定性纯规则策略，固化 180 天穿越牛熊冠军参数 B_C1_bw_1.5（布林带+RSI极值回归、EMA50多K线斜率趋势过滤、最小带宽摩擦过滤与0.3x带宽止损）
symbols:
  - BTC-USDT-SWAP
  - ETH-USDT-SWAP
  - SOL-USDT-SWAP
schedule:
  interval_minutes: 240
  timeframe: 4h
engine:
  mode: rules
scan:
  enabled: false
  top_n: 5
  min_change_pct: 3.0
  min_volume_usdt: 500000.0
  exclude: []
ai:
  provider: ''
  model: ''
  base_url: ''
risk:
  position_usdt: 100.0
  leverage: 2
  min_confidence: 0
  max_open_positions: 3
  cooldown_minutes: 0
  daily_loss_limit_pct: 0.0
  min_rr_ratio: 0.0
rules:
  bb_high: 85
  bb_low: 15
  rsi_high: 65
  rsi_low: 35
  close_bb_pos_long: 65
  close_bb_pos_short: 35
  min_bb_width_pct: 1.5
  trend_filter: true
  trend_ema_period: 50
  trend_slope_bars: 5
  trend_slope_threshold_pct: 0.5
  sl_band_multiplier: 0.3
---

# 4H 趋势过滤均值回归（确定性纯规则蓝图 · B_C1_bw_1.5）

本蓝图运行于确定性纯规则模式（`engine.mode: rules`），不依赖外部 LLM 推理，固化 180 天穿越牛熊回测冠军参数组合 `B_C1_bw_1.5`。

## 参数说明
- **标的范围**：`BTC-USDT-SWAP`、`ETH-USDT-SWAP`、`SOL-USDT-SWAP`
- **周期与杠杆**：`4h` K 线，保守 `2x` 杠杆
- **开仓极值阈值**：
  - 做空：`bb_position >= 85` 且 `RSI(14) >= 65`
  - 做多：`bb_position <= 15` 且 `RSI(14) <= 35`
- **平仓回归阈值**（永不受趋势/带宽过滤拦截）：
  - 平多：`bb_position >= 65`
  - 平空：`bb_position <= 35`
- **最小带宽摩擦过滤**：`min_bb_width_pct = 1.5`，过滤窄幅盘整以覆盖手续费与滑点摩擦
- **EMA 多 K 线斜率趋势过滤**：`trend_filter = true`、`trend_ema_period = 50`、`trend_slope_bars = 5`、`trend_slope_threshold_pct = 0.5`，强上行趋势拦截逆势做空，强下行趋势拦截逆势做多
- **止盈止损**：TP 锚定布林中轨，SL 为 `band_width * 0.3` 外扩保护（`sl_band_multiplier = 0.3`）

## 安全说明
导入数据库时系统强制保持 `enabled = False`、`execution_environment = "demo"`、`live_enabled = False`，需人工审查后按需启用。
