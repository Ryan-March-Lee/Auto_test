# PG-01 阶段 E：设备注册表和断电能力

- 日期：2026-12-06
- 依据：[PG-01 分阶段重构计划](PG-01运行数据一致性与持久化事务分阶段重构计划.md)
- 范围：E-1 设备注册表条件更新、E-2 原子替换耐久性能力验证。
- 边界：不修改扫描、发现和仪器连接；不修改 `atomic_json` 的生产实现；不把进程崩溃或替换失败当作断电证据。

## 1. E-1 设备注册表条件更新

### 1.1 协议与提交顺序

新增 `infrastructure/persistence/instrument_registry_lock.py`，与运行协调器完全独立：

- 锁身份为 `normcase(resolve(设备表路径))`；相对路径、大小写等别名归并到同一设备表。
- 同进程使用有引用计数的线程锁，活跃/等待锁释放后回收，不随历史设备表数量增长。
- 同主机进程间使用同目录 `.<文件名>.save.lock` 的 Windows 一字节区域锁；锁文件是稳定协调资源，保存后保留，不能由调用方删除。首次保存前创建缺失父目录，打开/包装文件描述符失败时均释放已取得的资源。
- 默认等待 5 秒；线程锁或区域锁超时抛 `InstrumentRegistryLockError`，绝不静默无锁继续。
- 只承诺 Windows 单机本地固定磁盘；非 Windows、UNC、网络/可移动驱动显式拒绝。跨主机、网络文件系统不在保证范围。

`InstrumentRegistry.save()` 的顺序固定为：

1. 在实例文档副本上执行当前 schema 规范化/标签迁移和校验；
2. 取得设备表专用锁；
3. 重读并校验磁盘最新文档；
4. 相对加载/上次成功保存的**规范化基线**，按 `device_key` 合并发生变化的设备；`role` 空值和补标签等格式迁移不算业务修改；
5. 检查全表标签唯一性并再次校验完整目标文档；
6. `write_json_atomic` 原子替换；
7. 成功后才更新实例文档与基线。

`schema_version` 仍只表示文档格式，不充当并发 revision；条件性来自“同一把锁内的重读、基线比较与替换”。迁移、校验和写入失败均不提交实例状态。

### 1.2 合并与冲突规则

| 本地相对基线的设备变化 | 磁盘相对基线 | 结果 |
| --- | --- | --- |
| 修改设备 A | 设备 A 未变，其它设备可变 | 提交 A 的修改，保留磁盘其它设备最新值 |
| 未修改设备 A | 设备 A 被其它实例修改 | 保留磁盘最新 A，不用旧副本恢复 |
| 修改设备 A | 设备 A 已被改为相同目标 | 幂等收敛 |
| 修改设备 A | 设备 A 被其它实例改为不同值 | `InstrumentRegistryConflictError`，磁盘与实例均不变 |
| 新建设备 A | 磁盘没有 A | 合并新设备 |
| 新建设备 A | 磁盘已有相同 A | 幂等收敛 |
| 新建设备 A | 磁盘已有不同 A | 明确冲突 |
| 基线文件存在 | 保存前文件被删除 | 明确冲突，不静默重建 |

磁盘新增且本实例未见的设备防御性保留；相同 `device_key` 只输出一次，因此两个实例新建设备相同时幂等收敛。冲突异常携带设备表路径、`device_key`、基线与当前条目，调用方应 `reload()` 后重新合并，而不是强制重试旧快照。

标签是额外的全表唯一约束：不同设备合并后若标签相同，抛 `InstrumentRegistryLabelConflictError`，携带双方 `device_key` 与标签，不自动改名、不部分提交。已保存标签同时承担 `supply_id`，因此不能由保存器静默重新编号。

当前 API 没有设备删除入口；同实例并发调用 `save()`、手工编辑、旧版本和绕过 `save()` 的脚本不在协议保证内。锁文件只负责短保存提交，不覆盖扫描或网络 I/O。

### 1.3 兼容性

- 磁盘格式仍为 schema v4；继续拒绝旧 schema 和已退役身份字段，没有引入新的磁盘字段。
- 当前 schema 中的空/缺省角色仍按原规则规范化为 `null`；已有合法标签、人工扩展字段和地址历史保留。
- 只读 `load()` 不写锁文件、不改磁盘；扫描工厂读取仍与保存无关。
- 注册表保存不借用 `.run-control` 运行锁，不影响运行级协调身份。

### 1.4 审查修复

- 相同 `device_key` 在合并结果中去重，新设备并发保存改为幂等收敛，不再触发重复记录错误。
- 基线在保存提交区内规范化后参与比较；`role` 空值和补标签不再被误判为业务冲突，只读 `load()` 不会提前执行标签迁移。
- 锁获取前创建缺失父目录；`os.fdopen()` 失败时关闭原始描述符并释放线程锁。
- 新增 `InstrumentRegistryLabelConflictError`，跨设备标签冲突携带双方设备键，失败不提交。
- E-2 目录 flush 探针改用 `GENERIC_READ | GENERIC_WRITE`，纠正 `desired_access=0` 造成的 WinError 5 假阴性。

## 2. E-2 Windows 原子替换与断电能力

### 2.1 需求与保证等级决定

在收到明确的现场断电恢复需求前，维持现有文件存储和 `atomic_json` 实现，不扩大运行事务改造。保证等级决定如下：

| 故障/观察 | 当前实现与证据 | 可承诺等级 |
| --- | --- | --- |
| 序列化、写入、文件 fsync、替换抛错 | 临时文件清理；旧目标内容保留，原异常传播 | 普通进程异常下的旧/新完整文件可见性；不是断电证明 |
| 写临时文件后、替换前进程崩溃 | 残留临时文件可能存在；目标仍是旧文件 | 目标内容不被半截替换；不承诺自动清理 |
| 替换完成后进程崩溃 | 探针子进程 `os._exit(7)`，重读得到完整新 JSON | 本机文件系统缓存下的进程崩溃可见性 |
| 系统崩溃/断电后的新文件内容 | 文件句柄已 `flush` + `os.fsync`，但未做真实断电实验 | 设计意图为内容耐久；本轮不作现场保证 |
| 系统崩溃/断电后的目录项（新建/重命名/替换） | 不 fsync 父目录；当前 Windows 目录 flush 调用可用，但生产代码未执行，也未做真实断电实验 | **不承诺目录项耐久性** |
| 并发写同一路径 | `atomic_json` 不提供互斥 | 由调用方协议负责；与耐久性分开验收 |

因此，`atomic_json` 的承诺仍是“临时文件 flush/fsync 后原子替换，不提供并发互斥，也不承诺断电后的目录项持久性”。运行 manifest 的恢复还依赖操作记录、重新核验和必要的人工处置，不能把文件内容已 fsync 推断成整套运行状态在断电后必然可恢复。

### 2.2 实际能力探针

探针：`docs/experiments/pg_01_e2_durability_probe.py`。使用 `.env` 指定的 Python 3.11.18 / Auto_test，在临时目录运行，不接触现场设备表或运行数据。R-5 已再次运行通过；临时目录随执行环境变化，以下保留 2026-12-06 阶段 E 收尾样本，不把单次目录 flush 成功外推为断电保证。

```text
platform: win32
python: 3.11.18 | packaged by Anaconda, Inc. | (main, Oct 26 2026, 18:13:29) [MSC v.1942 64 bit (AMD64)]
volume_root: C:\
fsync_then_replace_visible: {"value": 1}
replace_failure_old_file_preserved: true
process_crash_exit_code: 7
process_crash_visible_document: {"value": 3}
python_os_open_directory: PermissionError: [Errno 13] Permission denied
win_directory_access: GENERIC_READ | GENERIC_WRITE
win_createfile_directory: opened
win_flushfilebuffers_directory: succeeded
power_loss_test: not run: requires dedicated hardware and authorization
```

解释：

- 临时目录位于 `C:\` 卷；本探针没有验证所有现场盘、OneDrive 同步行为、杀毒/备份软件或存储设备写缓存，不能外推为任意文件系统的保证。
- `os.open(directory, os.O_RDONLY)` 返回 `PermissionError`，所以当前 Python 标准目录 fsync 路径不可用。
- `CreateFileW` 带 `FILE_FLAG_BACKUP_SEMANTICS` 和 `GENERIC_READ | GENERIC_WRITE` 可以打开目录，且 `FlushFileBuffers` 成功。审查发现旧探针使用 `desired_access=0`，得到 WinError 5 的假阴性，已修正并重新运行。
- 目录 flush 调用成功只证明当前环境具备该能力；`atomic_json` 仍未调用父目录 flush，不能把探针成功当作生产断电保证。若未来要求新建、替换目录项在断电后耐久，应先确认部署文件系统/存储链路，再单独立项实现并验证平台专用目录 flush；必要时使用厂商/操作系统支持的耐久性机制。
- 真正断电需要专门环境、可重复的断电/恢复流程和操作授权，本轮未执行。普通替换失败和进程崩溃测试均明确不作为其替代证据。

### 2.3 自动化测试边界

- `tests/test_atomic_json_durability_contract.py` 固定文件 flush/fsync 先于替换、仅 fsync 文件而不 fsync 父目录，以及替换后子进程崩溃的完整 JSON 可见性。
- `tests/test_atomic_replace_retry.py` 继续覆盖 Windows 瞬时占用重试和最终替换失败时旧文件保留。
- 测试不包含“断电后仍存在/仍完整”的断言；文档明确该保证未成立。

## 3. 验证证据

审查修复后的 E-1/E-2 定向回归（阶段 E、原子耐久性契约、保存事务和既有注册表测试）：71 项通过，覆盖同设备线程/跨进程新建、迁移并发、标签冲突、父目录创建和文件描述符失败释放。

完整门禁与发布检查已通过（2026-12-06 阶段 E 收尾历史快照，不代表当前测试总数）：

- `tools/run_tests.py`：根目录 2744 项通过（10 项环境跳过）；单元/仿真门禁通过；UI 1377 项通过；全部隔离接线模块通过。
- `launcher.py --check`：通过，Python 3.11.18 / Auto_test 与依赖锁一致。
- `launcher.py --validate-config`：通过；仅有现有设备绑定来自模拟扫描的警告。

当前全局验证结果见[主计划](PG-01运行数据一致性与持久化事务分阶段重构计划.md)第 0 节；阶段数字保留为历史证据，不随后续阶段改写。

## 4. 残余风险

- E-1 只保护遵守新协议的保存者；混跑旧版本、同实例多线程保存、手工编辑仍不受协调保护。
- Windows 区域锁在进程退出/崩溃后由操作系统释放，已通过子进程探针验证；真实系统崩溃后锁恢复未单独做断电实验。
- 锁文件按设备表目录保留，不会因保存次数增长；如果设备表迁往新目录，应对新路径重新建立协调，不应复制仍在使用的锁文件。
- E-2 的目录项耐久性缺口仍然存在；本轮没有缩小或隐瞒该缺口，也没有扩大 `atomic_json` 的生产改动。
