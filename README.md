# 静心 · 个人交易工作台（v2.0）

**静心**是一个面向个人交易者的自托管量化与策略研究工作台，集 **AI / 规则交易执行、策略文档库、离线 K 线回测、风控中心、精确成交账本与业绩复盘** 于一体。

项目源自 [GhostWolfLab/PointPivot](https://github.com/GhostWolfLab/PointPivot)（保留原项目 MIT 许可证），在此基础上重构了交易风控底座、十进制成交账本、统一多交易所适配器、离线回归测试网（108 项 Python + 3 项前端测试）以及温润克制的 Apple 个人工作台交互界面。

---

## 核心特性一览

- **温润 Apple 个人工作台体验**：支持日间浅米灰 / 夜间 macOS 深炭灰主题、SF Pro + PingFang SC 排版秩序、毛玻璃吸顶栏、顶部 **模拟盘 / 实盘物理弹簧分段切换**（无白屏软刷新）、折叠式后台状态汇总条。
- **交易执行底座加固**：
  - 接入 `contracts.py` 精确合约张数与剩余额度计算（扣除已有持仓 + 未成交挂单）。
  - 策略级与硬风控护栏：杠杆安全上限（1–20x）、置信度门槛、冷却时间、最大持仓数、日亏损熔断、最低盈亏比过滤、连续异常自动暂停并推 Telegram 告警。
  - 确定性 `client_order_id`（`clOrdId`）防重下单；平仓及反向平仓后自动清理遗留 TP/SL 保护单。
- **多交易所统一适配器**：支持 **OKX / Binance / Bybit** 永续合约（模拟盘与实盘凭据严格隔离，绝不互相回退），支持策略级独立指定执行交易所。
- **策略文档库（`strategies/*.md`）**：内置 4 套策略蓝图（`simple`、`scalping`、`reversal-scalp`、`md`），支持在线编辑、YAML 原文预览、GitHub 只增不覆增量同步，导入数据库默认暂停。
- **离线回测工作台**：公共历史 K 线分页拉取 + SQLite `candle_cache` 本地缓存，支持按日期区间或 K 线根数回测、K 线买卖点标注复盘、权益曲线、逐笔成交明细与历史记录持久化。
- **风险控制中心 & 业绩复盘报告**：实时敞口/杠杆/保护单覆盖监控、紧急一键暂停全部策略 & 一键市价全平；基于 `ExecutionFill` 十进制精确账本的累计收益曲线、月度/币种拆解与 CSV 一键导出。

---

## 功能截图与界面说明

### 1. 账户概览与顶部模拟/实盘弹簧切换
集中展示账户权益、可用余额、浮动盈亏、启用策略数、288 点权益曲线与最近持仓/执行摘要；顶部左上角提供 Apple 物理弹簧分段滑块，可一键丝滑切换模拟盘与实盘（无白屏局部刷新）。

![账户概览](docs/images/overview.png)

### 2. 策略文档库（`strategies/*.md` 在线编辑器）
以 YAML Front-Matter + Markdown 提示词管理策略蓝图，支持左侧快速切换、右侧可视化编辑、YAML 原文查看、从 GitHub 仓库增量同步（绝不覆盖本地文件）以及一键导入为停用策略。

![策略文档库](docs/images/strategy-docs.png)

### 3. 策略回测工作台（K 线买卖点 + 权益曲线）
支持从策略文档一键填充参数、选择交易所（OKX / Binance / Bybit）与起止日期（自动走 SQLite 历史 K 线缓存），展示收盘决策 / 次根开盘成交 / 同 K 线先止损的离线撮合结果、K 线买卖点标注图、权益曲线及持久化历史回测对比。

![策略回测工作台](docs/images/backtest.png)

### 4. 风险控制中心
实时聚合当日净盈亏、有效杠杆、保证金占用、持仓敞口集中度、未挂保护单提醒、策略熔断异常计数与近期风控拦截日志，右上角提供「紧急暂停全部策略」与「一键市价全平」（带高风险二次确认）。

![风险控制中心](docs/images/risk.png)

### 5. 业绩复盘报告 & CSV 导出
严格基于交易所已同步的 `ExecutionFill` 成交账本进行十进制精确计算，支持 7 / 30 / 90 / 365 天窗口切换、累计净盈亏曲线、按交易对拆解、月度收益拆解、近期平仓明细以及一键导出成交 / 策略 CSV。

![业绩复盘报告](docs/images/report.png)

### 6. 多交易所独立凭据配置（OKX / Binance / Bybit）
分区独立保存、密钥留空保留原值、模拟盘与实盘凭据严格隔离（禁止回退），支持各交易所各环境一键只读连接测试。

![多交易所配置](docs/images/settings.png)

---

## 快速开始

### macOS / Linux 本地运行

```sh
git clone https://github.com/Aur4r0/jingxin.git
cd jingxin
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python scripts/setup.py
.venv/bin/python run.py
```

打开 <http://127.0.0.1:8000>，使用 `setup.py` 初始化的账号密码登录。

### Windows

1. 安装 Python 3.12 64 位：<https://www.python.org/downloads/windows/>。
2. 下载并解压项目，双击 `setup-windows.cmd` 初始化账号与加密密钥。
3. 双击 `start-windows.cmd`，打开 <http://127.0.0.1:8000>。

### VPS（Docker Compose 推荐）

```sh
git clone https://github.com/Aur4r0/jingxin.git
cd jingxin
docker compose build
docker run --rm -it --user "$(id -u):$(id -g)" \
  -v "$PWD:/workspace" -w /workspace --entrypoint python \
  jingxin:local scripts/setup.py
mkdir -p data
sudo chown 10001:10001 data
sudo chown "$(id -u):10001" .env
sudo chmod 640 .env
docker compose up -d
```

本机通过 SSH 隧道安全访问 VPS：

```sh
ssh -N -L 8000:127.0.0.1:8000 用户名@VPS_IP
```

更多迁移、备份、恢复与 systemd 说明见 [VPS 部署说明](docs/DEPLOY.md)。

---

## 首次配置建议

1. **设置 → OKX / 币安 / Bybit**：先填入模拟盘 API 凭据，保存并点击「测试连接」。
2. **设置 → AI**：填写兼容 OpenAI 接口的 Base URL、API Key 与模型。
3. **设置 → Telegram（可选）**：填写 Bot Token 与 Chat ID，接收开仓通知与异常熔断告警。
4. **策略 → 策略文档库 / 策略回测**：先挑选或编辑蓝图跑一次离线回测，再「导入为停用策略」，检查参数与风控护栏后人工启用。

---

## 自动化测试与运维工具

```sh
# 运行全部后端单元测试（108 项）
.venv/bin/python -m unittest discover -s tests -v

# 运行前端监控生命周期测试（3 项）
node --test tests/*.test.cjs

# 运维检查与备份
python scripts/doctor.py
python scripts/backup.py
python scripts/restore.py backups/备份目录 /新的恢复目录
```

---

## 数据安全与风险边界

- `.env` 保存登录哈希、会话密钥和 `ENCRYPTION_KEY`，已在 `.gitignore` 中排除，切勿提交到公开仓库。
- `trading.db` 与 `.env` 中的 `ENCRYPTION_KEY` 必须成对备份；更换密钥会导致已有密文无法解密（设置页会提示告警）。
- 本项目仅用于个人策略研究与模拟/受控交易，不构成任何投资建议。网络抖动、模型幻觉、极端行情滑点均可能导致实际成交偏离预期，实盘运行请务必设置合理杠杆与风控护栏并保持人工关注。

完整迭代记录见 [CHANGELOG.md](CHANGELOG.md)，对账与账本口径见 [对账说明](docs/RECONCILIATION.md) 与 [成交账本说明](docs/FILL_LEDGER.md)。
