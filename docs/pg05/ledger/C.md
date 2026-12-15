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


