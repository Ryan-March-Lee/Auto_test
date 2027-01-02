# C2 · 驱动映射安全/故障边界、强杀窄窗口与唯一发布

## 判定
- 判定：通过（修复后候选正式验收和独立审查通过）。
- 交付：在旧 C2 候选上完成两个独立审查阻断项的局部返工：① 驱动映射保护重扫起点改为与 `DriverPowerMappingService._plan_resume` 共用唯一计划函数，安全门只在能证明 `ResumeStartPosition` 的触发频点与首测 `scan_round` 同服务实际计划首个 `(frequency, round)` 完全一致时才放行，触发点位于非首个未闭合频点、全部频点闭合（即使已有已清除 protection）或服务不会进入测点计划（如存档非 `MEASURING`）时一律 `ResumeSafetyGateError` fail-closed；② 安全门在创建端口前把顶层 `target_store.read_summary/load_task`、冻结正文读取与租约内重检的 `ResumeStoreError` 及合理契约/输入异常（`ResumeContractError`/`ValueError`/`TypeError`/`KeyError`/`IndexError`/`AttributeError`/`OverflowError`）统一包装为 `ResumeSafetyGateError`（`resume_store_unreadable`/`resume_start_state_invalid`），并保留 `ResumeOwnershipError` 原样抛出。未放宽任何保护门、安全矩阵或既有破坏性写事务边界；未修改 `application/resume/formal_publish.py`、`application/resume/formal_publish_intent.py`、`infrastructure/persistence/sqlite_resume_store.py`（旧候选既有唯一发布/WAL 契约不变）。未修改计划、ledger、阶段 A 契约或真实硬件门禁；未暂存、未提交；未读取、复制、修改未跟踪 `simulation_resume/`。
- 独立审查：通过，无阻断。独立审查者复核两项返工阻断已在生产逻辑层解除、当前候选与正式验收证据匹配、强杀/WAL 专项证据哈希；独立定向复跑全部通过。审查证据与未验证边界见“最终独立审查”。
- 缺口：本步已通过。真实断电/fsync 原子性及物理丢 WAL 语义无法在安全离线环境证明；本步仅证明独立进程被父进程强杀后未 checkpoint WAL 可重放与已提交事实持久化。保护记录缺失/未知状态 fail-closed、保护写失败与触发落库前中断故障注入仍按计划归 D2；真实设备主动续测保持默认关闭且未获独立授权，未连接真实硬件；页面两条实际路径与功放 D3 起点/页面一致性未在本步验证（归 D3/E2/E3）。无失败未解释项。
- 责任编号：B1-01（C2 补证）
- 出口：未触发

## 证据
### 返工后候选（当前工作树，未暂存/未提交）
- 基线：`a19e3ebade2321afba95447f6330611d0cc23ca3`；本轮返工前工作树为旧 C2 候选修改加未跟踪本记录与 `simulation_resume/` 业务运行材料，`simulation_resume/` 未触碰。
- 受审代码版本：工作树修改 `application/measurements/driver_mapping_service.py`、`application/resume/safety_gate.py`、`domain/resume/models.py`、`tests/test_resume_safety_gate.py`、`tests/test_resume_driver_mapping.py`、`tests/test_resume_formal_publish.py`、`tests/integration/test_resume_flow.py` 及本记录；无暂存/提交。正式验收和独立审查后，仅为同步阶段状态更新 `docs/断点续测.md` 与本台账：勾选 C2 并记 B1-01 的 C1/C2 实施交付，C-exit 保持未勾选。`simulation_resume/` 未读取、未复制、未修改。`git diff --check` 无空白错误（仅 Git 提示行尾将规范化为 CRLF）。
- 提示词版本：`c01d81376a99da923fc044e8330c2ca147632ae0`；执行模型 `ds-backup/deepseek-v4.1-flash`（用户指定；本会话子代理权限已切换到 `nbu-ds/deepseek-v4.1-flash`，未影响实现与证据）。
- 关键改动：
  - `domain/resume/models.py` 新增唯一共享函数 `plan_driver_mapping_resume_rounds`：按冻结频点顺序取未闭合频点，新轮次晚于库内全部轮次/点事实、`progress.scan_round > 1` 的进度轮与 protection 触发轮次/触发点轮次，全部闭合返回空计划；已在 `__all__` 登记。
  - `application/measurements/driver_mapping_service.py` 的 `_plan_resume` 改为调用该共享函数生成 `frequency_rounds`，不再自行复制轮次公式。
  - `application/resume/safety_gate.py` 的驱动映射起点推导同样调用该共享函数，并在 protection 分支比较服务实际首个 `(frequency, round)` 与触发频点新轮：不等即 `protection_rescan_wrong_start`；全部闭合先以 `resume_measurement_complete` 拒绝；非 `MEASURING` 存档以 `resume_start_state_invalid` 拒绝；放行后的 `ResumeStartPosition` 仍受既有 protection 后置校验与新增的驱动映射首目标坐标校验约束。
  - 顶层 `read_summary/load_task`、配置/校准冻结正文读取、`_compute_service_aligned_start` 与 `resume_in_active_lease` 的存储/契约异常在创建端口或开测前统一包装为 `ResumeSafetyGateError`；显式 `ResumeOwnershipError` 原样抛出；未使用宽泛 `except Exception`，异常集合显式列出。
  - 新增回归：`tests/test_resume_safety_gate.py` 覆盖网格 `(1,2)` 保护触发点非首个未闭合频点的 fail-closed、服务首点/轮次完全匹配的正向放行、全部频点闭合 + 已清除 protection 拒绝经测量路径、非 `MEASURING` 存档零端口拒绝、顶层 `read_summary/load_task` 契约/输入异常与 `ResumeOwnershipError` 边界、以及真实 SQLite 损坏 frequency/kind/轮次/protection 字段的零端口/零尝试/原档字节不变；`tests/test_resume_driver_mapping.py` 直接比较 `ResumeSafetyGate._compute_service_aligned_start` 与 `DriverPowerMappingService._plan_resume` 在网格 `(1,2)` 的保护错位 fail-closed、不同触发轮次下匹配、全部闭合服务 `finalize_existing` 与安全门 `resume_measurement_complete`。
- 判据与反证：
  - 从 `.env` 读取并验证绝对解释器 `D:\Python_project\Auto_test\.venv\Scripts\python.exe`（Python 3.11.16）后执行定向开发反馈（均非正式验收）。最终返工候选的合并定向自检为 `& $python tools/run_tests.py --focus tests.test_resume_safety_gate --focus tests.test_resume_driver_mapping --focus tests.test_resume_formal_publish --focus tests.test_resume_store --focus tests.test_resume_contract --focus tests.integration.test_resume_safety_gate --focus tests.integration.test_resume_flow --evidence pg05/C2/dev-feedback/rework-final-focus`，Run ID `pa-auto-test-20270101T164407Z`，exit 0，七个模块均 exit 0（含编译检查、依赖锁检查；`tests.integration.test_resume_flow` 单独 `Ran 85 tests`、`OK`，其余模块均无失败），证据目录 `artifacts/pg05/C2/dev-feedback/rework-final-focus/20270101T164407Z-c5ec82a675ea/`。同一返工候选另保留分段复跑：`rework-focus-3`（Run ID `pa-auto-test-20270101T163953Z`）、`rework-focus-integration-safety-2`（Run ID `pa-auto-test-20270101T164011Z`）、`rework-focus-integration-flow-2`（Run ID `pa-auto-test-20270101T164026Z`），均 exit 0。上述证据仅代表返工后当前工作树快照。
  - 阻断 1 反证与判据：安全门与服务现共用 `plan_driver_mapping_resume_rounds`，测试直接比对两处首个 `(frequency, round)`；网格 `(1,2)` 且 protection 清除后触发点在未闭合频点 `2.0` 时，服务计划首个为 `1.0`，安全门以 `protection_rescan_wrong_start` 拒绝，端口工厂/连接/尝试/恢复写入均为零；仅 `2.0` 未闭合且触发轮次（4）与触发点轮次（2）不同时，服务与安全门均取 `2.0` 的新轮 `5`，起点 reason 为 `protection_rescan`、首目标为冻结首目标；全部频点闭合且存在已清除 protection 时，安全门以 `resume_measurement_complete` 拒绝经测量路径，服务 `_plan_resume` 只返回 `finalize_existing`。
  - 阻断 2 反证与判据：`read_summary`/`load_task` 直接抛 `ResumeContractError`/`ValueError`/`TypeError`/`KeyError` 或 `ResumeStoreError` 时均在端口创建前转为 `ResumeSafetyGateError`（`resume_store_unreadable`；起点推导路径为 `resume_start_state_invalid`），`ResumeOwnershipError` 保持原类型与原实例；真实 SQLite 中非法 frequency、kind、scan_round、protection `triggered_round` 字段在 `PRAGMA ignore_check_constraints` 注入后同样零端口、零尝试/采点，主库与 WAL 字节快照不变。
  - 返工后验收前 `git status --short` 显示本步列出的业务/测试修改、本记录及未跟踪 `simulation_resume/`；无暂存或提交，未清理。

### 返工后候选正式验收（当前工作树快照）
- 使用 `.env` 指定解释器 `D:\Python_project\Auto_test\.venv\Scripts\python.exe`（Python 3.11.16）执行 `& $python tools/run_tests.py --evidence pg05/C2/execution-rework-final`，同时将 `AUTO_TEST_C2_EVIDENCE_DIR` 指向独立的 `artifacts/pg05/C2/evidence/rework-final-formal/`。
- Run ID `pa-auto-test-20270101T165115Z`，scope `offline/full/fast`，metadata status `passed`、overall exit 0；38 个步骤全部 exit 0，耗时 494.984 秒。完整原始输出、stderr、逐步 exit code 与耗时、命令/环境元数据位于 `artifacts/pg05/C2/execution-rework-final/20270101T165115Z-cc40b72a4a86/`。
- 最终运行的 C2 专项证据位于 `artifacts/pg05/C2/evidence/rework-final-formal/`，覆盖 raw 提交、目标命中、轮次闭合、待发布强杀窗口；包含主库/WAL/SHM 前后快照、子进程日志、端口顺序、恢复/发布观察及哈希清单。独立审查者需复核该目录内证据引用哈希与实际文件匹配。
- 此正式结果匹配返工后代码与测试候选；正式验证后无代码或测试改动。本次验收不是独立审查，审查结论见下节。

### 最终独立审查
- 审查者未参与实现或正式验证；审查期间候选未漂移。独立定向复跑命令为 `& $python tools/run_tests.py --review tests.test_resume_safety_gate --review tests.test_resume_driver_mapping --review tests.test_resume_formal_publish --review tests.integration.test_resume_safety_gate --review tests.integration.test_resume_flow --evidence pg05/C2/review/rework-final-c2rev-9f3a2b`，Run ID `pa-auto-test-20270101T170123Z`，overall exit 0、metadata `passed`，7 个步骤全部 exit 0；五个模块分别 37、30、23、15、85 项通过。完整证据目录：`artifacts/pg05/C2/review/rework-final-c2rev-9f3a2b/20270101T170123Z-f15d07d1474e/`。
- 独立审查结论：通过，无阻断。确认驱动映射服务与安全门共用 `plan_driver_mapping_resume_rounds`；保护首点/轮次错位和全部闭合但保护已清除的测量路径均 fail-closed；损坏存档的契约/输入异常在创建端口前包装为 `ResumeSafetyGateError`，`ResumeOwnershipError` 保持原类型。配置、校准、身份和租约逻辑未被放宽。强杀场景为独立子进程提交后由父进程 `process.kill()`，WAL 隔离重放及唯一发布断言有效。
- 审查者复核正式验收元数据与本记录一致，并逐项重算 `artifacts/pg05/C2/evidence/rework-final-formal/` 四份 `evidence.json` 引用的 47 个主库/WAL/SHM 快照和子进程日志文件哈希/大小，全部匹配。正式结果文件位于运行时临时工作区，未随专项目录附带；独立审查明确记录该限制，未据此声称可从专项目录单独复核该文件内容。
- 未验证边界：真实断电/fsync 原子性和物理丢 WAL 语义；真实硬件主动续测；D2 的保护记录缺失/写失败注入；D3/E2/E3 页面路径与功放相关一致性。以上未写作本步已通过内容。审查者对主功放既有保护触发起点分支未作验证，该路径仍归后续 D3/E3 范围。

### 旧候选正式验收证据（仅对应旧快照，不适用于返工后候选）
> 以下结果形成于本次两阻断返工之前，只证明旧候选快照；不得声称其适用于当前返工后候选，返工后候选需由主控重新安排正式全量验收。
- 旧候选正式验证：`& $python tools/run_tests.py --evidence pg05/C2/execution-final`，Run ID `pa-auto-test-20270101T153943Z`，exit 0，38 个步骤全部 exit 0，证据目录 `artifacts/pg05/C2/execution-final/20270101T153943Z-6b78884e7a35/`；旧候选独立复跑 `--evidence pg05/C2/replay-final`，Run ID `pa-auto-test-20270101T154753Z`，exit 0，证据目录 `artifacts/pg05/C2/replay-final/20270101T154753Z-4fa8342ec18f/`。
- 旧候选专项证据：`artifacts/pg05/C2/evidence/final-run-1/` 与 `final-run-2/`（强杀窄窗口、WAL 原始快照重放、待发布唯一发布证据），均只对应旧候选；不得用于返工后候选结论。
