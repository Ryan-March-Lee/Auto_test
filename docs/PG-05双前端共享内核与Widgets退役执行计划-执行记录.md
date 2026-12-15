# 执行记录

用法：复制为 `docs/<计划名>-执行记录.md`，与计划同目录。只追加，不改写历史。

- 计划文档只写计划与修订；事实、证据、偏差写在本文件。
- 由 `执行提示词.md` 在每步审查后写入。
- 更正历史条目时新增“更正”行并指向原编号，不删除原文。

- 职责见 `../.opencode/prompt/公共规则.md` §五：本文件只写判定、台账、待核实与剩余差异；
  命令原文、退出码与证据文件清单写在每步的「步骤证据」，本文件只引用编号。

> **2026-12-12 台账迁移**：按当前 `../.opencode/prompt/执行记录模板.md` 与
> `../.opencode/prompt/公共规则.md` 补齐 B1～C1 的「步骤类别 / 项目契约与运行时 / 跨步债务」，
> 基线 SHA 补全；偏差台账增加「状态」列并把「类别」归一到公共规则 §一/§二 的枚举。
> 类别归一：残留消费点→未授权决定，范围观察→文档，证据缺项/证据方法/证据质量→文档，
> 既有事实/计划澄清→计划冲突（D-039 为记录更正，归文档）；状态按处置原文回填：已修/已结/已清零→`fixed`，
> 接受或登记且本步无后续动作→`closed`，保留或转交后续步骤→`open`。
> 迁移只补字段、补全 SHA、归一类别与回填状态（D-010 的影响列由误填的“否”更正为“无”），不改写既有判定、证据与处置原文；
> 历史步骤原记录未设「跨步债务」字段，计数按迁移时台账状态回填，原判定不追溯改判。

## 步骤记录

### B1 · 迁出电源卡数据与常量

- 步骤类别：纯搬移 / 重命名。
- 基线 commit：`1c7a41797d4416a77c5ada3e3a1db38f6b70895a`（HEAD，审查范围为 HEAD → 工作树 diff）。
- 项目契约与运行时：按根 `AGENTS.md` 与 `.env` 的 `AUTO_TEST_PYTHON=D:\Anaconda\envs\Auto_test\python.exe`，Python 3.11.x；依赖按 `requirements.lock.txt`，未安装或升级。（迁移补记：B1～B4 原始记录未单列运行时，版本按仓库契约与 B5 起记录回填；B5 起记录实测 Python 3.11.18。）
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
- 跨步债务：新增 open 2 条（D-003、D-004）；本步负责的 open 清零 0/0。
- 阻断解除条件：—
- 剩余差异：
  - Widgets 侧（`power_card_wall.py`、`power_configuration_page.py`）与既有测试仍经 `power_card.py` 再导出消费迁移符号，待 H9b 清零（D-003）。
  - `presentation/qt/quick/PowerConfigurationForm.qml:85` 注释仍写尺寸常量来自 `power_card.py`，实际已在 `power_card_model.py`；属文档漂移，未改动 QML（D-004）。
  - 工作树存在与本步无关的未跟踪文件 `tools/demo_video_capture.py`（非本步产物，未纳入提交，见待核实 V-001）。
- 证据位置：本行、`test_results/pg05/B1/ast.txt`、`test_results/pg05/B1/ast_compare.py`、`test_results/pg05/B1/ui.log`、`test_results/pg05/B1/imports.txt`、`test_results/pg05/B1/reproof.txt`；审查复跑 `test_results/pg05/B1/review_{unittest,ast,ui,imports}.*`。

### B2 · 迁出电源卡布局与绘制

- 步骤类别：纯搬移 / 重命名。
- 基线 commit：`78ca5daee7664e4dec198e4fa0793773d19218fd`（HEAD，审查范围为 HEAD → 工作树 diff）。
- 项目契约与运行时：按根 `AGENTS.md` 与 `.env` 的 `AUTO_TEST_PYTHON=D:\Anaconda\envs\Auto_test\python.exe`，Python 3.11.x；依赖按 `requirements.lock.txt`，未安装或升级。（迁移补记：B1～B4 原始记录未单列运行时，版本按仓库契约与 B5 起记录回填；B5 起记录实测 Python 3.11.18。）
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
- 跨步债务：新增 open 2 条（D-006、D-007）；本步负责的 open 清零 0/0。
- 阻断解除条件：—
- 剩余差异：
  - `presentation/qt/quick/theme.py:401` 注释仍写“与 `power_card` 的布局常量逐项同值”（D-006），同文件其余已改指。
  - `presentation/qt/quick/PowerSupplyCard.qml:18` 同类注释漂移（D-007），`PowerConfigurationForm.qml:85` 见 D-004；QML 不在本步修改范围，统一留 H 阶段。
  - 工作树存在与本步无关的未跟踪文件 `tools/demo_video_capture.py` 与 `tools/demo_video_compose.py`（演示视频录制/剪辑工具，非本步产物、未纳入提交，见 V-001/V-002）。
  - `power_card.py` 仍从 `power_card_model` 再导出 B1 的模型符号（D-003，H9b 清零）。
- 证据位置：本行、`test_results/pg05/B2/ast.txt`、`ast_compare.py`、`render-hashes.txt`、`render_hashes.py`、`ui.log`、`unittest.log`、`imports.txt`、`reproof.txt`、`reproof.py`、`integration.log`、`split_module.py`；审查复跑 `test_results/pg05/B2/review_{notes.txt,unittest.log,ui.log,ast.txt,imports.txt,render-after.txt,render_before.py,before-repro.log}`。

### B3 · 迁出仪器卡片模型、图片与几何

- 步骤类别：纯搬移 / 重命名。
- 基线 commit：`55b8114e1422c74c52c0722f0e1aeafff9523495`（HEAD，审查范围为 HEAD → 工作树 diff；开始前工作树干净）。
- 项目契约与运行时：按根 `AGENTS.md` 与 `.env` 的 `AUTO_TEST_PYTHON=D:\Anaconda\envs\Auto_test\python.exe`，Python 3.11.x；依赖按 `requirements.lock.txt`，未安装或升级。（迁移补记：B1～B4 原始记录未单列运行时，版本按仓库契约与 B5 起记录回填；B5 起记录实测 Python 3.11.18。）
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
- 跨步债务：新增 open 0 条；本步负责的 open 清零 0/0。
- 阻断解除条件：—
- 剩余差异：无本步阻断或剩余行为差异。B3 不新增兼容再导出债；B1/B2 既有文档与 H9b 台账项仍按原记录处理。
- 证据位置：本行、`test_results/pg05/B3/ast.txt`、`ast_compare.py`、`render-hashes.txt`、`render-hashes-before.txt`、`render-hashes-after.txt`、`render_hashes.py`、`ui.log`、`unittest.log`、`integration.log`、`reproof.txt`、`reproof.py`、`split_module.py`；审查复跑 `test_results/pg05/B3/review_{notes.txt,unittest.log,ui.log,ast.log,reproof.log,integration.log}`。

### B4 · 迁出发牌与收牌场景

- 步骤类别：纯搬移 / 重命名。
- 基线 commit：`bdfded1e026d5df41bfa08558e7ee9b854861132`（HEAD，审查范围为 HEAD → 工作树 diff；开始前工作树干净）。
- 项目契约与运行时：按根 `AGENTS.md` 与 `.env` 的 `AUTO_TEST_PYTHON=D:\Anaconda\envs\Auto_test\python.exe`，Python 3.11.x；依赖按 `requirements.lock.txt`，未安装或升级。（迁移补记：B1～B4 原始记录未单列运行时，版本按仓库契约与 B5 起记录回填；B5 起记录实测 Python 3.11.18。）
- 实际修改文件：
  - 新增 `presentation/qt/card_deal_scene.py`：按原源码行段逐行切出时间轴常量（发牌/翻牌/收牌两段时长与间隔、帧间隔、弧线、起手缩放/角度、牌堆层数、阶段名、方向、正面前来源）、`_BACK_PARTICLE_PHASE_STEP`、投影常量、`CardDealItem`、`_ease_out_cubic`、`_render_shadow`、`_card_silhouette` 与 `DealScene`（608 行，未改一行被迁代码）；33 项迁出定义 AST 全部等价；只导入 QtCore/QtGui、`card_assets`、`photon_card`，不导入 QWidget，也不导入宿主模块。
  - `presentation/qt/card_deal_animation.py`：只保留 `CardDealAnimation` QWidget 宿主（734 行，类体未改一行）；从 `card_deal_scene` 导入场景所需的 9 名（`CardDealItem`、`DealScene`、`DEAL_FRAME_MS`、`DEAL_PHASE_IDLE/FINISHED`、`DIRECTION_DEAL/RETURN`、`DEAL_FRONT_SOURCE_ASSET/SCREENSHOT`）；`__all__` 收敛为 `["CardDealAnimation"]`；模块文档补一句指向场景模块，其余宿主行为与说明未改。
  - `presentation/qt/quick/card_paint_types.py`：`DEAL_FRAME_MS`、两个方向、`CardDealItem`、`DealScene` 改从 `..card_deal_scene` 导入；第 626 行文档引用同步。
  - `presentation/qt/quick/theme.py`：12 个动效时长/弧线/缩放常量改从 `..card_deal_scene` 导入（数值与 `quick_theme` 输出未变）。
  - `presentation/qt/instrument_discovery_panel.py`：`CardDealAnimation` 仍来自宿主，`CardDealItem`、`DIRECTION_RETURN`、两个正面前来源改从 `card_deal_scene` 导入（机械拆分，无语义变化）。
  - 新增 `tests/ui/test_card_deal_scene.py`：14 个直接用例（场景模块 Qt-free 与“不导入宿主”的子进程门禁、发牌/收牌时长与阶段、绝对进度公式、进度不累计、`CardDealItem` 冻结、牌堆层数上限、裁剪外不画、已翻开的牌交回页面、空场景、确定性绘制与翻后正面、粒子相位错开与周期）。
  - `tests/ui/test_card_deal_animation.py`、`tests/ui/test_card_deal_frames.py`：`CardDealItem` 与时间常量改从 `card_deal_scene` 导入，`CardDealAnimation` 仍来自宿主；断言、容差与用例数未变。
  - `tests/ui/test_quick_theme.py`：parity 基准改读 `card_deal_scene`，用例名同步为 `test_card_deal_motion_matches_card_deal_scene`；断言与用例数未变。
- 判据与结果：
  - 命令判定：`& $python -m unittest tests.ui.test_card_deal_scene tests.ui.test_card_deal_animation tests.ui.test_card_deal_frames -v` → 退出码 0，`Ran 20 tests ... OK`（场景 14、宿主 5、帧 1）；`& $python tools/run_tests.py --layer ui` → 退出码 0，编译检查、依赖锁核对与仓库门禁全部通过，`Ran 1779 tests ... OK`。
  - 比对判定：`& $python test_results/pg05/B4/ast_compare.py` → 退出码 0，`moved=33 stayed=1 failures=0`，34 项全部 `equal`（旧/新 SHA-256 逐项相同）。`render_hashes.py` 记录发牌起点/中间/落定/翻牌中间/终点与收牌翻回、飞回中间/终点共 12 帧；`before.txt` 在改动前树上产出、`after.txt` 在改动后树上产出，逐行相同，12 张 PNG 字节相同。关闭动效：`finish()` 后 `phase=finished`、`elapsed=duration=1070`、`coloured_pixels=0`、`paint_frames` 6→6（未再多画一帧），即立即到达终态且无中间帧。
  - 清单核对：`git grep -n "from .*card_deal_animation import" -- presentation/qt/quick` 退出码 1、0 行（`quick-imports.txt` 只剩 `..card_deal_scene` 导入与一处文档引用）；`imports.txt` 逐行列出仓库内剩余 6 处宿主导入（面板 1、测试 5，全部为 `CardDealAnimation`）。
- 反证：
  - `reproof.py` 38 项全 `ok`：9 个宿主仍需要的名字与场景模块是同一对象；24 个已迁常量/私有函数在宿主中 `hasattr` 为否（旧绑定不可达）；`git`/文件扫描只命中场景模块的 3 个定义与赋值（无第二份实现）；`quick` 对宿主导入为 0；子进程导入场景后 `sys.modules` 无 `PySide6.QtWidgets`、无宿主模块；AST 复跑 `failures=0`；关键帧 before/after 相同。
  - 失败模式复核：①位姿仍按绝对 `elapsed` 计算（进度函数 AST 等价，`test_progress_does_not_accumulate_between_frames` 通过），打断/反向终态在 `CardDealAnimation` AST 等价下未变；②场景模块只导入 QtCore/QtGui 与两个共享模块，不含 `QWidget`、`QTimer`/宿主计时器。
- 未授权决定：
  1. `test_quick_theme.py` 的 parity 基准与用例名改指 `card_deal_scene`（D-010）。影响后续：theme 与场景常量的同源比对对象改为场景模块。
  2. `card_deal_animation.__all__` 只保留 `CardDealAnimation`，被迁常量不再定义；宿主因自身使用而直接导入的 9 名仍以同名属性可达（同一对象、未入 `__all__`，属正常导入命名空间，不是兼容再导出）。影响后续：H9b 引用清理不得把这 9 个直接导入名当作再导出债；其余 24 个迁移名在宿主零绑定。
  3. 证据脚本 `render_hashes.py` 从宿主命名空间取 `CardDealItem`（仅证据用，便于同一脚本在迁移前后运行）。影响后续：无，不得当作兼容接口。
  4. 新增 14 条场景直接用例。影响后续：无。
- 计划澄清/范围偏差：
  - 计划澄清（审查要求补充）：先前“被迁常量不再从宿主可达”只对 24 个迁移名成立；`CardDealItem`、`DealScene`、`DEAL_FRAME_MS`、`DEAL_PHASE_IDLE/FINISHED`、`DIRECTION_DEAL/RETURN`、`DEAL_FRONT_SOURCE_ASSET/SCREENSHOT` 共 9 名因宿主直接导入而以同名属性可达（同一对象、未导出），已按此更正措辞，未降低门禁。
  - 范围偏差：4 个范围外文件为直接消费者机械接入调整（D-010）；均无语义、断言、容差或用例数变化。范围内文件均有实际修改。
  - 台账笔误：审查回传的 D-010 行把“严重度/阻断”两列写成“是/是”，与判定“非阻断”冲突；按判定更正为“低/否”，其余文字原文保留。
- 判定：非阻断
- 跨步债务：新增 open 0 条；本步负责的 open 清零 0/0。
- 阻断解除条件：—
- 剩余差异：证据脚本结尾的 `frames=11` 是计数笔误（实际 12 帧，含 `close-immediate`），不影响任何哈希或判据；脚本位于已忽略的 `test_results/pg05/B4/`，未改到生产代码。除此之外无本步剩余行为差异。
- 证据位置：本行、`test_results/pg05/B4/ast.txt`、`ast_compare.py`、`keyframes/{before,after}.txt`、`keyframes/{before,after}/`、`ui.log`、`unittest.log`、`imports.txt`、`quick-imports.txt`、`reproof.txt`、`reproof.py`、`render_hashes.py`、`split_module.py`；审查复跑 `test_results/pg05/B4/review_{unittest,ui,ast_compare,render_after,reproof}.log`。

### B5 · 迁出扫描卡面与等待时间轴

- 步骤类别：纯搬移 / 重命名。
- 基线 commit：`0437e52a2be014e49bca7575c81ab4ed61666f4b`（HEAD；审查范围为该提交到工作树）。本步开始时 HEAD 为 `e26f0d3b6bfb6cc9720e8836480f27bc8a4f8859`，执行期间另一会话提交了 docs-only `0437e52a2be014e49bca7575c81ab4ed61666f4b`（仅修订计划的审查预算与 AST 规则），代码未变；AST 比对基线固定为 `e26f0d3b6bfb6cc9720e8836480f27bc8a4f8859`（不可变代码基线）。开始前工作树干净。
- 项目契约与运行时：按根 `AGENTS.md` 与 `.env` 的 `AUTO_TEST_PYTHON=D:\Anaconda\envs\Auto_test\python.exe`，实测 Python 3.11.18；依赖按 `requirements.lock.txt`，未安装或升级。
- 实际修改文件：
  - 新增 `presentation/qt/scan_card_scene.py`：按原源码行段逐行迁入 photon 短名别名、`CARD_EDGE_WIDTH`、全部 `WAIT_*`/`_WAIT_*`、卡面文案与配色、环境动效常量、`_ease_in_out_cubic`、`_CardPose`、`wait_open_amounts_at`、`wait_poses_at`、字体/文字路径/标题 halo、`paint_scan_card` 与全部绘制辅助、`paint_card_back`、`_render_card_back`/`_render_card_shadow`/`_render_wait_sprite`/`_render_wait_sprites`；只导入 QtCore/QtGui、`photon_card`、`theme`，不导入 QWidget、也不导入宿主。新增 8 个公开别名（`CardPose`、`CYBER_PERIOD_MS`、`SHADOW_LAYERS`、`WAIT_SPRITE_PAD`、`paint_card_particles`、`render_card_face`、`render_title_halo`、`render_wait_sprites`），均指向已迁出的私有实现（同一对象）。
  - `presentation/qt/scan_card.py`：只保留 `_CardBackdrop`、`ScanPromptCard`、`ScanWaitStack` 及宿主自有 token（`SCAN_CARD_HEADROOM`、`BACKDROP_MARGIN_*`、`HOVER_*`、`_FRAME_MS`、`_DISABLED_OPACITY`、`_hover_curve`）；宿主以 `as` 别名从场景导入类体需要的公开名，三个类体 AST 逐字节不变；`_BLACK`/`_PARTICLE_PERIOD_MS` 改为从 `photon_card` 同名导入；`__all__` 收敛为宿主与宿主自有常量，删除迁出名的再导出。
  - `presentation/qt/quick/card_paint_types.py`：改从 `..scan_card_scene` 导入公开名（`paint_scan_card`、`wait_poses_at`、`render_wait_sprites`、`render_card_face`、`render_title_halo`、`WAIT_SPRITE_PAD`、`SHADOW_LAYERS`、`paint_card_particles` 等），`PARTICLE_PERIOD_MS` 直接取自 `..photon_card`；Quick 不再导入任何 `scan_card` 私有名；文档引用同步到场景模块。
  - `presentation/qt/quick/theme.py`：`CARD_EDGE_WIDTH` 与全部 WAIT 常量改指 `..scan_card_scene`；`BACKDROP_MARGIN_*`、`HOVER_DURATION`、`SCAN_CARD_HEADROOM` 仍取自宿主；文档引用补 `scan_card_scene`。
  - `presentation/qt/quick/discovery_session.py`：`WAIT_CYCLE_MS` 改指 `..scan_card_scene`。
  - `presentation/qt/instrument_discovery_panel.py`、`tests/ui/test_quick_theme.py`、`tests/ui/test_connection_page_port.py`：直接消费者机械导入调整（`WAIT_STACK_HEIGHT`、`CARD_EDGE_WIDTH`、WAIT 常量改指场景模块），无语义、断言、容差或用例数变化（D-015）。
  - `tests/ui/test_quick_wait_deck.py`：`scan_card` 改指 `scan_card_scene`，用例名与断言不变。
  - 新增 `tests/ui/test_scan_card_scene.py`：12 个直接用例（子进程导入闭包、公开别名同一对象、等待周期/摊开/对称/捻牌/取模、卡面与 halo 确定性、卡面相位、牌堆 sprite 数量与留白、牌背确定性）。
  - `tests/ui/test_scan_card.py`：经复核无需改动。
- 判据与结果：
  - 命令判定：`& $python -m unittest tests.ui.test_scan_card_scene tests.ui.test_scan_card tests.ui.test_quick_wait_deck -v` → 退出码 0，`Ran 22 tests ... OK`；`& $python tools/run_tests.py --layer ui` → 退出码 0，编译检查、依赖锁与仓库门禁全过，`Ran 1792 tests ... OK`；补充 `& $python tools/run_tests.py --layer integration` → 退出码 0，28 个接线模块 `OK`。
  - 比对判定：`& $python test_results/pg05/B5/ast_compare.py` → 退出码 0，`moved=71 stayed=11 replaced_imports=2 aliases=8 failures=0`，82 行 `equal`、0 `diff`；旧侧 85 个顶层名恰好 71+11+2+1（`__all__`）全部分类；规范化只剔除顶层 import 与模块 docstring，函数内导入未忽略。审查者独立复跑与 `ast.txt` 逐行一致，并以基线模块重放渲染。
  - 比对判定（关键帧）：`render_hashes.py` 记录扫描卡面 5 帧与等待牌堆 10 帧（含 `finish_cycle` 收拢终态），15/15 尺寸与 SHA-256 在 `keyframes/before.txt` 与 `after.txt` 逐行相同；`before` 在 `e26f0d3b6bfb6cc9720e8836480f27bc8a4f8859` 临时 worktree 内以同一脚本产出，审查者另以基线模块独立重放 15/15 相同。
  - 清单核对：`git grep -nE "_render_wait_sprites|_POINT_SIZE|_draw_pixmap" -- presentation/qt/quick` 共 6 行：`_render_wait_sprites` 0 行；`_POINT_SIZE` 属 B8 目标、`_draw_pixmap` 属 B6 目标（`rack_overview_page` 导入），均已登记（D-012）。
- 反证：
  - 单一实现：`reproof.py` 18 个宿主别名与场景目标 `is` 同对象，`host_redefinitions=0`，`WAIT_CYCLE_MS =` 全仓仅 `scan_card_scene.py:141` 一处；`_render_wait_sprites` 等 7 个私有名在 Quick 均为 absent。
  - 旧路径不可达（宿主定义）：71 个迁出名在 `scan_card.py` 顶层零定义，仅类体需要的名字以导入绑定存在；`_BLACK`/`_PARTICLE_PERIOD_MS` 为 `photon_card` 同名对象。
  - 导入闭包：子进程导入 `scan_card_scene` 后 `sys.modules` 不含 `PySide6.QtWidgets`，也不含 `presentation.qt.scan_card`。
  - 失败模式复核：①`WAIT_CYCLE_MS` 未分叉——定义唯一，宿主/theme/card_paint_types/discovery_session 读同一对象；②Quick 未导入私有名。
- 未授权决定：
  1. 场景新增 8 个公开别名作为跨模块消费面（审查接受）。影响后续：B6/B7 直接消费这些公开名，不再经宿主。
  2. 宿主以 `as` 别名导入场景公开名以冻结类体 AST（审查接受）。影响后续：无。
  3. 宿主类 docstring 仍引用已迁出的 `_render_wait_sprite`/`_render_card_back` 等私有名（为保持类体 AST 一致未改），属文档漂移（D-013，F/H 同步）。
  4. 新增直接测试以确定性/几何断言为主（审查接受）。影响后续：无。
- 计划澄清/范围偏差：
  - 计划澄清 #1：3 个直接消费者为机械导入调整，断言、容差与用例数不变（D-015）。
  - 计划澄清 #2：`scan_card.__all__` 收敛并删除迁出名的再导出；全仓 Python 消费者已改指场景，但 `tools/manual_acceptance.py:665/808/863` 与 `tools/capture_discovery_interaction.py:30` 仍经宿主导入绑定取 `WAIT_CYCLE_MS`/`_PARTICLE_PERIOD_MS`（当前同一对象、可用），审查要求补登记到 D7（D-011）。
  - 计划澄清 #3：宿主类体 AST 冻结，接受。
  - 计划澄清 #4：`_BLACK`/`_PARTICLE_PERIOD_MS` 改由 `photon_card` 同名导入，AST 脚本显式分类为 `replaced_imports`，接受。
  - 证据方法说明：首次 `before` 抓帧未停控件计时器，2 帧受漂移影响；随后固定脚本（停 `_frame_timer` 与 hover 动画、钉住相位）在基线 worktree 重跑 before、当前树重跑 after，15/15 相同。修正的是证据可复现性，未改判据或容差。
  - QML 注释漂移：`quick/ScanPromptCard.qml`、`quick/DeviceDiscovery.qml` 仍写 `scan_card.paint_scan_card`/`wait_poses_at`，登记 D-013，F/H 同步。
  - 长期证据位置：`ast_compare.py`/`render_hashes.py` 绑定本步基线与本步文件，属步骤内证据（与 B1～B4 同性质）；长期视觉基线仍在版本化的 `docs/qml-widget-baseline/phase-1-discovery/`。
  - 清单核对模式中的 `_POINT_SIZE`/`_draw_pixmap` 为前序步骤遗留（D-012），非本步新增。
- 判定：非阻断
- 跨步债务：新增 open 2 条（D-011、D-013）；本步负责的 open 清零 0/0。
- 阻断解除条件：—
- 剩余差异：
  - `tools/manual_acceptance.py`、`tools/capture_discovery_interaction.py` 仍从宿主取 `WAIT_CYCLE_MS`/`_PARTICLE_PERIOD_MS`（同一对象，D-011，D7 收口）。
  - 宿主类 docstring 与两处 QML 注释仍指向已迁出符号（D-013，F/H 同步）。
  - 清单核对 grep 仍命中 B6 的 `_draw_pixmap` 与 B8 的 `_POINT_SIZE`，非本步范围（D-012）。
- 证据位置：本行、`test_results/pg05/B5/ast.txt`、`ast_compare.py`、`keyframes/{before,after}.txt`、`keyframes/{before,after}/`、`keyframes/README.txt`、`ui.log`、`unittest.log`、`integration.log`、`imports.txt`、`quick-imports.txt`、`import-diff.txt`、`import_diff.py`、`reproof.txt`、`reproof.py`、`render_hashes.py`、`split_module.py`；审查复跑 `test_results/pg05/B5/review-{unittest.txt,ui.log,ast.txt,reproof.txt,baseline-render.txt,render.txt}` 与 `review_probe.py`。长期视觉基线：`docs/qml-widget-baseline/phase-1-discovery/`。

### B6 · 迁出排布格位与卡片变形绘制

- 步骤类别：纯搬移 / 重命名。
- 基线 commit：`d9f25e760719889a3e3f31f8a45af06e5cb7cb77`（HEAD；审查范围为该提交到工作树）。开始前 `git status --porcelain -uall` 为空，执行与审查期间 HEAD 未变。
- 项目契约与运行时：按根 `AGENTS.md` 与 `.env` 的 `AUTO_TEST_PYTHON=D:\Anaconda\envs\Auto_test\python.exe`，实测 Python 3.11.18；依赖按 `requirements.lock.txt`，未安装或升级；无头抓帧用 `QT_QPA_PLATFORM=offscreen`。
- 实际修改文件：
  - 新增 `presentation/qt/rack_paint.py`：把基线宿主的设计坐标段整段搬出（48 个常量：画布/托盘/九宫格/箭头/两侧卡片/功放三角/链路端点、配色、morph/格位文字/拖拽缩放、`_SLOT_PEN` 与其 dash 设置），以及 `_amplifier_font`、`_amplifier_text_rect`、`_elided`、`_rounded`、`paint_rack_tile`、`paint_rack_slot`、`paint_rack_tray_target`、`_lerp`、`_morph_image_fade`、`_morph_code_font`、`_morph_code_rect`、`_lerp_rect`、`_draw_pixmap`、`_cable_source`/`_cable_asset`、`RackCardEntry`；`_RackBoard.paint_power_morph` / `_RackBoard._paint_morph_code` 转成模块函数 `paint_power_morph` / `_paint_morph_code`。只导入 QtCore/QtGui、`instrument_card_model` 的卡片尺寸与 `theme`，不导入 QWidget、不导入宿主。新增公开别名 `lerp_rect`/`draw_pixmap`（与私有实现同一对象）。
  - `presentation/qt/rack_overview_page.py`：只保留 `_RackBoard` 与 `RackOverviewPage` 交互宿主；从 `rack_paint` 导入迁出的常量/函数与 `RackCardEntry`（宿主自身使用的导入绑定，非再导出）；删除迁出定义；`__all__` 收敛为 `RackOverviewPage`；`_paint_power_morph` 保留为薄适配并改调模块函数；`entries_from_cards` 的 docstring 引用改指 `rack_paint.paint_power_morph`。
  - `presentation/qt/quick/card_paint_types.py`：`RackCardEntry`、`paint_rack_tile/slot/tray_target`、`paint_power_morph`、`lerp_rect`、`draw_pixmap` 改从 `..rack_paint` 导入；`RackCardFlightPainted.paint()` 三处调用同步改用公开名，Quick 不再导入宿主或宿主私有符号。
  - `presentation/qt/quick/theme.py`：仅把注释里的常量来源由 `rack_overview_page` 改为 `rack_paint`；“同值登记 + `tests/ui/test_quick_theme.py` 逐项比对”的既有模式与数值未变。
  - `tests/ui/test_quick_theme.py`：两个 rack parity 用例的参照模块由 `rack_overview_page` 改为 `rack_paint`，用例名同步（断言、取值与用例数不变）。
  - 新增 `tests/ui/test_rack_paint.py`：16 个直接用例（子进程导入闭包无 QtWidgets/无宿主、公开名同一对象与 `__all__`、`RackCardEntry` 冻结、Quick 绘制项取场景公开名且无 `_RackBoard`、格位/链路几何不变量、矩形与设备码字号/位置插值端点、码表淡出区间、tile/slot/tray 与 morph 的确定性绘制）。
  - `tests/ui/test_rack_overview_page.py`、`tests/ui/test_quick_card_rows.py`：经复核无需改动，按计划保留。
- 判据与结果：
  - 命令判定：`& $python -m unittest tests.ui.test_rack_paint tests.ui.test_rack_overview_page tests.ui.test_quick_card_rows -v` → 退出码 0，`Ran 34 tests ... OK`（16+15+3）；`& $python tools/run_tests.py --layer ui` → 退出码 0，编译检查、依赖锁与仓库门禁全过，`Ran 1808 tests ... OK`；补充 `& $python tools/run_tests.py --layer integration` → 退出码 0，28 个接线模块 `OK`。
  - 比对判定：`& $python test_results/pg05/B6/ast_compare.py` → 退出码 0，`moved=66 (constants=48 functions=15 classes=1 methods=2) stayed=4 failures=0`；67 行 `equal`，旧顶层定义 100% 分类；规范化只去掉顶层 import/docstring/位置，仅两个迁移静态方法去 `@staticmethod`，其余装饰器（含 `@dataclass(frozen=True)`）原样比较，两处类限定调用各改写 1 次。
  - 比对判定（关键帧）：`& $python test_results/pg05/B6/render_hashes.py` 在改动前后各抓 14 帧（tray/partial/placed 静置、finish 淡出 50%、入场 0/20/50/80/95%、返回 100/50/10/0%、无驱放链路，均为真实 `render_card_front` 卡面）；`compare_frames.py` → `frames=14 diff=0 geometry_lines=23 equal=True`，格位几何矩形差为零。
  - 清单核对：`git grep -n "from .*rack_overview_page import" -- presentation/qt/quick` 退出码 1、0 行；`git grep -nE "_RackBoard|_draw_pixmap|_lerp_rect" -- presentation/qt/quick` 同样 0 行（`quick-imports.txt`）；`_RackBoard` 在 Quick 与全仓均无独立导入路径（仅宿主定义与 H9a 退役清单）。
- 反证：`reproof.py` 64 项全 `ok`：34 个迁移常量/函数在宿主与 `rack_paint` 是 `is` 同一对象；`_RackBoard.paint_power_morph`/`_paint_morph_code` 类属性 absent；`card_paint_types` 无 `_RackBoard`/`_draw_pixmap`/`_lerp_rect` 且三个入口与场景同一对象；12 个绘制/插值名在 `presentation` 下各只有一处定义（`_lerp_rect`/`_draw_pixmap` 另有 `power_card_morph` 的既有并行链，D-019）；宿主零绘制函数定义。审查者另以 `git show d9f25e7` 字节快照独立重画 14 帧，摘要与 `before.txt` 逐行一致并逐像素解码核对相同。失败模式复核：①tile/slot/tray/morph 全部在 `rack_paint`，Quick 零宿主导入；②设备码字体插值与矩形端点 AST equal，14 帧像素一致。
- 未授权决定：
  1. 新增公开别名 `lerp_rect`/`draw_pixmap`，宿主 `__all__` 收敛为 `RackOverviewPage`，`RackCardEntry` 仍以导入名在宿主可达（自身使用，非再导出）（D-017）。影响后续：H9b 引用清理不得把该导入名当再导出债。
  2. 额外纯搬移 `_amplifier_font`/`_amplifier_text_rect`/`_cable_source`/`_cable_asset`/`_CABLE_ASSET` 及上述几何常量入 `rack_paint`（计划策略只点名 tile/slot/tray、矩形插值与 morph 链）（D-020）。影响后续：B7 引用面。
  3. 宿主 `_paint_power_morph` 保留为薄适配方法（既有测试对其打桩），仅改调用目标为模块函数。影响后续：无，属宿主编排，不是第二份绘制。
  4. 宿主 docstring 与 `quick/theme.py` 注释改指 `rack_paint`（D-018）。影响后续：无。
- 计划澄清/范围偏差：
  - 范围偏差：范围外 `tests/ui/test_quick_theme.py` 为直接消费者的机械改指（D-016）；断言、取值与用例数不变。
  - 既有事实登记：`power_card_morph.py` 自带 `_lerp_rect`/`_draw_pixmap`，B6 之前即存在，本步未合并（D-019，B7）。
  - 文档漂移：`quick/RackOverview.qml`、`CableSpan.qml` 注释仍写常量来自 `rack_overview_page`（D-021，F/H 同步）。
  - 证据方法更正：`ast_compare.py` 首版对全部迁移节点忽略装饰器、头部计数写错；审查登记 D-022 后收窄为只对两个静态方法去 `@staticmethod`、计数改由清单打印（48/15），复审确认可结。
  - 执行记录缺项：审查时本文件尚无 B6 行（D-023）；本次已写入。
  - 测试引用观察：`tests/ui/test_rack_overview_page.py` 仍从宿主导入 `RackCardEntry`（宿主自身使用的导入名可达），未改（D-024，H9a）。
- 判定：非阻断
- 跨步债务：新增 open 2 条（D-021、D-024）；本步负责的 open 清零 0/1（D-012 的 `_draw_pixmap` 已落实，余项留 B8/B9）。
- 阻断解除条件：—
- 剩余差异：
  - `quick/RackOverview.qml:12/556/686`、`quick/CableSpan.qml:4` 注释仍指向 `rack_overview_page` 的常量/绘制名（D-021，F/H 同步）。
  - `power_card_morph.py` 与 `rack_paint.py` 各有一份 `_lerp_rect`/`_draw_pixmap`（既有并行链，D-019，B7 统一/引用）。
  - `tests/ui/test_rack_overview_page.py` 从宿主导入 `RackCardEntry`（D-024，H9a 删除页面时一并清理）。
- 证据位置：本行、`test_results/pg05/B6/ast.txt`、`ast_compare.py`、`keyframes/{before,after}.txt`、`keyframes/{before,after}/`、`keyframes/{before,after}-geometry.txt`、`keyframes/README.txt`、`compare_frames.py`、`compare.txt`、`ui.log`、`unittest.log`、`integration.log`、`imports.txt`、`quick-imports.txt`、`reproof.txt`、`reproof.py`、`render_hashes.py`、`split_module.py`、`run_evidence.py`、`baseline/rack_overview_page.py`；审查复跑 `review-{unittest,ui,ast,compare,reproof}.log`、`review-frames-hash.log`、`review-baseline-render.log`、`review-baseline-diff.log`、`review-baseline-diff.py`、`review-ast-fix.log`。

### B7 · 分离电源展开绘制与覆盖层

- 步骤类别：纯搬移 / 重命名。
- 基线 commit：`5c1d4b1435932d4fdfd2207dd7e970dedd2881b8`（HEAD；审查范围为该提交到工作树）。
- 项目契约与运行时：按根 `AGENTS.md` 与 `.env` 的 `AUTO_TEST_PYTHON=D:\Anaconda\envs\Auto_test\python.exe`，实测 Python 3.11.18；依赖按 `requirements.lock.txt`，未安装或升级；无头抓帧用 `QT_QPA_PLATFORM=offscreen`。
- 实际修改文件：
  - 新增 `presentation/qt/power_card_morph_scene.py`：按基线行段迁入 `_CANVAS`/`_SURFACE`/`_BORDER`/`_INK`/`_TEXT_INSET`、`PowerCardMorphItem`、`_rounded`/`_elided`/`_tile_opacity`/`_backdrop_opacity`/`_paint_tile`、`paint_power_card_morph`；只导入 QtCore/QtGui、`theme` 与 `rack_paint`，不导入 QWidget、不导入覆盖层宿主。按 D-019 不再自带 `_lerp_rect`/`_draw_pixmap`，改从 `rack_paint` 导入公开别名，`_lerp` 重复副本删除。
  - `presentation/qt/power_card_morph.py`：只保留 `_MORPH_MS` 与 `PowerCardMorphOverlay` 宿主适配；从场景模块导入 `PowerCardMorphItem`/`paint_power_card_morph`，`paintEvent` 继续调用同一公共绘制；`__all__` 收敛为 `["PowerCardMorphOverlay"]`；模块文档改为“展开画法在场景模块，本模块只做宿主适配”。
  - `presentation/qt/power_configuration_page.py`：`PowerCardMorphItem` 改从 `power_card_morph_scene` 导入，`PowerCardMorphOverlay` 仍从宿主显式导入。
  - `presentation/qt/quick/card_paint_types.py`：`PowerCardMorphItem`/`paint_power_card_morph` 改从 `..power_card_morph_scene` 导入。
  - 新增 `tests/ui/test_power_card_morph_scene.py`：11 个直接用例（子进程导入闭包、公开面、冻结数据类、与 `rack_paint` 的同一辅助对象、覆盖层/Quick 同一实现、格位/画布淡出与矩形插值、空条目与确定性绘制、终态等于卡片墙）。
- 判据与结果：
  - 命令判定：`& $python -m unittest tests.ui.test_power_card_morph_scene -v` → 退出码 0，`Ran 11 tests ... OK`；`& $python tools/run_tests.py --layer ui` → 退出码 0，编译检查、依赖锁与仓库门禁全过，`Ran 1819 tests ... OK`；`& $python -m unittest tests.integration.test_quick_configuration_wizard -v` → 退出码 0，`Ran 14 tests ... OK`；补充 `& $python tools/run_tests.py --layer integration` → 退出码 0，28 个接线模块 `OK`。
  - 比对判定（AST）：`& $python test_results/pg05/B7/ast_compare.py` → 退出码 0，`moved=12 stayed=2 unified=2 deleted_duplicates=1 failures=0`，25 行 `equal`；旧侧 18 个顶层名（含 `__all__`）全部分类，`PowerCardMorphOverlay` 9 个成员逐一 `equal`；`_lerp_rect`/`_draw_pixmap` 与 `rack_paint` 私有实现逐节点等价比对通过。审查者读取映射表与比较逻辑并独立复跑，结果一致。
  - 比对判定（关键帧）：`render_hashes.py` 记录 9 个进度帧加 `hidden` 终态；`compare_frames.py` → `frames=10 geometry_lines=27 png=10 text_equal=True png_diff=0`。`before` 由同一脚本在基线提交的只读 worktree（仓库外）产出，审查者另以只读基线独立重放，47 行逐行相同。Widgets 返回路径为静态，无逆向帧；隐藏终态由 `hidden` 帧与既有 `finish_now` 语义覆盖。
  - 清单核对：`git grep -n "from .*power_card_morph import" -- presentation` 仅剩 `power_configuration_page.py` 取 `PowerCardMorphOverlay`；`power_card_morph_scene` 的消费者为覆盖层、电源页与 Quick；`git grep -nE "_lerp_rect|_draw_pixmap" -- presentation/qt/quick` 为 0 行。
- 反证：`reproof.py` 10/10 `ok`：覆盖层与 Quick 拿到的是场景的同一对象；场景 `_lerp_rect`/`_draw_pixmap` 与 `rack_paint` 是同一对象；宿主零绘制定义、零 `PowerCardMorphItem` 定义；全仓 `_lerp`/`_lerp_rect`/`_draw_pixmap` 各仅 `rack_paint.py` 一份定义；场景子进程闭包 `PySide6.QtWidgets=[]`，宿主与电源页均 `False`。失败模式复核：①场景与覆盖层无循环——场景零宿主导入，覆盖层单向导入场景；②终态帧与卡片墙逐像素一致，`finish_now` 只发一次 `finished` 的既有语义未改。
- 未授权决定：
  1. 宿主 `__all__` 收敛为 `["PowerCardMorphOverlay"]`；`PowerCardMorphItem`/`paint_power_card_morph` 仍作为覆盖层自身导入绑定可达，不对外导出（审查接受，D-026）。影响后续：H9b 退役覆盖层时一并清理绑定。
  2. 按 D-019 删除 `_lerp` 重复副本并让 `_lerp_rect`/`_draw_pixmap` 引用 `rack_paint` 的公共别名（审查接受）。影响后续：无。
- 计划澄清/范围偏差：
  - 无范围偏差：声明 5 个文件 = 实际 5 个文件，`git status` 无越界。
  - D-019 在 B6 已登记“B7 统一/引用”，本步按最小实现处理并清零；`paint_power_card_morph` 函数体逐节点不变，别名让内部调用名保持原样。
  - 计划文本“复用 B2 卡面渲染”在既有实现中体现为条目携带 `render_power_card` 生成的位图；本步未新增卡面渲染路径，绘制仍只消费位图。
  - 证据脚本 `render_hashes.py`/`ast_compare.py` 绑定本步基线与本步文件，属步骤内证据（与 B5/B6 同性质）；无新增长期视觉基线。
- 判定：非阻断
- 跨步债务：新增 open 1 条（D-026）；本步负责的 open 清零 0/0。
- 阻断解除条件：—
- 剩余差异：
  - 宿主仍保留 `PowerCardMorphItem`/`paint_power_card_morph` 导入绑定供覆盖层使用（非对外导出；H9b 退役覆盖层时一并清理）。
- 证据位置：本行、`test_results/pg05/B7/ast.txt`、`ast_compare.py`、`baseline/power_card_morph.py`、`keyframes/{before,after}.txt`、`keyframes/{before,after}/`、`compare_frames.py`、`compare.txt`、`ui.log`、`unittest.log`、`integration.log`、`integration-quick.log`、`imports.txt`、`reproof.txt`、`reproof.py`、`render_hashes.py`；审查复跑 `review-{unittest-scene,ui,integration,ast,reproof}.log`、`review-baseline-repro.py`/`.txt`、`review-after-repro.log`/`.txt`、`review-{before,after}-frames/`。

### B8 · 迁出欢迎按钮绘制

- 步骤类别：纯搬移 / 重命名。
- 基线 commit：`5840cfa3ccdc99a8b0078ca0b053edf09e5bc277`（HEAD；审查范围为该提交到工作树）。
- 项目契约与运行时：按根 `AGENTS.md` 与 `.env` 的 `AUTO_TEST_PYTHON=D:\Anaconda\envs\Auto_test\python.exe`，实测 Python 3.11.18；依赖按 `requirements.lock.txt`，未安装或升级；无头绘制用 `QT_QPA_PLATFORM=offscreen`。
- 实际修改文件：
  - 新增 `presentation/qt/welcome_paint.py`：从基线 `welcome_page.py` 按原行段迁入 28 个尺寸/颜色令牌（`REFERENCE_SIZE` … `_ARROW_GLYPH`）、10 个绘制函数（`_mode_button_shadow_paths` … `_arrow_glyph`，含 `mode_button_size`/`mode_button_text_width`/`paint_mode_button`）；只导入 QtCore/QtGui 与 `theme` 的 `FONT_FAMILIES`/`TOKENS`，不导入 QtWidgets、不导入 `welcome_page`；`_PILL_FACE.setAlpha(236)` 与其赋值同段保留。
  - `presentation/qt/welcome_page.py`：删除迁出定义，改从 `welcome_paint` 导入（含宿主自用的私有辅助）；只保留 `ModeChoiceButton`、`WelcomePage`、`apply_test_mode` 再导出，以及页面背景绘制 `_welcome_background`/`_MASK_STOPS`；`__all__` 仍为 `["ModeChoiceButton", "WelcomePage"]`。
  - `presentation/qt/quick/mode_button_item.py`：`mode_button_size`/`paint_mode_button` 改从 `..welcome_paint` 导入，docstring 同步指向共享绘制模块。
  - `presentation/qt/quick/theme.py`：19 个欢迎令牌改从 `..welcome_paint` 导入（数值与键名未变），模块 docstring 同步。
  - `presentation/qt/quick/qml_types.py`：注册说明同步为 `welcome_paint.paint_mode_button`（纯文档）。
  - `presentation/qt/quick/Welcome.qml`：一处注释由 `welcome_page.paint_mode_button` 改为 `welcome_paint.paint_mode_button`（纯文档，审查登记 D-033）。
  - `tests/ui/test_welcome_page.py`、`tests/ui/test_quick_mode_button.py`：`SHADOW_MARGIN`/`mode_button_size`/`paint_mode_button` 的导入来源改指 `welcome_paint`，断言、容差与用例数不变。
  - `tests/ui/test_quick_theme.py`：欢迎令牌比对目标由 `welcome_page` 改为 `welcome_paint`，22 行取值断言与用例数不变。
  - 新增 `tests/ui/test_welcome_paint.py`：9 个直接用例（子进程导入闭包无 QtWidgets/无欢迎页宿主、公开面与宿主导入同一对象、尺寸公式与 `sizeHint` 逐像素一致、字宽随缩放、静止白胶囊/扫满强调色、确定性哈希、画笔状态还原、`_PILL_FACE` 半透明底）。
- 判据与结果：
  - 命令判定：`& $python -m unittest tests.ui.test_welcome_paint tests.ui.test_welcome_page tests.ui.test_quick_mode_button -v` → 退出码 0，`Ran 17 tests ... OK`；`& $python tools/run_tests.py --layer ui` → 退出码 0，编译检查、依赖锁与仓库门禁全过，`Ran 1828 tests ... OK`（59.5s）；补充 `& $python tools/run_tests.py --layer integration` → 退出码 0，28 个接线模块 `OK`。
  - 比对判定（AST）：`& $python test_results/pg05/B8/ast_compare.py` → 退出码 0，`moved=38 (constants=28 functions=10) stayed=4 failures=0`，39 行 `equal`；基线 43 个顶层名全部归类，宿主/绘制模块顶层集合精确相等；规范化只忽略顶层 import、模块/函数/类 docstring 与位置，无方法转模块函数。审查者读取映射表并独立复跑，结果一致。
  - 比对判定（关键帧/几何）：`render_hashes.py` 在改动前后各抓 13 个按钮帧（scale 0.6/1.0/1.3/1.5 × sweep/foreground、按下、焦点）与 4 个页面尺寸下的 34 行几何/字号/整页抓图；两次 before 复跑一致（确定性）；`compare_frames.py before.txt after.txt` → `frames_before=13 frames_after=13 geometry_before=34 geometry_after=34 diff_lines=0 equal=True`。审查者另以 `git show 5840cfa3:...` 的基线文件独立重放，13 帧+33 行几何与 after 全等（`review-baseline-render.txt`）。
  - 清单核对：`git grep --untracked -n "from .*welcome_page import" -- presentation/qt/quick` → 1（0 行）；剩余消费者仅 `main_window.py`（`WelcomePage`/`apply_test_mode`，再导出登记 H11）、两个保留测试的 `ModeChoiceButton`/`WelcomePage` 与 `apply_test_mode`、`tools/qml_widget_parity.py`（`WelcomePage`），以及新增测试对 `ModeChoiceButton` 的几何比对。`quick/theme.py` 与 `quick/mode_button_item.py` 全部改指 `welcome_paint`。
- 反证：`reproof.py` 16/16 `ok`：`welcome_page.paint_mode_button`/`mode_button_size` 与 `welcome_paint` 及 `mode_button_item` 为同一对象；`paint_mode_button.__module__` 为 `welcome_paint`；宿主顶层无任何迁出符号定义；`welcome_paint` 子进程闭包 `PySide6.QtWidgets=[]`、`welcome_page=False`；Quick 按钮绘制项闭包 `welcome_page=False`；`mode_button_size` 在 1.0/0.6 仍为 217x88/143x67；`_PILL_FACE.alpha()==236`。失败模式复核：①尺寸公式同名同值，QML 未取到不同尺寸（关键帧与几何零差异）；②`welcome_page` 不再被 Quick 导入（闭包证据），QWidget 只在宿主侧出现（`quick/theme.py` 的 QtWidgets 来自既有 `action_button` 导入，属 B9 目标，非欢迎页宿主）。
- 未授权决定：
  1. `welcome_paint.__all__` 只列公开令牌与三个绘制入口；私有辅助不计入（宿主按 B5/B6 惯例以私有名导入）。审查接受。影响后续：无。
  2. `welcome_page` 除声明的 `apply_test_mode` 外，仍以模块级导入绑定形式隐式再导出全部 38 个迁出名（外部零消费者，`reproof` 证实与 `welcome_paint` 同一对象）。登记 D-031，随 H7 删除宿主自然清零（台账行 1145），若 H7 保留宿主则按 H11 收口。
  3. `ModeChoiceButton._text_width`/`_sweep_circle` 为既有空壳委托（基线即无调用方），保留以满足成员集 AST 相等，非本步引入。审查接受。影响后续：无。
  4. 页面背景绘制 `_welcome_background`/`_MASK_STOPS` 留在宿主（见计划澄清 #1）。审查接受。影响后续：无。
- 计划澄清/范围偏差：
  - 计划澄清 #1：`welcome_page.py` “只保留 `ModeChoiceButton`、`WelcomePage` 与 `apply_test_mode` 再导出”按保守原则解释为“迁出尺寸令牌 + 按钮几何 + 绘制”；页面背景属于宿主自有绘制，留在宿主，全库仅此一份，未新增第二套实现（与 B5～B7 宿主保留自有 token 一致）。
  - 计划澄清 #2：`apply_test_mode` 维持基线形态（模块级导入再导出、未入 `__all__`），与计划文本及再导出登记（H11）一致；`welcome_page.__all__` 原本不含迁出符号，故未改。
  - 范围偏差 #3：`tests/ui/test_quick_theme.py` 不在「修改范围」也未列入「保留」清单，但它是迁出令牌的直接消费者，仅把 22 行比对目标改指 `welcome_paint`（断言/容差/用例数不变）。审查判为非阻断（D-032）。
  - 范围偏差 #4：`presentation/qt/quick/Welcome.qml` 仅修正一处注释指向（纯文档，D-033）。
  - 证据方法 #5：`keyframes/README.txt` 初稿把 before 记作“基线提交渲染”，实为改动前工作树（宿主路径与基线同类）；已修正措辞，审查者的基线独立重放补强为证据（D-027）。`quick-closure.txt` 初稿三行无标签且与 `reproof` 口径混淆，已按模块分别重生成（D-028）。证据脚本绑定本步基线与本步文件，属步骤内证据（与 B5～B7 同性质）；长期视觉基线仍在版本化的 `docs/qml-widget-baseline/phase-1-welcome/`。
- 判定：非阻断
- 跨步债务：新增 open 1 条（D-031）；本步负责的 open 清零 0/1（D-012 的欢迎绘制部分已落实，余项留 B9）。
- 阻断解除条件：—
- 剩余差异：
  - `welcome_page` 以导入绑定隐式再导出 38 个迁出名（外部零消费者，D-031；随 H7 宿主退役清零）。
  - `quick/theme.py` 的 `PySide6.QtWidgets` 闭包来自既有 `action_button` 常量导入，属 B9 范围，本步未改。
  - D-012 的 B8 部分（欢迎绘制定义迁出）已履行；`_POINT_SIZE` 残余归 B9（D-030）。
- 证据位置：本行、`test_results/pg05/B8/ast.txt`、`ast_compare.py`、`baseline/welcome_page.py`、`keyframes/{before,after,before-run2}.txt`、`keyframes/{before,after}/`、`keyframes/compare.txt`、`keyframes/README.txt`、`render_hashes.py`、`compare_frames.py`、`ui.log`、`unittest.log`、`unittest-required.log`、`integration.log`、`imports.txt`、`quick-closure.txt`、`reproof.txt`、`reproof.py`、`split_welcome_page.py`；审查复跑 `review-{ast,unittest,ui,reproof}.txt/.log`、`review_baseline_render.py`/`review-baseline-render.txt`、`b5-criterion-grep.txt`。

### B9 · 迁出动作按钮公共参数

- 步骤类别：纯搬移 / 重命名。
- 基线 commit：`8b85623c26de65f3717edbd6bb51968811c68a9b`（HEAD；审查范围为该提交到工作树）。
- 项目契约与运行时：按根 `AGENTS.md` 与 `.env` 的 `AUTO_TEST_PYTHON=D:\Anaconda\envs\Auto_test\python.exe`，实测 Python 3.11.18；依赖按 `requirements.lock.txt`，未安装或升级；无头绘制用 `QT_QPA_PLATFORM=offscreen`。
- 实际修改文件：
  - 新增 `presentation/qt/action_button_style.py`：从基线 `action_button.py` 按原行段迁入 11 个几何/动效常量（`PILL_HEIGHT` … `LIFT_DURATION`、`POINT_SIZE`）与 3 个辅助（`activation_curve`、`mix`、`with_alpha`）；只导入 `PySide6.QtCore`（`QEasingCurve`/`QPointF`）与 `PySide6.QtGui.QColor`，不导入 QtWidgets、不导入 `action_button`、不导入 `theme`；新增公开面 `__all__`（14 项）。
  - `presentation/qt/action_button.py`：删除全部迁出常量与辅助，改为从 `action_button_style` 导入；4 处调用名同步（`_POINT_SIZE`→`POINT_SIZE`、`_activation_curve()`→`activation_curve()`、`_mix`→`mix`、`_with_alpha`→`with_alpha`）；`__all__` 与两个类的成员逐语句未变；顶层只剩 `AnimatedActionButton`、`OutlineActionButton`。
  - `presentation/qt/quick/action_pill_item.py`：常量与辅助改从 `..action_button_style` 导入并改用公开名；docstring 补一句数值来源。
  - `presentation/qt/quick/theme.py`：删去 6 条 `_ACTION_*` 私有别名导入，改为模块式 `from .. import action_button_style`，6 个主题键按属性取值（数值与键名未变）；模块 docstring 改指 `action_button_style`。
  - 新增 `tests/ui/test_action_button_style.py`：10 个直接用例（子进程导入闭包无 QtWidgets/无宿主、宿主与 Quick 导入同一对象、公开面无私有名、主题 6 键同源、`mix` 通道混合与裁剪、`with_alpha` 透明度裁剪且不改入参、缓动曲线为参考 ease-out、按钮 `sizeHint` 仍按共用常量、QML 绘制项同一字号）。
  - `tests/ui/test_action_button.py`、`tests/ui/test_quick_theme.py`：仅把常量/模块导入目标由 `action_button` 改为 `action_button_style`，断言、容差与用例数不变。
  - `tests/ui/test_quick_action_pill.py`：经复核无需改动，保持原样。
- 判据与结果：
  - 命令判定：`& $python -m unittest tests.ui.test_action_button_style tests.ui.test_action_button tests.ui.test_quick_action_pill -v` → 退出码 0，`Ran 15 tests ... OK`；`& $python tools/run_tests.py --layer ui` → 退出码 0，编译检查、依赖锁与仓库门禁全过，`Ran 1838 tests ... OK`（59.7s）；补充 `& $python tools/run_tests.py --layer integration` → 退出码 0，接线模块全部 `OK`。
  - 比对判定（AST）：`& $python test_results/pg05/B9/ast_compare.py` → 退出码 0，`baseline=8b85623 moved=14 (constants=11 functions=3) stayed=2`，17 项 `equal`（含 2 个类的成员 23/13 项），`failures=0`；基线 17 个顶层名全部归类；规范化只忽略顶层 import、docstring 与位置，另把新侧 `POINT_SIZE`/`activation_curve`/`mix`/`with_alpha` 还原成旧名比较；审查者读取映射并独立复跑，`baseline/action_button.py` 与 `git show 8b85623:` 逐字节一致。
  - 比对判定（渲染）：`render_hashes.py` 抓 10 种状态（普通可用/禁用、描边可用/禁用、悬停、半程填充+悬停、按下、焦点）× DPR 1/2 = 20 帧；改动前 `hashes/before.txt` 与 `hashes/before-run2.txt` 逐行相同（确定性）；`compare_frames.py` → `frames_before=20 frames_after=20 diff_lines=0 equal=True`；另以 `render_hashes.py --baseline` 从基线文件重放生成 `before-baseline.txt`，与 `before.txt` 逐行一致，证明执行前产物确为基线实现。
  - 清单核对：`git grep -n "from .*action_button import" -- presentation/qt/quick` → 退出码 1、0 行（`quick-imports.txt`）；`git grep -nE "\b_POINT_SIZE\b|\b_mix\b|\b_with_alpha\b|\b_activation_curve\b" -- presentation/qt/quick` → 0 行；其余消费者见 `imports.txt`（Widgets 页面只取两个按钮类，测试分别取类或样式模块）。
- 反证：`reproof.py` 17/17 `ok`：动作按钮 11 常量只在 `action_button_style.py` 顶层定义，宿主顶层无常量赋值，Quick 绘制面孔零定义；`action_button`/`action_pill_item` 与样式模块的 11 个令牌、`mix`/`with_alpha`/`activation_curve` 为同一对象且 `__module__` 为样式模块；样式模块子进程闭包 `PySide6.QtWidgets=[]`、`action_button=False`；`quick/theme` 闭包无 `action_button`；`mix` 28 组、`with_alpha` 35 组输入与基线逐值一致（含钳制与透明通道），缓动 7 个进度点一致，两个按钮 4 个文案的 `sizeHint` 与基线相同。失败模式复核：①私有辅助改名后混合结果不变（逐值比对 + 20 帧哈希零差异）；②`action_button.py` 不再进入 Quick 导入（grep 与闭包双证）。
- 未授权决定：
  1. 样式模块新增 `__all__`（14 项公开面），私有名不再存在；AST 脚本把它声明为唯一允许的新侧顶层定义。审查接受。影响后续：无。
  2. `quick/theme.py` 用模块式导入而非逐名导入：欢迎按钮与动作按钮各有同名 `PILL_HEIGHT`/`FILL_DURATION`，逐名导入会与 `welcome_paint` 冲突，而计划又要求去掉 `_ACTION_*` 别名；模块属性取值同时满足两者。审查接受。影响后续：无。
  3. 计划文本「宿主只保留两类」按严格解释执行，`_activation_curve` 一并迁出并公开为 `activation_curve`；缓动曲线逐点与基线一致。审查接受。影响后续：无。
  4. 新测试用 `sys.executable` 起子进程做闭包探针（与 B5～B8 既有用例同法）。审查接受。影响后续：无。
- 计划澄清/范围偏差：
  - 计划澄清 #1：技术决定「`action_button.py` 只保留 `AnimatedActionButton`、`OutlineActionButton`」与执行策略「动效常量与共用辅助」并读，`_activation_curve`（缓动辅助）亦迁出并公开；宿主不再有模块级函数。
  - 计划澄清 #2：改名清单 `_POINT_SIZE`→`POINT_SIZE`、`_mix`→`mix`、`_with_alpha`→`with_alpha`、`_activation_curve`→`activation_curve`；函数体/取值逐语句未变（AST 还原名后全等）。
  - 范围偏差 #3：`tests/ui/test_quick_theme.py` 不在「修改范围」也未列入保留清单，仅把动作令牌比对目标改指 `action_button_style`（1 行导入 + 6 行断言），断言/容差/用例数不变；审查判为非阻断（D-036）。
  - 范围偏差 #4：保留测试 `tests/ui/test_action_button.py` 的 3 处常量导入改指 `action_button_style`（D-037）。
  - 文档 #5：`quick/action_pill_item.py`、`quick/theme.py` 的 docstring 同步指向样式模块；QML 注释（`ActionPill.qml:5`、`DeviceDiscovery.qml:23`）未改，登记 D-041。
  - 证据方法 #6：PowerShell `*>` 重定向先落 UTF-16，日志统一转为 UTF-8（内容未改）；`hashes/before.txt` 同样转码，另由 `render_hashes.py --baseline` 的基线重放证明取值。审查指出 `reproof.txt` 中文标签因二次解码乱码、`integration.log` 仍 UTF-16（D-043），已以 `--out` 直写 UTF-8 重新生成 reproof、并把 integration.log 转 UTF-8。
  - 观察 #7：`welcome_paint.py` 自带同名 `PILL_HEIGHT`/`FILL_DURATION`/`_with_alpha`（B8 欢迎按钮令牌，与动作按钮不同源），本步未扩大范围（D-040）；`quick/theme.py` 的 `PySide6.QtWidgets` 闭包在本步后仍非空，逐模块复核来源为既有 `scan_card` 宿主，D-028 原文「来自 action_button」归属有误，已在 D-039 更正。
- 判定：非阻断
- 跨步债务：新增 open 2 条（D-034、D-041）；本步负责的 open 清零 2/2（D-012、D-030）。
- 阻断解除条件：—
- 剩余差异：
  - 宿主仍以导入绑定形式隐式可达 11 个常量与 3 个辅助（外部零消费者；测试已改指样式模块），随 H9b/H11 退役清零（D-034）。
  - `quick/theme.py` 的 `PySide6.QtWidgets` 闭包仍经 `scan_card` 宿主带入（既有，属 F/H 注释与宿主退役范围），动作按钮来源已清零（D-039）。
  - `welcome_paint` 的同名欢迎按钮令牌不合并（D-040）；QML 注释仍写 `action_button`（D-041）。
  - D-012/D-030 的 `_POINT_SIZE` 残余已在本步清零（D-044）。
- 证据位置：本行、`test_results/pg05/B9/ast.txt`、`ast_compare.py`、`baseline/action_button.py`、`hashes/{before,before-run2,before-baseline,after,compare}.txt`、`render_hashes.py`、`compare_frames.py`、`ui.log`、`unittest.log`、`integration.log`、`imports.txt`、`quick-imports.txt`、`residue.txt`、`reproof.txt`、`reproof.py`；审查复跑 `review-{unittest,ui}.log`、`review-ast.txt`、`review-hashes-{baseline,after}.txt`。

### C1 · 分离发现 worker 与结果投影

- 步骤类别：纯搬移 / 重命名。
- 基线 commit：`c59031427a628b46ef2f6240853611f5b700a8ae`（HEAD；审查范围为该提交到工作树）。
- 项目契约与运行时：按根 `AGENTS.md` 与 `.env` 的 `AUTO_TEST_PYTHON=D:\Anaconda\envs\Auto_test\python.exe`，实测 Python 3.11.18；依赖按 `requirements.lock.txt`（runner 的 `tools/export_dependency_lock.py --check` 通过），未安装或升级；Qt 用例按仓库惯例离屏，集成层每个模块独立进程。
- 实际修改文件：
  - 新增 `presentation/qt/discovery_model.py`：从基线 `instrument_discovery_panel.py` 按原行段迁入 `ROLE_LABELS`、`SCAN_MODE_CHOICES`、4 个 `_CARD_ORDER_*`、`_IP_PATTERN` 与 `role_label`/`device_heading`/`device_applicable`/`card_display_order_key`/`order_devices_for_cards`/`card_heading`/`card_model`/`card_status_text`/`subnet_from_address`（16 个顶层定义）；只导入标准库 `ipaddress`/`re`、`application.ports.device_discovery` 与 `domain.instruments.{labels,models}`，不导入 Qt、不导入面板宿主；新增公开面 `__all__`（11 项非私有名）。
  - 新增 `presentation/qt/discovery_worker.py`：`DiscoveryWorker`（QThread）逐行迁入，只导入 `threading`、`PySide6.QtCore`（`QThread`/`Signal`）与 `DeviceDiscoveryError`；`__all__ = ["DiscoveryWorker"]`。
  - `presentation/qt/instrument_discovery_panel.py`：删除上述 17 个定义（模型 16 + worker 1）并改为从两个新模块导入；同步移除 `ipaddress`/`re`/`threading`/`QThread`/`SCAN_MODE_NETWORK`/`DeviceDiscoveryError`/`instrument_display_label` 这些只为迁出代码存在的导入；面板版式常量、`DiscoveryPhase`/`_PHASE_*`/`WAIT_FOR_FULL_CYCLE`/`LOADING_TEXT`、动画调度与全部方法逐语句未变；新增只读入口 `is_waiting()`（`SCANNING`/`RESULT_PENDING` 同一集合）。
  - `presentation/qt/quick/discovery.py`：`SCAN_MODE_CHOICES` 改从 `..discovery_model` 导入；`discovery_state()["scanning"]` 由 `panel.phase() in (SCANNING, RESULT_PENDING)` 改为 `panel.is_waiting()`，QML 收到同一布尔值。
  - `presentation/qt/quick/discovery_session.py`：`DiscoveryWorker` 改从 `..discovery_worker`、卡片辅助/扫描模式/网段解析改从 `..discovery_model`、`DEMO_SUBNET`/`SCAN_MODE_SIMULATED` 改从 `application.ports.device_discovery` 导入；扫描代次、挂起结果与等待完整周期逻辑逐语句未变。
  - 新增 `tests/ui/test_discovery_worker.py`：13 个直接用例（子进程闭包无 QtWidgets/无面板、面板再导出同一类、成功结果与 `token`/`subnet`/`mode` 保存、进度整数对、真实网络模式透传工厂、工厂 `DeviceDiscoveryError`/`OSError`/`ValueError` 的固定文案、扫描期 `DeviceDiscoveryError` 透传与 `OSError`/`ValueError`/`RuntimeError` 的“扫描失败: ”前缀、开始前取消（扫描器收到 `request_cancel`）、扫描中取消丢弃结果、中断请求取消、线程关闭可 `wait` 且可安全删除）。
  - 新增 `tests/ui/test_discovery_model.py`：15 个直接用例（子进程闭包无 Qt/无面板、`__all__` 无私有名、面板与 Quick 导入同一对象、扫描模式顺序、角色标签与未登记值、卡片顺序（信号源第一/频谱仪在已登记仪器最后/未登记最后/组内稳定）、分组键、`device_heading`/`card_heading`/`card_model`/`card_status_text`/`device_applicable` 的既有格式、VISA 地址与坏值的网段推导）。
  - `tests/unit/test_instrument_discovery.py`：经复核无需改动，保持原样。
- 判据与结果：
  - 命令判定：`& $python -m unittest tests.ui.test_discovery_worker tests.ui.test_discovery_model tests.unit.test_instrument_discovery -v` → 退出码 0，`Ran 74 tests ... OK`（1.02s，`unittest.log`）；`& $python tools/run_tests.py --layer integration` → 退出码 0，编译检查、依赖锁与 7 个仓库门禁全过，`tests/ui` 与逐模块 integration 全部 `OK`（`integration.log`，实测 430s，高于 `AGENTS.md` 的 85s 参考值；未缩小范围、未跳过用例）。
  - 比对判定（AST）：`& $python test_results/pg05/C1/ast_compare.py` → 退出码 0，`baseline=c590314 moved=17 (model=16 worker=1) stayed=18`，17 项搬移定义与 18 项保留定义全部 `equal`，`_CardRowsLayout` 1 成员、`InstrumentDiscoveryPanel` 114 成员逐一等价（唯一新增 `is_waiting`），`failures=0`；基线 35 个顶层名（含 `__all__`）全部分类（`ast.txt`，脚本用 `git show c590314:` 取基线写入 `baseline/instrument_discovery_panel.py`）。审查者读取映射表并独立复跑，结论一致。
  - 比对判定（行为）：`cases.py` 以“每模块独立进程 + 自定义 `TestResult` 记录用例结果”采集 11 个发现相关模块的 245 个既有用例，改动前 `cases-before.txt` 与改动后 `cases-after.txt` 逐字节一致（`git diff --no-index` 退出码 0，`cases-diff.txt` 为空），覆盖扫描成功、失败、取消、旧代次结果与线程关闭。
  - 清单核对：`git grep -n "from .*instrument_discovery_panel import" -- presentation/qt/quick` → 退出码 1、0 行；唯一命中为 `DeviceDiscovery.qml:104` 注释，指的是面板仍自有的列数与收窄规则，与实际一致（不登记偏差）。真实装配 `tests/integration/test_independent_configuration_wizard.py` 53 用例随 integration 层 `OK`。
- 反证：`reproof.py` `failures=0`：17 个迁出定义在 `presentation/qt` 下各只有一个定义文件（模型 16 在 `discovery_model.py`、worker 在 `discovery_worker.py`），面板零定义、仅导入再导出；Quick 发现模块的子进程闭包 `panel=False`、`PySide6.QtWidgets=[]`，worker 模块闭包同样无 QtWidgets；代次过滤仍在消费者（面板 `_is_stale_scan_signal` 比 `sender.token`，quick 会话 `_current()` 比 `worker.token`），worker 只保存 `int(token)`。失败模式复核：①完成信号与对象释放顺序/线程退出——未发生（worker 类与面板相关成员 AST 全等；新 worker 用例覆盖成功/失败/取消后的 `finished`+`wait`，既有 `test_shutdown_during_scan...`、`test_close_during_scan_can_be_cancelled_then_releases_worker` 用例前后一致）；②迟到结果覆盖当前列表——未发生（token 过滤代码逐语句未变，`test_clearing_results_during_a_scan_discards_its_late_result`、`test_closed_ignores_late_scan_signals` 前后一致）。
- 未授权决定：
  1. 面板新增只读入口 `is_waiting()` 供 Quick 读“等待牌堆是否还在播放”，`quick/discovery.py` 改用它：C1 判据要求 quick 完全不从面板模块导入，而 `DiscoveryPhase` 按计划归 C2 迁出。取值集合与 `_render_phase` 的“等待牌堆可见”相同，QML 的 `scanning` 布尔值不变。影响后续：C2 迁出阶段规则时定该入口的归属（D-045）。
  2. 面板保留 17 个迁出名的导入再导出与 `__all__`：Widgets 侧消费者（`instrument_setup_page`、`test_configuration_page`、`rack_overview_page`、`tests/integration/device_discovery/*`）不在本步修改范围，判据只要求 quick 不再导入面板。影响后续：F/H 逐项迁移清零（D-046）。
  3. `quick/discovery_session.py` 的 `DEMO_SUBNET`/`SCAN_MODE_SIMULATED` 改指 `application.ports.device_discovery`（同一对象），是满足“quick 不导入面板”的机械接线（D-047）。
  4. `card_display_order_key`（无下划线）列入 `discovery_model.__all__`：它是 `order_devices_for_cards` 的分组键，非私有名按 B9 惯例计入公开面。影响后续：无。
  5. 新测试沿用 B5～B9 的 `sys.executable` 子进程闭包探针与 `tests.support.background_task_controls` 的有界等待。影响后续：无。
- 计划澄清/范围偏差：
  - 计划澄清 #1：执行策略「`instrument_discovery_panel.py` 只保留 `InstrumentDiscoveryPanel` QWidget 面板」与 C2「迁出 `DiscoveryPhase`、转移规则、挂起结果及等待完整周期规则」并读，按最小范围解释为：本步只迁出 worker 与结果投影；阶段枚举、`_PHASE_*`、`WAIT_FOR_FULL_CYCLE`、`LOADING_TEXT`、面板版式常量与 `_CardRowsLayout` 仍留在面板，C2 再迁出（D-045 的归属因此在 C2 落定）。
  - 范围偏差 #2：`quick/discovery_session.py` 内把 `DEMO_SUBNET`/`SCAN_MODE_SIMULATED` 的导入来源改为 `application.ports.device_discovery`（同文件、同一对象、无语义变化；D-047）。
  - 证据方法 #3：`integration.log`、`ast.txt`、`reproof.txt`、`cases-*.txt` 由 `run_log.py`/脚本直写 UTF-8，避免 PowerShell 重定向的 UTF-16/二次解码问题（D-043 的同类问题不再出现）。
- 判定：非阻断
- 跨步债务：新增 open 2 条（D-045、D-046）；本步负责的 open 清零 0/0。
- 阻断解除条件：—
- 剩余差异：
  - 面板仍以导入绑定形式再导出 17 个迁出符号（外部 Widgets 消费者仍经面板取用；与共享模块同一对象），随 F/H 逐项迁移清零（D-046）。
  - `is_waiting()` 的最终归属（面板委托流程快照，还是由流程快照直接提供）留待 C2 决定（D-045）。
  - 阶段枚举、`WAIT_FOR_FULL_CYCLE` 与面板版式常量仍留在面板：C2 迁出阶段规则，C3 接入 Quick。
- 证据位置：本行、`test_results/pg05/C1/ast.txt`、`ast_compare.py`、`baseline/instrument_discovery_panel.py`、`split.py`、`reproof.txt`、`reproof.py`、`cases.py`、`cases-before.txt`、`cases-after.txt`、`cases-diff.txt`、`unittest.log`、`integration.log`、`run_log.py`；审查复跑 `review-unittest.log`、`review-integration.log`。

### C2 · 抽出发现流程状态并接入 Widgets

- 步骤类别：新契约（共享 API / 状态机）。
- 基线 commit：`06b05c80c4014dd7143923976db4b69891a135fc`（代码基线；审查范围为该提交到工作树）。执行期间另一会话提交 `d699159c32635a728bec35506c3eeb6bb7644c72`（仅迁移本执行记录台账格式，代码未变，见 D-049）。
- 项目契约与运行时：按根 `AGENTS.md` 与 `.env` 的 `AUTO_TEST_PYTHON=D:\Anaconda\envs\Auto_test\python.exe`，实测 Python 3.11.18；依赖按 `requirements.lock.txt`（runner 依赖锁检查通过），未安装或升级；Qt 用例按仓库惯例离屏，集成层每个模块独立进程。
- 实际修改文件：
  - 新增 `presentation/qt/discovery_flow.py`：接收 `DiscoveryPhase`、`PHASE_TRANSITIONS`、`WAIT_FOR_FULL_CYCLE`，并以 `DiscoveryFlow` 承担事件、挂起结论与落位策略；`WAIT_CYCLE_MS` 只在这里消费；不导入 QtWidgets 或任一宿主；公开面为 `__all__` 四项。
  - `presentation/qt/instrument_discovery_panel.py`：删除阶段枚举、转移表与策略常量；改为 `self._flow` 持有状态，`_set_phase` 委托流程，`_on_flow_change` 负责渲染/日志/信号；挂起结论改为只读属性 `_pending_outcome`（委托 `self._flow.pending`）；`begin_scan` / `hold` / `wait_cycle_completed` / `reset` / `close` 替换原状态维护；`__all__` 删除 `WAIT_FOR_FULL_CYCLE`。
  - `tests/integration/device_discovery/test_discovery_phase.py`：patch 目标改指 `discovery_flow.WAIT_FOR_FULL_CYCLE`；新增“挂起结论归属流程”与“扫描已满一轮直接落位”两个用例；既有 15 例断言/容差未改。
  - 新增 `tests/ui/test_discovery_flow.py`：13 个直接用例（子进程导入闭包无 QtWidgets/无面板/无 Quick、枚举与转移表单一、成功/失败/取消/空结果事件序列、策略与动效关闭立即落位、扫描已满一轮落位、结论前周期不算数、`take_outcome` 单次、`reset` 丢弃迟到周期、允许操作、未定义转移与 CLOSED 终态、同阶段重入）。
- 判据与结果：
  - 命令判定：`& $python -m unittest tests.ui.test_discovery_flow tests.integration.device_discovery.test_discovery_phase -v` → 退出码 0，`Ran 30 tests ... OK`（流程 13、面板既有 15 + 新增 2，`unittest.log`）。
  - 命令判定：`& $python tools/run_tests.py --layer integration` → 退出码 0，编译检查、依赖锁与全部门禁通过，`tests/ui` 1879 例与 28 个接线模块全部 `OK`（`integration.log`；审查复跑实测 642s，未缩小范围）。
  - 比对判定（AST）：`& $python test_results/pg05/C2/ast_compare.py` → 退出码 0，基线 `git show 06b05c8:` 读取，`DiscoveryPhase`、`_PHASE_TRANSITIONS → PHASE_TRANSITIONS`、`WAIT_FOR_FULL_CYCLE`、留在面板的 `_PHASE_BOX_STATES` 4/4 `equal`，`definitions=4 failures=0 unclassified=0`（`ast.txt`；审查独立复跑 `review-ast.txt`）。
  - 比对判定（行为基线）：`cases.py` 逐模块（独立进程）采集 11 个发现相关模块；改动前 `cases-before.txt` 245 例、改动后 `cases-after.txt` 247 例，既有 245 例逐行相同，差异只有新增 `test_a_scan_that_outlived_one_cycle_lands_without_another_wait` 与 `test_the_pending_outcome_is_owned_by_the_shared_flow`（`cases-diff.txt`、`review-cases-compare.txt`）。
  - 比对判定（事件序列）：`flow_cases.py` 输出 24 个事件（短扫描、策略关闭、动效关闭、长扫描、结论前周期、失败/取消、清空+迟到周期、关闭、未定义转移），阶段/挂起/允许操作逐行核对（`flow-cases.txt`；审查独立复跑与文件逐字节相同）。
  - 清单核对：`git grep --untracked -nE "DiscoveryPhase|WAIT_FOR_FULL_CYCLE" -- presentation/qt` 只命中 `discovery_flow.py`（定义与文档）与面板/Quick 的消费者绑定及既有文档引用；面板无 `_PHASE_TRANSITIONS`、无 `WAIT_FOR_FULL_CYCLE`；`presentation/qt/quick` 无 `DiscoveryPhase`（`inspection.txt`、`grep-rerun.log`）。
- 反证：`reproof.py` 11/11 `ok`：面板与流程的 `DiscoveryPhase` 同一对象；`class DiscoveryPhase`、转移表、策略、挂起结论各只有一处；面板无挂起副本；Widgets 侧不再消费 `WAIT_CYCLE_MS`；Quick 独立规则与字段仍在（C3，D-048）。`flow_cases.py` 复跑与证据文件一致。失败模式复核：①动效关闭/隐藏未派发完成事件——未发生：`motion_enabled=False` 时 `hold` 立即落位，`reset`/`close` 收口等待态（`flow-cases.txt`）；②挂起结果双份——未发生：仅 `flow.pending` 一份，`take_outcome` 单次取走，清空后迟到周期不落位（`flow-cases.txt`、`test_discovery_flow.py`）。
- 未授权决定：
  1. `motion_enabled`/`wait_for_full_cycle` 接受布尔或回调，面板用 `lambda: not self.quick_view`（审查接受）。影响后续：C3 传 `wizard.motionEnabled`。
  2. `can_land()` 保留 `elapsed >= WAIT_CYCLE_MS/1000` 兜底（沿用 Quick 既有规则）；结论到达前的周期不记在下一份结论上（D-052，审查接受）。影响后续：C3 沿用同一语义。
  3. `finish_wait()` 本步无生产消费者，为 C3 的“页面离开/动效关闭”事件预留（审查接受）。影响后续：C3。
  4. 面板保留只读属性 `_pending_outcome` 供既有测试/诊断；无 setter、无第二份存储（审查接受）。影响后续：无。
  5. 面板 `__all__` 删除 `WAIT_FOR_FULL_CYCLE`，全仓无消费者（审查接受，D-049 计数更正）。影响后续：无。
  6. 新增 2 个接线用例用 `panel._flow._scan_started_at` 制造长扫描（仅测试，审查接受）。影响后续：无。
- 计划澄清/范围偏差：
  - 计划澄清 #1：`_PHASE_BOX_STATES` 留在面板——阶段→版面状态映射属渲染，不是转移规则；AST 等价（审查接受）。
  - 计划澄清 #2：流程图保留 `WAIT_CYCLE_MS` 的 elapsed 兜底，统一后 Widgets 长扫描由“等下一轮”变为“已满一轮即落位”（D-052，审查接受）。
  - 计划澄清 #3：Quick 仍保留独立挂起/等待判断，C2 修改范围不含 Quick，C3 接入同一流程并清零（D-048，审查接受）。
  - 范围偏差 #4：`tests/integration/device_discovery/test_discovery_phase.py` 属声明范围；实际为既有 15 例 + 新增 2 例（先前“22 例”计数更正，D-049）。
  - 文档 #5：证据脚本 `inspect.py` 与标准库同名会遮蔽 `inspect`，已改名 `grep_refs.py` 并复跑；`d699159` 为仅改执行记录的 docs 提交（D-049）。
- 判定：非阻断
- 跨步债务：新增 open 1 条（D-048）；本步负责的 open 清零 1/1（D-045 已 closed）。
- 阻断解除条件：—
- 剩余差异：
  - Quick 仍保留 `_pending_result`/`_wait_cycle_seen` 与 `WAIT_CYCLE_MS/1000`（D-048，C3 清零并对齐“结论前周期不算数”）。
  - 更正（C3，指向 D-048）：上述 Quick 旧等待/落位规则已在 C3 清零；`discovery_session.py` 改由 `DiscoveryFlow` 持有阶段、挂起结论与等待周期，双端对照见 `test_results/pg05/C3/dual-end.txt`。原句保留作历史记录。
  - 面板仍以导入绑定暴露 `DiscoveryPhase` 供既有消费者（流程消费者，非第二套规则）；`WAIT_FOR_FULL_CYCLE` 不再从面板可达。
  - C1 的 D-046（面板再导出 worker/模型符号）仍按 F/H 处理，本步未扩大范围。
- 证据位置：本行、`test_results/pg05/C2/flow-cases.txt`、`flow_cases.py`、`flow-cases-rerun.log`、`integration.log`、`ast.txt`、`ast_compare.py`、`cases-before.txt`、`cases-after.txt`、`cases-diff.txt`、`cases.py`、`inspection.txt`、`grep_refs.py`、`grep-rerun.log`、`reproof.txt`、`reproof.py`、`reproof-rerun.txt`、`unittest.log`、`unittest-target.log`；审查产物 `review-{unittest,integration}.log`、`review-ast.txt`、`review-reproof.txt`、`review-cases-compare.txt`、`review-inspection.txt`、`review-flow/flow-cases.txt`。

### C3 · Quick 接入同一发现流程

- 步骤类别：实现替换（对外契约不变）。
- 基线 commit：`671ff823ef37c8bf97e2b070e4202633aa2a9b07`（HEAD；审查范围为该提交到工作树）。
- 项目契约与运行时：按根 `AGENTS.md` 与 `.env` 的 `AUTO_TEST_PYTHON=D:\Anaconda\envs\Auto_test\python.exe`，实测 Python 3.11.18；依赖按 `requirements.lock.txt`（runner 依赖锁检查通过），未安装或升级；Qt 用例按仓库惯例离屏，集成层每模块独立进程。
- 实际修改文件：
  - `presentation/qt/quick/discovery_session.py`：发现流程改由 `DiscoveryFlow` 持有；删除 `_visible_scan`、`_pending_result`、`_wait_cycle_seen`、`_scan_started` 与 `WAIT_CYCLE_MS/1000`；`begin_scan` / `hold` / `wait_cycle_completed` / `finish_wait` / `take_outcome` / `reset` 替换本地等待与落位规则；`scanning` 改由 `flow.is_waiting` 回答；新增只读 `phase()` 与 `dealFinished()` 事件槽；停止扫描走与面板 `cancel_scan` 相同的丢弃路径；结果落位进入 `DEALING`，QML 翻牌完成推进 `INTERACTIVE`（动效关闭直接 `INTERACTIVE`）。
  - `presentation/qt/quick/DeviceDiscovery.qml`：`CardDealPainted.onFinished` 与 `finishDeal()` 回调 `form.dealFinished()`；版式、委托、等待牌堆时间轴未改。
  - `tests/integration/test_independent_configuration_wizard.py`：既有“一轮后发牌”用例增加 `RESULT_PENDING → DEALING → INTERACTIVE` 阶段断言；新增“等待中停止扫描丢弃挂起结论、迟到周期不补发”用例（模块 53 → 54 个用例）。
  - 范围内 `presentation/qt/quick/discovery.py`、`presentation/qt/quick/ScanPromptCard.qml`、`tests/ui/test_quick_discovery_deal_gate.py`、`tests/ui/test_quick_discovery_layout.py` 经复核无需改动。
- 判据与结果：
  - 命令判定：`& $python -m unittest tests.ui.test_quick_discovery_deal_gate tests.ui.test_quick_discovery_layout -v` → 退出码 0，`Ran 7 tests ... OK`（`unittest-target.log`）。
  - 命令判定：`& $python -m unittest tests.integration.test_independent_configuration_wizard -v` → 退出码 0，`Ran 54 tests ... OK`（`integration-unit.log`；审查复跑 153.9s）。
  - 分层门禁：`& $python tools/run_tests.py --layer integration` → 退出码 0，编译、依赖锁与仓库门禁通过，`tests/ui` 与 27 个接线模块逐模块 `OK`（`integration.log`；4 个门禁/UI 头 + 18 顶层 + 9 `device_discovery` 接线模块）。
  - 比对判定：`& $python test_results/pg05/C3/dual_end.py` → 退出码 0，同一事件序列下双端 `after-scan` / `after-cycle` / `after-deal` / `after-clear` / `after-cancel` / `after-cancel-cycle` 的 phase/waiting/cards/pending 逐项一致，`failures=0`（`dual-end.txt`）；基线工作树（`git worktree add --detach <dir> 671ff823`，运行同一脚本）得 `failures=3`：after-cycle Quick 无 `DEALING`、after-cancel 仍挂起、after-cancel-cycle 重新落位（`dual-end-before.txt`）。
  - 清单核对：`git grep -n "DiscoveryPhase" -- presentation/qt/quick` 只有导入、只读 `phase()`、`dealFinished` 幂等守卫与 5 处 `set_phase` 事件，无本地阶段分类或等待时长判断；`_pending_result`/`_wait_cycle_seen`/`_scan_started`/`_visible_scan` 在 Quick 命中 0；`from .*instrument_discovery` 在 `quick` 命中 0（`inspection.txt`）。
- 反证：`reproof.py` 6/6 `ok`：面板/Quick/流程使用同一 `DiscoveryPhase` 对象；Quick 无旧字段与旧等待规则；`class DiscoveryPhase` 全仓仅 `discovery_flow.py` 一处；Quick 发现模块不消费 `WAIT_CYCLE_MS`；挂起结论只由 `DiscoveryFlow._pending` 保存。失败模式复核：①扫描代次与当前 worker 双重过滤未删——`_current()` 仍同时检查 `worker is self.worker` 与 `token == self._generation`，相关 UI/集成用例通过；②QML 通知时序——结果落位的一次 `changed` 仍在同一轮触发委托与发牌，`test_results_hand_over_to_the_deal_in_the_same_turn` 与 `test_fallback_pending...` 通过。
- 未授权决定：D-054、D-055。
- 计划澄清/范围偏差：D-053（文档缺项，已 fixed）；D-056、D-057（文档计数/措辞更正，已 fixed）。
- 判定：非阻断（首轮审查阻断项仅为记录落盘，已修复；第二轮复审的两处记录事实也已更正；代码与判据未返工）。
- 跨步债务：新增 open 0 条；本步负责的 open 清零 1/1（D-048 已 fixed）。
- 阻断解除条件：—
- 剩余差异：
  - Quick 仍有一处 `phase is DEALING` 幂等守卫（D-055，closed，不构成第二套阶段规则）。
  - 与本步无关的 D-046、D-011 等仍按原责任步骤处理。
- 证据位置：本行、`test_results/pg05/C3/dual-end.txt`、`dual-end-before.txt`、`dual_end.py`、`integration.log`、`unittest-target.log`、`integration-unit.log`、`reproof.txt`、`reproof.py`、`inspection.txt`；审查产物 `review-unittest-ui.log`、`review-unittest-integration.log`、`review-dual-end.txt`、`review-layer-integration.log`、`review-inspection.txt`。


### D0 · 建立独立路径基线门禁

- 步骤类别：新契约（共享 API / 状态机）——门禁契约。
- 基线 commit：`2906f88b2e528a333079b4833294c24e10f4b253`（HEAD；审查范围为该提交到工作树；开始前工作树干净）。
- 项目契约与运行时：按根 `AGENTS.md` 与 `.env` 的 `AUTO_TEST_PYTHON=D:\Anaconda\envs\Auto_test\python.exe`，实测 Python 3.11.18；依赖按 `requirements.lock.txt`，未安装或升级；Qt 用例离屏。
- 实际修改文件：
  - `tests/support/presentation_imports.py`：新增 `ImportBinding`、`module_import_bindings`、`module_level_closure`；`import_targets` 改为复用同一解析；`module_file` 增加可选 `root`（反证夹具用）。
  - `tests/support/independent_path_probe.py`（新增）：独立路径入口、禁止目标分类、模块级/惰性边扫描、45 条静态基线、20 条运行时基线、独立进程装配探针与比对。
  - `tests/ui/test_independent_path_dependencies.py`（新增）：静态门禁、基线行形状、惰性调用条件、运行时装配、注入反证 5 个用例。
  - `tests/test_presentation_boundaries.py`：新增 `IndependentPathDependencyTests`，让每条分层命令也跑同一静态门禁。
  - 声明的 4 个文件均有实际修改，无范围外文件。
- 判据与结果：
  - 命令判定：`& $python -m unittest tests.ui.test_independent_path_dependencies -v` → 退出码 0，`Ran 5 tests ... OK`；`& $python tools/run_tests.py --layer ui` → 退出码 0，编译检查、依赖锁与仓库门禁全过，`Ran 1884 tests ... OK`（命令原文、耗时与审查复跑见步骤证据）。
  - 反证判定：临时合成包注入 `quick.workspace -> PySide6.QtWidgets` 模块级边后门禁失败并输出 `presentation/qt/quick/workspace.py:2`；撤销后 `real_gate_failures=0`。审查者在真实 `presentation` 树副本上以真实基线复跑同结论。
  - 清单核对：静态基线 45 行逐行含模块、边、种类、调用条件、符号与移除步骤，分布 D1 3 / D2a 3 / D2b 2 / D2c 2 / D2d 3 / D2e 2 / D2f 3 / D3 4 / D3b 4 / D4 6 / D5 6 / D6 1 / D7 6；运行时基线 20 行。
- 反证：见上「反证判定」；本步建立新契约，旧路径不可达不适用。
- 未授权决定：D-062、D-063。
- 计划澄清/范围偏差：
  - 计划澄清（版本化基线落点）：证据落点写 `test_results/pg05/D0/baseline.json`（已忽略），计划 §96 又要求长期基线有版本化位置；按保守原则把基线数据放进 `tests/support/independent_path_probe.py`（随代码入库），证据目录保留同内容副本。影响 D1～D7：各步删除基线行时改版本化常量。
  - 计划澄清（禁止目标的可执行定义）：模块级边指向 Qt Widgets/QuickWidgets 绑定、`quick/host.py`、`pages.py`/`main_window.py`，或指向“直接导入上述绑定/QuickHost”的宿主模块；函数内导入记为 `lazy` 并登记调用条件，只由独立进程判定。未扩大计划口径，未放宽门禁。
  - 计划澄清（静态入口）：只取 `quick/configuration_window.py`；`quick/application_window.py` 是它直接导入的加载器，模块级闭包自动覆盖其自身与全部导入。
  - 计划澄清（运行时探针）：离屏 `QGuiApplication` + `load_application_window` 实际加载 QML 与注册类型，以 stub 表单避免触碰真实后端；生产 `build_configuration_window` 的初始化/导航惰性导入留 D7 实际装配验收（D-063）。
  - 计划澄清（反证夹具）：反证在临时目录合成最小 `presentation/qt/quick` 包，不修改受版本控制文件；另留 `negative_probe.py` 打印失败信息。
  - 计划澄清（导入解析复用）：`import_targets` 改为复用 `module_import_bindings`，既有 `tests/ui/test_presentation_imports.py` 全过，输出语义不变。
  - 范围偏差：无。声明 4 个文件 = 实际 4 个文件。
- 判定：非阻断（首轮审查仅记录项；D-059 已在本步修正并增量复核通过）。
- 跨步债务：新增 open 2 条（D-060、D-063）；本步负责的 open 清零 0/0。
- 阻断解除条件：—
- 剩余差异：
  - D7 清零前需先修订计划范围：`connection_worker_binding`、`scan_card`、`stage_result_selection`、`quick/theme.py` 的源模块不在 D7 修改范围（D-060）。
  - 运行时探针的 stub 装配未覆盖生产初始化/导航触发的惰性导入，由 D7 实际装配判据覆盖（D-063）。
  - D-061 已核关闭：闭包外页面工厂惰性边不在独立路径调用，D6 后 `pages` 离开闭包，运行时实测未加载。
- 证据位置：本行、`test_results/pg05/D0/record.md`、`test_results/pg05/D0/baseline.json`、`gate.log`、`ui.log`、`negative.log`、`boundaries.log`；版本化基线在 `tests/support/independent_path_probe.py`；审查复跑 `test_results/pg05/D0/review_*`。

### D1 · 分离阶段条适配器

- 步骤类别：纯搬移 / 重命名。
- 基线 commit：`21787abed5fbd87355fc9b58f283ffcae0b145b4`（HEAD；审查范围为该提交到工作树；开始前工作树干净，执行与审查期间 HEAD 未变）。
- 项目契约与运行时：按根 `AGENTS.md` 与 `.env` 的 `AUTO_TEST_PYTHON=D:\Anaconda\envs\Auto_test\python.exe`，实测 Python 3.11.18；依赖按 `requirements.lock.txt`，未安装或升级；Qt 用例离屏。
- 实际修改文件：
  - 新增 `presentation/qt/quick/stage_rail_adapter.py`：迁入 `StageItem`、`StageRailAdapter`、`stage_rail_theme()`；只导入 QtCore/QtGui、`measurement_stage`、`theme`、`quick.theme`，不导入 `QuickHost`/`QWidget`。
  - `presentation/qt/quick/stage_rail.py`：只保留 `QuickStageRail` QWidget 宿主与装配导入；`__all__` 收敛为 `["QuickStageRail"]`；删除迁出定义及随之无用的 `QObject`/`Property`/`Slot`/`QFont`/字体与 `quick_theme` 导入。
  - `presentation/qt/quick/workspace.py`：机械改指 `from .stage_rail_adapter import StageRailAdapter, stage_rail_theme`。
  - `tests/ui/test_quick_stage_rail.py`：机械拆分导入（`QuickStageRail` 仍来自宿主，`stage_rail_theme` 改指适配器）。
  - `tests/support/independent_path_probe.py`：删除 D0 基线中 `stage_rail` 相关 3 条静态行与 1 条运行时行（范围外，D0 澄清授权，见 D-065）。
  - `tests/ui/test_measurement_workspace.py`：经复核无需改动，按计划允许保持不变。
- 判据与结果：
  - 命令判定：通过——目标两模块 29 项 `OK`，改动前基线同为 29 项；阶段选择、禁用、状态摘要与动态布局用例断言未改。
  - 比对判定：AST 等价 `moved=3 stayed=1 added=1 failures=0`，4 项全部 `equal`，旧侧 4 个顶层定义 100% 分类、三侧均无函数内导入被忽略；迁移前后 verbose 输出逐行一致（`diff=0`）。
  - 清单核对：独立路径门禁 5 项 `OK`；D0 基线 `stage_rail` 相关 3 条静态行与 1 条运行时行已删除（当前 42 静态 / 19 运行时）；`imports.txt` 显示宿主只剩 `QuickStageRail` 的 2 处消费者。
  - 命令原文、退出码与耗时见步骤证据。
- 反证：
  - 单一实现：3 个迁出符号在 `presentation/` 各只有 1 处定义且都在适配器；宿主 `StageItem` 无绑定，`StageRailAdapter`/`stage_rail_theme` 与适配器同一对象，`workspace` 直接取适配器对象（`reproof.txt`）。
  - 旧路径不可达：`quick.stage_rail` 不在独立进程 `sys.modules`（`runtime_loaded_hosts=[]`），静态闭包亦不再含该模块；宿主零迁出定义（`closure.txt`、`ast.txt`）。
  - 适配器直接导入无 `QtWidgets`/`QtQuickWidgets`/`quick.host`（`direct_forbidden=[]`）；`PySide6.QtWidgets` 仅经既有 `quick.theme -> scan_card`（D7 行）间接到达，本步未新增。
- 未授权决定：D-066。
- 计划澄清/范围偏差：
  - 范围偏差：`tests/support/independent_path_probe.py` 删基线行（D-065），D0 计划澄清预先授权。
  - 计划澄清：适配器运行时闭包仍经 `quick.theme -> scan_card` 间接到 `PySide6.QtWidgets`；该边属 D0 基线 D7 行，本步未新增，适配器直接导入已清洁，门禁按模块级/直接绑定口径通过，未放宽。
  - 范围内文件 `tests/ui/test_measurement_workspace.py` 复核无需改动，未产生 diff。
- 判定：非阻断
- 跨步债务：新增 open 0 条；本步负责的 open 清零 0/0。
- 阻断解除条件：—
- 剩余差异：
  - 适配器到 `PySide6.QtWidgets` 的间接闭包（`quick.theme -> scan_card`）仍按 D0 基线留待 D7 清零（D-060/D-063 责任在 D7），本步不处置。
  - 宿主仍以装配导入绑定可再取 `StageRailAdapter`/`stage_rail_theme`，非对外导出（`__all__` 已收窄，D-066）。
- 证据位置：本行、`test_results/pg05/D1/record.md`（命令原文与退出码）、`ast.txt`、`ast_compare.py`、`case-diff.txt`、`compare_cases.py`、`gate.log`、`gate-before.log`、`closure.txt`、`adapter_closure.py`、`reproof.txt`、`reproof.py`、`imports.txt`、`baseline-after.json`、`ui.log`、`unittest-before.log`、`unittest-after.log`；审查复跑 `test_results/pg05/D1/review-*.log`；长期基线在 `tests/support/independent_path_probe.py`。

### D2a · 分离进度适配器

- 步骤类别：纯搬移 / 重命名。
- 基线 commit：`39fb4528dd0bde4383e0342b2ae41f90e3322eb8`（HEAD；审查范围为该提交到工作树；开始前工作树干净，执行与审查期间 HEAD 未变）。
- 项目契约与运行时：按根 `AGENTS.md` 与 `.env` 的 `AUTO_TEST_PYTHON=D:\Anaconda\envs\Auto_test\python.exe`，实测 Python 3.11.18；依赖按 `requirements.lock.txt`，未安装或升级；Qt 用例离屏。
- 实际修改文件：
  - 新增 `presentation/qt/quick/workspace_progress_adapter.py`：迁入 `ProgressAdapter` 及其 `math`/`QtCore`/`TOKENS` 导入；不导入 `QuickHost`/`QWidget`。
  - `presentation/qt/quick/workspace_progress.py`：只保留 `MeasurementProgressHairline` QWidget 宿主与装配导入（`ProgressAdapter` 改从适配器导入）；删除迁出定义及随之无用的 `math`/`QObject`/`Property`/`Signal`/`QWidget`/`TOKENS` 导入。
  - `presentation/qt/quick/workspace.py`：机械改指 `from .workspace_progress_adapter import ProgressAdapter`。
  - `tests/support/independent_path_probe.py`：删除 D0 基线中进度适配器相关 3 条静态行与 1 条运行时行（范围外，D0 澄清授权，见 D-067）。
  - `tests/ui/test_measurement_workspace.py`：经复核无需改动，按计划允许保持不变。
- 判据与结果：
  - 命令判定：通过——目标 UI 模块 21 项 `OK`，改动前基线同为 21 项；接线两模块 147 项 `OK`，改动前同为 147 项；用例断言未改。
  - 比对判定：AST 等价 `moved=1 stayed=1 added=0 failures=0`，2 项全部 `equal`，旧侧 2 个顶层定义 100% 分类、三侧均无函数内导入被忽略；迁移前后 verbose 输出 `unittest diff=0`、`integration diff=0`（唯一每次运行生成的瞬时运行 id 归一化为 `<run-id>`，断言文本未改）。
  - 清单核对：独立路径门禁 5 项 `OK`；D0 基线进度相关 3 条静态行与 1 条运行时行已删除（当前 39 静态 / 18 运行时）；`quick/workspace.py:24` 直接导入适配器。
  - 命令原文、退出码与耗时见步骤证据。
- 反证：
  - 单一实现：`ProgressAdapter` 在 `presentation/` 只有 1 处定义且在适配器；宿主同名绑定与适配器同一对象，`workspace` 直接取适配器对象（`reproof.txt`）。
  - 旧路径不可达：`quick.workspace_progress` 不在独立进程 `sys.modules`（`runtime_loaded_hosts=[]`），静态闭包亦不再含该模块；宿主零迁出定义（`closure.txt`、`ast.txt`）。
  - 独立状态：宿主与工作台各自创建 `ProgressAdapter(self)`，两实例观察值 `[True, 42, False, 0]` 互不覆盖；适配器无计时器（`reproof.txt`）。
  - 适配器直接导入无 `QtWidgets`/`QtQuickWidgets`/`quick.host`（`direct_forbidden=[]`），且 `PySide6.QtWidgets` 不在其运行时闭包。
- 未授权决定：无。
- 计划澄清/范围偏差：D-067（基线行删除，closed）；D-068（证据落点文件名与台账落盘，已 fixed）。
- 判定：非阻断
- 跨步债务：新增 open 0 条；本步负责的 open 清零 0/0。
- 阻断解除条件：—
- 剩余差异：
  - D-060、D-063 仍 `open`，责任在 D7；本步不处置。
- 证据位置：本行、`test_results/pg05/D2a/record.md`（命令原文与退出码）、`ast.txt`、`ast_compare.py`、`case-diff.txt`、`compare_cases.py`、`gate.log`、`gate-before.log`、`closure.txt`、`adapter_closure.py`、`reproof.txt`、`reproof.py`、`imports.txt`、`baseline-after.json`、`integration.log`、`integration-before.log`、`unittest-before.log`、`unittest-after.log`、`ui.log`；审查复跑 `test_results/pg05/D2a/reviewer-*`；长期基线在 `tests/support/independent_path_probe.py`。

### D2b · 分离模式徽标适配器

- 步骤类别：纯搬移 / 重命名。
- 基线 commit：`6b2cd6c06d40a769da380910defe1188d0190ceb`（HEAD；审查范围为该提交到工作树；开始前工作树干净，执行与审查期间 HEAD 未变）。
- 项目契约与运行时：按根 `AGENTS.md` 与 `.env` 的 `AUTO_TEST_PYTHON=D:\Anaconda\envs\Auto_test\python.exe`，实测 Python 3.11.18；依赖按 `requirements.lock.txt`，未安装或升级；Qt 用例离屏。
- 实际修改文件：
  - 新增 `presentation/qt/quick/workspace_status_adapter.py`：迁入 `BadgeAdapter` 及其 `QObject`/`Property`/`Signal` 与 `TOKENS` 导入；不导入 `QuickHost`/`QWidget`，不调用也不重写 `mode_text()`。
  - `presentation/qt/quick/workspace_status.py`：只保留 `WorkspaceStatusBadge` QWidget 宿主与装配导入（`BadgeAdapter` 改从适配器导入），删除迁出定义及随之无用的 `QObject`/`Property`/`Signal` 导入；模块文档改为分工说明。
  - `presentation/qt/quick/workspace.py`：机械改指 `from .workspace_status_adapter import BadgeAdapter`。
  - `tests/support/independent_path_probe.py`：删除 D0 基线中徽标相关 2 条静态行与 1 条运行时行（范围外，D0 澄清授权，见 D-069）。
  - `tests/ui/test_status_realtime.py`：经复核无需改动，按计划允许保持不变。
- 判据与结果：
  - 命令判定：通过——`tests.ui.test_status_realtime` 15 项 `OK`（判据指定命令）；补充 UI 徽标/驱放/模式用例 70 项 `OK`，改动前基线同为 70 项；仿真运行接线 9 项 `OK`，改动前同为 9 项；用例断言未改。
  - 比对判定：AST 等价 `moved=1 stayed=1 added=0 failures=0`，2 项全部 `equal`，旧侧 2 个顶层定义 100% 分类、三侧均无函数内导入被忽略；迁移前后 verbose 输出 `unittest diff=0`、`integration diff=0`。
  - 清单核对：独立路径门禁 5 项 `OK`；D0 基线徽标相关 2 条静态行与 1 条运行时行已删除（当前 37 静态 / 17 运行时）；`quick/workspace.py:25` 直接导入适配器。
  - 命令原文、退出码与耗时见步骤证据。
- 反证：
  - 单一实现：`BadgeAdapter` 在 `presentation/` 只有 1 处定义且在适配器；宿主与工作台同名绑定与适配器同一对象，`workspace` 直接取适配器对象（`reproof.txt`）。
  - 旧路径不可达：`quick.workspace_status` 不在独立进程 `sys.modules`，也不在模块级闭包；宿主零迁出定义（`closure.txt`、`ast.txt`）。
  - 文案不分叉：`mode_text` 仍只有 `workspace_state.py:74` 一份，适配器无模式字面量；两实例文案 `[无驱放测试, 有驱放测试]` 互不覆盖且等于 `mode_text()` 输出（`reproof.txt`）。
  - 适配器直接导入无 `QtWidgets`/`QtQuickWidgets`/`quick.host`（`direct_forbidden=[]`），运行时不加载宿主模块。
- 未授权决定：无。宿主保留构造所需的 `BadgeAdapter` 导入绑定属装配（非对外再导出承诺）；两个模块 docstring 改写为分工说明。
- 计划澄清/范围偏差：D-069（基线行删除，closed）。
- 判定：非阻断
- 跨步债务：新增 open 0 条；本步负责的 open 清零 0/0。
- 阻断解除条件：—
- 剩余差异：
  - D-060、D-063 仍 `open`，责任在 D7；本步不处置。
  - `tests/ui/test_status_realtime.py` 在修改范围内但复核无需改动，未产生 diff。
- 证据位置：本行、`test_results/pg05/D2b/record.md`（命令原文与退出码）、`ast.txt`、`ast_compare.py`、`case-diff.txt`、`compare_cases.py`、`gate.log`、`gate-before.log`、`closure.txt`、`adapter_closure.py`、`reproof.txt`、`reproof.py`、`imports.txt`、`baseline-after.json`、`integration.log`、`integration-before.log`、`unittest-before.log`、`unittest-after.log`、`unittest-required.log`、`ui.log`；审查复跑 `test_results/pg05/D2b/review-*`；长期基线在 `tests/support/independent_path_probe.py`。



### D2c · 分离结果选择适配器

- 步骤类别：纯搬移 / 重命名。
- 基线 commit：`84255f0c4ae82b6a886df7afeeb0222c02e80c0c`（HEAD；审查范围为该提交到工作树；开始前工作树干净，执行与审查期间 HEAD 未变）。
- 项目契约与运行时：按根 `AGENTS.md` 与 `.env` 的 `AUTO_TEST_PYTHON=D:\Anaconda\envs\Auto_test\python.exe`，实测 Python 3.11.18；依赖按 `requirements.lock.txt`，未安装或升级；Qt 用例离屏。
- 实际修改文件：
  - 新增 `presentation/qt/quick/stage_result_picker_adapter.py`：原文迁入 `PickerAdapter` 及 `QObject`/`QUrl`/`Signal`/`Slot` 导入；不导入 `QuickHost`/`QWidget`。
  - `presentation/qt/quick/stage_result_picker.py`：只保留 `StageResultPicker` QWidget 宿主与装配导入（`PickerAdapter` 改从适配器导入），删除迁出定义及随之无用的 `QObject`/`Slot` 导入；模块文档改为分工说明。
  - `presentation/qt/quick/workspace.py`：机械改指 `from .stage_result_picker_adapter import PickerAdapter`。
  - `tests/support/independent_path_probe.py`：删除 D0 基线中选择器相关 2 条静态行与 1 条运行时行（范围外，D0 澄清授权，见 D-070）。
  - `presentation/qt/main_window.py`、`tests/integration/test_stage_result_file_selection.py`：在修改范围内但复核无需改动，未产生 diff。
- 判据与结果：
  - 命令判定：通过——计划指定 `tests.integration.test_stage_result_file_selection` 4 项 `OK`，改动前同为 4 项；选择协议接线 `tests.integration.test_independent_configuration_wizard` 54 项 `OK`，改动前同为 54 项；用例断言未改。
  - 比对判定：AST 等价 `moved=1 stayed=1 added=0 failures=0`，2 项全部 `equal`，旧侧 2 个顶层定义 100% 分类、三侧均无函数内导入被忽略；迁移前后 verbose 输出 `unittest diff=0`（158/158 行）、`integration diff=0`（8/8 行），唯一每次运行生成的瞬时运行 id 归一化为 `<run-id>`，断言文本未改。
  - 清单核对：独立路径门禁 5 项 `OK`；D0 基线选择器相关 2 条静态行与 1 条运行时行已删除（当前 35 静态 / 16 运行时）；`quick/workspace.py:21` 直接导入适配器。
  - 命令原文、退出码与耗时见步骤证据。
- 反证：
  - 单一实现：`PickerAdapter` 在 `presentation/` 只有 1 处定义且在适配器；宿主与工作台同名绑定与适配器同一类对象，`workspace` 直接取适配器对象（`reproof.txt`）。
  - 旧路径不可达：`quick.stage_result_picker` 不在独立进程 `sys.modules`，也不在模块级闭包；宿主零迁出定义（`closure.txt`、`ast.txt`）。
  - 协议与状态：迁移后 `open`/`selectedFile`/`cancel` 与三个信号发射值同基线；调用后适配器实例无新增属性，不持有文件列表或路径副本；迟到选择的运行身份复核仍在 `workspace.py:179` 且本步无改动（`reproof.txt`）。
  - 适配器直接导入只有 `PySide6.QtCore`，无 `QtWidgets`/`QtQuickWidgets`/`quick.host`（`direct_forbidden=[]`、`runtime_loaded_hosts=[]`、`transitive_QtWidgets=False`）。
- 未授权决定：无。
- 计划澄清/范围偏差：D-070（基线行删除，closed）；`main_window.py` 与 `tests/integration/test_stage_result_file_selection.py` 复核无需改动。
- 判定：非阻断
- 跨步债务：新增 open 0 条；本步负责的 open 清零 0/0。
- 阻断解除条件：—
- 剩余差异：
  - D-060、D-063 仍 `open`，责任在 D7；本步不处置。
  - `StageResultPicker` 宿主仍以装配导入绑定可再取 `PickerAdapter`，非对外导出承诺，随 H11 退役自然清零。
- 证据位置：本行、`test_results/pg05/D2c/record.md`（命令原文与退出码）、`ast.txt`、`ast_compare.py`、`case-diff.txt`、`compare_cases.py`、`gate.log`、`gate-before.log`、`closure.txt`、`adapter_closure.py`、`reproof.txt`、`reproof.py`、`imports.txt`、`baseline-after.json`、`integration.log`、`integration-before.log`、`unittest-before.log`、`unittest-after.log`、`ui.log`；审查复跑 `test_results/pg05/D2c/review-*`；长期基线在 `tests/support/independent_path_probe.py`。

### D2d · 分离状态行适配器

- 步骤类别：纯搬移 / 重命名。
- 基线 commit：`64886a172bc35c4bf2ea10bf4fb1cd6c48adb883`（HEAD；审查范围为该提交到工作树；开始前工作树干净，执行与审查期间 HEAD 未变）。
- 项目契约与运行时：按根 `AGENTS.md` 与 `.env` 的 `AUTO_TEST_PYTHON=D:\Anaconda\envs\Auto_test\python.exe`，实测 Python 3.11.18；依赖按 `requirements.lock.txt`，未安装或升级；Qt 用例离屏。
- 实际修改文件：
  - 新增 `presentation/qt/quick/status_line_adapter.py`：原文迁入 `StatusAdapter` 及 `html.escape`、`QObject`/`Property`/`Signal`、`TOKENS` 导入；不导入 `QFrame`/`QuickHost`，运行时不加载 `QtWidgets`。
  - `presentation/qt/quick/status_line.py`：只保留 `StatusPanel` QWidget 宿主与 `_StatusProxy`，`StatusAdapter` 改从适配器导入；删除迁出定义及随之无用的 `html`/`QObject`/`Property`/`Signal`/`TOKENS` 导入；模块文档改为分工说明。
  - `presentation/qt/quick/workspace.py`：机械改指 `from .status_line_adapter import StatusAdapter`。
  - `tests/support/independent_path_probe.py`：删除 D0 基线中状态行相关 3 条静态行与 1 条运行时行（范围外，D0 澄清授权，见 D-071）。
  - `presentation/qt/status_panel.py`、`presentation/qt/main_window.py`、`tests/ui/test_status_realtime.py`、`tests/ui/test_main_window.py`：在修改范围内但复核无需改动，未产生 diff（`StatusPanel` 经 `QuickStatusPanel` 间接使用同一适配器，Widgets 装配与测试断言不变）。
- 判据与结果：
  - 命令判定：通过——计划指定目标两模块 69 项 `OK`，改动前同为 69 项；`tools/run_tests.py --layer ui` 退出码 0，编译检查、依赖锁与仓库门禁全过，`Ran 1884 tests ... OK`。
  - 比对判定：AST 等价 `moved=1 stayed=2 added=0 failures=0`，3 项全部 `equal`，旧侧 3 个顶层定义 100% 分类、三侧均无函数内导入被忽略；迁移前后 verbose 输出 `diff=0`（84/84 行，仅归一化运行耗时）。
  - 清单核对：独立路径门禁 5 项 `OK`；D0 基线状态行相关 3 条静态行与 1 条运行时行已删除（静态 35→32 / 运行时 16→15）；`quick/workspace.py:23` 直接导入适配器；适配器子进程闭包 `direct_forbidden=[]`、`runtime_forbidden=[]`。
  - 命令原文、退出码与耗时见步骤证据。
- 反证：
  - 单一实现：`StatusAdapter` 在 `presentation/` 只有 1 处定义且在适配器；宿主 `status_line.py` 与 `workspace` 的导入绑定与适配器同一对象（`reproof.txt`）。
  - 旧路径不可达：`quick.status_line` 不在独立进程 `sys.modules`，也不在模块级闭包；宿主零迁出定义（`closure.txt`、`ast.txt`）。
  - 状态不分叉：两个适配器实例分别持有 `_text`/`messages_list`/`_history`，一侧清空不影响另一侧；tooltip 转义仍为 `html.escape` + `<br>`（`reproof.txt`）。
  - 无宿主依赖：适配器直接导入与运行时闭包均无 `QFrame`/`QuickHost`/`QtWidgets`，也没有 `quick.status_line`。
- 未授权决定：无。宿主 docstring 改写为分工说明、迁移后无用导入移除属搬移附带；无新增分支、默认值、参数或测试调整。
- 计划澄清/范围偏差：
  - 计划澄清 #1：`status_panel.py` 的 `StatusPanel` 继承 `quick/status_line.py` 的 QWidget 宿主、经 `QuickStatusPanel` 使用同一适配器，故未直接导入适配器；符合“宿主留在各自原模块并显式引用适配器”（适配器引用在 `quick/status_line.py`）。
  - 计划澄清 #2：`status_panel.py` 中 `_single_line`/`_tooltip`/`_TOOLTIP_HISTORY`/`_MAX_MESSAGES` 为基线即存在的未引用代码，本步未扩大范围处理。
  - 计划澄清 #3：`quick/status_line.py` 宿主仍导入 `QuickHost`，但独立路径不再到达该宿主；D0 对应基线行随边消失删除，门禁取证。
  - 范围偏差：`tests/support/independent_path_probe.py` 删基线行（D-071），D0 计划澄清预先授权。
- 判定：非阻断
- 跨步债务：新增 open 0 条；本步负责的 open 清零 0/0。
- 阻断解除条件：—
- 剩余差异：
  - D-060、D-063 仍 `open`，责任在 D7；本步不处置。
  - `presentation/qt/status_panel.py`、`main_window.py` 与两个测试文件在修改范围内但复核无需改动，未产生 diff。
  - `quick.status_line` 宿主仍以导入绑定可再取 `StatusAdapter`，非对外导出承诺，随 Widgets 宿主退役自然清零。
- 证据位置：本行、`test_results/pg05/D2d/record.md`（命令原文与退出码）、`ast.txt`、`ast_compare.py`、`case-diff.txt`、`compare_cases.py`、`gate.log`、`closure.txt`、`adapter_closure.py`、`reproof.txt`、`reproof.py`、`imports.txt`、`baseline-after.log`、`baseline-after.json`、`ui.log`；审查复跑 `test_results/pg05/D2d/review-*`；长期基线在 `tests/support/independent_path_probe.py`。

### D2e · 分离测量控制适配器

- 步骤类别：纯搬移 / 重命名。
- 基线 commit：`247741fbca9b47dcb9d7c808926b6abd8fbdccfc`（HEAD；审查范围为该提交到工作树；开始前工作树干净，执行与审查期间 HEAD 未变）。
- 项目契约与运行时：按根 `AGENTS.md` 与 `.env` 的 `AUTO_TEST_PYTHON=D:\Anaconda\envs\Auto_test\python.exe`，实测 Python 3.11.18；依赖按 `requirements.lock.txt`，未安装或升级；Qt 用例离屏。
- 实际修改文件：
  - 新增 `presentation/qt/quick/measurement_controls_adapter.py`：原文迁入 `_STATUS_TEXT`、`ControlAdapter` 及 `QObject`/`Property`/`Signal`/`Slot`、`MeasurementStatus` 导入；不导入 `QuickHost`，运行时不加载 `QtWidgets`。
  - `presentation/qt/quick/measurement_controls.py`：只保留 `QuickMeasurementControls` 宿主与 `_QuickActionProxy`，`ControlAdapter` 改从适配器导入；删除迁出定义及随之无用的 `QObject`/`Property`/`Signal`/`Slot`/`MeasurementStatus` 导入；模块文档改为分工说明。
  - `presentation/qt/quick/measurement_session.py`：机械改指 `from .measurement_controls_adapter import ControlAdapter`。
  - `tests/support/independent_path_probe.py`：删除 D0 基线中测量控制相关 2 条静态行与 1 条运行时行（范围外，D0 澄清授权，见 D-072）。
  - `presentation/qt/cable_loss_page.py`、`presentation/qt/driver_mapping_page.py`、`presentation/qt/amplifier_page.py`、`tests/ui/test_measurement_controls.py`：在修改范围内但复核无需改动，未产生 diff（三页经宿主 `.adapter` 消费同一适配器，直接导入会成未使用导入；改测试会改变断言面）。
- 判据与结果：
  - 命令判定：通过——计划指定四模块 131 项 `OK`，改动前同为 131 项；`tools/run_tests.py --layer ui` 退出码 0，编译检查、依赖锁与仓库门禁全过，`Ran 1884 tests ... OK`。
  - 比对判定：AST 等价 `moved=2 stayed=2 added=0 failures=0`，4 项全部 `equal`，旧侧 4 个顶层定义 100% 分类、三侧均无函数内导入被忽略；迁移前后 verbose 输出 `diff=0`（143/143 行，仅归一化运行耗时）。
  - 清单核对：独立路径门禁 5 项 `OK`；D0 测量控制相关 2 条静态行与 1 条运行时行已删除（静态 32→30 / 运行时 15→14）；`quick/measurement_session.py:36` 直接导入适配器；适配器子进程闭包 `direct_forbidden=[]`、`runtime_forbidden=[]`。三页直接导入项按计划冲突解释（D-073）。
  - 命令原文、退出码与耗时见步骤证据。
- 反证：
  - 单一实现：`ControlAdapter` 与 `_STATUS_TEXT` 在 `presentation/` 各只有 1 处定义且在适配器；宿主与 `measurement_session` 的导入绑定与适配器同一对象（`reproof.txt`）。
  - 旧路径不可达：`quick.measurement_controls` 不在独立进程 `sys.modules`，也不在模块级闭包；适配器闭包不含 `quick.host`/`QtWidgets`（`closure.txt`、`reproof.txt`）。
  - 实例不分叉：两个适配器实例各持 `_state`，一侧 `publish` 不改另一侧；按钮可用性、状态文案与确认文案与迁移前一致。
- 未授权决定：无。宿主 docstring 改写为分工说明、迁移后无用导入移除属搬移附带；无新增分支、默认值、参数或测试调整。
- 计划澄清/范围偏差：
  - 计划冲突 #1：清单核对原文「三个 Widgets 页直接导入适配器」与源码不符；三页只 `from .quick.measurement_controls import QuickMeasurementControls` 并经 `self.quick_controls.adapter` 使用同一适配器，全仓 `ControlAdapter` 仅宿主与 `measurement_session` 引用。按保守原则只迁出并改指 `measurement_session`（D-073，审查接受）。
  - 范围偏差 #2：`tests/support/independent_path_probe.py` 删基线行（D-072），D0 计划澄清预先授权。
  - 文档 #3：审查发现 `reproof.py` 的闭包适配器项初版未计入 `failures`，已修并复跑 `failures=0`（D-075）。
- 判定：非阻断
- 跨步债务：新增 open 0 条；本步负责的 open 清零 0/0。
- 阻断解除条件：—
- 剩余差异：
  - D-060、D-063 仍 `open`，责任在 D7；本步不处置。
  - `presentation/qt/cable_loss_page.py`、`driver_mapping_page.py`、`amplifier_page.py` 与 `tests/ui/test_measurement_controls.py` 在修改范围内但复核无需改动，未产生 diff。
  - 宿主 `measurement_controls.py` 仍以导入绑定可再取 `ControlAdapter`，非对外导出承诺，随 Widgets 宿主退役自然清零。
- 证据位置：本行、`test_results/pg05/D2e/record.md`（命令原文与退出码）、`ast.txt`、`ast_compare.py`、`case-diff.txt`、`compare_cases.py`、`gate.log`、`closure.txt`、`adapter_closure.py`、`reproof.txt`、`reproof.py`、`imports.txt`、`baseline-after.log`、`baseline-after.json`、`ui.log`；审查复跑 `test_results/pg05/D2e/reviewer-*`；长期基线在 `tests/support/independent_path_probe.py`。

### D2f · 分离配置快照适配器

- 步骤类别：纯搬移 / 重命名。
- 基线 commit：`1ee258e5d7d62d3207e0479de444299013251cbf`（HEAD；审查范围为该提交到工作树；开始前工作树干净，执行与审查期间 HEAD 未变）。
- 项目契约与运行时：按根 `AGENTS.md` 与 `.env` 的 `AUTO_TEST_PYTHON=D:\Anaconda\envs\Auto_test\python.exe`，实测 Python 3.11.18；依赖按 `requirements.lock.txt`，未安装或升级；Qt 用例离屏。
- 实际修改文件：
  - 新增 `presentation/qt/quick/snapshot_adapters.py`：原文迁入 `SnapshotList`、`SnapshotName` 及 `QObject`/`Property`/`Signal`/`Slot`、`..snapshot_display.format_saved_at` 导入；不导入 `QDialog`/`QWidget`/`QuickHost`/`TOKENS`。
  - `presentation/qt/quick/snapshot.py`：只保留 `_SnapshotDialog`、`SnapshotPicker`、`request_name` 与装配导入（`SnapshotList`/`SnapshotName` 改从适配器导入）；删除迁出定义及随之无用的 `QObject`/`Property`/`Signal`/`Slot`/`format_saved_at` 导入；模块 docstring 改为分工说明。
  - `presentation/qt/quick/configuration_window.py`：机械改指 `from .snapshot_adapters import SnapshotList, SnapshotName`。
  - `tests/support/independent_path_probe.py`：删除 D0 基线中 D2f 的 3 条静态行（`configuration_window -> quick.snapshot`、`quick.snapshot -> PySide6.QtWidgets`、`quick.snapshot -> quick.host`）与 1 条运行时行（范围外，D0 澄清授权，见 D-076）。
  - `tests/ui/test_snapshot_display.py`：`QuickSnapshotImportTests` 的被测文件/模块名机械改指 `snapshot_adapters`（范围外，见 D-077）。
  - `presentation/qt/configuration_snapshot_actions.py`、`tests/ui/test_configuration_snapshot_dialog.py`、`tests/ui/test_quick_restyle_forms.py`：在修改范围内但复核无需改动，未产生 diff。
- 判据与结果：
  - 命令判定：通过——计划指定 UI 两模块 6 项 `OK`（`test_quick_restyle_forms` 含 0 用例，D-080），改动前同为 6 项；`tools/run_tests.py --layer integration` 退出码 0，编译检查、依赖锁、仓库门禁与 28 个接线模块全部 `OK`，UI 1884 项 `OK`（审查实测约 426 s）。
  - 比对判定：AST 等价 `moved=2 stayed=3 added=0 failures=0`，5 项全部 `equal`，旧侧 5 个顶层定义 100% 分类、三侧均无函数内导入被忽略；迁移前后 verbose 输出 `diff=0`（UI 18/18 行、快照往返接线 35/35 行，仅归一化运行耗时与 PowerShell stderr 包装噪声）。
  - 清单核对：独立路径门禁 5 项 `OK`；D0 快照相关 3 条静态行与 1 条运行时行已删除（静态 30→27 / 运行时 14→13）；独立静态闭包含 `snapshot_adapters`、不含 `quick/snapshot`；子进程导入适配器后 `QtWidgets`/`QtQuickWidgets`/`quick.host` 未加载且无 `_SnapshotDialog`。
  - 命令原文、退出码与耗时见步骤证据。
- 反证：
  - 单一实现：`SnapshotList`/`SnapshotName` 在 `presentation/` 各只有 1 处定义且在适配器；宿主、`configuration_window` 的导入绑定与适配器同一对象，无第二份实现（`reproof.txt`）。
  - 旧路径不可达：`quick.snapshot` 不在独立路径静态闭包，导入适配器的子进程 `sys.modules` 中亦无该宿主；宿主零迁出定义（独立闭包与运行时由 `reproof.py` 复跑）。
  - 格式不分叉：适配器 `format_saved_at` 与 A2 的 `presentation.qt.snapshot_display.format_saved_at` 为同一对象，`format_saved_at` 全仓仅一处定义；列表时间显示与内置模板文案同基线。
  - 协议与状态：适配器实例各自持有快照字典与消息，`refresh` 代次键、空态、选择、取消、迟到键与命名提交行为与迁移前一致（`reproof.txt`）。
- 未授权决定：D-078（宿主导入绑定可达，非对外导出）。
- 计划澄清/范围偏差：
  - 范围偏差：`tests/support/independent_path_probe.py` 删 D2f 基线行（D-076，D0 澄清预先授权）；`tests/ui/test_snapshot_display.py` 机械改指适配器（D-077，断言语义与用例数不变）。
  - 计划冲突：计划判据点名的 `tests/ui/test_quick_restyle_forms` 只含表单桩类、unittest 计 0 用例；实际快照行为覆盖由 `test_quick_configuration_wizard` 14 项与 reproof 行为项承担，文件未改、基线一致（D-080）。
  - 其余范围内的三个文件复核无需改动，未产生 diff。
- 判定：非阻断
- 跨步债务：新增 open 0 条；本步负责的 open 清零 0/0（D-079 本步 fixed）。
- 阻断解除条件：—
- 剩余差异：
  - 宿主 `quick/snapshot.py` 仍以导入绑定可再取 `SnapshotList`/`SnapshotName`（D-078，非对外导出，H11 删宿主即消失）。
  - D-060、D-063 仍 `open`，责任在 D7；本步不处置。
  - `test_results/pg05/D2f/record.md` 审查时缺失，落盘时已补写（D-079）。
- 证据位置：本行、`test_results/pg05/D2f/record.md`（命令原文与退出码）、`ast.txt`、`ast_compare.py`、`case-diff-ui.txt`、`case-diff-integration.txt`、`compare_cases.py`、`gate-before.log`、`gate.log`、`baseline-after.log`、`reproof.txt`、`reproof.py`、`unittest-before.log`、`unittest.log`、`integration-snapshot-before.log`、`integration-snapshot.log`、`integration.log`、`snapshot-display.log`；长期基线在 `tests/support/independent_path_probe.py`。

### D3 · 分离接线图渲染与对话框宿主

- 步骤类别：纯搬移 / 重命名。
- 基线 commit：`eff6bed5467197160758cd2e5d4fde613e71ab1e`（HEAD；审查范围为该提交到工作树；开始前工作树干净，执行与审查期间 HEAD 未变）。
- 项目契约与运行时：按根 `AGENTS.md` 与 `.env` 的 `AUTO_TEST_PYTHON=D:\Anaconda\envs\Auto_test\python.exe`，实测 Python 3.11.18；依赖按 `requirements.lock.txt`，未安装或升级；Qt 用例离屏。
- 实际修改文件：
  - 新增 `presentation/qt/quick/wiring_render.py`：原文迁入 `render_wiring()`；只导入 `FigureCanvasAgg`、`..connection_diagram_model.build_diagram`、`.agg_frame.agg_image`，不导入 `QDialog`/`QuickHost`/`wiring_confirmation`/`quick.plot`。
  - 新增 `presentation/qt/quick/agg_frame.py`：从 `quick/plot.py` 原文迁入 `agg_image()`；只导入 `FigureCanvasAgg` 与 `PySide6.QtGui.QImage`。
  - `presentation/qt/quick/wiring_confirmation.py`：删除 `render_wiring()`、`FigureCanvasAgg` 与 `agg_image` 导入；保留 `WiringConfirmation` QDialog 宿主与 `_WiringAdapter`，`render_wiring` 改从 `wiring_render` 导入，`FrameProvider` 仍来自 `plot`。
  - `presentation/qt/quick/wiring.py`：`render_wiring` 改从 `.wiring_render` 导入；`dialog_size` 仍来自 A3 模型，`FrameProvider` 仍来自 `plot`（D5 迁移项）。
  - `presentation/qt/quick/plot.py`：删除 `agg_image()` 定义，改为从 `.agg_frame` 导入同名对象；`FrameProvider`、`_PlotAdapter`、`_AggPlot`、`QuickPlotWidget`、`QuickPlot` 与 `logger` 保持不变（范围外机械接入，D-082）。
  - `tests/support/independent_path_probe.py`：删除 D0 基线中 D3 的 4 条静态行（`wiring -> wiring_confirmation`、`wiring_confirmation -> PySide6.QtWidgets`、`-> quick.host`、`-> quick.plot`）与 1 条运行时行（范围外，D0 澄清授权，D-083）。
  - `tests/ui/test_wiring_confirmation.py`：导入改指 `wiring_render`；缺图用例的 `agg_image` patch 目标改到 `wiring_render`；新增 4 项直接用例（渲染模块闭包、路径 1/2 帧尺寸与 A3 窗口尺寸、未知图类型、`agg_image` 单一实现），共 7 项。
- 判据与结果：
  - 命令判定：通过——改动前 `& $python -m unittest tests.ui.test_wiring_confirmation -v` 为 `Ran 3 tests ... OK`；改动后 `Ran 7 tests ... OK`（退出码 0）。`& $python tools/run_tests.py --layer integration` 退出码 0，耗时 456.7 s；编译检查、依赖锁、176 项仓库门禁、1888 项 UI、27 个接线模块全部 `OK`。
  - 比对判定：`test_results/pg05/D3/ast_compare.py` 退出码 0，`moved=2 stayed=8 added=0 failures=0`；`render_wiring`、`agg_image` 与 8 项留存定义全部 `equal`，旧侧两文件的顶层定义 10/10 已分类，函数/方法内部导入 0。固定数据渲染哈希：路径 1 帧 1200×270、SHA-256 `3ebe…`，路径 2 帧 1300×277、SHA-256 `6054…`，迁移前后逐字节相同；窗口尺寸 `920×286` / `920×280`，与 A3 历史交付记录一致（D-084）。
  - 清单核对：独立路径门禁 5 项 `OK`（含注入负例）；D0 静态行 27→23、运行时 13→12（D2f 记录为 27/13），`baseline-after.json` 不再有 `wiring_confirmation` 边；`wiring.py:7` 直接导入 `wiring_render`；旧 revision 拒绝由未改动的 `test_independent_configuration_wizard` 在 integration 复跑中覆盖。
  - 命令原文、退出码与耗时见步骤证据 `test_results/pg05/D3/record.md`。
- 反证：
  - 单一实现：`def render_wiring` 与 `def agg_image` 全仓各 1 处；`wiring_render`、`wiring_confirmation`、`wiring` 的 `render_wiring` 是同一对象；`plot`、`wiring_render` 的 `agg_image` 与 `agg_frame` 是同一对象（`reproof.txt`）。
  - 旧路径不可达：`wiring_confirmation.py` 零 `render_wiring` 定义，宿主只剩 `WiringConfirmation`/`_WiringAdapter`；旧模块已不在独立路径静态闭包与独立进程 `sys.modules` 中；`wiring_render` 闭包只含 `connection_diagram_model`、`agg_frame` 与自身，不含 `quick.host`/`wiring_confirmation`/`quick.plot`。
  - 缺图与取消：patch `agg_image` 返回空图时 `reason=连接图渲染失败：图像为空`、确认按钮禁用；取消与就绪确认行为与迁移前一致。
  - 无第二套缓存：渲染函数每次返回新 `(figure, frame, reason)`，QDialog 与 QML 浮层各自持有结果，`Wiring` 的 revision/ready 逻辑未改。
- 未授权决定：
  1. `agg_image()` 的落点从计划默认的 `quick/plot.py` 改为新增 `quick/agg_frame.py`，`quick/plot` 以同名绑定保留（D-081）。
  2. 新增用例硬编码基线帧尺寸 1200×270 / 1300×277 与窗口 920×286 / 920×280，均为基线实值，只收紧断言（D-087）。
- 计划澄清/范围偏差：
  - D-081（范围偏差，open，D5）：D5 计划文本写 `quick/plot` 保留 `agg_image()`；按“同名无宿主绑定”解释，实现落在 `agg_frame`，`quick/plot.agg_image` 仍可用且与实现同对象；D5 前需修订计划文本。
  - D-082（范围偏差，closed）：`quick/plot.py` 为迁出辅助的直接消费者，仅删除定义并改导入地址。
  - D-083（范围偏差，closed）：`tests/support/independent_path_probe.py` 删 D3 基线行，D0 澄清预先授权。
  - D-084（文档，closed）：A3 记录已从当前计划/执行记录移除，尺寸经 `ef3a52a` A3 表与独立复算核对。
  - D-085（文档，fixed）：AST 脚本初版把模块级 `logger` 当未分类，已列入 stayed 并复跑 `failures=0`。
  - D-086（文档，fixed）：审查时本行、计划勾选与 D-081～D-085 尚未落盘，落盘时补齐。
- 判定：非阻断
- 跨步债务：新增 open 1 条（D-081）；本步负责的 open 清零 0/0。
- 阻断解除条件：—
- 剩余差异：
  - D-081 仍 `open`（D5 前修订计划文本）。
  - D-060、D-063 仍 `open`，责任在 D7；本步不处置。
  - `quick/wiring.py` 仍从 `quick.plot` 取 `FrameProvider`（D0 的 D5 行），D5 迁出绘图宿主时清零。
  - `quick/wiring_confirmation.py` 仍是 Widgets 宿主（`QDialog`/`QuickHost`），由 `cable_loss_page` 使用，随 H3/H11 退役。
- 证据位置：本行、`test_results/pg05/D3/record.md`（命令原文与退出码）、`ast.txt`、`ast_compare.py`、`hashes-before.txt`、`hashes-after.txt`、`render_hashes.py`、`gate-before.log`、`gate.log`、`baseline-after.log`、`baseline-after.json`、`reproof.txt`、`reproof.py`、`imports.txt`、`imports.py`、`unittest-before.log`、`unittest.log`、`integration.log`；审查复跑 `review-unittest.log`、`review-ast.log`、`review-integration.log`、`review-hashes.txt`。长期基线在 `tests/support/independent_path_probe.py`。

### D3b · 分离线损统计模型与监控控件

- 步骤类别：纯搬移 / 重命名。
- 基线 commit：`edfad8888b787c00a7e17d6d631bf4e47c3244d6`（HEAD；审查范围为该提交到工作树；开始前 `git status --porcelain=v1 -uall` 为空，执行与审查期间 HEAD 未变）。
- 项目契约与运行时：按根 `AGENTS.md` 与 `.env` 的 `AUTO_TEST_PYTHON=D:\Anaconda\envs\Auto_test\python.exe`，实测 Python 3.11.18；依赖按 `requirements.lock.txt`，未安装或升级；Qt 用例离屏。
- 实际修改文件：
  - 新增 `presentation/qt/cable_loss_stats.py`：原文迁入 `CableLossStats`、`_format_value`、`_PLACEHOLDER`、`_STAT_ROWS`；只导入 `math`、`Iterable`、`dataclass`、`fmean`，不导入 Qt 或任何 `presentation` 模块。
  - `presentation/qt/cable_loss_monitor.py`：删除上述四项定义及 `math`/`Iterable`/`dataclass`/`fmean` 导入，改从 `.cable_loss_stats` 导入；`__all__` 由 `["CableLossMonitor", "CableLossStats"]` 收紧为 `["CableLossMonitor"]`；`CableLossMonitor`、`_CableStatCell` 与全部布局/绘制代码逐字未改。
  - `presentation/qt/cable_loss_projection.py`：`CableLossStats` 改从 `.cable_loss_stats` 导入（唯一改动）。
  - `presentation/qt/cable_loss_page.py`：`CableLossMonitor` 仍从 `.cable_loss_monitor`，`CableLossStats` 改从 `.cable_loss_stats` 导入（机械接入）。
  - `tests/support/independent_path_probe.py`：删除 D0 基线中 D3b 的 4 条静态行（`cable_loss_monitor -> PySide6.QtWidgets`、`-> readout_surface`、`cable_loss_projection -> cable_loss_monitor`、`readout_surface -> PySide6.QtWidgets`）与 2 条运行时行（`cable_loss_monitor`、`readout_surface`）；范围外，D0 澄清授权（D-088）。
  - `tests/ui/test_cable_loss_monitor.py`：`CableLossStats` 改从新模块导入；新增 2 项子进程闭包用例（统计模块自身 Qt-free；投影闭包不达 `cable_loss_monitor`/`QtWidgets`/`readout_surface`）；既有统计、监控与主题断言未改，共 52 项。
  - `tests/ui/test_cable_loss_page.py`：复核无 `CableLossStats` 直接引用，按计划「范围内无需改动时保持不变」不改。
- 判据与结果：
  - 命令判定：通过——改动前 `& $python -m unittest tests.ui.test_cable_loss_monitor tests.ui.test_cable_loss_page -v` 为 `Ran 50 tests ... OK`（`unittest-before.log`）；改动后 `Ran 52 tests ... OK`（退出码 0，`unittest.log`）。`& $python tools/run_tests.py --layer ui` 退出码 0，耗时 66.5 s；编译检查、依赖锁与 7 项仓库门禁通过，`Ran 1890 tests ... OK`（`ui.log`）。
  - 比对判定：`test_results/pg05/D3b/ast_compare.py` 退出码 0，`moved=4 stayed=2 revised=2 failures=0`；四个迁出定义与 `CableLossMonitor`/`_CableStatCell` 的新旧 SHA-256 逐项相同，旧侧 7 个顶层定义全部分类（4 moved、2 stayed、`__all__` 显式修订），函数/方法内部导入 0。统计行为基线 `stats-before.txt`/`stats-after.txt` 各 45 行，`stats_diff.py` 只归一化首行入口模块名后 `diff=0 failures=0`：覆盖 `from_values` 空/单值/多值/负零、`_format_value` 的 `None`/`-0.0`/舍入边界、四类拒绝文案及投影 `store`/`stats`/`summary`/`series`；页面的来源清理、实时与正式结果合并且用例在 52 项中未改并通过。
  - 清单核对：独立路径门禁 5 项 `OK`（`gate-before.log`、`gate.log`，含注入负例）；删行前 `gate-stale.log` 逐条报出待删的 4 静态 + 2 运行时行；D0 静态 23→19（module 22→18，lazy 1 不变）、运行时 12→10（`baseline-before.json`/`baseline-after.json`，`shape_errors=[]`）；投影子进程闭包 `forbidden=[]` 且 `CableLossStats.__module__` 为 `presentation.qt.cable_loss_stats`（`reproof.txt`）。
  - 命令原文、退出码与耗时见步骤证据 `test_results/pg05/D3b/record.md`。
- 反证：
  - 单一实现：`CableLossStats`、`_format_value`、`_STAT_ROWS`、`_PLACEHOLDER` 在新模块各 1 处、监控宿主 0 处；监控命名空间中的统计类与格式函数为同一导入绑定（`reproof.txt`）；审查者另用监控模块作为统计入口重跑行为脚本，45 行与 `stats-after.txt` 完全一致（`review-stats-from-monitor.txt`）。
  - 旧路径不可达：监控模块零统计定义与零 `fmean`/`max`/`min` 统计构造；静态与运行时闭包均不再加载 `cable_loss_monitor`/`readout_surface`；投影只改导入一行。
  - 空值与格式：`-0.0` 仍显示 `0.000`、`None` 仍显示 `—`、三位小数与四类拒绝文案逐行一致，可区分「迁移中改变舍入或空值」的实现。
  - 基线对称：门禁双向（新增边与失效行都失败），`gate-stale.log` 与删行后 `gate.log` 分别给出负例与正例，可区分「提前删行」与「代码未改」。
- 未授权决定：
  1. 监控模块 `__all__` 收紧为 `["CableLossMonitor"]`，统计类仍以导入绑定在该模块命名空间可达（自身 API 需要），但不再作为对外再导出；全仓无外部消费者，后续 H3 删除宿主时消失（D-089）。
- 计划澄清/范围偏差：
  - D-088（范围偏差，closed）：`tests/support/independent_path_probe.py` 删除 D3b 的 4 静态 + 2 运行时基线行；D0 澄清预先授权“每个 D 步骤完成后删除对应基线行”。
  - D-089（未授权决定，open，H3）：`__all__` 收紧与隐式可达；调用方=无外部调用方（仅监控模块内部使用），移除步骤=H3，验收为 H3 删除 `CableLossMonitor`/`cable_loss_monitor` 后 `git grep` 无 `from .*cable_loss_monitor import CableLossStats` 且该绑定消失。
  - D-090（文档，fixed）：证据脚本 `stats_behavior.py` 初版把 `cable1` 等字段名写成字面量，触发 `test_cable_field_names_are_confined_to_the_value_objects` 仓库门禁；改为 `f"cable{index}"` 生成后 `--layer ui` 通过，证据内容哈希不变。
- 判定：非阻断（独立审查判定：通过实现、契约与门禁；唯一修正为 D-089 责任步骤由 H9b 改为 H3，已在落盘时更正，无代码返工）。
- 跨步债务：新增 open 1 条（D-089，责任 H3）；本步负责的 open 清零 0/0。
- 阻断解除条件：—
- 剩余差异：
  - D-089 仍 `open`（H3 退役时清零）。
  - D-060、D-063 仍 `open`，责任在 D7；本步不处置。
  - `cable_loss_monitor.py` 仍是 Widgets 宿主（`QFrame`/`QLabel` 与 `readout_surface`），随 H3 退役。
  - 盲区：若将来在投影内联重写数值恰好相同的统计，固定样本无法区分；本步投影 diff 仅一行导入且对象身份一致，当前无风险。
- 证据位置：本行、`test_results/pg05/D3b/record.md`（命令原文与退出码）、`ast.txt`、`ast_compare.py`、`stats-before.txt`、`stats-after.txt`、`stats_behavior.py`、`stats_diff.py`、`stats-diff.txt`、`reproof.txt`、`reproof.py`、`gate-before.log`、`gate-stale.log`、`gate.log`、`baseline-before.json`、`baseline-after.json`、`baseline_dump.py`、`unittest-before.log`、`unittest.log`、`ui.log`、`imports.txt`、`snapshot.txt`、`review-package.md`、`review-diff.txt`；审查复跑 `review-unittest.log`、`review-ast.log`、`review-stats-diff.log`、`review-reproof.log`、`review-independent-path.log`、`review-ui.log`、`review-stats-from-monitor.txt`。长期基线在 `tests/support/independent_path_probe.py`。

### D4 · 分离 PlotFigure 与 QtAgg 控件

- 步骤类别：纯搬移 / 重命名。
- 基线 commit：`d13034b32d254d728e7a8f13dd358478cafdde49`（HEAD；审查范围为该提交到工作树；开始前工作树干净，执行与审查期间 HEAD 未变）。
- 项目契约与运行时：按根 `AGENTS.md` 与 `.env` 的 `AUTO_TEST_PYTHON=D:\Anaconda\envs\Auto_test\python.exe`，实测 Python 3.11.18；依赖按 `requirements.lock.txt`，未安装或升级；Qt 用例离屏；固定渲染哈希用 Agg，640×480、dpi 100、`Microsoft YaHei`（matplotlib 3.11.2）。
- 实际修改文件：
  - 新增 `presentation/qt/plot_figure.py`：从基线 `realtime_plot.py` 按原行段迁入 33 个顶层定义——视窗余量常量（`_VIEW_PAD_STEPS` 等 5 项）、中文字体/网格/坐标轴/标注常量（`_CJK_FONT`…`_ANNOTATION_SIDES` 9 项）、`_PanelSpec`、`_PLOT_PANELS`、两次 `_PANEL_SPECS`、`_CABLE_LOSS_PANELS`、`ALL_PANELS`/`DRIVER_MAPPING_PANELS`/`CABLE_LOSS_PANELS`、`_panel_keys`、`_PanelArtists`、`PlotTargetBand`、`compression_target_bands`、`_numeric_list`/`_indices`/`_pair`/`_padded_bounds`、`_align_annotation`、`PlotFigure`、`logger`；只导入标准库、`matplotlib.figure.Figure`、`matplotlib.text.Text`、`infrastructure.logging.app_logging.get_logger` 与 `.theme.TOKENS`，不导入 QtAgg、QWidget 或任何宿主；被迁代码逐字节未改。
  - `presentation/qt/realtime_plot.py`：962 行删减，只保留 `_BACKGROUND_DEBOUNCE_MS`/`_BACKGROUND_SHOW_DEFER_MS`、QtAgg 画布 `_DeferredCanvas` 与 `RealTimePlotWidget`（三者 AST 逐字相同）；改为从 `plot_figure` 取 `PlotFigure` 供继承，`__all__` 收窄为 `["RealTimePlotWidget"]`，不再再导出内核符号。
  - `presentation/qt/quick/plot.py`、`quick/history_session.py`、`quick/measurement_session.py`、`cable_loss_page.py`、`driver_mapping_page.py`、`visualization_page.py`：机械改指 `plot_figure`（`PlotFigure`、三组面板名、`PlotTargetBand`、`compression_target_bands`），无行为变化；页面/Quick 会话其余逻辑未动。
  - `tests/ui/test_realtime_plot.py`、`tests/ui/test_quick_plot.py`：拆分导入（宿主 `RealTimePlotWidget` 仍来自 `realtime_plot`，面板名/`PlotTargetBand` 改指 `plot_figure`），断言、容差与用例数不变。
  - 新增 `tests/ui/test_plot_figure.py`：18 个直接用例（内核闭包与无画布钩子、面板规格/校验/收窄重建、目标带校验与压缩换算、数值辅助与视窗余量、四图扫频、无输出功率回退测量点、非法 payload 不抛出、清空回待机、确定性渲染、标注跟随选中点、线损三位小数）。
  - 范围外机械接入：`tests/ui/test_cable_loss_page.py`、`tests/ui/test_visualization_page.py`、`tests/integration/test_independent_configuration_wizard.py`、`tools/benchmark_qml_plots.py` 只改导入来源（D-091）；`tests/test_static_quality_gate.py` 宽泛捕获条目随文件搬移（D-092）；`tests/support/independent_path_probe.py` 删除 D4 的 6 条静态行与 2 条运行时行（D-096）。
- 判据与结果：
  - 命令判定：`& $python -m unittest tests.ui.test_realtime_plot tests.ui.test_quick_plot -v` → 退出码 0，`Ran 41 tests ... OK`（`unittest.log`）；`& $python tools/run_tests.py --layer ui` → 退出码 0，编译检查、依赖锁与 7 项仓库门禁全过，`Ran 1908 tests ... OK`（65.50 s，`ui.log`）；`& $python -m unittest tests.ui.test_plot_figure -v` → 退出码 0，`Ran 18 tests ... OK`。
  - 比对判定（AST）：`ast_compare.py` → 退出码 0，`moved=33 stayed=4 revised=1 failures=0 unclassified=0`；33 项迁出定义与 4 项留存定义（`_DeferredCanvas`、`RealTimePlotWidget`、两个背景常量）SHA-256 逐项相同，`__all__` 显式修订（旧 5 名 → 内核 6 名 / 宿主 1 名）；基线 38 个具名顶层定义全部分类，函数/方法内部导入未忽略（`ast.txt`；审查独立复跑 `review-ast.log`）。
  - 比对判定（渲染/行为）：`render_hashes.py` 在基线 worktree（`presentation.qt.realtime_plot`）与当前树（`presentation.qt.plot_figure`）各渲染 6 帧（四图扫频、压缩目标带、隐藏动态层、线损四图、无输出功率、常数序列）；`hashes-before.txt`/`hashes-before-run2.txt`/`hashes-after.txt` 逐行相同、基线两次一致（`compare-hashes.log`）。6 个绘图/历史/可视化模块迁移前后 verbose 输出 `lines 179/179 diff=0 equal=True`（163 例，仅归一化耗时；`unittest-before.log`、`unittest-after.log`、`case-diff.txt`）。审查者另以 13 场景 82 行数值状态（xlim/ylim/轴标签/曲线/标注/目标带/收窄/重绘）双树逐行对照相同（`review-state-compare.txt`）。
  - 清单核对：`& $python -m unittest tests.ui.test_independent_path_dependencies -v` → 退出码 0，`Ran 5 tests ... OK`（含注入负例）；删行前 `gate-before.log` 亦 5 项 OK；D0 静态 19→13（module 18→12、lazy 1 不变）、运行时 10→8，源码无 `"D4"` 基线行（`imports.txt`）；`imports.txt` 并列全仓 realtime_plot 与 plot_figure 引用面：`presentation` 已零 `realtime_plot` 导入，剩余 `RealTimePlotWidget` 消费者只在 3 个测试与 1 个工具。
  - 命令原文、退出码与耗时见步骤证据 `test_results/pg05/D4/record.md`。
- 反证：`reproof.py` 12/12 ok，`failures=0`：内核子进程闭包 `QtWidgets`/`QtAgg`/`realtime_plot`/`frequency_filmstrip`/`quick.host`/`pages` 全 False；22 个消费者绑定与内核同一对象；宿主 `PlotFigure` 同一对象且无内核再导出绑定；全仓 9 类迁出符号各只有 1 处定义且在 `plot_figure.py`；`quick.plot` 子进程不再加载 `realtime_plot`/`frequency_filmstrip`。审查者自选“函数体等价但模块级绑定残留”为最可能漏项，用 `symtable` 全局名解析得 `unresolved=0`（`review-kernel-globals.txt`）并以 82 行状态对照补强。失败模式复核：①内核仍导入 QtAgg——闭包与新增用例双证为否；②第二份规格/再导出——单定义扫描与 `hasattr` 为否；③数值随搬移变化——6 帧哈希与 82 行状态一致；④提前删基线行——删行前 `gate-before.log` 与删行后 `gate.log` 双向通过。
- 未授权决定：
  1. `realtime_plot.__all__` 收窄为 `["RealTimePlotWidget"]`，内核符号不再从宿主再导出；`PlotFigure` 仅作为宿主继承所需导入绑定可达（未导出、外部零消费者）。全仓消费者已改指 `plot_figure`（D-093）。影响后续：H 阶段退役宿主时一并消失。
  2. 内核 `__all__` 新增 `PlotFigure`、`compression_target_bands` 两项（原宿主 `__all__` 未含此二者；消费面需要）。影响后续：无。
  3. `logger = get_logger(__name__)` 随迁，使“绘图更新失败”日志通道名由 `presentation.qt.realtime_plot` 变为 `presentation.qt.plot_figure`；级别、消息与捕获语义未变（唯一可观测副作用）。
- 计划澄清/范围偏差：
  - D-091（范围偏差，closed）：4 个范围外直接消费者仅改导入地址，断言/容差/用例数不变。
  - D-092（范围偏差，closed）：`BROAD_CATCH_BASELINE` 条目随文件搬移，宽泛捕获位置与语义未变。
  - D-093（未授权决定，closed）：`__all__` 收窄与无再导出，见上。
  - D-094（文档，fixed）：证据脚本 `render_hashes.py` 初版以 `"cable1"` 等字面量作 series 键，触发 `test_cable_field_names_are_confined_to_the_value_objects`（该门禁扫描根下非 `tests` 源，`test_results/**.py` 在扫描面内）；改为 `f"cable{index}"` 生成后 `--layer ui` 通过，帧哈希不变。
  - D-095（文档，fixed）：`split_module.py` 初稿经 PowerShell 文本替换中文标记失配；整文件重写后切分/拼装可复现（`parts/` + 头部内存拼装与最终文件一致）。
  - D-096（范围偏差，closed）：`tests/support/independent_path_probe.py` 删除 D4 的 6 条静态 + 2 条运行时基线行；D0 澄清预先授权“每步删对应行”。
  - D-097（文档，fixed）：计划 §73 的导入图 diff 证据补落 `imports.txt`（引用面 + 基线条数与 D4 剩余行），审查时缺失、落盘时补写。
  - 范围外新增 `tests/ui/test_plot_figure.py` 依计划 §75「迁出的模型、状态与绘制函数增加直接单元测试」；范围内 10 个文件均有实际修改。
- 判定：非阻断（审查条件仅为补 D-096、补导入清单与记录说明；代码与门禁未返工）。
- 跨步债务：新增 open 0 条（D-097 本步 fixed）；本步负责的 open 清零 0/0。D-060/D-063（D7）、D-081（D5）、D-089（H3）不受本步影响。
- 阻断解除条件：—
- 剩余差异：
  - `quick/plot.py` 的 `FrameProvider`/`agg_image` 归属与 `QuickPlotWidget` 宿主分离属 D5（D-081 仍 open，D5 前修订计划文本）。
  - Widgets 侧 `RealTimePlotWidget` 在生产装配中无导入方（生产绘图控件为 `QuickPlotWidget`），宿主保留至 H 阶段退役；本步不处置。
  - 未运行 `--layer integration`：计划 D4 判据与 AGENTS 纯 UI 口径只要求 `--layer ui`。
  - 渲染哈希依赖本机 `Microsoft YaHei`，跨机器不可比；`_place_annotation` 的 QtAgg 真实窗口几何由既有 UI 用例与 F 阶段覆盖。
- 证据位置：本行、`test_results/pg05/D4/record.md`、`baseline/realtime_plot.py`、`parts/`、`split_module.py`、`ast.txt`、`ast_compare.py`、`hashes-{before,before-run2,after}.txt`、`render_hashes.py`、`compare-hashes.log`、`unittest-before.log`、`unittest-after.log`、`compare_cases.py`、`case-diff.txt`、`unittest.log`、`gate-before.log`、`gate.log`、`ui.log`、`reproof.py`、`reproof.txt`、`imports.py`、`imports.txt`、`imports.log`、`review-package.md`、`review-diff.txt`、`review-files.txt`、`review-summary.txt`；审查复跑 `review-{unittest,unittest-baseline,ui,gate,gate-cablefield,ast,reproof,hashes-base,hashes-base-run2,hashes-now,state-base,state-now,plotfigure-unittest}.log/.txt`、`review-case-compare.txt`、`review-unittest6-*.log`、`review-state-compare.txt`、`review-kernel-globals.txt`、`review-split-repro.txt`、`review-kernel-state.py`。长期基线在 `tests/support/independent_path_probe.py`。

### D5 · 分离 QuickPlot 与 QuickPlotWidget

- 步骤类别：纯搬移 / 重命名。
- 基线 commit：`0626256c2be181a2014cbad7e1f201c8a7491e37`（HEAD；审查范围为该提交到工作树；开始前工作树干净，执行与审查期间 HEAD 未变）。
- 项目契约与运行时：按根 `AGENTS.md` 与 `.env` 的 `AUTO_TEST_PYTHON=D:\Anaconda\envs\Auto_test\python.exe`，实测 Python 3.11.18；依赖按 `requirements.lock.txt`，未安装或升级；Qt 用例离屏。
- 实际修改文件：
  - 新增 `presentation/qt/quick/plot_widget.py`：`QuickPlotWidget` 类体从基线 `quick/plot.py` 逐字迁入；只导入 `QEvent`/`Signal`、`..theme.TOKENS`、`.host.QuickHost`、`.plot._AggPlot`。
  - `presentation/qt/quick/plot.py`：删除 `QuickPlotWidget` 类与 `QEvent`、`TOKENS`、`QuickHost` 导入；`FrameProvider`、`_PlotAdapter`、`_AggPlot`、`QuickPlot`、`logger` 逐字保留。
  - 机械改指导入（直接消费者）：`presentation/qt/main_window.py`、`presentation/qt/pages.py`（`_build_cable_loss_page` 惰性导入）、`presentation/qt/visualization_page.py`、`tests/ui/test_quick_plot.py`（拆分 `QuickPlot`/`QuickPlotWidget` 导入）、`tools/benchmark_qml_plots.py`（范围外，D-098）。
  - `tests/ui/test_quick_plot.py`：新增 1 项直接用例 `test_widget_owns_image_provider_and_throttle_timer`（模块归属、provider 同一性、计时器归属/单次/100 ms、隐藏停止）；既有 7 项断言未改。
  - `tests/support/independent_path_probe.py`：删除 D0 基线中 D5 的 6 条静态行与 3 条运行时行（范围外，D-099）。
  - `docs/PG-05双前端共享内核与Widgets退役执行计划.md`：D5 执行策略一句按 D-081 修订（`agg_image()` 在 `quick/agg_frame.py`，`quick/plot.py` 只留同名绑定）。
- 判据与结果：
  - 命令判定：`& $python -m unittest tests.ui.test_quick_plot -v` → 迁移前基线 worktree `Ran 7 tests ... OK`（`unittest-before.log`），迁移后 `Ran 8 tests ... OK`（`unittest.log`）；`& $python tools/run_tests.py --layer integration` → 退出码 0，仓库门禁 `Ran 176 tests ... OK`、`tests/ui` `Ran 1909 tests ... OK`、24 个 integration 模块全 OK（`integration.log`）。
  - 比对判定（AST）：`ast_compare.py` → 退出码 0，`moved=1 stayed=5 revised=0 failures=0 unclassified=0`；`QuickPlotWidget` 摘要 `86fb034f09c778e7` 前后相同，5 个留存定义相同，无未映射定义（`ast.txt`）。
  - 比对判定（行为）：`compare_cases.py` → 迁移前已有 7 项逐项 `ok -> ok`，`added` 仅新增 1 项，`before_cases=7 after_cases=8 failures=0`（`case-diff.txt`）。
  - 清单核对：全仓 `QuickPlotWidget` 引用面全部指向 `plot_widget`；`quick/plot.py` 子进程闭包禁止命中为空；D0 门禁改码前 5 OK、删行前恰报 9 行失效、删行后 5 OK；静态 13→7、运行时 8→5、D5 行 0（`imports.txt`、`gate-before.log`、`gate-stale.log`、`gate.log`）。
  - 命令原文、退出码与耗时见步骤证据 `test_results/pg05/D5/record.md`。
- 反证：`reproof.py` `failures=0`：四类迁出/留存定义全仓各 1 处；`plot_widget._AggPlot is plot._AggPlot`；`plot` 无 `QuickHost` 绑定且运行时闭包不加载宿主/`plot_widget`/`pages`/`main_window`；`main_window`/`visualization_page`/`pages` 惰性导入与 `plot_widget.QuickPlotWidget` 同一对象，`wiring.FrameProvider is plot.FrameProvider`。审查者自选“plot 经再导出/间接路径仍暴露宿主类”和“provider 名/归属变化”，`review-probe.py` 正例 `failures=0`、负例按预期失败 1 条（`probe=PASS`），另核 `imageProvider("plotFrame") is None`、`provider_name=="plot"`、show 后计时器 active。失败模式复核：①provider/计时器——新增直接用例 + hidden/DPR 既有用例；②混合窗口旧导入——全仓 grep 与绑定同一性；③`plot` 仍导入 QuickHost——静态 + 子进程双证为否；④提前删基线行——`gate-stale`/`gate` 双向。
- 未授权决定：无新增。计划文档修订由 D-081 明确要求；新增直接用例在修改范围内（计划 §75）；删除 `QEvent`/`TOKENS`/`QuickHost` 导入是搬移必然结果。
- 计划澄清/范围偏差：
  - D-081（范围偏差，closed）：D5 计划文本按台账要求修订，`agg_image()` 归 `quick/agg_frame.py`，`quick/plot.py` 保留同名绑定；AST `equal`、三处同一对象、路径 1/2 帧哈希不变（D3 证据）。
  - D-098（范围偏差，closed）：`tools/benchmark_qml_plots.py` 仅改导入地址，机械接入。
  - D-099（范围偏差，closed）：`tests/support/independent_path_probe.py` 删除 D5 的 6 静态 + 3 运行时行；D0 澄清预先授权，机械接入。
  - D-100（文档，fixed）：`case-diff.txt` 初版为 `0/0`（基线日志重新生成后未重跑比对）；重跑后 7→8、`diff=0`。
  - D-101（文档，fixed）：审查探针 `review-probe.py` 的 `cable1` 字面量触发 `test_cable_field_names_are_confined_to_the_value_objects`；改为生成键名后 `--layer integration` 退出码 0。
- 判定：非阻断（独立审查判定：通过实现、契约与门禁；修正项仅为证据重跑与证据脚本字面量，无代码返工）。
- 跨步债务：新增 open 0 条（D-100/D-101 本步 fixed）；继承 open 1 条（D-081）已解决；本步负责的 open 清零 0/0。D-060/D-063（D7）、D-089（H3）不受本步影响。
- 阻断解除条件：—
- 剩余差异：
  - `quick/plot.py` 的 `FrameProvider` 仍被 `quick/wiring.py` 与 `plot.py` 自身消费；`QuickPlot` 仍由独立窗口直接使用，属本步保留的无宿主实现。
  - `QuickPlotWidget` 仍是 Widgets 宿主（`QQuickWidget`），随 H 阶段退役；本步只解除独立路径对它的依赖。
  - 盲区：未采固定帧渲染哈希（本步迁移宿主而非绘制函数，计划未要求）；真实窗口几何与视觉等价留 F 阶段。
- 证据位置：本行、`test_results/pg05/D5/record.md`、`baseline/plot.py`、`ast_compare.py`、`ast.txt`、`unittest-before.log`、`unittest.log`、`compare_cases.py`、`case-diff.txt`、`gate-before.log`、`gate-stale.log`、`gate.log`、`integration.log`、`reproof.py`、`reproof.txt`、`imports.py`、`imports.txt`、`status.txt`、`diff.txt`、`diffstat.txt`、`review-package.md`、`review-summary.md`、`review-probe.py`、`review-probe.log`、`review-r2-{unittest,gate,ast,cases,reproof,integration}.log`、`review-{unittest,unittest-baseline,gate,ast,cases,reproof,probe}.log`、`run_unittest.py`、`run_runner.py`、`run_with_timeout.py`。长期基线在 `tests/support/independent_path_probe.py`。



### D6 · 分离控制器绑定与页面注册表

- 步骤类别：纯搬移 / 重命名。
- 基线 commit：`a1aa539b205d69f9a06a26c4a89a884147e2dfea`（HEAD，D5 提交；审查范围为该提交到工作树；开始前 `git status --porcelain=v1 -uall` 为空；执行与审查期间 HEAD 未变）。
- 项目契约与运行时：按根 `AGENTS.md` 与 `.env` 的 `AUTO_TEST_PYTHON=D:\Anaconda\envs\Auto_test\python.exe`，实测 Python 3.11.18、PySide6 6.11.2；依赖按 `requirements.lock.txt`，未安装或升级；Qt 用例离屏。
- 实际修改文件：
  - 新增 `presentation/qt/controller_binding.py`：`PageControllerBindingMixin` 类体（含 docstring 与方法体）从基线 `pages.py` 逐字迁入；仅新增模块 docstring 与 `__all__`；只导入 `__future__`/`typing`，不导入 `pages`、Qt、worker 或装配层。
  - `presentation/qt/pages.py`：删除该类的类定义，改为 `from .controller_binding import PageControllerBindingMixin` 供 `BasePage` 继承；`__all__` 移除该名（不再对外声明导出，但模块导入绑定仍可达，D-106）；模块 docstring 说明归属。页面注册表仍只负责 Widgets 工厂与 `bind_controller` 调用。
  - 消费者各 1 行改指新模块：`presentation/qt/amplifier_page.py`、`cable_loss_page.py`、`driver_mapping_page.py`、`quick/measurement_session.py`（`from ..controller_binding import`）；范围偏差 D-105：`power_configuration_page.py`、`test_configuration_page.py` 同为直接消费者、计划「迁移全部消费者」授权下各改 1 行导入。
  - 新增 `tests/ui/test_controller_binding.py`：7 个直接用例（重绑断旧连接、关闭幂等禁再绑、None 拒绝、连接失败回滚、断开失败重试、`pages.__all__` 不含该名且 `BasePage` 同一对象、子进程导入闭包无 `pages`/Qt 宿主）。依据计划 §75「迁出的模型、状态与绘制函数增加直接单元测试」（D-104）。
  - `tests/support/independent_path_probe.py`：删除 D0 基线中 D6 的 1 条静态行（`quick.measurement_session -> presentation.qt.pages`）与 1 条运行时行（`presentation.qt.pages`）；静态 7→6、运行时 5→4（D-102，D0 澄清预先授权）。
  - `tests/test_static_quality_gate.py`：宽泛捕获白名单键 `presentation/qt/pages.py` → `presentation/qt/controller_binding.py`，3 个条目内容不变，随文件搬移的机械表项（D-103，D4 的 D-092 同类）。
  - 计划「修改范围」内的 `visualization_page.py`、`tests/ui/test_main_window.py`、`tests/ui/test_measurement_session.py` 经复核无需改动：前者不消费该绑定，后两者作为本步判据与行为基线运行（计划 §41 允许范围内文件不产生 diff）。
- 判据与结果：
  - 命令判定：`& $python -m unittest tests.ui.test_main_window tests.ui.test_measurement_session -v` → 退出码 0，`Ran 67 tests ... OK`（`unittest-plan.log`）；三模块（另含 `tests/ui/test_gui_pages` 8 项绑定契约用例）迁移前 `Ran 75 tests ... OK`（`unittest-before.log`）、迁移后含新增模块 `Ran 82 tests ... OK`（`unittest.log`）；`& $python tools/run_tests.py --layer integration` → 退出码 0，仓库门禁 `Ran 176 tests ... OK`、`tests/ui` `Ran 1916 tests ... OK`、24 个 integration 模块全 OK（`integration.log`）。
  - 比对判定（AST）：`ast_compare.py` → 退出码 0，`moved=1 stayed=9 revised=1 failures=0 unclassified=0`；类摘要 `0e5666405838b3b7` 前后相同，9 个留存定义相同，`__all__` 显式修订（`6363ad3cb5af113c -> fdbf0fa9e700262d`），新侧无未映射定义（`ast.txt`）。
  - 比对判定（行为）：`compare_cases.py` → 75 例逐项 `ok -> ok`，`added` 仅新增 7 例，`before_cases=75 after_cases=82 failures=0`（`case-diff.txt`）。
  - 清单核对：`imports.txt` 列全仓引用面与定义唯一性（非测试源码仅 `controller_binding.py:16` 一处）；6 个消费者与 `pages.BasePage` 绑定同一对象；`pages.__all__` 不含该名；D0 门禁 `Ran 5 tests ... OK`（含运行时实际装配与注入负例，`gate.log`）、静态 6 行/运行时 4 行、D6 行 0。
  - 命令原文、退出码与耗时见步骤证据 `test_results/pg05/D6/record.md`。
- 反证：`reproof.py` `failures=0` 6 项：`controller_binding` 子进程闭包无 `pages`/`QtWidgets`/`QtQuickWidgets`/`quick.host` 且类 `__module__` 正确；6 消费者与 `BasePage` 同一对象、`bind_controller.__qualname__` 一致；`pages.__all__` 不含该名；定义全仓唯一；回放旧 D6 基线行被门禁判“失效”（证明删行是必需动作）；当前静态/运行时无 D6 行且 `gate_failures()/runtime_failures()` 为空。失败模式复核：①断连/迟到信号丢失——类体 AST 逐字相同 + 8 项既有绑定契约用例 + 7 项直接用例；②共享绑定仍导入页面注册表——子进程闭包与 D0 静态门禁双证为否；③提前删基线行——旧行回放被检出、删行后双向通过。审查者自选“某 Widgets 页改回 `from pages import ...`”：因 `pages` 保留导入绑定，同一性与 `__all__` 检查不能区分，当前依赖 diff/grep 核对，盲区登记 D-106（转 H11）。
- 未授权决定：`pages` 保留 `PageControllerBindingMixin` 模块级导入绑定（`BasePage` 继承所需），仅从 `__all__` 移除（D-106，按“不对外声明导出”解释，`from pages import ...` 技术上仍可达）。
- 计划澄清/范围偏差：
  - D-102（范围偏差，closed）：`tests/support/independent_path_probe.py` 删除 D6 的 1 静态 + 1 运行时行；D0 澄清预先授权，机械接入。
  - D-103（范围偏差，closed）：`tests/test_static_quality_gate.py` 宽泛捕获白名单键随文件搬移，条目与语义不变。
  - D-104（范围偏差，closed）：新增 `tests/ui/test_controller_binding.py`，依计划 §75 直接测试要求（D4 新增 `tests/ui/test_plot_figure.py` 同类）。
  - D-105（范围偏差，closed）：`power_configuration_page.py`、`test_configuration_page.py` 各 1 行导入改指，计划「迁移全部消费者」与 §41 直接消费者机械接入授权。
  - D-106（未授权决定，closed）：`pages` 导入绑定仍可达，见上；H11 退役时自然清零。
  - D-107（文档，fixed）：审查指出“不再再导出”措辞过宽、审查包把 75/82 三模块例数写在计划命令下；本记录改为「`__all__` 移除、绑定仍可达」并区分 67 例计划命令与 75/82 基线对照；证据 `record.md`。
- 判定：非阻断（审查判定：实现、契约与门禁成立；仅需台账补项与记录措辞收窄，无代码返工）。
- 跨步债务：新增 open 0 条（D-102～D-105 closed、D-106 closed、D-107 本步 fixed）；本步负责的 open 清零 0/0。D-060/D-063（D7）、D-089（H3）等既有 open 不处置。
- 阻断解除条件：—
- 剩余差异：
  - `pages` 的导入绑定仍可达（`BasePage` 所需），`from presentation.qt.pages import PageControllerBindingMixin` 技术上仍成功；不再声明导出，H11 随 `BasePage`/页面退役清零（D-106）。
  - 盲区：未来 Widgets 页面改回 `from pages import PageControllerBindingMixin` 不会触发 D6 的任何自动门禁（D0 门禁只覆盖独立 QML 路径 `quick/measurement_session`）；当前完整性由 `diff.txt`/`imports.txt` 逐行核对。
  - 审查未在基线 worktree 重跑 75 例（依据 `unittest-before.log` mtime 早于全部改动 + AST 等价 + 迁移后逐例一致）；`launcher.py --check/--validate-config` 与 QML 发布门禁非 D6 判据，未运行。
- 证据位置：本行、`test_results/pg05/D6/record.md`、`baseline/pages.py`、`ast_compare.py`、`ast.txt`、`run_unittest.py`、`unittest-before.log`、`unittest-plan.log`、`unittest.log`、`compare_cases.py`、`case-diff.txt`、`gate.log`、`run_runner.py`、`integration.log`、`imports.py`、`imports.txt`、`reproof.py`、`reproof.txt`、`review-package.md`、`review-r1.md`、`status.txt`、`diff.txt`、`diffstat.txt`、审查复跑 `review-{ast.txt,cases.txt,unittest-d6.log,unittest-3modules.log,integration.log,reproof.txt}`、`review-pages-export-probe.*`。长期基线在 `tests/support/independent_path_probe.py`。

### D7 · 收口共享内核与生产导入闭包门禁

- 步骤类别：纯删除 / 退役（删除基线中所有已知违规边）。
- 基线 commit：`1bd1fda8e316dd091b507cb63e661e9829797dda`（HEAD；审查范围为该提交到工作树）；开始前 `git status --porcelain=v1 -uall` 为空。
- 项目契约与运行时：按根 `AGENTS.md` 与 `.env` 的 `AUTO_TEST_PYTHON=D:\Anaconda\envs\Auto_test\python.exe`，实测 Python 3.11.18、PySide6 6.11.2；依赖按 `requirements.lock.txt`，未安装或升级；Qt 用例离屏。
- 实际修改文件：
  - 新增 `presentation/qt/scan_card_metrics.py`：`SCAN_CARD_HEADROOM=12`、`BACKDROP_MARGIN_X/Y=8`、`HOVER_DURATION=600` 从 `scan_card` 宿主迁入纯模块，只做数值登记。
  - 新增 `presentation/qt/stage_result_loading.py`：阶段结果加载、来源登记与仿真回填逻辑整段迁入；`_select_result` 只在调用方没有路径时函数内惰性导入 `.stage_result_selection.choose_stage_result`。
  - `presentation/qt/stage_result_selection.py`：只保留 `JSON_FILTER`、`QFileDialog` 宿主与 `choose_stage_result`（选择后委托 `load_selected_result`），删除其余 340 余行。
  - `presentation/qt/scan_card.py`：宿主自用三项令牌改从纯模块导入，删除未使用的 `SCAN_CARD_HEADROOM` 绑定；`__all__` 收窄为两控件 + `CARD_HEIGHT/WIDTH` + `HOVER_CURVE`。
  - `presentation/qt/quick/theme.py`、`presentation/qt/quick/workspace.py`、`presentation/qt/quick/stage_result_binding.py`、`presentation/qt/main_window.py`：机械改指导入（令牌 → `scan_card_metrics`；加载/回填 → `stage_result_loading`；`ConnectionWorkerBinding` 注入 QMessageBox 告警）。
  - `presentation/qt/connection_worker_binding.py`：删除 `PySide6.QtWidgets` 顶层导入；无注入告警通道时改用结构日志兜底（D-108）。
  - `presentation/qt/instrument_discovery_panel.py`、`presentation/qt/configuration_snapshot_actions.py`、`presentation/qt/load_data_dialog.py`、`presentation/qt/quick/ScanPromptCard.qml`：令牌/文档指向同步（机械接入，D-109）。
  - `tools/manual_acceptance.py`、`tools/capture_discovery_interaction.py`：D-011 收口，`WAIT_CYCLE_MS`/粒子周期改指 `scan_card_scene`/`photon_card`；`tools/capture_measurement_parity.py` 加载导入改指 `stage_result_loading`。
  - `tests/support/independent_path_probe.py`：`BASELINE_ROWS`/`RUNTIME_BASELINE` 清空；`RUNTIME_SCRIPT` 改为生产 `build_configuration_window` 装配 + 配置页导航；新增 `LazyImportRow`/`LAZY_IMPORT_ROWS`（2 行）与 `lazy_host_imports`/`lazy_import_failures`/`lazy_registry_shape_errors`；`baseline_document` 增加 `lazy` 与 `counts`。
  - `tests/ui/test_independent_path_dependencies.py`：新增基线清零与惰性登记逐行核对用例（5→6 项）；原惰性边基线比对由登记表核对替代。
  - `tests/ui/test_main_window.py`（AST 用例被测函数改指 `load_selected_result`）、`tests/ui/test_quick_theme.py`、`tests/ui/test_scan_card.py`、`tests/integration/device_discovery/test_panel_presentation.py`、`tests/ui/test_simulated_calibration_backfill.py`：机械导入改指（断言/用例数不变，D-109/D-111）。
  - `docs/PG-05双前端共享内核与Widgets退役执行计划.md`：顶部 2026-12-13 D-060 范围修订说明 + D7 修改范围补入源模块/直接消费者/两个纯模块。
- 判据与结果：
  - 命令判定：`& $python -m unittest tests.ui.test_independent_path_dependencies -v` → 退出码 0，`Ran 6 tests ... OK`（`gate.log`）；`& $python tools/run_tests.py --layer integration` → 退出码 0，门禁 + UI 1917 项 + 27 个接线模块全 OK（`integration.log`）；`& $python -m unittest tests.test_qml_release_gate -v` → 退出码 0，`Ran 3 tests ... OK`（`qml-release.log`）。
  - 比对判定（基线清零）：`baseline_document()["counts"] = {static:0, runtime:0, lazy:2}`，`BASELINE_ROWS`/`RUNTIME_BASELINE` 为空（`baseline.json`）；`scan()` 的 `module_edges=[]`、`lazy_edges=[]`，入口闭包 93 模块、`widget_host_modules=[]`。
  - 比对判定（运行时闭包）：生产 `build_configuration_window` 装配 + 导航后 `loaded_host_modules=[]`（`runtime.txt`，审查复跑 `review-runtime.txt`）。
  - 反证判定：`InjectedEdgeNegativeTests` 注入 `quick.workspace -> PySide6.QtWidgets/quick.host` 后报出 `presentation/qt/quick/workspace.py:2`，撤销后 `failures=[]`；审查另验证空基线下“新增边 / 未登记惰性宿主导入 / 失效基线行”三类均失败（`review-probe.txt`、`review-stale-baseline.txt`）。
  - 清单核对：惰性导入 2 行逐行核对（`lazy-imports.txt`）：`archival_page._build_archival_banner` 仅 Widgets 页构造提示条；`stage_result_loading._select_result` 仅无路径时触发，QML 路径总带路径（取消为空串）。QML 注册类型文件未改导出接口，发布隔离加载通过。
  - 补充命令：`& $python tools/run_tests.py --layer ui` 退出码 0，`Ran 1917 tests ... OK`（`ui.log`）；`& $python tools/run_tests.py` 全量离线退出码 0（`full.log`，因改动 `tools/`）；`launcher.py --check` 与 `--validate-config` 退出码 0。全部日志由 `run_utf8.py` UTF-8 直写并记录 `exit=`（D-113）。
  - 命令原文、退出码与耗时见步骤证据 `test_results/pg05/D7/record.md`。
- 反证：
  - 失败模式①“基线清零但运行时仍到宿主”：探针升级为生产装配（D-063），实测 `[]`；工作台页需活动运行的盲区登记，由静态闭包与 54/93 项接线覆盖。
  - 失败模式②“QML 注册类型未同步”：`qml_types.py` 未改导出接口，`qmllint --max-warnings 0` 与发布隔离加载通过。
  - 单一/行为等价：AST 摘要对 HEAD 的 `stage_result_selection.py` 做 16 项分类，纯搬移函数全 `equal`，三个选择入口仅调用点改写（`failures=0`，`evidence.log`）；旧 patch 目标因惰性导入在调用时解析仍有效；`tests.integration.test_main_window_flow` 93 项、`test_simulated_run_lifecycle` 9 项、`test_stage_result_file_selection` 4 项通过。
  - 令牌同源：12/8/8/600 未变；`test_quick_theme` 改指纯模块后同源断言通过。
- 未授权决定：D-108（默认告警兜底，closed）。
- 计划澄清/范围偏差：
  - D-060（计划冲突，fixed）：D7 前修订计划把 6 条违规边的源模块与两个纯模块纳入范围。
  - D-011（未授权决定，fixed）：`tools` 两处改指，机械导入。
  - D-109（范围偏差，closed）：范围外机械改指与注释，断言/用例数未变。
  - D-112（计划澄清，closed）：`baseline.json` 的 `lazy` 是登记表，不是 D0 基线行。
  - D-110/D-111/D-113（文档，fixed）：计数 27、测试残留导入清理、日志 UTF-8 + `exit=`。
  - 计划声明内的 `tests/test_presentation_boundaries.py` 复核无需改动（只复用门禁），未产生 diff。
- 判定：非阻断（首轮审查非阻断，修正项为记录与两处导入清理；增量复审维持非阻断，无代码返工）。
- 跨步债务：新增 open 0 条；本步负责的 open 清零 3/3（D-011、D-060、D-063 均 fixed）。既有 D-046、D-021/D-013/D-041/D-004/D-006/D-007、D-034/D-026/D-031/D-089 等按原责任步骤处理。
- 阻断解除条件：—
- 剩余差异：
  - 运行时探针不进入需活动运行的测量工作台页、扫描器工厂为占位：由静态闭包与 `test_independent_configuration_wizard`/`test_main_window_flow` 覆盖（接受）。
  - 动态 `importlib` 导入无法静态发现，由运行时 `sys.modules` 兜底（接受）。
  - `scan_card` 仍以导入绑定形式可达宿主自用三项令牌（`__all__` 已收窄、外部消费者已改指），随 H 阶段退役宿主自然清零。
  - D-108 建议 H11 增加“生产构造必须传 warn”静态守卫（不强制）。
- 证据位置：本行、`test_results/pg05/D7/record.md`、`baseline.json`、`gate.log`、`runtime.txt`、`lazy-imports.txt`、`imports.txt`、`evidence.py`/`evidence.log`、`ui.log`、`integration.log`、`full.log`、`qml-release.log`、`launcher-check.log`、`launcher-validate.log`、`unittest-scan-card-fix.log`、`run_utf8.py`、`diff.txt`、`status.txt`、`diffstat.txt`；审查 `review-*`；长期基线在 `tests/support/independent_path_probe.py`。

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

### F1 · 电源配置页签收
- 状态：非阻断
- 交付：`feat: F1 电源配置页签收`（同次提交，代码 + 本记录 + 计划勾选；SHA 按提交主题在 `git log` 定位，不预填）
- 基线与受审版本：基线 `10e0d567b3cf33443c7e62b263eb92f177cd17fb`；受审 4 文件（计划范围内 2 QML：`PowerConfigurationForm.qml` 只读提示结构/行高/文案与诊断 objectName、`PowerSupplyCard.qml` 仅注释；范围外证据工具 1 改 1 新增）与 `docs/qml-widget-baseline/phase-1-power/` 38 文件（34 PNG + README + baseline/geometry/sha256）；无暂存；摘要 `test_results/pg05/F1/content-hashes.txt`（审查前后一致），`status.txt` 与审查时 `git status` 一致
- 判据及反证：命令判定静态采集与 `--page power --power-parity` 均退出码 0；`geometry.json` 四态 39/5/39/57 项、最大差 0/0/0/0.824（≤2），无单端独有键，facts（readOnly/driver/nextEnabled/backVisible/noticeText）逐项一致；`--layer ui` 2088 项 `OK`、`--layer integration` 31 个边界（4 门禁/UI 头 + 27 接线模块）全 `OK`、`test_qml_release_gate` 3 项 `OK`（含锁定 `qmllint --max-warnings 0`）；审查复跑全量离线 exit 0（10 项既有 slow-rendering 跳过）。比对判定：reel 0/100/350/700ms、`Cal.` 0/100/240ms、展开 0/180/300/520ms+end 成对，进度 0/0.6291/0.9697/1、0/0.8015/1、0/0.1659/0.6971/1/1，方向与关闭动效终态一致；静态「绑定」帧改动前后与独立重采 4 对逐字节相同。L2：4× 裁图与独立重采 34 张 PNG/geometry/baseline 逐项相同。L1：`parity-gate-probe.py` 拒绝矩形 +3px、状态事实翻转与帧进度 +0.01。盲区：门禁只比较自报帧进度，不校验渲染锚点
- 台账变化：D-004、D-007 `open→fixed`；新增 D-176（证据工具·未授权决定）、D-177（只读态/空态对齐·未授权决定）、D-178（空态文案删除·未授权决定）、D-179（DeferredDelete 证据方法·文档）、D-180（计划区文本冲突·计划冲突），均 `closed`；本步负责的 open 清零 2/2，open 新增 0
- 剩余事项：无 open；保留差异与盲区见 `docs/qml-widget-baseline/phase-1-power/README.md`（QML 动效开关、字体/抗锯齿、只读提示行高 2px 补偿、只读文案来源统一、空态无生产入口、顺序下拉与 Cal. 辉光边缘、帧渲染锚点门禁盲区）
- 验证缺口：真实硬件与真实屏幕模态对话框未运行（本步判据不要求）；混合宿主（`PowerFormBinding`）只读态与 direct-drive 滚筒展开选项未单独截屏；编辑值/非法输入/禁用通道按 `not_compared` 未覆盖
- 本步证据：`test_results/pg05/F1/record.md`、`content-hashes.txt`、`status.txt`、`diff-existing.txt`、`newfile-capture_power_parity.py.txt`、`commands.log`、`ui.log`、`integration.log`、`qml-release.log`、`parity-gate-probe.py`、`parity-gate-probe.log`、`static-compare.py`、`static-compare.txt`、`review-package.md`、`review/notes.txt`、`review/rerun-compare.txt`、`review/rerun-baseline-compare.txt`、`review/status-compare.txt`、`review/full-suite.log`、`review/integration.log`、`review/ui.log`、`review/qml-release.log`、`review/pair-metrics.txt`、`review/gate-blindspot-probe.py`、`review/gate-blindspot.log`、`review/tolerance-boundary.log`、`review/crops/`；归档 `docs/qml-widget-baseline/phase-1-power/`；审查回传（非阻断）

### F2 · 测试配置页签收
- 状态：非阻断
- 交付：`feat: F2 测试配置页签收`（同次提交，代码 + 本记录 + 计划勾选；SHA 按提交主题在 `git log` 定位，不预填）
- 基线与受审版本：基线 `636b8d06e5a93e8c1a6c347c84efde67158a648e`（F1 提交）；受审 3 个计划范围内文件（`TestConfigurationForm.qml` 量测锚点与只读提示前缀、`TestConfigurationPage.qml` 4px 顶边距、`quick/configuration_form.py` 频率预览刷新订阅）+ 范围外证据工具 2（`capture_qml_widget_baseline.py` 增 `--test-configuration-parity`、新增 `capture_test_configuration_parity.py`）+ 归档 16 文件；无暂存；摘要 `test_results/pg05/F2/content-hashes.txt`（21 项；审查时与受审内容一致，审查后按 D-187 只更新 README/证据文本并重算；产品文件未变），`status.txt` 与审查时 `git status` 一致；`baseline.json` 48 个源码摘要与当前文件一致
- 判据及反证：命令判定静态采集与 `--test-configuration-parity` 均退出码 0（五态最大矩形差 0/0/0/0/0）；`tests.ui.test_quick_power_scan_edit tests.ui.test_config_page` 73 项 `OK`、`--layer ui` 2,088 项 `OK`、`--layer integration` 31 个边界全 `OK`（EXIT=0）、`test_qml_release_gate` 3 项 `OK`（含锁定 `qmllint --max-warnings 0`）、审查复跑全量离线退出码 0（698.6 s，3,066 项 OK，10 项既有跳过）。比对判定 `geometry.json` 39/36/45/39/40 项、无单端独有键；五态 facts（driver/readOnly/scanCount/editable/formErrors/previews/fieldTexts）与 Tab 顺序（21/19/25/21/1 项）双端逐项相同。L1/L2：`-r1`/`-r2`/`-r3` 12 张 PNG 逐字节相同；`parity-gate-probe.py` 拒绝 +3px、事实翻转与焦点顺序变化；`pixel-compare.txt` 表单区 ≤2 抗锯齿边，残余为顶栏 chrome（D-185）；审查者以内存还原复现「未追加刷新订阅仍显示旧预览」的旧分叉。执行中以真实失败暴露并修正 4px 垂直差、非法输入预览不刷新、布局稳定与焦点污染。盲区：原生 Widgets 表单仅在 `quick_configuration_wizard=False` 回退路径可达，本轮基准是混合入口的同一 QML 表单；未覆盖最终动作中、连接失败/清理恢复、长滚动、其它窗口尺寸与 DPR；焦点只覆盖 Tab 环
- 台账变化：新增 D-181～D-187（未授权决定/范围偏差/文档，D-187 `fixed`，其余 `closed`）；本步负责的 open 清零 0/0，新增 open 0
- 剩余事项：无 open；保留差异与盲区见 `docs/qml-widget-baseline/phase-1-test-configuration/README.md`（D-185 顶栏 chrome、滚动条细节、D-186 只读前缀、非法输入态无逐字段红描边、盲区）
- 验证缺口：真实硬件与真实屏幕模态对话框未运行（本步判据不要求）；未覆盖最终动作进行中、连接失败与清理恢复、长表单滚动、其它窗口宽度与 DPR；Tab 顺序不含 Shift+Tab、方向键与鼠标焦点；`run_edit_block_reason()` 合并的前缀措辞留 F 阶段/G1
- 本步证据：`test_results/pg05/F2/record.md`、`content-hashes.txt`、`status.txt`、`diff-existing.txt`、`diffstat.txt`、`gen_diff.py`、`commands.log`、`static-capture.log`、`capture-r3.log`、`capture-r3-time.txt`、`unittest-targeted.log`、`ui.log`、`integration.log`、`integration_time.py`、`qml-release.log`、`parity-gate-probe.py`、`parity-gate-probe.log`、`pixel_compare.py`、`pixel-compare.txt`、`bands.py`、`check_labels.py`、`label-source.txt`、`review-package.md`、`review/notes.txt`、`review/full-suite-review1.log`、`review/probe-refresh-control.log`、`review/probe_border_only.py`、`review/probe_topbar*.py`、`review/` 其余；归档 `docs/qml-widget-baseline/phase-1-test-configuration/`；审查回传（非阻断）

### F3 · 历史结果页签收
- 状态：非阻断
- 交付：`feat: F3 历史结果页签收`（同次提交，代码 + 本记录 + 计划勾选；SHA 按提交主题在 `git log` 定位，不预填）
- 基线与受审版本：基线 `e31ccd9bb2d7a8a9fcedca6133b390837a7ff954`（F2 提交）；受审 6 文件（`HistoryWorkspace.qml` 左栏复用 `HistoryActions.qml`、右侧频点带 + 共用 `PlotFrame` + QML 独有行；`history_session.py` `historyActions` 适配器/频点浏览槽/文案；接线用例对象名与断言；`tests/ui/test_quick_history_session.py` 新增频点浏览用例；`capture_qml_widget_baseline.py` 新增 `--history-parity`/补丁目标修复/清单去重）+ 范围外新增 `tools/capture_history_parity.py` + 归档 14 文件；无暂存；摘要 `content-hashes.txt` 25 项（审查时 23 项，D-195 重算），`status.txt` 与审查时 `git status` 一致；归档 `baseline.json` 46 项摘要与当前文件一致
- 判据及反证：命令判定静态采集与 `--page history --history-parity` 均退出码 0（四态最大矩形差 0/0/0/0）；定向 UI 58 项 `OK`、接线模块 54 项 `OK`（144.25 s）、`--layer ui` 2,089 项 `OK`（门禁 176 项）、`test_qml_release_gate` 3 项 `OK`（含锁定 `qmllint --max-warnings 0`）、全量离线 `EXIT=0`（670.3 s，根 3,066/unit 110/simulation 1/ui 2,089，21 个接线模块全 `OK`）。比对判定 `geometry.json` 空态 13/13、后三态 14/15（QML 独有 `loadedName` 唯一键不计入差值）；facts（loaded/frequency/reportAvailable/loadEnabled/openEnabled/saveEnabled/previousEnabled/nextEnabled/busy）四态逐项相同，`busy`/`missing` 的 `reportHint` 逐字相同。L1/L2：三轮 10 PNG/geometry 逐项相同，审查者在当前树独立复采 10/10 PNG SHA-256 与 geometry 逐字节相同；`parity-gate-probe.py` 拒绝 +3px、事实翻转与缺键；`pixel_compare.py` 已加载绘图区 0 差、空态 908 >16 集中在 x 轴中文标题、QML 独有文件名 1,226、chips 4,648、既有 1px 底边差右 936/左 272。审查判「非阻断」，R1～R8 逐项处置见 D-193/D-195/D-196
- 台账变化：新增 D-188～D-196（未授权决定/计划冲突/范围偏差/文档；D-193/D-195/D-196 `fixed`，其余 `closed`）；本步负责的 open 清零 0/0，新增 open 0
- 剩余事项：无 open；保留差异与盲区见 `docs/qml-widget-baseline/phase-1-history/README.md`（QML 独有文件名/提示/反馈行、频点 chip 形状与文案、报告可用提示文案、空态 x 轴 1px 中文基线差、既有 1px 底边承托带、频点标签裁切、原生对话框与其它 DPR/尺寸盲区）
- 验证缺口：真实另存/打开报告原生对话框、系统打开报告、其它频点数与长列表、其它 DPR/窗口尺寸未运行；共享菜单点击级分派与上一/下一频点点击只有单元覆盖；接线用例存在既有 15 s 终态预算与间歇死锁（D-194），本步以模块 3/3 与带看门狗全量 `EXIT=0` 复核
- 本步证据：`test_results/pg05/F3/record.md`、`review-package.md`、`review/review-report.md`、`review/parity-recheck/`、`commands.log`、`content-hashes.txt`、`status.txt`、`diff-existing.txt`、`diffstat.txt`、`newfile-capture_history_parity.py.txt`、`baseline-sha.txt`、`static-capture.log`、`capture-reviewfix.log`、`parity-gate-probe.py`、`parity-gate-probe.log`、`pixel_compare.py`、`pixel-compare.txt`、`unittest-targeted.log`、`unittest-targeted-reviewfix.log`、`integration-wizard-module.log`、`integration-history-targeted.log`、`integration-wizard-reviewfix.log`、`wizard-attempt{1,2,3}.log`/`.err.log`、`ui-layer-reviewfix.log`、`qml-release.log`、`qml-release-reviewfix.log`、`full-suite.log`、`full-suite-green-before-reviewfix.log`、`full-suite-hung.log`、`full-suite-run3-fail.log`、`probe-hang.log`、`run_module_bounded.ps1`、`run_full_suite_bounded.ps1`、`run_wizard_module.py`、`run_one.py`、`probe_hang.py`；归档 `docs/qml-widget-baseline/phase-1-history/`；审查回传（非阻断）

### F4 · 发现页动效证据补齐
- 状态：非阻断
- 交付：`feat: F4 发现页动效证据补齐`（同次提交：采集工具 + 归档 + 本记录 + 计划勾选；SHA 按提交主题在 `git log` 定位，不预填）
- 基线与受审版本：基线 `cb5ec12486eb2035b50a55bc232421172df9dd7a`（F3 提交，本步开始 HEAD）；本步期间另一会话提交仅 docs 的 `d5f0af3`、`a493aff`（与本步文件无交集），审查冻结 HEAD `a493affc63362ad1b0e6e42cb2b0f170d5455c8e`（`baseline-sha.txt`）；受审 60 项（`content-hashes.txt`，派审 `61B1093F…9ABB`，审后按 D-202 修正 README 重算 `45310B86…C129`）：`tools/capture_discovery_interaction.py`（+299/−5，新增发牌/翻牌/收牌/发现↔排布往返关键帧、`motion`/`states` 元数据与跨端 `_validate`）、`phase-1-discovery/README.md`（+32，审后修正 3 行数字/措辞）、`interaction/metadata.json`（旧键逐项不变，新 22 帧/`motion`/states）、`sha256.json`（22→66）、44 张新 PNG、12 个证据脚本/运行器（`test_results/pg05/F4/`）；无暂存；产品代码 0 改动；工作树另有另一会话未完成的改动（`tools/run_tests.py`、`tests/test_test_runner_contract.py`、`tools/pg05_evidence.py`、`tools/pg05_ledger.py`、两份需求说明书）未暂存、未提交、未进清单（`status.txt`）
- 判据及反证：命令判定 `& $python tools/capture_discovery_interaction.py --output test_results/parity/cb5ec12/discovery-interaction` 退出码 0（64 张 PNG + `metadata.json`；`final-capture.log`）；`& $python -m unittest tests.integration.test_independent_configuration_wizard -v` → `Ran 54 tests in 145.763s`、`OK`（`integration-wizard.log`）。比对判定：旧 20 张重采逐字节相同（`compare-before.txt` 20/20）；`return-end`≡`idle`、`from-rack-end`≡`selected`（同端 0 差）；22 对帧 mean 0.07–0.58 级，除 `to-rack-end` 外每帧 2,524 px 为 QML 动效开关（既有），中间帧 QML 卡片投影带（y≈40–46/298–310，带内最大 77 级；翻牌另含 `_paint_flip` +4% 高度放大，最大 201–226 级）与轮廓/文字抗锯齿为新登记的中间帧差异（`pixel-compare.txt`、`pixel-details.txt`）；`sha256.json` 66 项逐项一致（`hashes.txt` `entries=66 assets=66 mismatched=0 missing=0 unlisted=0`）；四次独立采集 64/64 相同（`determinism.txt` + 审查者复跑）。清单核对：取帧时刻/触发动作/时长/反向行为/动效关闭行为在 README 表与 `metadata.motion`/`states` 逐项登记；无法复现的本地 `animation-check` 目录已空，写明以重采 22 对替代并复核旧记录行为。L2：共享 `DealScene` 同一 `elapsed` 冻结（`tests/ui/test_card_deal_scene.py` 门禁单份实现），审查者独立 oracle 探针按槽位量像素逐步吻合时间轴，trial6/trial7 两次实测错误（未复冻 scan card、未等胶囊填充）修正后稳定，`verify_hashes.py` 对 mismatch/missing/unlisted 返回 1，`_validate` 对帧集合/motion/afterReturn/动效关闭断言失败即抛。全量离线：隔离副本（`git worktree` at `a493aff` + 本步改动，因另一会话半成品 `tools/run_tests.py` 占据仓内）`EXIT=0` 570.9 s（`full-suite-isolated.log`：根 3,066/10 skipped、unit 110、simulation 1、ui 2,089、27 接线模块全 `OK`）；仓内首轮全量（`full-suite.log`）根模块 3,066 项 294.0 s、仅本步 `diff_heatmap.py` 的 `10 ** 9` 触发架构门禁失败，改为初值后边界 3/3 OK 并由隔离副本全量通过；`launcher.py --check`/`--validate-config` 0；审查判「非阻断」，F-1/F-2 两条文档数字已按 D-202 修正，独立复跑采集 64/64 相同、接线模块 54 项 OK、门禁 171 项 OK
- 台账变化：新增 D-197～D-202（文档/范围偏差；D-200、D-202 `fixed`，其余 `closed`）；F4 负责的 open 0/0，新增 open 0；D-194 的「F4 收口复核」已完成（隔离副本全量 `EXIT=0`）；D-196 的「F4 收口复核」：F4 未改历史页代码，隔离全量中 `tests.ui.test_quick_history_*` 与接线模块通过，共享菜单点击级分派与上一/下一频点点击仍只有单元覆盖，维持接受
- 剩余事项：无 open；保留差异与盲区见 `docs/qml-widget-baseline/phase-1-discovery/README.md`（中间帧 QML 投影带与翻牌 +4% 高度放大、动效开关、移动卡片/文字抗锯齿、`to-rack-end` 排布页既有差；真实仪器/GPU、其它 DPR/尺寸、非 5 卡、动画中途取消未覆盖）
- 验证缺口：真实仪器扫描与真实 GPU 渲染未运行；其它 DPR/窗口尺寸、非 5 卡数量、动画中途取消/改尺寸组合未覆盖；每组只有 3–4 个采样时刻
- 本步证据：`test_results/pg05/F4/record.md`、`review-package.md`、`review/review-report.md`、`review/recheck-interaction/`、`review/recheck-*.log/.txt`、`review/probe-*.txt`、`commands.log`、`content-hashes.txt`、`status.txt`、`diff-existing.txt`、`diffstat.txt`、`baseline-sha.txt`、`hashes-before.txt`、`hashes.txt`、`determinism.py`、`determinism.txt`、`compare_capture.py`、`compare-before.txt`、`compare-final.txt`、`pixel_compare.py`、`pixel-compare.txt`、`pixel-details.txt`、`diff_heatmap.py`、`diffs/`、`update_archive.py`、`verify_hashes.py`、`evidence_snapshot.py`、`run_wizard_module.ps1`、`run_full_suite.ps1`、`run_full_suite_bounded.ps1`、`run_full_suite_isolated.ps1`、`run_full_suite_isolated_bounded.ps1`、`final-capture.log`、`baseline-capture.log`、`baseline-capture/`、`trial8/`、`trial9/`、`integration-wizard.log`、`full-suite.log`、`full-suite-isolated.log`、`full-suite-isolated.exit.txt`；归档 `docs/qml-widget-baseline/phase-1-discovery/`；审查回传（非阻断）

## 偏差台账


| 编号 | 步骤 | 现象 | 类别 | 严重度 | 阻断 | 状态 | 处置/理由 | 影响后续步骤 | 证据 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| D-001 | B1 | 私有校验辅助 `_finite_non_negative`/`_power_delay` 随数据类唯一化迁入模型，并以私有名导回 `power_card.py` 供控件侧校验 | 未授权决定 | 低 | 否 | fixed | 保留：AST 等价、仅一份实现、模型仍 Qt-free | B2、H9b | `test_results/pg05/B1/ast.txt`、`reproof.txt` |
| D-002 | B1 | 失败模式“`card_paint_types.py` 仍从 `power_card.py` 导入”与“绘制留给 B2”字面冲突；实际保留的是 `render_power_card` | 计划冲突 | 低 | 否 | closed | 按保守解释继续：本步已迁移的数据/常量不得经 `power_card.py` 消费 | B2 | `test_results/pg05/B1/imports.txt` |
| D-003 | B1 | Widgets/测试兼容再导出调用方：`power_card_wall.py:40`、`power_configuration_page.py:86`、`tests/integration/test_main_window_flow.py:1097`、`tests/ui/test_power_card.py:21`、`test_power_card_wall.py:12`、`test_power_configuration_page.py:17`、`test_quick_power_calibration_fill.py:21` | 未授权决定 | 低 | 否 | open | 保留至 H9b 逐项迁移并清零（含私有名 `_finite_non_negative`） | H9b | `test_results/pg05/B1/imports.txt` |
| D-004 | B1 | `presentation/qt/quick/PowerConfigurationForm.qml:85` 注释仍称尺寸常量来自 `power_card.py` | 文档 | 低 | 否 | fixed | 登记；QML 不在本步范围，待 B2/H 阶段同步注释。F1 已修：注释改指 `power_card_model.py`（`POWER_CARD_WIDTH/HEIGHT`）与 `power_card_wall`（`_CARD_GAP/_SIDE_MARGIN/_SHADOW_PAD`），无行为变化 | 无 | `presentation/qt/quick/PowerConfigurationForm.qml:85`、`test_results/pg05/F1/diff-existing.txt` |
| D-005 | B2 | `power_card.py` 删除 `PowerCardLayout`/`PowerChannelLayout`/`power_card_layout`/`render_power_card` 再导出（`__all__` 同步） | 未授权决定 | 低 | 否 | closed | 接受：无残留消费者、新测试反向设门禁、不改渲染语义 | H9b 引用清理、后续引用文档 | `test_results/pg05/B2/review_notes.txt`、`reproof.txt` |
| D-006 | B2 | `presentation/qt/quick/theme.py:401` 注释仍写“与 `power_card` 的布局常量逐项同值”，同文件其余已改指 | 文档 | 低 | 否 | open | 登记，H 阶段同步 | H | `presentation/qt/quick/theme.py:401` |
| D-007 | B2 | `quick/PowerSupplyCard.qml:18` 同类注释漂移，D-004 仅登记了 `PowerConfigurationForm.qml:85` | 文档 | 低 | 否 | fixed | 登记，D-004 扩项，H 阶段同步。F1 已修：注释改指 `power_card_model` 与 `power_card_paint` 的布局常量，无行为变化 | 无 | `presentation/qt/quick/PowerSupplyCard.qml:18`、`test_results/pg05/F1/diff-existing.txt` |
| D-008 | B2 | 工作树多出未跟踪 `tools/demo_video_compose.py`（执行提示词只登记了 `demo_video_capture.py`） | 文档 | 低 | 否 | closed | 登记：演示视频剪辑工具，与 B2 无交集，未判越界 | 无 | `tools/demo_video_compose.py` 首行 docstring |
| D-009 | B3 | 直接消费者机械接入调整涉及范围外 4 个生产文件与 11 个测试文件：`instrument_discovery_panel.py`、`rack_overview_page.py`、`scan_card.py`、`quick/rack_session.py`，以及设备发现接线、资产预算和 UI 测试若干 | 范围偏差 | 低 | 否 | closed | 接受：仅拆分模型/控件导入或同步注释，无语义、断言、容差或用例数变化；独立审查通过 | 无 | `test_results/pg05/B3/review_notes.txt`、`reproof.txt` |
| D-010 | B4 | 直接消费者机械接入调整：范围外 `presentation/qt/instrument_discovery_panel.py`、`tests/ui/test_card_deal_{animation,frames}.py`、`tests/ui/test_quick_theme.py`（用例名同步） | 范围偏差 | 低 | 否 | closed | 接受：仅拆分/改指导入或同步用例名，断言、容差与用例数不变；独立审查通过 | 无 | `test_results/pg05/B4/review_unittest.log`、`review_ui.log`、`reproof.txt` |
| D-011 | B5 | `tools/manual_acceptance.py:665/808/863` 与 `tools/capture_discovery_interaction.py:30` 仍经 `scan_card` 导入绑定取 `WAIT_CYCLE_MS`/`_PARTICLE_PERIOD_MS`（当前同一对象、可用） | 未授权决定 | 低 | 否 | fixed | 登记：D7 收口时逐项改指 `scan_card_scene`/`photon_card`。D7 已修：`manual_acceptance.py` 三处改指 `scan_card_scene.WAIT_CYCLE_MS`，`capture_discovery_interaction.py` 改指 `photon_card.PARTICLE_PERIOD_MS`；全仓 `tools` 无经宿主导入 | 无 | `test_results/pg05/D7/imports.txt`、`tools/manual_acceptance.py`、`tools/capture_discovery_interaction.py` |
| D-012 | B5 | 清单核对 grep 仍命中前序步骤遗留的 `_POINT_SIZE`（B8）与 `_draw_pixmap`（B6）；`_render_wait_sprites` 命中 0 | 计划冲突 | 低 | 否 | fixed | 登记：由 B6/B8 各自迁出，不在本步扩大范围 | B6、B8 | `test_results/pg05/B5/quick-imports.txt`、审查回传 |
| D-013 | B5 | 宿主类 docstring 仍引用已迁出的 `_render_wait_sprite`/`_render_card_back` 等私有名（为保类体 AST 一致未改）；`quick/ScanPromptCard.qml`、`quick/DeviceDiscovery.qml` 注释仍写 `scan_card.paint_scan_card`/`wait_poses_at` | 文档 | 低 | 否 | open | 登记：F/H 阶段同步注释与引用 | F、H | `presentation/qt/scan_card.py`、`presentation/qt/quick/ScanPromptCard.qml`、`presentation/qt/quick/DeviceDiscovery.qml` |
| D-014 | B5 | 审查回传时执行记录尚无 B5 行，与本步声明的证据落点不符 | 文档 | 低 | 否 | fixed | 已修：本文件已写入 B5 步骤记录 | 无 | `test_results/pg05/B5/`、本文件 B5 行 |
| D-015 | B5 | 直接消费者机械导入调整涉及范围外 3 个文件：`instrument_discovery_panel.py`、`tests/ui/test_quick_theme.py`、`tests/ui/test_connection_page_port.py` | 范围偏差 | 低 | 否 | closed | 接受：仅改指导入来源，无语义、断言、容差或用例数变化；独立审查通过 | 无 | `test_results/pg05/B5/imports.txt`、`review-ast.txt` |
| D-016 | B6 | 范围外 `tests/ui/test_quick_theme.py` 两个 rack parity 用例机械改指 `rack_paint` 并同步改名 | 范围偏差 | 低 | 否 | closed | 接受：15→15 用例，断言/取值/用例数不变 | 无 | 该文件、review-unittest.log |
| D-017 | B6 | 新增公开别名 `lerp_rect`/`draw_pixmap`；宿主 `__all__` 收敛为 `RackOverviewPage`，`RackCardEntry` 仍以导入名在宿主可达（自身使用） | 未授权决定 | 低 | 否 | closed | 接受：别名与私有实现 `is` 同一对象，宿主零第二份定义 | 无 | `rack_paint.py:427-439`、`reproof.txt` |
| D-018 | B6 | `quick/theme.py` 注释与宿主 docstring 的 `_paint_morph_code` 引用改指 `rack_paint`（数值未改） | 文档 | 低 | 否 | closed | 接受：仅文档指向，theme parity 取值与用例未变 | 无 | `theme.py`、`rack_overview_page.py` |
| D-019 | B6 | `power_card_morph.py` 自带 `_lerp_rect`/`_draw_pixmap` 并行链（B6 前既有，未合并） | 计划冲突 | 低 | 否 | fixed | 登记：B7 处理，不在本步扩大 → B7 已清零：`_lerp` 重复副本删除，`_lerp_rect`/`_draw_pixmap` 改引 `rack_paint` 公共别名 | 无 | `reproof.txt`、B7 行、`test_results/pg05/B7/ast.txt` |
| D-020 | B6 | 额外纯搬移 `_amplifier_font`/`_amplifier_text_rect`/`_cable_source`/`_cable_asset`/`_CABLE_ASSET` 及几何常量入 `rack_paint`（策略仅点名 tile/slot/tray、矩形插值、morph 链） | 未授权决定 | 低 | 否 | closed | 接受：AST 等价、宿主同名导入同一对象、14 帧一致 | B7（引用面） | `ast.txt`、`reproof.txt` |
| D-021 | B6 | `RackOverview.qml:12/556/686`、`CableSpan.qml:4` 注释仍写常量来自 `rack_overview_page`（实际 `rack_paint`） | 文档 | 低 | 否 | open | 登记：F/H 同步注释 | F、H | 上述行号 |
| D-022 | B6 | `ast_compare.py` 归一化与计数口径已修正 | 文档 | 低 | 否 | fixed | 已结：装饰器按原样比较、计数由清单打印（48/15），复跑 failures=0 | 无 | `ast_compare.py`、`ast.txt`、`review-ast-fix.log` |
| D-023 | B6 | 审查时执行记录尚无 B6 行（计划证据落点首项） | 文档 | 低 | 否 | fixed | 已修：本文件已写入 B6 步骤记录 | 无 | 本文件 B6 行 |
| D-024 | B6 | `tests/ui/test_rack_overview_page.py:41` 仍从宿主导入 `RackCardEntry`（宿主自身使用的导入名可达，非再导出） | 未授权决定 | 低 | 否 | open | 登记：H9a 删除页面/测试时一并清理，不改测试 | H9a | `imports.txt`、`tests/ui/test_rack_overview_page.py:41` |
| D-025 | B7 | 审查时执行记录尚无 B7 步骤行（计划证据落点首项；D-019 关闭行也待写） | 文档 | 低 | 否 | fixed | 已修：本文件已写入 B7 行并关闭 D-019 | 无 | 本文件 B7 行、审查回传 |
| D-026 | B7 | 宿主 `__all__` 收敛为 `["PowerCardMorphOverlay"]`；`PowerCardMorphItem`/`paint_power_card_morph` 仅作为覆盖层自身导入绑定可达 | 未授权决定 | 低 | 否 | open | 接受：场景是唯一实现，旧绑定非对外导出、无 star-import 消费者 | H9b | B7 行、`test_results/pg05/B7/ast.txt`、`reproof.txt` |
| D-027 | B8 | `keyframes/README.txt` 初稿把 before 记作“基线提交渲染”，实为改动前工作树宿主路径 | 文档 | 低 | 否 | fixed | 已修：README 改为“改动前工作树（＝基线实现）”；审查者以基线文件独立重放，13 帧+33 行全等 | 无 | `keyframes/README.txt`、`review-baseline-render.txt` |
| D-028 | B8 | `quick-closure.txt` 初稿三行无标签，把 Quick 按钮项与 `quick/theme.py` 两个闭包混在一起，与 `reproof` 口径不符 | 文档 | 低 | 否 | fixed | 已修：按模块重生成（`mode_button_item`：welcome_page=False、QtWidgets=[]；`theme`：welcome_page=False、welcome_paint=True、QtWidgets 来自既有 `action_button`） | B9（theme 的 QtWidgets 闭包） | `quick-closure.txt`、`reproof.txt` |
| D-029 | B8 | 审查时执行记录尚无 B8 行、计划 B8 未勾选 | 文档 | 低 | 否 | fixed | 已修：本文件已写入 B8 步骤记录，计划已勾选（同 D-014/D-023/D-025 惯例） | 无 | 本文件 B8 行、计划 B8 复选框 |
| D-030 | B8（D-012 续） | `_POINT_SIZE` 残余：`quick/theme.py` 现从 `welcome_paint` 消费 4 个 point-size 令牌；`action_pill_item.py`/`theme.py` 的 `_POINT_SIZE` 属动作按钮，未在本步扩大范围 | 计划冲突 | 低 | 否 | fixed | D-012 的 B8 部分已履行（欢迎绘制定义迁出），余项归 B9 关闭 | B9 | `b5-criterion-grep.txt` |
| D-031 | B8 | `welcome_page` 以模块级导入绑定形式隐式再导出全部 38 个迁出符号（外部零消费者，与 `welcome_paint` 同一对象） | 未授权决定 | 低 | 否 | open | 登记：随 H7 删除 `welcome_page.py`（台账行 1145）自然清零；若 H7 保留宿主则按 H11 收口 | H7（或 H11） | 本文件 B8 行、`reproof.txt` |
| D-032 | B8 | 范围外 `tests/ui/test_quick_theme.py` 欢迎令牌比对机械改指 `welcome_paint`（22 行） | 范围偏差 | 低 | 否 | closed | 接受：断言、容差、用例数不变，审查判为非阻断 | 无 | 该文件、`review-unittest.log` |
| D-033 | B8 | `presentation/qt/quick/Welcome.qml:43` 注释仍写 `welcome_page.paint_mode_button`（实际 `welcome_paint`） | 文档 | 低 | 否 | fixed | 已修：注释改指共享绘制模块，无行为变化 | 无 | `Welcome.qml:43`、`imports.txt` |
| D-034 | B9 | 宿主 `action_button` 仍以导入绑定形式隐式可达 11 个常量与 3 个辅助（外部零消费者；测试已改指样式模块） | 未授权决定 | 低 | 否 | open | 登记：随 H9b/H11 退役宿主自然清零 | H9b、H11 | 本文件 B9 行、`reproof.txt`、`imports.txt` |
| D-035 | B9 | 按「宿主只保留两类」严格解释，`_activation_curve` 一并迁出并公开为 `activation_curve` | 计划冲突 | 低 | 否 | closed | 接受：AST 等价、缓动 7 点一致 | 无 | `ast.txt`、`reproof.txt` |
| D-036 | B9 | 范围外 `tests/ui/test_quick_theme.py` 动作令牌比对改指 `action_button_style`（1 行导入 + 6 行断言） | 范围偏差 | 低 | 否 | closed | 接受：断言/容差/用例数不变，审查判非阻断 | 无 | 该文件、`review-unittest.log` |
| D-037 | B9 | 保留测试 `tests/ui/test_action_button.py` 3 处常量导入改指 `action_button_style` | 范围偏差 | 低 | 否 | closed | 接受：仅导入目标，断言与用例数不变 | 无 | 该文件、`review-unittest.log` |
| D-038 | B9 | `quick/theme.py` 改用模块式导入 `from .. import action_button_style`（去 `_ACTION_*` 别名，且与 `welcome_paint` 同名令牌冲突） | 未授权决定 | 低 | 否 | closed | 接受：6 键取值同源、无别名 | 无 | `theme.py`、`review-ast.txt` |
| D-039 | B9 | D-028/B8 记录称 `quick/theme` 的 QtWidgets 闭包来自 `action_button`；实测唯一来源为 `scan_card` 宿主，B9 后仍非空 | 文档 | 低 | 否 | fixed | 更正：动作按钮来源已在 B9 清零，残余 `scan_card` 归 F/H 注释与退役范围 | F、H | `reproof.txt`、审查逐模块闭包复核 |
| D-040 | B9 | `welcome_paint` 自带同名 `PILL_HEIGHT`/`FILL_DURATION`/`_with_alpha`（欢迎按钮令牌，与动作按钮不同源） | 计划冲突 | 低 | 否 | closed | 登记：不合并，避免改变欢迎按钮外观；B8 已独立成形 | 无 | `reproof.txt`、`ast.txt` |
| D-041 | B9 | `presentation/qt/quick/ActionPill.qml:5`、`DeviceDiscovery.qml:23` 注释仍写动作按钮来自 `action_button` | 文档 | 低 | 否 | open | 登记：F/H 同步注释 | F、H | 上述行号 |
| D-042 | B9 | 审查时执行记录尚无 B9 行、计划 B9 未勾选（计划证据落点首项） | 文档 | 低 | 否 | fixed | 已修：本文件已写入 B9 步骤记录，计划已勾选（同 D-014/D-023/D-025/D-029 惯例） | 无 | 本文件 B9 行、计划 B9 复选框 |
| D-043 | B9 | PowerShell `*>` 产出 UTF-16 日志，`reproof.txt` 中文标签二次解码乱码，`integration.log` 仍 UTF-16 | 文档 | 低 | 否 | fixed | 已修：reproof 以 `--out` 直写 UTF-8 重生成；integration.log 转 UTF-8；判定行 ASCII 不受影响，审查已独立复跑 | 无 | `reproof.txt`、`integration.log`、`review-*.log` |
| D-044 | B9（D-012/D-030 续） | 动作按钮 `_POINT_SIZE` 私有名残余 | 计划冲突 | 低 | 否 | fixed | 已清零：`quick/theme.py` 与 `action_pill_item.py` 改取 `action_button_style.POINT_SIZE`；Quick 侧私有名 grep 为 0 | 无 | `reproof.txt`、`quick-imports.txt` |
| D-045 | C1 | 面板新增只读入口 `is_waiting()`，quick 改用它判断 scanning | 未授权决定 | 低 | 否 | closed | 归属已定：`DiscoveryFlow.is_waiting` 唯一持有阶段集合，面板只读委托，QML 布尔值不变 | 无 | `test_results/pg05/C2/review-reproof.txt`、`review-inspection.txt` |
| D-046 | C1 | 面板保留 `DiscoveryWorker` 等迁出名的导入再导出与 `__all__`（Widgets 消费者仍经面板取用） | 未授权决定 | 低 | 否 | open | 登记：F/H 逐项迁移清零 | F、H | `test_results/pg05/C1/reproof.txt`、审查回传 |
| D-047 | C1 | `quick/discovery_session.py` 的 `DEMO_SUBNET`/`SCAN_MODE_SIMULATED` 改指 `application.ports.device_discovery` | 范围偏差 | 低 | 否 | closed | 接受：同一对象，无兼容分支 | 无 | `presentation/qt/quick/discovery_session.py:6` |
| D-048 | C2 | Quick 仍保留 `_pending_result`/`_wait_cycle_seen`/`WAIT_CYCLE_MS/1000`，发现流程尚非双端唯一实现 | 未授权决定 | 低 | 否 | fixed | 已修：C3 用 `DiscoveryFlow` 替换 Quick 本地等待/落位规则，旧字段与 `WAIT_CYCLE_MS/1000` 在 Quick 清零；双端对照 6/6 一致，基线同脚本 3 处差异（C3 消掉） | 无 | `test_results/pg05/C3/reproof.txt`、`dual-end.txt`、`dual-end-before.txt`、`inspection.txt` |
| D-049 | C2 | 审查时无 C2 步骤行、计划未勾选；“既有 22 例”实为 15+2；HEAD 较基线多 1 个 docs 记录提交；证据目录 `inspect.py` 遮蔽标准库致 `reproof.py`/`flow_cases.py` 常规复跑失败（`-P` 可复现） | 文档 | 低 | 否 | fixed | 已修：本文件已写入 C2 行并勾选；计数更正为既有 15 + 新增 2；`d699159` 仅改执行记录；`inspect.py` 改名 `grep_refs.py` 后常规复跑通过 | 无 | `test_results/pg05/C2/grep-rerun.log`、`reproof-rerun.txt`、`review-unittest.log` |
| D-052 | C2 | 流程“扫描已满一轮即落位”兜底改变 Widgets 长扫描（≥2140ms）观察，不再等下一轮牌堆复原 | 计划冲突 | 低 | 否 | closed | 接受：技术决定要求流程统一消费 `WAIT_CYCLE_MS`，新增契约用例覆盖，既有 245 例逐行不变 | C3（同一流程已保证语义沿用） | `flow-cases.txt`、`test_discovery_phase.py` 新增用例 |
| D-053 | C3 | 首轮审查时执行记录无 C3 步骤行（计划证据落点首项）、计划 C3 未勾选、D-048 仍 open、C2 行仍称 Quick 保留旧规则 | 文档 | 低 | 是 | fixed | 已修：补写本文件 C3 行、勾选计划第 267 行、D-048 置 fixed 并附证据、C2 剩余差异追加“更正（C3）” | 无 | 本文件 C3 行、计划第 267 行 |
| D-054 | C3 | `_start_scan` 线程启动失败分支新增 `flow.reset("scan-start-failed")` | 未授权决定 | 低 | 否 | closed | 接受：镜像面板失败路径，防止停在 `SCANNING`；与基线一致：捕获后写状态、不重抛 | 无 | `presentation/qt/quick/discovery_session.py:207-212`、`reproof.txt` |
| D-055 | C3 | `dealFinished` 保留 `phase is DEALING` 幂等守卫（Quick 唯一残留的本地阶段读取） | 未授权决定 | 低 | 否 | closed | 接受：只决定是否派发“翻牌完成”事件，转移仍由 `DiscoveryFlow.set_phase` 裁决，不构成第二套阶段规则 | 无 | `presentation/qt/quick/discovery_session.py:248-252`、`inspection.txt` |
| D-056 | C3 | C3 行「28 个接线模块」与实测 27 不符（4 个门禁/UI 头 + 18 顶层 + 9 `device_discovery`）；B/C 历史行同误 | 文档 | 低 | 否 | fixed | 已修：C3 计数改 27；历史行保留原文不改写判定 | 无 | `review-layer-integration.log` 头计数、`git ls-files tests/integration` |
| D-057 | C3 | D-054 理由「异常仍向外传播」不实：启动失败分支捕获后不重抛，与基线一致 | 文档 | 低 | 否 | fixed | 已修：D-054 理由改为“与基线一致：捕获后写状态、不重抛” | 无 | `presentation/qt/quick/discovery_session.py:206-212`、基线同文件 |
| D-058 | D0 | 审查时执行记录无 D0 步骤行、计划 D0 未勾选（计划证据落点首项） | 文档 | 低 | 否 | fixed | 已修：本文件写入 D0 行，计划第 289 行已勾选 | 无 | 本文件 D0 行、计划第 289 行 |
| D-059 | D0 | lazy 行 `pages -> quick.plot`（`_build_cable_loss_page`）移除步骤记 D6，但 D5 移动 `QuickPlotWidget`（修改范围含 `pages.py`），该边在 D5 即消失 | 文档 | 低 | 否 | fixed | 已修：`removal_step` 改为 D5，`baseline.json` 重生成，门禁 5 项 OK，审查增量复核通过 | D5 | `tests/support/independent_path_probe.py`、`test_results/pg05/D0/baseline.json`、`review_gate_unittest_r2.log` |
| D-060 | D0 | D7 的 6 行中 `connection_worker_binding -> PySide6.QtWidgets`、`scan_card -> PySide6.QtWidgets`、`stage_result_selection -> PySide6.QtWidgets` 及 `quick.theme -> scan_card` 的源模块不在 D7 修改范围；清零需拆分这些模块或新增纯模块 | 计划冲突 | 中 | 否 | fixed | D7 前修订计划：把上述源模块/新纯模块纳入 D7 范围。D7 已修：计划 §D7 修改范围补入 6 条违规边的源模块与两个新增纯模块（`scan_card_metrics`、`stage_result_loading`）；静态与运行时基线清零 | 无 | 计划 473/478 行、`test_results/pg05/D7/baseline.json`、`gate.log` |
| D-061 | D0 | 惰性检测只覆盖目标已在模块级闭包的边；`pages -> cable_loss_page/driver_mapping_page/amplifier_page`、`archival_page -> archival_banner` 4 条闭包外惰性宿主边未登记 | 未授权决定 | 低 | 否 | closed | 接受：计划规定惰性导入只在独立路径实际调用时判定；独立路径不调用这些页面工厂，D6 后 `pages` 离开闭包，运行时实测未加载这些宿主 | 无 | `test_results/pg05/D0/review_lazy_host_gap.log`、`baseline.json` |
| D-062 | D0 | 静态入口只取 `quick/configuration_window.py`；`quick/application_window.py` 仅由模块级闭包间接覆盖 | 未授权决定 | 低 | 否 | closed | 接受：`configuration_window` 是独立 QML 窗口唯一装配入口，`application_window` 是它直接导入的加载器，闭包覆盖其自身与全部导入 | 无 | `tests/support/independent_path_probe.py` `ENTRY_MODULES`、`scan()` |
| D-063 | D0 | 运行时探针用 stub `Navigation`、`workspaceForm: None`，未调用生产 `build_configuration_window`；真实初始化/导航触发的惰性导入不在其覆盖内 | 未授权决定 | 低 | 否 | fixed | 责任 D7：其判据要求独立进程实际装配并用 `sys.modules` 验收，D7 修改范围含 `independent_path_probe.py`，届时升级探针并更新运行时基线。D7 已修：`RUNTIME_SCRIPT` 改为生产 `build_configuration_window` 装配（真实 coordinator/QML/全部页面形式，仅扫描器工厂占位）+ `welcome→discovery→rack→test→power→welcome` 导航，实测 `loaded_host_modules=[]`；运行时基线清空 | 无 | `test_results/pg05/D7/runtime.txt`、`review-runtime.txt`、`review-static.txt` |
| D-064 | D1 | 审查时主台账无 D1 步骤行（计划证据落点首项）、计划第 303 行未勾选；已声明的范围偏差/未授权决定未落账 | 文档 | 低 | 否 | fixed | 已修：本文件写入 D1 行并勾选计划第 303 行，偏差登记 D-065/D-066 | 无 | 本文件 D1 行、计划第 303 行 |
| D-065 | D1 | `tests/support/independent_path_probe.py` 删除 3 条静态 + 1 条运行时 `stage_rail` 基线行（范围外） | 范围偏差 | 低 | 否 | closed | 接受：D0 澄清授权各步删对应基线行；门禁 5 例 OK，基线只减不增 | 无 | `tests/support/independent_path_probe.py`、`test_results/pg05/D1/gate.log`、`review-gate.log` |
| D-066 | D1 | 宿主 `stage_rail.py` 新增 `__all__ = ["QuickStageRail"]`，计划技术决定未点名 | 未授权决定 | 低 | 否 | closed | 接受：仅收窄 star 导出、无星号消费者、无第二实现，AST 校验其值 | 无 | `test_results/pg05/D1/ast.txt`、`reproof.txt` |
| D-067 | D2a | `tests/support/independent_path_probe.py` 删 3 静态+1 运行时进度基线行（范围外） | 范围偏差 | 低 | 否 | closed | 接受：D0 澄清授权各步删对应基线行；静态 45→39、运行时 20→18，只减不增，门禁 5 例 OK | 无 | `tests/support/independent_path_probe.py`、`test_results/pg05/D2a/gate.log`、`reviewer-gate.log` |
| D-068 | D2a | 计划证据落点 `test_results/pg05/D2a/integration.log` 未生成（初为 integration-before/after.log）；D2a 台账行与步骤证据待落盘 | 文档 | 低 | 否 | fixed | 已修：改动后判据日志落为 `integration.log`（UTF-8），`compare_cases.py` 改读该文件并复跑 `total_diff=0`；本文件写入 D2a 行、计划第 317 行已勾选 | 无 | `test_results/pg05/D2a/integration.log`、`case-diff.txt`、本文件 D2a 行、计划第 317 行 |
| D-069 | D2b | `tests/support/independent_path_probe.py` 删 2 条静态 + 1 条运行时徽标基线行（范围外） | 范围偏差 | 低 | 否 | closed | 接受：D0 澄清授权各步删对应基线行；静态 39→37、运行时 18→17，只减不增，门禁 5 例 OK | 无 | `tests/support/independent_path_probe.py`、`test_results/pg05/D2b/gate.log`、`review-layer-ui.log` |
| D-070 | D2c | `tests/support/independent_path_probe.py` 删 2 条静态 + 1 条运行时选择器基线行（范围外） | 范围偏差 | 低 | 否 | closed | 接受：D0 澄清授权各步删对应基线行；静态 37→35、运行时 17→16，只减不增，门禁 5 例 OK | 无 | `tests/support/independent_path_probe.py`、`test_results/pg05/D2c/gate.log`、`review-gate.log` |
| D-071 | D2d | `tests/support/independent_path_probe.py` 删 3 条静态 + 1 条运行时 `status_line` 基线行（范围外） | 范围偏差 | 低 | 否 | closed | 接受：D0 澄清授权各步删对应基线行；静态 35→32、运行时 16→15，只减不增，门禁 5 例 OK | 无 | `tests/support/independent_path_probe.py`、`test_results/pg05/D2d/gate.log`、`review-closure.log` |
| D-072 | D2e | `tests/support/independent_path_probe.py` 删 2 条静态 + 1 条运行时测量控制基线行（范围外） | 范围偏差 | 低 | 否 | closed | 接受：D0 澄清授权各步删对应基线行；静态 32→30、运行时 15→14，只减不增，门禁 5 例 OK | 无 | `tests/support/independent_path_probe.py`、`baseline-after.log`、`reviewer-gate.log` |
| D-073 | D2e | 清单核对「三个 Widgets 页直接导入适配器」与源码不符：三页经宿主 `.adapter` 消费同一实例 | 计划冲突 | 低 | 否 | closed | 接受：保持不变量与最小范围，仅 `measurement_session` 直接导入；计划文本应修订为「三页经宿主消费」 | 无 | `cable_loss_page.py:362`、`driver_mapping_page.py:214`、`amplifier_page.py:211`、`imports.txt` |
| D-074 | D2e | 审查时主台账无 D2e 行、计划第 373 行未勾选、证据落点首项缺失 | 文档 | 低 | 否 | fixed | 已修：本文件写入 D2e 行、计划第 373 行已勾选 | 无 | 本文件 D2e 行、计划第 373 行 |
| D-075 | D2e | `reproof.py` 的 `independent_closure_has_adapter` 结果初版未计入 `failures` | 文档 | 低 | 否 | fixed | 已修：缺口计入 `failures` 后复跑 `failures=0`；审查独立复跑结论不变 | 无 | `reproof.py`、`reproof.txt`、`reviewer-ast.txt` |
| D-076 | D2f | `tests/support/independent_path_probe.py` 删除 D0 基线 3 条快照静态行 + 1 条运行时行（范围外） | 范围偏差 | 低 | 否 | closed | 理由：D0 计划澄清预先授权每步删除对应基线行；静态 30→27、运行时 14→13，门禁 5 项 OK | 无 | `tests/support/independent_path_probe.py`、`test_results/pg05/D2f/gate.log`、`baseline-after.log` |
| D-077 | D2f | `tests/ui/test_snapshot_display.py` `QuickSnapshotImportTests` 被测文件/模块名改指 `snapshot_adapters`（范围外） | 范围偏差 | 低 | 否 | closed | 理由：A2 格式消费者随搬移改指，`assertIn/assertNotIn` 语义与用例数不变，7 项 OK | 无 | `tests/ui/test_snapshot_display.py`、`test_results/pg05/D2f/snapshot-display.log` |
| D-078 | D2f | 宿主 `quick/snapshot.py` 经导入绑定仍可取 `SnapshotList`/`SnapshotName` | 未授权决定 | 低 | 否 | closed | 理由：`SnapshotPicker`/`request_name` 自身使用、同一对象、无 `__all__` 导出、外部零消费者；H11 删宿主即消失，无需后续动作 | 无 | `test_results/pg05/D2f/reproof.txt`（`host_same_*`/`single_definition`）、全仓 grep |
| D-079 | D2f | 审查时证据目录缺 `record.md`，基线/运行时/命令原文与退出码仅散落日志 | 文档 | 低 | 否 | fixed | 已修：落盘补写 `test_results/pg05/D2f/record.md`，含基线与运行时、不变量落地、命令与退出码、证据清单 | 无 | `test_results/pg05/D2f/record.md` |
| D-080 | D2f | 判据点名的 `tests/ui/test_quick_restyle_forms` 只含表单桩类，unittest 计 0 用例；实际执行仅快照对话框 6 项 | 计划冲突 | 低 | 否 | closed | 理由：文件与基线 `1ee258e` 内容一致、本步未改；快照列表/刷新/选择/命名/配置往返由 `tests/integration/test_quick_configuration_wizard` 14 项与 reproof 行为项覆盖，门禁未降 | 无 | `test_results/pg05/D2f/unittest.log`、`integration-snapshot.log`、`reproof.txt` |
| D-081 | D3 | `agg_image()` 由 `quick/plot.py` 迁至新增 `quick/agg_frame.py`；D5 计划文本仍写 `quick/plot` 保留 `agg_image()` | 范围偏差 | 低 | 否 | closed | 接受：AST `equal`、三处同一对象、路径1/2 帧哈希不变、渲染闭包无 `QuickHost`；D5 已按本行要求修订计划文本（`agg_image()` 归 `agg_frame`、`quick/plot` 只留同名绑定） | 无 | 计划 446 行、`test_results/pg05/D3/ast.txt`、`test_results/pg05/D5/ast.txt`、`reproof.txt` |
| D-082 | D3 | 范围外 `quick/plot.py` 改为从 `agg_frame` 导入，其余定义未动 | 范围偏差 | 低 | 否 | closed | 仅导入地址机械接入；`FrameProvider` 等 5 项 stayed AST 全 `equal` | 无 | `ast.txt`、`git diff` |
| D-083 | D3 | `tests/support/independent_path_probe.py` 删 D3 静态 4 行+运行时 1 行 | 范围偏差 | 低 | 否 | closed | D0 澄清授权；静态 27→23、运行时 13→12；门禁 5 项 OK | 无 | `baseline-after.log`、`gate.log` |
| D-084 | D3 | 当前计划/执行记录已无 A3 记录，尺寸取自历史交付 | 文档 | 低 | 否 | closed | 已核 `ef3a52a` A3 表：混合入口 920×286 / 920×280，与独立复算一致 | 无 | `ef3a52a` A3 表、`review-hashes.txt` |
| D-085 | D3 | `ast_compare.py` 初版把模块级 `logger` 当未分类，已修 | 文档 | 低 | 否 | fixed | 复跑 `failures=0`；`logger` 列入 stayed 且 `equal`；10/10 分类，函数内导入 0 | 无 | `review-ast.log`、`ast.txt` |
| D-086 | D3 | 执行记录缺 D3 行、计划 D3 未勾选、D-081～D-085 未落主台账 | 文档 | 低 | 否 | fixed | 已修：本行与计划第 401 行已补齐，D-081～D-085 已入台账 | 无 | 本文件 D3 行、计划第 401 行 |
| D-087 | D3 | 新增用例硬编码基线帧尺寸 1200×270 / 1300×277 与窗口 920×286 / 920×280 | 未授权决定 | 低 | 否 | closed | 均为基线实值，仅收紧断言，不改变行为或容差 | 无 | `tests/ui/test_wiring_confirmation.py`、`hashes-before.txt` |
| D-088 | D3b | `tests/support/independent_path_probe.py` 删除 D3b 的 4 条静态 + 2 条运行时基线行（范围外） | 范围偏差 | 低 | 否 | closed | 接受：D0 澄清授权各步删对应基线行；静态 23→19、运行时 12→10，只减不增，门禁 5 项 OK | 无 | `tests/support/independent_path_probe.py`、`test_results/pg05/D3b/baseline-after.json`、`gate.log` |
| D-089 | D3b | `cable_loss_monitor.__all__` 由 `["CableLossMonitor", "CableLossStats"]` 收紧为 `["CableLossMonitor"]`；统计类仅以导入绑定在监控命名空间可达 | 未授权决定 | 低 | 否 | open | 再导出登记：调用方=无外部调用方（仅监控模块内部使用），移除步骤=H3；验收为 H3 删除 `CableLossMonitor`/`cable_loss_monitor` 后 `git grep` 无 `from .*cable_loss_monitor import CableLossStats` 且该绑定消失 | H3 | `test_results/pg05/D3b/ast.txt`、`reproof.txt`、`imports.txt`、审查回传 |
| D-090 | D3b | 证据脚本 `stats_behavior.py` 初版把 `cable1` 等字段名写成字面量，触发 `test_cable_field_names_are_confined_to_the_value_objects` 仓库门禁 | 文档 | 低 | 否 | fixed | 已修：改为 `f"cable{index}"` 生成后 `--layer ui` 1890 项通过，行为基线 45 行与审查复跑一致 | 无 | `test_results/pg05/D3b/ui.log`、`stats-before.txt`、`stats-after.txt`、`review-ui.log` |
| D-091 | D4 | 范围外直接消费者机械改指导入：`tests/ui/test_cable_loss_page.py`、`tests/ui/test_visualization_page.py`、`tests/integration/test_independent_configuration_wizard.py`、`tools/benchmark_qml_plots.py` | 范围偏差 | 低 | 否 | closed | 理由：仅改导入来源，断言、容差与用例数不变；`--layer ui` 与定向用例通过 | 无 | `imports.txt`、`review-refs.txt`、`review-ui.log` |
| D-092 | D4 | 宽泛捕获基线条目 `PlotFigure.update_plot#1` 由 `presentation/qt/realtime_plot.py` 移至 `presentation/qt/plot_figure.py`（声明表条目） | 范围偏差 | 低 | 否 | closed | 理由：文件路径随纯搬移同步，捕获位置与语义未变；`BROAD_CATCH_BASELINE` 与代码严格相等，`--layer ui` 通过 | 无 | `tests/test_static_quality_gate.py:262`、`review-ui.log` |
| D-093 | D4 | `realtime_plot.__all__` 收窄为 `["RealTimePlotWidget"]`；内核符号不再经宿主再导出（`PlotFigure` 仅为宿主继承所需导入绑定，未导出）。内核 `__all__` 新增 `PlotFigure`、`compression_target_bands` | 未授权决定 | 低 | 否 | closed | 理由：全仓内核符号消费者已改指 `plot_figure`，`reproof` 证实无第二份实现、宿主无再导出绑定；绑定随 H 阶段退役宿主消失 | 无 | `reproof.txt`、`imports.txt`、`review-refs.txt`、`review-reproof.txt` |
| D-094 | D4 | 证据脚本 `render_hashes.py` 初版以 `"cable1"` 等字面量作 series 键，触发 `test_cable_field_names_are_confined_to_the_value_objects`（该门禁扫描根下非 `tests` 源，`test_results/**.py` 在扫描面内） | 文档 | 低 | 否 | fixed | 已修：改为 `f"cable{index}"` 生成后 `--layer ui` 1908 项通过；基线两次 6 帧哈希不变。后续步骤证据脚本同样须生成线缆键名 | 无 | `test_results/pg05/D4/ui.log`、`hashes-before.txt`、`hashes-after.txt`、`review-gate-cablefield.log` |
| D-095 | D4 | `split_module.py` 初稿经 PowerShell 文本替换中文标记失配，切分失败 | 文档 | 低 | 否 | fixed | 已修：整文件重写后切分/拼装成功；派生 `parts/` 与头部内存拼装和最终两文件一致（`review-split-repro.txt`） | 无 | `split_module.py`、`review-split-repro.txt` |
| D-096 | D4 | `tests/support/independent_path_probe.py` 删除 D4 的 6 条静态 + 2 条运行时基线行，拟议台账未单列 | 范围偏差 | 低 | 否 | closed | 理由：D0 计划澄清预先授权“每步删对应基线行”；静态 19→13、运行时 10→8，门禁 5 项 OK（删行前后各一次） | 无 | `imports.txt`、`gate-before.log`、`gate.log`、`review-gate.log` |
| D-097 | D4 | 计划 §73 要求的导入图 diff 未在 D4 证据目录落盘（审查时发现） | 文档 | 低 | 否 | fixed | 已修：补写 `imports.txt`（全仓 realtime_plot/plot_figure 引用面、D0 基线条数与 D4 剩余行 0/0）；`imports.py` 可复跑 | 无 | `test_results/pg05/D4/imports.txt`、`imports.py`、`imports.log`、`review-refs.txt` |
| D-098 | D5 | 范围外直接消费者 `tools/benchmark_qml_plots.py` 仅改 `QuickPlotWidget` 导入地址为 `quick.plot_widget` | 范围偏差 | 低 | 否 | closed | 接受：机械接入，1 行导入，无断言、默认值或行为变化；`--layer integration` 通过 | 无 | `imports.txt`、`diff.txt`、`review-r2-integration.log` |
| D-099 | D5 | `tests/support/independent_path_probe.py` 删除 D0 基线中 D5 的 6 条静态 + 3 条运行时行 | 范围偏差 | 低 | 否 | closed | 接受：机械接入，D0 澄清预先授权“每步删对应基线行”；静态 13→7、运行时 8→5，门禁删行前后双向可区分 | 无 | `gate-before.log`、`gate-stale.log`、`gate.log`、`imports.txt` |
| D-100 | D5 | `case-diff.txt` 初版为 `before_cases=0 after_cases=0`（基线日志重新生成后未重跑比对），与审查包“7 项逐项 ok→ok”不符 | 文档 | 低 | 否 | fixed | 已修：重跑 `compare_cases.py` 覆盖该文件，输出 7 条 `equal`、`added` 仅新增 1 项、`before_cases=7 after_cases=8 failures=0` | 无 | `test_results/pg05/D5/case-diff.txt`、`review-r2-cases.log` |
| D-101 | D5 | 审查探针 `test_results/pg05/D5/review-probe.py:185` 以 `"cable1"` 字面量作 panels，触发仓库门禁 `test_cable_field_names_are_confined_to_the_value_objects`（`test_results/**.py` 在扫描面内，与 D-094 同类） | 文档 | 低 | 否 | fixed | 已修：改为 `f"cable{1}"` 生成键名后 `--layer integration` 退出码 0；后续证据脚本同样须生成线缆键名 | 无 | `review-probe.py`、`review-probe.log`、`integration.log` |
| D-102 | D6 | `tests/support/independent_path_probe.py` 删除 D0 基线中 D6 的 1 条静态行（`quick.measurement_session -> presentation.qt.pages`）与 1 条运行时行（`presentation.qt.pages`） | 范围偏差 | 低 | 否 | closed | 接受：D0 澄清预先授权「每步删对应行」；机械接入，删行后门禁 5 项 OK、静态 7→6、运行时 5→4 | 无 | `test_results/pg05/D6/imports.txt`、`gate.log`、`reproof.txt` |
| D-103 | D6 | `tests/test_static_quality_gate.py` 宽泛捕获白名单键 `presentation/qt/pages.py` 改为 `presentation/qt/controller_binding.py` | 范围偏差 | 低 | 否 | closed | 接受：随文件搬移的机械表项，3 个条目（`bind_controller#1`/`close#1`/`_disconnect_controller_signals#1`）内容与语义不变；`--layer integration` 门禁通过（D-092 同类） | 无 | `tests/test_static_quality_gate.py`、`integration.log` |
| D-104 | D6 | 新增 `tests/ui/test_controller_binding.py`（7 个直接用例） | 范围偏差 | 低 | 否 | closed | 接受：计划 §75 要求迁出模型/状态增加直接单元测试；D4 新增 `tests/ui/test_plot_figure.py` 同类先例 | 无 | `tests/ui/test_controller_binding.py`、`case-diff.txt` |
| D-105 | D6 | `presentation/qt/power_configuration_page.py`、`test_configuration_page.py` 各 1 行导入改指 `controller_binding`（不在计划「修改范围」文件清单，但为直接消费者） | 范围偏差 | 低 | 否 | closed | 接受：计划「迁移全部消费者」与 §41 直接消费者机械接入授权；仅改导入地址，断言/用例数不变 | 无 | `diff.txt`、`imports.txt` |
| D-106 | D6 | `pages.py` 仍保留 `PageControllerBindingMixin` 模块级导入绑定（`BasePage` 继承所需），`from presentation.qt.pages import PageControllerBindingMixin` 技术上仍可达；计划要求「不保留再导出」 | 未授权决定 | 低 | 否 | closed | 接受：按“不对外声明导出”解释——`__all__` 已移除、无生产消费者经 `pages` 取该名（`imports.txt` 逐行核对）；盲区：未来 Widgets 页改回 `from pages import` 不触发 D6 自动门禁；`BasePage` 退役时自然清零 | H11 | `imports.txt`、`reproof.txt`、`review-pages-export-probe.txt` |
| D-107 | D6 | 审查指出“不再再导出”措辞过宽，且审查包把三模块 75/82 例数写在计划命令（2 模块）下；实际计划命令为 67 例 | 文档 | 低 | 否 | fixed | 已修：主台账 D6 行与 `record.md` 区分「计划命令 67 例」与「三模块 75/82 基线对照」，措辞改为「`__all__` 移除、导入绑定仍可达」并登记盲区 | 无 | `test_results/pg05/D6/record.md`、`unittest-plan.log`、`unittest-before.log`、`unittest.log` |
| D-108 | D7 | `ConnectionWorkerBinding(warn=None)` 的默认告警由模态 `QMessageBox.warning` 改为结构日志兜底；计划技术决定未点名 | 未授权决定 | 低 | 否 | closed | 接受：全仓 4 个构造点已核对——`main_window` 与 `quick/configuration_window` 两处生产装配显式注入（QMessageBox / QML 浮层告警），两处测试构造不触发告警路径；`_warn` 只在 `retry_cleanup` 失败时使用。建议 H11/装配收尾补“生产构造必须传 warn”静态守卫 | H11（建议，不强制） | `presentation/qt/connection_worker_binding.py`、`presentation/qt/main_window.py:95`、`presentation/qt/quick/configuration_window.py:94`、审查回传 |
| D-109 | D7 | 范围外机械接入：`instrument_discovery_panel.py` 令牌改指、`quick/ScanPromptCard.qml` 与两个界面 docstring、4 个测试导入改指、3 个 `tools` 改指、`tests/ui/test_main_window.py` AST 被测函数改指 | 范围偏差 | 低 | 否 | closed | 接受：逐项仅改导入/引用地址或注释，断言、容差、用例数未变；`--layer ui`/`integration`/全量均通过 | 无 | `test_results/pg05/D7/diff.txt`、`imports.txt`、`ui.log`、`integration.log` |
| D-110 | D7 | 审查包/拟写记录写“28 个接线模块”，实际 27（30 个文件去掉 2 个 `__init__` 与 `support.py`），D-056 同类计数复发 | 文档 | 低 | 否 | fixed | 已修：主台账 D7 行、`record.md` 与审查包改为 27；审查日志逐模块列名核对 | 无 | `test_results/pg05/D7/integration.log`、`review-integration.log` |
| D-111 | D7 | 审查发现 `tests/ui/test_scan_card.py:_scene` 仍从 `scan_card` 宿主取 `BACKDROP_MARGIN_X/Y`，且 `scan_card` 仍导入未使用的 `SCAN_CARD_HEADROOM`；审查包“外部消费者全部改指纯模块”不实 | 文档 | 低 | 否 | fixed | 已修：`_scene` 改从 `scan_card_metrics` 导入，宿主删除未使用绑定并把 docstring 引用改指纯模块；复跑 20 项 + 门禁 + `--layer ui`（1917 项）通过；增量复审确认仅 2 文件变化 | 无 | `test_results/pg05/D7/unittest-scan-card-fix.log`、`review-incremental-tokens.txt`、`review-incremental-tests.log` |
| D-112 | D7 | `baseline.json` 的 `lazy: 2` 易与“保留的 D0 基线行”混淆 | 计划澄清 | 低 | 否 | closed | 接受：`lazy` 是 D7 新增的惰性导入登记表（清单核对项）；“基线清零”指 `BASELINE_ROWS`/`RUNTIME_BASELINE` 为空，已在审查包、`record.md` 与门禁用例说明中写明 | 无 | `test_results/pg05/D7/baseline.json`、`gate.log` |
| D-113 | D7 | D7 日志原为 PowerShell UTF-16 重定向，中文乱码且未记录退出码（D-043 同类） | 文档 | 低 | 否 | fixed | 已修：新增 `run_utf8.py`，`gate/ui/integration/full/qml-release/launcher/evidence` 日志全部 UTF-8 直写、首行 `command:`、第二行 `exit=`；`unittest-scan-card-fix.log` 亦按同法重生成 | 无 | `test_results/pg05/D7/run_utf8.py`、`gate.log`、`ui.log`、`integration.log`、`full.log`、`qml-release.log` |
| D-114 | E1 | 共享 `control_state`/`confirming` 与各端页面现状的映射未对齐：`start` 以 `phase is IDLE`（全局活动）为前置，而 Widgets 驱动映射/功放页按本页 presenter（别页运行时仍可点开始并由 facade 报忙碌）；`confirming` 对所有 kind 发布，Quick 现状只对线损；`own_run`/`terminal_as_idle` 组合未文档化 | 未授权决定 | 低 | 否 | fixed | 保留：E1 只定型契约，不承诺页面等价。验收：E6/E7 双端对照新增“别页运行中开始可用性与反馈”“确认期文案”“终态状态文案”场景并逐项一致，决定写入记录。E3 补充：Quick 的 `confirming` 已改读共享会话快照（跨 kind 半幅对齐），Widgets 半幅、别页运行反馈与确认期文案仍按 E6/E7 复核。E6 补充：驱动映射半幅已按三项验收对齐——别页运行时开始/加载关闭且两端同样报告忙碌原因，确认期文案读共享快照，非本页/终态状态统一为“等待测量”（`test_results/pg05/E6/dual-end.txt`）；余下功放半幅由 E7 按原验收。E7 补充：功放半幅三项验收已对齐——别页运行时开始/加载关闭且两端同报忙碌、确认期文案读共享快照、非本页/终态状态归一为“等待测量”；`STOPPING` 关闭停止由探针双端一致（`test_results/pg05/E7/dual-end.txt`、`review/probe.txt`） | E11 | E1 行、`test_results/pg05/E1/record.md`、`review-package.md` 更正段、E3 行、`test_results/pg05/E6/dual-end.txt`、`test_results/pg05/E7/dual-end.txt`、`test_results/pg05/E7/review/probe.txt` |
| D-115 | E1 | E1 比对判定与 E11 同文，含模式切换/校准来源/归档事实，但 E1 无模式/校准状态；门禁用例只切换 `ready`/`stage_blocked`，`calibration_source` 两端硬编码为空，归档对照为同一 `_ArchivalProbe` 跑两遍 | 计划冲突 | 低 | 否 | fixed | 已修：对照成立范围缩为“适配器透明性与双端投影同源”，用例改名 `test_gate_input_changes_both_projections_identically`，审查包追加更正；模式/校准由 E2、真实双端归档由 E11 定型 | E2、E11 | `test_results/pg05/E1/review-package.md` 更正段、`tests/ui/test_measurement_session_adapter.py`、`contract-cases.txt` |
| D-116 | E1 | 相位/状态边界证据不足：停止请求即时投影 `STOPPING` 未被区分；`PagePhase` 与 `MeasurementStatus` 的 IDLE/RUNNING/STOPPING 同名同值可比较相等 | 文档 | 低 | 否 | fixed | 已修：新增 `test_stop_request_does_not_optimistically_project_stopping` 与 `test_phase_and_status_are_not_interchangeable`；审查 5 组变异均被区分（`review-inc-probe.log`） | 无 | `tests/ui/test_measurement_page_session.py`、`review-inc-probe.log`、`review-inc-unittest.log` |
| D-117 | E1 | `tests/test_presentation_boundaries.py` 的 `QT_FREE_PRESENTATION_MODULES` 两条登记在 E1 修改范围外 | 范围偏差 | 低 | 否 | closed | 接受：注册表条目属机械接入（§三.3），门禁未放宽且 `--layer ui` 1972 项通过 | 无 | `tests/test_presentation_boundaries.py`、`test_results/pg05/E1/ui.log` |
| D-118 | E1 | E1 修改范围内四个文件（`quick/measurement_session.py` 与三个测量页）未产生 diff；校准来源对照两侧为空 | 计划澄清 | 低 | 否 | closed | 接受：§执行约定允许范围内文件复核后保持不变，页面接入从 E2/E6/E7 开始；校准来源 E2 第一次定型，E1 显式登记为空而非伪装通过 | E2、E6、E7 | E1 行、`test_results/pg05/E1/record.md` |
| D-119 | E2 | 共享校准选择的公开面（键/加载与输入文案、`CalibrationSelection`、`LaunchInputSnapshot`、`record()`/`prompt()`/`input_checks()`）名称与形状由本步定型，计划未逐项点名 | 未授权决定 | 低 | 否 | closed | 接受：E2 即该契约的最小定型形态；30 项直接用例覆盖选择读写、摘要单点生成、加载目标/提示/检查、快照省略/包含；独立审查确认无第二份实现 | E6、E7、E11 只接同一规则 | `tests/ui/test_calibration_selection.py`、`test_results/pg05/E2/reproof.txt`、`review-notes.txt` |
| D-120 | E2 | `quick/measurement_session_adapter.py` 新增 `QuickCalibrationSelectionAdapter`；Quick 会话的 `cable_loss_selection`/`driver_mapping_selection` 由可写字段改为只读属性 | 未授权决定 | 低 | 否 | closed | 接受：计划点名该适配器文件但未点名类；适配器只读 provider、不缓存；“双端读取同一状态”直接实现只读属性，生产与测试无写入方（测试替身为自建页面）；缓存变异被 `test_adapter_follows_state_replacement_without_caching` 区分 | 无 | E2 行、`tests/ui/test_calibration_selection.py`、`test_results/pg05/E2/mutation.txt` |
| D-121 | E2 | `tests/test_presentation_boundaries.py` 的 `QT_FREE_PRESENTATION_MODULES` 增加 `calibration_selection.py`（范围外 1 行） | 范围偏差 | 低 | 否 | closed | 接受：公共规则 §三.3 注册表机械接入；门禁未放宽，`--layer ui` 2002 项通过 | 无 | 该文件、`test_results/pg05/E2/ui.log` |
| D-122 | E2 | 声明范围内 `cable_loss_page.py` 无 diff；`show_loaded_*` 保留 `sha256`/`size_bytes` 签名；`stage_result_loading.py:183` 另有 adoption 摘要；提示 owner 仍由视图传入 | 计划澄清 | 低 | 否 | closed | 接受：线损页无校准输入，按 §43 保持不变；签名保留以不改 `stage_result_loading` 调用方，digest 构造点移入 `record()`；“唯一摘要构造点”仅指受检四个页面/会话文件与**启动选择摘要**，adoption 摘要为既有、另一用途、同一文件事实、不在 E2 启动输入面；owner（“主功放”/“主功放测量”）属视图文案输入，规则同一 | E6、E7、E11（沿用同口径，不得复制摘要） | E2 行、`test_results/pg05/E2/digest-after.txt`、`review-digest-construction.txt`、`selection-matrix.txt` |
| D-123 | E2 | 审查发现 `diff.txt` 为 PowerShell 转码乱码且与 `git diff` 不一致；`mutation_probe.py` 的 `launch_includes_mapping_without_driver` 名为包含 mapping、实为空快照 | 文档 | 低 | 否 | fixed | 已修：`diff.txt` 由 Python 直写 UTF-8（621 行，与 `git diff` 逐字节一致）；该变异改为真正的“无驱放仍包含 mapping”实现，并新增 `adapter_caches_the_selection`，`mutation.txt` 重跑 5/5 均被区分 | 无 | `test_results/pg05/E2/diff.txt`、`mutation.txt`、`mutation_probe.py`、`review-diff-compare.txt`、`review-extra-probes.txt` |
| D-124 | E3 | `PageSessionSnapshot` 新增 `start_confirmations` 可观察计数（计划未点名可观察输出字段） | 未授权决定 | 低 | 否 | closed | 理由：E3 判据要求“双端确认次数与启动提交次数一致”，确认次数需可观察；与 `SESSION_OBSERVABLE_OUTPUTS`、数据类字段同表登记，15 项令牌用例与双端矩阵覆盖；审查判为授权落点 | E11（对照沿用同一计数） | 本文件 E3 行、`test_results/pg05/E3/token-matrix.txt`、`unittest.log` |
| D-125 | E3 | `request_start` 新增 `controller`/`run_id`/`request` 身份参数，`confirm_start` 新增 `token`/`controller`/`run_id`/`revalidate`；不带身份的纯状态调用保留（E1 状态机用例形态） | 未授权决定 | 低 | 否 | closed | 理由：计划授权本步定型确认令牌；两端生产视图均携带身份，纯状态路径只服务状态机用例（无身份比对的盲区已在 E3 剩余差异登记）；审查判为授权落点 | 无 | 本文件 E3 行、`test_results/pg05/E3/token-refs.txt`、`unittest.log` |
| D-126 | E3 | 视图接入形状：Widgets `_PendingWiring.request`→`token`、`_on_state_changed` 增 `observe`、`confirming` 改读共享快照；Quick `_confirm_start(accepted)`、`_revalidate_start`、`close` 同步关闭会话；Quick `confirming` 去掉“仅线损”的 kind 限制 | 未授权决定 | 低 | 否 | closed | 理由：均在计划声明的视图文件内、为最小接入；视图旧身份比较清零（`token-refs.txt`）；`--layer ui`/`--layer integration` 通过；跨 kind 效应并入 D-114 按 E6/E7 复核 | D-114（E6、E7） | 本文件 E3 行、`token-refs.txt`、`ui.log`、`integration.log` |
| D-127 | E3 | 审查发现新增必填字段后 `PhaseProjectionTests.test_phase_and_status_are_not_interchangeable` 退化：`assertRaises(TypeError)` 由“缺 `start_confirmations`”触发，不再验证 `phase` 类型互换 | 未授权决定（测试调整） | 低 | 否 | fixed | 已修：补 `start_confirmations=0`；定向构造探针证明字段齐全时错误为 `phase 必须是 PagePhase`、合法快照构造成功；修复后 91 项 OK，增量复审「通过」（审查回传的 F1 编号建议为 D-128，D-127 未占用，按顺序递增取 D-127） | 无 | `test_results/pg05/E3/targeted-probe.txt`、`unittest.log`、`review-followup-notes.txt`、`review-followup-probe.log` |
| D-128 | E4 | 共享公开面 `commit_launch`/`defer_launch_event` 与 `_replay_launch_events` 的签名（`replace_results`/`error_feedback`/`before_replay`）及“仅显式 `False` 拒绝”口径由本步定型，计划未逐项点名 | 未授权决定 | 低 | 否 | closed | 接受：本步即该契约的最小定型形态；12 条直接用例与 6 个变异覆盖；生产 `MeasurementStartDecision.launch` 返回 `bool`，`_archival_try_start` 同以 `is False` 判定；审查判为授权落点 | E11 沿用同一接口 | E4 行、`test_results/pg05/E4/unittest.log`、`mutation.txt` |
| D-129 | E4 | Widgets 暂存同步终态后，接受路径的归档日志行序由“终态归档行→已清空旧结果”变为“已清空旧结果→终态归档行”；点/曲线/来源/归档摘要/调用/可用性不变 | 计划冲突 | 低 | 否 | closed | 接受：按技术决定“启动被接受后替换旧结果、再按原顺序重放”的保守执行；`staging-cases.txt` 逐字段对照证明仅日志行序不同，测量状态与归档摘要全同；审查确认属计划内部口径冲突而非越界 | 无（E5 起沿用） | `staging-cases.txt`、`before.json`、`after.json`、`review/staging-after-review-fixed.json` |
| D-130 | E4 | `tests/ui/test_cable_loss_page.py` 新增 2 个页面级用例；计划只点名 `tests/ui/test_measurement_page_session.py` 的暂存/重放用例 | 范围偏差 | 低 | 否 | closed | 接受：纯测试增量，用于判据要求的同步终态只重放一次与拒绝错误送达的双端页面证据；未改断言口径或缩减覆盖 | 无 | 该测试文件、`unittest.log` |
| D-131 | E4 | Widgets `_on_step_pause`（线损路径 2）未纳入本步暂存集合，Quick 既有暂存保留；双端暂存集合因路径 2 归属而不完全对称 | 计划冲突 | 低 | 否 | closed | 接受：计划将线损路径 2 与退出确认交给 E5，E4 只收敛启动提交事件面；`grep-defer-calls.txt` 显示路径 2 仍走原同步路径，未新增第二套编排 | E5（验收：E5 双端路径 2 对照包含该事件的暂存/重放一致） | 代码 diff、`grep-defer-calls.txt`、E4 行 |
| D-132 | E4 | 审查发现 Widgets 行为探针用显示名“线缆1”（`CABLE_LABELS[0]`）作实时键，而 `CableLossProjection.store` 只认 `cable1`..`cable4`，`accepted_first_point` 等场景 `points=0`，首点对照为空 | 文档 | 低 | 否 | fixed | 已修：脚本改用 `domain.measurement.values._CABLE_FIELDS[0]`（运行时 `cable1`，不在证据脚本复制字面量、不触发单位边界门禁）；基线 worktree 与工作树重跑，首点/完成场景 `points=1`、`cable1 [[3.5],[2.0]]`，拒绝场景保留旧点且 `clear=0`；审查复跑主/基线输出分别与 `after.json`/`before.json` 完全相等，`test_architecture_dependencies` 76 项 OK | 无 | `staging_cases.py`、`before.json`、`after.json`、`staging-cases.txt`、`review/staging-after-review-fixed.json`、`review/staging-before-review-fixed.json`、`review/architecture-gate-review.log` |
| D-133 | E5 | `presentation/qt/main_window.py` 2 行接入不在计划修改范围（应判授权落点调整，不是机械接入）：导入 `confirm_with_wiring`，`confirm` 回调经其暂缓/恢复路径 2 | 范围偏差 | 低 | 否 | closed | 接受：退出确认的注册点在 `_build_window_shutdown`，语义决策全部在 `window_close.py`；计划执行策略已授权“窗口把退出确认交给会话”且落点仍在 `presentation/qt`；按 §三 形态判定记为授权落点调整 | 无 | `diff.txt`、E5 行 |
| D-134 | E5 | 新增公开符号 `Path2Handoff`、`confirm_with_wiring`（`window_close.__all__`）与私有身份记录 `_WaitingRun`；`Path2Handoff.launch` 把 `finish_submission` 从启动前移到启动命令返回后 | 未授权决定 | 低 | 否 | closed | 保留：计划只点名“共享待继续状态、worker/run 身份和取消收尾”，符号形状由实现决定；结算时机是 E1“只在提交结束后接受路径 2”与 E4“启动返回后立即重放”的共同要求，双端同一实现 | E6、E7（沿用同一交接，不复制） | 本行、`diff.txt`、`path2-cases.txt` |
| D-135 | E5 | Widgets `step_pause` 日志改为只在“所属运行且会话接受”之后输出；非所属运行或已失效暂停不再写入状态面板日志行（Quick 既有行为） | 未授权决定 | 低 | 否 | closed | 保留：会话只消费所属运行的路径 2 事件，双端对齐；可见面仅状态面板日志行，无测试或交互依赖（173 UI + 接线门禁通过） | 无 | `diff.txt`、`review-ui.log` |
| D-136 | E5 | 计划联合命令要求两模块同进程，而 `test_cable_loss_wait_cancellation` 先创建 `QCoreApplication`，使后续窗口用例无法创建 `QWidget`（`QApplication` 必须首建） | 计划冲突 | 低 | 否 | fixed | 已修：该模块改用离屏 `QApplication` 作测试宿主（`QT_QPA_PLATFORM=offscreen`），断言与线程收尾未改；联合命令 `OK` | 无 | `diff.txt`、`unittest.log` |
| D-138 | E5 | 首版变异执行器 `exec` 内存模块时未注册 `sys.modules`，`@dataclass` 在加载期抛错，8 个变异全部“非零退出”，`mutation.txt` 误记为 8/8 | 文档 | 低 | 否 | fixed | 已修：注册模块后重跑，7 个变异被真实断言区分（双端均失败）；`no_answer_handoff` 如实记为未区分——真实宿主 `Wiring.finish` 的 revision 守卫与 Widgets `_pending_wiring` 守卫先丢弃重复确认，代际检查为冗余防线；不再声称 8/8 | 无 | `mutant_runner.py`、`mutation.txt`、`mutation-*.txt`、`mutation.log` |
| D-139 | E5 | 首版红色证据 `red.log` 只含 5 个新用例中的 2 个（`Ran 2 tests`），且未记录旧实现出处，不能作为“同一用例集”对照 | 文档 | 低 | 否 | fixed | 已修：基线工作树 `db178727` + 当前测试文件重跑联合命令，10 用例 27 子用例失败（path2 答案 16、退出优先级 4、同步暂停暂存 5、跨运行/未就绪 2），来源与生成方式写入步骤记录；临时工作树已移除 | 无 | `red-full.txt` |
| D-140 | E6 | 启动接线确认改为异步 `QDialog`（`open()` + `finished`）并新增 `_WiringConfirm`/`invalidate_wiring`，替换页内同步 `prepare(confirm_connection=...)` | 未授权决定 | 低 | 否 | closed | 接受：计划执行策略只要求“QDialog 的返回通过统一确认接口进入会话”；E3/E5 已把 Widgets 线损页改为同形异步确认，本步沿用；返回仍只经 `confirm_start`；39 项单测与双端 9 场景通过 | E11 沿用 | E6 行、`test_results/pg05/E6/unittest.log`、`dual-end.txt`、`review/review-notes.md` |
| D-141 | E6 | 控制面投影改用共享快照与全局忙碌：别页运行时关闭开始/加载、`STOPPING` 时关闭停止、非本页/终态状态文案归一为“等待测量”、确认期文案读共享快照 | 未授权决定 | 低 | 否 | closed | 接受：D-114 的 E6 验收由 9 场景双端对照覆盖（`test_an_active_run_on_another_stage…`、`test_a_terminal_run…`、`dual-end.txt`）；终态归一沿用 Quick 既有权衡（阶段条/状态面板仍呈现终态） | D-114、E11 | E6 行、`dual-end.txt`、`tests/ui/test_driver_mapping_page.py` |
| D-142 | E6 | `_submit_start` 在 `commit_launch` 返回后调用 `finish_submission(bool(started))` | 未授权决定 | 低 | 否 | closed | 接受：与 Quick `_launch`、`Path2Handoff.launch` 同语义；驱动映射页无路径 2 交接可借用；提交计数与 E4 一致（接受场景两端 1=1） | E11 沿用 | E6 行、`test_accepted_start_counts_match_the_shared_session_and_controller`、`dual-end.txt` |
| D-143 | E6 | 拒绝场景“控制器被调用 1 次、共享会话提交计数 0”与清单“启动提交次数一致”存在文本冲突 | 计划冲突 | 低 | 否 | closed | 接受：E4 只统计被接受的提交；接受场景两端提交次数与控制器启动次数 1=1；按共享会话计数解释并写入双端矩阵 | E11 | `dual-end.txt`（`rejected`/`accepted` 行） |
| D-144 | E6 | 范围外 3 个直接消费者测试适配：`tests/ui/test_archival_display.py`、`tests/ui/test_measurement_start_facade.py`（驱动页纳入 `preflight`+`prepare_confirmed` 分支）、`tests/integration/test_simulated_run_lifecycle.py`（替代计划点名的 `test_main_window_flow.py` 落点，真实窗口场景在该模块）；另将两处假运行改为稳定 run 实例 | 范围偏差 | 低 | 否 | closed | 接受：断言未放宽、facade 门禁更严格；稳定 run 是 E3 令牌“同一运行对象”所需测试输入调整；实际落点仍在 `tests/` 与同一接线模块 | 无 | `diff.txt`、E6 行、`review/review-notes.md` |
| D-145 | E6 | `run_provider` 在 preflight 与确认后 `revalidate` 各读一次，旧页面“只读一次”的说明不再成立 | 计划冲突 | 低 | 否 | closed | 接受：E3 令牌要求重做 preflight 并比对同一运行对象；启动仍使用首次冻结请求；`test_start_forwards_explicit_command_after_preparation` 明确记录两次读取 | E11 | E6 行、`tests/ui/test_driver_mapping_page.py` |
| D-146 | E6 | 清单 grep 仍命中两处 `confirmation_pending`（`driver_mapping_page.py:255,714`），均为共享会话快照读取 | 文档 | 低 | 否 | closed | 接受：符合判据“只剩对共享会话的调用”；无本地启动分支或事件队列，无需代码改动 | 无 | `driver_mapping_page.py:255,714`、`review/review-notes.md` |
| D-147 | E6 | `_publish_idle_controls` 终态后以 `start/load=not _closed` 直接发布，绕过新 `is_busy` 门禁；未接 `signals.thread_finished`；`control_state`/`action_allowed` 与 `QuickMeasurementSessionAdapter` 仍无生产调用方，控制面合成在页面与 Quick 会话各写一份 | 未授权决定 | 低 | 否 | fixed | 责任 E11；验收：控制面由共享合成（或删除无用适配器），驱动页在 `thread_finished` 后刷新，双端对照新增“终态后 worker 收尾窗口”场景并逐项一致，且不改变启动拒绝语义。E7 补充：功放页 `_publish_idle_controls` 同样在终态后按 `not _closed` 发布开始/加载，E11 验收须一并覆盖功放页（E7 未新增该缺陷）。E11 已修：三页与 Quick 会话统一经 `QuickMeasurementSessionAdapter` 合成；适配器 `busy` 只关闭开始/加载；driver/amplifier 接 `thread_finished`；`_publish_idle_controls` 委托 `_refresh_controls()`；终态收尾窗口由集成用例与 `dual-end.txt` 覆盖。`allows/action_allowed` 仍仅测试使用，不构成生产门禁 | E11 行、D-173 | `driver_mapping_page.py`、`amplifier_page.py`、`quick/measurement_session.py`、E11 行、`test_results/pg05/E11/dual-end.txt` |
| D-148 | E7 | 启动接线确认改为异步 `QDialog`（`open()` + `finished`）并新增 `invalidate_wiring`/`bind_controller` 换 controller 作废；旧“确认期间换 controller 仍提交事前检查过的 controller”用例替换为 E3 契约用例；`_open_wiring` 新增对话框构造异常路径（`OSError`/`RuntimeError`/`ValueError` → 清确认并报错），计划未点名该失败路径 | 未授权决定 | 低 | 否 | closed | 接受：与 E5 线损页、E6 驱动映射页同形；E3 令牌契约要求换 controller 使旧确认失效，替换后的用例断言更严格（两个 controller 都不启动）；异常路径由 `review/probe.txt` 的 `factory_failure.*` 4 项验证（清确认、报错、不启动） | E11 | E7 行、`tests/ui/test_amplifier_page.py`、`test_results/pg05/E7/review/probe.txt` |
| D-149 | E7 | 双端缺输入提示称谓不同（Widgets“主功放” / Quick“主功放测量”）；`dual_end.py` 按日志类别与计数对照，不逐字比较视图称谓 | 文档 | 低 | 否 | closed | 接受：计划比对判据只要求两种驱动模式、恢复重试、关窗与迟到事件一致；忙碌反馈、确认期与终态文案逐项一致；称谓差异属既有视图文案，未改行为 | 无 | `dual-end.txt`、E7 行 |
| D-150 | E7 | 范围外直接消费者测试机械适配：`test_archival_display.py` 功放归档用例改为异步接线确认后再观察；`test_measurement_start_facade.py` 把功放页并入 `preflight` + `_submit_start` 分支并删除已无页面使用的 `prepare` else 分支；`test_simulated_run_lifecycle.py` 功放接线替身改真实 `QDialog` 并在确认后等待完成、删除随附无用的 `_Dialog` | 范围偏差 | 低 | 否 | closed | 接受：审查逐行核对删除行，断言未删除、未跳过、未放宽；实际落点仍在 `tests/` 直接消费者；计划点名的 `test_amplifier_recovery_progress.py` 复核无 diff | 无 | `diff.txt`、`review/review-notes.md`、E7 行 |
| D-151 | E8 | 共享 `CableLossResults`/`CableLossSnapshot` 的公开面（`store/merge/load/clear/select/follow_latest/snapshot/flush/pending` 与快照字段）由本步首次定型；计划只描述职责，未逐项点名 | 未授权决定 | 低 | 否 | closed | 接受：本步即该契约的最小定型形态；11 项直接用例、双端 12 场景矩阵与 12 个变异覆盖；`pending` 明确为证据用发布标记，生产路径不消费 | E11 沿用同一接口/快照 | `test_results/pg05/E8/reproof.txt`、`mutation.txt`、`projection-cases-after.txt` |
| D-152 | E8 | 保留 `CableLossPage._set_source_filename` 作为视图私有委托（`set_source` + 标签刷新），供既有页面用例设置“旧来源”场景 | 未授权决定 | 低 | 否 | closed | 接受：不新增公开符号，来源事实仍唯一由共享所有者持有；页面用例与双端矩阵覆盖 | 无 | `tests/ui/test_cable_loss_page.py`、`cable_loss_page.py` |
| D-153 | E8 | 计划清单 grep `flush_results\|clear_results\|_projection` 还命中 `CalibratedSession` 的驱动/功放同名刷新入口与模块名 `cable_loss_projection` | 计划冲突 | 低 | 否 | closed | 接受：按“线损投影所有权只有一处”解释，驱动/功放刷新属 E9/E10；`CableLossProjection()` 构造与线损字段仍只有共享模块一处 | E9、E10 | `test_results/pg05/E8/checklist.txt`、`reproof.txt` |
| D-154 | E8 | 首轮 `--layer ui` 因证据脚本 `projection_cases.py` 使用线缆字段字面量触发 `test_cable_field_names_are_confined_to_the_value_objects`（D-094/D-101 同类） | 文档 | 低 | 否 | fixed | 已修：改为 `f"cable{index}"` 生成键名后重跑，`--layer ui` 2065 项 OK，双端矩阵输出不变 | 无 | `projection_cases.py`、`ui.log`、`projection-diff.txt` |
| D-155 | E8 | Quick 绘图 thunk 现闭包 flush 时快照；发布后、绘制前到达的新点最多滞后约一个发布周期（约 100～200 ms） | 未授权决定 | 低 | 否 | closed | 接受：终态/路径 2 flush 后完整，图表与指标口径一致；`finished/stopped/error_flush` 与路径 2 矩阵、`test_simulated_run_lifecycle` 覆盖 | E11（对照以终态快照为准） | `quick/measurement_session.py:464`、`projection-cases-after.txt`、`integration.log` |
| D-156 | E8 | Quick `show_loaded_result` 不再发一次中间空发布，最终态一致 | 未授权决定 | 低 | 否 | closed | 接受：`load` 先 materialize 再清空并一次性发布；`load`/`invalid_load` 双端矩阵与页面用例一致 | 无 | `projection-cases-after.txt`、`tests/ui/test_cable_loss_page.py` |
| D-157 | E8 | `filename=None` 时来源文本由“来源文件：None”变为空 | 未授权决定 | 低 | 否 | closed | 接受：该入口无生产调用者；页面清空路径本就要求隐藏来源行，既有 `test_new_measurement_clears_the_selected_source_filename` 通过 | 无 | `cable_loss_projection.py:150-151`、`tests/ui/test_cable_loss_page.py` |
| D-158 | E9 | 新增 `DriverMappingBuffer(RealtimeMeasurementBuffer)` 与公开 `merge_point(point)`，名称/形状计划未逐项点名；两端各持一个实例 | 未授权决定 | 低 | 否 | closed | 接受：本步即“统一缓冲与浏览”的最小定型形态，落在计划点名的 `realtime_buffer.py`；去重、增益补齐与浏览继承由 2 项直接缓冲用例、13 项 `reproof` 与 4 个变异覆盖；审查判为授权落点 | E11 可复用同一缓冲 | `test_results/pg05/E9/reproof.txt`、`mutation.txt`、`record.md` |
| D-159 | E9 | 合并正式/存量结果时，对既有实时行缺失的 `gain` 按 `output - input` 派生；同一次合并会顺带补齐旧行增益（`browsing` 场景） | 未授权决定 | 低 | 否 | closed | 接受：只在 `merge_point` 发生，未改实时 `store` 语义；与旧页面“正式结果 gain = 输出 - 源功率”的既有约定一致；`browsing` 前后差异仅为增益列补齐 | 无 | `merge-diff.txt`、`realtime_buffer.py:169-177`、`record.md` |
| D-160 | E9 | Quick `DriverMappingSession._receive_result` 改为接受存量 `DriverMappingPageResultState`（此前仅正式 DTO，其他载荷报“不是正式结果模型”） | 未授权决定 | 低 | 否 | closed | 接受：计划“抽出 DTO/存量页面结果归一化、双端仅保留绑定”的直接结果；共享归一化由 Widgets 用例覆盖；Quick 无独立用例，端到端差异归 E11（D-163） | E11 | `quick/measurement_session.py:709-727`、`reproof.txt`、`record.md` |
| D-161 | E9 | 频率解析统一为 `Frequency.from_document_key`：Widgets 旧路径对 `"2400 MHz"` 静默丢点改为归一到 `2.4`；不可解析频率文本由“静默丢弃、无提示”改为“计为无效行并提示已跳过无效数据” | 未授权决定 | 低 | 否 | closed | 接受：归一化只做一次的直接结果，与 Quick 既有行为一致；`formal_dto` 与 `invalid_rows` 双树对照、`mutation.py` `no_unit_parse` 被区分 | 无 | `merge-diff.txt`、`mutation.txt`、`measurement_state.py:232-250` |
| D-162 | E9 | 合并产物只保留 `frequency`/`sweep_data`，同频点原有实时附加字段（`target_dbm`、`current_point`、`probe_index`、`analyzer_raw_power_dbm`、`gain_db` 等）不再进入缓冲记录 | 未授权决定 | 低 | 否 | closed | 接受：全仓 `presentation` 无这些键的读取方（审查探针核对），无可见影响；若后续出现消费方需重新评估 | 无（后续若接入需复核） | `test_results/pg05/E9/record.md`、审查回传 |
| D-163 | E9 | Quick 端正式结果由“整频点 `store` 替换”改为“按点合并”：实时独有点（不在正式结果内）会被保留，而非被替换掉 | 未授权决定 | 低 | 否 | closed | 接受：与 Widgets 既有合并语义对齐；正常流程实时点集与正式结果一致，无差异；E11 双端快照对照须包含“实时点与正式结果不完全重叠”样本 | E11（验收：该样本双端结果快照一致） | `quick/measurement_session.py:709-727`、`record.md`、审查回传 |
| D-164 | E10 | 新增 `AmplifierResults(RealtimeMeasurementBuffer)` 与 `bands_for()` 空默认，名称/形状计划未逐项点名；`bands_for()` 默认实际只被 `DriverMappingSession` 的 `CalibratedSession.flush_results` 共用（`CableLossSession` 自有 `flush_results`）。观察面语义瑕疵：`pending`/`flush()` 仅在 Widgets 路径调用，Quick 从不调 `_buffer.flush()` 致 `pending` 恒 True；`clear()` 置 True 与“自清空以来是否累积新结果”的文档相反 | 未授权决定 | 低 | 否 | closed | 接受：落在计划点名的 `realtime_buffer.py`，频点/目标带/浏览/清理由同一所有者持有，L1 清单与 L2 终止对照均覆盖；`pending` 当前无生产消费者，若 E11 复用该标志须先收口语义 | E11（仅当复用 `pending`/`flush`） | `test_results/pg05/E10/record.md`、`review/review-report.md`、`realtime_buffer.py:219-320` |
| D-165 | E10 | 范围外 `tests/integration/test_independent_configuration_wizard.py:1608-1613` 由 `amplifier._target_bands.get(...)` 改为 `amplifier.target_bands_for(...)` | 范围偏差 | 低 | 否 | closed | 接受：属 §三 第 2/4 类符号引用与调用名机械替换，断言、容差、跳过与用例数不变；审查复跑该模块 verdict 逐条不变 | 无 | `test_results/pg05/E10/review/review-report.md`、`cases-before.txt`/`cases-after.txt` |
| D-166 | E10 | `AmplifierSession.target_bands_for()` 为只读观察入口，计划未点名 | 未授权决定 | 低 | 否 | closed | 接受：只读 `bands_for()`，不构成第二份状态；当前仅由既有接线用例消费，属观察面而非生产契约 | 无 | `quick/measurement_session.py:803-805`、`test_independent_configuration_wizard.py` |
| D-167 | E10 | Widgets 主功放页的共享结果状态也开始持有目标带，视图未绘制；基线只有 Quick 持有 | 未授权决定 | 低 | 否 | closed | 接受：共享结果单一所有者的直接结果；`finalize` 对照仅多出 3 项状态事实，`plot_updates` 与基线相同，无可见行为变化 | 无 | `finalize-diff.txt`、`amplifier_page.py:128-130` |
| D-168 | E10 | 终止事件统一经 `ArchivalPageMixin._finalize_pending_results()`；定义=1 个基类钩子 + 2 个覆盖（Widgets `amplifier_page.py` / Quick `MeasurementSession`），终止顺序调用点只在 `archival_page.py`；Quick 基类移除三处显式 `flush_results()`。另：`replace_bands` docstring 称“把结果写进缓存后调用”，实际在 `_receive_result` 的 `store` 循环之前调用 | 未授权决定 | 低 | 否 | closed | 接受：刷新次数与执行前一致（Quick 终止各 1 次，Widgets 0 次重画），删除钩子/重复刷新均可被 `finalize` 对照区分；`replace_bands` 文档顺序与代码相反，属误导性文档，当前行为等价（结果 record 不含压缩事实），随 E11 文档更正 | E11（文档更正） | `archival_page.py:194/204/232`、`quick/measurement_session.py:315-317`、`review/review-report.md` |
| D-169 | E10 | 计划修改范围列 `tests/integration/test_simulated_run_lifecycle.py`，实际复核无需改动 | 计划冲突 | 低 | 否 | closed | 接受：计划只写修改范围、未要求必须产生 diff；现有用例已覆盖停止/完成/归档交接，改动后仍通过，无覆盖缺口 | 无 | `test_results/pg05/E10/review/review-report.md`、`integration.log` |
| D-170 | E10 | `realtime_buffer.py` 由纯 Python 缓存改为导入 `plot_figure`（matplotlib），导入闭包连带 `presentation.qt.theme`（PySide6.QtCore/QtGui）、`infrastructure.logging` 与 `cable_loss_projection`；模块头部仍写“纯 Python 缓存”，无门禁记录该闭包扩大 | 未授权决定 | 低 | 否 | closed | 责任 E11。验收：E11 记录中明确接受该导入闭包或将其移出；核实无无绘图生产入口依赖它；保留时更正 `realtime_buffer.py` 文档措辞。依据：计划技术决定授权复用 `compression_target_bands()` 且文件在 E10 范围内，分层门禁、依赖锁与投影纯度探针均通过，无 GUI-free 生产入口。E11 已结：`app/application/domain/infrastructure/instrument/tools` 零命中；消费者仅 presentation 页面/会话与 UI 测试；docstring 已更正；审查确认接受 | E11 行、D-171 | `realtime_buffer.py:1-8`、E11 行、`test_results/pg05/E11/d170-imports.txt` |
| D-171 | E11 | 范围外 `presentation/qt/realtime_buffer.py` 仅改模块 docstring（缓存/浏览/目标带与 `plot_figure` 导入闭包说明） | 范围偏差 | 低 | 否 | closed | 接受（授权落点调整）：D-170 验收要求更正该模块“纯 Python 缓存”的措辞；无行为、符号或导入变化，分层门禁与 integration 全层通过 | 无 | E11 行、`diff.txt`、`review/review-report.md` |
| D-172 | E11 | 范围外 `tests/ui/test_amplifier_page.py`、`tests/ui/test_driver_mapping_page.py` 更新终态断言与测试替身（新增 `thread_finished` 信号、`is_busy` 属性） | 范围偏差 | 低 | 否 | closed | 接受（授权落点调整）：D-147 授权的终态收尾窗口行为的直接测试消费者；两文件用例数 61+44=105 前后不变，未删/跳过用例，断言更严格（收尾窗口关闭、`thread_finished` 后恢复） | 无 | E11 行、`diff.txt`、`unittest.log` |
| D-173 | E11 | `QuickMeasurementSessionAdapter.controls()/control_state()/allows()` 新增可选 `busy`、`status`；`busy` 只关闭开始/加载，`status` 接收页面文案投影 | 未授权决定 | 低 | 否 | closed | 接受：计划“移除重复编排、页面只保留视图绑定”的最小实现；默认参数保持旧载荷；布尔结论仍由 `control_state()` 唯一计算，适配器只做收窄；共享合成与终态窗口用例覆盖 | E11 行 | `quick/measurement_session_adapter.py`、`tests/ui/test_measurement_page_session.py` |
| D-174 | E11 | Quick 控制面文案仍取 `workspace.stage_status(kind)`（非线损终态归一为 IDLE），Widgets 页面按“本页运行/终态”投影；cable 线损终态文案来源未改 | 未授权决定 | 低 | 否 | closed | 接受：E11 只收口控制面布尔合成，不改既有状态文案来源；cable 的“Widgets 非本页运行显示等待测量 / Quick 保留阶段状态”为既有分叉，已列入 F 阶段剩余差异与 V-003 同域观察 | F 阶段 | `quick/measurement_session.py`、`E11` 行、`review/review-report.md` |
| D-175 | E11 | 审查包/记录表述与实测不符：`DualEndSnapshotParityTests` 的 `quick` 参数未使用（同一路径自比较）、`_publish_idle_controls` 变异的区分者是页面 UI 用例、D-172 计数误写、`integration.log` 为 UTF-16 且缺命令/退出码首行 | 文档 | 低 | 否 | fixed | 已修：`review-package.md` 追加第 7 节更正并保留原文；E11 记录改以 `dual_end.py` 为双端主证据、写明变异区分者与 105→105；`integration.log` 转 UTF-8 并补 `command:`/`exit=0` 首行；审查复跑证据仍引用 `review/integration-rerun2.log` + meta | 无 | E11 行、`review-package.md` §7、`integration.log` |
| D-176 | F1 | 计划 F1「修改范围」未含证据工具；实际新增 `tools/capture_power_parity.py`，并在 `tools/capture_qml_widget_baseline.py` 增 `--power-parity` 与元数据 | 未授权决定 | 低 | 否 | closed | 接受：计划判据要求四态关键矩形与滚筒/`Cal.`/展开关键帧，现有 `--page power` 只产静态对；工具只做证据采集，形态与既有 `capture_rack_parity.py`/`capture_measurement_parity.py` 一致，不改产品行为 | 无 | `tools/capture_power_parity.py`、`test_results/pg05/F1/commands.log` |
| D-177 | F1 | QML 只读态对齐：提示移入滚动内容、行高 +2px 补偿、文案统一「当前配置只读：<原因>」、新增 `powerTitle`/`powerActions`/`powerCard_<supply>`/`powerReadOnlyNotice` objectName | 未授权决定 | 低 | 否 | closed | 接受：只读提示与 Widgets 同处、同宽、同文案；行高差为 QLabel/Label 度量差，补偿后关键矩形 ≤2，绑定态静态帧逐字节不变；objectName 仅诊断 | 无 | `docs/qml-widget-baseline/phase-1-power/geometry.json`、`test_results/pg05/F1/static-compare.txt` |
| D-178 | F1 | 删除 QML 空态文案「当前没有绑定电源。」（Widgets 空态为空白墙面） | 未授权决定 | 低 | 否 | closed | 接受：Widgets 是视觉基准，空态两端均为空白；该态无生产入口（排布页需两台电源落位），未弱化既有断言 | 无 | `power-empty-{widgets,qml}.png`、`test_results/pg05/F1/record.md` |
| D-179 | F1 | 采集工具在 pump 型事件循环下收不到 `DeferredDelete`，已完成的展开覆盖层仍可见并覆盖新卡片墙 | 文档 | 低 | 否 | closed | 证据方法：采集时显式投递 `DeferredDelete` 并断言 Widgets 只读态无残留覆盖层；生产事件循环会投递该事件，非产品缺陷 | 无 | `tools/capture_power_parity.py`、`power-read-only-widgets.png` |
| D-180 | F1 | 计划 F1「按差异修正…计划区」与实际不符：`PowerFormSection` 在两端始终 `setVisible(False)` 且不进布局 | 计划冲突 | 低 | 否 | closed | 按保守原则解释：无计划区画面可签收，本步只对照标题/卡片墙/动作区与四态；不复活被既有实现隐藏的表单 | F 阶段收口复核 | 计划 664 行、`power_configuration_page.py:282` |
| D-181 | F2 | 量测用 `objectName` 元数据：表根、两处提示、三张卡片、标题/编号、输入、扫描行与删除、汇总、动作栏与保存提示；其中 `scanHeader`/`dutGrid`/`testConfigurationErrorNote` 本轮未消费 | 未授权决定 | 低 | 否 | closed | 接受：仅 QObject 名称，无行为变化；保留为后续量测锚点 | 无 | `presentation/qt/quick/TestConfigurationForm.qml`、`test_results/pg05/F2/content-hashes.txt` |
| D-182 | F2 | `tools/capture_qml_widget_baseline.py` 新增 `--test-configuration-parity` 通道/元数据，新增 `tools/capture_test_configuration_parity.py`（计划修改范围外） | 范围偏差 | 低 | 否 | closed | 接受：仅证据工具，沿用 F1 `--power-parity` + `capture_power_parity.py` 先例（D-176），不改变生产行为 | 无 | `test_results/pg05/F2/diff-existing.txt`、`commands.log` |
| D-183 | F2 | `TestFormBinding` 追加频率数值 `valueChanged` 与 `freq_extra.textChanged` 刷新订阅（计划技术决定未点名） | 未授权决定 | 低 | 否 | closed | 接受：修复混合宿主在值驱动预览重算后仍显示旧文本/旧告警色的真实分叉；只改刷新时机，不改校验、DTO、控件结构或业务规则 | 无 | `presentation/qt/quick/configuration_form.py`、`test_results/pg05/F2/baseline.json`（invalid facts） |
| D-184 | F2 | 独立窗口表单补 `anchors.topMargin: 4`，对齐混合宿主（Widgets 页面根布局的 4px 顶边距） | 未授权决定 | 低 | 否 | closed | 接受：修复前五态整体高 4px 并以非零退出；补后最大差 0，只影响独立 QML 页外壳 | 无 | `presentation/qt/quick/TestConfigurationPage.qml`、`test_results/pg05/F2/geometry.json` |
| D-185 | F2 | 顶栏阶段条/徽标内部位置差：混合入口原生顶栏（`QuickStageRail` + 原生徽标宿主）与独立入口 `WorkspaceTopBar` 内同场景相比，阶段 01 +5、02 +10、03 −8、徽标 +7 逻辑像素，另有 y=52–53 整行 2px 带；阶段 0 基线已存在 | 文档 | 低 | 否 | closed | 接受：F2 顶栏关键矩形按容器口径（差 0），内部位置差按工作台公共 chrome 单列保留；若后续把内部位置计入单页门槛，需在 F 阶段补量/处置，不以字体抗锯齿结案 | F 阶段收口复核 | `docs/qml-widget-baseline/phase-1-test-configuration/README.md`、`test_results/pg05/F2/pixel-compare.txt`、`review/probe_topbar*.py` |
| D-186 | F2 | 只读提示前缀统一：混合宿主 `form.state.readOnly` 已带「当前配置只读：」，独立会话只给原因，QML 视图先剥离前缀再统一输出 | 未授权决定 | 低 | 否 | closed | 接受（F1 D-177 同款）：只影响可见文案一致性，不新增第二份原因来源；finalizing/cleanup 前缀措辞不在本步对照范围，留 F 阶段/G1 复核 | 无 | `presentation/qt/quick/TestConfigurationForm.qml`、`baseline.json`（read-only facts） |
| D-187 | F2 | 审查非阻断更正：归档计数 15→16；`diff-existing.txt` 按 git 原始字节重生成并校验 UTF-8；README 删除「非法输入红描边」不实描述；`commands.log` 补开发期失败运行；D-185 残差描述更正；`pixel_compare.py` 报告路径参数化；补全量离线复跑记录 | 文档 | 低 | 否 | fixed | 已修：审查回传后逐项更正，`content-hashes.txt` 重算并复核；未改产品文件与判据 | 无 | `test_results/pg05/F2/record.md`、`commands.log`、`pixel_compare.py`、`docs/qml-widget-baseline/phase-1-test-configuration/README.md` |
| D-188 | F3 | 共享 `HistoryActions.qml` 后 QML 控件对象名与空态文案变化；接线用例同步到共享名，「运行中加载」「非功放导出」改为断言共享会话的拒绝与反馈 | 未授权决定 | 低 | 否 | closed | 接受：与 Widgets 入口行为一致（导出项恒可点、由会话拒绝并提示），对象名仅为量测锚点；断言未弱化 | 无 | `presentation/qt/quick/HistoryWorkspace.qml`、`tests/integration/test_independent_configuration_wizard.py`、`test_results/pg05/F3/record.md` |
| D-189 | F3 | 计划 696 行要求「已加载文件名」关键矩形 ≤2px，但 Widgets 历史页不渲染该元素，字面判据不可执行 | 计划冲突 | 中 | 否 | closed | 按保守解释：`QML_ONLY_KEYS` 把 `loadedName` 排除出矩形键集合与差值，文件名/提示按业务事实核对；QML 新增的可见行在 README 明示，交 F 阶段收口书面接受（审查 R3 条件） | F 收口复核 | `tools/capture_history_parity.py:44`、`docs/qml-widget-baseline/phase-1-history/README.md`、`test_results/pg05/F3/review/review-report.md` |
| D-190 | F3 | `history_session` 新增 `historyActions` 适配器与 `previousFrequency`/`nextFrequency` 公开槽；频点文本/未加载提示对齐 Widgets；`reportHint` 事实门禁 | 未授权决定 | 低 | 否 | closed | 接受：适配器只做视图绑定、槽只转发既有浏览；审查后 `reportHint` 仅在「报告可用」态豁免，忙碌/缺失继续比较；频点槽已有 UI 单元用例，菜单点击级分派缺口登记 D-196 | 无 | `presentation/qt/quick/history_session.py`、`tests/ui/test_quick_history_session.py` |
| D-191 | F3 | 证据工具超计划修改范围：新增 `--history-parity`、新增 `tools/capture_history_parity.py`、修复模拟运行补丁目标、历史页源码/测试清单去重 | 范围偏差 | 低 | 否 | closed | 接受：F1/F2 同类先例；补丁目标修复仅影响证据采集子进程（`app.qt_composition.prepare_simulated_run`），产品代码未动 | 无 | `tools/capture_qml_widget_baseline.py`、`tools/capture_history_parity.py`、`test_results/pg05/F3/diff-existing.txt` |
| D-192 | F3 | 四态证据方法：阻塞 `report_for_result` 造忙碌、同时写正式/模拟结果根、频点带键仅后三态存在；三轮采集中 r1 为较早源码树 | 文档 | 低 | 否 | closed | 接受并在 README 写明：r1 保留作轨迹，r2/r3 为产品最终版；三轮相同的是 PNG 与 geometry；归档由审查修正后复采替换并重算摘要；空态 0 宽占位已移除、清单已去重 | 无 | `docs/qml-widget-baseline/phase-1-history/README.md`、`baseline.json`、`geometry.json`、`test_results/pg05/F3/review/review-report.md` |
| D-193 | F3 | 像素差异归因：已加载绘图区 0 差；空态 1,179 个 >0 / 908 >16（x 轴中文标题）；QML 独有文件名 1,226；chips 4,648；跨四态恒定 1px 底边差右 936/左 272 | 文档 | 低 | 否 | fixed | 已按实测改写 README（原「其余为标题抗锯齿与 QML 独有行」的归因不成立）；该 1px 底边差为既有 `MeasurementSurface`/`build_surface` 差，非本步引入 | 无 | `docs/qml-widget-baseline/phase-1-history/README.md`、`test_results/pg05/F3/pixel-compare.txt`、`test_results/pg05/F3/review/pixel-compare-recheck.txt` |
| D-194 | F3 | 接线用例终态等待与死锁：15 s `not controller.is_busy` 等待在连续全量后超时；`test_cable_results_flush...` 间歇死锁（GUI 在 `QTest.mouseClick`、工作线程在线损计算），12-15 00:46 全量卡死至 08:50 | 文档 | 中 | 否 | closed | 登记并复核：同树模块 3/3 通过（145.2/142.3/143.0 s），最终带 20 分钟看门狗全量 `EXIT=0`（670.3 s）；判为既有接线用例时序/死锁问题，非本步回归；后续运行一律带硬超时 | F4 收口复核 | `test_results/pg05/F3/full-suite-hung.log`、`wizard-attempt{1,2,3}.err.log`、`full-suite.log`、`probe-hang.log` |
| D-195 | F3 | 审查 R1/R2/R5/R7：归档 `baseline.json` 测试摘要过期、README「改动前/三轮一致/像素归因」不实、源码清单重复与 0 宽占位 | 文档 | 中 | 否 | fixed | 已修：按当前树复采替换归档 JSON/PNG（46 项摘要一致、10 PNG 逐字节相同），README 重写，清单去重、助手单列、跳过 0 宽项，`content-hashes.txt` 重算 25 项 | 无 | `docs/qml-widget-baseline/phase-1-history/`、`tools/capture_history_parity.py`、`tools/capture_qml_widget_baseline.py`、`test_results/pg05/F3/content-hashes.txt` |
| D-196 | F3 | 审查 R4/R6：`reportHint` 整键排除、空态文件名行/非功放报告副本/频点浏览槽覆盖缺口 | 文档 | 低 | 否 | fixed | 已修：`reportHint` 仅豁免 `loaded` 态；补空态文件名隐藏、非功放 `requestExport("report")` 拒绝、`historyActions` 频点浏览用例；剩余共享菜单点击级分派与上一/下一频点点击未覆盖，接受并留 F4 | F4 收口复核 | `tools/capture_history_parity.py`、`tests/integration/test_independent_configuration_wizard.py`、`tests/ui/test_quick_history_session.py` |
| D-197 | F4 | 旧路线图（2026-12-11 现状复核 128 行）记载的本地 `C:\Users\dell\OneDrive\opencode\animation-check\` 发牌关键帧目录已空，300/800/1500 ms 原图、原采集提交与哈希不可复核 | 文档 | 低 | 否 | closed | 接受并在 README 写明：按共享时间轴重采发牌/翻牌/收牌/发现↔排布往返 22 对（44 张），旧记录“落点/翻面顺序/牌背画面”由新帧复核；既有归档 20 张（`dbfd09d`）复核后逐字节沿用 | 无 | `docs/qml-widget-baseline/phase-1-discovery/README.md`、`interaction/metadata.json`、`test_results/pg05/F4/compare-before.txt` |
| D-198 | F4 | 中间帧新发现差异：QML 发牌/翻牌/收牌场景画卡片投影带（y≈40–46/298–310，带内最大 77 级），翻牌帧另含 `_paint_flip` +4% 高度放大（最大 201–226 级）；Widgets 同一位置为面板底色；静态 results/selected 带内 0 个 >16 | 文档 | 低 | 否 | closed | 接受并登记 README 剩余差异：卡片本体与位置逐像素相同，属动画绘制路径差；F4 只补证据、不改渲染代码（无授权），阶段 F 收口时复核处置结论 | 无 | `docs/qml-widget-baseline/phase-1-discovery/README.md`、`test_results/pg05/F4/pixel-compare.txt`、`pixel-details.txt` |
| D-199 | F4 | 同仓另一会话在 F4 期间提交 `d5f0af3`/`a493aff`（仅 docs）并在工作树留下未完成改动（`tools/run_tests.py` 的 `integration_module_steps()` 返回 None、`tests/test_test_runner_contract.py`、`tools/pg05_*.py`、两份需求说明书） | 文档 | 中 | 否 | closed | 登记：不属 F4，未暂存/未提交/未纳入哈希；因其使仓内全量 runner 不可用，F4 全量证据改在隔离副本（`git worktree` at `a493aff` + 本步改动）取得并 `EXIT=0`（570.9 s），审查者核证该日志并就 5 项门禁与采集/接线模块独立复跑 | 无 | `test_results/pg05/F4/status.txt`、`full-suite-isolated.log`、`full-suite-isolated.exit.txt`、`commands.log` #10/#15、`review/review-report.md` |
| D-200 | F4 | 证据脚本 `test_results/pg05/F4/diff_heatmap.py` 的 `10 ** 9` 被架构门禁（`test_power_conversions_live_only_in_the_measurement_value_objects`，扫描含 `test_results/**/*.py`）扫到，首轮仓内全量根模块 3,066 项失败 1 | 文档 | 低 | 否 | fixed | 已修：初值改用 `left.width()/left.height()`；边界用例 3/3 `OK`（4.7 s）；`tests.test_architecture_dependencies` 76 项 `OK`；审查者复跑 5 项门禁 171 项 `OK`；隔离副本全量 `EXIT=0` | 无 | `test_results/pg05/F4/diff_heatmap.py`、`test_results/pg05/F4/full-suite.log`、`full-suite-isolated.log`、`review/recheck-gates.log` |
| D-201 | F4 | F4 归档除 README/sha256 外还改了 `interaction/metadata.json`、新增 44 张关键帧与 `test_results/pg05/F4/` 证据脚本（计划修改范围未逐项列名） | 范围偏差 | 低 | 否 | closed | 接受（授权落点调整）：属计划 657/707/710 行「证据落点 `docs/qml-widget-baseline/phase-1-discovery/`」「按现有资源归档策略保存证据位置、哈希和关键小图」与执行策略「更新 phase-1-discovery/ 记录」的授权落点；无产品代码改动 | 无 | `docs/qml-widget-baseline/phase-1-discovery/`、`test_results/pg05/F4/content-hashes.txt` |
| D-202 | F4 | 审查 F-1/F-2（文档，非阻断）：README 原写「跨端 return-end 仅剩动效开关与 34 个卡片圆角像素差」不实（34 是 >16 计数、位置为 y≈156–189 扫描行文字/下拉框，跨端 >2 残差 = 2,524 开关 + 159）；投影带「2.7–6.9 千 >16、最大 ~75」只对发牌帧成立（翻牌与 return-235 为 5.8–8.1 千、最大 201–226 级，含 `_paint_flip` +4% 高度放大） | 文档 | 低 | 否 | fixed | 已修：README 三行按实测改写（跨端残差 2,524+159/>16 34/最大 146；投影带限定发牌帧 3.1–7.7 千/77 级，翻牌另注 +4% 高度放大；静态带内 0 个 >16），细项并入 `pixel-details.txt`；`content-hashes.txt` 重算 60 项（`45310B86…C129`）；无需新增图片 | 无 | `docs/qml-widget-baseline/phase-1-discovery/README.md`、`test_results/pg05/F4/pixel-details.txt`、`review/probe-band.txt`、`review/probe-returnend.txt`、`review/review-report.md` (F-1/F-2) |



约定：

- 编号 `D-###` 顺序递增，不复用。
- 类别取 `../.opencode/prompt/公共规则.md` §一 的九类，另加 §二 的六类。
- 阻断为“是”表示本步未提交。
- 状态只取四个值：`open` 未闭环 / `fixed` 本步已修 / `closed` 已核关闭或不需处理 / `escalated` 升格新步骤。
- `fixed` 必须附证据；`escalated` 必须附新步骤编号（并在计划里补该步）；`closed` 必须附理由。缺一项按未完成处理。
- 「影响后续步骤」为「无」或步骤编号（多个逗号分隔）。影响后续步骤非「无」的 `open` 行即跨步债务，每步开始前只读这些行。
- 非阻断项不得以“后续处理”结案：要么本步 `fixed`，要么指明责任步骤，要么 `escalated`。
- 每步新增跨步债务 ≤ 2 条（`../.opencode/prompt/公共规则.md` §四）；超出时本步判「需裁决」，不得靠拆行、拆条目绕过。

## 待核实

| 编号 | 来源步骤 | 猜测 | 核实方法 | 结论 |
| --- | --- | --- | --- | --- |
| V-001 | B1 | 未跟踪文件 `tools/demo_video_capture.py` 可能来自其他会话或用户本地工作，与本步无关 | 查看该文件内容与出处，确认归属后再决定是否提交 | 未核实；已排除在本步提交之外 |
| V-002 | B2 | 未跟踪文件 `tools/demo_video_compose.py`（演示视频剪辑工具，0:47 才出现在工作树）同属用户/其他会话的本地工作，与 B2 无关 | 查看该文件内容与出处，确认归属后再决定是否提交 | 已读首行 docstring 确认为视频剪辑脚本；归属未核实，已排除在本步提交之外 |
| V-003 | E11 | 真实 `stage=COMPLETED` 时 `stage_start_reason(kind)` 可能返回封锁原因，终态 `thread_finished` 后开始按钮在 Widgets 与 Quick 仍保持关闭；E11 的双端/集成证据用 provider 返回 `None` | F 阶段用真实 manifest 补证，或作为已接受差异登记 | 未核实；已在 E11 记录与 D-174 列出 |
