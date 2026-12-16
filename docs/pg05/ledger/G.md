## 阶段 G 步骤记录

### G1 · 完整 Mock 路径验证，无驱放
- 状态：非阻断。独立审查确认路径、归档和正常关闭判据通过；冻结 diff 的中文显示问题已补存并核验原始 UTF-8 差异，受审源码未变。
- 交付：`test: G1 验证无驱放 Mock 完整路径`（测试、本记录、计划 G1 勾选同次提交，以 Git 历史定位）。
- 影响与出口：`tests/integration/test_independent_configuration_wizard.py` → `launcher --quick-preview` → 独立向导、仿真测量、报告与历史、正常关窗。向导模块新增进程级用例并加强既有配置夹具的页面核对；计划点名的 `test_simulated_run_lifecycle` 和 `test_run_history_service` 做兼容回归，无需改动；整层出口 G6，批次 G-1。
- 判据及反证：配置新建和载入、绑定、排布、电源、测试配置、线损、功放、历史及关闭逐项验证，实际子进程退出 0。归档文件清单、业务数据、历史及清理事实与执行前基线一致，独立审查补比对 HTML；跳过电源页和报告缺图均在预期断言失败并非零退出（L2）。计划三模块及提交用全量离线回归均通过；审查核证通用门禁、独立复跑专项。
- 台账变化：新增、继承本步责任、解决和改派均无。写前核对全局 11 条 `open`，其中 7 条未分配；D-217/D-218 同号修订以末行为准，无 G1 阻断。D-186 现有接受结论不变，另核已冻结配置只读前缀出现一次。D-194/D-218 本步未复现。
- 剩余事项：无 G1 待办。F 阶段出口保持独立，G1 的直接前置按计划为 F1～F8；阶段和批次出口分别核验。
- 验证缺口：报告图校验实际文件、文件签名和相对链接，未比较像素；系统浏览器打开以拦截 QDesktopServices 调用验证目标路径。连接失败或清理态的文案、真实仪器和原生窗口对话框未纳入本次无驱放离屏场景。
- 本步证据：[G1 执行与审查记录](../../../artifacts/pg05/G1/execution/b2f0f071bc094e0489852887b26d1ca5-snapshot/record.md)（本地 `artifacts/`）；复跑入口为 `tests.integration.test_independent_configuration_wizard.NoDriverMockPathTests`。

### G2 · 完整 Mock 路径验证，有驱放
- 状态：通过，非阻断。最终指定 integration runner 与定点复跑均退出 0；独立复核针对最终提交候选和执行证据。
- 交付：`test: G2 验证有驱放 Mock 完整路径`（两份接线测试、本记录、计划 G2 勾选同次提交，以 Git 历史定位）。
- 影响与出口：`tests/integration/test_independent_configuration_wizard.py` → 有驱放独立向导 → 线损、驱动映射、主功放、历史/报告/导出与正常关窗；`tests/integration/test_config_save_roundtrip.py` → 配置保存与正式仓储读回。计划点名的 `test_simulated_run_lifecycle.py` 做兼容回归但未改动；整层出口 G6，批次 G-1。
- 判据及反证：计划指定 integration runner 退出码 0；仓库门禁、UI 层及三个接线模块 7 个阶段全部退出 0，最终日志记录 176/2092/5/57/9 项测试均 OK。正向用例核对同一运行的三阶段完成状态、阶段指针 measurement_id、完整阶段归档文件集及 SHA-256、校准来源路径/digest、`calibration_inputs.json` 消费记录、历史加载、报告图/CSV、导出和正常关闭。L2 反证覆盖跳过有驱放 `driver_mapping` 仍不能启动功放，以及所选驱动映射文件被修改后功放阶段保持 pending 且无结果指针。正式 `JsonConfigurationAdapter` 执行 load/save 后字节不变；固定 SHA-256 与执行前基线一致，schema 1.2 和多段计划顺序、数值保持。
- 台账变化：新增、继承、解决和改派均无；本步负责的 open 清零 0/0，新增 open 0。写前核对全局 11 条 open、7 条未分配，D-217/D-218 同号修订以末行为准且已由 F8 关闭；本步不改全局偏差表。
- 剩余事项：G2 判据完成，无功能待办。真实仪器、真实硬件恢复、真实 GPU/屏幕和原生模态对话框未纳入本步 Mock 判据；G3 及后续步骤按计划执行。
- 验证缺口：向导测试进程退出时报告 `gc: 141 uncollectable objects at shutdown`；测试模块和 runner 仍退出 0，该诊断未归因，保留为未解决风险。QML 门禁早期两次完整运行的失败证据继续保留，未推断其警告根因。
- 本步证据：[G2 执行记录](../../../artifacts/pg05/G2/execution/20261216T024756Z-96ad14606c68/record.md)；最终 runner `artifacts/pg05/G2/execution/20261216T024756Z-96ad14606c68/`；最终定点复跑 `artifacts/pg05/G2/targeted/20261216T030248Z-5105bd9e6575/`；最终独立审查记录 `artifacts/pg05/G2/review/final-20261216T021442Z/`。

### G3 · 复测原生另存取消与关闭
- 状态：通过，非阻断。独立审查判定通过；审查者独立复跑接线模块、单用例与邻接向导，并以 HEAD QML 在桌面探针复现旧崩溃。
- 交付：`fix: G3 原生另存取消与关闭复测`（`HistoryWorkspace.qml` 一次性另存对话框、回归用例、本记录、计划 G3 勾选同次提交，以 Git 历史定位）。基线 `82cadf1`（G2 提交），执行前工作树干净；受审 2 文件：`HistoryWorkspace.qml` `69674bef…9c199`、`test_history_window_shutdown.py` `6da3341…1d61`，diff 见审查包；`history_session.py`、`application_window.py` 未改。提示词仓库 `f1f481c` 干净。
- 影响与出口：`presentation/qt/quick/HistoryWorkspace.qml` 的 `onExportRequested` → 原生 Windows「另存」对话框；每次请求新建 `FileDialog`、关闭后在下一轮事件循环销毁，窗口弱引用、引擎公开销毁与业务安全停机顺序保持。直接消费者 `tests.integration.test_independent_configuration_wizard` 回归退出 0；新增 `test_each_export_request_uses_a_fresh_save_dialog` 锁定旧实例销毁与新实例产生；整层出口 G6，批次 G-1。
- 判据及反证：计划指定 integration runner 退出 0（编译、依赖、7 项门禁、UI 层与接线模块全 0，154.7 s）。同机原生复测修复后 cancel/accept/repeat/real_repeat 为 10/10、10/10、20/20、10/10，全部退出 0 且日志可见 `#32770`，无 `0xC0000005`；修复前同一探针 `repeat` 10/10 崩溃（`-1073741819`，故障模块 `qwindows.dll` 0x16fda），`cancel`/`accept`/真实取消 10/10 通过。最小调用链为 `requestExport` → `onExportRequested` → `QQuickAbstractDialog::open()` 复用旧 `QWindowsFileDialogHelper` → `show()`；真实取消或 ≥2 s 间隔不复现，每次新实例 10/10 不复现。新增用例在 HEAD QML 失败（旧实例取消后仍有效）、修复版通过；审查者独立复现 HEAD `repeat` 2/2、`accept_repeat` 1/1 崩溃，修复版通过（L2 用例区分 + L3 桌面 A/B）。
- 台账变化：新增、继承本步责任、解决和改派均无。写前经 `context G3` 与 `stats` 核对进度 47/65、全局 11 条 `open`（D-003/006/013/021/024/026/031/034/041/046/089）均非 G3 责任；本步不改全局偏差表。
- 剩余事项：无 G3 待办；阶段 G 出口仍待 G4～G6。
- 验证缺口：文档记载的「取消 → 关闭」链修复前后均退出 0，不构成区分证据；新增自动用例只锁 reject 分支，accept 分支的销毁由桌面探针验证但未进断言；`onExportChanged` 程序化关闭路径在原生模态窗口期重入挂起、未独立验证（该路径与 HEAD 相同）；窗口仍开着原生存盘对话框时关窗、`createObject` 失败路径仅静态阅读；早期变体探针脚本哈希未随证据保留，修复版主探针与哈希已归档 `probe/`。
- 本步证据：[G3 执行证据](../../../artifacts/pg05/G3/execution/20261216T051300Z-4270d37fbe48/record.md)；最终 runner 同目录；桌面复测 `artifacts/pg05/G3/execution/20261216T050527Z-final-cancel/` 等；独立审查 [审查报告](../../../artifacts/pg05/G3/review/20261216T051729Z/reviewer/review-report.md) 与复跑 `20261216T052332Z-7344bbc5a4b0/`、`20261216T052633Z-adfcbc1a3755/`。
