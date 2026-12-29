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
