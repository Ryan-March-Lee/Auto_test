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

### G4 · 切换前验证与回退记录
- 状态：非阻断。独立审查判定非阻断并确认范围、通用结果核证、定向复跑与 L2 探针；审查条件（补记审查包 diff 编码说明/正确 UTF-8 差异、清单声明截断盲区、`show_help()` 页脚无调用方）已在本记录落实，无需改源码或重跑。
- 交付：`test: G4 切换前验证与回退记录`（`launcher.py` 回退帮助、两份测试、本记录与计划 G4 勾选同次提交，以 Git 历史定位）。
- 基线与受审版本：基线 `f373a17e2a21aca248d6d8135d32a78a57ade9c9`（执行前工作树干净）；受审 3 文件 `launcher.py` `2590d2c1…7bd744`、`tests/test_launcher.py` `1165e7a2…dc794`、`tests/test_qml_release_gate.py` `e58dc4ad…4f88a`；正确 UTF-8 diff `artifacts/pg05/G4/execution/20261216T080327Z-5456a6cea327/diff-utf8.txt`（审查包 `diff.txt` 经 PowerShell 转码中文乱码，源码与现场一致，审查者另存 `live-diff-utf8.txt` 与本目录逐字节相同）；提示词仓库 `138f3788` 干净。
- 影响与出口：`launcher.py` 仅回退帮助文本（`--widgets` 明确为「回退：显式启动原 Widgets 混合窗口」并补页脚回退说明），无启动逻辑变化；`tests/test_launcher.py` 新增帮助/互斥断言；`tests/test_qml_release_gate.py` 新增发布清单声明与实际隔离产物一致性断言及 `--widgets` 隔离发布混合窗口探针。人工审查点 G-2，整层出口 G6。
- 判据及反证：全量离线 `tools/run_tests.py --evidence pg05/G4/execution` 退出 0（506.19 s，33 步全 0，31 次 unittest 共 5819 项 OK、根套件 10 项既有跳过）；指定 QML 门禁 `tools/run_logged.py --group pg05/G4/review -- <python> -m unittest tests.test_qml_release_gate -v` 退出 0（4 项 OK，22.899 s）；经 `run_logged` 的 `launcher.py --check`（1.907 s）与 `--validate-config`（0.391 s，仅 5 条既有模拟绑定警告）退出 0；发布隔离实际产物清单与 `release_manifest.py` 18 项声明一致，独立 `--quick-preview`、混合 `--widgets` 与直接混合探针均加载成功并正常关窗；逐页签收（欢迎/发现/排布归档与 F1～F8 非阻断）与切换门槛逐项核对，全局 11 条 open 均非 G4 责任、无阻断项；回退基线 `7636b83`（保留混合默认提交），操作 `launcher.py --widgets` 在隔离发布副本真实执行，G5 后回退 G5 切换提交或使用 `--widgets`，不预填 SHA。L2 探针删除隔离副本 `main_window.py` 后独立探针 rc=0 而混合 `--widgets` rc=6，区分「只验证独立窗口」失败模式；审查者探针 A 记录清单断言不能识别 `RELEASE_FILES` 声明自身被截断的盲区。
- 台账变化：新增、继承本步责任、解决和改派均无。写前经 `context G4` 与 `stats` 核对进度 48/65、偏差 221（open 11、fixed 68、closed 142、escalated 0）、未分配 7，均非 G4 责任；本步不改全局偏差表。
- 剩余事项：无 G4 待办；阶段 G 出口仍待 G5、G6。
- 验证缺口：发布探针使用 offscreen/软件 Qt，未覆盖真实桌面/GPU 与窗口管理器关闭确认；混合探针关窗拒绝分支仅静态核实；清单断言不能识别声明自身截断（后续修改发布边界时补独立源树必要文件清单断言）；`show_help()` 页脚当前无调用方，`--help` 输出由 argparse 提供；回退演练为隔离发布副本等价命令验证，未另做独立桌面手工会话。
- 本步证据：[G4 执行证据](../../../artifacts/pg05/G4/execution/20261216T080327Z-5456a6cea327/record.md)（同目录 runner 日志与 `diff-utf8.txt`）；定向门禁/启动/配置日志 `artifacts/pg05/G4/review/20261216T081201Z-8aec7a63b04a/`、`artifacts/pg05/G4/execution/20261216T081201Z-3efbccbbd70b/`、`.../1d7982b812f2/`；快照 `artifacts/pg05/G4/snapshots/`；独立审查 [审查报告](../../../artifacts/pg05/G4/review/reviewer-20261216T082000Z/review-report.md) 与复跑 `20261216T081527Z-30bd4863a1d8/`、`.../5ce535ec35a3/`、`.../45dcddb437d3/`。

### G5 · 独立提交默认入口切换
- 状态：通过，非阻断。独立审查首次发现 QML 事件循环非零返回时缺少诊断；已补充统一标准错误输出与回归断言，修复后独立复审通过，未遗留 G5 阻断项。
- 交付：默认入口切换候选（`launcher.py` 无参数默认启动独立 QML，`--quick-preview` 选择同一装配，`--widgets` 保留原 Widgets 混合窗口回退），并更新 `launch_qml.py`、入口测试、QML 发布门禁及三份 PG-05 文档；本步计划勾选、代码、测试与记录按入口切换单独提交，以提交历史定位。
- 基线与受审版本：业务基线 `899edfc0c01a8ac9b7e2438f144821caf8bffdd5`，执行前工作树干净；提示词仓库 `138f378892400c788a19a67588a883164d8afbb5`，工作树干净。受审输入由 `artifacts/pg05/G5/snapshots/acceptance/snapshot-20261216T093536Z/snapshot.json` 固定，代码修复核验 `final-verify/verify-20261216T101041Z/` 报告无漂移；记录落盘后的工作树快照为 `post-record/snapshot-20261216T103212Z/snapshot.json`。
- 影响与出口：`launcher.py` → `launch_gui()` → `presentation.qt.quick.configuration_window.run_application()`；`--widgets` 仍进入 `presentation.qt.main_window.main()`；`launch_qml.py` 转交默认启动器入口。受影响模块为启动器与 QML 发布门禁，无 DTO、端口或业务状态变化；整层出口 G6，批次 G-3。
- 判据及反证：入口单测 `tests.test_launcher` 54 项通过；正式全量 runner 33 个阶段全部退出 0，耗时 456.547 s；QML 发布门禁同时验证无参数与 `--quick-preview` 的独立 QML 装配、`--widgets` 混合窗口回退、缺少 QML 组件的源位置诊断及 Widgets 缺件失败；QML 非零返回反证覆盖默认与显式入口，两者均输出 `GUI 启动失败: 独立 QML 窗口返回退出码 1` 并返回 6。`launcher.py --check` 与 `--validate-config` 均退出 0。
- 台账变化：无新增、继承、解决或改派项。写入前 `context G5` 与全局 `stats --compact` 核对为 49/65、偏差 221（open 11、fixed 68、closed 142、escalated 0）、未分配 7；统计入口退出 2 的原因仍为既有未分配责任、D-217/D-218 重复历史行，均非 G5 责任，不改主台账。
- 剩余事项：无 G5 待办；G6 观察期仍待执行，阶段 G 出口仍待 G6。
- 验证缺口：发布加载使用 offscreen/软件 Qt，未覆盖真实桌面/GPU 和窗口管理器行为；实际使用观察、真实仪器场景及 Widgets 退役不属于本步，按 G6 处理。
- 本步证据：入口单测 `artifacts/pg05/G5/execution/20261216T093331Z-f56b07196ada/`；正式全量 `artifacts/pg05/G5/full/20261216T093914Z-f8464c2b01f3/`；顺序独立复审 `artifacts/pg05/G5/review-rerun/20261216T095443Z-6f006ba28de6/`；启动检查 `artifacts/pg05/G5/execution/20261216T095900Z-af6002530c8b/` 与配置校验 `.../a438fee01117/`；代码快照核验 `artifacts/pg05/G5/snapshots/final-verify/verify-20261216T101041Z/`；记录落盘快照 `artifacts/pg05/G5/snapshots/post-record/snapshot-20261216T103212Z/`；修复增量复审报告 `artifacts/pg05/G5/review/20261216T094239Z-e3846673a74a/`。

### G6 · 实际使用观察与问题收口
- 状态：非阻断。独立审查判非阻断（`artifacts/pg05/G6/review/20261216T220323Z-independent/review-report.md`），观察记录按审查意见更正 2 处后交付；观察时长/人工次数未达计划门槛，按用户裁决登记 D-225，未虚构达标。
- 交付：G6 观察记录、阶段 G 完整 integration 回归与默认入口检查证据、G6 判定/主台账 D-225/D-226、计划 G6 勾选；本步未改业务源码、测试或配置，记录与计划勾选随本步本地提交（以 Git 历史定位，不预填 SHA）。
- 基线与受审版本：业务基线 `c8769c76e4d3785de24b5ab8d48471d5a18ceb5b`，执行前工作树干净；默认入口切换提交 `06c9a055f96833c683e36b8be028717de729d75f`；提示词仓库 `3a3679cc167f45162e5c0c798b1529bc8b953808` 干净。观察记录 `artifacts/pg05/G6/observation/20261216T215405Z-manual-confirmation/observation.md`；执行前后快照文件映射 1351/1351 一致、增删改 0；`verify` 因前后 `--out` 排除目录名不同返回 `exclusions_changed`，已另核文件映射一致。
- 影响与出口：影响文件为 `docs/pg05/ledger/G.md`、`docs/PG-05双前端共享内核与Widgets退役执行计划-执行记录.md`、`docs/PG-05双前端共享内核与Widgets退役执行计划.md` 的 G6 勾选与 `artifacts/pg05/G6/...` 证据；调用链：无（仅观察记录与验证，无业务代码变更）；本步受影响模块：无；整层出口：G6；通用门禁：核证 `artifacts/pg05/G6/execution/20261216T135326Z-f5645383601d/`（完整 integration/full，31 步全 0、398.297 s、29 次 unittest 共 2784 项 OK、无失败/跳过），启动检查与配置校验核证退出 0；专项反证：用户人工确认与计划门槛冲突核对、前后快照文件映射一致，盲区为无逐次人工场景日志/次数，真实仪器仅人工观察未触发。
- 判据及反证：命令判定——完整 `--layer integration` 退出 0，31 步全 0，29 次 unittest 2784 项 OK，其中独立向导 57 项、历史关闭 8 项与仓库门禁 178 项均 OK，无 `FAILED`/跳过；`launcher.py --check`/`--validate-config` 退出 0；无阻断问题修复，未触发回退演练。比对判定——观察记录如实记录用户人工确认（会话原话）与实际跨度约 3 小时 5 分，无逐次人工计数，未达 1～2 周/10 次门槛，阻断问题 0，非阻断无新增；既有 11 条 open 中 4 条有责任步骤、7 条历史缺失/多候选未分配，均非本步新增；未虚构数据。清单核对——时长/次数门槛未达，由用户知悉门槛后明确要求继续并作为判定人（项目用户）接受差异进入后续退役，登记 D-225（计划冲突，closed）；阻断 0，非阻断无新增。独立审查发现观察记录对 `7192185`（含 `run_coordinator.py` UNC 预拒绝生产变更）与 7 条未分配的描述不准确，已更正并登记 D-226（文档，fixed）；仅记录文本修订，不改受审业务输入，无需重跑业务测试。
- 台账变化：写前经 `context G6` 与 `stats --compact` 核对进度 50/65、偏差 221（open 11、fixed 68、closed 142、escalated 0）、未分配 7，统计入口退出 2 为既有未分配与 D-217/D-218 重复历史行；本步新增 D-225（closed，用户裁决）、D-226（fixed，记录更正），继承/解决/改派无；本步负责 open 0/0。
- 剩余事项：无 G6 待办；后续按计划进入阶段 H。
- 验证缺口：观察期实际约 3 小时 5 分、无 10 次人工覆盖计数与逐场景日志，结论仅依据用户人工确认；真实仪器/真实桌面未运行自动验证且未触发硬件冒烟；`verify` 工具因输出目录排除项不同未直接通过，已用两快照文件映射独立核对 1351/1351 一致；自动测试为离屏/软件 Qt，不替代真实使用观察。
- 本步证据：[G6 观察记录](../../../artifacts/pg05/G6/observation/20261216T215405Z-manual-confirmation/observation.md)；[G6 执行证据](../../../artifacts/pg05/G6/execution/20261216T135326Z-f5645383601d/record.md)；启动/配置日志 `artifacts/pg05/G6/execution/20261216T140017Z-21dd72a0e26d/`、`.../20261216T140019Z-4434b93d3ba0/`；快照 `artifacts/pg05/G6/snapshots/{pre,post,verify}/`；独立审查报告 `artifacts/pg05/G6/review/20261216T220323Z-independent/review-report.md`。
