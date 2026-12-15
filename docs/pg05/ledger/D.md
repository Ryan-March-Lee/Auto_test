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

