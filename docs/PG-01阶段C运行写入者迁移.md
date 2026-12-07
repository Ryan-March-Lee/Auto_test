# PG-01 阶段 C：运行写入者迁移

- 日期：2026-12-06
- 依据：[PG-01 分阶段重构计划](PG-01运行数据一致性与持久化事务分阶段重构计划.md)、[阶段 A 并发与恢复契约](PG-01阶段A并发与恢复契约.md)、[阶段 B 测试基座和统一提交内核](PG-01阶段B测试基座与统一提交内核.md)
- 范围：C-1～C-9。C-1～C-6 已在阶段 B 收尾时完成；本次交付剩余 C-7～C-9。
- 边界：未引入多文件阶段发布事务、持久化待记账日志或断电耐久性承诺；正式结果正文与 manifest 仍是两个可恢复边界。

## 1. C-7 发布归档产物

### 1.1 独占暂存

`ResultArchivalService._generate_one()` 为每次生成创建 `artifacts/.<正式文件名>.<uuid>.tmp`，CSV/报告渲染不持有通用运行锁。生成端口必须写回该次请求的暂存路径；返回其它路径仍按产物失败处理。摘要与大小在发布前从暂存文件取得。

报告图表同样隔离：暂存报告先把图表渲染到本次任务独占目录，再按图表内容的完整 SHA-256 改成兄弟文件名。相同内容复用同名文件且不修改其 mtime，不同内容不会覆盖已发布报告引用的图表；内容寻址还保证相同结果可确定性重建报告，历史修复仍能核验旧摘要。阶段 C 之前的固定图表名报告在新布局摘要不符时按旧布局确定性重试；旧图表已被替换时拒绝覆盖。CSV 先发布、报告后生成的顺序保持不变，报告只链接已登记且复核有效的 CSV。

### 1.2 仓储短发布

新增 `RunRepositoryPort.publish_artifact()`，由 `RunRepository` 在运行协调锁内执行：

1. 重读最新 manifest，复核来源文件引用仍与生成前实际读取的 `FileReference` 完全一致，并在发布锁内按登记摘要重新校验来源正文；
2. 确认来源阶段仍为 `completed` 且结果路径一致；
3. 比较当前产物与生成前的 `ArtifactRecord` 操作身份；
4. 确认暂存文件的大小、mtime 和文件身份未变化；
5. 在内存中构造目标 manifest 并完成状态转换及全部不变量校验，全部通过后才原子替换正式路径并提交 `completed` 产物记录。非法转换或校验失败不得留下正式路径副作用。

同键产物已经以相同摘要完成时，复核正式文件后幂等返回；不同摘要、来源变化、状态变化或迟到任务均拒绝覆盖。已完成产物的显式修复走同一发布协议，只有重建摘要与旧登记完全一致时才允许替换。

文件先发布、manifest 后提交。manifest 替换失败时保留已发布文件，抛出 `RunRepositoryLockError(commit_state="unknown")`，消息包含正式路径和按摘要核查要求；下次生成/修复必须重新核验，不能把该次调用报告为完整成功。

## 2. C-8 回收归档锁

- 删除 `application.archival_service` 的 `_RUN_LOCKS`、`_LOCKS_GUARD` 和 `_run_lock()`。
- `archive()` 与 `repair_artifacts()` 不再为整个生成过程持有进程内运行锁。
- 正确性由仓储运行锁和短发布提交保证；本阶段不增加活跃任务去重表，因此没有随历史 run 增长的锁资源。
- 不同产物仍按 CSV、报告顺序生成；阻塞生成器时，其它运行的阶段和文件登记可正常提交。

## 3. C-9 补登记正式结果

### 3.1 结构化恢复身份

`StageResultNotRecorded` 保留原有 `ConfigurationError` / `RuntimeError` / `ValueError` 兼容性，并增加：

- `run_id`、`result_path`、`extra_files`；
- `operation`（`complete_stage` 或 `complete_run`）；
- `cause` 与 `commit_state`；
- 消息中的 `measurement_id`、SHA-256 和大小。

三个测量用例产生异常时均填入上述事实。权威阶段结果仍不删除、不重写、不重测。

### 3.2 只重放记账

新增 `RunStageRecorder.retry_stage_result(error)`：

- 重新加载并核对权威结果的身份、摘要和大小；
- 已登记且内容一致的引用/拆分文件不重写；
- 只写入尚未登记的文件，再提交阶段完成；
- 阶段已完成时只复核原登记并返回，重复调用幂等；
- 同阶段不同结果、不同运行、权威结果被替换、取消或其它失败终态均拒绝。
- 补登记失败补偿使用 `discard_file(only_unregistered=True)`，在运行锁内重新检查登记；另一恢复调用已复用或登记的文件必须保留，只清理仍未登记的本次写入，避免并发恢复互相删除有效结果。

由于现有测量失败处理会把记账失败标记为阶段/运行 `failed`，新增受限的 `RunRepository.recover_stage_result()`：只有阶段错误文本与原始 `StageResultNotRecorded` 完全一致、且运行同样因该次记账失败进入 `failed` 时，才允许恢复阶段并让运行回到 `running`。普通测量失败不能借此覆盖终态。

若异常操作为 `complete_run`，阶段和引用已经完成，`retry_stage_result()` 不改文件；调用方随后只调用现有幂等 `complete_run()` 补运行终态。

### 3.3 使用方式

```python
try:
    # 测量用例保存正式结果并登记
    ...
except StageResultNotRecorded as error:
    saved_error = error

# 恢复入口：不调用测量服务，不重新保存权威正文
recorder.retry_stage_result(saved_error)
if saved_error.operation == "complete_run":
    recorder.complete_run()
```

C-9 当前提供应用层恢复入口，尚未增加页面按钮或面向该异常的持久化恢复日志；进程重启后仍可借助阶段结果浏览发现权威文件，但自动重建异常对象不属于 D-7～D-11 的终态待记账恢复范围。R-2 的 `--pending-terminal` / `--retry-terminal` 只重放已持久化的失败/取消终态，R-3 的 `--repair-artifacts` 只修复归档产物，二者都不能替代 C-9 异常对象补登记。

## 4. 验证证据

新增 `tests/test_pg01_phase_c.py`，覆盖：

- 阻塞归档生成时其它运行仍可提交；
- 来源引用在生成期间变化时拒绝发布；
- 来源正文被替换但 manifest 未变时拒绝发布；
- 非法产物状态转换不会替换正式文件；
- 迟到任务不能替换已完成产物；
- 发布后 manifest 替换失败返回 `unknown` 且保留正式文件；
- 报告修复复用内容寻址图表且不修改已发布 sidecar；旧固定图表名报告可确定性修复；
- 归档模块无历史私有锁表；
- 正式结果补登记两次不改变权威正文和已登记指针；
- 并发恢复的一方失败时，保留另一方已复用并登记的文件；未登记的本次写入仍被清理；
- 仅运行终态失败只补终态；
- 不同结果与无关失败终态拒绝覆盖。

定向回归：

```powershell
$line = Get-Content .env -Encoding UTF8 | Where-Object { $_ -match '^AUTO_TEST_PYTHON=' } | Select-Object -First 1
$python = ([string]($line -replace '^AUTO_TEST_PYTHON=', '')).Trim().Trim('"').Trim("'")
if (-not (Test-Path -LiteralPath $python)) { throw "Configured Python interpreter not found: $python" }
& $python -m unittest tests.test_pg01_phase_c tests.test_result_archival_service tests.test_archival_retry_idempotency tests.test_csv_artifact_generator tests.test_report_artifact_generator tests.test_cable_loss_run_stage tests.test_driver_mapping_run_stage tests.test_amplifier_run_stage tests.test_run_repository tests.test_run_manifest_mutation -q
```

结果：复审修复后定向回归 298 项通过，2 项符号链接测试按环境跳过。

完整门禁与发布检查（2026-12-06 阶段 C 收尾历史快照，不代表当前测试总数）：

- `tools/run_tests.py`：编译检查、依赖锁检查、主离线层 2682 项通过（10 项按环境跳过），门禁 105 项、UI 1377 项及全部隔离接线模块通过。
- `tools/export_dependency_lock.py --check`：通过，锁文件与当前环境及直接依赖一致。
- `launcher.py --check`：通过，Python 3.11.18 / `Auto_test`，依赖锁一致。
- `launcher.py --validate-config`：通过；仅提示现有设备绑定来自模拟扫描，不影响离线验证。

当前全局验证结果见[主计划](PG-01运行数据一致性与持久化事务分阶段重构计划.md)第 0 节；阶段数字保留为历史证据，不随后续阶段改写。

## 5. 残余风险与下一步

- **入口状态（2026-12-07 R-5 同步）：** C-9 的 `retry_stage_result()` 与应用层补登记入口已完成，仍依赖调用方保留异常对象；没有面向该异常的持久化恢复日志或 CLI 入口。R-2 接入的是失败/取消终态的 `--pending-terminal` / `--retry-terminal`，R-3 接入的是 `--repair-artifacts`，二者都不能替代该异常对象的补登记。权威正文仍可通过阶段结果浏览和摘要核对人工处置；本阶段不再重复排期。
- 报告图表使用独占名字，但仍是未登记 sidecar；其保留/清理策略尚未独立定义。
- 正式结果正文、引用文档与 manifest 不是跨文件原子事务；C-9 依赖调用方保留异常对象或人工核对阶段目录。
- 多文件阶段发布、失败/取消待记账日志已分别由 D-6、D-7～D-11 完成；通用覆盖语义与 C-9 异常对象恢复仍是独立边界。
- 断电耐久性边界已由 E-2 定义；本次普通替换失败测试不作为断电证据，目录项耐久性仍不承诺。
