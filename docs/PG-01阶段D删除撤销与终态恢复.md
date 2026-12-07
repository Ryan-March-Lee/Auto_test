# PG-01 阶段 D：删除、撤销和终态恢复

- 日期：2026-12-06
- 依据：[PG-01 分阶段重构计划](PG-01运行数据一致性与持久化事务分阶段重构计划.md)、[阶段 A 并发与恢复契约](PG-01阶段A并发与恢复契约.md)
- 范围：D-1～D-11。复用阶段 B/C 的运行锁、mutation、删除认领和正式结果补登记能力。
- 边界：manifest v1/v2 不变；正式阶段结果正文与运行引用仍是两个提交边界；不承诺断电耐久性。

## 1. D-1～D-5 删除与单文件撤销

### 1.1 失败关闭与删除认领

- `FileRunDeletion` 在 manifest 缺失、损坏、不可读或 `RUNNING` 时拒绝删除；批量历史删除继续逐项返回失败，不中断其它运行。
- 目录不存在时仍委托仓储检查，区分真正不存在与已认领但续清未完成，不再提前伪装幂等成功。
- `discard_run()` 在同一运行锁内复核实际基线和状态；`RUNNING` 拒删，基线过期返回 `RunManifestConflictError`。
- 破坏性动作前发布 `run_delete_intent`，随后把目录改名到同卷隔离目录。改名成功是认领点；迟到启动/写入失败。改名失败记录 `aborted` 并保留原目录。

### 1.2 不可变操作事件

新增 `infrastructure/persistence/operation_log.py`：

- 控制记录位于 `<runs_root.parent>/.run-control/v1/<root_digest>/operations/<operation_id>/<event_id>.json`。
- 每条事件先写独占临时文件，flush/fsync 后以不覆盖目标的命名操作发布；已发布事件不修改、不删除。
- 固定封套（版本、operation/event UUID、根目录、run、事件种类、时间）由日志模块独占生成，`details` 不得覆盖；读取时复核 UUID、目录名、根目录、事件类型与结果状态。
- 损坏、未知版本、身份冲突、互斥结果或隔离路径越界显式要求人工核查，不解释为成功。
- 旧版 `deletions/*.json`、`discards/*.json` 认领仍可读取和续清；旧运行 manifest 无需迁移。

### 1.3 单文件撤销重放

`discard_file()` 在意图中记录相对路径、隔离位置、期望 SHA-256 和大小：

1. 意图发布失败时，原文件和 manifest 均不变。
2. 文件先隔离，再提交删除引用；普通提交失败恢复原文件并记录 `restored`。
3. 中断后直接重试会先恢复原有引用，再执行新的撤销，不会留下悬空有效引用。
4. `recover_interrupted_deletions()` 只操作已认领隔离项，重新核验身份、摘要和最新 manifest：
   - 原位置无文件且引用仍有效：恢复隔离文件；
   - 原位置已有后来写入/登记的文件：保留它，只清理本操作隔离副本；
   - 引用已删除：清理隔离副本；
   - 隔离文件摘要变化或与当前登记冲突：转人工，不盲删；
   - 原文件、隔离文件和 manifest 引用均无法证明操作结果：追加 `unknown` 并持续要求人工核查。
5. 清理失败可再次续清；成功后重复恢复为空。运行删除恢复不按旧 run_id 删除同名新运行，也不进入独立阶段结果目录。

## 2. D-6 多文件阶段提交

新增 `RunRepositoryPort.commit_stage_files()`，`RunStageRecorder.complete()` 的真实仓储路径已迁移：

- 每个阶段文件先写独占暂存路径，计算 SHA-256/大小；序列化不持有通用运行锁。
- 进入提交区后重读 manifest，复核阶段状态、目标不存在且未登记，再发布 `stage_files_intent`。
- 所有文件齐备后通过 Windows `MoveFileExW`（不设置 `MOVEFILE_REPLACE_EXISTING`）逐个不覆盖发布，在同一内存 manifest 中登记全部引用并提交 `completed`；逐文件登记不再作为完成条件。
- 规范化后重复路径显式拒绝；任一目标已存在或已登记即拒绝覆盖，预先存在的拆分文件保持原样。
- 发布失败回滚本次已发布且未登记的新文件；回滚前复核摘要，回滚失败保留操作记录并要求人工核查。
- manifest 替换抛错时在同一运行锁内重读复核：仍为原文档则回滚，已等于目标文档则收敛为 `committed`，观察到第三种文档才视为 `unknown` 并保留已发布文件供按摘要恢复；进程中断由操作记录恢复器处理。
- manifest 已提交而结果事件发布失败时返回 `commit_state='committed'`，要求按摘要核查，不伪装完整成功。
- 阶段结果目录的权威正文仍由 C-9 的 `StageResultNotRecorded` / `retry_stage_result()` 处理，不与运行目录多文件提交混为一个事务。

## 3. D-7～D-11 终态待记账与恢复

### 3.1 待记账模型

新增 `application/ports/terminal_accounting.py` 与 `infrastructure/persistence/terminal_accounting.py`：

- `PendingTerminalRecord` 固定保存 operation_id、run、stage、目标终态、原因、登记错误、清理事实和创建时间。
- `CleanupFacts` 独立表达 `unknown` / `succeeded` / `failed`；取消不会把清理失败改写成测量失败。
- 失败/取消收尾先发布 `terminal_accounting_intent`，再提交 manifest；登记失败用同一操作身份追加结构化错误。
- 持久化 intent 读取是 `TerminalAccountingPort` 的强制契约；重放前必须逐字段核对操作身份，伪造 DTO、缺失 intent 和端口返回身份不一致均拒绝。
- 恢复记录发布失败抛 `ManualTerminalAccountingRequired`；登记失败但待记账记录已发布时抛 `TerminalAccountingError` 并保留 `pending_recovery`。
- `app.gui_runtime._stage_recorder()` 为真实运行仓储注入 `FileTerminalAccounting`。未注入端口的旧调用方保持原 manifest 语义，但 `last_accounting_outcome` 明确标记 `manual_review=True`，不再把仅记日志当作可靠恢复。

### 3.2 三个测量用例

- 线损、驱动映射、主功放的 `_record_failure()` / `_record_cancel()` 均传入清理事实并读取记账结果。
- 原测量异常/取消异常保持主异常身份，记账错误附到 `terminal_accounting_error`、`pending_recovery`、`manual_review` 和 `__notes__`。
- 驱动映射的失败诊断、线损/主功放的部分结果仍是原流程产物；恢复不重新搜索、不重新测量、不重新清理。
- 主功放保留原异常附注；`StageResultNotRecorded` 的取消、失败、结果已保存及 `complete_stage` / `complete_run` 路径继续区分。

### 3.3 只重试记账

`RunStageRecorder.list_pending_terminal()` / `retry_terminal()`：

- 重启后按 run/stage/operation_id 读取控制记录，不依赖旧异常对象。
- 在运行锁内重读 manifest；同一目标终态幂等，对立终态、已完成/跳过阶段或运行身份不匹配显式拒绝。
- 终态竞争只允许实际提交目标阶段且运行状态相容的操作收敛；先提交的对立终态不会被后到操作吸收或误记为成功。
- 只提交目标终态，不调用测量服务或硬件清理；恢复成功后只追加一次结果事件。
- 结果事件写入失败时保留 pending 并标记人工核查，不把已提交终态误报为未提交。

## 4. 验证证据

新增：

- `tests/test_pg01_phase_d.py`：22 项，覆盖坏 manifest 批量失败关闭、意图失败、删除/启动边界、隔离续清与同名新运行、撤销中断矩阵、后来文件保护、证据不足转人工、多文件成功/失败/提交结果未知、不覆盖发布及终态重启恢复。
- `tests/test_pg01_terminal_accounting.py`：17 项，覆盖终态双重失败、强制持久化意图契约、伪造 DTO、无 intent、并发 failed/cancelled、同目标幂等、对立终态、三个用例主异常保留及零硬件调用。
- 同步更新既有提交失败替身、静态质量白名单和 JSON 写入点登记；没有新增用户配置写入路径。

完整门禁（2026-12-06 阶段 D 收尾历史快照，`.env` 指定 Python 3.11.18 / Auto_test；不代表当前测试总数）：

- `tools/run_tests.py`：根目录 2721 项通过（10 项环境跳过）；单元/仿真门禁通过；UI 1377 项通过；全部隔离接线模块通过。
- 阶段 D 与三个测量用例定向回归：132 项全部通过。
- `launcher.py --check`：通过，依赖锁一致。
- `launcher.py --validate-config`：通过；仅有现有设备绑定来自模拟扫描的警告。

当前全局验证结果见[主计划](PG-01运行数据一致性与持久化事务分阶段重构计划.md)第 0 节；阶段数字保留为历史证据，不随后续阶段改写。

## 5. 残余风险与后续边界

- **入口状态（2026-12-07 R-5 同步）：** 本节内核已完成。R-1 已接入 GUI 启动续清及 `launcher.py --list-pending-recovery` / `--recover-pending`；R-2 已接入 `--pending-terminal RUN_ID` / `--retry-terminal RUN_ID [--operation-id ID]`，覆盖进程重启后的待记账终态重放。C-9 的异常对象补登记仍不是 R-2 的职责；归档产物修复由 R-3 的 `--repair-artifacts RUN_ID [--retry-failed]` 提供。详见[PG-01 分阶段重构计划](PG-01运行数据一致性与持久化事务分阶段重构计划.md)第 3 节。
- 终态控制记录目前保存测量服务已经返回/抛出的**清理结果**；尚未在 `services` 内部每次硬件清理前发布清理意图。A-2 的完整“清理前意图 → 清理结果”事件链需要与 PG-02 的清理边界改造一起接入，不能把本轮结果记录外推为完整清理恢复保证。
- 任意 `write_run_json(overwrite=True)` 仍是通用显式覆盖入口；D-6 只把阶段完成迁移为不覆盖的多文件提交。已登记校准来源文档的版本化覆盖协议不在本轮范围内。
- 操作事件按审计/恢复需要无限期保留，历史增长不增加锁数量，但会增加控制目录扫描成本；未来回收策略必须先排除未完成操作和悬挂引用。
- 普通进程中断与替换失败测试不是断电证据；目录项耐久性仍由 E-2 独立验证。
- 绕过仓储的旧版本、脚本和手工编辑不受协调保护；上线仍需限制混跑。
