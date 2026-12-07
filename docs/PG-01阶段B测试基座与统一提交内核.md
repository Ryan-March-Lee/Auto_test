# PG-01 阶段 B：测试基座和统一提交内核

- 日期：2026-12-06
- 依据：[PG-01 分阶段重构计划](PG-01运行数据一致性与持久化事务分阶段重构计划.md)、[阶段 A 并发与恢复契约](PG-01阶段A并发与恢复契约.md)
- 范围：B-1 可重复并发测试、B-2 运行级协调器、B-3 `mutate_manifest` 端口，以及审查收尾所需的 C-1～C-6 调用方迁移和 D-2/D-5 删除、单文件撤销边界。
- 边界：未引入 revision、多文件发布事务或断电耐久性承诺；正式结果正文与 manifest 仍是两个可恢复边界。

## 1. B-1 可重复交错测试

新增 `tests/test_run_concurrency.py`，全部使用 `threading.Barrier` / `threading.Event` 固定交错，不依赖 `sleep` 或时间戳排序：

1. **旧 manifest 丢更新**：两个仓储实例读取同一基线后同时写回，恰好一个提交成功、另一个抛出 `RunManifestConflictError`；最终文档只包含胜者记录，错误包含 run、operation 和最终 manifest 摘要。
2. **阶段启动与文件登记**：mutation 交错后双方成功，阶段状态、文件引用和 SHA-256 均保留。
3. **阶段完成与归档提交**：mutation 交错后阶段完成与产物登记均保留，并对归档产物复核摘要。
4. **删除与阶段启动**：同锁复核实际基线；启动先提交则删除冲突，删除先认领则迟到启动失败，不再删除已启动运行。

新增 `tests/test_run_manifest_mutation.py` 覆盖 mutation 合并、旧基线冲突、无基线拒写、状态转换、v1/v2 兼容、递归写保护、原子替换失败和锁超时诊断。

## 2. B-2 运行级协调器

实现：`infrastructure/persistence/run_coordinator.py`。

### 2.1 身份与锁文件

- 身份编码固定为 UTF-8 JSON 数组 `["pg01-run-v1", normcase(resolve(expanduser(runs_root))), normcase(run_id)]`（Windows），使用 SHA-256；`run_id` 大小写别名归并到同一锁域。
- 控制目录为 `<normalized_root.parent>/.run-control/v1/<sha256(normalized_root)>/`。
- 每个规范化运行根使用一个共享 `runs.lock`；身份摘要在固定 1 MiB 锁文件中选择一字节区域。槽位碰撞只降低并行度，不降低互斥安全性。
- 锁文件不随单个运行删除；运行根迁移后身份变化，不复制旧锁域。
- 正式与仿真根下的同名运行使用不同身份。

### 2.2 并发与超时

- 进程内：所有仓储/协调器实例共享有界生命周期的线程锁表；等待者计入引用计数，只有无持有者且无等待者时回收。
- 跨进程：Windows `msvcrt.locking` 一字节区域锁，非阻塞尝试加有界轮询；线程锁和 OS 锁共享一个单调时钟预算。
- 默认超时 5 秒；超时抛出 `RunRepositoryBusyError`，同时保留 `TimeoutError` / `OSError` 捕获兼容。
- 慢结果生成、报告渲染和文件序列化不进入通用锁；manifest 提交与删除认领只覆盖短临界区。

### 2.3 平台边界与失败语义

- 只承诺 Windows 单机本地 NTFS；UNC、映射网络驱动器和其它文件系统显式拒绝，不静默退化为无锁。
- 非 Windows 平台保持模块可导入，在取得锁时显式报不支持。
- 正常释放、异常释放和进程退出/崩溃释放均有测试；共享锁文件在释放后仍存在。
- 释放失败且提交已成功时抛出 `RunRepositoryLockError(commit_state="committed")`；若回调体同时失败，则保留主异常并通过 `add_note()` 附加释放失败，不覆盖原始错误。

## 3. B-3 `mutate_manifest`

端口与实现：

- `application/ports/run_repository.py` 新增 `ManifestMutation`、`mutate_manifest()` 和仓储错误族。
- `RunRepository.mutate_manifest()` 在协调区内依次执行：重读最新 manifest → 校验 `expected_status` → 执行纯内存回调 → 校验类型、运行身份、配置快照、schema 和状态转换 → 原子替换 → 返回提交值。
- 回调不得改变 `run_id`、`created_at`、`schema_version`、配置快照或阶段集合；运行/阶段/产物状态必须符合领域转换表，已登记产物不得删除，同状态产物记录和已完成阶段结果不得原地改写。
- 线程级 mutation 深度保护拒绝回调内递归调用任意仓储写入口，包括跨仓储实例和跨运行写入，且在文件删除等副作用前拦截。
- 旧 `update_manifest()` 保留入口兼容：任何内容变化都必须显式传 `baseline=`；省略时只允许与磁盘最新值完全相同的幂等写。不再使用线程缓存猜测快照来源。基线过期返回 `RunManifestConflictError`；无基线且目标不同于磁盘时返回 `RunManifestBaselineError`。
- 新旧入口共用 `_validate_mutation_invariants()`：校验运行身份、配置、schema、阶段集合、运行/阶段/产物转换、completed 运行阶段完整性、终态阶段记录和产物不可变性。
- `register_file()` 已改为 mutation；阶段启动、完成、失败、取消、跳过、运行完成以及归档产物提交均基于最新 manifest 执行纯内存变更。

## 4. 验证证据

定向回归：

```powershell
$line = Get-Content .env -Encoding UTF8 | Where-Object { $_ -match '^AUTO_TEST_PYTHON=' } | Select-Object -First 1
$python = ([string]($line -replace '^AUTO_TEST_PYTHON=', '')).Trim().Trim('"').Trim("'")
if (-not (Test-Path -LiteralPath $python)) { throw "Configured Python interpreter not found: $python" }
& $python -m unittest tests.test_run_coordinator tests.test_run_concurrency tests.test_run_manifest_mutation tests.test_run_repository -v
```

结果：79 项通过，2 项符号链接测试因当前 Windows 权限跳过。

实际运行盘复测：将 `TEMP` / `TMP` 指向仓库所在 D: NTFS 上的临时目录，运行 `tests.test_run_coordinator`，12 项全部通过，覆盖同进程、跨进程竞争、正常释放、崩溃释放和锁文件稳定性。

实验脚本索引：`docs/experiments/pg_01_a3_concurrency_probe.py` 自 R-5 起只复跑 Windows 锁原语（竞争、超时、正常/崩溃释放），不再调用 manifest；锁原语以外的历史丢更新记录见[阶段 A 第 3.3 节](PG-01阶段A并发与恢复契约.md#33-实验记录2026-12-06)，当前回归证据以上述 B-1 测试为准。

完整门禁（2026-12-06 阶段 B 收尾历史快照，不代表当前测试总数）：

- `tools/run_tests.py`：主离线层 2666 项通过（10 项按环境跳过）。
- `tools/run_tests.py --layer integration`：门禁 140 项、UI 1377 项及全部接线模块通过。
- `launcher.py --check`：通过，依赖锁一致。
- `launcher.py --validate-config`：通过；仅提示现有设备绑定来自模拟扫描，不影响离线验证。

当前全局验证结果见[主计划](PG-01运行数据一致性与持久化事务分阶段重构计划.md)第 0 节；阶段数字保留为历史证据，不随后续阶段改写。

## 5. 删除与单文件撤销收尾

- `discard_run()` 在同一运行锁内复核 `expected_manifest`，先把删除认领写入运行根外控制目录，再把目录改名到同卷隔离目录；清理失败保留认领和隔离项。
- `FileRunDeletion` 在 manifest 缺失/损坏时拒删，并把实际读取基线传给仓储；`discard_unstarted_run()` 同样传递基线。
- 创建、manifest 提交、文件写入均检查删除认领；认领未恢复前不能复用同名 `run_id`，避免按旧身份误删新运行。
- `discard_file()` 先写撤销意图，再隔离文件、提交 manifest 删除引用；提交失败恢复原文件，普通失败不留下失效引用。
- `recover_interrupted_deletions()` 显式续清遗留认领：运行删除只清隔离目录；文件撤销按最新 manifest 决定恢复文件或清理隔离项，不按旧 `run_id` 删除新运行。

## 6. 残余风险与后续边界（2026-12-07 R-5 同步）

- 正式结果正文、文件登记与 manifest 仍是不同提交边界；多文件阶段发布已在 D-6 完成，断电耐久性边界仍由 E-2 定义。
- 归档私有进程内锁与锁资源回收已由 C-7/C-8 收敛；当前验证入口见[阶段 C](PG-01阶段C运行写入者迁移.md)。
- 失败/取消待记账内核已由 D-7～D-11 完成，进程重启后的列出与重放入口已由 R-2 接入；C-9 异常对象补登记仍不属于该终态重放职责。
- 绕过仓储的旧版本、脚本和手工编辑不受协调保护；上线仍需限制混跑。
