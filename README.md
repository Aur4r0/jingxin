# 静心 · 个人交易工作台（v2.1.0）

**静心**是一个面向个人交易者的自托管量化与策略研究工作台，集 **AI / 规则交易执行、策略文档库、离线 K 线回测、风控中心、精确成交账本与业绩复盘** 于一体。

项目源自 [GhostWolfLab/PointPivot](https://github.com/GhostWolfLab/PointPivot)（保留原项目 MIT 许可证），在 v2.1.0 中进一步完成了多交易所适配隔离、不可变执行上下文与模拟/实盘隔离、账户级风控预占与 Fail Closed 护栏、持久化订单意图与跨分钟幂等、核对式一键全平、高精度 Mark-to-Market 回测引擎以及 142 项 Python + 3 项前端离线自动化回归测试。

---

## 核心特性一览

- **温润 Apple 个人工作台体验**：支持日间浅米灰 / 夜间 macOS 深炭灰主题、SF Pro + PingFang SC 排版秩序、毛玻璃吸顶栏、顶部 **模拟盘 / 实盘物理弹簧分段切换**（无白屏软刷新）、折叠式后台状态汇总条。
- **交易执行安全与可靠性（v2.1.0）**：
  - **多交易所统一适配器（`app/adapters/`）**：`OKXAdapter` / `BinanceAdapter` / `BybitAdapter` 统一接口，彻底杜绝非 OKX 策略隐式回退 OKX，未知交易所禁止下单。
  - **不可变执行上下文与严格环境隔离**：每次执行冻结 `(exchange, environment, account_id, execution_id, config_version)`，客户端按不可变键缓存、绝不原地修改凭据，模拟盘与实盘凭据绝不互相回退。
  - **账户级并发控制与订单生命周期**：账户级锁 + 在途风险预占（Reservation）防止多币种/多策略竞态超仓；下单前持久化 `ExecutionIntent`（`OrderState` + `ProtectionState` 双维度状态机）与基于 K 线时间戳的跨分钟幂等键，按实际成交量挂保护单并支持重启恢复。
  - **Decimal 全链路精度**：按交易所 `tick_size` / `step_size` / `min_amount` / `min_notional` / `contract_size` 精确计算，适配低价高精度交易对。
  - **统一 Fail Closed 与持久化紧急处置**：挂单/余额/持仓/规格/账本异常一律阻断新增风险；连续异常熔断与 UTC 口径账户级日亏损熔断严格生效；紧急停止持久化跨重启，一键全平核对仓位归零后再清理保护单。
- **策略文档库（`strategies/*.md`）**：内置 4 套策略蓝图（`simple`、`scalping`、`reversal-scalp`、`md`），支持在线编辑、YAML 原文预览、GitHub 只增不覆增量同步，导入数据库默认暂停。
- **离线回测工作台（v2.1.0 校准）**：支持公共历史 K 线分页拉取与 SQLite `candle_cache` 缓存，修复最后一根 K 线 TP/SL 判定与跳空止损，同时输出已实现余额曲线与 Mark-to-Market 浮动权益回撤曲线，按真实入场/退出名义价值分别计费，并显式标注规则引擎模式与撮合假设。
- **风险控制中心、只读健康检查 & 业绩复盘报告**：支持按交易所与环境查看风控健康状态、风险预占、未确认订单与保护单覆盖，提供只读实盘前健康检查（`/api/risk/preflight`）、单次执行决策追踪（`/api/risk/decisions`）以及基于 `ExecutionFill` 十进制账本的业绩复盘与 CSV 导出。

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
