# S5.1 · 生产装配接线与全链路仿真收口

## 判定
- 判定：通过。
- 交付：生产组合根接通三类阶段续测存档、只读发现、管理与同租约安全门；启动协调、管理重开和显式继续复用 S4.1 对账与 S4.2 权威交付链；QML 确认与显示、请求及回调按阶段任务和尝试隔离。两种删除路径分离；仿真保持既有测量与产物流程，仿真数据不作为实机续测依据。交付版本见本文件的 Git 历史。
- 独立审查：通过，0 实质阻断。最终复审核实全部原阻断已解除；报告 `artifacts/resume-plan/S5.1/review/l3-final-review-20261229T0100Z/review_report.md`。
- 缺口：未运行真实硬件、VISA 或断电耐久性测试，均在本步授权之外；默认生产装配未启用实机主动续测。左侧主按钮无现场确认时安全拒绝并保留原因，横幅与未完成任务面板提供可执行确认流程，独审判定非阻断。
- 责任编号：`S1.2-N5`、`S2.2-N2`、`S2.2-N4`（随本步交付结清为 `fixed`）。
- 出口：E-exit → 通过；覆盖 S5.1。正式验证和出口独立 L3 审查通过；依据见下方 E-exit 出口证据。

## 证据
- 基线：`1271175afb911e403860b517b7a3e649aa750a21`（用户授权扩围计划，D-exit 已交付）。解释器为 `.env` 指定的 Python 3.11.18。
- 受审版本：`app/gui_runtime.py`、`app/qt_composition.py`、`presentation/qt/quick/{MeasurementResults.qml,UnfinishedMeasurements.qml,measurement_session.py,resume_session.py,wiring.py}`、`presentation/qt/resume_view_model.py`、`tests/test_gui_runtime.py` 九个修改及新增 `tests/integration/test_resume_flow.py`。正式前后 `artifacts/resume-plan/S5.1/verification/snapshot-20261228T170144Z/snapshot.json` 与 `snapshot-20261228T171146Z/snapshot.json` 摘要均为 `594b19afc22f087f2f24ba8eb39e2a271c9d32561d3cc46f072fa0158df0b277`；`verify-20261228T171148Z/verification.json` 和审后 `verify-20261228T172843Z/verification.json` 均为 `verified`、无漂移。
- 提示词版本：`652d9c2d85981bd300adc1fc533c5d8838dc2102`（工作树干净）。
- 正式验收：`tools/run_tests.py --evidence resume-plan/S5.1/verification`，offline/full/fast，`artifacts/resume-plan/S5.1/verification/20261228T170156Z-34cc066e5985/`，37/37 步退出 0（35 个测试步的 `Ran` 合计 6017，含 10 个既有 skip）；`steps/24/stderr.log` 的续测集成 67/67 通过、无跳过。`launcher.py --check`、`--validate-config` 均退出 0，同根日志为 `20261228T171124Z-24143ab95031/`、`20261228T171125Z-1a267d861ac3/`。
- 判据与反证：最终复审报告的 `probe_1d`/`1g`/`1h`/`1i`/`1j` 与 `S51R1ConfirmationScopeAndIdentityIsolationTests` 七项真实 QML 回归证明旧续测确认不沿用、未确认时路径 2 零采点、陈旧横幅不进门、跨页结果不覆盖共享状态。`probe_2*` 与 `probe_3*` 复核完整安全矩阵、可取消等待、实机默认拒绝与三入口单租约发布/生成失败/显式重试和修复；真实 CSV/HTML 仅登记在 manifest 权威位置，兄弟阶段不变。正式 `test_resume_flow` 与独立批次同时覆盖三阶段中断恢复、隔离、只读 WAL、独立新库、选择性删除、写入故障与安全收尾。独立定向 A、B 批分别 192、341 项退出 0，见最终复审报告索引。
- 保留的失败证据：同一 verification 根的 `20261228T113412Z-fb1d83a1fb8d/` 退出 1（仿真误启实机续测存档链路导致路径 2 接线用例超时；修后 wizard 模块 76 项通过）；`20261228T123047Z-e034348046c6/` 退出 1（报告导出后台任务单次超时，完整复跑通过，未做代码修复）。五项初审阻断及复验前 R1 反例见初审会话 `ses_d4349e412ffevqaYHXidxjUOr7`、`artifacts/resume-plan/S5.1/review/l3-rereview-20261228T153446Z/review_report.md`；后者对应的正式批 `20261228T152343Z-cfde037d4738/` 虽退出 0，仍未通过独审。各历史批次与现交付候选分开保留。
- `S2.2-N2`、`S2.2-N4`：`tests/integration/test_resume_flow.py:S51N2N4RegressionTests.test_s2_2_n2_idempotent_duplicate_keeps_db_and_service_and_resume_views_consistent`、`test_s2_2_n4_production_factories_explicit_store_vs_legacy_default_boundary` 在正式步 24 实跑通过。重复提交保留首次值和进度、同步服务视图且不重复发事件；生产显式装配与旧默认不启用归档的边界，以及手工显式注入适配器的兼容路径均经独审复核。

### S1.2-N5 六项原断言映射

用 `git show 5f116fb^:<path>` 与 `git show 5f116fb:<path>` 核对原断言；⑤⑥的历史类名均为 `QuickEditorImportChainTests`。三份条件白名单测试文件、门禁基线及 runner 未改；正式实跑位置相对于上述全量批次，`S51N5CoverageAndGateTests` 在步 24 另外核对默认收集、方法执行与无跳过。

| 原测试 | 原断言及等价覆盖 | 默认实跑 |
| --- | --- | --- |
| `tests/test_architecture_dependencies.py:ProductionDependencyTests.test_retired_pages_module_is_deleted` | 退役 `presentation/qt/pages.py` 不存在，且 `presentation.qt.pages` 不可导入；`tests/test_presentation_boundaries.py:PresentationBoundaryTests.test_retired_pages_module_is_deleted` 对同文件和 `find_spec` 断言。 | `steps/07/stderr.log` 架构与表现层门禁 |
| `tests/test_measurement_calculations.py:CompensateAmplifierOutputPowerTests.test_string_frequency_key_lookup` | 1 GHz 读取字符串键 `"1.0"`，在相同零输入与 30 dB 衰减下核对 `0.095 + 30.0 + 1.625`；同文件 `CompensateAmplifierOutputPowerTests.test_zero_measured_power`。 | `steps/04/stderr.log` 根目录模块 B |
| `tests/test_measurement_calculations.py:CompensateDriverOutputPowerTests.test_string_frequency_key_lookup` | 1 GHz 读取相同字符串键，在相同输入下核对 `30.0 + 1.625`；同文件 `CompensateDriverOutputPowerTests.test_zero_measured_power`。 | `steps/04/stderr.log` 根目录模块 B |
| `tests/test_measurement_calculations.py:MeasurementEntryPointDelegationTestsRemoved.test_legacy_reexport_module_is_gone` | 根目录旧 `measurement_calculations.py` 不存在；`tests/test_architecture_dependencies.py:ProductionDependencyTests.test_deleted_root_modules_are_absent_and_unimported` 的退役列表显式包含该模块，额外核对目录及导入。 | `steps/07/stderr.log` 架构与表现层门禁 |
| `tests/ui/test_configuration_fields.py:QuickEditorImportChainTests.test_import_chain_uses_the_shared_fields_module` | `test_edit_session` 导入闭包包含 `presentation.qt.configuration_fields`；`tests/ui/test_presentation_imports.py:ClosureTests.test_test_edit_session_closure_stays_on_shared_quick_modules` 对同入口同模块断言。 | `steps/05/stderr.log` UI 默认发现 |
| `tests/ui/test_configuration_fields.py:QuickEditorImportChainTests.test_import_chain_no_longer_reaches_widgets_form_modules` | 同一闭包与 `PySide6.QtWidgets`、`presentation.qt.quick.configuration_window` 的交集为空；同一 `ClosureTests.test_test_edit_session_closure_stays_on_shared_quick_modules` 分别断言均不在闭包内。 | `steps/05/stderr.log` UI 默认发现 |

### E-exit 出口证据

- 跨步核验：A/B/C/D-exit 已交付并勾选；S5.1 的生产装配、同容器三阶段全链路仿真、唯一 manifest 产物与三阶段报告定位、跨进程恢复、零仪器读取、两类删除分离、同根会话所有权及重开独立库均通过。S4.1/S4.2 复用唯一结果构建和发布链；未发现未清零的兼容层。`S1.2-N4`、`S1.2-N5` 均已结清且证据可定位；出口核对台账 `open=0`、`unassigned_total=0`、`issues=[]`。
- 正式验证根 `artifacts/resume-plan/E-exit/verification/`：全量批 `20261228T173044Z-30671ead7c34/`，37/37 步退出 0，续测集成 67/67 通过；`launcher.py --check`、`--validate-config` 日志分别为 `20261228T174017Z-e2542b04abca/`、`20261228T174018Z-934c665ee9a1/`，均退出 0；只读 `plan`、`context --all-steps --view core`、`stats --compact` 分别见 `20261228T173042Z-0ff2259f1b8a/`、`20261228T173042Z-eb4975cf027a/`、`20261228T173043Z-2b4e8398e5b4/`，均退出 0。
- 冻结版本：出口正式前后 `snapshot-20261228T173024Z/snapshot.json`、`snapshot-20261228T174037Z/snapshot.json` 均为 822 个文件，摘要 `3123e08c03a729583703c421186a825cf5b76cc9263e3fb2146ea6003e37dece`；同根 `verify-20261228T174039Z/verification.json` 和审后 `verify-20261228T175050Z/verification.json` 均通过，无变化或漂移。审后仅补出口判定及证据、勾选 E-exit。
- 出口独立 L3 审查通过，0 阻断：`artifacts/resume-plan/E-exit/review/l3-review-20261229T0300Z/review_report.md`。独立定向 149 项通过，装配探针仪器调用为 0，两项独立 launcher 检查退出 0；定向证据不替代正式全量。真实硬件、VISA 和断电耐久性未验证；默认实机主动续测保持关闭。
