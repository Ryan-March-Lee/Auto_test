# A4 · 核验阶段 A 交付并关闭 A-exit

## 判定
- 判定：通过
- 交付：完成阶段 A 与 A-exit 核验；计划及主台账已同步标记。业务实现与测试未修改。
- 独立审查：通过，无阻断。独立只读复审确认初审所列缺口已由当前候选全量证据、补充页面复跑及本记录修订闭合。
- 缺口：全量离线有 10 项既有环境或可选渲染跳过（7 项 Windows 符号链接限制、3 项慢速渲染未启用）。A1 的库文件符号链接分支未用实际夹具执行。正式全量 metadata 不内嵌 HEAD 或候选快照；本记录以执行前 HEAD、提交时间线及精确差异核对绑定候选。B1-01、B2-01 是阶段 B 的 Spec 裁决义务，不属于 A-exit。
- 责任编号：无
- 出口：A-exit → 通过；覆盖 A1、A2、A3。

## 证据
- 基线：阶段 A 业务候选为 `635c72c17163cfc6c06ca21a0a28a2b0fbd1508e`；A4 验收启动时 `HEAD=20e637041c1ee55537ba28fd39a3ba19e0bb5850`。
- 受审版本：A3 交付提交 `635c72c` 后至 A4 基线 HEAD 的变更仅为 B1、B2、B-exit 记录、主台账和计划文档，业务源码、测试、工具及依赖无差异。A4 正式全量在干净跟踪工作树的 `20e6370` 上运行；其后仅更新计划、台账和本记录。未跟踪 `simulation_resume/` 是既有用户运行材料，排除于候选和测试输入之外；未读取其文件内容或修改。
- 提示词版本：`c01d81376a99da923fc044e8330c2ca147632ae0`（干净）。
- 判据与反证：A1 正式离线全量 38 步通过，10 项既有跳过；独立复审 190 项通过且无跳过。持久根、跨进程恢复、旧结果浏览、模式/路径拒绝、未确认路径 2 零读数、提交失败不推进及仅发布零端口证据见 [A1 记录](../A1/record.md) 与 `artifacts/a1/verify-768e6eeb/t/a1_evidence/`、`artifacts/a1/rv3/t/a1_evidence/`。A1 库文件符号链接反例受 Windows 权限限制未执行；目录联接和数据库硬链接反例已通过。
- 判据与反证：A2 正式 integration 全量 32 步通过，包含全 UI 与全部接线模块。消费者清单核对如下：`workspace.py::openLoadSelector` 收集未完成任务，`workspace.py::_load_selector_options` 构造完整结果和校准选项，`stage_result_picker_adapter.py` 提供统一选择状态；`StageResultSelection.qml`、`MeasurementDialogs.qml` 呈现选择器。`stage_result_loading.py` 校验并加载完整阶段结果；`calibration_selection.py` 记录校准输入和启动快照；`resume_view_model.py` 协调任务投影与显式继续安全门，`UnfinishedMeasurements.qml` 和 `ResumeTaskPanel.qml` 呈现进度、确认及管理项，不自动续测。`MeasurementControls.qml` 的 `startCableLoss` 是唯一测量/继续按钮，经 `measurement_controls_adapter.py`、`measurement_session.py` 和安全门处理显式请求。旧分类 API 退役由 `tests/ui/test_workspace_state.py::test_retired_category_apis_are_removed` 覆盖；选择器白名单、无效选项与不完整摘要拒绝由 `tests/ui/test_external_stage_result_adoption.py::A2BlockerRegressionTests` 覆盖；唯一主按钮、安全门前零仪器调用由 `tests/ui/test_resume_ui.py::test_controls_qml_start_button_label_and_click_enters_only_safety_gate` 覆盖；完整结果错选与不合格文件拒绝由 `tests/integration/test_stage_result_file_selection.py` 覆盖。A2 原始记录与正式日志见 [A2 记录](../A2/record.md) 及 `artifacts/a2/final-stable/20261231T093050Z-ed477b84a429/metadata.json`。
- 判据与反证：A3 原正式离线全量 38 步通过；launcher `--check` 与 `--validate-config` 均通过，页面停止/读数故障/重复中断/不中断基准与收尾失败阻断见 [A3 记录](../A3/record.md)。为补齐原 metadata 未记录 HEAD/候选快照的限制，A4 在 `20e6370` 运行当前候选正式离线全量：38 步、6132 项，全部退出码 0，10 项跳过与上述已披露限制一致；完整证据为 `artifacts/a4/formal-current-candidate/20270101T102150Z-51398cc92be2/metadata.json`。该候选相对 A3 代码提交没有业务输入差异。
- 判据与反证：A4 独立定向复跑两次均通过。六模块共 137 项：`test_resume_flow`、`test_stage_result_file_selection`、`test_measurement_shutdown_retry`、`test_resume_repeated_stop`、`test_resume_ownership`、`test_resume_safety_gate`，见 `artifacts/a4/review/20270101T101221Z-df61b7ba656c/metadata.json`。补充真实页面及 UI 复跑 126 项：`test_independent_configuration_wizard` 与 `test_resume_ui`，包括 `test_mock_page_resume_cleanup_failure_blocks_until_explicit_cleanup_confirmed` 和仅主按钮用例，见 `artifacts/a4/review-page-cleanup/20270101T103008Z-53b7e0b7442b/metadata.json`。两次均用项目配置 Python 3.11.16、runner 独立进程执行，退出码 0。
- 出口证据：A-exit → 阶段 A 同一业务候选已由 A4 正式离线全量覆盖，且包含完整接线覆盖；A1/A2/A3 的页面路径、基准、发布、模式隔离和安全反例有对应正式日志与记录，A4 独立复跑补齐错选、确认作用域、收尾竞态、重复中断及真实页面清理阻断。独立审查通过；未验证项仅为上述既有 Windows 符号链接/慢速渲染边界及真机续测（按 Spec 未授权）。B1-01、B2-01 继续由 Spec 有权维护者承接；A4 不解除其阻断。
