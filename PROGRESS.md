# 任务 29：OKX 策略平仓成交覆盖

状态：两个复审反例已修复并通过专项回归。本地离线回归通过，待独立复审，暂停合并和部署。

- 修复分支基线：`fix/close-fill-boundary`，提交 `5d439b70e899dc74b9f98ef7559a0650230f4643`。
- 文档分支：`wip/close-fill-boundary-progress`，基于上述提交。
- 范围：审查 28 第 1、3 项。第 2 项 Binance、Bybit 不在本次修复范围内。

## 已实现与复审结果

第 1 项：开仓意图即使处于 UNKNOWN、SUBMITTED 等状态，只要有关联成交，归属计算和平仓前同步均采用该证据。第 3 项：OKX 按账户、环境和合约保存分页进度，成交与游标一起提交，恢复后重新查询最新页。旧库迁移不从历史成交推断初始游标。

基线独立复审发现两个阻塞问题，位置为 `app/execution/position_ledger.py:598–612、669–681`：

1. 首次查询返回空页时，本地缓存的开仓成交仍能满足数量检查，无法证明交易所历史完整。
2. 外部全平和人工同向重开的成交延迟出现，若时间早于首笔成交时间减 60 秒，后续增量查询会漏掉这两笔成交。

复审离线模拟中，两例均返回 SUCCESS，并请求平仓 2 张。完整历史对照返回 RISK_REJECTED，平仓调用为 0 次。

## 验证记录

- 修复分支基线：Python 400 项通过（24.780 秒），Node 4 项通过、0 失败，release_check 和 git diff --check 通过。已覆盖未决意图关联成交、合法退出、旧库重复迁移、满页续查、失败重试和缺少边界记录。
- 独立复审：上述两例失败，原回归未覆盖这两个条件。
- 本轮新增 4 项离线回归：基线 Ran 4 tests in 0.184s，FAILED (failures=3)。空页、仅无关成交、迟到外部平仓再重开均错误请求平 2 张，完整历史下合法退出通过。未连接交易所或模拟盘，未验证生产库、真实分页顺序、并发断电和超出历史窗口的回补。

## 本轮修复

- 失败用例检查点：`wip/close-fill-coverage-tests` 的 `ae3920c`。本轮只调整 OKX 平仓前同步，未改其他平台。
- 每轮从最早有成交证据的开仓开始核查，保留开仓前一分钟余量，不再用最新成交时间减一分钟缩短范围。本轮交易所回包必须覆盖已知成交和开仓数量。空页、仅无关成交、成交信息冲突均拒绝平仓。
- 旧增量断点失效后重新下载。每十页保存下载进度，未完成时不下单；恢复至末页后，在同一次退出判断中重新读取最新页至断点的全部成交，检查边界和重叠记录。任何失败均不依赖前一轮缓存放行。
- 新增旧版增量断点兼容用例。平仓专项 28 项通过（2.097 秒）；空页、无关成交和迟到外部平仓再重开均未下单，完整历史对照只平 2 张。Node 4 项通过、0 失败；release_check 和 git diff --check 通过。
- 限制：历史接口没有提供原子快照或成交发布完成标记。无法发现交易所尚未返回且本地也没有记录的成交，或排除查询期间发生的并发变化。最后一次验证须重读前段，历史量大时调用次数和耗时增加。所需历史超过 89 天时保持拒绝。

## 最终验收

代码检查点 `6ab1dc5`：Python 全套 Ran 405 tests in 25.908s，OK；Node 全套 pass 4、fail 0。发布路径检查通过，暂存区和相对基线的 git diff --check 均通过。原文档检查点 `c8286238` 保留不变。未连接交易所或模拟盘，未合并或部署。

## 下一步

交独立复审，重点核对迟到成交、续查边界、历史查询耗时与接口可证明的覆盖范围。

## 复审续办：调度与超龄历史

基线 467b331。新增真实调度注册回调、策略聚合及默认熔断的离线测试，手动触发任务，替换行情、账户和决策输入。基线 2 项中 1 项失败：5000 笔成交连续五轮 DATA_ERROR 后策略被禁用；五次真实请求错误触发熔断的对照通过。下一步区分续页和故障，再核查旧仓结清证据，尚未跑本轮完整回归。

调度步骤：仅在分页校验通过且游标提交后返回 PENDING，普通退出及反手退出均禁止下单。此状态不增加或清零熔断计数，同轮其他真实错误照常聚合。平仓专项 Ran 30 tests in 5.877s，OK。5000 笔前五轮 50 页、零下单、计数 0，第六轮退出 2 张；五次请求失败移除调度任务并禁用策略。下一步核验超龄历史边界，完整回归未跑。

超龄历史复现：新增 4 项，基线 1 项失败。92 天前开仓、91 天前全平且当时完整查询成交并核对空仓，重启后 10 分钟新仓仍报历史超窗。仅有缓存、旧成交变化、缺失新仓起点三项拒绝对照通过。下一步持久化当时的结清证据，仅在新起点亦获本轮成交和实时仓位共同确认时使用。

超龄历史修复：仅在平仓前完整回查全部成交、严格匹配已成交意图、逐笔核对方向和数量归零、实时持仓同时为空时，持久化该作用域的历史摘要。旧库只建空表，不从缓存补证。超窗时重算旧证据，并要求当前只有一笔新开仓，订单、方向、合约、数量和实时原始建仓时间与本轮成交一致。缺少历史证明、旧记录变化、建仓时间缺失或不符均拒绝。未新增下单、后台任务或账户访问路径。

本轮全量首次运行 Ran 412 tests in 29.604s，FAILED (failures=1)：T12 检查 git diff HEAD，发现尚未提交的 runner.py（为传递实时持仓所改）。其余 411 项通过，含原反例、超龄历史、迁移重启及调度对照。Node 4 项、release_check、diff check 通过。

## 复审阻塞修复干净工作区全量验收

- 基线与代码提交：`467b331 -> aead22e -> db0271f -> 73f8e5b -> e985201`，已检出至 `fix/close-fill-boundary`（仅改 OKX 策略平仓成交覆盖与调度/熔断配合，未改 Binance 或 Bybit）。
- 阻塞 1（正常续页与熔断解耦）：`app/execution/position_ledger.py` 在游标校验通过并提交后返回 `sync_pending`；`app/execution/runner.py`（普通平仓与反手平仓两条路径）记录 `FILL_SYNC_PENDING` / `ExecutionStatus.PENDING`、零下单并标记 `fill_sync_pending=True`；`app/engine.py` 在无系统错误且存在续页状态时跳过 `_record_strategy_outcome`，既不增加也不清零 `consecutive_errors`，同轮其他标的真实错误仍照常聚合；5000 笔完整成交历史分 6 轮（前 5 轮共 50 页、零下单、计数 0，第 6 轮正常平 2 张）及连续 5 次真实请求失败触发熔断均已通过。
- 阻塞 2（超龄旧仓结清核验）：新增 `verified_flat_history` 表（`app/models.py`、`app/migrations.py`，旧库迁移仅建空表、不从缓存推导）；仅当平仓前完整回查全部成交、逐笔核对显式双向持仓 `subType` 与数量归零且实时持仓为空时写入摘要；超 89 天窗口时重新校验旧仓摘要，并要求仅存在单一新开仓意图且本轮成交与实时仓位 `instId`、`posSide`、`pos`、`cTime` 精确一致；仅有缓存、旧记录被改动、缺失或错配新仓建仓时间均 Fail-Closed 返回 `DATA_ERROR`、零下单。
- 干净工作区全量离线验收（代码提交 `e985201`，未连接真实或模拟交易所，未合并至 `main`，未部署）：
  - Python 全量 unittest（临时内存测试环境变量，不写入 `.env`）：`ENCRYPTION_KEY=... APP_USERNAME=test-admin APP_SESSION_SECRET=test-session-secret-only APP_PASSWORD_HASH=test-hash python -m unittest discover -s tests -p "test_*.py"` -> `Ran 412 tests in 29.444s`，`OK`（含 T12 `test_t12_redlines_untouched_and_scoped_alerts_reconcile_positions_api` 及平仓安全全部 35 项）。
  - Node 全量测试：`node --test tests/*.test.cjs` -> `tests 4, pass 4, fail 0 (98.5ms)`。
  - 发布路径检查：`python scripts/release_check.py` -> `发布路径检查通过`。
  - 空白与差异检查：`git diff --check` 与 `git diff --check origin/main` -> 均无输出、退出码 0。
- 接口边界限制：OKX 历史成交接口仍无原子快照或发布完成标记，无法发现交易所尚未返回且本地无记录的成交或排除查询期间的并发变化；超龄旧仓恢复路径严格限定为单一策略归属、显式双向持仓且新仓为单笔已成交开仓，分批加仓或历史未曾核验空仓的超窗仓位仍保守拒绝，须人工核对处理。
- 待独立复审重点：`app/execution/runner.py` 相对 `467b331` 的实际差异（向 `sync_symbol_fills_before_close` 传入 `fresh_positions` / `fresh_opp_positions` 与 `sync_pending` 分支）、`app/engine.py` 续页保留熔断计数的多标的聚合边界、`app/execution/position_ledger.py` 中 `_flat_history_digest` 与 `_verify_new_okx_position` 的 Fail-Closed 条件。

---

# 任务 30：前端安全交互与 PR #14/#15 状态同步 6 项必改修复

状态：6 项必改缺陷已全部修复并通过全量离线单测、Node 回归与隔离 Headless Chrome 实测，已推送 `fix/frontend-safety-and-state-sync` 待独立只读复审。

- 基线提交：`origin/main` @ `0e2ab16d884f19ce4c73ea09ba860de278c9a824`。
- 功能分支：`fix/frontend-safety-and-state-sync`。

## 已修复的 6 项清单

1. **顶栏切实盘二次确认 + 软刷新避让脏表单/活动弹窗**（`templates/base.html`、`static/strategy_docs.js`）：
   - `switchEnvironment(false)` 切入实盘前强制弹出红色 `confirmAction`（透传 `{ exchange: 'okx', environment: 'live' }`），取消不发请求且保持原态；切回模拟盘保持一键直切。
   - 新增 `hasUnsavedOrActiveWorkspaceState()` 检测脏表单（`form[data-dirty="true"]`）、策略编辑页未保存修改（`window.strategyFingerprint() !== window.originalStrategy`）、策略文档未保存改动及打开弹窗（`.modal.show, dialog[open]`）；命中时保留 `.pp-content` DOM 仅同步顶栏状态并 Toast 提示。
2. **高危确认框透传真实交易所/环境作用域 + 风控按钮补 `danger: true`**（`static/interactions.js`、`static/minimal.css`、`templates/risk.html`、`templates/positions.html`）：
   - `confirmAction` 新增 `scope` 参数（按真实交易所/环境渲染 `目标执行作用域：...`，实盘或含实盘可能时加 `.is-live` 红框警示），未传时向后兼容读取 `/api/system/config`。
   - `/positions` 单笔平仓透传行级 `{ exchange, environment }` 与 `danger: true`；`/risk` 一键全平与紧急暂停补 `danger: true` 与筛选器作用域，全平详情动态附带当前作用域持仓摘要或未知提示。
3. **适配 PR #14/#15 新执行状态与风控告警过滤**（`app/ui_views.py`、`app/risk_overview.py`、`templates/logs.html`、`templates/risk.html`）：
   - `execution_state(log)` 优先识别 `execution_status` / `risk_result`：`PENDING`/`FILL_SYNC_PENDING` 标为中性「等待成交同步 · 暂缓平仓」；`PROTECTION_FAILED` / `UNKNOWN` 标红需人工处置；`PARTIAL_SUCCESS`、`RISK_REJECTED`（含 `ATTRIBUTION_UNPROVEN` / `EMERGENCY_STOPPED`）、`DATA_ERROR`、`AI_ERROR`/`ORDER_FAILED`、`HOLD`、`SUCCESS` 精确映射，并保留旧日志兼容回退。
   - `risk_overview.recent_alerts` 过滤 `PENDING` / `FILL_SYNC_PENDING`，为 `PROTECTION_FAILED` / `UNKNOWN` 透出 `needs_manual_attention` 与 `severity_label`，并在 `/risk` 与 `/logs` 醒目提示。
4. **`/positions` 操作反馈条外置 + `monitor.js` 选区保护**（`templates/positions.html`、`static/monitor.js`）：
   - `#positionActionResult` 移至 `#monitorContent` 外部上方，避免 `refreshMonitor()` 清空平仓结果或 `UNKNOWN` 警告。
   - `monitor.js` `busy()` 新增非空文本选区保护，划选复制时不触发 DOM 替换。
5. **策略编辑页杠杆上限对齐后端 Schema**（`templates/strategy_edit.html`）：
   - `#field-leverage` 由 `max="125"` 修正为 `max="20"` 并标注 `(1–20x)`，与 `app/schemas.py`（`le=20`）对齐。
6. **策略编辑页补齐独立执行环境与实盘下单授权**（`templates/strategy_edit.html`、`app/routers/pages.py`）：
   - 补齐 `execution_environment`（`demo`/`live`）与 `live_enabled` 联动控件、实盘警示条、编辑页字段回填、实盘保存二次确认，以及纳入 `strategyFingerprint()` 与 `window.originalStrategy` 脏状态追踪。

## 验证结果（2026-12-30）

- Python 全量测试（隔离临时 SQLite DB + 临时测试密钥，含 `test_frontend_safety_and_state_sync.py` 与 `test_ui_typography.py`）：`Ran 420 tests in 30.487s`，`OK`。
- Node 全量测试（`node --test tests/*.test.cjs`，含 `tests/interactions-scope.test.cjs`）：`tests 6, pass 6, fail 0`。
- 隔离 Headless Chrome 端到端实测（临时库 + 临时端口 `127.0.0.1:18971`，测完已终止进程并释放端口）：4/4 场景全部通过（顶栏切实盘弹窗与取消、策略编辑页 `max=20` / 实盘授权联动 / 脏表单顶栏切环境不丢草稿、`/risk` Binance 实盘全平与暂停红框作用域、`/positions` 刷新后保留 `#positionActionResult`）。
- 发布路径检查与空白检查：`scripts/release_check.py` 通过，`git diff --check origin/main...HEAD` 通过。

## 踩过的坑与注意事项

- `tests/test_monitor.py` 硬断言模板引用 `/static/monitor.js?v=20261225-1`，保持该版本号可确保既有监控测试零回归。
- `app/routers/pages.py` 的 `strategy_edit_page` 原本未将 `exchange`、`execution_environment`、`live_enabled` 等字段复制到 `StrategyView`，本次已同步补齐，避免编辑页回填丢失。

## 复审阻塞修复（H-1 与 L-1，2026-12-30）

- **H-1（软刷新后游离 DOM 引用与纯规则初始化丢失）**：
  - `templates/base.html`：`_softRefreshMainContent()` 替换 `.pp-content.innerHTML` 后派发 `jx:content-refreshed` 事件。
  - `templates/strategy_edit.html`：移除静态缓存的 `strategyForm`，改为动态 `getStrategyForm()`；表单 `input`/`change` 监听改为 `document` 事件委托；`addSymbol`/`removeSymbol`/`addExclude`/`removeExclude` 显式触发 `updateStrategyDirty()`；抽取幂等 `initStrategyEditorUI()`（同步执行环境 UI、纯规则/AI 显隐及 `#promptTemplate` `required`、重建 `MutationObserver`、重置 `window.originalStrategy`），在首次加载与 `jx:content-refreshed` 时自动重跑。
  - `templates/prompt_templates.html`：同步抽取 `initPromptTemplatesPage()` 并在 `jx:content-refreshed` 时重建弹窗实例并刷新列表，消除同类软刷新游离隐患。
- **L-1（静态脚本缓存版本号同步）**：
  - `templates/positions.html`、`templates/logs.html`、`templates/overview.html`、`templates/trades.html` 的 `/static/monitor.js` 与 `templates/strategy_docs.html` 的 `/static/strategy_docs.js` 全部统一更新为 `?v=20261230-1`（同步更新 `tests/test_monitor.py` 断言）。
- **复审后全量验证**：
  - Python 全量测试：`Ran 421 tests in 30.799s`，`OK`（含 `test_soft_refresh_reinit_and_static_cache_versions` 与 `test_ui_typography.py`）。
  - Node 全量测试：`node --test tests/*.test.cjs` -> `tests 6, pass 6, fail 0`。
  - 隔离 Headless Chrome 端到端实测：5/5 场景全部通过（新增 Scenario 5：纯规则策略干净态顶栏软刷新后 `#aiConfigSection`/`#promptSection` 保持隐藏且 `#promptTemplate` 无 `required`，新 DOM 编辑名称与增删交易对后 `dataset.dirty === "true"` 且指纹变化，二次切换顶栏环境完整保留草稿）。
  - 发布路径检查与空白检查：`scripts/release_check.py` 通过，`git diff --check origin/main...HEAD` 通过。

## CI 跨测试污染修复（2026-12-30）

- **根因**：`tests/test_frontend_safety_and_state_sync.py` 顶层在模块导入期写入了 `os.environ.setdefault("ENCRYPTION_KEY", ...)`。GitHub Actions（`.github/workflows/tests.yml`）将随机 `ENCRYPTION_KEY` 写入 `.env` 而非环境变量：父进程在导入更早测试时已从 `.env` 读取随机密钥 A，随后导入 `test_frontend_safety_and_state_sync.py` 将全零占位密钥 B 写入 `os.environ`；后续 `test_t07` / `test_t08` 的多进程子进程继承 `os.environ["ENCRYPTION_KEY"]`（密钥 B 覆盖 `.env` 密钥 A），导致解密 SQLite 中用密钥 A 加密的凭据失败（`sync_positions` 返回 `False`）。
- **修复**：移除 `tests/test_frontend_safety_and_state_sync.py` 模块顶层对 `os.environ` 的写入（与 `test_workspace_views.py` 一致，零业务代码改动）。
- **双模式验证**（复刻 CI `.env` 初始化，执行完毕自动清理临时 `.env` 与 `trading.db`）：
  - `fork` 模式全量 Python 单测：`Ran 421 tests`，`OK`。
  - `spawn` 模式全量 Python 单测：`Ran 421 tests in 29.392s`，`OK`。
  - Node 全量单测：`tests 6, pass 6, fail 0`；`scripts/release_check.py` 与 `git diff --check origin/main...HEAD` 通过。

## 下一步

- 推送至 `origin/fix/frontend-safety-and-state-sync`，等待 PR #16 GitHub Actions CI 全绿。

---

# 任务 31：第一批 Apple HIG 前端交互升级 — Step 1（模块 1）

状态：Step 1（模块 1：视觉收口、弹簧分段滑块与防跳宽按钮）已全部实现，通过全量 Python/Node 自动化测试与隔离 Headless Chrome CDP 实测，已推送至 `wip/apple-hig-batch1` 等待下一会话接续 Step 2（模块 2）。

- 基线提交：`origin/main` @ `6f7bb55`。
- 当前检查点分支：`wip/apple-hig-batch1`。
- 范围红线：仅改动前端样式、脚本与模板，零后端交易/风控/下单/数据库迁移改动，未实现模块 2（`⌘S` / `⌘K`）。

## Step 1（模块 1）已完成内容

1. **清除 `static/app.css` 历史样式污染并补齐 `tabular-nums`**（`static/app.css`、`static/apple-studio.css`、`static/workspace.css`）：
   - 移除全局通配过渡 `* { transition: ... }`，改为仅对明确交互控件（`.btn, .pp-navlink, .form-control, .form-select, .jx-segmented-opt`）声明定向过渡，切换 `data-theme` 时背景与文字一帧瞬切。
   - 移除 `.table td:nth-child(n+3), .table th:nth-child(n+3)` 强制 `JetBrains Mono` 规则，新增语义化 `.jx-num { font-variant-numeric: tabular-nums; }` 并应用于 `/report`、`/risk` 数值列。
   - 为 `/positions` `.js-size`、`/strategies` `.jx-strategy-meta strong`、`/logs` `.jx-log-grid > span:first-child` 补齐 `font-variant-numeric: tabular-nums`。
2. **统一 Apple Studio 弹窗材质**（`static/apple-studio.css`）：
   - `.modal-content` 收口为纯实体 `var(--surface)`、`border: 1px solid var(--border-strong)`、`border-radius: var(--radius-card)`、`backdrop-filter: none` 与柔和阴影；`.modal-header` / `.modal-footer` 移除旧版渐变底色改为 `1px solid var(--border)` 发丝线。
   - 修复暗色主题下 `.modal-header .btn-close` 对比度过低问题（暗色启用 `filter: invert(1) grayscale(100%) brightness(200%); opacity: 0.78`，日间恢复 `filter: none`）。
3. **抽象通用 Apple 弹簧分段控件 `.jx-segmented` 并接入 `/report` 与 `/risk`**（`static/apple-studio.css`、`static/interactions.js`、`templates/report.html`、`templates/risk.html`）：
   - 复用 `.pp-env-segmented` 弹簧胶囊语言，采用 `translate3d(...)` + `width` 过渡（`cubic-bezier(0.32, 0.72, 0, 1)`），支持 `@media (prefers-reduced-motion: reduce)` 关闭动画。
   - 采用文档级事件委托与单次全局监听，支持初次加载、`window.resize`、`jx:content-refreshed` 幂等重绑且无游离监听；保留隐藏 `<select id="repDays">` / `#riskExchange` / `#riskEnv` 双向同步，完全兼容现有 URL 同步、软刷新恢复与既有脚本契约。
4. **防跳宽内联按钮加载态 `setLoading(el, loading)` 与缓存版本号同步**（`static/app.js`、`static/apple-studio.css`、`templates/base.html`、`templates/login.html`）：
   - 进入加载态时锁定 `minWidth = offsetWidth + 'px'`，原内容以 `.jx-btn-label`（`opacity: 0`）占位并居中叠放 `.jx-btn-spinner`（`aria-hidden="true"`），多次调用幂等不覆盖原文案，退出时完整恢复原始 HTML 与样式。
   - 同步更新被修改静态资源的 `?v=20261230-2` 缓存版本号（保持 `monitor.js` / `strategy_docs.js` 为 `20261230-1` 以兼容既有测试断言）。
5. **新增前端回归单测**（`tests/apple-hig-module1.test.cjs`）：覆盖 `setLoading` 防跳宽与幂等性，以及 `.jx-segmented` 滑块同步与 `jx:content-refreshed` 幂等重绑。

## 验证结果（2026-12-30）

- **Python 全量单测**（隔离 `/tmp` SQLite 临时库，含 `test_ui_typography.py` 与 `test_frontend_safety_and_state_sync.py`）：`Ran 421 tests in 29.572s`，`OK`。
- **Node 全量单测**（`node --test tests/*.test.cjs`）：`tests 8, pass 8, fail 0`。
- **发布路径与差异检查**：`python3 scripts/release_check.py` 通过；`git diff --check` 通过。
- **隔离临时库 Headless Chrome CDP 实测**（禁用调度器，测完已终止进程并删除 `/tmp` 临时目录）：
  1. 主题瞬切：`body` `transitionProperty: "all"`、`transitionDuration: "0s"`；切换后 20ms/45ms 采样直达 `rgb(245, 245, 243)`（`#f5f5f3`）与 `rgb(28, 28, 30)`（`#1c1c1e`），无 `rgb(37, 37, 38)` 拖影。
  2. 弹窗材质：`/prompt-templates` 与 `/strategies/1/edit` 的 `.modal-content` `backdropFilter: "none"`、header/footer `backgroundImage: "none"`；暗色 `.modal-header .btn-close` `filter: "invert(1) grayscale(1) brightness(2)"`、`opacity: "0.78"`，日间 `filter: "none"`。
  3. 表格字体与等宽数字：`/risk`（12 格）与 `/report`（22 格）第 3 列起 `hasJetBrainsMono: false`（恢复 `SF Pro Text` / `PingFang SC`）；`/positions` `.js-size`、`/strategies` `.jx-strategy-meta strong`、`/logs` `.jx-log-grid > span:first-child` 均为 `tabular-nums`。
  4. 分段控件：`/report` 点击 `90 天` 后 `#repDays=90`、`thumb` 精确移动至 `translate3d(112px, 0px, 0px)` 宽 `60px`、CSV 链接同步更新为 `?days=90`；`/risk` 点击 `Binance` + `实盘` 后滑块精确对齐（`57px` / `69px`）、`data-tone="danger"`、URL 与作用域摘要同步刷新；`consoleErrorCount === 0`。
  5. 按钮防跳宽：`/risk` `#preflightBtn` 调用 `setLoading(btn, true)` 前后 `offsetWidth` 均为 `114px`（`diff = 0px`），重复调用幂等，退出后原文案完整恢复。

## Step 2（模块 2：侧栏四域归位 + 双平台快捷键 `⌘S`/`Ctrl+S` 与 `⌘K`/`Ctrl+K` 命令面板）已完成内容

状态：Step 2 已全部实现，通过全量 Python（421 项）/ Node（12 项）自动化测试、发布路径检查与隔离 `/tmp` Headless Chrome CDP 双平台实测，已推送至 `origin/wip/apple-hig-batch1`，待下一阶段独立只读复审整批验收。

1. **左侧主导航栏「四大功能域」分组归位**（`templates/base.html`、`static/apple-studio.css`、`templates/strategies.html`、`templates/prompt_templates.html`、`templates/positions.html`、`templates/trades.html`、`tests/test_phase_one.py`）：
   - 按 **`盯盘总控`**（账户概览、当前持仓、风险控制、运行记录）、**`策略工坊`**（交易策略、策略回测、策略文档、提示词模板）、**`业绩账本`**（业绩报告、历史交易）、**`系统设置`**（系统设置）重组 `.pp-sidebar`（共 11 项，100% 保留全部既有 13 个 URL 路由与页内 `.pp-section-tabs` 二级导航兼容）。
   - 分组标题采用 `--fs-caption`（`13px`）与 `var(--text-2)`（暗/亮双主题对比度均 `>= 4.5:1`，通过 `test_ui_typography.py`）；底栏排布日/夜主题切换（保留 `#themeToggleBtn`）与退出登录，移动端（`<= 768px`）自动收起为图标轨且无横向溢出。
2. **macOS + Windows 双平台自适应键位系统与全局 `⌘S` / `Ctrl+S` 保存路由**（`static/interactions.js`、`templates/strategy_edit.html`、`templates/strategy_docs.html`、`templates/prompt_templates.html`、`templates/settings.html`）：
   - 新增 `window.jxIsApplePlatform()`、`window.jxFormatShortcut()` 与 `window.syncShortcutKeycaps()`，优先读取 `navigator.userAgentData?.platform` 回退 `navigator.platform`/`userAgent`：Apple 平台渲染 `⌘K` / `⌘S`，Windows / Linux 平台渲染 `Ctrl+K` / `Ctrl+S`，并在首次加载与 `jx:content-refreshed` 软刷新时自动同步 `[data-jx-shortcut]` 与 `[data-jx-shortcut-title]`。
   - 全局 `⌘S` / `Ctrl+S`（支持 CapsLock 大写，带 `isComposing || keyCode === 229` 中文输入法防护）采用动态 DOM 查找，覆盖全部 4 个编辑页：命令面板或确认框打开时仅阻止浏览器存网页；`/prompt-templates` 弹窗打开时调用 `saveTemplate()`、未打开时仅防误弹；`/strategies/new` 与 `/strategies/{id}/edit` 走 `#strategyForm.requestSubmit()` 100% 保留原生校验与 PR #16 实盘二次 `confirmAction`；`/strategy-docs` 走 `#saveDocBtn.click()` 与主保存按钮完全一致（避免 `#docPosUsdt` HTML5 `stepMismatch` 阻塞）；`/settings` 按焦点分区 > 脏且可见分区 > 首个可见分区路由并保留实盘切换二次确认；触发时为主保存按钮施加 `180ms` `.is-shortcut-active` 按压反馈。
3. **零依赖 Spotlight 命令面板 `⌘K` / `Ctrl+K`**（`static/command-palette.js`、`templates/base.html`、`static/apple-studio.css`、`templates/login.html`）：
   - 顶栏放置 Spotlight 搜索触发胶囊按钮（内含自适应 `<kbd data-jx-shortcut="K">`）；全局捕获 `⌘K` / `Ctrl+K` 同步第一时间 `e.preventDefault()`（彻底阻止 Windows Chrome/Edge 地址栏抢焦）切换 `<dialog id="jxCommandPalette" class="jx-cmdk">`。
   - 支持中英文关键字模糊过滤、`ArrowUp`/`ArrowDown`/`Enter`/`Escape` 与遮罩点击关闭并干净恢复原焦点（全程带中文输入法 `isComposing` 保护）；分组覆盖四大功能域全部页面（含「新建交易策略 `/strategies/new`」）、视图操作（主题切换、监控页刷新）及惰性拉取缓存的「策略直达」（静默降级）。严格遵守实盘安全红线：面板内零平仓、零全平、零紧急暂停、零启停策略、零模拟/实盘切换写操作。
   - 确认 `static/monitor.js` 的 `busy()` 已覆盖 `dialog[open]`，同步更新修改资源的缓存版本号至 `?v=20261230-3`（保持 `monitor.js` / `strategy_docs.js` 为 `20261230-1`）。
4. **新增双平台前端回归单测**（`tests/apple-hig-module2.test.cjs`）：覆盖 macOS/Windows UA 键帽渲染、`Meta`/`Ctrl` + CapsLock 触发与 `defaultPrevented`、中文输入法 `isComposing` 防护、命令面板安全红线及 4 编辑页动态路由。

## Step 2 验证结果（2026-12-30）

- **Python 全量单测**（隔离 `/tmp` SQLite 临时库，含 `test_ui_typography.py`、`test_phase_one.py`、`test_frontend_safety_and_state_sync.py`、`test_monitor.py`）：`Ran 421 tests in 33.024s`，`OK`。
- **Node 全量单测**（`node --test tests/*.test.cjs`）：`tests 12, pass 12, fail 0`。
- **发布路径与差异检查**：`scripts/release_check.py` 通过；`git diff --check` 通过。
- **隔离 `/tmp` 临时库 Headless Chrome CDP 双平台实测**（禁用调度器，测完已清理临时进程与 `/tmp` 目录）：
  1. 路由与视口矩阵：14/14 路由返回 HTTP 200；桌面（1440×900）/ 分屏（960×800）/ 移动（390×844）× 暗/亮 6 组合零横向溢出，侧栏四域标题 `13px`、11 项完整、`consoleErrorCount === 0`。
  2. 双平台 `Meta+S` / `Control+S`：`/strategies/1/edit`（实盘策略）均 `defaultPrevented === true` 且均弹出 `.pp-confirm[open]` 二次确认框；`/strategy-docs`、`/prompt-templates`（弹窗关/开）、`/settings` 均 `defaultPrevented === true` 且路由准确。
  3. 双平台 `Meta+K` / `Control+K` & Windows UA：均 `defaultPrevented === true` 正常呼出面板并聚焦输入框，惰性加载「策略直达」，输入 `风险控制` 回车跳转 `/risk`，`Esc` 关闭；模拟 Windows UA（`Win32`）下键帽准确渲染 `Ctrl+K` / `Ctrl+S`（零 `⌘`）。

## 下一步：第一批整批独立只读复审与提交 PR

- 第一批 PR #17 已通过复审并合并至 `origin/main`（合并提交 `b2303238c9aa4f3269c275482b2e79c190380f4f`）。

---

# 任务 32：第二批 Apple HIG 升级 — Step 2A（模块 3 右侧 Inspector 详情抽屉 + 持仓分段筛选收口 + Low-1 弹窗叠开防呆）

状态：Step 2A 已全部实现，通过全量 Python（421 项）/ Node（15 项）自动化测试、发布路径检查与隔离 `/tmp` Headless Chrome CDP 实测，已推送至 `origin/wip/apple-hig-batch2`，待下一会话接续 Step 2B。

- 基线提交：`origin/main` @ `b230323`（PR #17 合并基线）。
- 当前检查点分支：`wip/apple-hig-batch2`。
- 范围红线：零后端交易/风控/下单/数据库改动，100% 保留既有单测断言与实盘安全护栏。

## Step 2A 已完成内容

1. **第一批复审 `Low-1` 弹窗叠开防呆收口**（`static/command-palette.js`）：
   - 全局 `keydown` 与 `openPalette()` 增加活动模态框检查：当 `#jxCommandPalette` 未打开且页面存在 `dialog[open]:not(#jxCommandPalette), .modal.show`（如 `.pp-confirm[open]` 实盘高危确认框或 Bootstrap 编辑弹窗）时，按 `⌘K` / `Ctrl+K` 仅调用 `e.preventDefault()` 并直接返回，禁止在高危确认框之上叠开命令面板。
2. **通用 macOS Inspector 右侧详情抽屉组件与轮询零冲突**（新增 `static/inspector.js`、`static/apple-studio.css`、`static/monitor.js`、`templates/base.html`）：
   - 右侧固定滑出面板 `.jx-inspector`（桌面 `min(520px, 46vw)`，`<768px` 自适应 `100vw`），`translate3d(100%,0,0) -> translate3d(0,0,0)` `260ms cubic-bezier(0.32, 0.72, 0, 1)`，支持 `prefers-reduced-motion: reduce` 关闭位移动画；全部文字 `>= 13px` 且暗/亮对比度 `>= 4.5:1`。
   - 双平台键盘流：打开期间 `ArrowUp` / `ArrowDown` 连续切换上一条/下一条并同步 `.is-selected`、`aria-selected` 与滚动定位（带输入框焦点、IME `isComposing || keyCode === 229` 及上层模态框防护）；`Escape` / 关闭钮 / 遮罩关闭并归还焦点。
   - 轮询与软刷新防冲突：`static/monitor.js` `busy()` 补充 `.jx-inspector.is-open` 暂停自动轮询 DOM 替换，且轮询替换 `#monitorContent` 后自动调用 `initSegmentedControls()` 同步滑块；`inspector.js` 采用顶层事件委托并监听 `jx:content-refreshed` 干净重置抽屉，零游离 DOM 引用；全部动态文本严格通过 `textContent` 与 DOM 构造渲染，零 `innerHTML` XSS 风险。
3. **`/logs` 升级为主从紧凑列表 + 右侧三段式 Inspector 抽屉**（`templates/logs.html`、`static/workspace.css`）：
   - 消除行内 `<details>` 展开导致 `+287px` 列表跳动，主列表保持恒高紧凑单行，点击行（或回车/空格）滑出右侧抽屉（列表行高变化 `0px`），结构化数据存放于 `<template class="jx-inspector-source">` 兼顾零渲染开销与既有 SSR 单测兼容。
   - 抽屉三段式呈现：① 执行概览与处置指引（`PROTECTION_FAILED` / `UNKNOWN` 展示醒目高危处置卡及 `/positions`、`/risk` 直达入口）；② AI 推理、发送提示词与原始响应（带一键复制与反馈）；③ 市场快照 `market_snapshot` 缩进 JSON 展示（空值友好提示 `该记录无市场快照`）。
4. **`/positions` 升级：页内弹簧分段筛选 + TP/SL 直出 + 正常流 Grid 收口 + 持仓详情抽屉**（`templates/positions.html`、`static/workspace.css`、`static/apple-studio.css`）：
   - 工具条左侧接入 `.jx-segmented` 弹簧分段筛选控件（交易所 `全部 / OKX / Binance / Bybit`；环境 `全部 / 模拟盘 / 实盘`）复用后端 `?exchange=&environment=` 参数；右侧保留「同步持仓」与「风控控制 →」（`/risk`）。
   - 保护单状态列直出 `已记 TP/SL` / `仅记止盈` / `仅记止损` / `未记 TP/SL`（保留「本地价格记录，待核实交易所挂单」说明，不宣称「已保护」）。
   - 移除 `.jx-position-record { margin-right: 110px }` + `.jx-close-position { position: absolute }` 脆弱拼装，改为正常流 6 列 Grid；点击行主体滑出持仓详情抽屉，行内与抽屉内「平仓」按钮 100% 沿用既有 `closePos(...)` 安全流程、`LEGACY` 禁用与外置 `#positionActionResult`。
   - 静态缓存版本号同步更新至 `?v=20261230-4`（保持 `monitor.js?v=20261230-1` 兼容既有单测断言）。
5. **新增前端回归单测**（`tests/apple-hig-batch2-step2a.test.cjs`）：覆盖 `Low-1` 弹窗防叠开、`Inspector` 开关/键盘切换/焦点归还/IME 与输入框防护/零 XSS/软刷新重置，以及 `monitor.js` 抽屉打开时暂停轮询。

## Step 2A 验证结果（2026-12-30）

- **Python 全量单测**（隔离临时 `.env` 与 `trading.db`，含 `test_ui_typography.py`、`test_frontend_safety_and_state_sync.py`、`test_phase_one.py`、`test_phase_two.py`、`test_monitor.py`、`test_workspace_views.py`）：`Ran 421 tests in 34.696s`，`OK`。
- **Node 全量单测**（`node --test tests/*.test.cjs`）：`tests 15, pass 15, fail 0`。
- **发布路径与差异检查**：`python3 scripts/release_check.py` 通过；`git diff --check` 通过。
- **隔离 `/tmp` 临时库 Headless Chrome CDP E2E 实测**（禁用调度器，测完已清理临时进程与 `/tmp` 目录）：
  1. `/logs`：点击 `PROTECTION_FAILED` 日志行行高跳变 `0px`，抽屉滑出并展示高危处置卡（含 `/positions` 与 `/risk` 链接）与格式化 `market_snapshot` JSON，XSS 载荷零触发；`ArrowDown` 切换至第 2 条并展示 `该记录无市场快照`；`Escape` 关闭并归还焦点。
  2. `/positions`：准确区分 `已记 TP/SL` 与 `未记 TP/SL`、`LEGACY` 按钮禁用；`820×900` 分屏下平仓按钮 `overlaps: 0`、`overflow: 0`；点击行打开持仓详情抽屉；点击实盘持仓「平仓」正常弹出 `.pp-confirm[open]`（含 `.is-live`）；点击 `.jx-segmented` `Binance` 切换至 `?exchange=binance` 且列表过滤准确。
  3. `/risk`（`Low-1`）：打开 `.pp-confirm[open]` 后按 `Ctrl+K` / `Meta+K` 均 `defaultPrevented === true` 且 `#jxCommandPalette.open === false`；关闭确认框后 `Ctrl+K` 正常打开。
  4. 三视口（`1440×900` / `820×900` / `390×844`）× 暗/亮双主题共 12 组检查：`overflow <= 0`、`consoleErrorCount === 0`、`pageErrorCount === 0`。

## Step 2B（策略编辑 7:5 双栏工坊 + 风险定仓预览卡 + 单一事实源可点击变量胶囊）已完成内容

状态：Step 2B 已全部实现，通过全量 Python（421 项）/ Node（19 项）自动化测试、发布路径检查与隔离 `/tmp` Headless Chrome CDP E2E 实测，已推送至 `origin/wip/apple-hig-batch2`，待下一会话接续 Step 2C。

1. **`/strategies/new` 与 `/strategies/{id}/edit` 升级为 `7 : 5` 双栏 Studio 工作台**（`templates/strategy_edit.html`、`static/apple-studio.css`、`static/strategy-studio.js`）：
   - 桌面端（`>= 1024px`）采用 `minmax(0, 1.4fr) minmax(320px, 1fr)` 双栏布局（实测列宽比 `1.40`），左栏按「① 标的、周期与执行环境 → ② 仓位模式与风控护栏 → ③ 信号引擎、提示词与高级设置」三张卡片渐进排布；右栏 `position: sticky; top: 72px` 常驻实时副驾台；`< 1024px` 自动单列折叠，移动端 `390×844` 下分段控件双列自适应，三视口零横向溢出。
   - 全程动态 DOM 查找 + 文档级事件委托 + `jx:content-refreshed` 幂等重初始化；新增仓位与参考止盈止损字段全量纳入 `strategyFingerprint()` 与脏状态追踪，软刷新后修改仍触发 `dataset.dirty === "true"` 且 `⌘S` / `Ctrl+S` 100% 触发 PR #16 实盘红色二次确认框。
2. **透出后端「按单笔风险定仓位」+ Apple Wallet 实时资金风险试算卡**（`templates/strategy_edit.html`、`static/strategy-studio.js`）：
   - 接入 `.jx-segmented` 二选一：「固定名义金额 (USDT)」与「按单笔风险比例 (%)」，严格对齐 `app/schemas.py` 与 `app/execution/runner.py::compute_risk_based_notional` 契约，透出 `risk_per_trade_pct`（`0.1–5%`）、`max_position_pct`（`0.1–100%`，`step="0.1"` 避免 HTML5 `stepMismatch`）以及参考止损/止盈百分比；切回固定金额模式时序列化 `risk_per_trade_pct: 0`。
   - 右栏 Apple Wallet 试算卡随表单输入实时重算（全量 `tabular-nums`，非法/空输入回退 `—`），展示名义仓位、预估占用保证金、单笔预估最大亏损、参考盈亏比或 `10,000 U` 参考权益风险预算/上限名义仓位；实盘策略自动点亮 `var(--danger)` 左边框与「实盘资金作用域」微标，并附前端试算免责声明。
3. **单一事实源可点击变量胶囊 + 纯规则摘要卡 + 带参去回测**（`templates/components/workspace.html`、`templates/strategy_edit.html`、`templates/prompt_templates.html`、`templates/backtest.html`）：
   - 核对 `app/engine.py` `template_vars` 全集（共 30 个真实变量，含 `{timeframe}`、`{position_notional_usdt}`、`{bb_position}`、`{bb_width_pct}`、`{volume_ratio}` 等），在 `templates/components/workspace.html` 抽成公共宏 `prompt_variables(target_id)` 供策略编辑页与提示词模板页共同调用；点击 `.jx-var-pill` 按 `selectionStart`/`selectionEnd` 精准插入光标处、推进光标并派发 `input` 脏事件。
   - 切为纯规则模式时右栏下卡切换展示只读「纯规则引擎触发条件摘要卡」；副驾底部新增「带当前标的去回测 →」（`/backtest?symbol=...&timeframe=...&exchange=...`），`templates/backtest.html` 初始化时安全预选表单且不自动发起回测。
   - 同步更新 `apple-studio.css` 与 `strategy-studio.js` 缓存版本号至 `?v=20261230-5`（保持 `monitor.js` / `strategy_docs.js` 为 `20261230-1`）。
4. **新增前端回归单测**（`tests/apple-hig-batch2-step2b.test.cjs`）：覆盖固定金额/风险比例实时试算与 `—` 回退、提交载荷序列化、`.jx-var-pill` 光标插入与脏事件，以及双页单一事实源宏一致性。

## Step 2B 验证结果（2026-12-30）

- **Python 全量单测**（复刻 CI 隔离初始化，测完自动清理 `.env` 与 `trading.db`）：`Ran 421 tests in 33.823s`，`OK`（含 `test_frontend_safety_and_state_sync.py`、`test_ui_typography.py`、`test_phase_one.py`、`test_phase_two.py`、`test_workspace_views.py`）。
- **Node 全量单测**（`node --test tests/*.test.cjs`）：`tests 19, pass 19, fail 0`。
- **发布路径与差异检查**：`python3 scripts/release_check.py` 通过；`git diff --check` 通过。
- **隔离 `/tmp` 临时库 Headless Chrome CDP E2E 实测**（禁用调度器，测完已清理进程与 `/tmp` 目录）：
  1. `/strategies/new` 与 `/strategies/1/edit`：`1440×900` 下双栏并排（列宽比 `1.40`）、右栏 `position === "sticky"`、`overflow === 0`；`820×900` 与 `390×844` 下平滑单列且 `overflow === 0`。
  2. 实盘策略风险定仓闭环：切换「按单笔风险比例」、修改 `risk_per_trade_pct=1.5` 与 `max_position_pct=25` 后试算卡实时显示 `1.50%` / `25.0%` / `150.00 U` / `7,500.00 U`（带 `.is-live` 红框）；提交弹出 `.pp-confirm[open]` 红框二次确认，确认后 `PUT /api/strategies/1` 持久化成功，刷新准确回显 `mode="risk"`、`1.5`、`25.0`。
  3. 软刷新与变量胶囊：干净态触发 `_softRefreshMainContent()` 后点击 `{timeframe}` 胶囊精准插入光标位置 `3 -> 14`、`dataset.dirty === "true"`，`Ctrl+S` 与 `Meta+S` 均 `defaultPrevented === true` 并触发实盘确认弹窗。
  4. 纯规则模式与回测跳转：关闭 AI 模式后 `#copilotRulesCard` 正确显现；点击「带当前标的去回测 →」在 `/backtest` 准确预填 `ETH-USDT-SWAP` / `1h` / `okx` 且不自动发起回测；`/prompt-templates` 共享渲染全部 30 个变量胶囊；全流程 `consoleErrorCount === 0`、`pageErrorCount === 0`。

## Step 2C（`/settings` 系统设置 macOS 左目录右面板双栏升级 + 密钥可见性切换）已完成内容

状态：Step 2C 已全部实现，通过全量 Python（421 项）/ Node（23 项）自动化测试、发布路径检查与隔离 `/tmp` Headless Chrome CDP E2E 实测，已推送至 `origin/wip/apple-hig-batch2`。第二批 Apple HIG 升级（Step 2A + Step 2B + Step 2C）全部开发检查点均已就绪，下一步进入第二批独立只读复审与提 PR。

1. **`/settings` 升级为 macOS System Settings 左目录右面板双栏布局**（`templates/settings.html`、`static/settings.js`、`static/apple-studio.css`）：
   - 桌面端（`>= 960px`）采用 `220px`（`position: sticky; top: 72px`）左侧目录导航 + `minmax(0, 1fr)` 右侧聚焦面板双栏 Grid；分屏与移动端（`< 960px`）自动收口为顶部横向紧凑胶囊栏，零横向溢出。
   - 100% 保留原有 5 个独立 `<form data-section="...">`（`account` / `ai` / `notification` / `binance` / `advanced`）及其原始 SSR DOM 顺序与全部 `<input>` 字段（零嵌套、零增删后端字段），按四大心智分类归组为「交易账户凭据（`#account`，聚合 OKX + 币安/Bybit）」「AI 决策引擎（`#ai`）」「通知与推送（`#notify`）」「连接与运行参数（`#advanced`，兼容 `#risk` 别名）」。
   - 支持点击与键盘 `ArrowUp`/`ArrowDown`/`ArrowLeft`/`ArrowRight`/`Home`/`End`/`Enter`/`Space` 切换，同步更新 `aria-selected` 与 URL hash，刷新或带 hash 直达自动恢复分组；`advanced` 持仓模式继续保持惰性加载（仅切换至该分组或带 `#advanced` 访问时读取，不破坏页面首屏只读约束）。
2. **左侧未保存脏状态圆点、状态微标与双平台 `⌘S` / `Ctrl+S` 精准聚焦保存**（`static/settings.js`、`static/interactions.js`）：
   - 任意分组内表单修改后左侧对应分类项实时点亮 `.jx-settings-dirty-dot` 并更新无障碍提示，切换分类保留草稿且全局 `beforeunload` / 顶栏切环境守卫持续覆盖所有分组（含隐藏分组），保存成功后自动消退并同步更新分类状态微标。
   - 优化 `static/interactions.js` `_isFormVisibleInDetails` 对 `[data-settings-panel][hidden]` 的可见性判断：`/settings` 下 `⌘S` / `Ctrl+S` 优先提交焦点所在的可见表单，否则在当前激活可见分组内查找脏表单或主表单调用 `requestSubmit()`，绝不盲目提交隐藏分组表单；在账户组切换至实盘并按 `⌘S` / `Ctrl+S` 100% 触发红色 `confirmAction` 二次确认框。
3. **全量密钥输入框安全明文核对开关与保存自动复位**（`templates/settings.html`、`static/settings.js`、`static/apple-studio.css`、`templates/base.html`）：
   - 为 `/settings` 全部 16 个 `type="password"` 凭据输入框补齐 `.jx-secret-toggle` 切换按钮（`type="button"`、`aria-pressed`、`aria-label`，字号 `>= 13px`，对比度 `>= 4.5:1`，`@media (pointer: coarse)` 下触控热区高度 `>= 44px`）。
   - 表单保存成功后自动通过 `resetFormSecrets(form, { clearValues: true })` 将已展开明文的密钥框复位为 `type="password"`、`aria-pressed="false"` 并清空已提交密钥值，防止明文残留泄密。
   - 同步更新 `apple-studio.css`、`interactions.js`、`settings.js` 缓存版本号至 `?v=20261230-6`（保持 `monitor.js` / `strategy_docs.js` 为 `20261230-1`）。
4. **新增前端回归单测**（`tests/apple-hig-batch2-step2c.test.cjs`）：覆盖 4 分类切换/hash 恢复/键盘导航/惰性加载、跨分组草稿保留与脏状态圆点亮起/消退、`⌘S`/`Ctrl+S` 精准路由至当前可见分组、密码明文切换与保存后自动复位，以及全量 16 个密码框切换钮 SSR 契约校验。

## Step 2C 验证结果（2026-12-30）

- **Python 全量单测**（隔离 `/tmp` SQLite 临时库与临时密钥，含 `test_phase_one.py`、`test_workspace_views.py`、`test_frontend_safety_and_state_sync.py`、`test_ui_typography.py`、`test_monitor.py`、`test_preview_and_risk_display.py`）：`Ran 421 tests in 35.136s`，`OK`。
- **Node 全量单测**（`node --test tests/*.test.cjs`）：`tests 23, pass 23, fail 0`。
- **发布路径与差异检查**：`python3 scripts/release_check.py` 通过；`git diff --check` 通过。
- **隔离 `/tmp` 临时库 Headless Chrome CDP E2E 实测**（禁用调度器，测完已终止进程并删除 `/tmp` 临时目录）：
  1. `1440×900` 桌面端：左导航 `220px`、`position: sticky`、左右并排、`overflow: 0`，4 分类切换与 URL hash 同步准确。
  2. 「AI 决策引擎」编辑与保存：修改模型与密钥后左侧圆点点亮，点击明文开关切换为 `type="text"` / `aria-pressed="true"`，失焦后按 `Ctrl+S` 精准发起 `PUT /api/system/config` 保存，圆点清除且密钥框自动复位为 `type="password"` / `aria-pressed="false"` / 空值。
  3. 「交易账户凭据」实盘保护：切至实盘并按 `Meta+S`，100% 弹出 `.pp-confirm[open]`（含 `.btn-danger` 红色按钮）。
  4. 响应式与双平台：`820×900` 与 `390×844` × 暗/亮均 `overflow: 0`、顶部横向胶囊栏；`390×844` 粗指针下 `.jx-secret-toggle` 高度 `44px`；Windows UA（`Win32`）首次加载 `/settings#ai` 准确恢复 AI 分组且全部键帽显示 `Ctrl+S` / `Ctrl+K`（零 `⌘` 残留）；全流程 `consoleErrorCount === 0`、`pageErrorCount === 0`。

## 下一步：第二批（Step 2A + 2B + 2C）独立只读复审与提 PR

- `wip/apple-hig-batch2` 已包含 Step 2A、Step 2B、Step 2C 全部检查点，PR #18 已通过复审并合并至 `origin/main`（合并提交 `882add0`）。

---

# 任务 33：第三批 Apple HIG 最终收口 — Step 3A（概览 8:4 一屏 Bento 驾驶舱 + 零 CLS 骨架屏 + 轮询微高亮与金融数字/中文口径统一）

状态：Step 3A 已全部实现，通过全量 Python（421 项）/ Node（27 项）自动化测试、发布路径检查与隔离 `/tmp` Headless Chrome CDP E2E 实测，已推送至 `origin/wip/apple-hig-batch3`，待下一会话接续 Step 3B。

- 基线提交：`origin/main` @ `882add0`（PR #18 合并基线）。
- 当前检查点分支：`wip/apple-hig-batch3`。
- 范围红线：零后端交易/风控/下单/数据库结构改动（`app/routers/pages.py` 仅增加只读本地表查询用于概览告警与 `/trades` 口径诚实展示），100% 保留既有测试断言与 Fail-Closed 数据诚实度。

## Step 3A 已完成内容

1. **`/overview` 升级为 `8 : 4` 黄金一屏 Bento 驾驶舱**（`templates/overview.html`、`app/routers/pages.py`、`static/apple-studio.css`）：
   - **第 0 层（按需置顶风险警示横幅 `#overviewRiskBanner`）**：正常无异常时不渲染（`0px` 占位）；当本地数据库存在全局紧急停止激活、启用策略连续报错达熔断阈值、或近期运行日志存在 `PROTECTION_FAILED` / `UNKNOWN` 时，只读查表置顶展示高对比度红灯警示并附 `/risk`、`/logs` 直达入口。
   - **第 1 层（4 列紧凑核心指标带）**：保留全部既有 Fail-Closed 语义文案与 `data-okx-env-badge` / `全环境汇总` 徽章，为 4 项核心数值标注稳定 `data-metric-key` 属性。
   - **第 2 层（`8 : 4` 非对称双栏 Bento，`< 1024px` 单列折叠）**：左 `1.75fr` 账户权益曲线（保持 `#equityChart` 与 `#chartSummary` 契约，紧凑高度 `220px`），右 `1fr`「策略脉冲 & 最近执行」紧凑卡片（展示运行中/已暂停/熔断计数及最近 5 条执行记录，点击直达 `/strategies` 或 `/logs`）。
   - **第 3 层（首屏收底 · 当前持仓紧凑快览）**：展示前 5 条本地持仓摘要，直出本地 TP/SL 记录提示（`已记 TP/SL` / `仅记止盈` / `仅记止损` / `未记 TP/SL`，不宣称「已保护」），保留空仓/未同步 Fail-Closed 提示与 `/positions` 入口。
2. **业绩账本（`/report` ↔ `/trades`）页内互通与 `/trades` 口径收口**（`templates/report.html`、`templates/trades.html`、`static/trades.js`、`app/routers/pages.py`、`static/apple-studio.css`）：
   - 在 `/report` 与 `/trades` 顶部工具条新增统一 `.jx-ledger-switch` 胶囊视图切换（「业绩归因报告」↔「历史成交账本」），100% 兼容原有双路由与 `.pp-section-tabs`。
   - 修正 `/trades` 与 `static/trades.js` 硬编码文案为「OKX 模拟盘成交账本」与「同步 OKX 模拟盘成交」；当顶栏处于实盘模式时额外显示诚实作用域提示，消除与顶栏实盘状态的矛盾感。
3. **模块 5：零 CLS 骨架屏、轮询数值微高亮、金融数字格式化与 `/risk` 中文映射、版本号同步**（`static/apple-studio.css`、`static/monitor.js`、`static/app.js`、`templates/risk.html`、`templates/report.html`、`templates/backtest.html`、`templates/prompt_templates.html`、`templates/positions.html`、`templates/base.html`、`templates/login.html`、`templates/logs.html`）：
   - **零 CLS 骨架屏与定高容器**：新增 `.jx-skeleton`（`prefers-reduced-motion: reduce` 下静止）与稳态 `min-height` 容器，接入 `/risk`（`#concentrationBox`、`#alertsBox`、`#guardsBody`）、`/report`（拆解表与明细表）与 `/prompt-templates`（`#templateList`）。
   - **15s / 30s 轮询数值微高亮**：`static/monitor.js` 软刷新替换 `#monitorContent` 前后比对 `[data-metric-key]` 文本，仅对值发生变化的节点施加 `600ms` `.jx-metric-pulse` 主题色微闪（未变节点不闪，`prefers-reduced-motion: reduce` 禁用），已标注 `/overview` 与 `/positions` 核心指标。
   - **全局 `fmtMoney` / `fmtPct` 与 `/risk` 状态中文化**：在 `static/app.js` 新增千分位格式化工具（非有限数/`null`/`NaN` 统一返回 `—`），接入 `/risk`、`/report`、`/backtest`；在 `templates/risk.html` 渲染层完整映射 `VALID` / `STALE` / `UNKNOWN` / `MISSING_SYNC` / `PROTECTION_FAILED` 为中文表述（后端 API JSON 枚举值 100% 不变）。
   - **收口第二批复审 `Low-1`**：将 `templates/login.html`、`templates/base.html` 及所有模板引用的被修改静态资源（`apple-studio.css`、`app.js`、`monitor.js`、`trades.js`）缓存版本号统一同步至 `?v=20261231-1`（同步更新 `tests/test_monitor.py` 与 `tests/test_frontend_safety_and_state_sync.py` 版本断言）。
4. **新增前端回归单测**（`tests/apple-hig-batch3-step3a.test.cjs`）：覆盖 `fmtMoney`/`fmtPct`、`monitor.js` 仅变化指标微高亮、`/risk` 中文状态映射以及 `login.html` / `base.html` 样式版本号一致性。

## Step 3A 验证结果（2026-12-31）

- **Python 全量单测**（隔离 `/tmp` SQLite 临时库与临时密钥，含 `test_ui_typography.py`、`test_frontend_safety_and_state_sync.py`、`test_phase_one.py`、`test_monitor.py`、`test_workspace_views.py`、`test_preview_and_risk_display.py`）：`Ran 421 tests`，`OK`。
- **Node 全量单测**（`node --test tests/*.test.cjs`）：`tests 27, pass 27, fail 0`。
- **发布路径与差异检查**：`scripts/release_check.py` 通过；`git diff --check` 通过。
- **隔离 `/tmp` 临时库 Headless Chrome CDP E2E 实测**（禁用调度器，测完已终止进程并清理 `/tmp` 目录）：
  1. `/overview`（`1440×900`）：正常态无警示横幅（`hasBanner: false`）、`8 : 4` 双栏并排（列宽比 `1.75`，`bentoBottom: 822px`，持仓卡首屏起底 `838px`）、`overflow: 0`；注入全局紧急停止与 `PROTECTION_FAILED` 后 `#overviewRiskBanner` 准确置顶现身（`height: 152px`，含 `/risk` 与 `/logs` 链接）；`820×900` 与 `390×844` × 暗/亮 4 组合均 `overflow: 0`。
  2. 首屏 CLS 实测对比（`settledH - earlyH`）：`/prompt-templates` 由 `+144px` 收敛至 **`0px`**（`1079 -> 1079`）；`/report` 由 `+197px` 收敛至 **`+20px`**（`1378 -> 1398`）；`/risk` 由 `+343px` 收敛至 **`+134px`**（`1204 -> 1338`，含动态风控警示条），且 `/risk` 页面可见文本 `hasRawStale === false`、`hasRawMissingSync === false`、`hasRawUnknown === false`（显示 `数据：已过期`、`账本不可信（未确认）`）。
  3. `/report` ↔ `/trades` 页内切换顺畅，`/trades` 准确显示 `OKX 模拟盘成交账本` 与 `同步 OKX 模拟盘成交`，`overflow: 0`；全流程 `consoleErrors: []`、`pageErrors: []`。

## Step 3B（Apple Stocks 十字准星交互图表 + 实时主题响应 + 全站去 CDN 100% 离线本地化）已完成内容

状态：Step 3B 已全部实现，通过全量 Python（421 项）/ Node（30 项）自动化测试、发布路径检查与隔离 `/tmp` Headless Chrome CDP 严格断网离线 E2E 实测，已推送至 `origin/wip/apple-hig-batch3`。第三批 Apple HIG 升级（Step 3A + Step 3B）全部开发检查点均已就绪，下一步进入第三批独立只读复审与提 PR。

1. **`static/chart-lite.js` 与 `static/kline-lite.js` 升级 Apple Stocks 十字准星 Scrubbing 与实时换肤**（`static/chart-lite.js`、`static/kline-lite.js`、`templates/report.html`、`templates/backtest.html`）：
   - **悬停 / 触摸 Scrubbing**：绘制阶段缓存有效数据点/K 线坐标，绑定 `pointermove` / `pointerdown` / `pointerleave` / `pointercancel`（`requestAnimationFrame` 节流、`touch-action: pan-y`），二分查找最近数据点绘制 `1px` 虚线垂直准星、主题描边高亮圆点及防越界顶部读数胶囊（所有 Canvas `ctx.font` 严格 `>= 13px`），并支持 `onHover(pointOrNull)` 回调实时联动页内摘要栏；`pointerleave` 自动清除准星并恢复默认汇总。
   - **实时 `themechange` 响应与零泄漏生命周期**：内置 `window` `themechange` / `resize` 与 `ResizeObserver` 监听，切换日/夜主题时无需刷新页面即刻重读 CSS 语义变量并重绘；完善幂等 `destroy()` 并在同 `<canvas>` 重新初始化前自动销毁旧实例，彻底杜绝 `monitor.js` 15s 轮询与顶栏软刷新监听器泄漏。
2. **`/overview` 统一切换至本地增强版 `chart-lite.js`**（`templates/overview.html`、`static/overview.js`）：
   - 移除 `Chart.js` 外网 CDN 脚本，改由本地 `/static/chart-lite.js?v=20261231-2` 驱动 `#equityChart`，100% 保留 `#chartSummary` 期初/期末汇总与悬停单点实时读数预览、15s 轮询与 `jx:content-refreshed` 软刷新重绘能力。
3. **Bootstrap 5.3.3 & Bootstrap Icons 1.11.3 全量离线本地化**（`static/vendor/`、`templates/base.html`、`templates/login.html`）：
   - 本地托管 `static/vendor/bootstrap/bootstrap.min.css`、`bootstrap.bundle.min.js`（已清理末尾悬空 `sourceMappingURL`）、`static/vendor/bootstrap-icons/bootstrap-icons.min.css` 及 `fonts/bootstrap-icons.woff2` / `.woff`。
   - 全仓 `templates/` 与 `static/` 外网 CDN 引用计数清零（`0`），同步更新 `chart-lite.js`、`kline-lite.js`、`overview.js` 缓存版本号至 `?v=20261231-2`（保持 `monitor.js?v=20261231-1` 兼容既有测试断言）。
4. **新增前端回归单测**（`tests/apple-hig-batch3-step3b.test.cjs`）：覆盖 `chart-lite.js` / `kline-lite.js` `pointermove` 最近点命中与 `pointerleave` 复位、`themechange` 即时重绘、`destroy()` 与同画布重初始化零监听器泄漏、`>= 13px` 字号护栏，以及全仓零 CDN 与本地 vendor 资产非空校验。

## Step 3B 验证结果（2026-12-31）

- **Python 全量单测**（隔离 `/tmp` SQLite 临时库与临时密钥，含 `test_ui_typography.py`、`test_frontend_safety_and_state_sync.py`、`test_phase_one.py`、`test_monitor.py`）：`Ran 421 tests in 34.724s`，`OK`。
- **Node 全量单测**（`node --test tests/*.test.cjs`）：`tests 30, pass 30, fail 0`。
- **发布路径与差异检查**：`python3 scripts/release_check.py` 通过；`git diff --check` 通过。
- **隔离 `/tmp` 临时库 Headless Chrome CDP 严格断网离线 E2E 实测**（CDP `Fetch.enable` 拦截阻断一切非 `127.0.0.1` 外部请求，禁用调度器，测完已终止进程并删除 `/tmp` 临时目录）：
  1. `/login` 与登录后全部 13 个页面：`blockedExternalCount === 0`、`failedRequestCount === 0`、`consoleErrorCount === 0`、`allHaveBootstrap === true`、`allHaveBootstrapIconsFont === true`、侧栏宽度恒定 `216px`、`maxOverflow === 0`。
  2. `/overview`（`#equityChart`，`41,276` 非空像素）、`/report`（`#repCurveCanvas`，`92,083` 非空像素）、`/backtest`（`#btKlineCanvas` `17,884` 像素 & `#btEquityCanvas` `56,899` 像素）：全部 4 张画布 `pointermove` 均激活准星并实时更新摘要读数，`pointerleave` 完整复位，点击 `#themeToggleBtn` 即时同步重绘画布像素。

## 第三批独立复审阻塞修复（High-1 与 Low-1，2026-12-31）

- **High-1（`/overview` 第 0 层风险横幅漏报真实引擎熔断策略）**（`app/routers/pages.py`、`tests/test_workspace_views.py`）：
  - 将 `overview_page` 熔断告警过滤由 `enabled_strategies` 修正为全量 `strategies`（对齐 `app/engine.py` 熔断自动置 `enabled=False` 与 `app/risk_overview.py` 判定口径），并在 `tests/test_workspace_views.py` 新增 `test_overview_risk_banner_reports_engine_tripped_disabled_strategy_and_ignores_manual_pause` 回归单测，覆盖真实引擎熔断态（`enabled=False, consecutive_errors=5, max_consecutive_errors=5`）触发 `#overviewRiskBanner` 以及普通手动暂停（`enabled=False, consecutive_errors=0`）不误报。
- **Low-1（`/backtest` 软刷新未销毁旧图表实例与监听幂等保护）**（`templates/backtest.html`、`tests/apple-hig-batch3-step3b.test.cjs`）：
  - 新增 `disposeBacktestCharts()` 与 `onBacktestContentRefreshed()`（通过 `window._onBacktestContentRefreshed` 保证监听注册幂等不重复累积），在 `jx:content-refreshed` 触发时立即销毁 `_klineChart` 与 `_eqChart` 释放全局/画布监听及 `ResizeObserver`；在 `tests/apple-hig-batch3-step3b.test.cjs` 新增软刷新销毁与单监听器计数回归单测。
- **复审修复后全量验证**：
  - Python 全量单测：`Ran 422 tests in 31.022s`，`OK`。
  - Node 全量单测：`node --test tests/*.test.cjs` -> `tests 31, pass 31, fail 0`。
  - 发布路径与空白检查：`python3 scripts/release_check.py` 与 `git diff --check` 通过。

## 下一步：第三批（Step 3A + Step 3B + 复审修复）终验与提 PR

- `wip/apple-hig-batch3` 已完成第三批全部开发与复审阻塞修复，待提 PR 合并至 `main`。
