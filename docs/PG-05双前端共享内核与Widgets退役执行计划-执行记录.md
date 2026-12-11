# 执行记录

用法：复制为 `docs/<计划名>-执行记录.md`，与计划同目录。只追加，不改写历史。

- 计划文档只写计划与修订；事实、证据、偏差写在本文件。
- 由 `执行提示词.md` 在每步审查后写入。
- 更正历史条目时新增“更正”行并指向原编号，不删除原文。

## 步骤记录

### B1 · 迁出电源卡数据与常量

- 基线 commit：`1c7a417`（HEAD，审查范围为 HEAD → 工作树 diff）。
- 实际修改文件：
  - `presentation/qt/power_card.py`：删除已迁常量、两个数据类与两个私有校验辅助；改为从 `power_card_model` 导入并保留 Widgets/测试兼容再导出（注释与 `# noqa: F401` 标注 H9b 清零）；`POWER_CARD_SIZE`（`QSize`）与布局/绘制代码留在本模块给 B2。
  - `presentation/qt/power_card_model.py`：接收 `CHANNEL_NAMES`、`CHANNEL_MODES`、`CHANNEL_MODE_LABELS`、`VALUE_KINDS`、`PROTECTION_KINDS`、`POWER_CARD_WIDTH`、`POWER_CARD_HEIGHT`、`POWER_CARD_RADIUS`、`PowerChannelData`、`PowerSupplyCardData`、`_finite_non_negative`、`_power_delay`；仍只导入纯 Python 依赖（`math`、`dataclasses`、`application.dto.amplifier_inputs`），A5 的 `VALUE_LIMITS`/`VALUE_DECIMALS` 未重复迁移。
  - `presentation/qt/quick/power_form.py`：`CHANNEL_NAMES` 改从 `..power_card_model` 导入。
  - `presentation/qt/quick/theme.py`：`POWER_CARD_HEIGHT`/`POWER_CARD_RADIUS`/`POWER_CARD_WIDTH` 改从 `..power_card_model` 导入，同源注释同步。
  - `presentation/qt/quick/card_paint_types.py`：`PowerChannelData`/`PowerSupplyCardData` 改从 `..power_card_model` 导入，`render_power_card` 仍来自 `..power_card`（绘制属 B2）。
  - 新增 `tests/ui/test_power_card_model.py`：21 个直接用例（常量、通道快照校验与更新、卡片规整与更新、子进程 Qt-free 探针）。
  - `presentation/qt/quick/power_edit_session.py`：经复核无需改动（本已只导入 `VALUE_LIMITS`），按计划允许保持不变。
- 判据与结果：
  - 命令判定：`& $python -m unittest tests.ui.test_power_card_model -v` → 退出码 0，`Ran 21 tests ... OK`；`& $python tools/run_tests.py --layer ui` → 退出码 0，编译检查、依赖核对、仓库门禁全部通过，`Ran 1732 tests ... OK`。
  - 比对判定：`& $python test_results/pg05/B1/ast_compare.py` → 退出码 0，`definitions=12 failures=0`，12 项（8 常量、2 数据类、2 私有辅助）全部 `equal`（旧/新 SHA-256 逐项相同）；脚本头 9–22 行逐项列出“旧定义名 → 新定义名”（同名优先）。`tests/ui/test_power_card_model.py` 的子进程用例确认导入模型后 `sys.modules` 不含 `PySide6.QtWidgets`、`presentation.qt.power_card`（也不含任何 `PySide6` 模块）。
  - 清单核对：`git grep -n "from .*power_card import" -- presentation tests` 输出逐行写入 `test_results/pg05/B1/imports.txt`；`quick/*` 消费者（`power_form.py`、`theme.py`、`card_paint_types.py` 的数据类）已直接指向 `power_card_model`，仅 `card_paint_types.py` 的 `render_power_card` 仍来自 `power_card`（B2 迁移项）。Widgets/测试兼容再导出调用方见偏差台账 D-003（H9b 清零）。
- 反证：
  - 单一实现：`git grep -nE "^(CHANNEL_NAMES|CHANNEL_MODES|CHANNEL_MODE_LABELS|VALUE_KINDS|PROTECTION_KINDS|POWER_CARD_WIDTH|POWER_CARD_HEIGHT|POWER_CARD_RADIUS) =|^class (PowerChannelData|PowerSupplyCardData)" -- presentation` 只命中 `power_card_model.py`，`power_card.py` 侧仅剩导入再导出，无第二份实现。
  - 旧路径不可达（Quick）：`presentation/qt/quick` 已无任何对 `power_card` 的迁移符号导入；`from ..power_card import` 在 `quick/` 下只剩 `render_power_card`。
  - Qt-free 保持：`POWER_CARD_SIZE` 仍在 `presentation/qt/power_card.py:166`，模型中无 `QSize`/`PySide6` 引用；`tests.test_presentation_boundaries` 的 Qt-free 门禁在 `--layer ui` 中通过。
- 未授权决定：
  1. `_finite_non_negative`/`_power_delay` 随两个数据类一并迁入模型并保留唯一实现；`power_card.py` 以私有名导回，供控件侧上电间隔校验（`_on_power_value_changed`）。AST 与基线逐字节结构相同，错误文案与边界未变。影响后续：B2 不得再复制一份数值校验；H9b 清零清单需包含该私有名。
  2. `quick/card_paint_types.py` 保留 `render_power_card` 自 `power_card` 导入。绘制符号按计划归 B2，本步只迁数据/常量。影响后续：B2 完成后该导入须改指向绘制模块。
- 计划澄清/范围偏差：
  - 计划澄清：失败模式字面写“`quick/theme.py` 或 `quick/card_paint_types.py` 仍从 `power_card.py` 导入”，与执行策略“绘制留给 B2”存在轻微冲突；按保守原则解释为“本步已迁移的数据/常量不得再经 `power_card.py` 消费”，实际满足，未放宽门禁。
  - 范围偏差：无。所有改动都在“修改范围”内；`power_card_wall.py`、`power_configuration_page.py` 与既有测试未改，仍经再导出消费，已登记 D-003。
- 判定：非阻断
- 阻断解除条件：—
- 剩余差异：
  - Widgets 侧（`power_card_wall.py`、`power_configuration_page.py`）与既有测试仍经 `power_card.py` 再导出消费迁移符号，待 H9b 清零（D-003）。
  - `presentation/qt/quick/PowerConfigurationForm.qml:85` 注释仍写尺寸常量来自 `power_card.py`，实际已在 `power_card_model.py`；属文档漂移，未改动 QML（D-004）。
  - 工作树存在与本步无关的未跟踪文件 `tools/demo_video_capture.py`（非本步产物，未纳入提交，见待核实 V-001）。
- 证据位置：本行、`test_results/pg05/B1/ast.txt`、`test_results/pg05/B1/ast_compare.py`、`test_results/pg05/B1/ui.log`、`test_results/pg05/B1/imports.txt`、`test_results/pg05/B1/reproof.txt`；审查复跑 `test_results/pg05/B1/review_{unittest,ast,ui,imports}.*`。

### B2 · 迁出电源卡布局与绘制

- 基线 commit：`78ca5da`（HEAD，审查范围为 HEAD → 工作树 diff）。
- 实际修改文件：
  - `presentation/qt/power_card.py`：按行段原文切出卡面几何/配色常量、两个布局数据类、`power_card_layout()`、全部绘制函数、`_device_pixel_ratio()` 与 `render_power_card()`（1009 行，未改一行被迁代码）；`__all__` 去掉 `PowerCardLayout`/`PowerChannelLayout`/`power_card_layout`/`render_power_card`；仅从 `power_card_paint` 导入控件 `sizeHint` 与 `paintEvent` 需要的 `power_card_layout`、`_paint_power_card`、`_SELECTOR_*`/`_CALIBRATION_*`/`_CELL_WIDTH`/`_PROTECTION_ROW_HEIGHT`；模块文档改为“布局与绘制在 `power_card_paint`，本模块只做控件与输入适配”。
  - 新增 `presentation/qt/power_card_paint.py`：接收布局值对象、卡面几何/配色常量、`power_card_layout()`、全部绘制函数、`_device_pixel_ratio()` 与 `render_power_card()`；只导入 `PySide6.QtCore`/`PySide6.QtGui`、`power_card_model`、`theme`，不导入 `QtWidgets`，也不导入 `power_card`。
  - `presentation/qt/quick/card_paint_types.py`：`render_power_card` 改从 `..power_card_paint` 导入（B1 的 D-002 后续落实），导入顺序与文档引用同步。
  - `presentation/qt/quick/theme.py`：仅注释/文档字符串把 `power_card` 改指 `power_card_paint`；`POWER_*` 数值仍以同名常量登记（第 401 行注释漏改，见 D-006）。
  - 新增 `tests/ui/test_power_card_paint.py`：15 个用例——布局几何与镜像、DPR 与渲染确定性、交互进度由参数传入、绘制模块不导入 `QtWidgets`/不导入 `power_card`、`POWER_CARD_SIZE` 仍留在控件模块。
  - `tests/ui/test_power_card.py`、`tests/ui/test_power_card_wall.py`、`tests/ui/test_quick_power_card.py`、`tests/ui/test_quick_power_calibration_fill.py`：只改导入来源到 `power_card_paint`；`test_quick_power_card.py` 的 parity 基准改读 `power_card_paint._*`，断言、容差与用例数未变。
  - `presentation/qt/power_card_morph.py`：经复核无需改动（不导入 `power_card`，几何与卡面都由入参矩形/位图给出），按模板允许保持不变。
- 判据与结果：
  - 命令判定：`& $python -m unittest tests.ui.test_power_card_paint tests.ui.test_power_card -v` → 退出码 0，`Ran 38 tests ... OK`；`& $python tools/run_tests.py --layer ui` → 退出码 0，编译检查、依赖核对与仓库门禁全过，`Ran 1747 tests ... OK`。
  - 比对判定：`& $python test_results/pg05/B2/ast_compare.py` → 退出码 0，`moved=83 stayed=12 failures=0`（83 项迁出定义与 12 项留在 `power_card.py` 的定义全部 `equal`，无 `diff/missing`）；`render-hashes.txt` 记录迁移前后各 18 个 QImage SHA-256（静态卡面 DPR 1/2、Driver 停用、单通道关闭、滚筒 0.0–2.0、`Cal.` 0.0–1.0、悬停/焦点/按下态），`pixel-identical=True`，无字体或抗锯齿边缘差异；审查者另以 `git show HEAD:…power_card.py` 在内存还原旧渲染器复跑 → `cases=18 failures=0`，证明 before 记录确为 HEAD 产物。
  - 清单核对：`git grep -n "from .*power_card import" -- presentation/qt/quick` 退出码 1、0 行（输出写入 `test_results/pg05/B2/imports.txt`）；`quick/` 已无任何对 `power_card` 的导入，强于“不再导入绘制函数或私有辅助”。
- 反证：
  - 单一实现：`test_results/pg05/B2/reproof.txt` 19 项全 `ok`；`power_card.power_card_layout`/`_paint_power_card`/`_SELECTOR_WIDTH` 与绘制模块是同一对象（导入而非复制）；`power_card.py` 顶层只剩 11 个控件/适配定义与 `POWER_CARD_SIZE` 赋值。
  - 旧路径不可达：`render_power_card`、`PowerCardLayout`、`_paint_mode_selector`、`_GRID_TOP` 已不在 `power_card` 绑定；被迁符号在 `power_card.py` 中零定义。
  - 无控件依赖：子进程导入 `power_card_paint` 后 `sys.modules` 不含 `PySide6.QtWidgets` 与 `presentation.qt.power_card`；`reproof.py` 同时核对源码层导入。
- 未授权决定：
  1. 不再从 `power_card.py` 再导出布局/渲染名（D-005）：`__all__` 同步删除，全仓消费者已改指绘制模块。影响后续：H9b 引用清理仍覆盖控件模块自身。
  2. 控件侧以私有名导入绘制模块的几何常量与 `_paint_power_card` 供 `sizeHint`/`paintEvent` 使用（同一对象，非第二份实现）。影响后续：无。
  3. `theme` 保持数值同名登记，只把 parity 门禁基准改到 `power_card_paint._*`，避免门禁同源自证。影响后续：H 阶段若把 QML 数值并入绘制模块，需同步调整该用例。
- 计划澄清/范围偏差：
  - 计划澄清：`power_card.py` “只保留 QWidget 控件与输入适配”与既有测试/文档对 `render_power_card`、`power_card_layout` 的引用存在轻微冲突；按保守原则执行“不再有第二份实现”，把引用机械改指绘制模块，不新增兼容再导出，未放宽门禁。
  - 范围偏差：3 个既有测试与 2 个 Quick 文件为机械导入/注释调整，登记 D-005/D-006；`power_card_morph.py` 复核无需改动，保持不变。
- 判定：非阻断
- 阻断解除条件：—
- 剩余差异：
  - `presentation/qt/quick/theme.py:401` 注释仍写“与 `power_card` 的布局常量逐项同值”（D-006），同文件其余已改指。
  - `presentation/qt/quick/PowerSupplyCard.qml:18` 同类注释漂移（D-007），`PowerConfigurationForm.qml:85` 见 D-004；QML 不在本步修改范围，统一留 H 阶段。
  - 工作树存在与本步无关的未跟踪文件 `tools/demo_video_capture.py` 与 `tools/demo_video_compose.py`（演示视频录制/剪辑工具，非本步产物、未纳入提交，见 V-001/V-002）。
  - `power_card.py` 仍从 `power_card_model` 再导出 B1 的模型符号（D-003，H9b 清零）。
- 证据位置：本行、`test_results/pg05/B2/ast.txt`、`ast_compare.py`、`render-hashes.txt`、`render_hashes.py`、`ui.log`、`unittest.log`、`imports.txt`、`reproof.txt`、`reproof.py`、`integration.log`、`split_module.py`；审查复跑 `test_results/pg05/B2/review_{notes.txt,unittest.log,ui.log,ast.txt,imports.txt,render-after.txt,render_before.py,before-repro.log}`。

### B3 · 迁出仪器卡片模型、图片与几何

- 基线 commit：`55b8114`（HEAD，审查范围为 HEAD → 工作树 diff；开始前工作树干净）。
- 实际修改文件：
  - 新增 `presentation/qt/instrument_card_model.py`：按原源码行段迁入卡片尺寸/内容常量、图片目录与角色/型号解析、`device_code`、主体边界与去色、`InstrumentPicture`/`_PictureCache`/`instrument_picture`、图片落点与全部行几何、`InstrumentCardData`、`CardRowPlan`、`card_row_plan`；41 项迁出定义 AST 全部等价，不导入 QWidget。
  - `presentation/qt/device_cards.py`：仅保留 `InstrumentImage`、`InstrumentCard`、`_ElidedLabel` 及控件适配导入；3 项保留定义 AST 全部等价；`__all__` 收敛为三个公开控件/数据符号。
  - `presentation/qt/card_assets.py`：模型符号改从共享模型导入，同步文档引用；绘制函数体未改，导入闭包不再到达 QWidget。
  - `presentation/qt/quick/card_paint_types.py`、`quick/theme.py`、`quick/discovery_session.py`、`quick/rack.py`、`quick/rack_session.py`：模型/图片/几何符号直接改从 `instrument_card_model` 导入，Quick 对 `device_cards` 导入清零。
  - `presentation/qt/instrument_discovery_panel.py`、`rack_overview_page.py`、`scan_card.py`：直接消费者机械拆分控件与模型导入，同步两处文档引用。
  - 新增 `tests/ui/test_instrument_card_model.py`：18 个直接用例，覆盖数据只读与 caption、设备码回退、图片角色/型号解析、主体边界、去色 alpha/DPR、GUI 线程缓存身份、尺寸契约、固定行几何、窄卡片不重叠、状态行高度、QtWidgets 导入闭包与 Quick 零导入门禁。
  - `tests/ui/test_device_cards.py`、`test_card_assets.py`、`test_quick_card_rows.py`、`test_quick_instrument_card.py`、`test_quick_theme.py`、`test_rack_overview_page.py`、`test_scan_card.py`、`test_connection_page_port.py`、`tests/test_asset_budget.py`、`tests/integration/device_discovery/test_identity_resolution.py`、`test_panel_presentation.py`：仅机械调整模型/控件导入来源或同步注释，断言、容差、用例数未变。
- 判据与结果：
  - 命令判定：`& $python -m unittest tests.ui.test_instrument_card_model tests.ui.test_device_cards tests.ui.test_card_assets -v` → 退出码 0，`Ran 37 tests ... OK`；`& $python tools/run_tests.py --layer ui` → 退出码 0，编译检查、依赖核对与仓库门禁全过，`Ran 1765 tests ... OK`。补充 `& $python tools/run_tests.py --layer integration` → 退出码 0，门禁、1765 项 UI 与 28 个接线模块全部 OK。
  - 比对判定：`& $python test_results/pg05/B3/ast_compare.py` → 退出码 0，`moved=41 stayed=3 failures=0`；固定 DPR 渲染与几何 before/after 文件逐行一致，31 条 QImage SHA-256 全部相同，20 组卡片/发现排布几何矩形差为 0，`pixel-identical=True`、`geometry_zero_diff=True`。
  - 清单核对：子进程导入 `instrument_card_model` 与 `card_assets` 后 `sys.modules` 均不含 `PySide6.QtWidgets`；`git grep -nE 'from .*device_cards import|import .*device_cards' -- presentation/qt/quick` 退出码 1、0 行。
- 反证：
  - `reproof.py` 18 项全 `ok`：5 个共享符号在控件与模型中是同一对象；`CardRowPlan`、`device_code`、`instrument_picture_path`、`card_inner_rect`、`card_size`、`card_status_height`、`_content_rect`、`_PictureCache` 旧绑定不可达；无第二份模型实现。
  - 控件模块仅剩自身实现所需的同名对象导入；其余生产/测试消费者均直接迁移到模型模块，不保留模型再导出清单。
- 未授权决定：无。独立审查确认没有新增参数、默认值、异常分支或兼容分支影响后续步骤。
- 计划澄清/范围偏差：
  - 解释器：本地提示词模板的 `CONDA_PYTHON` 与仓库契约的 `AUTO_TEST_PYTHON` 键名不同；按仓库唯一来源读取 `.env` 的 `AUTO_TEST_PYTHON=D:\Anaconda\envs\Auto_test\python.exe`，实测 Python 3.11.18，符合 3.11.x 与依赖锁门禁。
  - 范围偏差：4 个生产文件与 11 个测试文件为直接消费者机械导入/注释调整，已登记 D-009；无语义、断言、容差或用例数变化。范围内文件均有实际修改。
- 判定：通过
- 阻断解除条件：—
- 剩余差异：无本步阻断或剩余行为差异。B3 不新增兼容再导出债；B1/B2 既有文档与 H9b 台账项仍按原记录处理。
- 证据位置：本行、`test_results/pg05/B3/ast.txt`、`ast_compare.py`、`render-hashes.txt`、`render-hashes-before.txt`、`render-hashes-after.txt`、`render_hashes.py`、`ui.log`、`unittest.log`、`integration.log`、`reproof.txt`、`reproof.py`、`split_module.py`；审查复跑 `test_results/pg05/B3/review_{notes.txt,unittest.log,ui.log,ast.log,reproof.log,integration.log}`。

## 偏差台账

| 编号 | 步骤 | 现象 | 类别 | 严重度 | 阻断 | 处置 | 影响后续步骤 | 证据 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| D-001 | B1 | 私有校验辅助 `_finite_non_negative`/`_power_delay` 随数据类唯一化迁入模型，并以私有名导回 `power_card.py` 供控件侧校验 | 未授权决定 | 低 | 否 | 保留：AST 等价、仅一份实现、模型仍 Qt-free | B2、H9b | `test_results/pg05/B1/ast.txt`、`reproof.txt` |
| D-002 | B1 | 失败模式“`card_paint_types.py` 仍从 `power_card.py` 导入”与“绘制留给 B2”字面冲突；实际保留的是 `render_power_card` | 计划冲突 | 低 | 否 | 按保守解释继续：本步已迁移的数据/常量不得经 `power_card.py` 消费 | B2 | `test_results/pg05/B1/imports.txt` |
| D-003 | B1 | Widgets/测试兼容再导出调用方：`power_card_wall.py:40`、`power_configuration_page.py:86`、`tests/integration/test_main_window_flow.py:1097`、`tests/ui/test_power_card.py:21`、`test_power_card_wall.py:12`、`test_power_configuration_page.py:17`、`test_quick_power_calibration_fill.py:21` | 未授权决定 | 低 | 否 | 保留至 H9b 逐项迁移并清零（含私有名 `_finite_non_negative`） | H9b | `test_results/pg05/B1/imports.txt` |
| D-004 | B1 | `presentation/qt/quick/PowerConfigurationForm.qml:85` 注释仍称尺寸常量来自 `power_card.py` | 文档 | 低 | 否 | 登记；QML 不在本步范围，待 B2/H 阶段同步注释 | B2 | `presentation/qt/quick/PowerConfigurationForm.qml:85` |
| D-005 | B2 | `power_card.py` 删除 `PowerCardLayout`/`PowerChannelLayout`/`power_card_layout`/`render_power_card` 再导出（`__all__` 同步） | 未授权决定（已声明偏差 1） | 低 | 否 | 接受：无残留消费者、新测试反向设门禁、不改渲染语义 | H9b 引用清理、后续引用文档 | `test_results/pg05/B2/review_notes.txt`、`reproof.txt` |
| D-006 | B2 | `presentation/qt/quick/theme.py:401` 注释仍写“与 `power_card` 的布局常量逐项同值”，同文件其余已改指 | 文档 | 低 | 否 | 登记，H 阶段同步 | H | `presentation/qt/quick/theme.py:401` |
| D-007 | B2 | `quick/PowerSupplyCard.qml:18` 同类注释漂移，D-004 仅登记了 `PowerConfigurationForm.qml:85` | 文档 | 低 | 否 | 登记，D-004 扩项，H 阶段同步 | H | `presentation/qt/quick/PowerSupplyCard.qml:18` |
| D-008 | B2 | 工作树多出未跟踪 `tools/demo_video_compose.py`（执行提示词只登记了 `demo_video_capture.py`） | 范围观察 | 低 | 否 | 登记：演示视频剪辑工具，与 B2 无交集，未判越界 | 无 | `tools/demo_video_compose.py` 首行 docstring |
| D-009 | B3 | 直接消费者机械接入调整涉及范围外 4 个生产文件与 11 个测试文件：`instrument_discovery_panel.py`、`rack_overview_page.py`、`scan_card.py`、`quick/rack_session.py`，以及设备发现接线、资产预算和 UI 测试若干 | 范围偏差 | 低 | 否 | 接受：仅拆分模型/控件导入或同步注释，无语义、断言、容差或用例数变化；独立审查通过 | 无 | `test_results/pg05/B3/review_notes.txt`、`reproof.txt` |

## 待核实

| 编号 | 来源步骤 | 猜测 | 核实方法 | 结论 |
| --- | --- | --- | --- | --- |
| V-001 | B1 | 未跟踪文件 `tools/demo_video_capture.py` 可能来自其他会话或用户本地工作，与本步无关 | 查看该文件内容与出处，确认归属后再决定是否提交 | 未核实；已排除在本步提交之外 |
| V-002 | B2 | 未跟踪文件 `tools/demo_video_compose.py`（演示视频剪辑工具，0:47 才出现在工作树）同属用户/其他会话的本地工作，与 B2 无关 | 查看该文件内容与出处，确认归属后再决定是否提交 | 已读首行 docstring 确认为视频剪辑脚本；归属未核实，已排除在本步提交之外 |
