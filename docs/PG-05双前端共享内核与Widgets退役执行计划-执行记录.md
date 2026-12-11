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

## 偏差台账

| 编号 | 步骤 | 现象 | 类别 | 严重度 | 阻断 | 处置 | 影响后续步骤 | 证据 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| D-001 | B1 | 私有校验辅助 `_finite_non_negative`/`_power_delay` 随数据类唯一化迁入模型，并以私有名导回 `power_card.py` 供控件侧校验 | 未授权决定 | 低 | 否 | 保留：AST 等价、仅一份实现、模型仍 Qt-free | B2、H9b | `test_results/pg05/B1/ast.txt`、`reproof.txt` |
| D-002 | B1 | 失败模式“`card_paint_types.py` 仍从 `power_card.py` 导入”与“绘制留给 B2”字面冲突；实际保留的是 `render_power_card` | 计划冲突 | 低 | 否 | 按保守解释继续：本步已迁移的数据/常量不得经 `power_card.py` 消费 | B2 | `test_results/pg05/B1/imports.txt` |
| D-003 | B1 | Widgets/测试兼容再导出调用方：`power_card_wall.py:40`、`power_configuration_page.py:86`、`tests/integration/test_main_window_flow.py:1097`、`tests/ui/test_power_card.py:21`、`test_power_card_wall.py:12`、`test_power_configuration_page.py:17`、`test_quick_power_calibration_fill.py:21` | 未授权决定 | 低 | 否 | 保留至 H9b 逐项迁移并清零（含私有名 `_finite_non_negative`） | H9b | `test_results/pg05/B1/imports.txt` |
| D-004 | B1 | `presentation/qt/quick/PowerConfigurationForm.qml:85` 注释仍称尺寸常量来自 `power_card.py` | 文档 | 低 | 否 | 登记；QML 不在本步范围，待 B2/H 阶段同步注释 | B2 | `presentation/qt/quick/PowerConfigurationForm.qml:85` |

## 待核实

| 编号 | 来源步骤 | 猜测 | 核实方法 | 结论 |
| --- | --- | --- | --- | --- |
| V-001 | B1 | 未跟踪文件 `tools/demo_video_capture.py` 可能来自其他会话或用户本地工作，与本步无关 | 查看该文件内容与出处，确认归属后再决定是否提交 | 未核实；已排除在本步提交之外 |
