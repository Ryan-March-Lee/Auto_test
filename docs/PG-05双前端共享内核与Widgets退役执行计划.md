# PG-05 双前端共享内核与 Widgets 退役执行计划

编制日期为 2026-12-11。当前状态为执行中（A1～A6 已完成），未勾选的复选框均表示后续工作。

2026-12-11 执行前审查修订：补充 D0 独立路径早期门禁、D2d/D2e/D2f/D3b 混合模块拆分、A～D 纯抽取不变性验收、E1 三层边界，并修正 `measurement_session` 落点与职责口径。

本计划依据技术债调研与当前代码静态核对编制。步骤耗时为单人有效工作量估算，含定向验证，通常为半天至一天。实际视觉差异、原生对话框退出行为和完整运行行为仍需执行验证。

依据文档如下。

- [技术债调研报告 PG-05](技术债调研报告.md#pg-05-双前端共享内核与-widgets-退役)
- [QML 视觉等价与 Widgets 退役短路线图](QML视觉等价与Widgets退役短路线图.md)
- [Qt Widgets 到 QML 分阶段重构计划](Qt%20Widgets%20到%20QML%20分阶段重构计划.md)

本文件细化 PG-05.1、PG-05.2 和现有 G/H/I 工作项。视觉签收沿用短路线图的条件，阶段完成后同步更新对应旧工作项及技术债状态。

## Steps

- [x] 阶段 A，迁出公共文案、字段和配置状态。
- [ ] 阶段 B，拆分卡片模型、绘制和动画内核。
- [ ] 阶段 C，拆分发现 worker 与发现流程。
- [ ] 阶段 D，解除独立 QML 对混合宿主的依赖。
- [ ] 阶段 E，收敛双端测量页面会话。
- [ ] 阶段 F，完成逐页视觉与交互签收。
- [ ] 阶段 G，完成 Mock 路径、默认入口切换与观察。
- [ ] 阶段 H，逐批退役 Widgets 视图和混合装配。

## 执行约定与技术边界

### 步骤大小与交付

- 一个步骤只完成一个明确职责的拆分、一个消费者迁移或一个页面验收，建议独立提交。
- 若预计超过一天有效工作量，按“模型与接口”“迁移一个消费者”“删除旧实现”继续拆成带原编号后缀的子步骤，各子步骤均须可运行、可验证。
- 同一调用链允许联动多个文件。拆分过程中优先直接迁移已知调用方，确有存量兼容需求时允许短期再导出，并在该步骤记录调用方和移除位置。
- 每步记录实际文件、验证结果、证据位置和剩余差异。只有验收满足后才勾选，阶段复选框在所属步骤全部完成后勾选。
- 每步开始前复核当前源码与调用方。文中的符号是调研基线，后续以实际代码为准。

### 共享模块的落点

- 公共实现继续放在 `presentation/qt/`，按职责创建小模块，文中给出的新文件名为预定落点。若已有等价模块，直接复用并在交付记录中注明。
- 共享模型、状态与绘制模块可以按需使用 QtCore、QtGui。它们的依赖闭包须脱离 QWidget、QuickHost 和页面装配。
- QObject 适配器保留在 `presentation/qt/quick/`，QWidget 宿主与适配器分文件。用 QPainter、QPixmap 绘制的既有实现继续遵循 GUI 线程及 GUI 应用生命周期约束。
- 测量启动继续使用 `MeasurementStartFacade`，控制状态继续使用 `MeasurementControlPresenter`。运行上下文查询继续由 `presentation/qt/measurement_session.py` 提供；该门面不拥有运行、端口或 worker，运行事实以 controller 状态为准。
- 页面会话以 `measurement_page_session.py` 等明确名称承载，公开接口采用窄参数、状态快照与事件。页面持有会话实例，两端在各自窗口中实例化同一实现。Quick 的 QML 属性由 `quick/` 适配器暴露，共享会话不直接承载 QML 协议。
- 配置业务校验及测量规则沿用 application/domain 服务，页面消费现有 DTO、端口与 ViewModel。共享页面会话负责用户交互编排。

### 验证范围

- 文档更新只核对链接、步骤依赖和事实。纯 `presentation/qt` 改动且无 DTO/端口变化，运行 `tools/run_tests.py --layer ui`。
- 涉及真实窗口装配、跨页交接、生产入口依赖探针或真实后端接线，运行 `tools/run_tests.py --layer integration`。
- 涉及 launcher、app、application、domain、infrastructure、tools 或 DTO/端口契约，运行 `tools/run_tests.py` 全量离线套件。
- QML 修改还须通过锁定环境的 `qmllint --max-warnings 0` 与 QML 发布加载门禁。入口切换和最终交付运行全量离线套件及 `launcher.py --check`、`launcher.py --validate-config`。
- 所有项目命令先读取根 `.env` 的 `AUTO_TEST_PYTHON`，验证该路径存在且解释器为 Python 3.11.x。Qt 测试沿用仓库清理协议，接线模块由 runner 分进程执行。
- 视觉采集使用同条件生产入口。证据遵循现有归档策略，记录源提交、工作树状态、环境、哈希与复现方法。

### 纯抽取步骤的不变性与门禁

- 阶段 A～D 为纯抽取，不得借拆分改变业务规则、静态画面或交互顺序。每个步骤开始前记录受影响页面或绘制函数的基线（截图、关键帧、固定 DPR 渲染图），完成后比对；纯抽取步骤要求差异为零，仅字体与抗锯齿边缘可单独记录。
- 迁出的模型、状态与绘制函数增加直接单元测试，覆盖纯函数入口和关键几何/帧计算。现有页面 UI 测试与后续 F 阶段视觉签收不能替代这些直接测试。
- 每个 D 步骤完成后都要运行 D0 门禁。新增从独立路径指向 QWidget、QQuickWidget、QuickHost 或页面装配的导入边必须失败；允许函数内惰性导入时，该函数不得被独立路径调用，并在 D0 建立时登记调用条件。
- 短期再导出只用于 Widgets/测试兼容，必须登记调用方与移除步骤；D7 收口前清零，不能以再导出把混合模块继续留在独立闭包中。

## 阶段 A 公共文案、字段与配置状态

阶段目标是先解除体积小、行为明确的跨视图依赖。A1～A6 按编号执行，每步预计半天。

### A1 迁出测量控制台检查模型

- [x] 完成。
- **修改范围**为 `measurement_console.py`、`quick/measurement_session.py` 和相关 Widgets 页面。
- **执行策略**为将 `CheckState`、`ConsoleCheck`、运行时间文案及 `input_check`、`wiring_check`、`archive_check` 等迁到 `measurement_console_model.py`，一次迁完直接消费者。
- **技术决定**为检查状态和文案保留单一实现，`MeasurementRunConsole` 消费同一检查结果。
- **验收**为两端检查状态及时间格式保持兼容，控制台与三个测量页 UI 用例通过。
- **交付记录（2026-12-11）**：工作树基线为 `main` 未提交改动。
  - 实际文件：新增 `presentation/qt/measurement_console_model.py`；`measurement_console.py` 仅保留 `MeasurementRunConsole`，不再导出模型符号；`presentation/qt/quick/measurement_session.py`、`cable_loss_page.py`、`driver_mapping_page.py`、`amplifier_page.py` 改为直接导入模型；`tests/ui/test_measurement_console_model.py` 新增纯函数直接用例，`test_measurement_console.py` 保留控件用例，三个测量页与 `tests/integration/test_main_window_flow.py` 的 `CheckState` 导入同步迁移。
  - 命令与结果：`tools/run_tests.py --layer ui`（Python 3.11.18）通过，`Ran 1641 tests ... OK`；含 `test_presentation_boundaries`、编译检查与依赖锁检查。
  - 证据位置：`tests/ui/test_measurement_console_model.py`、`tests/ui/test_measurement_console.py`、`tests/ui/test_cable_loss_page.py`、`tests/ui/test_driver_mapping_page.py`、`tests/ui/test_amplifier_page.py`。
  - 剩余差异：无兼容再导出；Quick 不再导入同时承载 `MeasurementRunConsole` 的旧模块。Widgets 宿主仍留在 `measurement_console.py`，按 H2 退役。

### A2 迁出结果来源与快照时间格式化

- [x] 完成。
- **修改范围**为 `load_data_dialog.py`、`configuration_snapshot_dialog.py`、`quick/snapshot.py`、`quick/measurement_session.py` 和测量页。
- **执行策略**为将 `LoadTarget`、来源文案与 tooltip 放入 `load_target_model.py`，快照时间格式公开为 `format_saved_at()` 并放入 `snapshot_display.py`，迁移所有消费者。
- **技术决定**为公共函数维持现有空值、未知时间和旧快照格式处理，QDialog 继续负责弹窗交互。
- **验收**为双端加载提示、取消选择及快照列表相关测试通过；`quick/snapshot.py` 不再为时间格式化导入 `configuration_snapshot_dialog`。
- **交付记录（2026-12-11）**：工作树基线为 `main` 未提交改动（含 A1）。
  - 实际文件：新增 `presentation/qt/load_target_model.py`（`LoadTarget`、`selection_source_text`、`load_tooltip`）与 `presentation/qt/snapshot_display.py`（`format_saved_at`）；`load_data_dialog.py` 只保留 `LoadDataDialog` 与 `choose_load_target` 宿主，`__all__` 不再导出模型符号；`configuration_snapshot_dialog.py` 删除私有 `_format_saved_at` 并改用 `format_saved_at()`；`quick/snapshot.py` 直接导入 `snapshot_display`；`amplifier_page.py`、`driver_mapping_page.py`、`quick/measurement_session.py` 改为直接导入 `load_target_model`；新增 `tests/ui/test_load_target_model.py`、`tests/ui/test_snapshot_display.py` 的纯函数直接用例，`tests/ui/test_load_data_dialog.py` 只保留对话框用例。
  - 命令与结果：`tools/run_tests.py --layer ui`（Python 3.11.18）通过，`Ran 1660 tests ... OK`；含编译检查、依赖锁检查、`test_presentation_boundaries` 等仓库门禁。
  - 证据位置：`tests/ui/test_load_target_model.py`、`tests/ui/test_snapshot_display.py`（含 `quick/snapshot.py` 不再导入快照对话框的断言）、`tests/ui/test_load_data_dialog.py`、`tests/ui/test_configuration_snapshot_dialog.py`、`tests/ui/test_amplifier_page.py`、`tests/ui/test_driver_mapping_page.py`。
  - 剩余差异：无兼容再导出；文案与时间格式逐字保持原样（纯迁移，无绘制、布局或交互变化，未另存截图基线）；`load_data_dialog.py` 仍导入 `LoadTarget` 供对话框校验但不再对外导出；`quick/snapshot.py` 仍保留 `_SnapshotDialog`、`SnapshotPicker`、`request_name` 三个 QWidget/QML 宿主，按 D2f 迁出 `SnapshotList`、`SnapshotName` 后退役。

### A3 迁出接线图构建与尺寸计算

- [x] 完成。
- **修改范围**为 `connection_dialog.py`、`quick/wiring.py`、`quick/wiring_confirmation.py`、`quick/measurement_session.py` 和测量页。
- **执行策略**为将图类型选择、`build_diagram()` 和 `_dialog_size()` 放入 `connection_diagram_model.py`，并将 `_dialog_size()` 公开为 `dialog_size()`；迁移所有绘制调用。
- **技术决定**为沿用 `connection_diagrams.py` 和现有图片资源，尺寸函数成为公共接口，保留缺图诊断与驱放模式选择；Widgets 的 `ConnectionDialog` 宿主继续留在原模块。
- **验收**为查看图和接线确认均可加载，图像缺失及无驱放路径用例通过；Quick 测量会话不再导入 `connection_dialog`。
- **交付记录（2026-12-11）**：工作树基线为 `main` 未提交改动（含 A1、A2）。
  - 实际文件：新增 `presentation/qt/connection_diagram_model.py`（`VIEW_ONLY_DIAGRAM_TYPES`、`cable_loss_path2_diagram_type()`、`build_diagram()` 与公开的 `dialog_size()`，函数体与常量沿用原实现）；`connection_dialog.py` 只保留 `ConnectionDialog` 宿主，从模型导入构建与尺寸，`__all__` 不再导出 `build_diagram`；`quick/wiring.py` 改用 `dialog_size(figure)`，`quick/wiring_confirmation.py`、`quick/measurement_session.py`、`cable_loss_page.py` 的 `build_diagram`/`cable_loss_path2_diagram_type` 导入改指模型；`quick/wiring_confirmation.py` 删除内联宽高比计算，统一调用公共尺寸函数（按原实现保留四舍五入）；新增 `tests/ui/test_connection_diagram_model.py` 覆盖图类型选择、构建失败、尺寸归整/钳制与零宽度保护，`tests/ui/test_connection_dialog.py` 只保留对话框用例并断言尺寸来自公共实现。
  - 命令与结果：`tools/run_tests.py --layer ui`（Python 3.11.18）通过，`Ran 1669 tests ... OK`；含编译检查、依赖锁检查与 `test_presentation_boundaries` 等仓库门禁。
  - 证据位置：`tests/ui/test_connection_diagram_model.py`、`tests/ui/test_connection_dialog.py`、`tests/ui/test_wiring_confirmation.py`、`tests/ui/test_cable_loss_page.py`。
  - 剩余差异：无兼容再导出；`quick/measurement_session.py` 不再导入 `connection_dialog`。Quick 的 `WiringConfirmation` 宿主仍留在本模块（含 `QuickHost`），按 D3 迁出 `render_wiring()`。公共 `dialog_size()` 保留两种取整策略：混合入口确认窗沿用原来的 `round()`，原生对话框与 QML 浮层沿用 `int()` 截断，详见下方审查修正。
- **审查修正（2026-12-11）**：审查发现抽取把混合入口的确认窗高度按截断策略计算，线损路径 1 由抽取前的 920×286 变成 920×285。修正为 `dialog_size(figure, *, round_to_nearest=False)`，`quick/wiring_confirmation.py` 显式传 `round_to_nearest=True`，路径 1 恢复 920×286、路径 2 维持 920×280。诊断日志类别保持 `pa_auto_test.presentation.qt.connection_dialog`（抽取只换实现落点，不改现场排障用的日志类别）。新增回归：`tests/ui/test_wiring_confirmation.py::test_confirmation_window_keeps_the_mixed_host_baseline_size` 断言确认窗尺寸等于公共函数结果并锁基线 286/280，且记录截断策略的 285；`tests/ui/test_connection_diagram_model.py` 覆盖两种取整策略与日志类别；`tests/ui/test_connection_dialog.py` 的尺寸用例改用 `destroy_widgets` 销毁顶层控件。

### A4 迁出测试配置字段描述与范围

- [x] 完成。
- **修改范围**为 `quick/configuration_form.py`、`quick/test_edit_session.py`、`config_page_widgets.py` 及其消费者。
- **执行策略**为将 `TEST_FIELDS`、`SCAN_FIELDS`、功率范围和步长范围放入 `configuration_fields.py`，独立编辑会话改为直接导入。
- **技术决定**为字段描述和输入范围同源，Widgets 字段与 Quick 的 `NumberField` 保留各自输入适配，通过现有表单服务提交配置。
- **验收**为字段文本、边界数值、多段扫描及非法输入测试通过；断言 `quick/test_edit_session` 的导入链不再包含 `config_page_widgets`、`input_controls` 或 `quick/configuration_form`。若保留兼容再导出，在 D0 建立时登记调用方与移除步骤，D7 前删除。
- **交付记录（2026-12-11）**：工作树基线为 `main` 未提交改动（含 A1～A3）。
  - 实际文件：新增 `presentation/qt/configuration_fields.py`（`TEST_FIELDS`、`SCAN_FIELDS`、`POWER_RANGE_DBM`、`POWER_STEP_RANGE_DB`，不依赖 Qt）；`quick/configuration_form.py` 删除本地标签定义，改为从共享模块导入自身校验所需的 `TEST_FIELDS`/`SCAN_FIELDS`；`quick/test_edit_session.py` 改为直接导入共享模块，不再导入 `config_page_widgets` 或 `quick/configuration_form`；`config_page_widgets.py` 移除两个范围常量及对应 `__all__` 条目，保留 `number_field` 等控件工厂；`power_sweep_plan_row.py` 的范围改指共享模块，`number_field` 仍取自 `config_page_widgets`；`tests/ui/test_power_sweep_plan_row.py` 导入同步；新增 `tests/ui/test_configuration_fields.py` 覆盖字段文案与顺序、范围边界、越界拒绝，并用 `presentation.qt` 导入闭包断言独立编辑会话不再到达三个 Widgets/表单模块。
  - 命令与结果：`tools/run_tests.py --layer ui`（Python 3.11.18）通过，`Ran 1678 tests ... OK`；含编译检查、依赖锁检查与 `test_presentation_boundaries` 等仓库门禁。
  - 证据位置：`tests/ui/test_configuration_fields.py`、`tests/ui/test_power_sweep_plan_row.py`、`tests/ui/test_quick_power_scan_edit.py`（多段计划与非法上限沿用现有用例）。
  - 剩余差异：无兼容再导出；Widgets 的 `NumericTextField` 与 Quick 的 `NumberField` 继续各自适配共享范围。字段文字现有两套措辞（报错称呼与表单可见标签），二者都只在 `configuration_fields.py` 定义一次，Widgets 页面与 QML 表单读取同一份可见标签。
- **审查修正（2026-12-11）**：审查发现本次只把字段文字迁给了 Quick 的报错文案，Widgets 测试配置页、功率计划行与 `TestConfigurationForm.qml` 的可见标签仍是各自抄写的字面量，共享模块并未成为“字段描述同源”的实际来源。修正为在 `configuration_fields.py` 增加 `TEST_FIELD_LABELS` / `SCAN_FIELD_LABELS`（与 `TEST_FIELDS` / `SCAN_FIELDS` 同键同序，保留既有“DUT最大输入功率 (dBm)”无空格写法）与 `form_field_labels()`；Widgets 测试页、`power_sweep_plan_row.py` 改为读取可见标签，`TestFormBinding` 与 `TestEditSession` 暴露 `labels` 属性，`TestConfigurationForm.qml` 的十处标签改读 `root.form.labels.*`，静态文字逐字不变。回归：`tests/ui/test_configuration_fields.py` 增加可见标签取值、两套措辞仅一处差异、标签字面量只存在于共享模块、QML 绑定暴露 `labels` 的断言；导入门禁改用 `tests/support/presentation_imports.py` 解析，并覆盖 `from presentation.qt import 子模块` 这类合法写法的解析回归。

### A5 分离电源表单状态与 QWidget 容器

- [x] 完成。
- **修改范围**为 `config_power_section.py`、`quick/power_edit_session.py` 和电源配置页。
- **执行策略**为将 `PowerPlanState`、`PowerFormState`、`_PowerFormState` 及其 `PowerSupplySources` / `PowerSupplyChoices` 等状态辅助迁到 `power_form_state.py`，原文件保留 `PowerFormSection` 适配。
- **技术决定**为沿用 `config_power_assignments.py` 的通道定义，保留整批绑定替换、未解析路由、顺序、间隔及多漏极状态语义。
- **验收**为计划回填、设备重绑、未提交编辑和电源表单状态用例通过，真实重绑接线运行 integration；断言 `quick/power_edit_session` 的导入链不再包含 `config_power_section` 或 `power_card`。若保留兼容再导出，在 D0 建立时登记调用方与移除步骤，D7 前删除。
- **交付记录（2026-12-11）**：工作树基线为 `main` 未提交改动（含 A1～A4）。
  - 实际文件：新增 `presentation/qt/power_form_state.py`（`PowerPlanState`、`_PowerFormState`、`PowerFormState`、`PowerSupplyEntry`、`PowerSupplySources`、`PowerSupplyChoices` 及路由/漏极辅助，不依赖 QWidget）；`config_power_section.py` 只保留 `PowerFormSection` QWidget 容器并从共享模块导入状态基类，`__all__` 不再导出计划或输入类型；新增 `presentation/qt/power_card_model.py` 承接 `VALUE_LIMITS`、`VALUE_DECIMALS`（B1 预定落点），`power_card.py` 改为从该模块导入；`quick/power_edit_session.py` 直接导入 `power_form_state` 与 `config_power_assignments`；`power_configuration_page.py` 的 `PowerSupplySources` / `PowerSupplyChoices` 改指引共享模块；新增 `tests/ui/test_power_form_state.py` 覆盖计划回填、成员/顺序、驱动组失活、设备重绑保留未提交编辑、多漏极与导入闭包，`tests/ui/test_power_form_section.py`、`tests/ui/test_config_power_section.py` 的导入和边界断言同步迁移。
  - 命令与结果：`tools/run_tests.py --layer integration`（Python 3.11.18）通过；仓库门禁 `Ran 175 tests ... OK`、`tests/ui` `Ran 1691 tests ... OK`，integration 各模块（含 `test_quick_configuration_wizard` 的通道计划/漏极共享草稿与 `test_main_window_flow` 的真实重绑接线）全部 `OK`。
  - 证据位置：`tests/ui/test_power_form_state.py`、`tests/ui/test_power_form_section.py`、`tests/ui/test_config_power_section.py`、`tests/ui/test_power_configuration_page.py`、`tests/integration/test_quick_configuration_wizard.py`、`tests/integration/test_main_window_flow.py`。
  - 剩余差异：无兼容再导出；`quick/power_edit_session` 的模块级导入闭包不再到达 `config_power_section` 或 `power_card`。本次为状态层迁移，无绘制、布局或交互变化，未另存截图基线。为避免连锁改动，A5 先按 B1 预定落点把通道数值范围常量移到 `power_card_model.py`，B1 继续迁出其余卡片数据、角色与尺寸；`PowerFormSection` 作为 Widgets 宿主随电源配置页在 H9b 退役；`quick/power_form.py` 仍从 `power_card` 取 `CHANNEL_NAMES`，按 B1/B2 收口。
- **审查修正（2026-12-11）**：交付记录原把 `PowerFormSection` 的退役归到 H2，但 `power_configuration_page.py` 仍创建该容器，退役落点应为 H9b（电源 Widgets 页面），已按计划台账更正。导入门禁与 A4 共用 `tests/support/presentation_imports.py`，删除本步骤内的重复 AST 闭包实现。

### A6 迁出工作台模式文案

- [x] 完成。
- **修改范围**为 `measurement_workspace.py`、`quick/workspace.py`、`workspace_binding.py` 及文案消费者。
- **执行策略**为将 `mode_text()` 放入现有 `workspace_state.py`，迁移导入并检查所有旧调用。
- **技术决定**为模式文案依赖明确的驱放和仿真事实，现有 `WorkspaceRunState` 继续承担运行显示状态。
- **验收**为未选模式、两种驱放模式及仿真标记一致，工作台 UI 用例通过。
- **交付记录（2026-12-11）**：工作树基线为 `main` 未提交改动（含 A1～A5）。
  - 实际文件：`presentation/qt/workspace_state.py` 承接 `mode_text()`、四个模式字面量及 `__all__` 条目，模块仍为纯 Python（不导入 Qt、不导入页面注册表）；`presentation/qt/measurement_workspace.py` 只保留外壳适配，删除文案常量与函数，`__all__` 不再导出 `mode_text`；`main_window.py`、`workspace_binding.py`、`quick/workspace.py` 改为直接导入 `workspace_state.mode_text`，三处旧调用同步迁移；`tests/ui/test_workspace_state.py` 承接模式文案直接用例并新增非 bool 输入的 `TypeError` 用例，`tests/ui/test_measurement_workspace.py` 删除 `ModeTextTests` 与旧导入。
  - 命令与结果：`tools/run_tests.py --layer ui`（Python 3.11.18）通过，`Ran 1692 tests ... OK`；含编译检查、依赖锁检查与 `test_presentation_boundaries`（`workspace_state.py` 仍在纯 Python 模块清单中）。
  - 证据位置：`tests/ui/test_workspace_state.py`、`tests/ui/test_measurement_workspace.py`、`tests/ui/test_workspace_binding.py`、`tests/ui/test_status_realtime.py`（模式徽标主题角色用例）。
  - 剩余差异：无兼容再导出，源码内已无指向 `measurement_workspace.mode_text` 的调用；文案、分支顺序与异常行为逐字保持原样（纯迁移，无绘制、布局或交互变化，未另存截图基线）。`workspace_binding.py` 与 `quick/workspace.py` 仍各自读取驱放与仿真事实后调用同一函数，按 D2b 迁出 `BadgeAdapter` 时复核。

### 阶段 A 出口记录（2026-12-11）

- **迁移体等价**：按 `git show 8142b46` 取出迁移前的 6 个模块，与迁移后的新模块逐定义比较 AST 结构（去掉文档字符串，重命名按公开接口映射），27 个类/函数全部一致，差异为零。
- **几何比对**（同一 Python 3.11.18、离屏 Qt、同一生产装配，抽取前/当前）：

| 宿主 | 线损路径 1 | 线损路径 2 | 驱动映射图 | 功放图 | 组合查看图 |
| --- | --- | --- | --- | --- | --- |
| 原生 `ConnectionDialog` | 920×285 / 920×285 | 920×280 / 920×280 | 920×280 / 920×280 | 920×280 / 920×280 | 920×501 / 920×501 |
| 混合入口 `WiringConfirmation` | 920×286 / 920×286 | 920×280 / 920×280 | — | — | — |

  加载数据对话框与配置快照对话框的尺寸逻辑未参与本次抽取，宽度与尺寸来源保持原状。
- **导入闭包**：`configuration_fields.py`、`load_target_model.py`、`snapshot_display.py`、`power_card_model.py` 登记为无 Qt 表现层模块；新进程导入共享模型、构造 `PowerFormState`、构图并导入两个独立编辑会话后，`QtWidgets`/`QtQuickWidgets`/QtAgg 与 Widgets 宿主均未进入 `sys.modules`。独立生产入口的其余存量依赖按 D0 建立基线、D7 收口，本阶段不扩大范围。
- **命令与结果**：`tools/run_tests.py --layer integration`（Python 3.11.18）通过；仓库门禁 175 项、`tests/ui` 1,710 项、27 个接线模块 501 项全部 `OK`，含锁定 `qmllint --max-warnings 0` 与 QML 发布隔离加载门禁。补入 QML 标签守卫后 `tools/run_tests.py --layer ui` 复跑通过（`Ran 1711 tests ... OK`）。证据文件：`tests/support/presentation_imports.py`、`tests/ui/test_presentation_imports.py`、`tests/ui/test_configuration_fields.py`、`tests/ui/test_wiring_confirmation.py`。
- **记录的偏差**：本次抽取直接发生在未提交工作树上，抽取前未留存像素截图/关键帧。阶段证据改为迁移体 AST 等价、同条件几何比对与 UI/integration 用例；逐页视觉签收仍按 F1～F8 执行，本阶段不以此替代签收。

## 阶段 B 卡片模型、绘制与动画内核

各步预计半天至一天。B1→B2，B3→B4，B8→B9。B5→B6→B7 中 B5 到 B6 主要是 `quick/card_paint_types.py` 的合并顺序，不是语义依赖；单人执行时保持此顺序，多人并行时约定该文件的合并顺序。A 阶段完成后进入本阶段。

### B1 迁出电源卡数据与常量

- [ ] 完成。
- **修改范围**为 `power_card.py`、`quick/power_form.py`、`quick/power_edit_session.py`、`quick/theme.py`。
- **执行策略**为将 `PowerChannelData`、`PowerSupplyCardData`、通道角色、范围和卡片尺寸迁到 `power_card_model.py`，迁移模型消费者。
- **技术决定**为保留数据构造与更新校验、序列化语义和既有两通道呈现约定。
- **验收**为模型、电源卡回填与编辑用例通过，模型模块依赖闭包脱离 QWidget。

### B2 迁出电源卡布局与绘制

- [ ] 完成。
- **修改范围**为 `power_card.py`、`quick/card_paint_types.py` 和电源展开资产消费者。
- **执行策略**为将布局值对象、`power_card_layout()`、`render_power_card()` 及所需绘制函数迁到 `power_card_paint.py`，Widgets 与 Quick 同时改用公共绘制。
- **技术决定**为绘制接口显式接收数据及交互进度，角色滚筒、保护、校准按钮的输入事件继续由视图适配。
- **验收**为静态卡面、滚筒和 Cal. 关键帧保持同源，电源卡 UI 与相关 QML 门禁通过。

### B3 迁出仪器卡片模型、图片与几何

- [ ] 完成。
- **修改范围**为 `device_cards.py`、`card_assets.py`、Quick 发现与排布适配。
- **执行策略**为将 `InstrumentCardData`、行计划、设备码、图片缓存和几何函数迁到 `instrument_card_model.py`，迁移卡片与资产消费者。
- **技术决定**为沿用现有图片解析、去色、状态行高度及卡片行布局，QPixmap 缓存继续由 GUI 线程访问。
- **验收**为仪器卡、真实卡面资产及发现排布几何用例通过，`card_assets.py` 依赖闭包脱离 QWidget。

### B4 迁出发牌与收牌场景

- [ ] 完成。
- **修改范围**为 `card_deal_animation.py`、`quick/card_paint_types.py`、`quick/theme.py`。
- **执行策略**为将 `CardDealItem`、`DealScene` 和发牌、翻牌、收牌时间轴迁到 `card_deal_scene.py`，两个宿主共用场景。
- **技术决定**为继续采用绝对进度计算位姿，保留真实卡面、打断、反向及关闭动效后的终态处理。
- **验收**为起点、中间帧、终点及返回收牌测试通过，场景模块无需 QWidget。

### B5 迁出扫描卡面与等待时间轴

- [ ] 完成。
- **修改范围**为 `scan_card.py`、`quick/card_paint_types.py`、`quick/theme.py` 和发现会话。
- **执行策略**为将等待周期、位姿、卡面、halo 与 sprite 绘制迁到 `scan_card_scene.py`，公开实际被跨模块消费的函数。
- **技术决定**为沿用 `photon_card.py`，等待一整轮策略由发现流程消费统一时间轴，内部辅助继续保持模块私有。
- **验收**为等待牌堆、扫描卡面及关闭动效终态通过，Quick 消除对 `scan_card.py` 私有符号的导入。

### B6 迁出排布格位与卡片变形绘制

- [ ] 完成。
- **修改范围**为 `rack_overview_page.py`、`quick/card_paint_types.py`。
- **执行策略**为迁出 `RackCardEntry`、tile/slot/tray 绘制、矩形插值及完整 `paint_power_morph()` 调用链到 `rack_paint.py`。
- **技术决定**为设备码过渡及字体插值一并迁出，公共函数使用显式数据，两个消费者直接调用公共接口。
- **验收**为 Quick 消除 `_RackBoard` 导入，发现↔排布真实卡面及电源卡变形关键帧通过。

### B7 分离电源展开绘制与覆盖层

- [ ] 完成。
- **修改范围**为 `power_card_morph.py`、Widgets 覆盖层装配与 `quick/card_paint_types.py`。
- **执行策略**为将 `PowerCardMorphItem` 和 `paint_power_card_morph()` 迁到 `power_card_morph_scene.py`，保留 QWidget 覆盖层对公共绘制的适配。
- **技术决定**为复用 B2 卡面渲染，统一格位淡出、卡面展开与画布淡出进度。
- **验收**为排布→电源展开、返回及隐藏时终态通过，公共绘制模块无需加载覆盖层。

### B8 迁出欢迎按钮绘制

- [ ] 完成。
- **修改范围**为 `welcome_page.py`、`quick/mode_button_item.py`、`quick/theme.py`。
- **执行策略**为将欢迎尺寸令牌、按钮几何和 `paint_mode_button()` 迁到 `welcome_paint.py`，双端迁移调用。
- **技术决定**为保留现有字体、背景资源、填充方向和悬停时间轴。
- **验收**为欢迎页静态几何及按钮关键帧通过，Quick 解除欢迎页面模块依赖。

### B9 迁出动作按钮公共参数

- [ ] 完成。
- **修改范围**为 `action_button.py`、`quick/action_pill_item.py`、`quick/theme.py`。
- **执行策略**为将几何、动效常量与共用颜色辅助放入 `action_button_style.py`，迁移跨模块私有名导入。
- **技术决定**为维持两端按钮当前外观，公共颜色辅助采用公开命名，按钮事件留在各自视图。
- **验收**为普通、描边、悬停、按下、禁用按钮测试通过，Quick 对原控件文件的导入清零。

## 阶段 C 设备发现执行与流程

依赖 B3～B5。各步预计半天至一天。

### C1 分离发现 worker 与结果投影

- [ ] 完成。
- **修改范围**为 `instrument_discovery_panel.py`、`quick/discovery.py`、`quick/discovery_session.py`。
- **执行策略**为将 `DiscoveryWorker` 放入 `discovery_worker.py`，扫描模式、设备排序、标签和网段解析放入 `discovery_model.py`，迁移双端消费者。
- **技术决定**为保留 scanner factory 注入、token、取消事件、线程完成信号与释放时机。
- **验收**为扫描成功、失败、取消、旧代次结果和线程关闭用例通过，真实发现装配运行 integration。

### C2 抽出发现流程状态并接入 Widgets

- [ ] 完成。
- **修改范围**为 `instrument_discovery_panel.py` 及新增 `discovery_flow.py`。
- **执行策略**为迁出 `DiscoveryPhase`、转移规则、挂起结果及等待完整周期规则，先替换 Widgets 面板对应状态维护。
- **技术决定**为流程接收扫描和动画完成事件，输出阶段及允许操作，控件布局和动画调度留在面板。
- **验收**为原有状态转移、取消、隐藏、空结果及动画关闭用例通过。

### C3 Quick 接入同一发现流程

- [ ] 完成。
- **修改范围**为 `quick/discovery.py`、`quick/discovery_session.py`、`DeviceDiscovery.qml` 的事件适配。
- **执行策略**为用 C2 流程替换重复的等待与结果落位规则，保留列表模型和 QML 通知适配。
- **技术决定**为扫描代次和当前 worker 身份继续过滤异步结果，页面离开与动效关闭通过显式事件推进终态。
- **验收**为双端同场景的扫描→挂起→发牌→交互、返回及取消行为一致，独立向导 integration 通过。

## 阶段 D 独立 QML 与混合宿主分离

依赖 A～C。D0 在 D1 前执行；D1、D2a～D2f、D3、D3b、D4、D5、D6 完成后由 D7 收口。各步预计半天至一天。

### D0 建立独立路径基线门禁

- [ ] 完成。
- **修改范围**为 `tests/test_presentation_boundaries.py`、测试支持及独立窗口依赖探针。
- **执行策略**为复用现有 AST 导入解析，先登记当前独立 QML 根仍到达的混合控件边作为显式基线；门禁同时检查模块级导入闭包和独立进程 `sys.modules`。函数内惰性导入只在独立路径实际调用时判定，并登记调用条件。每完成一个 D 步骤删除对应基线。
- **技术决定**为基线只减不增；禁止新增指向 QWidget、QQuickWidget、QuickHost 和页面注册/工厂的模块级边。动态装配与 QML 注册由独立进程实际加载验证，静态扫描不作为唯一依据。
- **验收**为门禁可复现当前基线、能捕获新增违规边，且 D1、D2a～D2f、D3、D3b、D4～D6 每步完成后对应基线递减。

### D1 分离阶段条适配器

- [ ] 完成。
- **修改范围**为 `quick/stage_rail.py`、`quick/workspace.py` 及阶段条消费者。
- **执行策略**为将 `StageItem`、`StageRailAdapter`、主题映射放入 `quick/stage_rail_adapter.py`，原模块保留 `QuickStageRail`。
- **技术决定**为 QObject 状态与 QML 绑定复用，QWidget 宿主单独装配。
- **验收**为阶段选择、禁用、状态摘要及动态布局测试通过，独立工作台导入适配器时无需 QuickHost。

### D2a 分离进度适配器

- [ ] 完成。
- **修改范围**为 `quick/workspace_progress.py`、`quick/workspace.py` 与进度组件消费者。
- **执行策略**为迁出 `ProgressAdapter` 到 `quick/workspace_progress_adapter.py`，迁移独立窗口与宿主导入。
- **技术决定**为保留现有 QML 属性与信号，两个入口消费同一进度状态。
- **验收**为运行进度、停止及终态进度测试通过，独立工作台无需加载进度 QWidget 宿主。

### D2b 分离模式徽标适配器

- [ ] 完成。
- **修改范围**为 `quick/workspace_status.py`、`quick/workspace.py` 与徽标消费者。
- **执行策略**为迁出 `BadgeAdapter` 到 `quick/workspace_status_adapter.py`，迁移两端引用。
- **技术决定**为徽标文案继续消费 A6 的公共模式函数，保留 QML 属性协议。
- **验收**为未选模式、两种驱放和仿真徽标测试通过，独立工作台无需加载徽标宿主。

### D2c 分离结果选择适配器

- [ ] 完成。
- **修改范围**为 `quick/stage_result_picker.py`、`quick/workspace.py` 与结果选择消费者。
- **执行策略**为迁出 `PickerAdapter` 到 `quick/stage_result_picker_adapter.py`，Widgets 宿主显式引用该适配器。
- **技术决定**为保留选择完成、取消和文件列表协议，运行身份复核继续由结果交接逻辑执行。
- **验收**为选择完成、取消、迟到选择和换运行用例通过，独立工作台无需加载选择器宿主。

### D2d 分离状态行适配器

- [ ] 完成。
- **修改范围**为 `quick/status_line.py`、`presentation/qt/status_panel.py`、`quick/workspace.py` 与状态行消费者。
- **执行策略**为迁出 `StatusAdapter` 到 `quick/status_line_adapter.py`，`StatusPanel`、`StatusSlot` 等 QWidget 宿主留在各自原模块并显式引用适配器；迁移独立窗口与 Widgets 装配。
- **技术决定**为保留状态文本、历史 tooltip、消息上限和 QML 属性协议，适配器不依赖 QFrame 或 QuickHost。
- **验收**为状态文本、tooltip、消息列表、清空和尺寸相关测试通过，独立工作台导入状态行适配器时无需加载 `QFrame` 或 QuickHost。

### D2e 分离测量控制适配器

- [ ] 完成。
- **修改范围**为 `quick/measurement_controls.py`、`quick/measurement_session.py` 与 Widgets 测量页。
- **执行策略**为迁出 `ControlAdapter`、状态文案映射到 `quick/measurement_controls_adapter.py`，`QuickMeasurementControls`、`_QuickActionProxy` 留在原模块；Quick 会话改为直接导入适配器。
- **技术决定**为保留 `MeasurementControlPresenter` 的快照规则、按钮可用性与确认文案，宿主只负责加载 QML 与转发动作。
- **验收**为启动/停止/加载/接线按钮状态、控件文案和动作转发测试通过，独立工作台无需加载测量控制 QWidget 宿主。

### D2f 分离配置快照适配器

- [ ] 完成。
- **修改范围**为 `quick/snapshot.py`、`quick/configuration_window.py` 与 Widgets 快照动作。
- **执行策略**为迁出 `SnapshotList`、`SnapshotName` 到 `quick/snapshot_adapters.py`，保留 `_SnapshotDialog`、`SnapshotPicker`、`request_name()` 作为 Widgets 宿主；A2 的 `format_saved_at()` 继续由适配器消费。
- **技术决定**为保留快照列表、刷新、选择、命名和取消协议，独立窗口只使用纯适配器。
- **验收**为快照列表、刷新、选择取消、命名提交及配置往返测试通过，独立工作台不再加载 `_SnapshotDialog`。

### D3 分离接线图渲染与对话框宿主

- [ ] 完成。
- **修改范围**为 `quick/wiring_confirmation.py`、`quick/wiring.py`。
- **执行策略**为将 `render_wiring()` 放入 `quick/wiring_render.py`，复用 A3 的图构建，独立 `Wiring` 改为直接消费。
- **技术决定**为渲染输出沿用 Agg 图像与错误结果，QDialog 和遮罩浮层各自消费同一渲染结果。
- **验收**为图像就绪后确认、旧 revision 拒绝、缺图和取消用例通过。

### D3b 分离线损统计模型与监控控件

- [ ] 完成。
- **修改范围**为 `cable_loss_monitor.py`、`cable_loss_projection.py`、新增 `cable_loss_stats.py` 及线损页消费者。
- **执行策略**为将 `CableLossStats` 与统计格式化等纯计算迁到 `cable_loss_stats.py`，`CableLossProjection` 改为直接导入统计模型，`CableLossMonitor` 与 `_CableStatCell` 留在原文件。
- **技术决定**为保持统计口径、空值处理和显示格式不变，监控控件只消费统计快照，不再被投影模块反向依赖。
- **验收**为线损统计、来源清理、实时与正式结果合并且相关 UI 用例通过，`cable_loss_projection.py` 的依赖闭包脱离 QWidget。

### D4 分离 PlotFigure 与 QtAgg 控件

- [ ] 完成。
- **修改范围**为 `realtime_plot.py`、Quick 测量及历史图表消费者。
- **执行策略**为将 `PlotFigure`、面板规格、目标带及公共数值绘制辅助迁到 `plot_figure.py`，原文件保留 `RealTimePlotWidget` 和 QtAgg canvas。
- **技术决定**为保留现有画布创建钩子、曲线与坐标轴计算，Agg 与 QtAgg 使用同一绘图内核。
- **验收**为目标带、频率导航、历史曲线值及四图刷新测试通过，绘图内核导入链脱离 QtAgg 和 QWidget。

### D5 分离 QuickPlot 与 QuickPlotWidget

- [ ] 完成。
- **修改范围**为 `quick/plot.py`、Widgets 图表装配与图像消费者。
- **执行策略**为保留 `QuickPlot`、`_AggPlot`、`FrameProvider`、`agg_image()` 的无宿主实现，将 `QuickPlotWidget` 迁到 `quick/plot_widget.py`。
- **技术决定**为独立窗口保留 image provider 归属、绘制节流与退出时定时器收尾，混合窗口显式导入新宿主文件。
- **验收**为图表显示、尺寸与 DPR 变化、隐藏刷新及关闭测试通过，独立窗口装配运行 integration。

### D6 分离控制器绑定与页面注册表

- [ ] 完成。
- **修改范围**为 `pages.py`、Quick 测量会话和 Widgets 页面。
- **执行策略**为将 `PageControllerBindingMixin` 迁到 `controller_binding.py`，迁移全部消费者，页面注册表继续负责 Widgets 工厂。
- **技术决定**为保留绑定、断连、关闭和迟到信号过滤协议，使共享绑定无需导入页面注册与工厂。
- **验收**为 controller 重绑、页面关闭及旧信号测试通过，独立生产路径解除页面注册表依赖。

### D7 收口共享内核与生产导入闭包门禁

- [ ] 完成。
- **修改范围**为 `tests/test_presentation_boundaries.py`、测试支持及独立窗口依赖探针。
- **执行策略**为在 D0 基线上删除所有已知违规边，检查迁出模块及独立 QML 根的模块级依赖闭包，覆盖相对导入、已登记的函数内惰性导入、已知动态装配；用独立进程实际装配并检查 `sys.modules`。
- **技术决定**为约束共享模块依赖和实际到达的宿主实现，显式 QWidget 宿主的依赖只限其自身装配路径。函数内惰性导入只有在独立路径实际调用时才计入闭包，其余登记调用条件。QML 注册类型文件随实际接口变化同步更新。
- **验收**为 D0 基线清零，独立生产路径的模块级与运行时闭包均不再到达 QWidget、QQuickWidget、QuickHost 或页面注册/工厂，门禁能捕获重新引入的违规边，完整 integration 与发布加载门禁通过。

## 阶段 E 双端测量页面会话收敛

依赖 D7。各步预计半天至一天，E1→E2→E3→E4 后逐页迁移。采用现有页面测试和独立窗口集成测试作为行为基线，对共享规则补齐有针对性的回归场景。E3、E4、E9、E10 工作量较大，执行时可直接按“共享规则”与“单端接入”拆成子步骤。

### E1 定义页面会话状态与行为对照

- [ ] 完成。
- **修改范围**为新增 `measurement_page_session.py`、新增 `quick/measurement_session_adapter.py`、现有测量页面与测试 fixture。
- **执行策略**为明确空闲、待确认、提交中、运行、待路径 2、停止及关闭状态，列出双端事件输入和可观察输出，先提供最小状态对象；同时确定三层边界：共享会话负责状态/事件，Quick 适配器负责 QML 属性，Widgets 与 Quick 视图只保留表格、读数、图表和弹窗绑定。
- **技术决定**为复用现有 `MeasurementViewState`、`MeasurementKind`、`MeasurementStatus`、`StartMeasurementRequest` 及其生命周期转换，不另建平行的状态枚举。`presentation/qt/measurement_session.py` 继续作为运行上下文查询门面；该门面不拥有运行、端口或 worker，运行事实以 controller 状态为准。共享会话不直接暴露 QML 协议，`ArchivalPageMixin` 的纯状态部分可复用，提示条等 QWidget 装配留在视图侧。
- **验收**为同场景对照覆盖启动拒绝、确认失效、同步首点、终态、模式切换和结果清理，状态对象无需页面实例；三层边界有明确接口与测试，Quick 适配器可用同一事件序列和 Widgets 适配器比较启动提交、停止次数、结果快照与归档事实。若共享会话必须了解页面专属 UI 才能成立，记录后改为“共享核心 + 每页策略”，不得强行合并成单一全知对象。

### E2 统一校准选择及启动输入快照

- [ ] 完成。
- **修改范围**为 Widgets 驱动映射/功放页及 Quick `CalibratedSession`。
- **执行策略**为提取校准选择状态，集中生成路径、digest、必需输入提示与加载目标，双端改为读取该状态。
- **技术决定**为无驱放保留既有映射选择，生成本次启动请求时省略该输入，文件兼容及内容复核仍通过现有应用服务。
- **验收**为模式来回切换、选择取消、来源显示与 digest 传递一致，现有存量选择语义通过。

### E3 统一启动确认的有效性检查

- [ ] 完成。
- **修改范围**为共享页面会话、Quick `_confirm_start()` 及 Widgets 线损确认逻辑。
- **执行策略**为共享确认令牌，记录 controller、运行身份与原始请求，确认返回后统一重做 preflight 并核对身份。
- **技术决定**为会话接收异步确认结果，视图处理弹窗。关闭、换运行、换 controller 和请求变化使旧确认失效。
- **验收**为迟到确认、重复确认、换 controller、关窗和资格变化均无法错误启动。

### E4 统一启动提交与同步事件暂存

- [ ] 完成。
- **修改范围**为共享页面会话、Quick `_launch()` 与 Widgets `_launch_replacing_results()`。
- **执行策略**为将提交、事件暂存、接受后清理及事件重放收敛成公共操作，先接入双端线损。
- **技术决定**为启动被接受后替换旧结果，启动拒绝保留已有显示，错误反馈仍送达。事件按原顺序消费，归档终态和首点均纳入暂存协议。
- **验收**为同步首点、同步完成、同步错误、归档及启动拒绝场景通过，旧结果与归档状态一致。

### E5 统一线损路径 2 与退出确认交接

- [ ] 完成。
- **修改范围**为 `CableLossPage`、`CableLossSession`、窗口退出确认适配。
- **执行策略**为共享待继续状态、worker/run 身份和取消收尾，窗口将退出确认、取消退出和关闭事件交给会话。
- **技术决定**为原 worker 与原运行匹配才允许继续，拒绝或继续失败时请求停止，退出确认优先显示并可恢复暂缓接线。
- **验收**为双端路径 2 接受、拒绝、换 worker、退出取消与迟到结果用例通过，接线 integration 通过。

### E6 驱动映射页接入共享启动会话

- [ ] 完成。
- **修改范围**为 `driver_mapping_page.py`、`DriverMappingSession`。
- **执行策略**为迁移启动门禁、接线确认、提交和停止编排，删除已替代的页面状态分支。
- **技术决定**为沿用 facade 忙碌判断及校准输入快照，启动拒绝时保留旧结果，QDialog 的返回通过统一确认接口进入会话。
- **验收**为缺校准、忙碌、确认取消、启动拒绝与同步结果双端一致，驱动映射 UI 和 integration 通过。

### E7 功放页接入共享启动会话

- [ ] 完成。
- **修改范围**为 `amplifier_page.py`、`AmplifierSession`、恢复进度适配。
- **执行策略**为迁移模式检查、确认、提交和停止，恢复事件通过共享会话核对所属阶段及运行后交给现有恢复窗口。
- **技术决定**为继续使用 `RecoveryProgressWindow` 的销毁及弱引用协议，启动快照冻结本次有效校准输入。
- **验收**为两种驱放模式、恢复失败后重试、关窗和迟到恢复事件通过，功放接线 integration 通过。

### E8 统一线损结果状态与刷新时机

- [ ] 完成。
- **修改范围**为 `CableLossPage`、`CableLossSession`、`CableLossProjection` 消费逻辑。
- **执行策略**为共享投影所有权、来源、最新/浏览频点以及清空、加载和 flush 操作，视图消费快照。
- **技术决定**为继续用 `CableLossProjection` 存储，终态与路径 2 前 flush，非法载入保留原显示。
- **验收**为实时与正式结果合并、统计、来源清理、浏览跟随和停止收尾一致。

### E9 统一驱动映射结果投影与缓冲

- [ ] 完成。
- **修改范围**为 Widgets 驱动映射结果处理、Quick `CalibratedSession` 和公共结果投影。
- **执行策略**为抽出驱动映射 DTO/存量页面结果的归一化，统一缓冲与浏览状态，双端仅保留表格、读数和图表绑定。
- **技术决定**为核对并保留 `DriverMappingPageResultState` 的实际存量调用，正式结果与实时点合并需要验证幂等性，避免重复追加功率点。
- **验收**为旧输入、正式 DTO、无效行、重复结果事件和用户浏览状态通过。

### E10 统一功放结果、目标带与终态收尾

- [ ] 完成。
- **修改范围**为 Widgets 功放页、Quick `AmplifierSession`、公共缓冲及归档适配。
- **执行策略**为迁移功放缓存、目标带、频点浏览及清理流程，统一停止、失败、完成前的刷新与归档交接。
- **技术决定**为复用 `RealtimeMeasurementBuffer`、`compression_target_bands()` 和 `ArchivalPageMixin`，刷新计时与视图绘制由适配器负责，结果生命周期由会话负责。
- **验收**为部分结果、失败、正常完成、目标带、重置与恢复窗口收尾通过。

### E11 双端页面会话一致性收口

- [ ] 完成。
- **修改范围**为三个测量页面、Quick 会话及共用行为测试。
- **执行策略**为用同一事件序列分别驱动双端适配，比较启动提交、停止次数、结果快照、校准来源与归档事实，移除已无调用方的重复编排。
- **技术决定**为每个运行只由当前会话消费其事件，保留 PG-03 已建立的线程终止与关闭链。
- **验收**为同场景对照、全部测量 UI 与 integration 通过，剩余差异逐项写入视觉阶段记录。

## 阶段 F 逐页视觉与交互签收

依赖 E11。对应原计划 G1～G5。每个步骤预计半天至一天，若一个页面差异较多，按静态、状态交互、动效证据拆成子步骤。

共同条件采用 1280×820 逻辑像素、96 DPI、Microsoft YaHei UI 和内置 Mock。几何容差及状态、动效门槛以短路线图为准。已有欢迎、发现和排布签收在前述重构影响范围内补做回归，发现动效在 F4 补齐。

### F1 电源配置页签收

- [ ] 完成。
- **修改范围**为 `PowerConfigurationForm.qml`、`PowerSupplyCard.qml` 及电源适配。
- **执行策略**为先采集空态、绑定、无驱放和只读四态，按差异修正标题、卡片墙、计划区和动作区，再补角色滚筒、Cal. 与展开关键帧。
- **技术决定**为使用 B 阶段同源模型与绘制，交互提交沿用共享编辑服务。
- **验收**为状态与关键矩形达标，证据登记到 `qml-widget-baseline/phase-1-power/`，对应 UI/integration 与 QML 门禁通过。

### F2 测试配置页签收

- [ ] 完成。
- **修改范围**为 `TestConfigurationPage.qml`、`TestConfigurationForm.qml` 及测试编辑会话。
- **执行策略**为覆盖默认、无驱放、多段扫描、非法输入、冻结只读，逐项处理布局和焦点、导航、提交差异。
- **技术决定**为两端消费相同字段和校验结果，错误状态与用户输入保留规则纳入对照。
- **验收**为证据登记到 `phase-1-test-configuration/`，配置往返、连接取消与相关门禁通过。

### F3 历史结果页签收

- [ ] 完成。
- **修改范围**为 `HistoryWorkspace.qml`、`HistoryResults.qml`、`history_session.py`。
- **执行策略**为覆盖空态、已加载、忙碌、报告缺失，核对文件名、动作区、频点与曲线及切页后的浏览状态。
- **技术决定**为继续共用 `HistoryViewModel` 和 `BackgroundTaskRunner`，按当前已加载结果处理报告和导出。
- **验收**为证据登记到 `phase-1-history/`，历史读取、取消、服务切换、报告和导出用例通过。

### F4 发现页动效证据补齐

- [ ] 完成。
- **修改范围**为发现页证据记录及必要的采集 fixture。
- **执行策略**为复核已有本地关键帧的提交、状态和哈希，可追溯时登记，无法复现的部分重新采集发牌、收牌、翻牌及发现↔排布往返。
- **技术决定**为按现有资源归档策略保存证据位置、哈希和关键小图，记录取帧时刻、反向和动效关闭行为。
- **验收**为 `phase-1-discovery/` 记录可复现，相关清单哈希与实际资产一致。

### F5 收口测量公共接线浮层

- [ ] 完成。
- **修改范围**为 `MeasurementDialogs.qml`、`WiringConfirmation.qml`、`quick/wiring.py`、`quick/wiring_render.py`。
- **执行策略**为对照原生对话框的可见信息、确认/取消、键盘焦点和背景操作限制，逐项修正遮罩浮层。
- **技术决定**为沿用独立 QML 浮层承载，窗口级模态语义通过输入阻断、焦点及退出确认优先级实现，原生外框差异在验收中明确记录。
- **验收**为查看与确认语义一致，焦点恢复、Esc、图未就绪和退出冲突用例通过，公共浮层证据补入测量页记录。

### F6 线损页面签收

- [ ] 完成。
- **修改范围**为线损结果、控制台、路径 2 浮层和刷新绑定。
- **执行策略**为补采开始、首点、路径切换、停止及结果加载状态，核对读数和中间帧。
- **技术决定**为以共享会话快照作为同一采样时刻的业务事实，图表帧与文本帧记录各自渲染条件。
- **验收**为线损单页满足静态、交互和动效门槛，`phase-1-cable-loss/` 更新签收记录。

### F7 驱动映射页面签收

- [ ] 完成。
- **修改范围**为驱动映射结果、加载提示及接线浮层。
- **执行策略**为补齐校准选择、查看接线图、测量读数、浏览与切页中间帧。
- **技术决定**为查看接线图只表达查看意图，启动确认使用独立确认操作，双端按钮语义进入回归。
- **验收**为 `phase-1-driver-mapping/` 的语义差异和中间帧差异收口，单页门槛通过。

### F8 功放页面签收

- [ ] 完成。
- **修改范围**为功放结果、模式适配、目标带及恢复窗口联动。
- **执行策略**为覆盖两种驱放模式、运行、停止、恢复中与归档终态，补齐读数与切页关键帧。
- **技术决定**为模式和校准事实来自共享会话，目标带沿用绘图内核，恢复窗口遵循现有生命周期协议。
- **验收**为 `phase-1-amplifier/` 单页门槛通过，三个测量页及先前已签收页面的受影响项全部收口。

## 阶段 G 完整路径、默认入口与观察

依赖 F1～F8。对应原计划 H1～H3、I1。

### G1 完整 Mock 路径验证，无驱放

- [ ] 完成。预计半天。
- **修改范围**为独立生产入口集成场景与运行记录。
- **执行策略**为从干净入口完成配置开始/载入、绑定、排布、电源、测试配置、线损、功放、历史、正常关闭，核对归档和退出码。
- **技术决定**为使用本地隔离 fixture 和 bundled Mock，沿用旧配置和运行目录兼容用例。
- **验收**为结果、报告、历史和清理记录一致，独立窗口 integration 通过。

### G2 完整 Mock 路径验证，有驱放

- [ ] 完成。预计半天。
- **修改范围**为有驱放完整场景与阶段结果交接。
- **执行策略**为走完配置到线损、驱动映射、功放及历史，核对校准来源、配置往返与正常关闭。
- **技术决定**为保留来源 digest 和运行归档身份，显式验证阶段资格与校准数据消费。
- **验收**为完整路径和归档产物一致，接线 integration 通过。

### G3 复测原生另存取消与关闭

- [ ] 完成。预计半天。
- **修改范围**为 `HistoryWorkspace.qml` 的文件对话框与引擎退出链。
- **执行策略**为在当前工作站复现另存取消后关闭、另存完成后关闭和重复打开取消，采集退出码及必要日志，出现崩溃时先定位最小调用链再修复。
- **技术决定**为保留窗口弱引用、引擎公开销毁和业务安全停机顺序，修复以可复现用例约束。
- **验收**为计划记录中的原生访问冲突复测通过，历史窗口停机测试通过。修复超过一天时单列 G3 子步骤。

### G4 切换前验证与回退记录

- [ ] 完成。预计半天。
- **修改范围**为当前版本验收记录及发布门禁。
- **执行策略**为核对逐页签收，运行全量离线、锁定 QML 门禁、发布隔离加载、启动检查和配置校验，记录恢复 Widgets 默认入口的提交与操作。
- **技术决定**为使用本次版本实际结果作为切换依据，发布探针同时验证独立与混合窗口的可用性。
- **验收**为所有切换门槛通过，恢复方法可执行，问题清单无阻断项。

### G5 独立提交默认入口切换

- [ ] 完成。预计半天。
- **修改范围**为 `launcher.py`、`launch_qml.py`、启动测试、发布加载门禁和帮助文档。
- **执行策略**为默认启动独立 QML，`--widgets` 保留回退，`--quick-preview` 继续显式选择同一 QML 入口并更新帮助语义。
- **技术决定**为保留互斥参数规则，默认分支直接加载 QML 装配，QML 启动失败明确返回错误。默认与两个显式入口均有实际加载验证。
- **验收**为入口测试、发布加载、全量离线及启动检查通过，提交范围限于入口切换及配套验证。

### G6 实际使用观察与问题收口

- [ ] 完成。观察期不少于 1～2 周，问题整理预计半天。
- **修改范围**为观察记录与实际复现的问题。
- **执行策略**为记录默认入口的配置、测量、历史、原生对话框和关闭使用情况，阻断问题修复后复验，必要时按 G4 记录恢复默认入口。观察期至少覆盖 10 次完整 Mock 路径或等价的真实使用覆盖；真实仪器使用仅作人工观察，遵守硬件冒烟门禁，不纳入自动化测试。
- **技术决定**为观察结束依据实际使用覆盖和问题关闭情况，记录版本、覆盖场景、运行次数、剩余问题与进入退役的结论；阻断级问题为零，非阻断问题有明确处置计划。
- **验收**为观察记录完整且无未解决阻断项，观察时长/运行次数达到上述最低门槛，Widgets 回退用途结束的决定可追溯。

## 阶段 H Widgets 分批退役

依赖 G6。对应原计划 I2～I5，并显式覆盖历史结果页。

每批预计半天至一天。每批执行生产装配、动态工厂、测试和资源引用搜索，先将行为覆盖迁到共享内核或 QML 入口，再删除无调用方代码。使用内部测试工厂迁移既有覆盖时，在该批交付记录登记其用途，H11 完成删除。

每批结束验证对应 QML 页面与完整 Mock 路径。纯视图删除使用 UI 范围，真实装配及完整路径使用 integration，入口、发布或跨层改动使用全量离线范围。测量三页、配置向导页可按页面族合并完整路径验证：族内每批仍跑对应 UI/integration，族末跑一次完整路径；最后一批与发布前不得省略全量验证。

### H1 结束 Widgets 回退并拆开退役测试入口

- [ ] 完成。
- **修改范围**为 `launcher.py`、启动及发布测试、基线采集工具的 Widgets 装配调用。
- **执行策略**为在观察通过后单独结束 `--widgets` 回退，参数保留明确的退役提示与非零退出码。旧窗口仅为后续逐批迁移测试和基线复核提供内部工厂。
- **技术决定**为先解除生产回退对所有旧页面的整体依赖，随后才允许删页。证据保留基准版本，旧版窗口可按归档提交复现。
- **验收**为默认及显式 QML 入口通过，旧参数行为明确，发布门禁转向 QML 生产入口，配套工具与测试可执行。

### H2 退役失去调用方的阶段条、进度、状态与对话框宿主

- [ ] 完成。
- **修改范围**为 `QuickStageRail`、进度、徽标、状态行、测量控制及快照对话框的 QWidget 宿主、旧状态视图。
- **执行策略**为逐个核对引用，先删除已经无调用方的宿主，仍被后续测试装配使用的组件登记到其最后一个页面退役步骤。
- **技术决定**为保留 D 阶段适配器与 QML 组件，组件是否删除以实际调用链为依据。
- **验收**为独立工作台阶段、进度和状态行为通过，残留宿主均有明确的最后调用方和删除步骤。

### H3 退役线损 Widgets 页面

- [ ] 完成。
- **修改范围**为 `cable_loss_page.py`、对应页面工厂及旧窗口测试装配。
- **执行策略**为迁移残留页面行为断言，解除注册和测试引用后删除视图专属代码，接线 QWidget 宿主随最后调用方清理。
- **技术决定**为保留共享线损会话、投影与接线图模型，旧测试按同一用户行为验证 QML 或共享会话。
- **验收**为路径 1/2、取消、迟到确认、结果保留和完整 Mock 路径通过。

### H4 退役驱动映射 Widgets 页面

- [ ] 完成。
- **修改范围**为 `driver_mapping_page.py`、注册工厂及页面测试。
- **执行策略**为迁移校准加载、启动及浏览断言后删除 Widgets 页面，清理该页独占资源。
- **技术决定**为存量输入兼容继续由共享投影覆盖，页面删除后仍有对应回归用例。
- **验收**为驱动映射及有驱放完整 Mock 路径通过，页面引用清零。

### H5 退役功放 Widgets 页面

- [ ] 完成。
- **修改范围**为 `amplifier_page.py`、页面工厂和旧页面恢复适配。
- **执行策略**为迁移模式、恢复进度及终态测试，删除页面和其最后使用的专属读数控件。
- **技术决定**为保留共享会话和 `RecoveryProgressWindow`，关窗等待及失败重试覆盖延续到独立窗口。
- **验收**为两模式、停止、恢复及完整 Mock 路径通过。

### H6 退役历史结果 Widgets 页面

- [ ] 完成。
- **修改范围**为 `visualization_page.py`、历史 QWidget 对话框及专属动作宿主。
- **执行策略**为迁移报告、导出目的地、载入失败保留结果、后台关闭等断言，解除旧页面和弹窗装配后删除。
- **技术决定**为保留 `HistoryViewModel`、后台任务和导出服务，原生文件对话框验证继续覆盖独立 QML。
- **验收**为历史隔离、报告、导出与关闭用例及完整 Mock 路径通过。

### H7 退役欢迎 Widgets 页面

- [ ] 完成。
- **修改范围**为 `welcome_page.py`、`ModeChoiceButton` 与旧窗口欢迎装配。
- **执行策略**为将模式选择、键盘和配置载入覆盖迁到 QML，删除页面和专属按钮控件。
- **技术决定**为保留 `welcome_paint.py`、图片与共享模式编辑接口，核对 `apply_test_mode` 的最后消费者后再处理。
- **验收**为欢迎导航、两模式和完整 Mock 路径通过，欢迎模块残留辅助有明确公共落点。

### H8a 退役仪器配置 Widgets 页面

- [ ] 完成。
- **修改范围**为 `instrument_setup_page.py`、页面注册和配置交接测试。
- **执行策略**为迁移绑定、选择、前后导航与状态交接覆盖，解除页面装配后删除该视图。
- **技术决定**为继续通过现有配置会话及设备绑定服务处理选择，发现面板测试在 H8b 迁移。
- **验收**为绑定写入、绑定拒绝、模式切换、导航和完整 Mock 路径通过。

### H8b 退役发现 Widgets 面板

- [ ] 完成。依赖 H8a。
- **修改范围**为 `InstrumentDiscoveryPanel`、发现专属布局和旧卡片控件。
- **执行策略**为迁移扫描、取消、关闭和卡片交互测试后删除面板，清理已失去消费者的控件实现。
- **技术决定**为保留 C 阶段 worker、发现流程和设备绑定服务，扫描真实线程退出协议继续覆盖。
- **验收**为发现、旧代次结果、关闭扫描及完整 Mock 路径通过，面板引用清零。

### H9a 退役排布 Widgets 页面

- [ ] 完成。
- **修改范围**为 `rack_overview_page.py`、旧页面注册与专属过渡覆盖层。
- **执行策略**为迁移点选、拖动、键盘、只读和往返动画覆盖，解除页面注册后删除旧视图。
- **技术决定**为保留公共架位规则、卡片绘制和变形场景，旧覆盖层按最后调用方清理。
- **验收**为排布、卡片往返、动效关闭及完整 Mock 路径通过。

### H9b 退役电源 Widgets 页面

- [ ] 完成。依赖 H9a。
- **修改范围**为 `power_configuration_page.py`、电源卡墙、`PowerFormSection` 与专属输入控件。
- **执行策略**为迁移卡面编辑、设备重绑、计划回填与保存覆盖，删除页面及已无调用方的控件。
- **技术决定**为保留公共电源卡模型、绘制和计划状态，配置编辑沿用公共表单适配。
- **验收**为重绑、计划保存、无驱放、只读及完整 Mock 路径通过。

### H10 退役测试配置 Widgets 页面

- [ ] 完成。
- **修改范围**为 `test_configuration_page.py`、旧表单绑定及专属输入控件。
- **执行策略**为迁移配置往返、只读、连接交接与清理失败覆盖，删除页面和 `quick/configuration_form.py` 的混合宿主绑定部分。
- **技术决定**为保留共享字段描述、编辑状态、表单适配及最终化事务，输入辅助按实际剩余调用方处理。
- **验收**为旧配置、多段扫描、非法输入、连接取消、失败重试与完整 Mock 路径通过。

### H11 清理混合窗口、注册表与剩余宿主

- [ ] 完成。
- **修改范围**为 `main_window.py`、`pages.py` 中的 Widgets 注册、`QuickHost`、旧工作台和剩余宿主。
- **执行策略**为确认 D6 的公共绑定迁移已完成，删除旧窗口和注册工厂，逐项清理 H2 登记的最后引用、D2d～D2f 拆出的状态行/测量控制/快照宿主及退役期间的内部测试工厂。
- **技术决定**为现有控制器绑定的断连、弱引用和关闭协议延续到新落点，Agg 图表、适配器、资源注册及报表继续由 QML 装配使用。
- **验收**为旧装配与 QuickHost 生产和测试引用清零，历史基准采集工具按归档版本复现或更新为当前 QML 采集，完整路径和发布门禁通过。

### H12 最终边界、资源与兼容性收口

- [ ] 完成。
- **修改范围**为架构门禁、发布清单、启动帮助、资源声明和三份 PG-05 相关文档。
- **执行策略**为核对页面登记、`PageContext` 和旧入口基线，删除随退役失效的登记并保留替代行为覆盖。核对 `release_manifest.py` 的目录式发布范围和实际产物，清除确无消费者的资源。明确 `--widgets` 的最终语义：永久删除并保留错误提示，或仅保留隐藏的内部测试参数；同步帮助文字、启动测试和文档。
- **技术决定**为以实际调用和打包结果决定清理范围，旧配置、运行目录、历史结果、报告及导出格式继续经过兼容用例验证。
- **验收**为全量离线、QML 发布隔离加载、两模式完整 Mock 路径、`launcher.py --check` 和 `--validate-config` 通过，`--widgets` 最终行为与帮助一致，技术债报告及原 G/H/I 状态依据证据更新。

## 阶段出口与执行记录

阶段 A～D 完成后，共享实现与独立生产路径的模块级/运行时导入闭包通过门禁，D0 基线清零，不再到达 QWidget、QQuickWidget、QuickHost 或页面注册/工厂。阶段 E 完成后，两端由同一页面会话规则驱动。阶段 F 完成后，各生产页面均有逐页签收证据。阶段 G 完成后，默认入口及观察结论具备可追溯记录。阶段 H 完成后，Widgets 视图、混合宿主与旧装配退役，兼容性和生产路径通过最终验收。

执行者在每个已完成步骤下追加实际交付记录，至少包括提交或工作树基线、实际文件、命令与结果、证据位置、剩余问题。步骤拆分或调整落点时记录原因及后继步骤，继续保留原有验收条件。
