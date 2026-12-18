# PG-05 双前端共享内核与 Widgets 退役执行计划

编制日期为 2026-12-11。当前状态为执行中，未勾选的复选框均表示后续工作。

2026-12-18 收尾形式修订（D-262）：步骤复选框统一收拢到 `## Steps` 清单，`### <编号> · <标题>` 定义下只保留六项字段（计划检查器在定义内遇到复选框即结束当前定义，原布局使 65 步全部报 `structure.definition.missing`）；同时修正两处 `%20` 相对链接与 G6「修改范围」的证据路径边界。勾选状态、步骤正文与验收条件不变，计划自检由 fail 转为 pass。

2026-12-15 起按[单步执行约定](pg05/README.md)执行。先用 `& $python tools/pg05_ledger.py context F5`（替换编号）取本步、阶段摘要与全局未结，核对全局 `stats --compact`。复选框补编号供统计，勾选状态不变。B1～F4 为历史记录。

2026-12-17 H3 执行前边界修订：用户确认 H3 与 H11 的责任边界。H3～H5 先迁移并核验独立 QML/共享会话的行为覆盖，逐项登记仍由旧 `MainWindow`、`pages.py`、旧窗口测试或采集工具保留的消费者；因 H11 才负责混合装配、页面注册表和剩余宿主收口，H3～H5 不提前删除仍被这些消费者使用的页面。`CableLossPage`、`CableLossMonitor`、`_CableStatCell`、`_PendingWiring` 的实际删除与最终零引用验收改由 H11 承担。该修订不改变共享会话、结果投影、路径 1/2、取消/迟到确认及完整 Mock 路径的保持义务。

2026-12-13 D7 执行前范围修订（落实执行记录 D-060）：D7「修改范围」补入 D0 基线 6 条违规边的源模块、其直接消费者与两个新增纯模块；仅扩大 D7 授权落点，不改步骤不变量、验收条件或依赖顺序。

2026-12-12 审查修订：补充 AST 比对的定义映射完整性与内部导入处理规则；审查预算按语义定点、人工、机械批次复核、证据签收分别计数，H 批次由“定点”改登记为“机械复核”，自检与批次表统一为语义定点 8、人工 3、机械批次复核 5、证据签收 3。既有步骤、验收条件与阶段依赖不变。

2026-12-11 按 `.opencode/prompt/重构计划编写提示词.md` 重写：每个步骤补齐「变更类别、修改范围、执行策略、技术决定、审查判据、失败模式」六项字段，新增阶段出口、审查批次表、串并行通道表、退役台账与计划自检；原计划的步骤、验收条件、执行约定与阶段依赖全部保留，未删除既有信息。

2026-12-11 此前执行前审查修订保留：补充 D0 独立路径早期门禁、D2d/D2e/D2f/D3b 混合模块拆分、A～D 纯抽取不变性验收、E1 三层边界，并修正 `measurement_session` 落点与职责口径。

本计划依据技术债调研与当前代码静态核对编制。步骤耗时为单人有效工作量估算，含定向验证，通常为半天至一天。实际视觉差异、原生对话框退出行为和完整运行行为仍需执行验证。

依据文档如下。

- [技术债调研报告 PG-05](技术债调研报告.md#pg-05-双前端共享内核与-widgets-退役)
- [QML 视觉等价与 Widgets 退役短路线图](QML视觉等价与Widgets退役短路线图.md)
- [Qt Widgets 到 QML 分阶段重构计划](<Qt Widgets 到 QML 分阶段重构计划.md>)

本文件细化 PG-05.1、PG-05.2 和现有 G/H/I 工作项。视觉签收沿用短路线图的条件，阶段完成后同步更新对应旧工作项及技术债状态。

阶段 A（A1～A6）已于 2026-12-11 完成：测量控制台检查模型、结果来源与快照时间、接线图构建与尺寸、测试配置字段与范围、电源计划状态、工作台模式文案已迁到不依赖页面宿主的共享模块。阶段 A 的步骤、交付记录与审查证据不再复制到本计划，只在 B1、D2b、D2f、D3 等步骤引用其产物；本计划的复选框从阶段 B 开始。

## Steps

- [x] **B1** 完成。预计半天。依赖 A5。
- [x] **B2** 完成。预计一天。依赖 B1。
- [x] **B3** 完成。预计一天。
- [x] **B4** 完成。预计一天。依赖 B3。
- [x] **B5** 完成。预计一天。依赖 B4 的 `quick/card_paint_types.py` 合并顺序。
- [x] **B6** 完成。预计一天。依赖 B5 的 `quick/card_paint_types.py` 合并顺序。
- [x] **B7** 完成。预计一天。依赖 B2、B6。
- [x] **B8** 完成。预计半天。依赖 B4 的 `quick/theme.py` 合并顺序。
- [x] **B9** 完成。预计半天。依赖 B8 的 `quick/theme.py` 合并顺序。
- [x] **C1** 完成。预计一天。依赖 B3、B5。
- [x] **C2** 完成。预计一天。依赖 C1。
- [x] **C3** 完成。预计一天。依赖 C2。
- [x] **D0** 完成。预计一天。
- [x] **D1** 完成。预计半天。依赖 D0。
- [x] **D2a** 完成。预计半天。依赖 D0、D1 的 `quick/workspace.py` 合并顺序。
- [x] **D2b** 完成。预计半天。依赖 D0、D1 的 `quick/workspace.py` 合并顺序。
- [x] **D2c** 完成。预计半天。依赖 D0、D1 的 `quick/workspace.py` 合并顺序。
- [x] **D2d** 完成。预计一天。依赖 D0、D1 的 `quick/workspace.py` 合并顺序。
- [x] **D2e** 完成。预计一天。依赖 D0、D1 的 `quick/workspace.py` 合并顺序。
- [x] **D2f** 完成。预计一天。依赖 D0、D1 的 `quick/workspace.py` 合并顺序。
- [x] **D3** 完成。预计一天。依赖 D0、A3。
- [x] **D3b** 完成。预计一天。依赖 D0。
- [x] **D4** 完成。预计一天。依赖 D0、D3b。
- [x] **D5** 完成。预计一天。依赖 D0、D4。
- [x] **D6** 完成。预计一天。依赖 D0。
- [x] **D7** 完成。预计一天。依赖 D1、D2a～D2f、D3、D3b、D4、D5、D6。
- [x] **E1** 完成。预计一天。依赖 D7。
- [x] **E2** 完成。预计一天。依赖 E1。
- [x] **E3** 完成。预计一天。依赖 E2。
- [x] **E4** 完成。预计一天。依赖 E3。
- [x] **E5** 完成。预计一天。依赖 E4。
- [x] **E6** 完成。预计一天。依赖 E5（启动协议）与 E2（校准快照）。
- [x] **E7** 完成。预计一天。依赖 E6。
- [x] **E8** 完成。预计一天。依赖 E5。
- [x] **E9** 完成。预计一天。依赖 E6、E8。
- [x] **E10** 完成。预计一天。依赖 E7、E9。
- [x] **E11** 完成。预计一天。依赖 E6～E10。
- [x] **F1** 完成。预计一天。
- [x] **F2** 完成。预计一天。
- [x] **F3** 完成。预计一天。
- [x] **F4** 完成。预计半天。
- [x] **F5** 完成。预计一天。
- [x] **F6** 完成。预计一天。
- [x] **F7** 完成。预计一天。
- [x] **F8** 完成。预计一天。
- [x] **G1** 完成。预计半天。
- [x] **G2** 完成。预计半天。
- [x] **G3** 完成。预计半天。
- [x] **G4** 完成。预计半天。
- [x] **G5** 完成。预计半天。
- [x] **G6** 完成。观察期不少于 1～2 周，问题整理预计半天。
- [x] **H1** 完成。预计一天。
- [x] **H2** 完成。预计一天。依赖 H1。
- [x] **H3** 完成。预计一天。依赖 H2。
- [x] **H4** 完成。预计一天。依赖 H3。
- [x] **H5** 完成。预计一天。依赖 H4。
- [x] **H6** 完成。预计一天。依赖 H5。
- [x] **H7** 完成。预计一天。依赖 H6。
- [x] **H8a** 完成。预计一天。依赖 H7。
- [x] **H8b** 完成。预计一天。依赖 H8a。
- [x] **H9a** 完成。预计一天。依赖 H8b。
- [x] **H9b** 完成。预计一天。依赖 H9a。
- [x] **H10** 完成。预计一天。依赖 H9b。
- [x] **H11** 完成。预计一天。依赖 H2～H10。
- [x] **H12** 完成。预计一天。依赖 H11。

- [ ] **B-exit** 阶段 B，拆分卡片模型、绘制和动画内核。
- [ ] **C-exit** 阶段 C，拆分发现 worker 与发现流程。
- [ ] **D-exit** 阶段 D，解除独立 QML 对混合宿主的依赖。
- [ ] **E-exit** 阶段 E，收敛双端测量页面会话。
- [ ] **F-exit** 阶段 F，完成逐页视觉与交互签收。
- [ ] **G-exit** 阶段 G，完成 Mock 路径、默认入口切换与观察。
- [ ] **H-exit** 阶段 H，逐批退役 Widgets 视图和混合装配。

## 执行约定与技术边界

### 步骤大小与交付

- 一个步骤只承担一个可独立验证的不变量，并对应一个提交范围：可运行、门禁可通过、可回退。禁止按工作量大小或文件清单切步。
- 若预计超过一天有效工作量，按「模型与接口 → 迁移一个消费者 → 删除旧实现」继续拆成带原编号后缀的子步骤，各子步骤同样满足上述定义。
- 同一调用链允许联动多个文件。拆分过程中优先直接迁移已知调用方；确有存量兼容需求时允许短期再导出，但必须在**该步骤内**登记调用方清单与移除步骤编号，并在收口步骤中清零。
- 每步开始前复核当前源码与调用方。文中的代码符号来自当前源码，新增模块与测试文件名是预定落点；若已有等价模块，直接复用并在交付记录中注明，不新建。
- 「修改范围」是默认允许修改的集合与预期热点，不是必须逐文件产生 diff 的清单。范围内文件经复核无需改动时保持不变；直接消费者为接入本步产物所需的机械导入路径调整，可记录为范围偏差后纳入本步，但不得夹带无关修复或语义变化。
- 长期计划允许出现轻微文本冲突。执行者应按「保持本步不变量、最小范围、行为不变、门禁不降低、不新增长期兼容债」的保守原则解释并继续，把冲突与选择写入执行记录的「计划澄清/范围偏差」。只有改变步骤不变量、公开契约、依赖顺序、测试范围/容差、兼容策略或不可逆行为时，才升级为需人工裁决。
- 每步的审查判据在本步提交前执行完毕，不推迟到批次或阶段末。批次审查只复核跨步骤集成、遗漏迁移、重复实现、兼容层清理与阶段出口证据。
- 计划文档只承载计划与修订。步骤判定与剩余事项追加至 `docs/pg05/ledger/<阶段>.md`，偏差和待核实集中写入[主台账](PG-05双前端共享内核与Widgets退役执行计划-执行记录.md)。计划步骤的勾选以执行记录中的「通过 / 非阻断」为依据。

### 共享模块的落点

- 公共实现继续放在 `presentation/qt/`，按职责创建小模块，文中给出的新文件名为预定落点。若已有等价模块，直接复用并在交付记录中注明。
- 共享模型、状态与绘制模块可以按需使用 QtCore、QtGui。它们的依赖闭包须脱离 QWidget、QuickHost 和页面装配。
- QObject 适配器保留在 `presentation/qt/quick/`，QWidget 宿主与适配器分文件。用 QPainter、QPixmap 绘制的既有实现继续遵循 GUI 线程及 GUI 应用生命周期约束。
- 测量启动继续使用 `MeasurementStartFacade`，控制状态继续使用 `MeasurementControlPresenter`。运行上下文查询继续由 `presentation/qt/measurement_session.py` 提供；该门面不拥有运行、端口或 worker，运行事实以 controller 状态为准。
- 页面会话以 `measurement_page_session.py` 等明确名称承载，公开接口采用窄参数、状态快照与事件。页面持有会话实例，两端在各自窗口中实例化同一实现。Quick 的 QML 属性由 `quick/` 适配器暴露，共享会话不直接承载 QML 协议。
- 配置业务校验及测量规则沿用 application/domain 服务，页面消费现有 DTO、端口与 ViewModel。共享页面会话负责用户交互编排。

### 验证范围与命令

- 所有项目命令先读取根 `.env` 的 `AUTO_TEST_PYTHON`，验证该路径存在且解释器为 Python 3.11.x：

```powershell
$python = ((Get-Content .env | Where-Object { $_ -match '^AUTO_TEST_PYTHON=' } | Select-Object -First 1) -replace '^AUTO_TEST_PYTHON=', '').Trim().Trim('"').Trim("'")
if (-not (Test-Path -LiteralPath $python)) { throw "Configured Python interpreter not found: $python" }
```

- 文档更新只核对链接、步骤依赖和事实。纯 `presentation/qt` 改动且无 DTO/端口变化，运行 `& $python tools/run_tests.py --layer ui`。
- 真实装配、跨页交接或接线改动按[模块表](pg05/README.md)复核调用链后运行 `& $python tools/run_tests.py --layer integration --integration-module tests.integration.<模块>`，每模块重复一次选项；超过 3 个模块跑整层。F/G/H 出口均须完整 integration；同版全量已覆盖则引用原日志。
- 涉及 launcher、app、application、domain、infrastructure、tools 或 DTO/端口契约，运行 `& $python tools/run_tests.py` 全量离线套件。
- QML 修改还须通过锁定环境的 `qmllint --max-warnings 0`（`& $python -m unittest tests.test_qml_release_gate -v` 内的门禁）与 QML 发布加载门禁。入口切换和最终交付运行全量离线套件及 `& $python launcher.py --check`、`& $python launcher.py --validate-config`。
- Qt 测试沿用仓库清理协议，接线模块由 runner 分进程执行。视觉采集使用同条件生产入口，证据遵循现有归档策略，记录源提交、工作树状态、环境、哈希与复现方法。
- 命令判定中点名的用例必须在所选范围内实际执行并 `OK`，完整日志可逐项核证时不再单跑。审查者独立验证不变量与反证，重复通用门禁按公共规则 §六 核证，缺证、变更或明确要求复跑时复跑。

### 纯搬移步骤的比对与门禁

- 阶段 A～D 为纯抽取，不得借拆分改变业务规则、静态画面或交互顺序。历史证据按原记录查阅。新步骤用 `& $python tools/pg05_evidence.py docs/pg05/evidence/<编号>.json` 复跑。纯搬移须覆盖源、目标模块全部顶层定义（迁移、保留、说明理由的删除），逐项比对 AST SHA-256，未映射、缺失或差异均失败。仅规范化声明名、顶层导入、模块说明、注释、位置和格式；内部导入、装饰器与函数体必须保留。审查者独立核对清单覆盖、导入差异与反证并复跑专项判据；修改函数体须改按实现替换并补行为用例或基线。
- 绘制类纯搬移另加 **固定数据与固定 DPR 渲染哈希**：执行前在证据目录记录受影响函数（如 `render_power_card`、场景关键帧）的 QImage SHA-256，执行后同测试同数据必须一致。字体与抗锯齿边缘差异允许单独列出，但布局像素不得变。
- 迁出的模型、状态与绘制函数增加直接单元测试，覆盖纯函数入口和关键几何/帧计算。现有页面 UI 测试与后续 F 阶段视觉签收不能替代这些直接测试。
- 每个 D 步骤完成后运行 D0 门禁。新增从独立路径指向 QWidget、QQuickWidget、QuickHost 或页面装配的模块级导入边必须失败；函数内惰性导入只在独立路径实际调用时判定，并在 D0 建立时登记调用条件。
- 短期再导出只用于 Widgets/测试兼容，必须登记调用方与移除步骤；D7 收口前清零，不能以再导出把混合模块继续留在独立闭包中。

### 字段、审查与证据

- 每个步骤的六个字段：变更类别（取自下方枚举）、修改范围（具体文件）、执行策略、技术决定、审查判据、失败模式。另标注证据落点、工作量与依赖。
- 变更类别枚举与审查级别：

| 类别 | 判定不变量 | 证据形态 | 审查级别 |
| --- | --- | --- | --- |
| 纯搬移 / 重命名 | 迁出体 AST 规范化结构哈希不变；导入闭包不新增禁止依赖 | 结构哈希对比 + 导入图 diff | 机械，步内 |
| 纯删除 / 退役 | 零可达引用 + 资源对称（线程、关窗、注册项） | 零引用输出 + 台账 + 关窗重开用例 | 机械，步内 + 批次机械复核 |
| 实现替换（对外契约不变） | 外部契约与可见表现不变 | 契约用例 + 基线截图 | 定点，单点 |
| 新契约（共享 API / 状态机） | 只有一份实现；事件与快照一致 | 契约用例 + 双端对照 | 定点，且在最小形态时 |
| 不可逆（默认入口 / 发布 / 数据迁移） | 可回退 | 回退清单 + 演练记录 | 人工 |
| 视觉等价 | 关键帧、几何、交互顺序等价 | 证据目录 + 哈希 | 证据签收 |

- 审查判据只允许三种形态：命令判定（确切命令与期望输出）、比对判定（比对对象、方法与容差）、清单核对（清单条目与逐行核对方式）。禁止把「表现正常」「保持一致」「测试通过」作为完整判据。
- 默认审查预算按口径分别统计：语义定点审查点 ≤ 8、人工审查点 ≤ 3；机械批次复核与证据签收另列数量，不混入语义定点预算，也不得隐藏。语义定点或人工超额时优先合并低风险步骤或改用机械判定；仍无法降低的必须列出全部审查点编号、超额原因和高风险分布。纯删除批次使用零引用命令、资源对称清单与台账逐行核对，登记为机械批次复核，不另设语义定点审查。
- 每个新契约步骤写明契约在哪一步第一次定型，并在该步完成审查；后续消费者步骤只做接入等价性审查，不在阶段末累积补审。
- 证据落点：已完成步骤的 `test_results/pg05/<步骤>/` 为历史证据路径，不迁移；**自 2026-12-15 起，所有新执行、审查与复跑证据统一写到 `artifacts/pg05/<步骤>/<用途>/<运行编号>/`**，用途用 `execution`、`review` 或 `rerun` 区分。测试日志使用 `tools/run_tests.py --evidence pg05/<步骤>/execution`，其他命令使用 `tools/run_logged.py --group pg05/<步骤>/review -- <程序> <参数...>`；报告实际生成的唯一目录。旧步骤原文里指到 `test_results/` 的输出参数按同一映射改写：采集工具省略 `--output` 即写入默认唯一目录，且会直接拒绝受保护路径。视觉采集用工具默认创建的 `artifacts/parity/<提交>/<运行编号>/`。视觉资产长期归档仍写入对应的 `docs/qml-widget-baseline/`。`test_results/` 和 `runs/` 是受保护业务数据目录，工程证据不得写入其中。长期复跑依赖的脚本、配置与基线清单须有版本化位置，并在执行记录登记；临时副本不得作为唯一长期依据。
- 判据写成「不成立即失败」：每个步骤的审查判据首句为「以下任一条不成立即判本步失败」。

## 阶段 B 卡片模型、绘制与动画内核

各步预计半天至一天。B1→B2，B3→B4，B8→B9。B5→B6→B7 中 B5 到 B6 主要是 `quick/card_paint_types.py` 的合并顺序，不是语义依赖；单人执行时保持此顺序，多人并行时约定该文件的合并顺序。阶段 A 完成后进入本阶段。

### B1 · 迁出电源卡数据与常量

- **变更类别**为纯搬移 / 重命名。
- **修改范围**为 `presentation/qt/power_card.py`、`presentation/qt/power_card_model.py`、`presentation/qt/quick/power_form.py`、`presentation/qt/quick/power_edit_session.py`、`presentation/qt/quick/theme.py`、`presentation/qt/quick/card_paint_types.py`；新增 `tests/ui/test_power_card_model.py` 直接用例。`quick/power_edit_session.py` 若经复核无需改动可保持不变。
- **执行策略**为将 `PowerChannelData`、`PowerSupplyCardData`、`CHANNEL_NAMES`、`CHANNEL_MODES`、`CHANNEL_MODE_LABELS`、`VALUE_KINDS`、`PROTECTION_KINDS`、`POWER_CARD_WIDTH`、`POWER_CARD_HEIGHT`、`POWER_CARD_RADIUS` 迁到 `power_card_model.py`，一次性迁移上述已知消费者；`POWER_CARD_SIZE` 是 `QSize` 实例，继续留在 `power_card.py`，避免破坏 `power_card_model.py` 的 Qt-free 门禁。`power_card.py` 保留 `PowerSupplyCard` 及其子控件，以及明确留给 B2 的布局与绘制代码。A5 已迁的 `VALUE_LIMITS`/`VALUE_DECIMALS` 不重复迁移。
- **技术决定**为保留数据构造与更新校验、序列化语义、既有两通道呈现约定；`power_card_model.py` 保持纯 Python、不导入 Qt，因为仓库已将其登记为 Qt-free 表现层模块。Quick 消费者直接导入 `power_card_model`；仅为 Widgets/测试兼容保留的再导出必须登记调用方与 H9b 移除步骤，不得让 Quick 继续经 `power_card.py` 再导出。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python -m unittest tests.ui.test_power_card_model -v` 输出 `OK`；`& $python tools/run_tests.py --layer ui` 输出 `OK`。
  - 比对判定：执行 `& $python test_results/pg05/B1/ast_compare.py`，退出码为 0 且迁移的定义全部 `equal`；`ast_compare.py` 头部逐项列出“旧定义名 → 新定义名”的映射（同名优先），审查者读取脚本并复跑；`tests/ui/test_power_card_model.py` 在子进程中导入模型后断言 `sys.modules` 不含 `PySide6.QtWidgets`、`presentation.qt.power_card`。
  - 清单核对：`git grep -n "from .*power_card import" -- presentation tests` 的输出逐行写入 `test_results/pg05/B1/imports.txt`；父会话在审查回传后把该清单登记到执行记录 B1；`quick/*` 的消费者必须直接指向 `power_card_model`，Widgets/测试的兼容引用必须出现在再导出清单中并标注 H9b 移除步骤。
- **失败模式**为：把更新校验改写成新实现，导致错误文案或边界变化；`quick/theme.py` 或 `quick/card_paint_types.py` 仍从 `power_card.py` 导入；把 `POWER_CARD_SIZE` 连 `QSize` 一起迁入模型，触发 Qt-free 门禁失败。
- **证据落点**为执行记录 B1 行、`test_results/pg05/B1/ast.txt`、`test_results/pg05/B1/ui.log`、`test_results/pg05/B1/imports.txt`。

### B2 · 迁出电源卡布局与绘制

- **变更类别**为纯搬移 / 重命名。
- **修改范围**为 `presentation/qt/power_card.py`、新增 `presentation/qt/power_card_paint.py`、`presentation/qt/quick/card_paint_types.py`、`presentation/qt/quick/theme.py`、`presentation/qt/power_card_morph.py`；新增 `tests/ui/test_power_card_paint.py`，保留 `tests/ui/test_power_card.py`。
- **执行策略**为将布局值对象、`power_card_layout()`、`render_power_card()` 及所需绘制函数迁到 `power_card_paint.py`，Widgets 与 Quick 同时改用公共绘制；`power_card.py` 只保留 QWidget 控件与输入适配。
- **技术决定**为绘制接口显式接收数据及交互进度，角色滚筒、保护、校准按钮的输入事件继续由视图适配；`render_power_card` 保持 GUI 线程绘制与固定 DPR 输出语义；绘制模块不导入 QWidget。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python -m unittest tests.ui.test_power_card_paint tests.ui.test_power_card -v` 输出 `OK`；`& $python tools/run_tests.py --layer ui` 输出 `OK`。
  - 比对判定：AST 等价比对全部 `equal`；执行前记录的静态卡面、滚筒与 Cal. 关键帧 QImage SHA-256 与执行后一致（字体/抗锯齿边缘差异逐项登记，布局像素差为零）。
  - 清单核对：`git grep -n "from .*power_card import" -- presentation/qt/quick` 的输出逐行核对，Quick 不再导入绘制函数或私有辅助。
- **失败模式**为：绘制顺序或字体度量随模块移动变化；`render_power_card` 仍依赖控件交互状态，导致无头渲染或 Quick 渲染失败。
- **证据落点**为执行记录 B2 行、`test_results/pg05/B2/ast.txt`、`test_results/pg05/B2/render-hashes.txt`、`test_results/pg05/B2/ui.log`。

### B3 · 迁出仪器卡片模型、图片与几何

- **变更类别**为纯搬移 / 重命名。
- **修改范围**为 `presentation/qt/device_cards.py`、`presentation/qt/card_assets.py`、新增 `presentation/qt/instrument_card_model.py`、`presentation/qt/quick/discovery_session.py`、`presentation/qt/quick/rack.py`、`presentation/qt/quick/card_paint_types.py`、`presentation/qt/quick/theme.py`；新增 `tests/ui/test_instrument_card_model.py`。
- **执行策略**为将 `InstrumentCardData`、`CardRowPlan`、行计划函数、`device_code`、图片缓存与几何函数迁到 `instrument_card_model.py`，迁移卡片与资产消费者；Widgets 的 `InstrumentImage`、`InstrumentCard`、`_ElidedLabel` 留在 `device_cards.py`。
- **技术决定**为沿用现有图片解析、去色、状态行高度及卡片行布局，QPixmap 缓存继续由 GUI 线程访问；`card_assets.py` 的绘制闭包脱离 QWidget；模型模块不持有控件状态。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python -m unittest tests.ui.test_instrument_card_model tests.ui.test_device_cards tests.ui.test_card_assets -v` 输出 `OK`；`& $python tools/run_tests.py --layer ui` 输出 `OK`。
  - 比对判定：AST 等价比对全部 `equal`；仪器卡与真实卡面资产的固定 DPR 渲染哈希与执行前一致；发现排布几何用例的矩形差为零。
  - 清单核对：子进程导入 `card_assets` 后 `sys.modules` 不含 `PySide6.QtWidgets`；`quick/*` 不再导入 `device_cards` 的模型符号。
- **失败模式**为：图片缓存的创建线程改变，触发 QPixmap 跨线程告警；状态行高度按字体度量计算后与基线差 1 个逻辑像素且未登记。
- **证据落点**为执行记录 B3 行、`test_results/pg05/B3/ast.txt`、`test_results/pg05/B3/render-hashes.txt`、`test_results/pg05/B3/ui.log`。

### B4 · 迁出发牌与收牌场景

- **变更类别**为纯搬移 / 重命名。
- **修改范围**为 `presentation/qt/card_deal_animation.py`、新增 `presentation/qt/card_deal_scene.py`、`presentation/qt/quick/card_paint_types.py`、`presentation/qt/quick/theme.py`；新增 `tests/ui/test_card_deal_scene.py`，保留 `tests/ui/test_card_deal_animation.py`、`tests/ui/test_card_deal_frames.py`。
- **执行策略**为将 `CardDealItem`、`DealScene` 和发牌、翻牌、收牌时间轴迁到 `card_deal_scene.py`，两个宿主共用场景；`card_deal_animation.py` 只保留 `CardDealAnimation` QWidget 宿主。
- **技术决定**为继续采用绝对进度计算位姿，保留真实卡面、打断、反向及关闭动效后的终态处理；场景模块不导入 QWidget，宿主只负责计时与绘制调度。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python -m unittest tests.ui.test_card_deal_scene tests.ui.test_card_deal_animation tests.ui.test_card_deal_frames -v` 输出 `OK`；`& $python tools/run_tests.py --layer ui` 输出 `OK`。
  - 比对判定：AST 等价比对全部 `equal`；起点、中间帧、终点及返回收牌的关键帧哈希与执行前一致；关闭动效立即到达终态且无中间帧。
  - 清单核对：`git grep -n "from .*card_deal_animation import" -- presentation/qt/quick` 只剩宿主或已登记的再导出，场景模块不在 QWidget 导入闭包内。
- **失败模式**为：位姿从绝对进度改为逐帧累计，打断/反向终态改变；场景模块仍导入 `QWidget` 或宿主计时器。
- **证据落点**为执行记录 B4 行、`test_results/pg05/B4/ast.txt`、`test_results/pg05/B4/keyframes/`、`test_results/pg05/B4/ui.log`。

### B5 · 迁出扫描卡面与等待时间轴

- **变更类别**为纯搬移 / 重命名。
- **修改范围**为 `presentation/qt/scan_card.py`、新增 `presentation/qt/scan_card_scene.py`、`presentation/qt/quick/card_paint_types.py`、`presentation/qt/quick/theme.py`、`presentation/qt/quick/discovery_session.py`；新增 `tests/ui/test_scan_card_scene.py`，保留 `tests/ui/test_scan_card.py`、`tests/ui/test_quick_wait_deck.py`。
- **执行策略**为将等待周期、位姿、卡面、halo 与 sprite 绘制迁到 `scan_card_scene.py`，公开实际被跨模块消费的函数；`scan_card.py` 只保留 `ScanPromptCard`、`ScanWaitStack`、`_CardBackdrop` 等宿主。
- **技术决定**为沿用 `photon_card.py`；等待一整轮策略由发现流程（C2）消费统一时间轴，内部辅助继续保持模块私有；Quick 不再导入私有名。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python -m unittest tests.ui.test_scan_card_scene tests.ui.test_scan_card tests.ui.test_quick_wait_deck -v` 输出 `OK`；`& $python tools/run_tests.py --layer ui` 输出 `OK`。
  - 比对判定：AST 等价比对全部 `equal`；等待牌堆、扫描卡面及关闭动效终态的关键帧哈希与执行前一致。
  - 清单核对：`git grep -n "_render_wait_sprites\|_POINT_SIZE\|_draw_pixmap" -- presentation/qt/quick` 输出为空，或仅剩已登记的公开入口。
- **失败模式**为：等待周期在绘制模块与发现流程各算一次，`WAIT_CYCLE_MS` 消费点分叉；`_render_wait_sprites` 等私有名仍被 Quick 导入。
- **证据落点**为执行记录 B5 行、`test_results/pg05/B5/ast.txt`、`test_results/pg05/B5/keyframes/`、`test_results/pg05/B5/ui.log`。

### B6 · 迁出排布格位与卡片变形绘制

- **变更类别**为纯搬移 / 重命名。
- **修改范围**为 `presentation/qt/rack_overview_page.py`、新增 `presentation/qt/rack_paint.py`、`presentation/qt/quick/card_paint_types.py`、`presentation/qt/quick/theme.py`；新增 `tests/ui/test_rack_paint.py`，保留 `tests/ui/test_rack_overview_page.py`、`tests/ui/test_quick_card_rows.py`。
- **执行策略**为迁出 `RackCardEntry`、tile/slot/tray 绘制、矩形插值及完整 `paint_power_morph()` 调用链到 `rack_paint.py`；`rack_overview_page.py` 只保留 `_RackBoard` 与 `RackOverviewPage` 的交互宿主。
- **技术决定**为设备码过渡及字体插值一并迁出，公共函数使用显式数据，两个消费者直接调用公共接口；不保留指向 `_RackBoard` 私有符号的导入。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python -m unittest tests.ui.test_rack_paint tests.ui.test_rack_overview_page tests.ui.test_quick_card_rows -v` 输出 `OK`；`& $python tools/run_tests.py --layer ui` 输出 `OK`。
  - 比对判定：AST 等价比对全部 `equal`；发现↔排布真实卡面及电源卡变形的关键帧哈希与执行前一致；格位几何矩形差为零。
  - 清单核对：`git grep -n "from .*rack_overview_page import" -- presentation/qt/quick` 输出为空；`_RackBoard` 不再被独立路径导入。
- **失败模式**为：`_RackBoard` 的绘制函数未完全迁出，Quick 仍导入 QWidget 宿主；设备码过渡的字体插值与旧实现不一致。
- **证据落点**为执行记录 B6 行、`test_results/pg05/B6/ast.txt`、`test_results/pg05/B6/keyframes/`、`test_results/pg05/B6/ui.log`。

### B7 · 分离电源展开绘制与覆盖层

- **变更类别**为纯搬移 / 重命名。
- **修改范围**为 `presentation/qt/power_card_morph.py`、新增 `presentation/qt/power_card_morph_scene.py`、`presentation/qt/power_configuration_page.py`、`presentation/qt/quick/card_paint_types.py`；新增 `tests/ui/test_power_card_morph_scene.py`。
- **执行策略**为将 `PowerCardMorphItem` 和 `paint_power_card_morph()` 迁到 `power_card_morph_scene.py`，保留 `PowerCardMorphOverlay` QWidget 覆盖层对公共绘制的适配；Widgets 页面继续显式引用覆盖层。
- **技术决定**为复用 B2 卡面渲染，统一格位淡出、卡面展开与画布淡出进度；场景模块不加载覆盖层，覆盖层不反向成为场景模块依赖。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python -m unittest tests.ui.test_power_card_morph_scene -v` 输出 `OK`；`& $python tools/run_tests.py --layer ui` 输出 `OK`；`& $python -m unittest tests.integration.test_quick_configuration_wizard -v` 输出 `OK`。
  - 比对判定：AST 等价比对全部 `equal`；排布→电源展开、返回及隐藏时终态的关键帧哈希与执行前一致。
  - 清单核对：场景模块的子进程导入闭包不含 `QWidget`、`power_configuration_page`；覆盖层只从场景模块导入公共绘制。
- **失败模式**为：场景模块与覆盖层互相导入形成循环；展开/返回隐藏后残留中间帧或终态不一致。
- **证据落点**为执行记录 B7 行、`test_results/pg05/B7/ast.txt`、`test_results/pg05/B7/keyframes/`、`test_results/pg05/B7/ui.log`。

### B8 · 迁出欢迎按钮绘制

- **变更类别**为纯搬移 / 重命名。
- **修改范围**为 `presentation/qt/welcome_page.py`、新增 `presentation/qt/welcome_paint.py`、`presentation/qt/quick/mode_button_item.py`、`presentation/qt/quick/theme.py`、`presentation/qt/quick/qml_types.py`；新增 `tests/ui/test_welcome_paint.py`，保留 `tests/ui/test_welcome_page.py`、`tests/ui/test_quick_mode_button.py`。
- **执行策略**为将欢迎尺寸令牌、按钮几何、`mode_button_size()`、`mode_button_text_width()`、`paint_mode_button()` 迁到 `welcome_paint.py`，双端迁移调用；`welcome_page.py` 只保留 `ModeChoiceButton`、`WelcomePage` 与 `apply_test_mode` 再导出。
- **技术决定**为保留现有字体、背景资源、填充方向和悬停时间轴；绘制模块不导入 QWidget；Quick 只依赖公共绘制与尺寸函数。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python -m unittest tests.ui.test_welcome_paint tests.ui.test_welcome_page tests.ui.test_quick_mode_button -v` 输出 `OK`；`& $python tools/run_tests.py --layer ui` 输出 `OK`。
  - 比对判定：AST 等价比对全部 `equal`；欢迎页静态几何及按钮填充、悬停关键帧哈希与执行前一致；关键矩形差为零。
  - 清单核对：`git grep -n "from .*welcome_page import" -- presentation/qt/quick` 输出为空，或仅剩已登记的测试用再导出。
- **失败模式**为：按钮尺寸公式改名后 QML 取到不同尺寸；`welcome_page.py` 仍被 Quick 导入，独立路径闭包含 QWidget。
- **证据落点**为执行记录 B8 行、`test_results/pg05/B8/ast.txt`、`test_results/pg05/B8/keyframes/`、`test_results/pg05/B8/ui.log`。

### B9 · 迁出动作按钮公共参数

- **变更类别**为纯搬移 / 重命名。
- **修改范围**为 `presentation/qt/action_button.py`、新增 `presentation/qt/action_button_style.py`、`presentation/qt/quick/action_pill_item.py`、`presentation/qt/quick/theme.py`；新增 `tests/ui/test_action_button_style.py`，保留 `tests/ui/test_action_button.py`、`tests/ui/test_quick_action_pill.py`。
- **执行策略**为将几何、动效常量与共用颜色辅助（`_POINT_SIZE`、`_mix`、`_with_alpha` 等）放入 `action_button_style.py`，迁移跨模块私有名导入，公共辅助改为公开命名；按钮事件留在各自视图。
- **技术决定**为维持两端按钮当前外观；`quick/theme.py` 不再通过 `_ACTION_*` 私有别名导入；`action_button.py` 只保留 `AnimatedActionButton`、`OutlineActionButton`。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python -m unittest tests.ui.test_action_button_style tests.ui.test_action_button tests.ui.test_quick_action_pill -v` 输出 `OK`；`& $python tools/run_tests.py --layer ui` 输出 `OK`。
  - 比对判定：AST 等价比对全部 `equal`；普通、描边、悬停、按下、禁用按钮的固定 DPR 渲染哈希与执行前一致。
  - 清单核对：`git grep -n "from .*action_button import" -- presentation/qt/quick` 输出为空。
- **失败模式**为：私有颜色辅助改名后混合结果变化；`action_button.py` 仍被 Quick 导入，B9 验收的「Quick 导入清零」不成立。
- **证据落点**为执行记录 B9 行、`test_results/pg05/B9/ast.txt`、`test_results/pg05/B9/ui.log`。

**阶段 B 出口判据**：B1～B9 全部勾选且执行记录判定为通过；卡片模型、绘制与场景模块均有直接测试；`quick` 不再从 Widgets 页面/控件模块导入私有绘制符号；`& $python tools/run_tests.py --layer ui` 与相关 integration 用例通过；关键帧/渲染哈希差异为零（字体/抗锯齿差异逐项登记）。

**阶段 B 收口审查范围**：只复核跨步骤集成——`quick/card_paint_types.py` 与 `quick/theme.py` 的合并结果、是否有重复绘制实现、再导出登记是否清零、B 阶段出口证据是否齐全；不逐行重审已通过步骤。

## 阶段 C 设备发现执行与流程

依赖 B3～B5。各步预计半天至一天。C1 完成后进入 C2，C2 定型发现流程契约后 C3 只做 Quick 接入。

### C1 · 分离发现 worker 与结果投影

- **变更类别**为纯搬移 / 重命名。
- **修改范围**为 `presentation/qt/instrument_discovery_panel.py`、新增 `presentation/qt/discovery_worker.py`、新增 `presentation/qt/discovery_model.py`、`presentation/qt/quick/discovery.py`、`presentation/qt/quick/discovery_session.py`；新增 `tests/ui/test_discovery_worker.py`、`tests/ui/test_discovery_model.py`，保留 `tests/unit/test_instrument_discovery.py`。
- **执行策略**为将 `DiscoveryWorker` 放入 `discovery_worker.py`，扫描模式、设备排序、标签、网段解析与卡片辅助放入 `discovery_model.py`，迁移双端消费者；`instrument_discovery_panel.py` 只保留 `InstrumentDiscoveryPanel` QWidget 面板。
- **技术决定**为保留 scanner factory 注入、token、取消事件、线程完成信号与释放时机；worker 模块不导入 QWidget；面板布局与动画调度仍留在面板。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python -m unittest tests.ui.test_discovery_worker tests.ui.test_discovery_model tests.unit.test_instrument_discovery -v` 输出 `OK`；`& $python tools/run_tests.py --layer integration` 输出 `OK`。
  - 比对判定：AST 等价比对全部 `equal`；扫描成功、失败、取消、旧代次结果与线程关闭用例的输出与执行前一致。
  - 清单核对：`git grep -n "from .*instrument_discovery_panel import" -- presentation/qt/quick` 输出为空；真实发现装配走 `tests/integration/test_independent_configuration_wizard.py`。
- **失败模式**为：完成信号与对象释放顺序改变，线程未退出；旧代次结果未按 token 过滤，迟到结果覆盖当前列表。
- **证据落点**为执行记录 C1 行、`test_results/pg05/C1/ast.txt`、`test_results/pg05/C1/integration.log`。

### C2 · 抽出发现流程状态并接入 Widgets

- **变更类别**为新契约（共享 API / 状态机）。
- **修改范围**为 `presentation/qt/instrument_discovery_panel.py`、新增 `presentation/qt/discovery_flow.py`、`tests/integration/device_discovery/test_discovery_phase.py`；新增 `tests/ui/test_discovery_flow.py`。
- **执行策略**为迁出 `DiscoveryPhase`、转移规则、挂起结果及等待完整周期规则，先替换 Widgets 面板对应状态维护，形成发现流程的**最小定型形态**；本步完成该契约审查，后续 C3 只接入同一契约。
- **技术决定**为流程接收扫描和动画完成事件，输出阶段及允许操作，控件布局和动画调度留在面板；`WAIT_CYCLE_MS` 由流程统一消费，面板与 Quick 不再各自判断；不另建平行阶段枚举。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python -m unittest tests.ui.test_discovery_flow tests.integration.device_discovery.test_discovery_phase -v` 输出 `OK`；`& $python tools/run_tests.py --layer integration` 输出 `OK`。
  - 比对判定：原有状态转移、取消、隐藏、空结果及动画关闭用例的观察输出与执行前一致；单步事件序列（扫描成功 → 挂起 → 一轮等待 → 允许落位）的阶段输出逐项相同。
  - 清单核对：`git grep -n "DiscoveryPhase\|WAIT_FOR_FULL_CYCLE" -- presentation/qt` 只指向 `discovery_flow.py` 与流程消费者；面板不再保留第二套转移规则。
- **失败模式**为：隐藏或动效关闭时未派发完成事件，流程停在等待态；挂起结果在面板与流程各存一份，取消后仍被落位。
- **证据落点**为执行记录 C2 行、`test_results/pg05/C2/flow-cases.txt`、`test_results/pg05/C2/integration.log`。

### C3 · Quick 接入同一发现流程

- **变更类别**为实现替换（对外契约不变）。
- **修改范围**为 `presentation/qt/quick/discovery.py`、`presentation/qt/quick/discovery_session.py`、`presentation/qt/quick/DeviceDiscovery.qml`、`presentation/qt/quick/ScanPromptCard.qml`；`tests/ui/test_quick_discovery_deal_gate.py`、`tests/ui/test_quick_discovery_layout.py`、`tests/integration/test_independent_configuration_wizard.py`。
- **执行策略**为用 C2 流程替换 Quick 重复的等待与结果落位规则，保留列表模型和 QML 通知适配；Quick 不再维护第二套阶段判断。
- **技术决定**为扫描代次和当前 worker 身份继续过滤异步结果；页面离开与动效关闭通过显式事件推进终态；QML 只绑定流程快照与允许操作。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python -m unittest tests.ui.test_quick_discovery_deal_gate tests.ui.test_quick_discovery_layout -v` 输出 `OK`；`& $python -m unittest tests.integration.test_independent_configuration_wizard -v` 输出 `OK`。
  - 比对判定：同一事件序列分别驱动 Widgets 面板与 Quick 会话，输出阶段、挂起结果、发牌/收牌终态逐项一致；返回/取消后不重播发牌。
  - 清单核对：Quick 发现模块只从 `discovery_flow.py` 读取阶段规则；`git grep -n "DiscoveryPhase" -- presentation/qt/quick` 不再出现本地转移条件。
- **失败模式**为：扫描代次与当前 worker 身份的双重过滤被删掉一层；QML 通知时序改变，列表在结果落位前空一帧。
- **证据落点**为执行记录 C3 行、`test_results/pg05/C3/dual-end.txt`、`test_results/pg05/C3/integration.log`。

**阶段 C 出口判据**：C1～C3 全部勾选且执行记录通过；发现流程只有一份阶段规则，双端同场景输出一致；worker 线程成功/失败/取消/旧代次/关闭用例通过；真实发现装配的 integration 通过。

**阶段 C 收口审查范围**：复核 worker 与流程的边界（谁拥有 token、谁消费等待周期）、双端是否仍有重复判断、QML 事件适配是否遗漏离开/隐藏路径；不重审单个转移用例。

## 阶段 D 独立 QML 与混合宿主分离

依赖 A～C。D0 在 D1 前执行；D1、D2a～D2f、D3、D3b、D4、D5、D6 完成后由 D7 收口。各步预计半天至一天。

### D0 · 建立独立路径基线门禁

- **变更类别**为新契约（共享 API / 状态机）——门禁契约。
- **修改范围**为 `tests/test_presentation_boundaries.py`、`tests/support/presentation_imports.py`、新增 `tests/support/independent_path_probe.py`、新增 `tests/ui/test_independent_path_dependencies.py`。
- **执行策略**为复用现有 AST 导入解析，先登记当前独立 QML 根仍到达的混合控件边作为显式基线；门禁同时检查模块级导入闭包和独立进程 `sys.modules`。函数内惰性导入只在独立路径实际调用时判定，并登记调用条件。每个 D 步骤完成后删除对应基线行，形成**门禁契约的最小定型形态**并在本步完成审查。
- **技术决定**为基线只减不增；禁止新增指向 `QWidget`、`QQuickWidget`、`QuickHost` 和页面注册/工厂的模块级边。动态装配与 QML 注册由独立进程实际加载验证，静态扫描不作为唯一依据；基线行必须记录符号、调用条件与将删除它的步骤编号。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python -m unittest tests.ui.test_independent_path_dependencies -v` 输出 `OK`；`& $python tools/run_tests.py --layer ui` 输出 `OK`。
  - 反证判定：在测试夹具中临时注入一条 `quick -> QtWidgets` 的新模块级边，门禁必须失败并输出该边的文件与行号；撤销注入后恢复 `OK`。
  - 清单核对：基线清单逐行包含模块、边、调用条件、移除步骤；D1、D2a～D2f、D3、D3b、D4～D6 每步完成后对应行数递减。
- **失败模式**为：基线登记过宽，新增违规边被「已知基线」掩盖；子进程只 import 模块而未实际装配，惰性导入未被触发。
- **证据落点**为执行记录 D0 行、`test_results/pg05/D0/baseline.json`、`test_results/pg05/D0/gate.log`。

### D1 · 分离阶段条适配器

- **变更类别**为纯搬移 / 重命名。
- **修改范围**为 `presentation/qt/quick/stage_rail.py`、新增 `presentation/qt/quick/stage_rail_adapter.py`、`presentation/qt/quick/workspace.py`、`tests/ui/test_quick_stage_rail.py`、`tests/ui/test_measurement_workspace.py`。
- **执行策略**为将 `StageItem`、`StageRailAdapter`、`stage_rail_theme()` 放入 `quick/stage_rail_adapter.py`，原模块只保留 `QuickStageRail` QWidget 宿主；迁移独立窗口与宿主导入。
- **技术决定**为 QObject 状态与 QML 绑定复用，QWidget 宿主单独装配；适配器模块不导入 `QuickHost`/`QWidget`；QML 属性与信号名称不变。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python -m unittest tests.ui.test_quick_stage_rail tests.ui.test_measurement_workspace -v` 输出 `OK`。
  - 比对判定：AST 等价比对全部 `equal`；阶段选择、禁用、状态摘要及动态布局用例输出与执行前一致。
  - 清单核对：`& $python -m unittest tests.ui.test_independent_path_dependencies -v` 输出 `OK` 且 D0 基线中 `stage_rail` 相关行已删除。
- **失败模式**为：适配器为类型注解仍导入 `QuickHost`；`workspace.py` 继续从宿主模块导入适配器，基线不递减。
- **证据落点**为执行记录 D1 行、`test_results/pg05/D1/ast.txt`、`test_results/pg05/D1/gate.log`。

### D2a · 分离进度适配器

- **变更类别**为纯搬移 / 重命名。
- **修改范围**为 `presentation/qt/quick/workspace_progress.py`、新增 `presentation/qt/quick/workspace_progress_adapter.py`、`presentation/qt/quick/workspace.py`、`tests/ui/test_measurement_workspace.py`。
- **执行策略**为迁出 `ProgressAdapter` 到 `quick/workspace_progress_adapter.py`，迁移独立窗口与宿主导入；`MeasurementProgressHairline` QWidget 宿主留在原模块。
- **技术决定**为保留现有 QML 属性与信号，两个入口消费同一进度状态；适配器不持有宿主控件，也不导入 `QuickHost`。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python -m unittest tests.ui.test_measurement_workspace -v` 输出 `OK`；`& $python -m unittest tests.integration.test_main_window_flow tests.integration.test_independent_configuration_wizard -v` 输出 `OK`。
  - 比对判定：AST 等价比对全部 `equal`；运行进度、停止及终态进度用例输出一致。
  - 清单核对：D0 基线中进度宿主相关行已删除；`workspace.py` 直接导入适配器。
- **失败模式**为：适配器与宿主共享可变计时器，两个入口互相覆盖进度；独立工作台仍加载进度 QWidget 宿主。
- **证据落点**为执行记录 D2a 行、`test_results/pg05/D2a/ast.txt`、`test_results/pg05/D2a/integration.log`。

### D2b · 分离模式徽标适配器

- **变更类别**为纯搬移 / 重命名。
- **修改范围**为 `presentation/qt/quick/workspace_status.py`、新增 `presentation/qt/quick/workspace_status_adapter.py`、`presentation/qt/quick/workspace.py`、`tests/ui/test_status_realtime.py`。
- **执行策略**为迁出 `BadgeAdapter` 到 `quick/workspace_status_adapter.py`，迁移两端引用；`WorkspaceStatusBadge` QWidget 宿主留在原模块。
- **技术决定**为徽标文案继续消费 A6 的公共 `mode_text()`，保留 QML 属性协议；适配器不导入宿主控件。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python -m unittest tests.ui.test_status_realtime -v` 输出 `OK`。
  - 比对判定：AST 等价比对全部 `equal`；未选模式、两种驱放和仿真徽标用例输出一致。
  - 清单核对：D0 基线中徽标宿主相关行已删除；`workspace.py` 直接导入适配器。
- **失败模式**为：徽标文案在适配器内重新实现 `mode_text()`，与 A6 公共函数分叉；适配器仍依赖 `QuickHost`。
- **证据落点**为执行记录 D2b 行、`test_results/pg05/D2b/ast.txt`、`test_results/pg05/D2b/ui.log`。

### D2c · 分离结果选择适配器

- **变更类别**为纯搬移 / 重命名。
- **修改范围**为 `presentation/qt/quick/stage_result_picker.py`、新增 `presentation/qt/quick/stage_result_picker_adapter.py`、`presentation/qt/quick/workspace.py`、`presentation/qt/main_window.py`、`tests/integration/test_stage_result_file_selection.py`。
- **执行策略**为迁出 `PickerAdapter` 到 `quick/stage_result_picker_adapter.py`，Widgets 宿主显式引用该适配器；`StageResultPicker` QWidget 宿主留在原模块。
- **技术决定**为保留选择完成、取消和文件列表协议，运行身份复核继续由结果交接逻辑执行；适配器不导入 `QuickHost`。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python -m unittest tests.integration.test_stage_result_file_selection -v` 输出 `OK`。
  - 比对判定：AST 等价比对全部 `equal`；选择完成、取消、迟到选择和换运行用例输出一致。
  - 清单核对：D0 基线中选择器宿主相关行已删除；`workspace.py` 直接导入适配器。
- **失败模式**为：适配器持有文件列表副本，Widgets/Quick 看到不同状态；迟到选择未按运行身份过滤。
- **证据落点**为执行记录 D2c 行、`test_results/pg05/D2c/ast.txt`、`test_results/pg05/D2c/integration.log`。

### D2d · 分离状态行适配器

- **变更类别**为纯搬移 / 重命名。
- **修改范围**为 `presentation/qt/quick/status_line.py`、新增 `presentation/qt/quick/status_line_adapter.py`、`presentation/qt/status_panel.py`、`presentation/qt/quick/workspace.py`、`presentation/qt/main_window.py`、`tests/ui/test_status_realtime.py`、`tests/ui/test_main_window.py`。
- **执行策略**为迁出 `StatusAdapter` 到 `quick/status_line_adapter.py`，`StatusPanel`、`StatusSlot`、`_StatusProxy` 等 QWidget 宿主留在各自原模块并显式引用适配器；迁移独立窗口与 Widgets 装配。
- **技术决定**为保留状态文本、历史 tooltip、消息上限和 QML 属性协议；适配器不依赖 `QFrame` 或 `QuickHost`。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python -m unittest tests.ui.test_status_realtime tests.ui.test_main_window -v` 输出 `OK`；`& $python tools/run_tests.py --layer ui` 输出 `OK`。
  - 比对判定：AST 等价比对全部 `equal`；状态文本、tooltip、消息列表、清空和尺寸相关用例输出一致。
  - 清单核对：D0 基线中状态行宿主相关行已删除；适配器子进程闭包不含 `QFrame`/`QuickHost`。
- **失败模式**为：适配器与宿主各存一份消息历史，清空只清一侧；tooltip 转义规则随迁移变化。
- **证据落点**为执行记录 D2d 行、`test_results/pg05/D2d/ast.txt`、`test_results/pg05/D2d/ui.log`。

### D2e · 分离测量控制适配器

- **变更类别**为纯搬移 / 重命名。
- **修改范围**为 `presentation/qt/quick/measurement_controls.py`、新增 `presentation/qt/quick/measurement_controls_adapter.py`、`presentation/qt/quick/measurement_session.py`、`presentation/qt/cable_loss_page.py`、`presentation/qt/driver_mapping_page.py`、`presentation/qt/amplifier_page.py`、`tests/ui/test_measurement_controls.py`。
- **执行策略**为迁出 `ControlAdapter`、状态文案映射到 `quick/measurement_controls_adapter.py`，`QuickMeasurementControls`、`_QuickActionProxy` 留在原模块；Quick 会话与三个 Widgets 测量页改为直接导入适配器。
- **技术决定**为保留 `MeasurementControlPresenter` 的快照规则、按钮可用性与确认文案，宿主只负责加载 QML 与转发动作；适配器不导入 `QuickHost`。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python -m unittest tests.ui.test_measurement_controls tests.ui.test_cable_loss_page tests.ui.test_driver_mapping_page tests.ui.test_amplifier_page -v` 输出 `OK`。
  - 比对判定：AST 等价比对全部 `equal`；启动/停止/加载/接线按钮状态、控件文案和动作转发用例输出一致。
  - 清单核对：D0 基线中测量控制宿主相关行已删除；`quick/measurement_session.py` 与三个 Widgets 页直接导入适配器。
- **失败模式**为：适配器缓存 presenter 快照，按钮可用性与 controller 实时状态不同步；文案映射在适配器与宿主各写一份。
- **证据落点**为执行记录 D2e 行、`test_results/pg05/D2e/ast.txt`、`test_results/pg05/D2e/ui.log`。

### D2f · 分离配置快照适配器

- **变更类别**为纯搬移 / 重命名。
- **修改范围**为 `presentation/qt/quick/snapshot.py`、新增 `presentation/qt/quick/snapshot_adapters.py`、`presentation/qt/quick/configuration_window.py`、`presentation/qt/configuration_snapshot_actions.py`、`tests/ui/test_configuration_snapshot_dialog.py`、`tests/ui/test_quick_restyle_forms.py`。
- **执行策略**为迁出 `SnapshotList`、`SnapshotName` 到 `quick/snapshot_adapters.py`，保留 `_SnapshotDialog`、`SnapshotPicker`、`request_name()` 作为 Widgets 宿主；A2 的 `format_saved_at()` 继续由适配器消费。
- **技术决定**为保留快照列表、刷新、选择、命名和取消协议，独立窗口只使用纯适配器；宿主只负责 QDialog 与 QML 装载。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python -m unittest tests.ui.test_configuration_snapshot_dialog tests.ui.test_quick_restyle_forms -v` 输出 `OK`；`& $python tools/run_tests.py --layer integration` 输出 `OK`。
  - 比对判定：AST 等价比对全部 `equal`；快照列表、刷新、选择取消、命名提交及配置往返用例输出一致。
  - 清单核对：D0 基线中快照对话框相关行已删除；独立工作台导入快照适配器时不再加载 `_SnapshotDialog`。
- **失败模式**为：`SnapshotList`/`SnapshotName` 仍从宿主模块导入，独立路径闭包到达 QDialog；时间格式在适配器内重新实现，与 A2 分叉。
- **证据落点**为执行记录 D2f 行、`test_results/pg05/D2f/ast.txt`、`test_results/pg05/D2f/integration.log`。

### D3 · 分离接线图渲染与对话框宿主

- **变更类别**为纯搬移 / 重命名。
- **修改范围**为 `presentation/qt/quick/wiring_confirmation.py`、新增 `presentation/qt/quick/wiring_render.py`、`presentation/qt/quick/wiring.py`、`tests/ui/test_wiring_confirmation.py`。
- **执行策略**为将 `render_wiring()` 放入 `quick/wiring_render.py`，复用 A3 的 `connection_diagram_model.build_diagram()` 与 `dialog_size()`；独立 `Wiring` 改为直接消费渲染模块，`WiringConfirmation` QDialog 宿主保留。
- **技术决定**为渲染输出沿用 Agg 图像与错误结果，QDialog 和遮罩浮层各自消费同一渲染结果；渲染模块不导入 `QDialog`/`QuickHost`。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python -m unittest tests.ui.test_wiring_confirmation -v` 输出 `OK`；`& $python tools/run_tests.py --layer integration` 输出 `OK`。
  - 比对判定：AST 等价比对全部 `equal`；图像就绪后确认、旧 revision 拒绝、缺图和取消用例输出一致；路径 1/2 尺寸与 A3 记录一致。
  - 清单核对：D0 基线中接线确认宿主相关行已删除；`wiring.py` 直接导入 `wiring_render`。
- **失败模式**为：渲染与宿主共用缓存，QDialog 与浮层拿到不同 revision；缺图时仍允许确认。
- **证据落点**为执行记录 D3 行、`test_results/pg05/D3/ast.txt`、`test_results/pg05/D3/integration.log`。

### D3b · 分离线损统计模型与监控控件

- **变更类别**为纯搬移 / 重命名。
- **修改范围**为 `presentation/qt/cable_loss_monitor.py`、新增 `presentation/qt/cable_loss_stats.py`、`presentation/qt/cable_loss_projection.py`、`presentation/qt/cable_loss_page.py`、`tests/ui/test_cable_loss_monitor.py`、`tests/ui/test_cable_loss_page.py`。
- **执行策略**为将 `CableLossStats` 与统计格式化等纯计算迁到 `cable_loss_stats.py`，`CableLossProjection` 改为直接导入统计模型；`CableLossMonitor` 与 `_CableStatCell` 留在原文件。
- **技术决定**为保持统计口径、空值处理和显示格式不变，监控控件只消费统计快照，不再被投影模块反向依赖；统计模块不导入 QWidget。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python -m unittest tests.ui.test_cable_loss_monitor tests.ui.test_cable_loss_page -v` 输出 `OK`。
  - 比对判定：AST 等价比对全部 `equal`；线损统计、来源清理、实时与正式结果合并且用例输出一致。
  - 清单核对：`cable_loss_projection.py` 的子进程导入闭包不含 `QWidget` 与 `cable_loss_monitor`；D0 基线中相关行已删除。
- **失败模式**为：空值与舍入规则随迁移变化；投影模块仍反向导入监控控件，闭包断言失败。
- **证据落点**为执行记录 D3b 行、`test_results/pg05/D3b/ast.txt`、`test_results/pg05/D3b/ui.log`。

### D4 · 分离 PlotFigure 与 QtAgg 控件

- **变更类别**为纯搬移 / 重命名。
- **修改范围**为 `presentation/qt/realtime_plot.py`、新增 `presentation/qt/plot_figure.py`、`presentation/qt/quick/plot.py`、`presentation/qt/quick/history_session.py`、`presentation/qt/quick/measurement_session.py`、`presentation/qt/cable_loss_page.py`、`presentation/qt/driver_mapping_page.py`、`presentation/qt/visualization_page.py`、`tests/ui/test_realtime_plot.py`、`tests/ui/test_quick_plot.py`。
- **执行策略**为将 `PlotFigure`、面板规格、目标带及公共数值绘制辅助迁到 `plot_figure.py`，原文件保留 `RealTimePlotWidget` 和 QtAgg canvas；迁移上述图表消费者。
- **技术决定**为保留现有画布创建钩子、曲线与坐标轴计算，Agg 与 QtAgg 使用同一绘图内核；绘图内核导入链不导入 QtAgg 和 QWidget。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python -m unittest tests.ui.test_realtime_plot tests.ui.test_quick_plot -v` 输出 `OK`；`& $python tools/run_tests.py --layer ui` 输出 `OK`。
  - 比对判定：AST 等价比对全部 `equal`；目标带、频率导航、历史曲线值及四图刷新用例输出与执行前一致。
  - 清单核对：`plot_figure.py` 的子进程导入闭包不含 `QtAgg`、`QWidget`、`realtime_plot`；D0 基线中相关行已删除。
- **失败模式**为：QtAgg 仍被绘图内核导入；目标带或坐标轴数值在移动后变化但未登记。
- **证据落点**为执行记录 D4 行、`test_results/pg05/D4/ast.txt`、`test_results/pg05/D4/ui.log`。

### D5 · 分离 QuickPlot 与 QuickPlotWidget

- **变更类别**为纯搬移 / 重命名。
- **修改范围**为 `presentation/qt/quick/plot.py`、新增 `presentation/qt/quick/plot_widget.py`、`presentation/qt/main_window.py`、`presentation/qt/pages.py`、`presentation/qt/visualization_page.py`、`tests/ui/test_quick_plot.py`。
- **执行策略**为保留 `QuickPlot`、`_AggPlot`、`FrameProvider` 的无宿主实现（`agg_image()` 已在 D3 迁至 `quick/agg_frame.py`，`quick/plot.py` 只保留同名导入绑定，D-081），将 `QuickPlotWidget` 迁到 `quick/plot_widget.py`；混合窗口与页面注册显式导入新宿主文件。
- **技术决定**为独立窗口保留 image provider 归属、绘制节流与退出时定时器收尾；`quick/plot.py` 不再导入 `QuickHost`；QML 图像源名称不变。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python -m unittest tests.ui.test_quick_plot -v` 输出 `OK`；`& $python tools/run_tests.py --layer integration` 输出 `OK`。
  - 比对判定：AST 等价比对全部 `equal`；图表显示、尺寸与 DPR 变化、隐藏刷新及关闭用例输出一致。
  - 清单核对：`quick/plot.py` 子进程闭包不含 `QuickHost`/`QWidget`；D0 基线中绘图宿主相关行已删除。
- **失败模式**为：`QuickPlotWidget` 移动后 image provider 归属或节流计时器丢失；混合窗口仍从旧模块导入。
- **证据落点**为执行记录 D5 行、`test_results/pg05/D5/ast.txt`、`test_results/pg05/D5/integration.log`。

### D6 · 分离控制器绑定与页面注册表

- **变更类别**为纯搬移 / 重命名。
- **修改范围**为 `presentation/qt/pages.py`、新增 `presentation/qt/controller_binding.py`、`presentation/qt/quick/measurement_session.py`、`presentation/qt/cable_loss_page.py`、`presentation/qt/driver_mapping_page.py`、`presentation/qt/amplifier_page.py`、`presentation/qt/visualization_page.py`、`tests/ui/test_main_window.py`、`tests/ui/test_measurement_session.py`。
- **执行策略**为将 `PageControllerBindingMixin` 迁到 `controller_binding.py`，迁移全部消费者；页面注册表继续负责 Widgets 工厂。
- **技术决定**为保留绑定、断连、关闭和迟到信号过滤协议，使共享绑定无需导入页面注册与工厂；`pages.py` 不保留指向共享绑定的再导出，确需兼容时登记并在 D7 清零。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python -m unittest tests.ui.test_main_window tests.ui.test_measurement_session -v` 输出 `OK`；`& $python tools/run_tests.py --layer integration` 输出 `OK`。
  - 比对判定：AST 等价比对全部 `equal`；controller 重绑、页面关闭及旧信号用例输出一致。
  - 清单核对：`controller_binding.py` 子进程闭包不含 `pages`；D0 基线中页面注册表相关行已删除。
- **失败模式**为：绑定断连或迟到信号过滤在迁移中丢失；共享绑定仍导入页面注册表，独立生产路径解耦不成立。
- **证据落点**为执行记录 D6 行、`test_results/pg05/D6/ast.txt`、`test_results/pg05/D6/integration.log`。

### D7 · 收口共享内核与生产导入闭包门禁

- **变更类别**为纯删除 / 退役（删除基线中所有已知违规边）。
- **修改范围**为 `tests/test_presentation_boundaries.py`、`tests/support/independent_path_probe.py`、`tests/ui/test_independent_path_dependencies.py`、D1～D6 中仍保留惰性导入或兼容再导出的模块文件，以及 D0 基线 6 条违规边的源模块与其直接消费者：`presentation/qt/connection_worker_binding.py`、`presentation/qt/scan_card.py`、`presentation/qt/stage_result_selection.py`、`presentation/qt/quick/theme.py`、`presentation/qt/quick/workspace.py`、`presentation/qt/quick/stage_result_binding.py`、`presentation/qt/main_window.py`；新增纯模块 `presentation/qt/scan_card_metrics.py`、`presentation/qt/stage_result_loading.py`。
- **执行策略**为在 D0 基线上删除所有已知违规边，检查迁出模块及独立 QML 根的模块级依赖闭包，覆盖相对导入、已登记的函数内惰性导入、已知动态装配；用独立进程实际装配并检查 `sys.modules`。
- **技术决定**为约束共享模块依赖和实际到达的宿主实现，显式 QWidget 宿主的依赖只限其自身装配路径。函数内惰性导入只有在独立路径实际调用时才计入闭包，其余登记调用条件。QML 注册类型文件随实际接口变化同步更新。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python -m unittest tests.ui.test_independent_path_dependencies -v` 输出 `OK`；`& $python tools/run_tests.py --layer integration` 输出 `OK`；`& $python -m unittest tests.test_qml_release_gate -v` 输出 `OK`。
  - 比对判定：D0 基线清单清零（行数为 0）；独立生产路径的模块级与运行时闭包均不再到达 `QWidget`、`QQuickWidget`、`QuickHost` 或页面注册/工厂；重新注入违规边时门禁失败。
  - 清单核对：函数内惰性导入登记表逐行核对调用条件与当前调用点；QML 注册类型文件与导出接口一致。
- **失败模式**为：基线清零但运行时动态装配仍到达宿主；QML 注册类型文件未同步，发布加载门禁失败。
- **证据落点**为执行记录 D7 行、`test_results/pg05/D7/baseline.json`、`test_results/pg05/D7/gate.log`。

**阶段 D 出口判据**：D0 基线清零；独立生产路径的模块级与运行时导入闭包不再到达 QWidget、QQuickWidget、QuickHost 或页面注册/工厂；完整 integration 与 QML 发布隔离加载门禁通过；D1～D6 的适配器/渲染/统计/绘图/绑定均无宿主依赖。

**阶段 D 收口审查范围**：跨步骤复核基线删除是否彻底、是否仍有重复适配器实现、惰性导入登记是否与实际调用一致、QML 注册类型是否随接口更新；不重审每个适配器的单步 AST 比对。

## 阶段 E 双端测量页面会话收敛

依赖 D7。各步预计半天至一天，E1→E2→E3→E4 后逐页迁移。采用现有页面测试和独立窗口集成测试作为行为基线，对共享规则补齐有针对性的回归场景。E3、E4、E9、E10 工作量较大，执行时可直接按「共享规则」与「单端接入」拆成子步骤。

### E1 · 定义页面会话状态与行为对照

- **变更类别**为新契约（共享 API / 状态机）。
- **修改范围**为新增 `presentation/qt/measurement_page_session.py`、新增 `presentation/qt/quick/measurement_session_adapter.py`、`presentation/qt/quick/measurement_session.py`、`presentation/qt/cable_loss_page.py`、`presentation/qt/driver_mapping_page.py`、`presentation/qt/amplifier_page.py`；新增 `tests/ui/test_measurement_page_session.py`、`tests/ui/test_measurement_session_adapter.py`。
- **执行策略**为明确空闲、待确认、提交中、运行、待路径 2、停止及关闭状态，列出双端事件输入和可观察输出，先提供**最小状态对象**并在本步完成契约审查；同时确定三层边界：共享会话负责状态/事件，Quick 适配器负责 QML 属性，Widgets 与 Quick 视图只保留表格、读数、图表和弹窗绑定。
- **技术决定**为复用现有 `MeasurementViewState`、`MeasurementKind`、`MeasurementStatus`、`StartMeasurementRequest` 及其生命周期转换，不另建平行的状态枚举。`presentation/qt/measurement_session.py` 继续作为运行上下文查询门面；该门面不拥有运行、端口或 worker，运行事实以 controller 状态为准。共享会话不直接暴露 QML 协议，`ArchivalPageMixin` 的纯状态部分可复用，提示条等 QWidget 装配留在视图侧。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python -m unittest tests.ui.test_measurement_page_session tests.ui.test_measurement_session_adapter -v` 输出 `OK`；`& $python tools/run_tests.py --layer ui` 输出 `OK`。
  - 比对判定：同场景对照覆盖启动拒绝、确认失效、同步首点、终态、模式切换和结果清理；同一事件序列驱动双端适配器，启动提交、停止次数、结果快照、校准来源与归档事实逐项一致。
  - 清单核对：状态对象无需页面实例即可构造；三层边界有明确接口与测试；共享会话若必须了解页面专属 UI 才能成立，记录后改为「共享核心 + 每页策略」，不得强行合并成单一全知对象。
- **失败模式**为：另建平行状态枚举，`MeasurementStatus` 与共享会话状态分叉；共享会话直接持有 QML 属性或页面控件。
- **证据落点**为执行记录 E1 行、`test_results/pg05/E1/contract-cases.txt`、`test_results/pg05/E1/ui.log`。

### E2 · 统一校准选择及启动输入快照

- **变更类别**为新契约（共享 API / 状态机）——校准选择与启动输入快照在本步第一次定型并完成审查。
- **修改范围**为新增 `presentation/qt/calibration_selection.py`、`presentation/qt/cable_loss_page.py`、`presentation/qt/driver_mapping_page.py`、`presentation/qt/amplifier_page.py`、`presentation/qt/quick/measurement_session.py`、`presentation/qt/quick/measurement_session_adapter.py`；新增 `tests/ui/test_calibration_selection.py`。
- **执行策略**为提取校准选择状态，集中生成路径、digest、必需输入提示与加载目标，双端改为读取该状态；先覆盖线损与驱动映射的启动输入，再覆盖功放。
- **技术决定**为无驱放保留既有映射选择，生成本次启动请求时省略该输入，文件兼容及内容复核仍通过现有应用服务；digest 只在一处生成，页面只读取快照。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python -m unittest tests.ui.test_calibration_selection tests.ui.test_driver_mapping_page tests.ui.test_amplifier_page -v` 输出 `OK`。
  - 比对判定：模式来回切换、选择取消、来源显示与 digest 传递用例输出与执行前一致；无驱放启动请求中映射输入被省略，有驱放包含。
  - 清单核对：`git grep -n "sha256\|digest" -- presentation/qt/cable_loss_page.py presentation/qt/driver_mapping_page.py presentation/qt/amplifier_page.py presentation/qt/quick/measurement_session.py` 的命中逐行核对，不得有第二处 digest 生成逻辑。
- **失败模式**为：digest 在两处生成且结果不一致；无驱放仍要求映射输入，启动门禁错误拒绝。
- **证据落点**为执行记录 E2 行、`test_results/pg05/E2/selection-matrix.txt`、`test_results/pg05/E2/ui.log`。

### E3 · 统一启动确认的有效性检查

- **变更类别**为新契约（共享 API / 状态机）——确认令牌与失效规则在本步第一次定型并完成审查。
- **修改范围**为 `presentation/qt/measurement_page_session.py`、`presentation/qt/quick/measurement_session.py`、`presentation/qt/cable_loss_page.py`、`presentation/qt/cable_loss_projection.py`；新增 `tests/ui/test_measurement_page_session.py` 中的确认令牌用例。
- **执行策略**为引入共享确认令牌，记录 controller、运行身份与原始请求，确认返回后统一重做 preflight 并核对身份；视图只负责弹窗与返回确认结果。
- **技术决定**为会话接收异步确认结果，视图处理弹窗。关闭、换运行、换 controller 和请求变化使旧确认失效；令牌不跨会话复用，确认后再次 preflight 失败不得启动。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python -m unittest tests.ui.test_measurement_page_session tests.ui.test_cable_loss_page -v` 输出 `OK`。
  - 比对判定：迟到确认、重复确认、换 controller、关窗和资格变化场景均无法错误启动；双端确认次数与启动提交次数一致。
  - 清单核对：`git grep -n "confirmation\|_confirm_start\|_pending" -- presentation/qt` 的命中逐行核对，确认令牌只有一份实现。
- **失败模式**为：确认令牌在请求变化后仍有效，旧确认启动新请求；确认返回后未重做 preflight。
- **证据落点**为执行记录 E3 行、`test_results/pg05/E3/token-matrix.txt`、`test_results/pg05/E3/ui.log`。

### E4 · 统一启动提交与同步事件暂存

- **变更类别**为新契约（共享 API / 状态机）——提交与事件暂存协议在本步第一次定型并完成审查。
- **修改范围**为 `presentation/qt/measurement_page_session.py`、`presentation/qt/quick/measurement_session.py`、`presentation/qt/cable_loss_page.py`；新增 `tests/ui/test_measurement_page_session.py` 中的暂存/重放用例。
- **执行策略**为将提交、事件暂存、接受后清理及事件重放收敛成公共操作，先接入双端线损；视图不再自行排队启动事件。
- **技术决定**为启动被接受后替换旧结果，启动拒绝保留已有显示，错误反馈仍送达。事件按原顺序消费，归档终态和首点均纳入暂存协议；重放只消费一次。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python -m unittest tests.ui.test_measurement_page_session tests.ui.test_cable_loss_page -v` 输出 `OK`；`& $python tools/run_tests.py --layer integration` 输出 `OK`。
  - 比对判定：同步首点、同步完成、同步错误、归档及启动拒绝场景输出与执行前一致；旧结果与归档状态一致。
  - 清单核对：`git grep -n "_defer_launch_event\|_replay_launch_events\|_launch_replacing_results" -- presentation/qt` 的命中逐行核对，暂存与重放只有一份实现。
- **失败模式**为：重放导致首点或终态重复；拒绝启动时清空旧结果或丢失错误反馈。
- **证据落点**为执行记录 E4 行、`test_results/pg05/E4/staging-cases.txt`、`test_results/pg05/E4/integration.log`。

### E5 · 统一线损路径 2 与退出确认交接

- **变更类别**为实现替换（对外契约不变）——路径 2 状态已在 E1 定型，本步只迁移线损消费者。
- **修改范围**为 `presentation/qt/cable_loss_page.py`、`presentation/qt/quick/measurement_session.py`、`presentation/qt/window_close.py`、`presentation/qt/quick/WindowCloseHandler.qml`、`tests/integration/test_cable_loss_wait_cancellation.py`、`tests/integration/test_history_window_shutdown.py`。
- **执行策略**为共享待继续状态、worker/run 身份和取消收尾，窗口将退出确认、取消退出和关闭事件交给会话。
- **技术决定**为原 worker 与原运行匹配才允许继续，拒绝或继续失败时请求停止，退出确认优先显示并可恢复暂缓接线；会话只消费所属运行的路径 2 事件。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python -m unittest tests.integration.test_cable_loss_wait_cancellation tests.integration.test_history_window_shutdown -v` 输出 `OK`。
  - 比对判定：双端路径 2 接受、拒绝、换 worker、退出取消与迟到结果用例输出一致；退出确认与接线确认的显示优先级一致。
  - 清单核对：`git grep -n "_path2_worker\|_pending_wiring\|_waiting_for_path2" -- presentation/qt` 的命中逐行核对，路径 2 状态只有一份实现。
- **失败模式**为：换 worker 后旧路径 2 确认仍可继续；退出确认被接线确认覆盖，关闭流程丢失暂缓接线。
- **证据落点**为执行记录 E5 行、`test_results/pg05/E5/path2-cases.txt`、`test_results/pg05/E5/integration.log`。

### E6 · 驱动映射页接入共享启动会话

- **变更类别**为实现替换（对外契约不变）。
- **修改范围**为 `presentation/qt/driver_mapping_page.py`、`presentation/qt/quick/measurement_session.py`、`tests/ui/test_driver_mapping_page.py`、`tests/integration/test_main_window_flow.py`。
- **执行策略**为迁移启动门禁、接线确认、提交和停止编排，删除已替代的页面状态分支；Quick `DriverMappingSession` 通过共享会话驱动。
- **技术决定**为沿用 facade 忙碌判断及校准输入快照，启动拒绝时保留旧结果，QDialog 的返回通过统一确认接口进入会话；页面不再自己排队启动事件。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python -m unittest tests.ui.test_driver_mapping_page -v` 输出 `OK`；`& $python tools/run_tests.py --layer integration` 输出 `OK`。
  - 比对判定：缺校准、忙碌、确认取消、启动拒绝与同步结果场景双端一致；驱动映射页的启动提交次数与共享会话一致。
  - 清单核对：`git grep -n "def _launch\|def _confirm_start\|_pending" -- presentation/qt/driver_mapping_page.py` 输出为空，或只剩对共享会话的调用。
- **失败模式**为：页面本地状态分支残留并与共享会话分叉；QDialog 返回绕过统一确认接口。
- **证据落点**为执行记录 E6 行、`test_results/pg05/E6/dual-end.txt`、`test_results/pg05/E6/integration.log`。

### E7 · 功放页接入共享启动会话

- **变更类别**为实现替换（对外契约不变）。
- **修改范围**为 `presentation/qt/amplifier_page.py`、`presentation/qt/quick/measurement_session.py`、`presentation/qt/recovery_progress.py`、`presentation/qt/quick/RecoveryProgressWindow.qml`、`tests/ui/test_amplifier_page.py`、`tests/integration/test_amplifier_recovery_progress.py`。
- **执行策略**为迁移模式检查、确认、提交和停止，恢复事件通过共享会话核对所属阶段及运行后交给现有恢复窗口。
- **技术决定**为继续使用 `RecoveryProgressWindow` 的销毁及弱引用协议，启动快照冻结本次有效校准输入；恢复事件只打开属于当前运行的窗口。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python -m unittest tests.ui.test_amplifier_page tests.integration.test_amplifier_recovery_progress -v` 输出 `OK`。
  - 比对判定：两种驱放模式、恢复失败后重试、关窗和迟到恢复事件用例输出一致；启动快照字段与 E2 快照一致。
  - 清单核对：`git grep -n "def _confirm_start\|def _launch\|_recovery" -- presentation/qt/amplifier_page.py` 的命中逐行核对，恢复事件入口只有共享会话与恢复窗口两处。
- **失败模式**为：迟到恢复事件来自旧运行仍打开恢复窗；启动快照未冻结，运行中校准输入变化影响本次结果。
- **证据落点**为执行记录 E7 行、`test_results/pg05/E7/recovery-cases.txt`、`test_results/pg05/E7/integration.log`。

### E8 · 统一线损结果状态与刷新时机

- **变更类别**为实现替换（对外契约不变）。
- **修改范围**为 `presentation/qt/cable_loss_page.py`、`presentation/qt/quick/measurement_session.py`、`presentation/qt/cable_loss_projection.py`、`tests/ui/test_cable_loss_page.py`。
- **执行策略**为共享投影所有权、来源、最新/浏览频点以及清空、加载和 flush 操作，视图消费快照；线损页与 Quick `CableLossSession` 不再各自编排刷新。
- **技术决定**为继续用 `CableLossProjection` 存储，终态与路径 2 前 flush，非法载入保留原显示；刷新计时与视图绘制由适配器负责。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python -m unittest tests.ui.test_cable_loss_page -v` 输出 `OK`；`& $python tools/run_tests.py --layer integration` 输出 `OK`。
  - 比对判定：实时与正式结果合并、统计、来源清理、浏览跟随和停止收尾用例输出一致；终态前 flush 的点数与执行前一致。
  - 清单核对：`git grep -n "flush_results\|clear_results\|_projection" -- presentation/qt/cable_loss_page.py presentation/qt/quick/measurement_session.py` 的命中逐行核对，投影所有权只有一处。
- **失败模式**为：flush 时机改变，终态前丢点；非法载入清空原显示。
- **证据落点**为执行记录 E8 行、`test_results/pg05/E8/projection-cases.txt`、`test_results/pg05/E8/integration.log`。

### E9 · 统一驱动映射结果投影与缓冲

- **变更类别**为实现替换（对外契约不变）。
- **修改范围**为 `presentation/qt/driver_mapping_page.py`、`presentation/qt/quick/measurement_session.py`、`presentation/qt/measurement_state.py`、`presentation/qt/realtime_buffer.py`、`tests/ui/test_driver_mapping_page.py`、`tests/ui/test_measurement_state.py`。
- **执行策略**为抽出驱动映射 DTO/存量页面结果的归一化，统一缓冲与浏览状态，双端仅保留表格、读数和图表绑定。
- **技术决定**为核对并保留 `DriverMappingPageResultState` 的实际存量调用，正式结果与实时点合并需要验证幂等性，避免重复追加功率点；归一化只做一次。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python -m unittest tests.ui.test_driver_mapping_page tests.ui.test_measurement_state -v` 输出 `OK`。
  - 比对判定：旧输入、正式 DTO、无效行、重复结果事件和用户浏览状态用例输出一致；重复结果事件不追加第二个功率点。
  - 清单核对：`git grep -n "DriverMappingPageResultState\|_live_points\|_buffer" -- presentation/qt` 的命中逐行核对，归一化只有一份实现。
- **失败模式**为：重复结果事件重复追加功率点；存量输入兼容路径被删除，旧页面结果无法载入。
- **证据落点**为执行记录 E9 行、`test_results/pg05/E9/merge-cases.txt`、`test_results/pg05/E9/ui.log`。

### E10 · 统一功放结果、目标带与终态收尾

- **变更类别**为实现替换（对外契约不变）。
- **修改范围**为 `presentation/qt/amplifier_page.py`、`presentation/qt/quick/measurement_session.py`、`presentation/qt/realtime_buffer.py`、`presentation/qt/archival_page.py`、`tests/ui/test_amplifier_page.py`、`tests/integration/test_simulated_run_lifecycle.py`。
- **执行策略**为迁移功放缓存、目标带、频点浏览及清理流程，统一停止、失败、完成前的刷新与归档交接。
- **技术决定**为复用 `RealtimeMeasurementBuffer`、`compression_target_bands()` 和 `ArchivalPageMixin`，刷新计时与视图绘制由适配器负责，结果生命周期由会话负责；目标带来自本次运行或本次载入，不混用。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python -m unittest tests.ui.test_amplifier_page tests.integration.test_simulated_run_lifecycle -v` 输出 `OK`。
  - 比对判定：部分结果、失败、正常完成、目标带、重置与恢复窗口收尾用例输出一致；停止/失败/完成前的刷新次数与执行前一致。
  - 清单核对：`git grep -n "compression_target_bands\|set_target_bands\|_target_bands" -- presentation/qt` 的命中逐行核对，目标带来源只有一处。
- **失败模式**为：目标带来源混用实时与归档；停止后刷新丢失，终态画面停在上一帧。
- **证据落点**为执行记录 E10 行、`test_results/pg05/E10/finalize-cases.txt`、`test_results/pg05/E10/integration.log`。

### E11 · 双端页面会话一致性收口

- **变更类别**为实现替换（对外契约不变）。
- **修改范围**为 `presentation/qt/cable_loss_page.py`、`presentation/qt/driver_mapping_page.py`、`presentation/qt/amplifier_page.py`、`presentation/qt/quick/measurement_session.py`、`presentation/qt/quick/measurement_session_adapter.py`、`tests/ui/test_measurement_page_session.py`、`tests/integration/test_main_window_flow.py`。
- **执行策略**为用同一事件序列分别驱动双端适配，比较启动提交、停止次数、结果快照、校准来源与归档事实，移除已无调用方的重复编排。
- **技术决定**为每个运行只由当前会话消费其事件，保留 PG-03 已建立的线程终止与关闭链；页面只保留视图绑定与页面专属弹窗。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python tools/run_tests.py --layer integration` 输出 `OK`；全部测量 UI 用例输出 `OK`。
  - 比对判定：同场景对照的启动提交、停止次数、结果快照、校准来源与归档事实逐项一致；剩余差异逐项写入视觉阶段记录。
  - 清单核对：`git grep -n "_launch\|_confirm_start\|_defer_launch_event" -- presentation/qt/cable_loss_page.py presentation/qt/driver_mapping_page.py presentation/qt/amplifier_page.py` 输出为空，或只剩对共享会话的调用。
- **失败模式**为：页面专属策略仍各写一份；对照只比较 UI 显示而未比较归档事实。
- **证据落点**为执行记录 E11 行、`test_results/pg05/E11/dual-end.txt`、`test_results/pg05/E11/integration.log`。

**阶段 E 出口判据**：E1～E11 全部勾选且执行记录通过；两端由同一页面会话规则驱动；同一事件序列的双端对照覆盖启动提交、停止次数、结果快照、校准来源与归档事实；全部测量 UI 与 integration 通过；剩余差异已写入 F 阶段记录。

**阶段 E 收口审查范围**：跨步骤复核三层边界是否保持、是否有旁路启动/停止路径、每页策略是否被误合并为全知对象、重复编排是否清零、E1/E2/E3/E4 的契约是否仍只有一份实现；不重审每个消费者的单步用例。

## 阶段 F 逐页视觉与交互签收

依赖 E11。对应原计划 G1～G5。每个步骤预计半天至一天，若一个页面差异较多，按静态、状态交互、动效证据拆成子步骤。

共同条件采用 1280×820 逻辑像素、96 DPI、Microsoft YaHei UI 和内置 Mock。几何容差及状态、动效门槛以[短路线图](QML视觉等价与Widgets退役短路线图.md)为准。已有欢迎、发现和排布签收在前述重构影响范围内补做回归，发现动效在 F4 补齐。

每页证据至少包含：成对截图（Widgets 基准与 QML）、关键矩形清单与差值、状态覆盖、动效关键帧、验证命令及结果、剩余差异。视觉证据按现有归档策略进入 `docs/qml-widget-baseline/`。

### F1 · 电源配置页签收

- **变更类别**为视觉等价。
- **修改范围**为 `presentation/qt/quick/PowerConfigurationForm.qml`、`presentation/qt/quick/PowerSupplyCard.qml`、`presentation/qt/quick/power_form.py`、`presentation/qt/quick/power_edit_session.py`、`presentation/qt/quick/card_paint_types.py`。
- **执行策略**为先采集空态、绑定、无驱放和只读四态，按差异修正标题、卡片墙、计划区和动作区，再补角色滚筒、Cal. 与展开关键帧；证据登记到 `docs/qml-widget-baseline/phase-1-power/`。
- **技术决定**为使用 B 阶段同源模型与绘制，交互提交沿用共享编辑服务；不通过放宽容差掩盖布局差，字体/抗锯齿差异单独记录。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python tools/capture_qml_widget_baseline.py --page power --output test_results/parity/<commit>/power` 成功生成成对截图；`& $python tools/run_tests.py --layer ui` 与相关 integration 输出 `OK`；`& $python -m unittest tests.test_qml_release_gate -v` 输出 `OK`。
  - 比对判定：标题、卡片墙、逐张通道卡、计划区与导航的关键矩形差 ≤ 2 个逻辑像素；滚筒、Cal. 与展开的起点/中间帧/终态成对截图与短路线图门槛一致。
  - 清单核对：四态与动效覆盖逐项勾选；证据目录含 README、`baseline.json`、`sha256.json`；有意保留差异逐条说明。
- **失败模式**为：只采集静态态，空态/无驱放/只读缺失；滚筒或 Cal. 中间帧未采集，关闭动效后残留中间帧。
- **证据落点**为 `docs/qml-widget-baseline/phase-1-power/`、执行记录 F1 行、`test_results/pg05/F1/commands.log`。

### F2 · 测试配置页签收

- **变更类别**为视觉等价。
- **修改范围**为 `presentation/qt/quick/TestConfigurationPage.qml`、`presentation/qt/quick/TestConfigurationForm.qml`、`presentation/qt/quick/test_edit_session.py`、`presentation/qt/quick/configuration_form.py`、`presentation/qt/configuration_fields.py`。
- **执行策略**为覆盖默认、无驱放、多段扫描、非法输入、冻结只读，逐项处理布局和焦点、导航、提交差异；证据登记到 `docs/qml-widget-baseline/phase-1-test-configuration/`。
- **技术决定**为两端消费相同字段和校验结果，错误状态与用户输入保留规则纳入对照；可见标签继续取自 A4 的 `TEST_FIELD_LABELS`/`SCAN_FIELD_LABELS`，不在 QML 抄写第二份。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python tools/capture_qml_widget_baseline.py --page test_configuration --output test_results/parity/<commit>/test-configuration` 成功生成成对截图；`& $python -m unittest tests.ui.test_quick_power_scan_edit tests.ui.test_config_page -v` 输出 `OK`；`& $python tools/run_tests.py --layer integration` 输出 `OK`。
  - 比对判定：顶栏、表单分区、扫描区与动作行的关键矩形差 ≤ 2 个逻辑像素；五态的焦点与导航顺序与 Widgets 一致。
  - 清单核对：五态覆盖、标签来源、错误状态与输入保留规则逐项勾选；证据目录含 README 与哈希。
- **失败模式**为：非法输入与冻结只读未覆盖；焦点/导航顺序改变；QML 可见标签与共享字段文案分叉。
- **证据落点**为 `docs/qml-widget-baseline/phase-1-test-configuration/`、执行记录 F2 行、`test_results/pg05/F2/commands.log`。

### F3 · 历史结果页签收

- **变更类别**为视觉等价。
- **修改范围**为 `presentation/qt/quick/HistoryWorkspace.qml`、`presentation/qt/quick/HistoryResults.qml`、`presentation/qt/quick/history_session.py`、`presentation/qt/quick/history_results.py`。
- **执行策略**为覆盖空态、已加载、忙碌、报告缺失，核对文件名、动作区、频点与曲线及切页后的浏览状态；证据登记到 `docs/qml-widget-baseline/phase-1-history/`。
- **技术决定**为继续共用 `HistoryViewModel` 和 `BackgroundTaskRunner`，按当前已加载结果处理报告和导出；切页不丢浏览频点。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python tools/capture_qml_widget_baseline.py --page history --output test_results/parity/<commit>/history` 成功生成成对截图；`& $python -m unittest tests.ui.test_quick_history_results tests.ui.test_quick_history_session tests.ui.test_history_view_model -v` 输出 `OK`；历史读取、取消、服务切换、报告和导出用例输出 `OK`。
  - 比对判定：左栏动作、已加载文件名、频点与曲线区的关键矩形差 ≤ 2 个逻辑像素；四态显示的业务事实与 Widgets 相同。
  - 清单核对：四态覆盖、切页浏览状态、报告缺失与导出目的地逐项勾选；证据目录含 README 与哈希。
- **失败模式**为：忙碌/报告缺失态未覆盖；切页后浏览状态丢失；导出目的地变化未登记。
- **证据落点**为 `docs/qml-widget-baseline/phase-1-history/`、执行记录 F3 行、`test_results/pg05/F3/commands.log`。

### F4 · 发现页动效证据补齐

- **变更类别**为视觉等价。
- **修改范围**为 `docs/qml-widget-baseline/phase-1-discovery/README.md`、`docs/qml-widget-baseline/phase-1-discovery/sha256.json`、必要采集 fixture 与 `tools/capture_discovery_interaction.py`。
- **执行策略**为复核已有本地关键帧的提交、状态和哈希，可追溯时登记，无法复现的部分重新采集发牌、收牌、翻牌及发现↔排布往返；更新 `phase-1-discovery/` 记录。
- **技术决定**为按现有资源归档策略保存证据位置、哈希和关键小图，记录取帧时刻、反向和动效关闭行为；已由后续提交解决的真实卡面飞行只补证据，不重复改代码。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python tools/capture_discovery_interaction.py --output test_results/parity/<commit>/discovery-interaction` 在固定条件下成功运行；`& $python -m unittest tests.integration.test_independent_configuration_wizard -v` 输出 `OK`。
  - 比对判定：发牌、收牌、翻牌及发现↔排布往返的起点/中间帧/终态与既有记录一致；`sha256.json` 中的哈希与资产逐项一致。
  - 清单核对：取帧时刻、触发动作、时长、反向行为、动效关闭行为逐项登记；无法复现的部分写明原因与替代证据。
- **失败模式**为：哈希清单与资产不一致仍勾选；取帧时刻或反向行为缺失，证据不可复现。
- **证据落点**为 `docs/qml-widget-baseline/phase-1-discovery/`、执行记录 F4 行、`test_results/pg05/F4/hashes.txt`。

### F5 · 收口测量公共接线浮层

- **变更类别**为视觉等价。
- **修改范围**为 `presentation/qt/quick/MeasurementDialogs.qml`、`presentation/qt/quick/WiringConfirmation.qml`、`presentation/qt/quick/wiring.py`、`presentation/qt/quick/wiring_render.py`、`docs/qml-widget-baseline/phase-1-measurement.md`。
- **执行策略**为对照原生对话框的可见信息、确认/取消、键盘焦点和背景操作限制，逐项修正遮罩浮层；证据补入测量页记录。
- **技术决定**为沿用独立 QML 浮层承载，窗口级模态语义通过输入阻断、焦点及退出确认优先级实现，原生外框差异在验收中明确记录；查看与确认保持两个独立操作。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python tools/run_tests.py --layer ui`（含 `test_wiring_confirmation`、`test_qml_release_gate`）与 `& $python tools/pg05_evidence.py docs/pg05/evidence/F5.json` 通过；涉及真实交接时按模块表升级。
  - 比对判定：浮层与原生对话框的可见信息、确认/取消、焦点恢复和 Esc 行为逐项一致；背景操作被阻断；图未就绪时确认不可用。
  - 清单核对：原生外框差异、退出冲突优先级、查看/确认语义逐项登记；证据补入 `phase-1-measurement.md`。
- **失败模式**为：焦点或 Esc 未恢复，背景仍可操作；图未就绪时仍可确认；查看与确认被合并成一个语义。
- **证据落点**为 `docs/qml-widget-baseline/phase-1-measurement.md`、执行记录 F5 行、`test_results/pg05/F5/integration.log`。

### F6 · 线损页面签收

- **变更类别**为视觉等价。
- **修改范围**为 `presentation/qt/quick/MeasurementResults.qml`、`presentation/qt/quick/RunConsole.qml`、`presentation/qt/quick/MeasurementDialogs.qml`、`presentation/qt/quick/measurement_session.py`、`presentation/qt/quick/CableSpan.qml`。
- **执行策略**为补采开始、首点、路径切换、停止及结果加载状态，核对读数和中间帧；证据更新 `docs/qml-widget-baseline/phase-1-cable-loss/`。
- **技术决定**为以共享会话快照作为同一采样时刻的业务事实，图表帧与文本帧记录各自渲染条件；不把文本帧与图表帧混记为同一取证时刻。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python tools/capture_qml_widget_baseline.py --page cable_loss --output test_results/parity/<commit>/cable-loss` 成功生成成对截图；`& $python tools/run_tests.py --layer ui` 含 `test_cable_loss_page` 通过；真实交接按模块表升级。
  - 比对判定：开始、首点、路径切换、停止及结果加载状态的读数与关键矩形差 ≤ 2 个逻辑像素；中间帧按同一取帧条件成对记录。
  - 清单核对：单页静态、交互和动效门槛逐项勾选；`phase-1-cable-loss/` 更新签收记录与哈希。
- **失败模式**为：文本帧与图表帧取证条件混记；路径切换或停止中间帧缺失。
- **证据落点**为 `docs/qml-widget-baseline/phase-1-cable-loss/`、执行记录 F6 行、`test_results/pg05/F6/commands.log`。

> 路径更新：本步及其后尚未执行的步骤，所有旧计划中的 `test_results/pg05/` 证据示例均按本计划通用证据落点改用 `artifacts/pg05/<步骤>/<运行编号>/`；`test_results/parity/` 示例改用 `artifacts/parity/<提交>/<运行编号>/`。已完成步骤的引用不变。

### F7 · 驱动映射页面签收

- **变更类别**为视觉等价。
- **修改范围**为 `presentation/qt/quick/MeasurementResults.qml`、`presentation/qt/quick/MeasurementWorkspace.qml`、`presentation/qt/quick/measurement_session.py`、`presentation/qt/quick/CableSpan.qml`、`docs/qml-widget-baseline/phase-1-driver-mapping/README.md`。
- **执行策略**为补齐校准选择、查看接线图、测量读数、浏览与切页中间帧；证据更新 `docs/qml-widget-baseline/phase-1-driver-mapping/`。
- **技术决定**为查看接线图只表达查看意图，启动确认使用独立确认操作，双端按钮语义进入回归；校准来源取自 E2 快照。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python tools/capture_qml_widget_baseline.py --page driver_mapping` 成功生成成对截图（工具报告唯一 `artifacts/parity/<commit>/<run-id>/`）；`& $python tools/run_tests.py --layer ui --evidence pg05/F7/execution` 含 `test_driver_mapping_page` 通过；真实交接按模块表升级。
  - 比对判定：校准选择、查看接线图、测量读数、浏览与切页的关键矩形差 ≤ 2 个逻辑像素；查看/确认按钮语义与 Widgets 一致。
  - 清单核对：`phase-1-driver-mapping/` 的语义差异和中间帧差异逐项收口；单页门槛逐项勾选。
- **失败模式**为：查看与确认语义再次合并；切页中间帧未采集；校准来源显示与 E2 快照不一致。
- **证据落点**为 `docs/qml-widget-baseline/phase-1-driver-mapping/`、执行记录 F7 行、`artifacts/pg05/F7/<用途>/<运行编号>/` 与本次 parity 输出目录。

### F8 · 功放页面签收

- **变更类别**为视觉等价。
- **修改范围**为 `presentation/qt/quick/MeasurementResults.qml`、`presentation/qt/quick/MeasurementWorkspace.qml`、`presentation/qt/quick/measurement_session.py`、`presentation/qt/quick/RecoveryProgressWindow.qml`、`docs/qml-widget-baseline/phase-1-amplifier/README.md`。
- **执行策略**为覆盖两种驱放模式、运行、停止、恢复中与归档终态，补齐读数与切页关键帧；证据更新 `docs/qml-widget-baseline/phase-1-amplifier/`。
- **技术决定**为模式和校准事实来自共享会话，目标带沿用绘图内核，恢复窗口遵循现有生命周期协议；无驱放与有驱放分别签收。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python tools/capture_qml_widget_baseline.py --page amplifier` 与另一次加 `--no-driver` 的采集均成功（工具分别报告唯一 parity 输出目录）；F 出口 `& $python tools/run_tests.py --layer integration --evidence pg05/F8/execution` 覆盖 `test_amplifier_page`、`test_amplifier_recovery_progress` 并通过。
  - 比对判定：两种驱放模式的运行、停止、恢复中与归档终态关键矩形差 ≤ 2 个逻辑像素；目标带与读数与 Widgets 一致。
  - 清单核对：`phase-1-amplifier/` 单页门槛通过；三个测量页及先前已签收页面的受影响项全部收口。
- **失败模式**为：两模式只签收一种；恢复窗口生命周期未覆盖；目标带来源与 E10 不一致。
- **证据落点**为 `docs/qml-widget-baseline/phase-1-amplifier/`、执行记录 F8 行、`artifacts/pg05/F8/<用途>/<运行编号>/` 与两次 parity 输出目录。

**阶段 F 出口判据**：完整 `& $python tools/run_tests.py --layer integration` 通过；F1～F8 全部勾选且执行记录通过；每个生产可达页面均有固定条件下的成对截图、关键矩形差 ≤ 2 个逻辑像素、状态与动效覆盖、验证命令与剩余差异；锁定的 `qmllint --max-warnings 0` 与 QML 发布隔离加载门禁通过。

**阶段 F 收口审查范围**：复核页面清单是否覆盖全部生产可达页面、是否有页面以「主体几何达标」代替单页门槛、证据哈希与资产是否一致、剩余差异是否都有处置结论；不重审每张截图。

## 阶段 G 完整路径、默认入口与观察

依赖 F1～F8。对应原计划 H1～H3、I1。

### G1 · 完整 Mock 路径验证，无驱放

- **变更类别**为实现替换（对外契约不变）。
- **修改范围**为 `tests/integration/test_independent_configuration_wizard.py`、`tests/integration/test_simulated_run_lifecycle.py`、`tests/integration/test_run_history_service.py`、执行记录中的运行记录。
- **执行策略**为从干净入口完成配置开始/载入、绑定、排布、电源、测试配置、线损、功放、历史、正常关闭，核对归档和退出码。
- **技术决定**为使用本地隔离 fixture 和 bundled Mock，沿用旧配置和运行目录兼容用例；不连接真实仪器。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python tools/run_tests.py --layer integration --evidence pg05/G1/execution --integration-module tests.integration.test_independent_configuration_wizard --integration-module tests.integration.test_simulated_run_lifecycle --integration-module tests.integration.test_run_history_service` 通过；完整路径场景退出码为 0，其独立日志保存到 `artifacts/pg05/G1/execution/<run-id>/`。
  - 比对判定：结果、报告、历史和清理记录与执行前基线一致；归档产物清单逐项相同。
  - 清单核对：路径步骤（配置 → 绑定 → 排布 → 电源 → 测试配置 → 线损 → 功放 → 历史 → 正常关闭）逐项勾选，无跳过页。
- **失败模式**为：路径中某页被跳过仍记为通过；归档产物与退出码不一致。
- **证据落点**为执行记录 G1 行、`artifacts/pg05/G1/<用途>/<运行编号>/`（含 runner 原始日志）及该次 Mock 路径产物清单。

### G2 · 完整 Mock 路径验证，有驱放

- **变更类别**为实现替换（对外契约不变）。
- **修改范围**为 `tests/integration/test_independent_configuration_wizard.py`、`tests/integration/test_simulated_run_lifecycle.py`、`tests/integration/test_config_save_roundtrip.py`、执行记录中的运行记录。
- **执行策略**为走完配置到线损、驱动映射、功放及历史，核对校准来源、配置往返与正常关闭。
- **技术决定**为保留来源 digest 和运行归档身份，显式验证阶段资格与校准数据消费；配置往返使用同一 fixture。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python tools/run_tests.py --layer integration --evidence pg05/G2/execution --integration-module tests.integration.test_independent_configuration_wizard --integration-module tests.integration.test_simulated_run_lifecycle --integration-module tests.integration.test_config_save_roundtrip` 通过；有驱放完整路径退出码为 0。
  - 比对判定：校准来源、digest、配置往返产物与执行前基线一致；归档身份可追溯。
  - 清单核对：有驱放路径步骤与校准数据消费点逐项勾选。
- **失败模式**为：校准来源 digest 未核对；阶段资格未验证，跳过驱动映射仍进入功放。
- **证据落点**为执行记录 G2 行、`artifacts/pg05/G2/<用途>/<运行编号>/`（含 runner 原始日志）及该次 Mock 路径产物清单。

### G3 · 复测原生另存取消与关闭

- **变更类别**为实现替换（对外契约不变）。
- **修改范围**为 `presentation/qt/quick/HistoryWorkspace.qml`、`presentation/qt/quick/history_session.py`、`presentation/qt/quick/application_window.py`、`tests/integration/test_history_window_shutdown.py`。
- **执行策略**为在当前工作站复现另存取消后关闭、另存完成后关闭和重复打开取消，采集退出码及必要日志，出现崩溃时先定位最小调用链再修复。
- **技术决定**为保留窗口弱引用、引擎公开销毁和业务安全停机顺序，修复以可复现用例约束；修复超过一天时单列 G3 子步骤。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python tools/run_tests.py --layer integration --integration-module tests.integration.test_history_window_shutdown` 通过；三次复测退出码均为 0，无 `0xC0000005`。
  - 比对判定：另存取消、完成后关闭、重复打开取消三条链的最小调用顺序与修复前可复现记录一致；修复后日志无原生访问冲突。
  - 清单核对：复测环境、系统版本、Qt 版本、退出码与日志路径逐项登记；未复现时写明环境差异，不以「不稳定」结案。
- **失败模式**为：崩溃不可复现就直接结案；修复改变停机顺序但未加可复现用例。
- **证据落点**为执行记录 G3 行、`artifacts/pg05/G3/<用途>/<运行编号>/`（命令标准输出、标准错误与退出码）。

### G4 · 切换前验证与回退记录

- **变更类别**为不可逆（默认入口切换前的回退演练）。
- **修改范围**为执行记录中的切换前验收记录、`tests/test_launcher.py`、`tests/test_qml_release_gate.py`、`launcher.py` 的回退帮助文本。
- **执行策略**为核对逐页签收，运行全量离线、锁定 QML 门禁、发布隔离加载、启动检查和配置校验，记录恢复 Widgets 默认入口的提交与操作。
- **技术决定**为使用本次版本实际结果作为切换依据，发布探针同时验证独立与混合窗口的可用性；回退步骤必须由当前版本可执行。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python tools/run_tests.py --evidence pg05/G4/execution` 输出 `OK`；`& $python tools/run_logged.py --group pg05/G4/review -- $python -m unittest tests.test_qml_release_gate -v` 输出 `OK`；经 `tools/run_logged.py` 记录的 `launcher.py --check` 与 `launcher.py --validate-config` 退出码为 0。
  - 比对判定：发布隔离加载的实际产物清单与 `release_manifest.py` 声明一致；独立与混合窗口均可加载。
  - 清单核对：逐页签收、切换门槛、回退提交与操作步骤逐项勾选；问题清单无阻断项。
- **失败模式**为：回退步骤不可执行（提交或命令已失效）；发布探针只验证独立窗口，混合窗口不可用仍切换。
- **证据落点**为执行记录 G4 行、`artifacts/pg05/G4/<用途>/<运行编号>/`（runner 日志及人工回退演练记录）。

### G5 · 独立提交默认入口切换

- **变更类别**为不可逆（默认入口）。
- **修改范围**为 `launcher.py`、`launch_qml.py`、`tests/test_launcher.py`、`tests/test_qml_release_gate.py`、`launcher.py` 的帮助文字与三份 PG-05 相关文档的入口说明。
- **执行策略**为默认启动独立 QML，`--widgets` 保留回退，`--quick-preview` 继续显式选择同一 QML 入口并更新帮助语义；入口切换单独提交。
- **技术决定**为保留互斥参数规则，默认分支直接加载 QML 装配，QML 启动失败明确返回错误；默认与两个显式入口均有实际加载验证；本提交不混入 Widgets 删除。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python tools/run_logged.py --group pg05/G5/execution -- $python -m unittest tests.test_launcher -v` 输出 `OK`；`& $python tools/run_tests.py --evidence pg05/G5/full` 输出 `OK`；经 `tools/run_logged.py` 记录的 `launcher.py --check` 与 `launcher.py --validate-config` 退出码为 0。
  - 比对判定：默认入口实际加载独立 QML；`--quick-preview` 与默认入口进入同一装配；`--widgets` 仍可加载混合窗口；三者的启动诊断一致。
  - 清单核对：提交范围只含入口切换及配套验证；帮助文字、启动测试、发布门禁与文档入口说明逐项一致。
- **失败模式**为：默认入口切换混入 Widgets 删除；`--widgets` 行为未明确或帮助未更新；QML 启动失败被静默吞掉。
- **证据落点**为执行记录 G5 行、`artifacts/pg05/G5/<用途>/<运行编号>/`（入口检查、runner 原始输出与切换记录）。

### G6 · 实际使用观察与问题收口

- **变更类别**为不可逆（观察结论决定是否进入退役）。
- **修改范围**为 `docs/pg05/ledger/G.md` 中的观察记录与实际复现的问题修复。
- **执行策略**为记录默认入口的配置、测量、历史、原生对话框和关闭使用情况，阻断问题修复后复验，必要时按 G4 记录恢复默认入口。观察期至少覆盖 10 次完整 Mock 路径或等价的真实使用覆盖；真实仪器使用仅作人工观察，遵守硬件冒烟门禁，不纳入自动化测试。
- **技术决定**为观察结束依据实际使用覆盖和问题关闭情况，记录版本、覆盖场景、运行次数、剩余问题与进入退役的结论；阻断级问题为零，非阻断问题有明确处置计划。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：观察期内每次阻断问题修复后，对应 integration/UI 用例输出 `OK`；恢复默认入口的演练按 G4 记录执行成功。
  - 比对判定：观察记录的场景、次数与问题列表逐条对应；修复前后的复现步骤与结果一致。
  - 清单核对：观察时长/运行次数达到最低门槛；阻断问题为零；非阻断问题有处置计划；进入退役的结论由用户确认并记录判定人。
- **失败模式**为：观察次数不足或只覆盖一种路径；存在阻断问题仍进入退役；非阻断问题没有处置计划。
- **证据落点**为执行记录 G6 行、`artifacts/pg05/G6/<用途>/<运行编号>/`（观察记录、问题复验日志与结论）。

**阶段 G 出口判据**：完整 `& $python tools/run_tests.py --layer integration` 通过；两种驱放模式的完整 Mock 路径通过；原生另存取消/关闭复测通过；切换前全部门禁通过且回退步骤可执行；默认入口为独立 QML，`--widgets` 回退明确；观察期达到最低覆盖且无未解决阻断项，进入退役的结论有用户确认记录。

**阶段 G 收口审查范围**：复核完整路径是否真的覆盖全部页面、入口切换提交是否只含切换、回退方法是否可执行、观察结论是否有证据支撑；不重审每页截图。

## 阶段 H Widgets 分批退役

依赖 G6。对应原计划 I2～I5，并显式覆盖历史结果页。

H3～H5 的页面族步骤分为“行为覆盖迁移与消费者收口”和“H11 最终删除”两段：前者必须证明独立 QML/共享会话已经覆盖同一用户行为，并逐项列出旧窗口消费者；后者在 `MainWindow`、`pages.py` 及其余混合宿主一并退役时删除页面文件、页面专属控件和旧窗口测试入口。页面族步骤不得为满足零引用而提前删除仍被后续页面族共用的旧窗口装配。

每批预计半天至一天。每批执行生产装配、动态工厂、测试和资源引用搜索，先将行为覆盖迁到共享内核或 QML 入口，再登记旧装配仍需保留的消费者。H3～H5 的页面及其专属 Widgets 控件由 H11 在混合装配退役时统一删除；H11 按 H3～H10 清单执行最终零引用检查。使用内部测试工厂迁移既有覆盖时，在该批交付记录登记其用途，H11 完成删除。

每批结束验证对应 QML 页面与完整 Mock 路径。纯视图删除使用 UI 范围，真实装配及完整路径使用 integration，入口、发布或跨层改动使用全量离线范围。测量三页、配置向导页可按页面族合并完整路径验证：族内每批仍跑对应 UI/integration，族末跑一次完整路径；最后一批与发布前不得省略全量验证。

每批的零引用命令固定为：

```powershell
git grep -n "<符号或模块名>" -- presentation tests tools launcher.py release_manifest.py
```

期望输出为空（`git grep` 退出码 1）；有输出时逐行登记调用方并先迁移，不得直接删除。

### H1 · 结束 Widgets 回退并拆开退役测试入口

- **变更类别**为纯删除 / 退役。
- **修改范围**为 `launcher.py`、`tests/test_launcher.py`、`tests/test_qml_release_gate.py`、`tools/capture_qml_widget_baseline.py`、`tools/capture_discovery_interaction.py`、`tools/capture_welcome_interaction.py`、`tools/qml_widget_parity.py`、`tools/launch_stage_four_display_acceptance.py`。
- **执行策略**为在观察通过后单独结束 `--widgets` 回退，参数保留明确的退役提示与非零退出码。旧窗口仅为后续逐批迁移测试和基线复核提供内部工厂；采集工具改为按归档版本复现或直接使用 QML 生产入口。
- **技术决定**为先解除生产回退对所有旧页面的整体依赖，随后才允许删页。证据保留基准版本，旧版窗口可按归档提交复现；发布门禁转向 QML 生产入口。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python -m unittest tests.test_launcher -v` 输出 `OK`；`& $python -m unittest tests.test_qml_release_gate -v` 输出 `OK`；默认与 `--quick-preview` 入口实际加载成功。
  - 比对判定：`--widgets` 现在返回明确的非零退出码，输出含退役说明；旧窗口只经内部工厂可达。
  - 清单核对：`git grep -n "MainWindow" -- tools tests launcher.py` 的命中逐行登记，测试/采集工具不再依赖生产回退入口；台账 H1 行更新。
- **失败模式**为：测试或采集工具仍依赖 `--widgets`；发布门禁仍允许混合入口作为生产路径。
- **证据落点**为执行记录 H1 行、`artifacts/pg05/H1/<用途>/<运行编号>/`（零引用输出、门禁日志与状态记录）。

### H2 · 退役失去调用方的阶段条、进度、状态与对话框宿主

- **变更类别**为纯删除 / 退役。
- **修改范围**为 `presentation/qt/quick/stage_rail.py`（`QuickStageRail`）、`presentation/qt/quick/workspace_progress.py`（`MeasurementProgressHairline`）、`presentation/qt/quick/workspace_status.py`（`WorkspaceStatusBadge`）、`presentation/qt/quick/stage_result_picker.py`（`StageResultPicker`）、`presentation/qt/quick/status_line.py`（`StatusPanel`/`_StatusProxy`）、`presentation/qt/quick/measurement_controls.py`（`QuickMeasurementControls`/`_QuickActionProxy`）、`presentation/qt/quick/snapshot.py`（`_SnapshotDialog`/`SnapshotPicker`/`request_name`）、`tests/ui/test_quick_stage_rail.py`、`tests/ui/test_status_realtime.py`、`tests/ui/test_measurement_workspace.py`、`tests/ui/test_configuration_snapshot_dialog.py`。
- **执行策略**为逐个核对引用：当前基线中这些宿主仍被 `measurement_workspace.py`、`status_panel.py`、`main_window.py`、三个 Widgets 测量页和 `configuration_snapshot_actions.py` 引用。本步只删除核对后确认零调用方的宿主；仍有调用方的组件登记「最后调用方 + 删除步骤」（预计 `QuickMeasurementControls`/`_QuickActionProxy` 为 H5，其余为 H11），不强行删除。若核对后没有零调用方宿主，本步只产出登记表并登记该结论。
- **技术决定**为保留 D 阶段适配器与 QML 组件，组件是否删除以实际调用链为依据；QWidget 宿主删除后，独立窗口与测试只使用适配器。本步的交付重点是无调用方清单与最后调用方登记，不以删除数量衡量完成。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python tools/run_tests.py --layer ui` 通过，涉及宿主装配按模块表升级。
  - 零引用判定：对清单中每个符号运行零引用命令；零输出则本步删除，仍有输出则登记最后调用方与删除步骤。通过条件为「清单中每个符号要么已删除，要么已登记」，不得存在无台账的残留宿主。
  - 资源对称判定：H2 实际删除的宿主关闭/重开用例通过，线程与定时器无残留；未删除的宿主仍由原装配覆盖。
- **失败模式**为：为凑删除数量删掉仍被后续测试装配使用的宿主，测试被迫跳过；残留宿主没有最后调用方与删除步骤，H11/H12 无法收口。
- **证据落点**为执行记录 H2 行、`artifacts/pg05/H2/<用途>/<运行编号>/`（零引用输出）及退役台账中的 H2 登记表。

### H3 · 线损 Widgets 退役前行为覆盖与消费者收口

- **变更类别**为纯删除 / 退役。
- **修改范围**为 `presentation/qt/cable_loss_page.py`、`presentation/qt/cable_loss_monitor.py`、`presentation/qt/pages.py`（线损页面工厂）、`tests/ui/test_cable_loss_page.py`、`tests/ui/test_cable_loss_monitor.py`、`tests/integration/test_main_window_flow.py`、`tests/integration/test_independent_configuration_wizard.py`、`tests/integration/test_cable_loss_wait_cancellation.py`。
- **执行策略**为把线损页面的路径 1/2、取消、迟到确认、结果保留和完整 Mock 行为交给独立 QML/共享会话用例核验；随后对 `CableLossPage`、`CableLossMonitor`、`_CableStatCell`、`_PendingWiring` 及其生产、测试、工具引用逐项建账。仍由旧 `MainWindow`/`pages.py` 装配或为 H4/H5 提供内部回归的引用在本步保留并登记，H11 统一解除后再删除页面和页面专属控件。
- **技术决定**为 `CableLossSession`、`CableLossResults`、`CableLossStats` 与共享接线图模型保持唯一共享实现；本步不把旧 Widgets 页面从仍在使用的 `MainWindow` 注册表中强行拔除，也不删除旧测试来制造零引用。Quick 的 `cable_loss_page` 会话属性、通用 `stage_result_loading` 路由及 `CableLossPageResultState` 均属共享路径，不作为旧 Widgets 页面的残留引用。路径 1/2、取消、迟到确认、结果保留和完整 Mock 的 QML 覆盖是本步的行为证据，旧页面删除与全仓零引用是 H11 的收口判据。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python tools/run_tests.py --layer integration --integration-module tests.integration.test_main_window_flow --integration-module tests.integration.test_cable_loss_wait_cancellation --integration-module tests.integration.test_independent_configuration_wizard` 通过；保留的旧窗口消费者与独立 QML 消费者均实际执行。
  - 引用清单判定：`git grep -n -E 'CableLossPage|CableLossMonitor|_CableStatCell|_PendingWiring|cable_loss_page|cable_loss_monitor' -- presentation tests tools launcher.py release_manifest.py` 的每一行输出均归类为“共享实现”“H3 保留回归”或“H11 最终删除”；不得有未登记的动态工厂、注册、测试或工具引用。H3 不要求在 H11 前伪造零输出。
  - 清单核对：独立 QML/共享会话的路径 1/2、取消、迟到确认、结果保留和完整 Mock 用例逐项通过；`CableLossStats`/`CableLossResults` 的共享所有权保留；台账 H3 行更新。
- **失败模式**为：为满足零引用提前破坏 `MainWindow` 或 H4/H5 的旧窗口回归；只删除 Widgets 断言而未补 QML 行为覆盖；旧页面或监控控件出现未登记消费者。
- **证据落点**为执行记录 H3 行、`artifacts/pg05/H3/<用途>/<运行编号>/`（正式门禁、消费者清单与快照）及退役台账 H3 行；最终零引用证据由 H11 追加。

### H4 · 退役驱动映射 Widgets 页面

- **变更类别**为纯删除 / 退役。
- **修改范围**为 `presentation/qt/driver_mapping_page.py`、`presentation/qt/pages.py`（驱动映射页面工厂）、`tests/ui/test_driver_mapping_page.py`、`tests/integration/test_main_window_flow.py`。
- **执行策略**为迁移校准加载、启动及浏览断言到独立 QML/共享会话，逐项登记旧 `MainWindow` 注册表和内部回归消费者；H11 解除混合装配后删除 Widgets 页面与该页独占资源。
- **技术决定**为存量输入兼容继续由共享投影覆盖，H4 保留仍服务 H5 的旧窗口回归入口；共享校准选择与结果归一化保持，最终零引用由 H11 验收。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python tools/run_tests.py --layer integration --integration-module tests.integration.test_main_window_flow` 含 `test_driver_mapping_page` 通过。
  - 零引用判定：`driver_mapping_page`、`DriverMappingPage` 的固定命中逐行归类，无未登记消费者；H11 完成旧装配后再核对零输出。
  - 清单核对：驱动映射及有驱放完整 Mock 路径通过；台账 H4 行更新。
- **失败模式**为：页面独占资源未清理；存量输入兼容用例随页面一起删除。
- **证据落点**为执行记录 H4 行、`artifacts/pg05/H4/<用途>/<运行编号>/`（零引用输出）及退役台账 H4 行。

### H5 · 退役功放 Widgets 页面

- **变更类别**为纯删除 / 退役。
- **修改范围**为 `presentation/qt/amplifier_page.py`、`presentation/qt/pages.py`（功放页面工厂）、`presentation/qt/quick/measurement_controls.py`（`QuickMeasurementControls`/`_QuickActionProxy`，最后调用方清零后删除）、`tests/ui/test_amplifier_page.py`。
- **执行策略**为迁移模式、恢复进度及终态测试到独立 QML/共享会话，登记旧 `MainWindow` 装配与内部回归消费者；H11 解除混合装配后删除页面和其最后使用的专属读数控件。
- **技术决定**为保留共享会话和 `RecoveryProgressWindow`，关窗等待及失败重试覆盖延续到独立窗口；恢复窗口生命周期用例不得随页面删除，最终零引用由 H11 验收。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python tools/run_tests.py --layer integration --integration-module tests.integration.test_amplifier_recovery_progress --integration-module tests.integration.test_main_window_flow` 含 `test_amplifier_page` 通过。
  - 零引用判定：`amplifier_page`、`AmplifierPage`、`QuickMeasurementControls` 的固定命中逐行归类，无未登记消费者；H11 完成旧装配后再核对零输出。
  - 清单核对：两模式、停止、恢复及完整 Mock 路径通过；台账 H5 行更新。
- **失败模式**为：恢复窗口用例随页面删除，关窗等待失去覆盖；专属读数控件仍有调用方。
- **证据落点**为执行记录 H5 行、`artifacts/pg05/H5/<用途>/<运行编号>/`（零引用输出）及退役台账 H5 行。

### H6 · 退役历史结果 Widgets 页面

- **变更类别**为纯删除 / 退役。
- **修改范围**为 `presentation/qt/visualization_page.py`、`presentation/qt/history_result_dialog.py`、`presentation/qt/main_window.py`、`presentation/qt/pages.py`、`presentation/qt/quick/history_actions.py`、`presentation/qt/quick/history_session.py`、`presentation/qt/quick/HistoryResults.qml`、`presentation/qt/quick/HistoryWorkspace.qml`、`tests/ui/test_visualization_page.py`、`tests/ui/test_history_result_dialog.py`、`tests/integration/test_visualization_export.py`、`tests/integration/test_history_window_shutdown.py`、`tests/integration/test_main_window_flow.py`、`tests/test_architecture_dependencies.py`、`tests/test_presentation_boundaries.py`、`tests/test_result_export_requests.py`、`tests/test_static_quality_gate.py`、`tests/ui/test_history_view_model.py`、`tests/ui/test_main_window.py`、`tests/ui/test_measurement_left_panel_width.py`、`tests/ui/test_measurement_stage.py`、`tools/benchmark_qml_plots.py`、`tools/capture_history_parity.py`、`tools/capture_qml_widget_baseline.py`、`tools/demo_video_capture.py`（原列 6 文件；零引用清理补齐 19 个直接消费者、门禁与工具，见 D-234）。
- **执行策略**为迁移报告、导出目的地、载入失败保留结果、后台关闭等断言，解除旧页面和弹窗装配后删除。
- **技术决定**为保留 `HistoryViewModel`、后台任务和导出服务，原生文件对话框验证继续覆盖独立 QML；历史文件兼容用例保持。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python tools/run_tests.py --layer integration --integration-module tests.integration.test_visualization_export --integration-module tests.integration.test_history_window_shutdown` 含 `test_visualization_page`、`test_history_view_model` 通过。
  - 零引用判定：`visualization_page`、`VisualizationPage`、`history_result_dialog` 在 `presentation`、`tests`、`tools`、`launcher.py`、`release_manifest.py` 的零引用命令输出为空。
  - 清单核对：历史隔离、报告、导出与关闭用例及完整 Mock 路径通过；台账 H6 行更新。
- **失败模式**为：原生文件对话框验证随旧页面删除；载入失败保留结果的行为失去覆盖。
- **证据落点**为执行记录 H6 行、`artifacts/pg05/H6/<用途>/<运行编号>/`（零引用输出）及退役台账 H6 行。

### H7 · 退役欢迎 Widgets 页面

- **变更类别**为纯删除 / 退役。
- **修改范围**为 `presentation/qt/welcome_page.py`（删除）、`presentation/qt/main_window.py`（欢迎装配）、`presentation/qt/theme.py`、`presentation/qt/welcome_paint.py`、`presentation/qt/action_button.py`、`presentation/qt/quick/Welcome.qml`、`presentation/qt/quick/mode_button_item.py`、`tests/ui/test_welcome_page.py`、`tests/ui/test_welcome_paint.py`、`tests/ui/test_quick_mode_button.py`、`tests/integration/test_main_window_flow.py`、`tests/integration/test_stage_four_display_acceptance.py`、`tests/test_presentation_boundaries.py`、`tools/qml_widget_parity.py`、`tools/capture_welcome_interaction.py`、`tools/demo_video_capture.py`、`tools/capture_qml_widget_baseline.py`、`docs/静态资源版本管理.md`（原列 `presentation/qt/pages.py` 无欢迎页引用无需改动；零引用清理补齐直接消费者、门禁、工具与文档残留，见 D-236/D-237/D-238）。
- **执行策略**为将模式选择、键盘和配置载入覆盖迁到 QML，删除 `WelcomePage`、`ModeChoiceButton` 和旧窗口欢迎装配；`welcome_paint.py`、图片与共享模式编辑接口保留。
- **技术决定**为核对 `apply_test_mode` 的最后消费者后随 H7 删除 `welcome_page.py` 同步移除 `welcome_page.apply_test_mode` 再导出；消费者改从 `test_mode.apply_test_mode` 导入，`test_mode.apply_test_mode` 保留（原写移除步骤为 H11，按退役台账 H7 行与 D-031 收口同步，见 D-236）。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python tools/run_tests.py --layer integration --integration-module tests.integration.test_main_window_flow` 含 `test_welcome_page`、`test_quick_mode_button` 通过。
  - 零引用判定：`WelcomePage`、`ModeChoiceButton` 的零引用命令输出为空；`apply_test_mode` 仅剩 `test_mode.py` 与登记的消费者。
  - 清单核对：欢迎导航、两模式和完整 Mock 路径通过；欢迎模块残留辅助有明确公共落点；台账 H7 行更新。
- **失败模式**为：`apply_test_mode` 再导出随页面删除而误删，旧测试/窗口导入失败；`welcome_paint.py` 被一并删除。
- **证据落点**为执行记录 H7 行、`artifacts/pg05/H7/<用途>/<运行编号>/`（零引用输出）及退役台账 H7 行。

### H8a · 退役仪器配置 Widgets 页面

- **变更类别**为纯删除 / 退役。
- **修改范围**为 `presentation/qt/instrument_setup_page.py`（删除）、`presentation/qt/ui/instrument_setup_page.ui`（删除）、`presentation/qt/discovery_host.py`（新增 QML 宿主）、`presentation/qt/main_window.py`（仪表配置装配）、`presentation/qt/quick/discovery.py`、`presentation/qt/quick/DeviceDiscovery.qml`、`presentation/qt/animation_overlay.py`、`presentation/qt/configuration_session.py`、`presentation/qt/instrument_discovery_panel.py`、`presentation/qt/power_configuration_page.py`、`presentation/qt/test_configuration_page.py`、`tests/test_presentation_boundaries.py`、`tests/test_asset_budget.py`、`tests/ui/test_ui_loader.py`、`tests/ui/test_connection_page_port.py`、`tests/ui/test_quick_discovery_layout.py`、`tests/integration/device_discovery/support.py`、`tests/integration/device_discovery/test_binding_writes.py`、`tests/integration/device_discovery/test_binding_rejections.py`、`tests/integration/device_discovery/test_connection_page.py`、`tests/integration/test_main_window_flow.py`、`tests/integration/test_independent_configuration_wizard.py`、`tests/integration/test_stage_four_display_acceptance.py`、`tools/capture_discovery_interaction.py`、`tools/capture_qml_widget_baseline.py`、`tools/demo_video_capture.py`、`tools/manual_acceptance.py`、`tools/qml_widget_parity.py`（原列 `presentation/qt/pages.py` 无仪器配置页面工厂无需改动；零引用清理补齐 `.ui` 资源、新增 QML 宿主、直接消费者、门禁、工具与注释残留，见 D-239/D-240/D-241）。
- **执行策略**为以 QML `DiscoveryHost` 承接原整屏步骤装配，迁移绑定、选择、前后导航与状态交接覆盖后删除旧页面及 `.ui` 视图；发现面板测试在 H8b 迁移。
- **技术决定**为继续通过现有配置会话及设备绑定服务处理选择，`InstrumentDiscoveryPanel` 保留（`quick_view=True` 隐藏）作为发现流程、卡片与扫描线程来源直至 H8b；QML 绑定仅补信号参数适配与等价的 `editable` 交互态（D-241）。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python tools/run_tests.py --layer integration --integration-module tests.integration.test_main_window_flow --integration-module tests.integration.test_independent_configuration_wizard --integration-module tests.integration.device_discovery.test_connection_page` 通过。
  - 零引用判定：`instrument_setup_page`、`InstrumentSetupPage` 的零引用命令输出为空。
  - 清单核对：绑定写入、绑定拒绝、模式切换、导航和完整 Mock 路径通过；台账 H8a 行更新。
- **失败模式**为：绑定拒绝或模式切换用例随页面删除；发现面板仍经该页跳转。
- **证据落点**为执行记录 H8a 行、`artifacts/pg05/H8a/<用途>/<运行编号>/`（零引用输出）及退役台账 H8a 行。

### H8b · 退役发现 Widgets 面板

- **变更类别**为纯删除 / 退役。
- **修改范围**为 `presentation/qt/instrument_discovery_panel.py`（删除）、`presentation/qt/scan_card.py`（删除，`ScanPromptCard`/`ScanWaitStack`）、`presentation/qt/device_cards.py`（删除，`InstrumentCard`/`InstrumentImage`）、`presentation/qt/discovery_host.py`、`presentation/qt/quick/discovery.py`、`presentation/qt/quick/discovery_session.py`、`presentation/qt/discovery_model.py`、`presentation/qt/quick/DeviceDiscovery.qml`、`presentation/qt/main_window.py`、`presentation/qt/rack_overview_page.py`、`presentation/qt/test_configuration_page.py`、`presentation/qt/theme.py`、`presentation/qt/animation_lifecycle.py`、`presentation/qt/animation_overlay.py`、`presentation/qt/card_assets.py`、`presentation/qt/discovery_flow.py`、`presentation/qt/discovery_worker.py`（注释清理）、`tests/integration/device_discovery/support.py`、`tests/integration/device_discovery/test_discovery_phase.py`、`tests/integration/device_discovery/test_scan_lifecycle.py`、`tests/integration/device_discovery/test_power_supply_discovery.py`、`tests/integration/device_discovery/test_binding_writes.py`、`tests/integration/device_discovery/test_binding_rejections.py`、`tests/integration/device_discovery/test_connection_page.py`、`tests/integration/device_discovery/test_identity_resolution.py`（删除 `test_panel_presentation.py`、`test_discovery_frames.py`）、`tests/integration/test_main_window_flow.py`、`tests/integration/test_quick_configuration_wizard.py`、`tests/integration/test_stage_four_display_acceptance.py`、`tests/integration/test_independent_configuration_wizard.py`、`tests/ui/test_card_assets.py`、`tests/ui/test_connection_page_port.py`、`tests/ui/test_quick_discovery_layout.py`、`tests/ui/test_quick_wait_deck.py`、`tests/ui/test_discovery_flow.py`、`tests/ui/test_discovery_model.py`、`tests/ui/test_discovery_worker.py`、`tests/ui/test_rack_overview_page.py`（删除 `test_scan_card.py`、`test_device_cards.py`）、`tools/capture_qml_widget_baseline.py`、`tools/demo_video_capture.py`、`tools/launch_stage_four_display_acceptance.py`；新增 `docs/pg05/evidence/H8b.json`（原列 5 文件不足，实际 43 个已跟踪变更 36 修改/7 删除＋1 新增，见 D-242/D-243/D-244）。
- **执行策略**为迁移扫描、取消、关闭和卡片交互测试后删除 `InstrumentDiscoveryPanel` 及已失去消费者的独占布局（`_CardRowsLayout`）与旧卡片/扫描卡控件；直接消费者仅作必要机械接入，`card_deal_animation.py` 留 H9a。
- **技术决定**为保留 C 阶段 worker、发现流程和设备绑定服务，扫描真实线程退出协议继续覆盖；QML 发现页只消费流程快照。`DiscoveryHost` 直接挂载并复用单一 `DiscoverySession`（不新增第二套状态机），以 `motionEnabled=False` 保持原 `quick_view` 即时落位、独立配置窗口原等待周期不变；`status_port` 隔离配置回写与宿主日志防信号回环；Host 统一校验可交互/可选/非空/无问题后提交绑定；`selected_card_snapshots` 提供只读几何/DPR 快照供旧排布页动画起点；会话补选中/赋值校验/状态回写/取消/关闭释放等窄公共方法，卡片工具提示迁入 `discovery_model.card_tooltip`（D-243）；Host 统一会话后状态文案与发现日志收敛到独立向导语义，记为非阻断可见变化（D-244）。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python tools/run_tests.py --layer integration --integration-module tests.integration.device_discovery.test_discovery_phase --integration-module tests.integration.test_independent_configuration_wizard` 通过。
  - 零引用判定：`instrument_discovery_panel`、`InstrumentDiscoveryPanel` 的零引用命令输出为空（并复核 `DiscoveryBinding` 清零）。
  - 清单核对：发现、旧代次结果、关闭扫描及完整 Mock 路径通过；台账 H8b 行更新。
- **失败模式**为：面板删除后面板专属布局/卡片控件仍被导入；线程退出协议失去覆盖。
- **证据落点**为执行记录 H8b 行（`docs/pg05/ledger/H.md`）、正式批次 `artifacts/pg05/H8b/execution/run-20261217T083740Z/`、零引用输出 `artifacts/pg05/H8b/zero-ref/20261217T085149Z-3714608b892f/`、`zero-ref-symbol/20261217T085149Z-4b4df2894cae/`、`zero-ref-binding/20261217T085149Z-1c27846bfd81/`、独立审查 `artifacts/pg05/H8b/review/20261217T085242Z-independent/` 及退役台账 H8b 行。

### H9a · 退役排布 Widgets 页面

- **变更类别**为纯删除 / 退役。
- **修改范围**为删除 `presentation/qt/rack_overview_page.py`、`presentation/qt/card_deal_animation.py`、`tools/capture_rack_parity.py`、`tests/ui/test_card_deal_animation.py`、`tests/ui/test_card_deal_frames.py`、`tests/ui/visual_baselines/card_deal_frames/*.png`；新增 `presentation/qt/rack_overview_host.py`、`docs/pg05/evidence/H9a.json`；修改 `presentation/qt/main_window.py`、`presentation/qt/quick/rack.py`、`presentation/qt/quick/RackOverview.qml`、`presentation/qt/quick/CableSpan.qml`、`presentation/qt/quick/DeviceDiscovery.qml`、`presentation/qt/quick/card_paint_types.py`、`presentation/qt/animation_diagnostics.py`、`presentation/qt/animation_lifecycle.py`、`presentation/qt/animation_overlay.py`、`presentation/qt/card_assets.py`、`presentation/qt/card_deal_scene.py`、`presentation/qt/rack_paint.py`、`tests/integration/test_main_window_flow.py`、`tests/integration/test_stage_four_display_acceptance.py`、`tests/test_presentation_boundaries.py`、`tests/ui/test_animation_lifecycle.py`、`tests/ui/test_card_deal_scene.py`、`tests/ui/test_quick_card_rows.py`、`tests/ui/test_quick_theme.py`、`tests/ui/test_rack_overview_page.py`、`tests/ui/test_rack_paint.py`、`tools/capture_qml_widget_baseline.py`、`docs/静态资源版本管理.md`（原列 `presentation/qt/pages.py` 已无排布页工厂未改；实际 36 个受审文件：23 修改 + 11 删除 + 2 新增，见 D-245/D-246/D-247/D-248）。
- **执行策略**为迁移点选、拖动、键盘、只读和往返动画覆盖至 QML 宿主 `RackOverviewHost`/`RackBinding`，解除页面注册后删除 `RackOverviewPage` 与 `_RackBoard`，旧覆盖层按最后调用方清理（删除 `card_deal_animation.py` 及两套 Widgets 发牌测试/帧基线）；`MainWindow` 保留排布步骤但装配 QML 宿主并接入只读与动效门禁；`--rack-parity` 明确退役并保留按归档提交复现口径。
- **技术决定**为保留公共架位规则、卡片绘制和变形场景；卡片绘制与场景已由 B 阶段抽出，不随页面删除；QML 宿主沿用既有 `RackOverview.qml` 与共享 `rack_layout`/`rack_paint`/`card_deal_scene`，不新增第二套摆位或状态规则；工具能力降级登记 D-246，QML 宿主适配与兼容钩子边缘登记 D-247。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python tools/run_tests.py --layer integration --integration-module tests.integration.test_main_window_flow` 含 `test_rack_overview_page` 通过。
  - 零引用判定：`RackOverviewPage`、`_RackBoard`、`rack_overview_page` 的零引用命令输出为空。
  - 清单核对：排布、卡片往返、动效关闭及完整 Mock 路径通过；台账 H9a 行更新。
- **失败模式**为：公共架位规则/卡片绘制被误随页面删除；排布专属覆盖层仍有调用方。
- **证据落点**为执行记录 H9a 行（`docs/pg05/ledger/H.md`）、正式批次 `artifacts/pg05/H9a/execution/run-20261217T100025Z/`、零引用输出 `artifacts/pg05/H9a/zero-ref/20261217T101416Z-7091b6165f1f/`、`zero-ref-symbol/20261217T101416Z-ae8bccc896c9/`、`zero-ref-module/20261217T101416Z-0669a537bb01/`、独立审查 `artifacts/pg05/H9a/review/20261217T101609Z-independent/` 及退役台账 H9a 行。

### H9b · 退役电源 Widgets 页面

- **变更类别**为纯删除 / 退役。
- **修改范围**为删除 `presentation/qt/power_configuration_page.py`、`presentation/qt/power_card.py`（`PowerSupplyCard` 及子控件）、`presentation/qt/config_power_section.py`（`PowerFormSection`）、`presentation/qt/power_card_morph.py`（`PowerCardMorphOverlay` 最后装配）、`presentation/qt/power_card_wall.py`、`presentation/qt/quick/power_form.py`、`tools/capture_power_parity.py`、`tests/ui/test_config_power_section.py`、`tests/ui/test_power_card_wall.py`、`tests/ui/test_power_form_section.py`；新增 `presentation/qt/power_configuration_host.py`、`presentation/qt/quick/PowerConfigurationHost.qml`、`docs/pg05/evidence/H9b.json`；将 `presentation/qt/quick/PowerSupplyCard.qml` 重命名为 `PowerCard.qml` 并修改；修改 `presentation/qt/{config_projection,configuration_editor,configuration_snapshot_actions,main_window,power_card_model,power_card_morph_scene,power_card_paint,power_form_state,test_configuration_page}.py`、`presentation/qt/quick/{PowerCard,PowerConfigurationForm,WizardCardTransition}.qml`、`presentation/qt/quick/{theme,card_paint_types,power_edit_session}.py`、`tests/integration/{device_discovery/support,test_gui_two_phase_flow,test_main_window_flow,test_quick_configuration_wizard,test_stage_four_display_acceptance}.py`、`tests/test_{architecture_dependencies,power_supply_display,presentation_boundaries}.py`、`tests/ui/{test_power_configuration_page,test_power_card,test_power_card_model,test_power_card_morph_scene,test_power_card_paint,test_power_form_state,test_presentation_imports,test_quick_power_calibration_fill,test_quick_power_card,test_quick_theme,test_configuration_fields}.py`、`tools/capture_qml_widget_baseline.py`（原列 `presentation/qt/pages.py` 已无电源页面工厂未改；实际 48 个受审状态条目：10 删除 + 1 重命名并修改 + 34 修改 + 3 新增，见 D-249～D-252）。
- **执行策略**为迁移卡面编辑、设备重绑、计划回填与保存覆盖至 QML 宿主 `PowerConfigurationHost`/共享 `PowerEditSession`（沿用共享 `PowerConfigurationForm.qml`、`PowerCard.qml`、`WizardCardTransition.qml`），删除页面、`PowerFormSection`、`PowerSupplyCard` 及其子控件、已无调用方的 `PowerCardMorphOverlay` 与 `PowerCardWall`、旧 QML `power_form` 绑定和专属旧测试；`MainWindow` 保留电源步骤但改装配 QML 宿主并接入只读/导航/卡片展开兼容面；`--power-parity` 明确退役并退出 2，旧电源对比按归档提交复现；B1 再导出随 `power_card.py` 删除清零，共享常量/数据辅助迁入 `power_card_model.py`。
- **技术决定**为保留公共电源卡模型、绘制、计划状态和场景模块（`power_card_model.py`、`power_card_paint.py`、`power_card_morph_scene.py`、`power_form_state.py`），配置编辑沿用公共表单适配；B1 临时再导出已清零，私有校验 `_finite_non_negative`/`_power_delay` 仅在 `power_card_model.py` 定义；`PowerSupplyCardData`、`PowerConfigurationPagePort` 为保留共享符号，零引用按独立符号词边界执行；QML 宿主适配与工具降级分别登记 D-251/D-252。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python tools/run_tests.py --layer integration --integration-module tests.integration.test_quick_configuration_wizard` 含 `test_power_configuration_page`、`test_power_card` 通过。
  - 零引用判定：`PowerConfigurationPage`、`PowerFormSection`、`PowerSupplyCard`、`PowerCardMorphOverlay` 的零引用命令输出为空（按 `git grep -n -w` 独立符号语义，保留共享 `PowerConfigurationPagePort`/`PowerSupplyCardData`）。
  - 清单核对：重绑、计划保存、无驱放、只读及完整 Mock 路径通过；台账 H9b 行更新。
- **失败模式**为：公共电源卡绘制/模型被误删；B1 再导出未清零，`power_card.py` 仍残留符号。
- **证据落点**为执行记录 H9b 行（`docs/pg05/ledger/H.md`）、正式批次 `artifacts/pg05/H9b/execution/run-20261217T110239Z/`、零引用输出 `artifacts/pg05/H9b/zero-ref/20261217T111634Z-9eb876eb21d7/`、`zero-ref-form/20261217T111634Z-ccd9c9c18662/`、`zero-ref-card/20261217T111634Z-49c358d7b4b7/`、`zero-ref-morph/20261217T111634Z-594c810eb3dc/`、`zero-ref-module/20261217T111634Z-80f07f7f7bd6/`、工具负探针 `artifacts/pg05/H9b/tool/20261217T111647Z-141caf2f948c/`、独立审查 `artifacts/pg05/H9b/review/20261217T112000Z-independent/` 及退役台账 H9b 行。

### H10 · 退役测试配置 Widgets 页面

- **变更类别**为纯删除 / 退役。
- **修改范围**为删除 `presentation/qt/test_configuration_page.py`、`presentation/qt/config_page_widgets.py`、`presentation/qt/input_controls.py`、`presentation/qt/power_sweep_plan_row.py`、`presentation/qt/quick/TestConfigurationPage.qml`（字节等价重命名为 `presentation/qt/quick/TestConfigurationFormPage.qml`）、`tools/capture_test_configuration_parity.py`、`tests/ui/test_config_page_widgets.py`、`tests/ui/test_power_sweep_plan_row.py`；新增 `presentation/qt/test_configuration_host.py`、`docs/pg05/evidence/H10.json`；修改 `presentation/qt/config_form_adapter.py`（仅注释/引用改指宿主）、`presentation/qt/quick/configuration_form.py`（移除混合宿主绑定，仅保留 `mount_form`）、`presentation/qt/pages.py`（移除测试配置页面工厂与 `PageContext.build_configuration`）、`presentation/qt/main_window.py`（改用 `TestConfigurationHost` 并直接注册测试配置标签页）、`presentation/qt/quick/ConfigurationWindow.qml`、`presentation/qt/quick/TestConfigurationForm.qml`、`presentation/qt/{configuration_editor,configuration_fields,configuration_session,power_scan_preview}.py`（注释/文档改指）、`tests/integration/{device_discovery/support,test_gui_two_phase_flow,test_main_window_flow,test_quick_configuration_wizard}.py`、`tests/support/presentation_imports.py`、`tests/test_{architecture_dependencies,configuration_view_model,device_binding,presentation_boundaries}.py`、`tests/ui/{test_application_coordinator,test_config_form_adapter,test_config_page,test_config_projection,test_configuration_fields,test_configuration_session,test_connection_page_port,test_gui_config_readers,test_gui_pages,test_presentation_imports,test_quick_discovery_layout,test_quick_power_scan_edit}.py`、`tools/{capture_qml_widget_baseline,launch_stage_four_display_acceptance}.py`（原白名单 `presentation/qt/config_form_bindings.py` 经核对无需修改并保留；受审 44 状态条目 = 33 修改 + 8 删除 + 3 未跟踪新增，见 D-253～D-255）。
- **执行策略**为迁移配置往返、只读、连接交接与清理失败覆盖，删除页面和 `quick/configuration_form.py` 的混合宿主绑定部分；旧输入辅助/计划行控件与旧专属测试按零调用方清理；混合窗口在 H11 前由新增 `TestConfigurationHost` 挂载共享 QML 表单，测试配置页零引用清理覆盖直接消费者、静态门禁与采集/验收工具（D-253/D-254）。
- **技术决定**为保留共享字段描述、编辑状态、表单适配及最终化事务；输入辅助按实际剩余调用方处理（`config_page_widgets.py`/`input_controls.py`/`power_sweep_plan_row.py` 已无生产调用方并删除，`power_scan_preview.py` 保留），QML 只保留纯字段与校验绑定；`TestConfigurationHost` 以 `TestEditSession`/`ConfigurationFormAdapter`/`ConfigurationViewModel` 为单一来源承接旧页窄信号、页面生命周期、只读/模拟/最终化/清理/重连门禁、设备绑定与配置回填事务，混合窗口统一采用共享会话严格驱动字段校验（D-255）；`capture_qml_widget_baseline.py --test-configuration-parity` 明确退役退出 2，`--page test_configuration` 保留混合窗口静态基线采集（D-254）。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python tools/run_tests.py --layer integration --integration-module tests.integration.test_config_save_roundtrip --integration-module tests.integration.test_independent_configuration_wizard` 含 `test_config_page` 通过。
  - 零引用判定：`TestConfigurationPage`、`test_configuration_page` 的零引用命令输出为空（固定路径 `git grep -n -w ... -- presentation tests tools launcher.py release_manifest.py`；`-w` 不命中共享 `TestConfigurationPagePort`，字面词边界口径见 D-253）。
  - 清单核对：旧配置、多段扫描、非法输入、连接取消、失败重试与完整 Mock 路径通过；台账 H10 行更新。
- **失败模式**为：共享字段/编辑状态被随页面删除；QML 绑定仍引用混合宿主。
- **证据落点**为执行记录 H10 行（`docs/pg05/ledger/H.md`）、正式批次 `artifacts/pg05/H10/execution/run-20261217T131436Z/`、零引用 `artifacts/pg05/H10/zero-ref/20261217T131355Z-255a9ac5781e/`、`zero-ref/20261217T131355Z-2afac36ab462/`、工具探针 `artifacts/pg05/H10/tool/20261217T131356Z-289928072862/`、`artifacts/pg05/H10/tool/20261217T131401Z-f7ec189e6ae2/`、写前统计 `artifacts/pg05/H10/analysis/20261217T131355Z-2eb5fd49d61e/`、独立审查 `artifacts/pg05/H10/review/20261217T133128Z-independent/` 及退役台账 H10 行。

### H11 · 清理混合窗口、注册表与剩余宿主

- **变更类别**为纯删除 / 退役。
- **修改范围**为基线 `deb3f733edecfcaf6fe5b16d80c9add2a1c4cb8f` 上实际受审的 175 个状态条目（104 修改、60 删除、11 未跟踪新增；含 D-256 范围扩展、D-257 工具退役与 D-258/D-259 审后修复，实际文件清单如下）：`docs/pg05/evidence/H11.json`、`presentation/qt/action_button.py`、`presentation/qt/action_button_style.py`、`presentation/qt/amplifier_page.py`、`presentation/qt/cable_loss_monitor.py`、`presentation/qt/cable_loss_page.py`、`presentation/qt/cable_loss_stats.py`、`presentation/qt/card_assets.py`、`presentation/qt/config_form_adapter.py`、`presentation/qt/configuration_editor.py`、`presentation/qt/configuration_session.py`、`presentation/qt/configuration_snapshot_actions.py`、`presentation/qt/configuration_snapshot_dialog.py`、`presentation/qt/connection_diagram_model.py`、`presentation/qt/connection_dialog.py`、`presentation/qt/connection_worker_binding.py`、`presentation/qt/discovery_host.py`、`presentation/qt/driver_mapping_page.py`、`presentation/qt/instrument_card_model.py`、`presentation/qt/main_window.py`、`presentation/qt/measurement_console_model.py`、`presentation/qt/measurement_stage.py`、`presentation/qt/measurement_workspace.py`、`presentation/qt/pages.py`、`presentation/qt/power_configuration_host.py`、`presentation/qt/quick/ActionPill.qml`、`presentation/qt/quick/ConfigurationWindow.qml`、`presentation/qt/quick/DeviceDiscovery.qml`、`presentation/qt/quick/DiscoveryDeviceCard.qml`、`presentation/qt/quick/InstrumentCard.qml`、`presentation/qt/quick/MeasurementDialogs.qml`、`presentation/qt/quick/MeasurementWorkspace.qml`、`presentation/qt/quick/PowerConfigurationHost.qml`、`presentation/qt/quick/RackOverview.qml`、`presentation/qt/quick/ScanPrompt.qml`、`presentation/qt/quick/ScanPromptCard.qml`、`presentation/qt/quick/StageResultPicker.qml`、`presentation/qt/quick/StageResultSelection.qml`、`presentation/qt/quick/StatusLine.qml`、`presentation/qt/quick/WiringConfirmation.qml`、`presentation/qt/quick/WorkspaceSurface.qml`、`presentation/qt/quick/WorkspaceTopBar.qml`、`presentation/qt/quick/__init__.py`、`presentation/qt/quick/action_pill_item.py`、`presentation/qt/quick/card_paint_types.py`、`presentation/qt/quick/configuration_form.py`、`presentation/qt/quick/history_actions.py`、`presentation/qt/quick/history_results.py`、`presentation/qt/quick/host.py`、`presentation/qt/quick/measurement_controls.py`、`presentation/qt/quick/plot_widget.py`、`presentation/qt/quick/qml_types.py`、`presentation/qt/quick/snapshot.py`、`presentation/qt/quick/snapshot_adapters.py`、`presentation/qt/quick/stage_rail.py`、`presentation/qt/quick/stage_rail_adapter.py`、`presentation/qt/quick/stage_result_binding.py`、`presentation/qt/quick/stage_result_picker.py`、`presentation/qt/quick/status_line.py`、`presentation/qt/quick/status_line_adapter.py`、`presentation/qt/quick/theme.py`、`presentation/qt/quick/wiring_confirmation.py`、`presentation/qt/quick/wiring_render.py`、`presentation/qt/quick/workspace.py`、`presentation/qt/quick/workspace_progress.py`、`presentation/qt/quick/workspace_progress_adapter.py`、`presentation/qt/quick/workspace_status.py`、`presentation/qt/quick/workspace_status_adapter.py`、`presentation/qt/rack_overview_host.py`、`presentation/qt/scan_card_metrics.py`、`presentation/qt/scan_card_scene.py`、`presentation/qt/stage_result_selection.py`、`presentation/qt/status_panel.py`、`presentation/qt/test_configuration_host.py`、`presentation/qt/theme.py`、`presentation/qt/workspace_binding.py`、`tests/integration/device_discovery/support.py`、`tests/integration/device_discovery/test_binding_rejections.py`、`tests/integration/device_discovery/test_binding_writes.py`、`tests/integration/device_discovery/test_connection_page.py`、`tests/integration/test_amplifier_recovery_progress.py`、`tests/integration/test_gui_two_phase_flow.py`、`tests/integration/test_history_window_shutdown.py`、`tests/integration/test_main_window_flow.py`、`tests/integration/test_quick_configuration_wizard.py`、`tests/integration/test_simulated_run_lifecycle.py`、`tests/integration/test_stage_four_display_acceptance.py`、`tests/support/architecture_imports.py`、`tests/support/independent_path_probe.py`、`tests/support/qml_test_host.py`、`tests/support/run_flow_contract.py`、`tests/test_architecture_dependencies.py`、`tests/test_configuration_view_model.py`、`tests/test_device_binding.py`、`tests/test_launcher.py`、`tests/test_offline_completion.py`、`tests/test_presentation_boundaries.py`、`tests/test_static_quality_gate.py`、`tests/test_test_runner_contract.py`、`tests/test_test_runner_targeted_contract.py`、`tests/ui/test_action_button.py`、`tests/ui/test_action_button_style.py`、`tests/ui/test_amplifier_page.py`、`tests/ui/test_amplifier_session_shared.py`、`tests/ui/test_animation_lifecycle.py`、`tests/ui/test_animation_overlay.py`、`tests/ui/test_application_coordinator.py`、`tests/ui/test_archival_display.py`、`tests/ui/test_archival_forwarding.py`、`tests/ui/test_cable_loss_monitor.py`、`tests/ui/test_cable_loss_page.py`、`tests/ui/test_cable_loss_projection.py`、`tests/ui/test_cable_loss_stats.py`、`tests/ui/test_calibration_selection.py`、`tests/ui/test_card_assets.py`、`tests/ui/test_card_deal_scene.py`、`tests/ui/test_config_form_adapter.py`、`tests/ui/test_config_page.py`、`tests/ui/test_config_projection.py`、`tests/ui/test_configuration_fields.py`、`tests/ui/test_configuration_snapshot_dialog.py`、`tests/ui/test_connection_diagram_model.py`、`tests/ui/test_connection_dialog.py`、`tests/ui/test_connection_page_port.py`、`tests/ui/test_controller_binding.py`、`tests/ui/test_discovery_flow.py`、`tests/ui/test_driver_mapping_page.py`、`tests/ui/test_gui_config_readers.py`、`tests/ui/test_gui_import.py`、`tests/ui/test_gui_pages.py`、`tests/ui/test_independent_path_dependencies.py`、`tests/ui/test_instrument_card_model.py`、`tests/ui/test_main_window.py`、`tests/ui/test_measurement_controls.py`、`tests/ui/test_measurement_left_panel_width.py`、`tests/ui/test_measurement_page_session.py`、`tests/ui/test_measurement_session_adapter.py`、`tests/ui/test_measurement_stage.py`、`tests/ui/test_measurement_start_facade.py`、`tests/ui/test_measurement_workspace.py`、`tests/ui/test_power_card.py`、`tests/ui/test_power_card_model.py`、`tests/ui/test_power_card_morph_scene.py`、`tests/ui/test_power_card_paint.py`、`tests/ui/test_power_configuration_page.py`、`tests/ui/test_power_form_state.py`、`tests/ui/test_presentation_imports.py`、`tests/ui/test_quick_action_pill.py`、`tests/ui/test_quick_discovery_deal_gate.py`、`tests/ui/test_quick_discovery_layout.py`、`tests/ui/test_quick_history_results.py`、`tests/ui/test_quick_host.py`、`tests/ui/test_quick_instrument_card.py`、`tests/ui/test_quick_plot.py`、`tests/ui/test_quick_power_calibration_fill.py`、`tests/ui/test_quick_power_scan_edit.py`、`tests/ui/test_quick_stage_rail.py`、`tests/ui/test_quick_surfaces.py`、`tests/ui/test_rack_overview_page.py`、`tests/ui/test_rack_paint.py`、`tests/ui/test_scan_card_scene.py`、`tests/ui/test_simulated_calibration_backfill.py`、`tests/ui/test_snapshot_display.py`、`tests/ui/test_snapshot_list.py`、`tests/ui/test_status_realtime.py`、`tests/ui/test_welcome_page.py`、`tests/ui/test_welcome_paint.py`、`tests/ui/test_wiring_confirmation.py`、`tests/ui/test_workspace_binding.py`、`tests/ui/test_workspace_state.py`、`tools/benchmark_qml_plots.py`、`tools/capture_measurement_parity.py`、`tools/capture_qml_widget_baseline.py`、`tools/demo_video_capture.py`、`tools/launch_stage_four_display_acceptance.py`。
- **执行策略**为确认 D6 的公共绑定迁移已完成，删除旧窗口 `MainWindow`、`build_application` 的混合装配、`pages.py` 注册工厂、H3～H5 登记的线损/驱动映射/功放旧页面与页面专属控件、`QuickHost`、`MeasurementWorkspace`、`WorkspaceBinding`、`StatusPanel`/`StatusSlot`、`ConnectionDialog`、`ConfigurationSnapshotActions`，逐项清理 H2 登记的最后引用、D2d～D2f 拆出的状态行/测量控制/快照宿主及退役期间的内部测试工厂；H3～H5 的消费者清单是本步删除和零引用验收的输入，不得跳过或重算。旧窗口专属 UI/集成用例按 H3～H5 已验证的行为覆盖迁入独立 QML/共享会话测试后再删除；同时移除线损监控台专属样式与 Widgets 截图采集路径，保留 `CableLossStats`、`CableLossResults`、`CableLossSession`、接线图模型及其共享行为测试。架构登记、页面路径静态契约和模块闭包断言在同一步改为检查剩余实现；历史基准采集工具按归档版本复现或更新为当前 QML 采集。 实际执行还退役了 H8a～H10 遗留的混合 QML 包装宿主（`DiscoveryHost`/`RackOverviewHost`/`PowerConfigurationHost`/`TestConfigurationHost` 及 `PowerConfigurationHost.qml`）、无生产消费者的 `action_button.py` 及对应混合宿主/旧窗口测试，并将四组共享 QML 组件机械改名（`MeasurementWorkspace.qml`→`WorkspaceSurface.qml`、`StageResultPicker.qml`→`StageResultSelection.qml`、`InstrumentCard.qml`→`DiscoveryDeviceCard.qml`、`ScanPromptCard.qml`→`ScanPrompt.qml`）以清除旧符号字面命中，见 D-256～D-259。
- **技术决定**为现有控制器绑定的断连、弱引用和关闭协议延续到 `controller_binding.py`；Agg 图表、适配器、资源注册及报表继续由 QML 装配使用；`main_window.py` 不再保留可被生产入口误加载的混合装配。 零引用统一采用固定路径 `git grep -n -w` 词边界口径，`--measurement-parity` 退役参数文案、`QMainWindow` 选择器、保留 QML `WiringConfirmation` 组件与 `BasePage` 负向门禁文本不构成旧宿主/旧页面引用；采集基线只保留独立 QML 生产入口，历史 Widgets 像素按归档提交复现。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python tools/run_tests.py` 全量通过；`& $python launcher.py --check` 退出码为 0。
  - 零引用判定：`MainWindow`、`QuickHost`、`MeasurementWorkspace`、`WorkspaceBinding`、`ConfigurationSnapshotActions`、`StageResultSelectionBinding`、`QuickStageRail`、`WorkspaceStatusBadge`、`StageResultPicker`、`_SnapshotDialog`、`SnapshotPicker`、`request_name`、`quick.status_line.StatusPanel`、`CableLossPage`、`CableLossMonitor`、`_CableStatCell`、`_PendingWiring`、`DriverMappingPage`、`AmplifierPage` 及 H2/H3～H10 退役台账全部符号的零引用命令输出为空；`pages.py` 的 Widgets 注册工厂无残留。其中 `DriverMappingPage` 的固定引用扫描允许保留共享结果状态 `DriverMappingPageResultState`（存量输入兼容），最终验收为旧 Widgets 页面定义/模块/装配与旧窗口测试零引用、共享兼容测试未删除。
  - 清单核对：H2 登记的最后引用逐项清零；内部测试工厂用途与删除记录完整；基线采集工具可执行且使用 QML 生产入口或归档版本。
- **失败模式**为：旧装配或旧测量页面仍有间接引用；迁移测试只删除旧窗口断言而未保留 H3～H5 行为覆盖；`QuickHost` 被 QML 注册类型间接使用；采集工具未迁移，H12 无法收口。
- **证据落点**为执行记录 H11 行（`docs/pg05/ledger/H.md`）、最终正式批次 `artifacts/pg05/H11/execution/run-20261217T160449Z/run-20261217T160450Z/`（首次正式批次 `artifacts/pg05/H11/execution/run-20261217T154205Z/` 保留为审前历史）、零引用 `artifacts/pg05/H11/zero-ref/20261217T160428Z-{7b98b53e6879,c106dcb3d6da}/`、分析 `artifacts/pg05/H11/analysis/20261217T160428Z-4395217ae734/`、工具探针 `artifacts/pg05/H11/tool/20261217T160436Z-cfc1f5d104a8/`（历史工具探针 `artifacts/pg05/H11/tool/20261217T154113Z-*`、`20261217T154119Z-*` 保留）、独立审查 `artifacts/pg05/H11/review/20261217T155031Z-independent/`、审查包 `artifacts/pg05/H11/execution/run-20261217T160449Z/review-20261217T161219Z/` 及退役台账 H11 行。

### H12 · 最终边界、资源与兼容性收口

- **变更类别**为纯删除 / 退役。
- **修改范围**为 `tests/test_presentation_boundaries.py`、`tests/test_architecture_dependencies.py`、`release_manifest.py`、`tests/test_qml_release_gate.py`、`launcher.py` 帮助文字、`release_manifest.py` 目录式发布清单与资源声明、`presentation/qt/pages.py`（`PageContext` 残留）、`docs/技术债调研报告.md`、`docs/QML视觉等价与Widgets退役短路线图.md`、`docs/Qt Widgets 到 QML 分阶段重构计划.md`。
- **执行策略**为核对页面登记、`PageContext` 和旧入口基线，删除随退役失效的登记并保留替代行为覆盖。核对 `release_manifest.py` 的目录式发布范围和实际产物，清除确无消费者的资源。明确 `--widgets` 的最终语义：按 H1 已定的退役提示永久删除并保留错误提示，或仅保留隐藏的内部测试参数；同步帮助文字、启动测试和文档，不再引入其他语义。
- **技术决定**为以实际调用和打包结果决定清理范围，旧配置、运行目录、历史结果、报告及导出格式继续经过兼容用例验证；技术债报告及原 G/H/I 状态依据证据更新，计划文档只修订计划。
- **审查判据**为以下任一条不成立即判本步失败。
  - 命令判定：`& $python tools/run_tests.py` 输出 `OK`；`& $python -m unittest tests.test_qml_release_gate -v` 输出 `OK`；`& $python launcher.py --check` 与 `& $python launcher.py --validate-config` 退出码为 0。
  - 零引用判定：`PageContext`、`build_pages`、`PageDefinition` 及已删资源的零引用命令输出为空；发布产物与清单逐项一致。
  - 清单核对：两模式完整 Mock 路径通过；`--widgets` 行为与帮助/文档一致；配置、运行目录、历史结果、报告及导出格式兼容用例通过；技术债与原 G/H/I 状态更新。
- **失败模式**为：发布清单与实际产物不一致；`PageContext`/旧登记仍被导入；兼容用例随清理删除。
- **证据落点**为执行记录 H12 行、`artifacts/pg05/H12/<用途>/<运行编号>/`（零引用与发布输出）及退役台账 H12 行。

**阶段 H 出口判据**：Widgets 视图、混合宿主与旧装配从生产、测试、工具和发布清单中零引用；资源对称（线程、关窗、注册项）通过对应用例；`--widgets` 行为与帮助/文档一致；两种驱放模式完整 Mock 路径、全量离线、QML 发布隔离加载、`launcher.py --check`、`launcher.py --validate-config` 全部通过；配置、运行目录、历史结果、报告与导出格式兼容；技术债报告与原 G/H/I 状态依据证据更新。

**阶段 H 收口审查范围**：跨批次复核零引用是否彻底、测试是否被改成跳过或缩小覆盖、资源与发布清单是否对称、旧入口与帮助是否一致、技术债文档是否按证据更新；不逐行重审每批删除的代码。

## 审查批次表

批次边界落在可回退点或依赖收口点；每个批次只对应一个不变量，覆盖步骤不超过 6 个。单步判据在步骤提交前执行；批次审查只复核跨步骤一致性与出口证据。

| 批次 | 覆盖步骤 | 批次不变量 | 审查级别 | 证据位置 |
| --- | --- | --- | --- | --- |
| B-1 | B1、B2 | 电源卡数据与绘制同源，Quick/Widgets 不再从卡片控件模块取私有实现 | 机械，步内 | 执行记录 B1～B2；`test_results/pg05/B1`、`B2` |
| B-2 | B3、B4 | 仪器卡模型/资产与发牌收牌场景同源 | 机械，步内 | 执行记录 B3～B4；`test_results/pg05/B3`、`B4` |
| B-3 | B5、B6、B7 | 扫描、排布与电源展开的绘制/场景脱离 QWidget 宿主 | 机械，步内 | 执行记录 B5～B7；`test_results/pg05/B5`～`B7` |
| B-4 | B8、B9 | 欢迎按钮与动作按钮的几何/参数只有一份实现 | 机械，步内 | 执行记录 B8～B9；`test_results/pg05/B8`、`B9` |
| C-1 | C1 | 发现 worker 与结果投影脱离 QWidget，线程协议不变 | 机械，步内 | 执行记录 C1；`test_results/pg05/C1` |
| C-2 | C2、C3 | 发现流程只有一份状态机，双端同场景输出一致 | 定点，单点（契约在 C2 定型） | 执行记录 C2～C3；`test_results/pg05/C2`、`C3` |
| D-0 | D0 | 独立路径门禁契约可复现基线并捕获新增违规边 | 定点，单点（契约在 D0 定型） | 执行记录 D0；`test_results/pg05/D0` |
| D-1 | D1、D2a、D2b、D2c | 工作台阶段条/进度/徽标/结果选择适配器不依赖宿主 | 机械，步内 | 执行记录 D1～D2c；`test_results/pg05/D1`～`D2c` |
| D-2 | D2d、D2e、D2f | 状态行/测量控制/快照适配器不依赖宿主 | 机械，步内 | 执行记录 D2d～D2f；`test_results/pg05/D2d`～`D2f` |
| D-3 | D3、D3b、D4、D5、D6 | 渲染、统计、绘图、绑定与其他宿主分离，独立路径闭包递减 | 机械，步内 | 执行记录 D3～D6；`test_results/pg05/D3`～`D6` |
| D-4 | D7 | D0 基线清零，生产导入闭包零违规边 | 定点，单点（收口） | 执行记录 D7；`test_results/pg05/D7` |
| E-1 | E1 | 页面会话状态机与三层边界最小定型，状态对象无需页面实例 | 定点，单点（契约在 E1 定型） | 执行记录 E1；`test_results/pg05/E1` |
| E-2 | E2、E3、E4 | 启动输入快照、确认令牌、提交暂存协议各只有一份实现 | 定点，单点（契约分别在 E2、E3、E4 定型） | 执行记录 E2～E4；`test_results/pg05/E2`～`E4` |
| E-3 | E5、E6、E7 | 线损路径 2、驱动映射、功放接入同一启动会话 | 定点，单点 | 执行记录 E5～E7；`test_results/pg05/E5`～`E7` |
| E-4 | E8、E9、E10、E11 | 结果投影/缓冲/终态由会话负责，双端一致性收口 | 定点，单点 | 执行记录 E8～E11；`test_results/pg05/E8`～`E11` |
| F-1 | F1、F2 | 电源配置与测试配置页达到单页门槛 | 证据签收 | `docs/qml-widget-baseline/phase-1-power/`、`phase-1-test-configuration/` |
| F-2 | F3、F4 | 历史结果页签收与发现动效证据可复现 | 证据签收 | `phase-1-history/`、`phase-1-discovery/` |
| F-3 | F5、F6、F7、F8 | 测量公共浮层与三个测量页达到单页门槛 | 证据签收 | `phase-1-measurement.md`、`phase-1-cable-loss/`、`phase-1-driver-mapping/`、`phase-1-amplifier/` |
| G-1 | G1、G2、G3 | 生产入口完整路径与退出稳定性不变 | 定点，单点 | 执行记录 G1～G3；`artifacts/pg05/G1`～`G3` |
| G-2 | G4 | 切换门槛通过且回退步骤可执行 | 人工 | 执行记录 G4；`artifacts/pg05/G4` |
| G-3 | G5 | 默认入口切换可回退、提交范围单一 | 人工 | 执行记录 G5；`artifacts/pg05/G5` |
| G-4 | G6 | 观察结论无阻断项，达到最低覆盖 | 人工 | 执行记录 G6；`artifacts/pg05/G6` |
| H-1 | H1、H2 | 生产回退结束，无调用方宿主退役 | 机械，步内 + 批次机械复核（零引用命令） | 执行记录 H1～H2；`artifacts/pg05/H1`、`H2` |
| H-2 | H3、H4、H5 | 三个测量页退役后共享会话覆盖同一行为 | 机械，步内 + 批次机械复核（零引用命令） | 执行记录 H3～H5；`artifacts/pg05/H3`～`H5` |
| H-3 | H6、H7 | 历史与欢迎页退役后 QML 行为覆盖完整 | 机械，步内 + 批次机械复核（零引用命令） | 执行记录 H6～H7；`artifacts/pg05/H6`、`H7` |
| H-4 | H8a、H8b、H9a、H9b、H10 | 配置向导页族退役后共享服务覆盖完整 | 机械，步内 + 批次机械复核（零引用命令） | 执行记录 H8a～H10；`artifacts/pg05/H8a`～`H10` |
| H-5 | H11、H12 | 混合装配、注册表、资源与兼容性收口 | 机械，步内 + 批次机械复核（零引用命令） | 执行记录 H11～H12；`artifacts/pg05/H11`、`H12` |

## 串并行通道表

| 通道 | 包含步骤 | 并行前置 | 独立验证层 |
| --- | --- | --- | --- |
| 主干（语义依赖） | A → B → C → D → E → F → G → H | A 完成后严格串行：C 依赖 B3～B5，D 依赖 A～C，E 依赖 D7，F 依赖 E11，G 依赖 F1～F8，H 依赖 G6 | ui / integration / 全量 |
| 卡片内核并行 | B1、B2；B3、B4；B8、B9 | A 完成后三组互不依赖，可并行；B5→B6→B7 串行 | ui |
| 卡片绘制合并顺序 | B5 → B6 → B7；`quick/theme.py` 的合并顺序 B4 → B5 → B8 → B9 | 共享 `quick/card_paint_types.py`、`quick/theme.py`；单人按序，多人按此合并顺序 | ui |
| D 适配器并行 | D1、D2a、D2b、D2c、D2d、D2e、D2f | D0 完成后可并行；共享 `quick/workspace.py`，合并顺序 D1 → D2a → D2b → D2c → D2d → D2e → D2f | ui |
| D 内核并行 | D3、D3b、D4、D5、D6 | D0 完成后可并行；D4→D5 有共享绘图消费者，按 D4 → D5 合并；D7 最后收口 | ui / integration |
| F 页面签收并行 | F1～F8 | E11 完成后按页面并行；共享 QML 注册类型文件按 F1→F2→F3→F5→F6→F7→F8 合并，F4 只改证据 | 证据签收 + ui / integration |
| H 页面族并行 | H3～H10 | G6 完成后按页面族并行；H1、H2 先完成；共享 `pages.py`/`main_window.py` 的 H11 必须最后 | ui / integration / 全量 |

并行合并约束：同一文件只允许按上表顺序合并；任一并行步骤若改动共享文件，先完成先合并步骤的审查与提交，后一步在该提交上重跑本步判据。

## 退役台账

| 符号 | 最后消费者 | 删除步骤 | 证据位置 |
| --- | --- | --- | --- |
| `launcher.py --widgets` 生产回退分支 | 启动测试、采集工具、发布门禁 | H1 | `artifacts/pg05/H1/zero-ref.txt` |
| `QuickStageRail` | `presentation/qt/measurement_workspace.py` | H11 | `artifacts/pg05/H11/zero-ref/20261217T160428Z-7b98b53e6879/` |
| `MeasurementProgressHairline`（quick 宿主） | `presentation/qt/measurement_workspace.py` | H11 | `artifacts/pg05/H11/zero-ref/20261217T160428Z-7b98b53e6879/` |
| `WorkspaceStatusBadge` | `presentation/qt/main_window.py` | H11 | `artifacts/pg05/H11/zero-ref/20261217T160428Z-7b98b53e6879/` |
| `StageResultPicker` | `presentation/qt/main_window.py` | H11 | `artifacts/pg05/H11/zero-ref/20261217T160428Z-7b98b53e6879/` |
| `QuickMeasurementControls`、`_QuickActionProxy` | 三个 Widgets 测量页（功放/线损/驱动映射，均保留至 H11）；独立 QML 使用共享 `AmplifierSession` 与 `ControlAdapter` | H11（H5 消费者清单） | `artifacts/pg05/H11/zero-ref/20261217T160428Z-7b98b53e6879/` |
| `_SnapshotDialog`、`SnapshotPicker`、`request_name` | `presentation/qt/configuration_snapshot_actions.py` | H11 | `artifacts/pg05/H11/zero-ref/20261217T160428Z-7b98b53e6879/` |
| `quick.status_line.StatusPanel`、`_StatusProxy` | `presentation/qt/status_panel.py` | H11 | `artifacts/pg05/H11/zero-ref/20261217T160428Z-7b98b53e6879/` |
| `CableLossPage`、`CableLossMonitor`、`_CableStatCell`、`_PendingWiring` | H3～H5 期间的 `MainWindow`/`pages.py` 装配、旧窗口测试与采集工具；独立 QML 使用共享会话 | H11（H3 消费者清单） | `artifacts/pg05/H11/zero-ref/20261217T160428Z-7b98b53e6879/` |
| `DriverMappingPage` | H3～H5 期间的 `MainWindow`/`pages.py` 装配、旧窗口测试、静态契约与采集工具；独立 QML 使用 `DriverMappingSession`，存量输入兼容保留共享 `DriverMappingPageResultState` | H11（H4 消费者清单） | `artifacts/pg05/H11/zero-ref/20261217T160428Z-7b98b53e6879/` |
| `AmplifierPage` | H3～H5 期间的 `MainWindow`/`pages.py` 装配、旧窗口测试与恢复生命周期用例；独立 QML 使用共享会话 | H11（H5 消费者清单） | `artifacts/pg05/H11/zero-ref/20261217T160428Z-7b98b53e6879/` |
| `VisualizationPage`、`HistoryResultDialog` | 历史 Widgets 页、旧对话框与旧窗口测试（H6 已删除；保留 `HistoryViewModel`、后台任务/导出服务与独立 QML 历史会话） | H6（已完成） | `artifacts/pg05/H6/analysis/20261217T051041Z-{6f5564d5a9b7,0b54f4b1659b,f9a47d892fbb,2a73efd930ac}/` |
| `WelcomePage`、`ModeChoiceButton`、`welcome_page.apply_test_mode`（再导出） | 旧欢迎装配与旧测试 | H7 | `artifacts/pg05/H7/analysis/20261217T054425Z-{db0a22e7d052,a4203e00c933,c61b703942f3,472c13db7ce3}/` |
| `InstrumentSetupPage` | 仪器配置 Widgets 页（H8a 已删除旧页与 `.ui`；保留 QML `DiscoveryHost` 与隐藏发现面板至 H8b） | H8a（已完成） | `artifacts/pg05/H8a/analysis/20261217T065920Z-{11e008ed4796,1d576cbf20fe}/` |
| `InstrumentDiscoveryPanel`、`_CardRowsLayout`、`ScanPromptCard`、`ScanWaitStack`、`InstrumentCard`、`InstrumentImage`、`quick/discovery.py` 的 `DiscoveryBinding`（再导出与代理） | 发现 Widgets 面板与已失消费者的旧卡片/扫描卡控件（H8b 已删除面板、独占布局与旧控件；保留 C 阶段 worker/流程/模型/绑定服务及 QML 发牌层至 H9a） | H8b（已完成） | `artifacts/pg05/H8b/zero-ref/20261217T085149Z-3714608b892f/`、`zero-ref-symbol/20261217T085149Z-4b4df2894cae/`、`zero-ref-binding/20261217T085149Z-1c27846bfd81/` |
| `RackOverviewPage`、`_RackBoard` | 排布 Widgets 页（H9a 已删除旧页，保留共享 `rack_layout`/`rack_paint`/`card_deal_scene` 与 QML `RackOverviewHost`） | H9a（已完成） | `artifacts/pg05/H9a/zero-ref/20261217T101416Z-7091b6165f1f/`、`zero-ref-symbol/20261217T101416Z-ae8bccc896c9/`、`zero-ref-module/20261217T101416Z-0669a537bb01/` |
| `PowerConfigurationPage`、`PowerFormSection`、`PowerSupplyCard` 及其子控件、`PowerCardMorphOverlay` | 电源 Widgets 页与展开覆盖层（H9b 已删除旧页/表单/卡片/覆盖层/墙及旧 QML 绑定；保留共享 `power_card_model`/`power_card_paint`/`power_card_morph_scene`/`power_form_state` 与 QML `PowerConfigurationHost`/`PowerCard.qml`） | H9b（已完成） | `artifacts/pg05/H9b/zero-ref/20261217T111634Z-9eb876eb21d7/`、`zero-ref-form/20261217T111634Z-ccd9c9c18662/`、`zero-ref-card/20261217T111634Z-49c358d7b4b7/`、`zero-ref-morph/20261217T111634Z-594c810eb3dc/`、`zero-ref-module/20261217T111634Z-80f07f7f7bd6/` |
| `TestConfigurationPage`、`quick/configuration_form.py` 混合宿主绑定 | 测试配置 Widgets 页 | H10 | `artifacts/pg05/H10/zero-ref/20261217T131355Z-255a9ac5781e/`、`zero-ref/20261217T131355Z-2afac36ab462/`、`artifacts/pg05/H10/execution/run-20261217T131436Z/` |
| `MainWindow`、`build_application` 混合装配、`QuickHost`、`MeasurementWorkspace`、`WorkspaceBinding`、`ConnectionDialog`、`ConfigurationSnapshotActions`、`status_panel.py` 的 `StatusPanel`/`StatusSlot`/`_StatusLine`、`pages.py` 注册工厂、`PageDefinition`、`build_pages`、`AnimatedActionButton`/`OutlineActionButton`（`action_button.py`，D-034）、H8a～H10 混合 QML 包装宿主、内部测试工厂、基线采集工具的 Widgets 装配调用 | 旧工作台、主窗口与启动/采集工具 | H11 | `artifacts/pg05/H11/zero-ref/20261217T160428Z-7b98b53e6879/`、`artifacts/pg05/H11/zero-ref/20261217T160428Z-c106dcb3d6da/` |
| `PageContext`、随退役失效的页面登记与资源声明 | 旧页面工厂最后残留 | H12 | `artifacts/pg05/H12/zero-ref/20261217T165100Z-bfcb326587a5/` |

### 再导出登记

阶段 A 完成时计划不新增兼容再导出；B1 执行后新增的临时再导出以执行记录与偏差台账为准（D-001、D-003），同样在退役前保留并由对应步骤删除。以下台账必须在后续步骤执行前与实际代码核对：

| 再导出符号 | 当前位置 | 调用方 | 移除步骤 |
| --- | --- | --- | --- |
| `apply_test_mode` | 已随 H7 删除 `presentation/qt/welcome_page.py`（含再导出）移除 | `presentation/qt/main_window.py`、`presentation/qt/quick/configuration_window.py`、`tests/integration/test_independent_configuration_wizard.py`、`tests/ui/test_welcome_page.py` 均改从 `presentation.qt.test_mode` 导入（`test_mode.apply_test_mode` 保留） | H7（已完成） |
| `MeasurementProgressHairline` | `presentation/qt/measurement_workspace.py`（指向 `quick.workspace_progress` 宿主的别名） | `presentation/qt/measurement_workspace.py` | H11 |
| `PowerChannelData`、`PowerSupplyCardData`、`CHANNEL_NAMES`、`CHANNEL_MODES`、`CHANNEL_MODE_LABELS`、`VALUE_KINDS`、`PROTECTION_KINDS`、`POWER_CARD_WIDTH`、`POWER_CARD_HEIGHT`、`POWER_CARD_RADIUS`、`_finite_non_negative`、`_power_delay` | 已随 H9b 删除 `presentation/qt/power_card.py` 移除；共享数据类/常量/私有校验仅在 `power_card_model.py`，全部调用方迁移或删除（`PowerSupplyCardData` 为保留模型符号） | `power_card_wall.py`、`power_configuration_page.py`、`tests/integration/test_main_window_flow.py`、`tests/ui/test_power_card.py`、`test_power_card_wall.py`、`test_power_configuration_page.py`、`test_quick_power_calibration_fill.py` 已迁移/删除 | H9b（已完成） |

执行中新出现的再导出必须在该步骤执行记录登记调用方与移除步骤；D7 前不得以再导出把混合模块继续留在独立闭包中。

## 计划自检

1. **步骤字段完整**：本计划共 65 个步骤（B 9、C 3、D 14、E 11、F 8、G 6、H 14）；抽查 B1、C2、D0、E1、F1、G5、H3，每个步骤均含变更类别、修改范围、执行策略、技术决定、审查判据、失败模式六项字段，变更类别取值均在枚举内。
2. **判据可执行**：每步至少一条命令判定；纯搬移另有 AST 等价或固定 DPR 渲染哈希比对；退役步骤另有零引用命令与台账；视觉步骤另有证据目录与关键矩形/关键帧比对。抽查 B1（AST + 子进程闭包）、D0（门禁负例注入）、H3（固定引用扫描 + 逐行分类台账）均可在执行时直接运行。
3. **审查预算**：与审查批次表逐项一致，分别统计——语义定点 8 个（C-2、D-0、D-4、E-1、E-2、E-3、E-4、G-1）；人工 3 个（G-4、G-5、G-6）；机械批次复核 5 个（H-1～H-5）；证据签收 3 个（F-1～F-3）。H 批次使用零引用命令、资源对称清单与台账逐行核对，不混入语义定点预算；高风险集中在 H3～H10 的删除残留，由各批零引用与资源对称判据覆盖。语义定点与人工均在默认预算内，无隐藏超额项。
4. **阶段出口可判定**：阶段 B～H 均写明出口判据（测试/门禁/闭包/证据/零引用），不存在「进度过半即进入下一阶段」的表述。
5. **删除与再导出可追溯**：H1 与 H11～H12 负责实际删除；H2～H10 的页面族步骤负责零引用前的消费者清单、行为迁移与删除责任登记，且每个 H3～H10 符号族在退役台账中有唯一最终删除步骤。H2 是退役核对步骤，不承诺具体删除，零调用方宿主由 H2 删除时补台账行，否则其最后调用方与删除步骤已登记在台账。每个再导出在「再导出登记」中列调用方与移除步骤；B1 新增的临时再导出已按 D-001、D-003 登记，并在本计划补入台账。
6. **依赖无环**：串行边为 A→B→C→D→E→F→G→H；阶段内 B5→B6→B7、D4→D5、E1→E2→E3→E4、E5/E6/E7→E8/E9→E10→E11、H1→H2→H3→H4→H5→H6→H7→H8a→H8b→H9a→H9b→H10→H11→H12；并行组之间无相互前置，依赖图无环。
7. **无未支撑符号**：文中的代码符号、文件与测试名来自当前源码与既有文档；新增模块/测试文件名是预定落点，执行时若已有等价模块则复用并登记。以下内容调研不足以固定，标注「待执行时复核」：
   - C2 的 `DiscoveryPhase` 实际转移规则与等待周期消费点。
   - E1/E2 的 `measurement_page_session.py`、`quick/measurement_session_adapter.py`、`calibration_selection.py` 的窄接口形态与落点。
   - D0 探针与基线清单的最终文件形态（以当前独立 QML 根实际导入为准）。
   - F 各页的关键矩形数量与容差以短路线图及实际采集为准。
   - G3 原生访问冲突在当前工作站可复现性；未复现时按环境差异记录，不以「不稳定」结案。
   - H12 `--widgets` 的最终语义按 H1 结果与用户确认核对。
8. **范围与判据自洽**：B1 的已知 Quick 消费者均已纳入范围；Qt-free 模块的迁移清单不含 `QSize` 实例；AST 复跑脚本给出完整命令，并强制检查定义映射完整性与内部导入；范围偏差与计划澄清有保守处理出口，不要求每个范围文件都必须改动。
9. **证据可复现**：长期验收依赖的 AST/哈希脚本、配置与基线清单有版本化位置；本地日志与证据目录不是唯一复现来源。B1～F6 的既有证据按历史记录保留；自 2026-12-15 起新增的执行、审查与复跑证据按本计划通用证据落点写入 `artifacts/`。

## 阶段完成判定与执行记录

一个步骤完成的判定为：六项字段对应的判据全部通过、子代理审查回传「通过 / 非阻断」、执行记录按模板写入、工作树无未预期改动、将本步勾选并入同一步提交（代码 + 执行记录 + 计划勾选），提交后工作树干净。阻断未解除、需裁决或上下文接近上限时按执行提示词停止，不勾选。

一个阶段完成的判定为：该阶段全部步骤已勾选，且阶段出口判据全部通过。阶段复选框在所属步骤全部完成后勾选；阶段收口审查通过后再勾选阶段复选框。

执行记录按[单步执行约定](pg05/README.md)只追加。每步记录基线提交、修改范围、影响模块与整层出口、判定、反证、证据位置与剩余差异；命令原文与结果保存在步骤证据。未授权决定、计划澄清及偏差写入主台账，步骤拆分或落点调整记录原因及后继步骤，原有验收条件不得删除。计划文档只保留计划与修订。

阶段完成后的文档同步：按各阶段出口证据更新[技术债调研报告 PG-05](技术债调研报告.md#pg-05-双前端共享内核与-widgets-退役)、[短路线图](QML视觉等价与Widgets退役短路线图.md)与[Qt Widgets 到 QML 分阶段重构计划](<Qt Widgets 到 QML 分阶段重构计划.md>)中的对应工作项状态；本计划只修订计划本身。
