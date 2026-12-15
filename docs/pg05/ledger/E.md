### E1 · 定义页面会话状态与行为对照

- 步骤类别：新契约（共享 API / 状态机）。
- 基线 commit：`1edd283d527115a7a652984e37205b0d4c0c0eb3`（HEAD；审查范围为该提交到工作树）；开始前 `git status --porcelain=v1 -uall` 为空。
- 项目契约与运行时：按根 `AGENTS.md` 与 `.env` 的 `AUTO_TEST_PYTHON=D:\Anaconda\envs\Auto_test\python.exe`，实测 Python 3.11.18；依赖按 `requirements.lock.txt`，未安装或升级；Qt 用例离屏。
- 实际修改文件：
  - 新增 `presentation/qt/measurement_page_session.py`：`PagePhase`（7 值，`MeasurementStatus` 投影）、`PageSessionSnapshot`、`PageControlState`、`MeasurementPageSession`（10 个事件入口）、`control_state()`/`action_allowed()` 与 `SESSION_EVENT_INPUTS`/`SESSION_OBSERVABLE_OUTPUTS`/`SESSION_CONTROL_OUTPUTS`；纯 Python，不导入 Qt、页面宿主或页面注册表。
  - 新增 `presentation/qt/quick/measurement_session_adapter.py`：`QuickMeasurementSessionAdapter.controls()` 返回 `ControlAdapter.publish` 载荷，`allows()` 复用同一门禁；不创建 QObject/QML 对象。
  - 新增 `tests/ui/test_measurement_page_session.py`（38 项）与 `tests/ui/test_measurement_session_adapter.py`（17 项）：台账表、相位投影、确认/提交/停止/路径 2/关闭、控制面、动作门禁、类型边界、子进程导入探针、双端同事件序列对照与归档纯状态复用。
  - `tests/test_presentation_boundaries.py`：`QT_FREE_PRESENTATION_MODULES` 增加两个新模块（+2 行，机械注册表接入）。
  - 计划 E1 修改范围内的 `presentation/qt/quick/measurement_session.py`、`presentation/qt/cable_loss_page.py`、`presentation/qt/driver_mapping_page.py`、`presentation/qt/amplifier_page.py`：复核后无需改动（页面接入从 E2/E6/E7 开始，D-118）。
- 判据与结果：
  - 命令判定：`& $python -m unittest tests.ui.test_measurement_page_session tests.ui.test_measurement_session_adapter -v` → 退出码 0，`Ran 55 tests ... OK`，skipped=0（`unittest.log`）；`& $python tools/run_tests.py --layer ui` → 退出码 0，编译/依赖核对/仓库门禁通过，`Ran 1972 tests ... OK`（`ui.log`，68.955s）。
  - 比对判定：`DualEndParityTests` 用同一事件序列分别驱动两个独立会话（Widgets 直接投影 / Quick 适配器），逐步比较相位/按钮/状态/确认标志/事件接受结论，并比较启动提交数、停止次数、路径 2 提示数、结果快照；覆盖启动拒绝、确认失效、同步首点、停止→取消终态、门禁输入切换、结果清理、路径 2 与关闭。该对照只证**适配器透明性与双端投影同源**；`calibration_source` 两侧为空（E2 定型），归档对照为同一 `ArchivalProbe` 跑两遍（E11 真实双端），按 D-115 记录。
  - 清单核对：`SESSION_*` 表与 dataclass 字段严格相等；两个新模块子进程导入后 `sys.modules` 不含任何 `PySide6`、三个页面或 `quick.measurement_session/workspace/host`；状态对象无需页面实例；`control_state`/`action_allowed` 各只有一处实现，适配器只委托。
  - 命令原文、退出码与耗时见步骤证据 `test_results/pg05/E1/record.md`。
- 反证：
  - 乐观投影 STOPPING：变异后 `test_stop_request_does_not_optimistically_project_stopping` 失败（D-116，`review-inc-probe.log`）。
  - 停止请求改写 controller 状态：变异后 4 项失败；相位/状态互换：移除任一构造守卫即失败（`test_phase_and_status_are_not_interchangeable`）。
  - 确认失效：变异为“活动不清除待确认”后 2 项失败；结果快照来源：变异后 3 项失败；适配器复制门禁且结论不同：6 个 subTest 失败（等价复制仍不可区分，E11 盲区）。
  - 同步首点：controller 先活动时相位保持 `submitting`，提交接受后才计数（`test_synchronous_first_point_runs_inside_submission_phase`）。
- 未授权决定：`PagePhase` 值集合与优先级、`PAGE_ACTIONS`（含 `diagram` 恒允许）、`control_state` 的 `ready`/`stage_blocked`/`terminal_as_idle` 默认值与语义、`own_run` 派生规则属 E1 定型的新公开契约面；`observe` 的“活动即失效”为最小规则，完整令牌在 E3；每端门禁输入映射未对齐，登记 D-114。审查建议 `ControlAdapter.publish` 的 status 类型守卫在 E2/E4 可选强化（不新增 open）。
- 计划澄清/范围偏差：D-115（计划冲突，fixed）、D-117（范围偏差，闭）、D-118（计划澄清，闭）。
- 判定：非阻断（首轮审查非阻断，3 项建议；增量复审维持非阻断，D-115/D-116 关闭、D-114 保持 open，无代码返工）。
- 跨步债务：新增 open 1 条（D-114，责任 E6；E7、E11 受影响）；本步负责的 open 清零 0/0。既有 D-003、D-089 等按原责任步骤处理。
- 阻断解除条件：—
- 剩余差异：
  - 共享门禁 `start` 以 `phase is IDLE`（controller 全局活动）为前置；Widgets 驱动映射/功放页按本页 presenter，别页运行时仍可点开始并由 facade 报忙碌；`confirming` 对所有 kind 发布，Quick 现状只对线损发布（D-114）。
  - 校准来源、驱动模式（E2）、真实双端归档事实与页面级规则（E11）。
  - `ControlAdapter.publish` 对 `status` 无类型守卫（E2/E4 可选强化）。
- 证据位置：本行、`test_results/pg05/E1/record.md`、`unittest.log`、`unittest-fix.log`、`ui.log`、`contract-cases.txt`、`evidence.py`/`evidence.log`、`status.txt`、`diff.txt`、`review-package.md`；审查 `review-commands.txt`、`review-probe.log`、`review-ui.log`、`review-inc-unittest.log`、`review-inc-ui.log`、`review-inc-probe.log`。

### E2 · 统一校准选择及启动输入快照

- 步骤类别：新契约（共享 API / 状态机）——校准选择与启动输入快照在本步第一次定型并完成审查。
- 基线 commit：`ed13c308e44b010e4eceb8e17c98c58143e16e0b`（HEAD；审查范围为该提交到工作树）；开始前 `git status --porcelain=v1 -uall` 为空。
- 项目契约与运行时：按根 `AGENTS.md` 与 `.env` 的 `AUTO_TEST_PYTHON=D:\Anaconda\envs\Auto_test\python.exe`，实测 Python 3.11.18、PySide6 6.11.2；依赖按 `requirements.lock.txt`，未安装或升级；Qt 用例离屏（`QT_QPA_PLATFORM=offscreen`）。
- 实际修改文件：
  - 新增 `presentation/qt/calibration_selection.py`：`CalibrationSelection`（`cable_loss`/`driver_mapping` 两类不可变选择）、`LaunchInputSnapshot`（可直接映射 `StartMeasurementRequest` 字段）、稳定键/加载文案/输入文案常量；`record()` 是**启动选择摘要**的唯一构造点；`load_targets`/`load_tooltip`/`missing_inputs`/`prompt`/`input_checks`/`launch_inputs` 承载双端共享规则。纯 Python，不导入 Qt、页面或注册表。
  - `presentation/qt/driver_mapping_page.py`：`_cable_loss_selection` 合并为 `_calibration`；启动前置提示、启动请求、tooltip、控制台检查改读共享状态；删除 `_selected_cable_loss_path/digest` 与页面内 `StageResultDigest(...)`；`cable_loss_selection` 属性委托共享状态。
  - `presentation/qt/amplifier_page.py`：两类选择合并为 `_calibration`；删除 `_missing_input_message`、`_selected_*` 与页面内 digest 构造；驱动模式作为共享规则参数传入，无驱放保留映射选择但启动快照省略；加载目标/提示/检查/请求字段全部改读共享状态。
  - `presentation/qt/quick/measurement_session.py`：`CalibratedSession` 持有 `_calibration` 与 `QuickCalibrationSelectionAdapter`；`cable_loss_selection`/`driver_mapping_selection` 改为只读属性（无生产/测试写入方，测试替身除外）；`start_block_reason`/`_request`/`load_tooltip_text`/检查/`show_loaded_*`/`reset` 全部委托共享规则与适配器；删除页面内 digest 构造。
  - `presentation/qt/quick/measurement_session_adapter.py`：新增 `QuickCalibrationSelectionAdapter`，用 owner 与 `requires_driver_mapping` provider 把共享规则映射成 loadTip、启动提示、启动字段与检查；只读 provider，不缓存状态、不生成 digest。
  - 新增 `tests/ui/test_calibration_selection.py`：30 项（Qt-free 子进程、公开面、选择读写/不可变替换、`record()` 单点 digest、加载目标/提示/检查、无驱放省略与有驱放包含、`StartMeasurementRequest` 字段映射、Quick 适配器透明性与不缓存、非法输入）。
  - `tests/test_presentation_boundaries.py`：`QT_FREE_PRESENTATION_MODULES` 增加 `calibration_selection.py`（1 行机械注册）。
  - 声明范围内的 `presentation/qt/cable_loss_page.py` 经复核无需改动：该页无校准输入、启动请求无校准字段、`sha256|digest` 命中 0。
- 判据与结果：
  - 命令判定：`& $python -m unittest tests.ui.test_calibration_selection tests.ui.test_driver_mapping_page tests.ui.test_amplifier_page -v` → 退出码 0，`Ran 102 tests ... OK`（30 新增 + 72 既有，`unittest-after.txt`）；`& $python tools/run_tests.py --layer ui` → 退出码 0，编译/依赖锁/仓库门禁通过，`Ran 2002 tests ... OK`（`ui.log`，65.3s）。
  - 补充命令：E1 适配器/会话 55 项 `OK`（`adapter-session.log`）；受影响接线模块 `test_independent_configuration_wizard` 54 项、`test_main_window_flow` 93 项、`test_simulated_run_lifecycle` 9 项全部 `OK`（`integration-*.log`）。
  - 比对判定：改动前后两页 72 项 verbose 结果行逐行一致（`cases=72 identical`，`unittest-before.txt` / `unittest-after-pages.txt`），覆盖模式来回切换、选择取消、来源显示与 digest 传递；`selection-matrix.txt` 逐行给出两种驱动模式 × 三种选择状态的加载目标、提示、检查与启动字段；无驱放快照省略 mapping、有驱放包含。
  - 清单核对：`git grep -n -E "sha256\|digest" --` 四个受检文件共 12 行，均为 `show_loaded_*` 参数/注释/`record()` 透传；`StageResultDigest` 在四个文件中命中 0（`digest-before.txt`、`digest-after.txt`）。启动选择摘要唯一构造点为 `record()`。
  - 命令原文、退出码与耗时见步骤证据 `test_results/pg05/E2/record.md`。
- 反证：
  - `mutation.txt`：基线通过；无驱放仍包含 mapping、Quick 适配器缓存选择、提示丢 owner/缺失项名、`record()` 伪造 digest、加载目标总列 mapping 共 5 个错误实现均被对应用例判失败（L2）；`reproof.txt` 对单点实现与导入闭包 22 项断言 `failures=0`（L1）。
  - 选择身份：`test_replacing_one_input_keeps_the_other_selection_object` 保持另一类选择对象不变；集成回填用例确认失败载入不替换已选对象。
  - 双端同源：Widgets 页与 Quick 适配器均委托同一 `load_targets`/`prompt`/`input_checks`/`launch_inputs`；Quick 保留“主功放测量”owner 文案，Widgets 保留“主功放”，规则同一。
- 未授权决定：D-119（共享校准选择公开面名称与形状本步定型）；D-120（`QuickCalibrationSelectionAdapter` 与 Quick 只读选择属性）。均审查接受并 closed。
- 计划澄清/范围偏差：
  - D-121（范围偏差，closed）：`tests/test_presentation_boundaries.py` 的 Qt-free 注册表增加 1 行，属公共规则 §三.3 机械接入，门禁未放宽。
  - D-122（计划澄清，closed）：`cable_loss_page.py` 无校准输入保持不变（计划 §43）；`show_loaded_*` 保留 `sha256`/`size_bytes` 签名以不改 `stage_result_loading` 调用方，digest 构造点移入 `record()`；“唯一摘要构造点”仅指**受检四个页面/会话文件与启动选择摘要**——`stage_result_loading.py:183` 的 adoption 摘要为既有、另一用途、同一文件事实，不在 E2 启动输入面；提示 owner 由视图传入（Quick 保留既有“主功放测量”文案）。
  - D-123（文档，fixed）：审查发现 `diff.txt` 为 PowerShell 转码乱码且与 `git diff` 不一致、变异 `launch_includes_mapping_without_driver` 名实不符；已用 Python 直写 UTF-8 `diff.txt`（621 行，与 `git diff` 逐字节一致）、改为真正 include-mapping 变异并新增 `adapter_caches_the_selection`，`mutation.txt` 重跑 5/5 被区分。
- 判定：非阻断（首轮审查非阻断，阻断项 0；D-123 为证据/记录修正，已在落盘前完成，无代码返工；增量复核仅需核对证据修正）。
- 跨步债务：新增 open 0 条；本步负责的 open 清零 0/0。继承 D-114（责任 E6，E7/E11 受影响）按原记录处理。
- 阻断解除条件：—
- 剩余差异：
  - Quick 会话无独立单测：委托由适配器单测与 `test_independent_configuration_wizard` 覆盖（接受）。
  - `stage_result_loading._adopt_selected_result` 的 adoption 摘要与选择摘要未被单独断言相等（同一 `sha256/size_bytes` 文件事实，既有用途；E2 启动输入面不含它）。
  - 未跑全量 `--layer integration`：计划 E2 只要求 UI 命令；受影响的三个接线模块已单独跑通，E6/E7/E11 与阶段 E 出口按计划补强。
  - `calibration_selection.record()` 的公开面（键/文案/检查）已定型；E6/E7/E11 不得再复制摘要或提示规则。
- 证据位置：本行、`test_results/pg05/E2/record.md`、`review-package.md`、`status.txt`、`diff.txt`、`diffstat.txt`、`content-hashes.txt`、`unittest-before.txt`、`unittest-after.txt`、`unittest-after-pages.txt`、`ui.log`、`adapter-session.log`、`integration-wizard.log`、`integration-main-window.log`、`integration-simulated-lifecycle.log`、`digest-before.txt`、`digest-after.txt`、`selection-matrix.txt`、`mutation.txt`、`reproof.txt`、`reproof.py`、`selection_matrix.py`、`mutation_probe.py`、`run_utf8.py`；审查 `review-*.txt/log`。

### E3 · 统一启动确认的有效性检查

- 步骤类别：新契约（共享 API / 状态机）——确认令牌与失效规则在本步第一次定型并完成审查。
- 基线 commit：`7bb00f100306c60851786479af6cb9195979fa4e`（E2 提交，HEAD；审查范围为该提交到工作树）；开始前 `git status --porcelain=v1 -uall` 为空。
- 项目契约与运行时：按根 `AGENTS.md` 与 `.env` 的 `AUTO_TEST_PYTHON=D:\Anaconda\envs\Auto_test\python.exe`，实测 Python 3.11.18、PySide6 6.11.2；依赖按 `requirements.lock.txt`，未安装或升级；Qt 用例离屏。提示词系统 `C:\Users\dell\.config\opencode\prompt-system` HEAD `6cd66c6`，工作树干净。
- 实际修改文件：
  - `presentation/qt/measurement_page_session.py`：新增 `StartConfirmationToken`（session/controller/run_id/request，构造期校验）；`request_start` 可携带 controller/run_id/request 生成令牌（三者必须同时给出；省略时保留 E1 纯状态形态）；`confirm_start` 统一校验令牌属于本会话、仍是当前令牌、controller 与运行身份未变、`revalidate` 重做 preflight 的请求与令牌原始请求相同（`prepared_run` 同一对象且请求相等），任一项不成立即清待确认并返回 `False`；新增 `start_confirmations` 可观察计数与 `confirmation_token` 只读入口；`observe`/`cancel_confirmation`/`close`/再次 `request_start` 统一作废旧令牌；仍为纯 Python，不导入 Qt。
  - `presentation/qt/quick/measurement_session.py`：会话持有 `MeasurementPageSession`；`start` 记录身份后才打开接线浮层，浮层打开失败即取消令牌；`_confirm_start(accepted)` 交回令牌并用令牌请求 `prepare_confirmed`，`_launch` 后 `finish_submission`；新增 `_revalidate_start`；`invalidate_wiring`/`_state_changed`/`close` 同步失效；`confirming` 改读共享快照。
  - `presentation/qt/cable_loss_page.py`：`_PendingWiring.request` 由 `token` 取代；`start_measurement` 经 `request_start` 生成令牌并以 `_current_run_id()` 记录运行身份；`_submit_wiring` 启动分支把确认交回 `confirm_start`（内含重做 preflight 的 `revalidate` 闭包），仅在会话接受后 `prepare_confirmed` + `_archival_try_start` + `finish_submission`；删除页面内 `prepared_run`/请求比对；`invalidate_wiring`/`_on_state_changed`/`close` 同步失效；`confirming` 改读共享快照。
  - `tests/ui/test_measurement_page_session.py`：新增 `StartConfirmationTokenTests` 15 项（令牌内容、正常确认与计数、重复确认、请求变化、preflight 失败、换 controller、换运行、关窗、观测活动、取消/拒绝、新请求取代旧令牌、跨会话令牌、缺令牌/revalidate、身份参数完整性、令牌构造校验）；D-127 修复补 `start_confirmations=0` 恢复类型边界用例原意图。
  - 声明范围内的 `presentation/qt/cable_loss_projection.py` 复核无确认/校准逻辑，保持不变（按审查建议不为无 diff 的预列文件登记）。
- 判据与结果：
  - 命令判定：`& $python -m unittest tests.ui.test_measurement_page_session tests.ui.test_cable_loss_page -v` → 退出码 0，`Ran 91 tests ... OK`（`unittest.log`，D-127 修复后重生成）。
  - 比对判定（双端）：`& $python test_results/pg05/E3/token_matrix.py` → 退出码 0，`failures=0`；accept/double_confirm 双端 1 确认/1 提交/1 启动，late_confirm、controller_swap、eligibility_changed、closed、rejected 均 0/0/0；双端逐项一致且提交次数等于控制器实际启动调用数（`token-matrix.txt`）。
  - 清单核对：`git grep -nE "confirmation|_confirm_start|_pending" -- presentation/qt` 逐行核对（`confirmation-grep.txt`；其余命中属运行终结、发现流程、绘图与 QML 接线浮层等既有 `_pending*`）；`token-refs.txt` 显示令牌实现只在 `measurement_page_session.py`，两视图只调用，`prepared_run is not`/`checked !=`/`current != original` 在两条视图命中 0（exit=1）。
  - 分层门禁：`& $python tools/run_tests.py --layer ui` → 退出码 0，`Ran 2017 tests ... OK`（`ui.log`，生成于 D-127 修复前，业务文件内容未变）；`& $python tools/run_tests.py --layer integration` → 退出码 0，UI 2017 项 + 27 个接线模块全 `OK`（`integration.log`，D-127 修复后重生成）。
  - 命令原文、退出码与耗时见步骤证据 `test_results/pg05/E3/record.md`。
- 反证（L2）：
  - `mutation.txt`：baseline 5 条用例全过；`naive`（有待确认就接受）被 5/5 用例区分；`request_ignored`（跳过请求比对）被请求变化与 preflight 失败两条用例区分；`identity_ignored`（身份取令牌旧值）被换 controller 与换运行两条用例区分。
  - 审查者独立探针 `review-probe2`（8/8）补两条矩阵未覆盖的视图路径：弹窗期真实 `state_changed(is_active)` 后的迟到确认不启动；Quick `wiring.open` 返回 False 后不留陈旧令牌并可重试。
  - 失败模式复核：①旧确认启动新请求——`late_confirm`（同 run_id 换运行实例）与请求比对用例拒绝；②确认后未重做 preflight——`eligibility_changed`（确认后 controller 忙）与 `test_failed_preflight_before_submission_does_not_start` 拒绝。
- 未授权决定：D-124、D-125、D-126、D-127。
- 计划澄清/范围偏差：无范围偏差；声明 4 个文件均有实际改动；D-127 由审查发现并本步修复。
- 判定：非阻断（首轮非阻断，解除条件为 D-127；修复后增量复审「通过」，无其他行为返工）。
- 跨步债务：新增 open 0 条；本步负责的 open 清零 0/0；继承 D-114（责任 E6，E7/E11 受影响）按原记录处理，处置栏补记 Quick 半幅对齐。
- 阻断解除条件：—
- 剩余差异：
  - 驱动映射页与功放页仍走 `prepare(confirm_connection=...)` 的同步确认（计划 E6/E7 接入同一令牌）。
  - Quick `DriverMappingSession` 的启动确认无本步专属证据，留 E6 复核。
  - `Wiring._ready` 前置未验证（E5 范围）。
  - 纯状态（无身份）`confirm_start` 路径保留给状态机用例，无身份比对；两端生产视图均携带身份（D-125 盲区）。
  - launch 抛异常时会话停在 `_submitting`（生产 controller 吞异常返回 False，不可达；仅登记）。
  - `ui.log` 生成于 D-127 修复前；修复所在模块已复跑 91 项并由增量复审接受。
- 证据位置：本行、`test_results/pg05/E3/record.md`、`review-package.md`、`review-followup.md`、`status.txt`、`diff.txt`、`content-hashes.txt`、`confirmation-grep.txt`、`token-refs.txt`、`unittest.log`、`ui.log`、`integration.log`、`token_matrix.py`、`token-matrix.txt`、`mutation.py`、`mutation.txt`、`targeted-probe.txt`、`run_utf8.py`、`snapshot.py`、审查 `review-*`/`review-followup-*`。

### E4 · 统一启动提交与同步事件暂存

- 步骤类别：新契约（共享 API / 状态机）——提交与事件暂存协议在本步第一次定型并完成审查。
- 基线 commit：`ac4f1ba287a9186451d31090b123103b89cf018b`（E3 提交，HEAD；审查范围为该提交到工作树）；开始前 `git status --porcelain=v1 -uall` 为空，执行与审查期间 HEAD 未变，五个受审文件 SHA-256 在审查前后一致。
- 项目契约与运行时：按根 `AGENTS.md` 与 `.env` 的 `AUTO_TEST_PYTHON=D:\Anaconda\envs\Auto_test\python.exe`，实测 Python 3.11.18、PySide6 6.11.2；依赖按 `requirements.lock.txt`，未安装或升级；Qt 用例离屏（`QT_QPA_PLATFORM=offscreen`）。提示词系统 `C:\Users\dell\.config\opencode\prompt-system` HEAD `6cd66c6`，工作树干净。
- 实际修改文件：
  - `presentation/qt/measurement_page_session.py`：新增 `defer_launch_event(receive, *args)`（无进行中的提交返回 `False`，否则暂存并返回 `True`）、`commit_launch(launch, *, replace_results, error_feedback=(), before_replay=None)`（仅显式 `False` 算拒绝；接受时先 `replace_results()` 一次再按原顺序重放全部事件，拒绝时保留显示、只重放 `error_feedback` 处理器）与 `_replay_launch_events(*, accepted)`（先置空队列再逐条消费，重放期间不二次暂存；重入抛 `RuntimeError`，异常路径清空暂存）；可选 `before_replay(run)` 钩子把启动命令包进归档门面，使“已接受启动”的归档事实先于同步终态重放；模块 docstring 增补 E4 协议段。仍为纯 Python，不导入 Qt。
  - `presentation/qt/quick/measurement_session.py`：`_launch(decision)` 改为共享 `commit_launch`（`replace_results=clear_results`、`error_feedback=(_on_error,)`、`before_replay=lambda run: _archival_try_start(run, …)`）；删除类内 `_launch_events`、`_replay_launch_events`、`_defer_launch_event`；11 处事件入口改调共享会话 `defer_launch_event`（机械替换，事件处理体未改）。
  - `presentation/qt/cable_loss_page.py`：删除 `_launch_events` 字段与 `_launch_replacing_results`；`_submit_wiring` 启动分支改为在 `_archival_try_start` 内调共享 `commit_launch`；`update_realtime`/`show_result`/`_on_error`/`_on_stopped`/`_on_finished`/`_on_archival_progress`/`show_archival` 七个入口先调 `defer_launch_event`（`_on_archival_progress` 为对齐 Quick 既有事件集，Widgets 同步启动期 `_archival_pending=False` 时无可观察行为）；`_on_step_pause`（路径 2）保持同步路径，按计划归 E5。
  - `tests/ui/test_measurement_page_session.py`：新增 `LaunchCommitTests` 12 项（无提交不暂存、接受后替换→按序重放、拒绝保留+只送错误反馈、仅显式 `False` 拒绝、只消费一次、重放期间不二次暂存、`before_replay` 顺序、拒绝错误先于归档收口、异常清空、不可重入、绑定方法相等匹配、参数类型校验）。
  - `tests/ui/test_cable_loss_page.py`：新增 2 个页面级用例（接受时同步首点/完成只重放一次；拒绝时同步错误仍送达、旧结果与来源保留）。
- 判据与结果：
  - 命令判定：`& $python -m unittest tests.ui.test_measurement_page_session tests.ui.test_cable_loss_page -v` → 退出码 0，`Ran 105 tests ... OK`（`unittest.log`；审查独立复跑 `review/unittest-review.log`）。
  - 分层门禁：`& $python tools/run_tests.py --layer integration` → 退出码 0（432.4s，`PYTHONIOENCODING=utf-8`）：编译检查、依赖锁与仓库门禁通过，`tests/ui` 2031 项 OK，27 个接线模块逐模块 OK，`test_independent_configuration_wizard` 54 项 OK（`integration.log`；执行者运行，审查者核证复用）。
  - 比对判定（Quick）：基线 worktree（`ac4f1ba`）与工作树以同一 verbose 命令运行 `tests.integration.test_independent_configuration_wizard`，54 个用例结果行逐行一致，全文只有耗时/路径/时间戳/运行目录差异（`wizard-before.log`、`wizard-after.log`、`wizard-compare.txt`）；`test_inline_launch_events_keep_terminal_archival_status_and_rejected_results` 单测覆盖 completed/stopped/failed/rejected 四个内联结果。Quick 覆盖来自该接线用例，不存在“Quick 无行为证据”的缺口。
  - 比对判定（Widgets）：同一探针脚本 `staging_cases.py` 在基线 worktree 与工作树各跑 7 场景（`before.json`/`after.json`）；审查发现首版用显示名“线缆1”（`CABLE_LABELS[0]`）作实时键导致首点场景空对照，已改用 `domain.measurement.values._CABLE_FIELDS[0]`（`cable1`）重跑（D-132）：接受后 `points=1`、`cable1 [[3.5],[2.0]]`、`plot_clear_calls=1`，拒绝保留 `points=1`、`cable1 [[2.4],[1.0]]`、`plot_clear_calls=0`。7 场景中 5 个全字段一致；`accepted_error`、`accepted_stopped` 仅日志行序不同（其余字段与归档摘要全同，D-129）。审查者以同一脚本在主/基线 worktree 复跑，输出与 `after.json`/`before.json` 完全相等（`review/staging-after-review-fixed.json`、`staging-before-review-fixed.json`）。
  - 清单核对：`git grep -n "_defer_launch_event\|_replay_launch_events\|_launch_replacing_results" -- presentation/qt` → `_defer_launch_event`/`_launch_replacing_results` 零命中；`_replay_launch_events` 仅 `measurement_page_session.py`（定义 1 + 调用 2）；`git grep -n "_launch_events" -- presentation tests` 仅共享模块（另有测试方法名含 `launch_events`，非字段）；两个视图各只调 `commit_launch`（`grep-plan-checklist.txt`、`grep-launch-events.txt`、`grep-defer-calls.txt`、`grep-commit-calls.txt`）。
- 反证：
  - L1（单一实现）：`reproof.py` 16/16 通过——三个协议名各只有一处定义且在共享模块；队列字段只在共享模块；旧名清零；双端只调共享 `commit_launch`；重放只由共享模块调用；共享模块子进程导入 `PySide6` 为零；线损页实例无自有队列（`reproof.txt`）。其中“队列归属”检查排除了两个视图文件，结论以 `git grep _launch_events` 为正式证据。
  - L2（6 个错误实现）：`mutation.py` 基线 12 用例全过，6 个变异全部被区分——拒绝仍全量重放、丢弃错误反馈、先重放后替换、重放后不停止暂存、拒绝也替换结果、用真值判断拒绝（`mutation.txt`；审查复跑 `review/mutation-review.txt`）。
  - 失败模式复核：①重放导致首点/终态重复——队列先消费再重放、`test_staged_events_are_replayed_once_only` 与 `never_stop_staging` 变异区分；Widgets 首点/完成场景 `points=1`、页面级同频点合并会掩盖重复，由会话精确顺序用例兜底。②拒绝清空或丢错误——拒绝不调用 `replace_results`，只重放错误反馈；页面用例与 `rejected_error`/`rejected_first_point` 探针确认旧结果、来源保留且错误送达。
- 未授权决定：D-128（共享公开面 `commit_launch`/`defer_launch_event`/`_replay_launch_events` 与“仅显式 `False` 拒绝”的口径由本步定型；Quick 原为真值判断，生产 `MeasurementStartDecision.launch` 与 `_archival_try_start` 均以 `bool`/`is False` 判定）。
- 计划澄清/范围偏差：D-129（计划冲突：Widgets 同步终态暂存后日志行序互换，测量状态/曲线/来源/归档摘要全同）、D-130（范围偏差：页面级 2 用例）、D-131（计划冲突：Widgets 路径 2 事件按计划归 E5）、D-132（文档，fixed：探针实时键修正）。
- 判定：非阻断（首轮审查非阻断，阻断项 0；D-132 为证据缺陷，已按审查验收修复并增量复核「非阻断」；无代码返工）。
- 跨步债务：新增 open 0 条；本步负责的 open 清零 0/0；继承 D-114（责任 E6，E7/E11 受影响）保持 open，按原记录处理。
- 阻断解除条件：—
- 剩余差异：
  - `accepted_error`/`accepted_stopped` 的 Widgets 归档日志行序由“终态→清空旧结果”变为“清空→终态”（D-129，已接受；仅日志行序）。
  - Widgets `_on_step_pause`（路径 2）未纳入本步暂存，与 Quick 既有暂存不完全对称；计划把路径 2 与退出确认交给 E5（D-131）。
  - `accepted_archival_progress` 在 Widgets 同步启动期 `_archival_pending=False`，暂存后重放也被既有规则忽略，探针无法观察其行为（既有实现行为，非本步引入）。
  - Quick 无会话独立单测，行为由 `test_independent_configuration_wizard` 与共享协议用例覆盖；`integration.log` 由执行者运行、审查者核证复用（未复跑）。
  - `reproof.py` 的“队列只在共享模块”检查不覆盖两个视图文件，正式证据以 `git grep _launch_events` 为准。
- 证据位置：本行、`test_results/pg05/E4/record.md`、`review-package.md`、`status.txt`、`diff.txt`、`diffstat.txt`、`content-hashes.txt`、`unittest.log`、`integration.log`、`wizard-before.log`、`wizard-after.log`、`wizard-compare.txt`、`staging_cases.py`、`before.json`、`after.json`、`staging-cases.txt`、`grep-plan-checklist.txt`、`grep-launch-events.txt`、`grep-defer-calls.txt`、`grep-commit-calls.txt`、`reproof.py`、`reproof.txt`、`mutation.py`、`mutation.txt`、`review/staging-after-review-fixed.json`、`review/staging-before-review-fixed.json`、`review/unittest-review.log`、`review/reproof-review.txt`、`review/mutation-review.txt`、`review/architecture-gate-review.log`。

### E5 · 统一线损路径 2 与退出确认交接
- 状态：非阻断
- 交付：`feat: E5 统一线损路径 2 与退出确认交接`（同次提交，代码 + 本记录 + 计划勾选；SHA 按提交主题在 `git log` 定位，不预填）
- 基线与受审版本：基线 `db178727e4e9b56149603909e66b148856528582`；受审 6 文件（`window_close.py`、`cable_loss_page.py`、`quick/measurement_session.py`、`main_window.py`、两个接线测试模块），无新增/删除/暂存，内容摘要 `test_results/pg05/E5/content-hashes.txt`（审查前后一致）
- 判据及反证：命令判定（计划联合命令 10 tests `OK`）、接线层门禁（`--layer integration` 退出码 0、419.9 s、28 模块）通过；比对判定双端 5 用例 × 2 端一致（`path2-cases.txt`）；清单核对只剩接线窗宿主 `_pending_wiring`，路径 2 身份单一份（`checklist.txt`）。L2 反证：基线工作树 `db178727` + 当前测试文件 27 子用例失败（`red-full.txt`），修复后同命令 `OK`；8 个内存变异 7 个被区分，`no_answer_handoff` 为已知盲区（D-138）。视觉：两端路径 2 接线窗改动前后逐字节相同
- 台账变化：新增 D-133（范围偏差·授权落点调整）、D-134、D-135（未授权决定）、D-136（计划冲突·fixed）、D-138、D-139（文档·fixed）；解决无；D-131（E4 closed）的 E5 验收完成——Widgets 路径 2 现走同一暂存/重放（`test_synchronous_pause_replays_once_only_for_an_accepted_unchanged_run`）
- 剩余事项：无跨步 open
- 验证缺口：真实硬件等待点与真实模态对话框自动化未运行（未授权/不适用）；`no_answer_handoff` 机制判别留盲区
- 本步证据：`test_results/pg05/E5/record.md`、`unittest.log`、`review-unittest.log`、`review-ui.log`、`integration.log`、`path2-cases.txt`、`checklist.txt`、`red-full.txt`、`mutation.txt`、`before-*.png`、`final-*.png`；审查回传（非阻断）

### E6 · 驱动映射页接入共享启动会话
- 状态：通过
- 交付：`feat: E6 驱动映射页接入共享启动会话`（同次提交，代码 + 本记录 + 计划勾选 + 步骤证据；SHA 按提交主题在 `git log` 定位，不预填）
- 基线与受审版本：基线 `29f5dd7d33c08ae86f0f8f25efe9ab2975af5aad`；受审 5 文件（`driver_mapping_page.py`、三个 UI 测试模块、`test_simulated_run_lifecycle.py`），无新增/删除/暂存；内容摘要 `test_results/pg05/E6/content-hashes.txt`，`tree-sha256=8c69a26f…`（审查前后一致）。声明范围内 `quick/measurement_session.py`、`test_main_window_flow.py` 复核无 diff（Quick `DriverMappingSession` 自 E2/E3/E4 起已由同一 `MeasurementPageSession` 驱动）
- 判据及反证：命令判定 `tests.ui.test_driver_mapping_page` 39 项 `OK`、`--layer ui` 2041 项 `OK`、`--layer integration` 退出码 0（门禁 176 + UI 2041 + 全部接线模块），审查独立复跑一致。比对判定：`dual-end.txt` 9 场景 × 双端控制面载荷/用户错误反馈/会话计数/启动调用/结果频点逐项一致（`failures=0`），覆盖缺校准、忙碌、确认取消、拒绝、同步结果与 D-114 的别页运行、确认期、终态文案。清单核对：页面无 `def _launch`/`def _confirm_start`，`_pending` 仅命中两处共享快照读取。L2：`mutation.py` 基线 39/39，9 个错误实现全部被区分；L1：`reproof.py` 单一实现 `failures=0`
- 台账变化：新增 D-140、D-141、D-142（未授权决定·closed）、D-143、D-145（计划冲突·closed）、D-144（范围偏差·closed）、D-146（文档·closed）、D-147（未授权决定·open，责任 E11）；继承 D-114（责任 E6→E7 改派：E6 的三项对照场景已完成，余下功放半幅属 E7，早于依赖它的 E11）
- 剩余事项：D-147（open，E11）
- 验证缺口：真实硬件与真实模态对话框交互未运行（离屏测试替身，UI 交互不属本步判据）；终态后 worker 收尾窗口的按钮可用性未覆盖（D-147）
- 本步证据：`test_results/pg05/E6/record.md`、`status.txt`、`diff.txt`、`diffstat.txt`、`content-hashes.txt`、`unittest.log`、`ui.log`、`integration.log`、`dual_end.py`、`dual-end.txt`、`reproof.py`、`reproof.txt`、`mutation.py`、`mutation.txt`、`review/review-notes.md`、`review/*`；审查回传（通过，非阻断项 D-147）

### E7 · 功放页接入共享启动会话
- 状态：非阻断
- 交付：`feat: E7 功放页接入共享启动会话`（同次提交，代码 + 本记录 + 计划勾选 + 步骤证据；SHA 按提交主题在 `git log` 定位，不预填）
- 基线与受审版本：基线 `f807af5235663fe9ad96ebff9f025efc1468518f`；受审 5 文件（`amplifier_page.py`、`test_amplifier_page.py`、`test_archival_display.py`、`test_measurement_start_facade.py`、`test_simulated_run_lifecycle.py`），无新增/删除生产文件、无暂存；内容摘要 `test_results/pg05/E7/content-hashes.txt`，`tree-sha256=7015f965…`（审查前后一致）。声明范围内 `quick/measurement_session.py`、`recovery_progress.py`、`RecoveryProgressWindow.qml`、`test_amplifier_recovery_progress.py` 复核无 diff（Quick `AmplifierSession` 自 E1～E4 起已由同一 `MeasurementPageSession` 驱动；恢复窗过滤与弱引用协议未改）
- 判据及反证：命令判定 `tests.ui.test_amplifier_page` + `tests.integration.test_amplifier_recovery_progress` 59 项 `OK`、`--layer integration` 退出码 0（门禁 176 + UI 2054 + 接线层全部用例块 `OK`），审查独立复跑一致。比对判定：`dual-end.txt` 12 场景 × 双端控制面载荷/日志类别/会话计数/启动调用/结果频点/E2 启动快照/提交期恢复交付逐项一致（`failures=0`），两种驱动模式、拒绝、同步、确认期、别页运行、终态均覆盖；`recovery-cases.txt` 9 个真实恢复窗用例双端一致（旧运行不建窗、失败重试、`recovered`、关闭与关闭后迟到事件）。清单核对：页面无 `def _launch`/`def _confirm_start`，`_recovery` 8 行均为恢复窗生命周期或两处事件入口（共享会话暂存 + 恢复窗 `receive`）。L2：`mutation.py` 基线 56/56，11 个错误实现全部被区分；审查补充探针 11/11（`STOPPING` 双端一致、同一令牌重复返回只提交一次、拒绝启动不交付暂存恢复事件、对话框构造异常清确认/报错/不启动）。L1：`reproof.py` 单一实现与旧入口不可达 `failures=0`
- 台账变化：新增 D-148、D-149、D-150（均 `closed`）；D-114 由 E7 完成余下功放半幅并转 `fixed`；D-147 仍 `open`（E11），补充功放页同型验收
- 剩余事项：D-147（open，E11）
- 验证缺口：真实硬件与真实屏幕模态对话框交互未运行（离屏测试替身，UI 交互不属本步判据）；终态后 worker 收尾窗口的按钮可用性未覆盖（D-147）；恢复窗过滤属未改动文件，证据来自真实窗口用例而非本步变异
- 本步证据：`test_results/pg05/E7/record.md`、`status.txt`、`diff.txt`、`diffstat.txt`、`content-hashes.txt`、`unittest.log`、`integration.log`、`dual_end.py`、`dual-end.txt`、`recovery_cases.py`、`recovery-cases.txt`、`reproof.py`、`reproof.txt`、`mutation.py`、`mutation.txt`、`review-package.md`、`review/review-notes.md`、`review/*`；审查回传（非阻断）

### E8 · 统一线损结果状态与刷新时机
- 状态：通过
- 交付：`feat: E8 统一线损结果状态与刷新时机`（同次提交，代码 + 本记录 + 计划勾选；SHA 按提交主题在 `git log` 定位，不预填）
- 基线与受审版本：基线 `8ab877e4ae3078625e0f7c472e9563b222b24eb6`；受审 4 文件（`cable_loss_page.py`、`cable_loss_projection.py`、`quick/measurement_session.py`、`tests/ui/test_cable_loss_page.py`），无新增/删除/暂存；内容摘要 `test_results/pg05/E8/content-hashes.txt`（18 项，审查前后一致）
- 判据及反证：命令判定 `tests.ui.test_cable_loss_page` 51 项 `OK`、`--layer ui` 2065 项 `OK`、`--layer integration` 退出码 0（门禁 176 + UI 2065 + 27 个接线模块），审查独立复跑目标用例、reproof、mutation 与双根矩阵，并复跑 4 个相关接线模块（3/4/9/93 项 OK）。比对判定：`projection_cases.py` 在基线 worktree 与工作树各跑 12 场景，除 `root=` 行 54 行逐行相等，覆盖同频合并、实时+正式合并、统计、来源载入/清理、非法载入保留、清空、完成/停止/错误终态 flush 点数、路径 2 接受/拒绝；Quick 浏览跟随序列执行前后一致。清单核对：`checklist.txt` 逐行核对，`CableLossProjection()` 仅共享模块一处，双端旧字段 grep 零命中。L2：`mutation.py` 基线 51/51，12 个错误实现全部被区分；L1：`reproof.py` 单一所有权与旧入口不可达 `failures=0`
- 台账变化：新增 D-151、D-152、D-155、D-156、D-157（未授权决定·closed）、D-153（计划冲突·closed）、D-154（文档·fixed）；解决无；D-147（责任 E11）保持 open，与本步无交集
- 剩余事项：D-147（open，E11）
- 验证缺口：真实硬件等待点与真实屏幕模态对话框交互未运行（E8 判据不要求，UI/接线层以离屏替身覆盖）；Quick 100 ms 合并窗口由探针显式 `flush_results()` 模拟；Widgets 探针取共享 owner 序列，真实终态帧由 `test_simulated_run_lifecycle` 覆盖
- 本步证据：`test_results/pg05/E8/record.md`、`review-package.md`、`status.txt`、`diff.txt`、`diffstat.txt`、`content-hashes.txt`、`unittest.log`、`ui.log`、`integration.log`、`checklist.txt`、`projection_cases.py`、`projection-cases-before.txt`、`projection-cases-after.txt`、`projection-diff.txt`、`reproof.py`、`reproof.txt`、`mutation.py`、`mutation.txt`、`review/`；审查回传（通过）

### E9 · 统一驱动映射结果投影与缓冲
- 状态：非阻断
- 交付：`feat: E9 统一驱动映射结果投影与缓冲`（同次提交，代码 + 本记录 + 计划勾选；SHA 按提交主题在 `git log` 定位，不预填）
- 基线与受审版本：基线 `d68d532e264bbf2c5682ff1eebe6334e0499378d`；受审 6 文件（`driver_mapping_page.py`、`measurement_state.py`、`quick/measurement_session.py`、`realtime_buffer.py`、`tests/ui/test_driver_mapping_page.py`、`tests/ui/test_measurement_state.py`），无新增/删除/暂存；内容摘要 `test_results/pg05/E9/content-hashes.txt`（6 项，审查前后一致）
- 判据及反证：命令判定 `tests.ui.test_driver_mapping_page tests.ui.test_measurement_state` 61 项 `OK`、`--layer ui` 2076 项 `OK`、`--layer integration` 退出码 0（门禁 176 + UI 2076 + 27 个接线模块），审查独立复跑目标用例与 `--layer ui`、核证接线层。比对判定：`merge_cases.py` 在基线树与工作树各跑 7 场景，`invalid_rows`/`legacy_rows`/`legacy_with_gain` 逐字相等，`duplicate_result` 4→2 点、`live_then_formal_overlap` 去重且增益列对齐、`formal_dto` 由空变为 `2.4`、`browsing` 保持当前频点仅补齐增益；审查在 `git archive d68d532` 干净基线树复跑，输出与 before/after 逐字相同。清单核对：`checklist.txt` 逐行核对，`DriverMappingPageResultState` 在 `presentation/qt` 只余 `measurement_state.py`，`driver_mapping_points`/`DriverMappingBuffer` 各一处实现，双端分别引用共享缓冲。L1：`reproof.py` 13 项 `failures=0`；L2：`mutation.py` 4 个错误实现全部被区分，审查另以跨形态重复（正式 DTO→存量结果、实时点→正式结果→同结果）与“新频点+固定浏览”探针复核通过
- 台账变化：新增 D-158、D-159、D-160、D-161、D-162、D-163（未授权决定·closed）；解决无；D-147（责任 E11）保持 open，与本步无交集
- 剩余事项：D-147（open，E11）；E11 双端快照对照需纳入「实时点与正式结果不完全重叠」样本（D-163）
- 验证缺口：Quick `_receive_result` 无独立端到端用例（由共享归一化/缓冲的 Widgets 用例与 `reproof` 间接覆盖，端到端差异归 E11）；真实硬件与真实屏幕模态对话框未运行（本步判据不要求，离屏替身覆盖）
- 本步证据：`test_results/pg05/E9/record.md`、`review-package.md`、`status.txt`、`diff.txt`、`diffstat.txt`、`content-hashes.txt`、`unittest.log`、`ui.log`、`integration.log`、`checklist.txt`、`merge_cases.py`、`merge-cases-before.txt`、`merge-cases-after.txt`、`merge-diff.txt`、`reproof.py`、`reproof.txt`、`mutation.py`、`mutation.txt`；审查回传（非阻断）

### E10 · 统一功放结果、目标带与终态收尾
- 状态：非阻断
- 交付：`feat: E10 统一功放结果、目标带与终态收尾`（同次提交，代码 + 本记录 + 计划勾选；SHA 按提交主题在 `git log` 定位，不预填）
- 基线与受审版本：基线 `fa0fae3fa805791bd804f83934e68b7d47f4340a`；受审 6 文件（`amplifier_page.py`、`archival_page.py`、`quick/measurement_session.py`、`realtime_buffer.py`、`tests/ui/test_amplifier_page.py`、`tests/integration/test_independent_configuration_wizard.py`），无新增/删除/暂存；内容摘要 `test_results/pg05/E10/content-hashes.txt`（6 项，审查前后一致）。声明范围内 `tests/integration/test_simulated_run_lifecycle.py` 复核无 diff（D-169）
- 判据及反证：命令判定 `tests.ui.test_amplifier_page` + `tests.integration.test_simulated_run_lifecycle` 70 项 `OK`、`--layer integration` 退出码 0（编译、依赖锁、7 门禁 176 项、UI 2081 项、逐模块接线层全 OK），审查独立复跑并与基线树重建比对。比对判定：`finalize_cases.py` 在基线树与工作树各跑 62 行，仅 3 项 Widgets 共享状态新增（视图未绘制）；`cases.py` 122→127 条 verdict 不变；目标带来源清单只剩 `realtime_buffer.py` 一处计算、`measurement_session.py` 只读 `bands_for`，旧私有入口 grep 零命中。L2：删除终止钩子使 `terminal_flushes` 1→0、重复刷新变 2、目标带不共享使 `before_bands`/`live_bands` 为空，均可区分；盲区为归档文案与最后一帧先后仅结构保证、同值第二份目标带只能靠 L1 区分
- 台账变化：新增 D-164、D-166、D-167、D-168（未授权决定·closed）、D-165（范围偏差·机械接入·closed）、D-169（计划冲突·closed）、D-170（未授权决定·open，责任 E11）；D-147（责任 E11）保持 open，与本步无交集
- 剩余事项：D-147（open，E11，含功放页同型）；D-163（E11 双端快照对照须含实时/正式不完全重叠样本）；D-170（open，E11 接受或移出导入闭包并更正文档）
- 验证缺口：归档文案与最后一帧绘制的先后无行为观测（结构保证，风险低）；Quick 另算一份同值目标带只能靠清单区分；`replace_bands` 坏行跳过无专门用例；真实硬件与真实屏幕模态对话框未运行（本步判据不要求）
- 本步证据：`test_results/pg05/E10/record.md`、`review-package.md`、`content-hashes.txt`、`unittest.log`、`integration.log`、`finalize_cases.py`、`finalize-cases-before.txt`、`finalize-cases-after.txt`、`finalize-diff.txt`、`cases.py`、`cases-before.txt`、`cases-after.txt`、`checklist.txt`、`review/review-report.md`、`review/*`；审查回传（非阻断）

### E11 · 双端页面会话一致性收口
- 状态：非阻断
- 交付：`feat: E11 双端页面会话一致性收口`（同次提交，代码 + 本记录 + 计划勾选；SHA 按提交主题在 `git log` 定位，不预填）
- 基线与受审版本：基线 `162bf2e8b39dea4bb3c797cfec1e11ebbdda45e3`；受审 10 文件（计划范围内 7：`cable_loss_page.py`、`driver_mapping_page.py`、`amplifier_page.py`、`quick/measurement_session.py`、`quick/measurement_session_adapter.py`、`tests/ui/test_measurement_page_session.py`、`tests/integration/test_main_window_flow.py`；范围偏差 3：`realtime_buffer.py` 仅文档、两页 UI 测试的终态断言/替身），无新增/删除/暂存；内容摘要 `test_results/pg05/E11/content-hashes.txt`（10 项，审查前后 10/10 一致）
- 判据及反证：命令判定测量 UI 7 模块 279 项 `OK`、`--layer integration` 退出码 0（门禁 176、UI 2088、27 个接线模块全 OK；审查第二次全层复跑一致）。比对判定 `dual_end.py` `failures=0`：driver 场景启动确认 1/提交 1/controller 启动 1/停止 1、控制面、校准来源、命令字段、归档标志逐项一致；结果快照保留实时独有点 3.5 并合并正式 2.4（D-163）；amplifier 终态 worker 窗口前后两端控制面一致。清单：三页 grep 24 行全为共享会话调用；D-170 生产层 grep 零命中。L2：审查变异 A（移除 busy 收窄）与 B（恢复旧 `_publish_idle_controls`）分别由 amplifier 2/2、driver 1/1 页面用例区分；集成用例覆盖终态收尾窗口
- 台账变化：D-147 `open→fixed`（控制面共享合成、driver/amplifier 接 `thread_finished`、终态收尾窗口双端一致；`allows/action_allowed` 仍仅测试使用）；D-170 `open→closed`（接受导入闭包，文档已更正）；新增 D-171、D-172（范围偏差·closed）、D-173、D-174（未授权决定·closed）、D-175（文档·fixed）；待核实新增 V-003
- 剩余事项：V-003（真实 `stage=COMPLETED` 下 `stage_start_reason` 对终态后开始可用性的影响，责任 F 阶段补证或接受差异）；cable 线损终态文案来源分叉列入 F 阶段剩余差异（D-174）
- 验证缺口：真实硬件与真实屏幕模态对话框未运行（本步判据不要求）；cable 无独立双端脚本，沿用 E5/E8；amplifier 的启动/停止/结果快照事实依赖 E7/E10；双端归档对照为标志级，产物内容契约由 E7/E10 承担
- 本步证据：`test_results/pg05/E11/record.md`、`content-hashes.txt`、`status.txt`、`diff.txt`、`diffstat.txt`、`unittest.log`、`integration.log`、`dual_end.py`、`dual-end.txt`、`checklist.txt`、`d170-imports.txt`、`review-package.md`、`review/review-report.md`、`review/*`；审查回传（非阻断）

