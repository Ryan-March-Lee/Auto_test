# S2.1 · 统一逐点提交适配与重试幂等

## 判定
- 判定：非阻断。
- 交付：新增 `application.resume.checkpoint` 逐点提交适配器 `PointCommitAdapter`（别名 `PointCheckpointAdapter`）、`PointCheckpointPort` 与 `CheckpointStorageFailure`。适配器只允许有效、完整、含实测值且未取消的点进入 `ResumeStorePort.commit_point`；进度、最后成功位置和完成标记事实来自存储返回；同轮重试按稳定逻辑点幂等，跨轮必须传入新轮次。存储异常原样重抛，保留提交前最后成功位置，并在适配器锁外触发报警、失败回调和安全停机回调；失败点不发布成功实时/进度事件。`_Service` 增加可选 `checkpoint` 注入、委托助手和不触碰 checkpoint/数据库的安全停机请求，旧调用方保持兼容。新增 `tests/test_resume_checkpoint.py` 覆盖真实 SQLite 事务回滚、幂等、无效/取消/未完成点、失败信号、事件时序和慢写入期间安全清理。
- 独立审查：非阻断。独立审查核对全量正式证据、源码和未跟踪文件，并独立复跑续测适配器及架构/静态/三类测量模块；判定无阻断或需裁决项。报告回执与独立证据：`artifacts/resume-plan/S2.1/review/l3-verify/verify-20261225T115732Z/verification.json`、`artifacts/resume-plan/S2.1/review/targeted/20261225T115749Z-bd25f540cfe9/`、`artifacts/resume-plan/S2.1/review/targeted-gates/20261225T120326Z-cf4e1eac3ede/`。
- 缺口：适配器按本步单阶段、单循环、单实例使用约束交付。独审发现跨任务复用时可能丢失被切回任务的失败前位置（F1），并发提交时失败调用方可能在回调后再次等待适配器锁（F2），并发成功事件可能与提交顺序不同（F3）；这些场景不属于 S2.1 的单阶段测量循环判据，后续 S2.2–S2.4 必须为每个阶段任务使用独立或固定 `stage_task_id` 的适配器、单线程逐点调用，且保持 `markers` 与 `ScanRound` 一致。B1/B2 交接约束为：调用方传入 `IN_PROGRESS` 轮次，只有阶段自身完成判据满足时才置完成标记/闭合轮次；重复点提交使用一致的 `markers`。真实硬件、断电耐久性和硬件 smoke 不在本步范围。
- 责任编号：无 S2.1 主责台账项；现有 `S1.2-N4` 仍由 `S4.1` 负责，`S1.2-N5` 仍由 `S5.1` 负责，未新增、关闭或改派台账项。
- 出口：未触发；`B-exit` 需待 S2.2、S2.3、S2.4 交付后统一核验。

## 证据
- 基线：业务 `main` HEAD `9c1ed676c455a5602f28b28f870a39e3e64ce3c3`；当前 Spec SHA-256 `AB2B153CEFA0B7B95B01420E762B4D971169590E77BE6838234A42F1A7F65618`；提示词仓库 HEAD `1fab338f42f51ff140276d3c79c5a81f1cfaf1b1`；Python 按 `.env` `AUTO_TEST_PYTHON=D:\Anaconda\envs\Auto_test\python.exe`（3.11.18）。
- 受审版本：实施前快照 `artifacts/resume-plan/S2.1/implementation/pre/snapshot-20261225T112945Z/snapshot.json`，实施后快照 `artifacts/resume-plan/S2.1/implementation/post/snapshot-20261225T114751Z/snapshot.json`；实施后当前 verify `artifacts/resume-plan/S2.1/implementation/l3-checks/verify-20261225T115057Z/verification.json` 退出 0。非 `artifacts/` 变更精确为计划白名单三个文件：`application/resume/checkpoint.py`、`application/measurements/service_base.py`、`tests/test_resume_checkpoint.py`；验证前后快照 `artifacts/resume-plan/S2.1/verification/pre/snapshot-20261225T115156Z/snapshot.json` 与 `snapshot-20261225T115458Z/snapshot.json` 无漂移，独立 verify 退出 0。
- 正式验证：`tools/run_tests.py --evidence resume-plan/S2.1/verification`，offline/full/fast，32/32 步退出 0；编译检查、依赖锁检查、仓库门禁、UI、根目录测试、unit、simulation 和各 integration 独立进程均通过。正式证据：`artifacts/resume-plan/S2.1/verification/20261225T115212Z-fbe5b435b344/`，`exit-code.txt=0`。
- 独立审查：审查期间受审输入快照无漂移；`tests.test_resume_checkpoint` 24 项独立复跑退出 0，架构/静态/线损/驱放/主功放相关定向复跑退出 0。独立探针验证真实 SQLite 触发器回滚、失败回调锁外执行、F1/F2/F3 边界及计划反例；原始证据与实施期红绿批次均保留在 `artifacts/resume-plan/S2.1/implementation/` 与 `artifacts/resume-plan/S2.1/review/`。
- 首次定型交接：从 `application.resume.checkpoint` 导出 `PointCommitAdapter`、`PointCheckpointAdapter`、`PointCheckpointPort`、`CheckpointStorageFailure`；适配器 `commit_point` 支持点对象及显式 `stage_task_id` 调用形式，跳过返回 `None`，实际提交返回存储的 `PointCommitResult`，失败原样抛出。失败回调优先使用 `lambda failure: ...` 接收 `CheckpointStorageFailure`；安全停机回调默认零参，需传递失败事实时由调用方显式包装。该模块不在 `application.resume.__init__` 再导出。后续测量服务不得让适配器取得/释放租约、删除任务或推断异常退出。
