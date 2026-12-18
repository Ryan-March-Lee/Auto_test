# QML 视觉等价与 Widgets 退役短路线图

## 目标与基线

以历史 Widgets 混合窗口为参照（该窗口与 `--widgets` 回退已随 PG-05 H1/H11/H12 退役；当前传入 `--widgets` 仅输出退役说明并返回 2）。先让独立 QML 窗口复现相同画面和操作，再把独立窗口设为默认入口，最后分批退役旧视图。

**现状复核（2026-12-11）**：独立 QML 窗口可通过 `launcher.py --quick-preview` 启动；无参数默认仍进入混合 Widgets/QML 窗口，`--widgets` 显式选择该回退入口。QML 已有独立向导、测量工作台、历史结果和业务流程接线，但整体视觉等价、默认入口切换与 Widgets 退役尚未完成。逐页基线与验收记录显示欢迎、仪表发现、仪器排布已通过单页门槛；三个测量页主体几何已对齐，但接线浮层/中间帧未签收；电源配置、测试配置、历史结果未完成单页验收。发现页发牌、收牌和翻牌新增关键帧待归档。阶段 0 已归档九个页面的成对截图；`tools/capture_qml_widget_baseline.py` 可采集九页静态基线并提供架位和测量专用对照，较小的 `tools/qml_widget_parity.py` 仅覆盖欢迎页与发现页，两者都不自动判定像素差异。当前 QML 仍从同时承载 Widgets 页面/控件的模块导入共享实现，双端复用同一组缓冲/投影类但各自编排刷新、清空与校准选择；详细证据见文末「现状复核记录（2026-12-11）」。

**入口更新（2026-12-16，PG-05 G5，历史记录）**：`launcher.py` 无参数启动独立 QML；`--quick-preview` 仍选择同一装配，`--widgets` 保留原混合窗口作为观察期回退。该条为 G5 当时状态；后续 G6 结案、H1 结束回退与 H12 终态见下方收口更新。

**收口更新（2026-12-18，PG-05 G6、H1～H11 与 H12 实现批次）**：G6 已非阻断结案（见[阶段 G 记录](pg05/ledger/G.md)；观察时长/人工次数未达计划门槛，按用户裁决 D-225 接受差异，未虚构达标）。H1～H11 已完成（见[阶段 H 记录](pg05/ledger/H.md)）：混合 `MainWindow`、旧页面/注册表、旧 QML 包装宿主与旧采集工具已删除，独立 Qt Quick `presentation/qt/quick/configuration_window.py` 为唯一生产窗口，默认与 `--quick-preview` 启动同一装配。`--widgets` 终态为帮助/参数解析器不再展示或登记，传入时仍输出 H1 退役说明（stderr 含 `--widgets`、`已退役`、`独立 Qt Quick`）并在环境检查前返回退出码 2。H12 删除最后残留 `presentation/qt/pages.py`，核对发布清单/资源（`release_manifest.py` 18 项与实际产物一致，`presentation/qt/assets` 5 个 SVG 均有消费者，`assets/icons` 按既有文档保留）并同步三份文档。收尾验证（2026-12-18）已通过：全量离线 4,958 项（10 项既有环境跳过）、QML 发布门禁、`launcher.py --check`/`--validate-config`、证据清单复跑与计划自检均成功，台账 open 0，V-001～V-003 待核实项结案（`artifacts/pg05/final/execution/20261218T054639Z-4988fad3c437/`、`artifacts/pg05/final/checks/`）。未运行缺口保留：真实仪器、真实桌面/GPU、硬件冒烟未运行；旧 Widgets 像素/关键帧无法从当前树同输入双跑，仅可按归档提交复现。下方带日期现状复核与阶段记录保留当时入口语义，不代表当前入口。

原则：

- 先完成视觉与交互验收，再切换默认入口；默认入口稳定后再逐批删除 Widgets 视图。
- 一次只迁移和验收一个页面或明确的共享组件，保持改动可审查、问题可定位。
- 沿用现有应用服务、会话、状态投影和校验逻辑。没有明确缺口时不改业务规则、不重写控制器。
- 对应 QML 页面通过验收前，Widgets 页面继续作为视觉基准和回退路径（2026-12-18 收口时各页已按 F/G/H 记录签收，Widgets 已退役）。
- 路线图规定顺序和门槛；页面的具体差异以运行时对照为准，不预设实现细节。

## 阶段 0：建立逐页基线

用 Widgets 与 QML 的生产装配，在相同窗口尺寸、DPI、字体、配置和数据状态下，为每个页面生成成对截图。记录对应源文件、现有测试、主要交互、动效和未对照状态。至少覆盖：欢迎、仪表发现、仪器排布、电源配置、测试配置、测量工作台（线损/驱动映射/功放）、历史结果。使用内置 Mock 或固定测试数据，不连接真实仪器。

### 验收

- 有逐页基线清单，记录对照入口、截图位置、数据/状态和当前差异。
- 每页均有同条件的 Widgets/QML 截图；暂时无法单独装配的页面记录阻塞原因，不以空白截图代替。
- 记录基准提交、窗口客户区尺寸和复现步骤。可从现有工具的 1280×820 逻辑像素开始。按提交和采集批次保存到 `artifacts/parity/<提交>/<运行编号>/`，保留修改前的截图。现有工具的 QuickHost 截图用于局部定位，整页验收使用上述两个真实入口，以覆盖顶栏、浮层和实际可用空间。
- 依据基线选首个页面：优先选择差距清晰、可独立验收且不依赖未完成页面的页面；若欢迎页满足条件则从它开始，否则记录改选理由。

## 阶段 1：逐页视觉与交互闭环

建议顺序：欢迎页 → 仪表发现页 → 仪器排布页 → 电源配置页 → 测试配置页 → 测量工作台公共外壳/导航/状态 → 线损、驱动映射、功放（分别验收）→ 历史结果页。

若基线表明共享组件是多个页面差异的共同根因，可先单独修复并回归所有受影响页面；否则按上述顺序。每页按“基线截图与几何 → 静态布局 → 控件状态 → 动效 → 交互回归”推进，不把多个未验收页面打包改动。

### 单页验收

页面只有同时满足以下条件才标记完成：

- 使用固定窗口尺寸、DPI、字体、数据和状态，保留 Widgets/QML 成对截图及对照记录。
- 页面边界、主要分区、标题、关键控件和操作区对齐；关键控件矩形坐标和尺寸差不超过 2 个逻辑像素。文本、固有控件样式或抗锯齿产生的边缘像素差单独判断，不放宽整体布局容差来掩盖。
- 无未解释的缺项、遮挡、裁切、溢出、错位、颜色/字号层级或明显留白差异。有意保留的差异在记录中说明，并符合用户目标。
- 覆盖主要状态：正常/已有数据、空态，以及适用的忙碌、错误、禁用或只读状态；显示的业务事实与 Widgets 相同。
- 覆盖主要操作和前后导航；操作提交至现有业务接口，结果正确，应保留的数据不因页面隐藏或重建而丢失。
- 特有动效保留同一操作的双端短录屏或起点、中间帧、终点三组成对截图，记录触发动作、时长和取帧时刻。核对方向、先后顺序、起止位置及适用的打断/反向行为。关闭动效时立即到达最终状态且无残留中间帧。
- 对照步骤可由其他执行者复现。人工判断须有截图和差异清单支持，不能只以“看起来差不多”作为证据。
- 按改动范围运行仓库规定的 UI 或 integration 测试；QML 改动通过锁定环境 `qmllint --max-warnings 0` 和 QML 发布加载门禁。不得通过删除断言或缩小既有覆盖范围使测试通过。

每页交付记录：改动文件、对照截图、已处理差异、状态/交互覆盖、验证命令及结果、剩余差异。未满足门槛则保持未完成，继续保留 Widgets 基准。

## 阶段 2：完整路径与默认入口切换

逐页通过后，从独立 QML 窗口干净启动，完成离线 Mock 全路径：开始或载入配置、设备选择/模拟绑定、架位与电源配置、测试配置、连接替身或仿真测量、各阶段结果、历史读取、正常关闭。覆盖两种驱放模式和配置往返。

### 切换门槛

- 所有生产可达页面通过单页验收，无未解决的阻断级视觉或交互差异。
- 完整 Mock 路径及独立窗口集成测试通过；归档、历史、配置格式和退出清理行为正确。
- QML 发布门禁、`launcher.py --check`、`launcher.py --validate-config` 和全量离线测试通过。
- `launcher.py` 默认启动独立 QML；`--quick-preview` 选择同一入口（G5 当时 `--widgets` 暂作明确回退入口；后续 H1 结束回退，H12 从帮助/参数解析器移除并保留传入时的退役说明与退出码 2），并同步更新帮助文字和启动测试。
- 默认入口切换单独提交，记录恢复 Widgets 默认入口的方法。

## 阶段 3：观察期与逐批退役 Widgets

切换后保留 Widgets 回退一段实际使用观察期，记录默认 QML 入口的显示、操作和运行问题。存在阻断问题时先修复或回退，不进入清理。

观察期结束且无未解决阻断问题后，按页面分批退役：共享阶段条/进度/状态；工作台导航与测量页；历史结果页；配置向导页；最后清理混合窗口装配、QuickHost 宿主及旧入口。每批仅删除已无生产调用方、测试引用和回退用途的 Widgets 代码。

（2026-12-18 收口：观察期已按 G6 非阻断结案，逐批退役已由 H1～H11 完成，H12 完成最终边界、资源与兼容性收口；收尾验证同日通过，见上方收口更新。）

### 每批退役验收

- 搜索确认目标视图无生产装配、回退入口、动态工厂或测试依赖；发现调用方时先迁移，不直接删除。
- 删除后对应 QML 页面和完整 Mock 路径仍通过；测试改为验证 QML 生产入口和用户可观察行为，不只是移除旧断言。
- 同步更新架构边界、发布清单、启动帮助、资源声明和测试。
- 保持配置、运行目录、历史结果、报告和导出格式兼容；不删除业务协调器、运行状态、扫描/清理、图表数据或归档服务等非视图逻辑。
- 每批运行与改动范围匹配的测试；最后一批及发布前运行全量离线套件、QML 发布门禁和启动检查。

## 执行约束与汇报

- 使用仓库根 `.env` 中 `AUTO_TEST_PYTHON` 指定的解释器和 `tools/run_tests.py`；按 `AGENTS.md` 根据改动层选择 UI、integration 或全量测试。不得运行真实硬件测试。
- 视觉证据不再直接追加进 Git；按 [技术债调研报告](技术债调研报告.md) 的归档策略保留元数据和关键小图。
- 每页开始前阅读对应 Widgets/QML 实现和测试，先复现差异再修改；不能凭组件名称推断两边行为一致。
- 未经用户要求，不整理无关文件、不重写应用架构、不提前切换默认入口或删除回退代码。
- 每次汇报当前阶段/页面、通过与未通过项、截图位置、测试命令及结果、下一页面或阻塞原因。仅在证据满足门槛后更新状态。

## 阶段 0 收尾记录（2026-12-01）

> 2026-12-15 路径更新：本节及后续历史记录中已有的 `test_results/parity/` 引用指向当时的归档，保持不变。新截图/采集输出统一使用 `artifacts/parity/<提交>/<运行编号>/`；capture 工具默认输出已迁移并拒绝写入受保护数据目录。

- 九个页面均已使用 `--widgets` 与 `--quick-preview` 的生产窗口装配完成成对截图；固定客户区为 1280×820 逻辑像素，使用独立临时 fixture、模拟扫描和 bundled Mock，不连接真实仪器。
- 静态基线在两个前端显示前关闭动效，保留真实的 QML 动效开关；采集器对窗口条件、页面业务状态和截图哈希执行双端校验，失败采集目录自动清理。
- 最终可交接证据归档于 `docs/qml-widget-baseline/phase-0-final/`；本地复现输出使用 `test_results/parity/<commit>/`。归档包含 18 张截图、`baseline.json`、`README.md` 和 `sha256.json`。
- `baseline.json` 记录源文件/fixture SHA-256、采集时工作树状态、窗口/DPI/DPR/字体/Qt 条件、逐页业务状态和未对照项。归档时没有页面被标记为阶段 1 视觉通过。
- `test_results/parity/` 被定义为独立的视觉证据子树；仿真目录快照只忽略该顶层子树，业务结果目录及 `runs/` 仍严格保护。新增回归已证明 parity 证据不会污染测试，而写入 `test_results/cable_loss/` 等业务目录仍会被检测。
- 确定欢迎页为阶段 1 的首个页面；保留默认入口、Widgets 回退入口和生产业务规则。
- 最终验证：仿真目录守卫用例 19 项通过；`tools/run_tests.py --layer ui` 通过（1354 tests）；`tools/run_tests.py` 在 `test_results/parity/<commit>/stage-0-final` 存在时通过（2521 tests，10 skipped）；`launcher.py --check` 和 `launcher.py --validate-config` 均通过。配置校验仅报告现有模拟绑定警告。
- 测试日志：`C:\Users\dell\OneDrive\opencode\phase0-test-staging\phase0-ui-final-release.log`、`phase0-offline-final-release.log`、`phase0-launcher-check-release.log`、`phase0-config-validation-release.log`、`phase0-sim-final.log`。

## 阶段 1 · 欢迎页（2026-12-01）

- [欢迎页验收记录](qml-widget-baseline/phase-1-welcome/README.md)：包含生产窗口整页截图、关键矩形、双端动效关键帧、控件与导航状态、复现命令和验证记录。
- 欢迎页通过固定条件下的单页对照：QML 隐藏额外悬浮动效开关，1280×820 下六项关键矩形与 Widgets 一致。后续待验收页面为仪表发现页；整个阶段 1 尚未完成。
- 全量离线测试 4,404 项通过、10 项跳过；锁定 `qmllint --max-warnings 0`、QML 发布隔离加载门禁和启动检查均通过。

## 阶段 1 · 仪表发现页（2026-12-01）

- [仪表发现页验收记录](qml-widget-baseline/phase-1-discovery/README.md)：包含生产窗口整页截图、十二项关键矩形、五态覆盖、等待牌堆与“查找设备”卡片的双端关键帧、交互回归、复现命令与剩余差异。
- 通过固定条件下的单页对照：1280×820 下结果区、五张卡片、动作行、全选/下一步/返回、查找设备卡片、等待牌堆舞台、扫描网段/扫描方式十二项矩形与 Widgets 全部一致（最大差 0）。等待牌堆与“查找设备”卡片的绘制改为与 Widgets 共用同一份实现与时间轴，冻结同帧后最大差 2 级。
- 处理的主要差异：卡片正文行位与仪器图、未选中去色、动作胶囊圆角填充、描边胶囊外沿、全选半像素、等待牌堆扇形、扫描状态行与空态文案及颜色、查找卡片投影下沿、返回按钮宽度与位置、输入框与下拉框文字起笔列。
- 有意保留：右上角悬浮动效开关（QML 有、Widgets 无）；等待牌堆旋转边缘与卡片抗锯齿的逐像素差。
- `tools/run_tests.py --layer ui` 通过（1,358 项，含新增 `tests/ui/test_quick_wait_deck.py`）；`--layer integration` 通过；全量离线套件 `tools/run_tests.py` 除上游 `6b7213a` 引入的 1 项既有失败（`test_main_window_flow` 的 `test_rebinding_power_supplies_keeps_unsaved_power_edits`，在纯 `origin/main` 上同样可复现，与本页无关）外全部通过；锁定 `qmllint --max-warnings 0` 与 QML 发布隔离加载门禁通过；`launcher.py --check` 与 `--validate-config` 通过（仅报告既有模拟绑定警告）。下一页面为仪器排布页；整个阶段 1 尚未完成。

## 阶段 1 · 线损、驱动映射、功放（2026-12-02）

- [线损](qml-widget-baseline/phase-1-cable-loss/README.md)、[驱动映射](qml-widget-baseline/phase-1-driver-mapping/README.md)、[功放](qml-widget-baseline/phase-1-amplifier/README.md) 各自记录生产窗口的状态截图、主体几何、交互回归及动效，功放覆盖有驱放和无驱放。每个状态量取 26 项矩形，三页最大差均为 1 个逻辑像素，控制按钮状态一致。
- 锁定 QML 门禁、启动检查和独立 QML 测量集成通过。全量离线与补跑合计有两项电源配置失败，均在干净基准 `e1be8c4` 上复现。复现流程、验证命令及本轮剩余差异见 [测量页对照说明](qml-widget-baseline/phase-1-measurement.md)。
- 三页主画面达到量测门槛。接线弹窗仍采用各自的模态呈现，读数与切页中帧存在渲染时序差。逐页记录保留这些差异，**三页尚未按单页门槛签收**，待办见[分阶段重构计划](Qt Widgets 到 QML 分阶段重构计划.md) G4。
- 2026-12-07 复跑：全量离线 4,740 项通过、10 项跳过，先前记录的两项电源配置失败已按新规则修复。

## 阶段 1 · 发现页发牌与电源展开动效（2026-12-02）

本轮只补齐“查找设备”后的开扇/发牌与电源排布确认后的卡片展开，不改业务规则、静态版面或默认入口；`--widgets` 仍是视觉基准。

- **发现页**：扫描结论不再一回来就替换牌堆，而是先挂起，等等待牌堆完整走完一轮（`WAIT_CYCLE_MS`）后才落位；发牌从牌堆中心出发，延迟 70ms 逐张起飞、320ms 落定，停 140ms 后逐张翻面（260ms / 105ms 间隔），翻到哪张才显示哪张真实卡片。实现由 `DealScene` 统一绘制，QML 的 `CardDealPainted` 与 Widgets 的 `CardDealAnimation` 读同一份弧线、缩放、角度、翻面与牌背粒子；按“返回”时先全部翻回背面，再沿同一条弧线飞回牌堆，收牌期间“查找设备”卡面与页头文字隐藏到全部落回。
- **电源配置**：卡片展开改用真实通道卡面，不再画白底占位矩形。`paint_power_card_morph` 由 Widgets 覆盖层与 QML 的 `PowerCardMorphPainted` 共用：前 60% 格位淡出、真实卡片从排布格位拉开到卡片墙格位，后 40% 画布底色淡出。QML 侧根据 `powerForm.devices` 的通道事实用 `render_power_card` 渲染动画卡面，落位后的真实卡片与动画末帧一致。
- **其它**：从排布页返回发现页时不重播发牌；发牌/翻牌期间动作行、状态行与卡片交互与 Widgets 一样暂不可用；动效关闭、页面隐藏或离开时立即落到终态，不留中间帧。

验证：

- `tools/run_tests.py --layer ui` 通过（1,359 项）；`tools/run_tests.py --layer integration` 全部模块通过（电源重绑用例原先随上游 `6b7213a` 的整批替换规则失败，断言已按新规则改写）。
- `tests/integration/test_independent_configuration_wizard.py` 45 项通过，新增 `test_discovery_waits_for_one_wait_cycle_then_deals_cards` 覆盖“挂起 → 一轮牌堆 → 发牌 → 返回收牌”；`test_power_card_morph_uses_rack_and_form_rectangles_and_back_is_static` 增加真实卡面展开层的可见性与进度校验。`tests/integration/test_quick_configuration_wizard.py` 全部通过（其中 `test_unbound_supply_can_be_removed_from_the_plan_in_qml` 已按整批替换规则改写为 `test_unbound_supply_leaves_the_card_wall_but_stays_in_the_plan_in_qml`）。
- 锁定 `qmllint --max-warnings 0` 通过（新增类型已登记到 `ParityCard/paritycard.qmltypes`）；`launcher.py --check` 与 `--validate-config` 通过（仅报告既有模拟绑定警告）。
- 动效关键帧截图保存在 `C:\Users\dell\OneDrive\opencode\animation-check\`（Widgets/QML 各 300/800/1500ms 发牌帧，及 180/300/460ms 电源展开帧），发牌帧的落点、翻面顺序与牌背画面一致。

剩余差异与未完成项：

- 发现页尚未把本轮逐帧截图归档进 `docs/qml-widget-baseline/phase-1-discovery/`；现有归档仍是静态与本轮之前的动效证据。归档待办见[分阶段重构计划](Qt Widgets 到 QML 分阶段重构计划.md) G5。
- ~~发现 → 排布的卡片飞行仍使用通用卡片占位~~ 已由 `ed16bd8` 解决：`RackCardFlightPainted::_build_items` 按每张卡片的真实数据渲染卡面（`render_card_front`），电源卡沿用 `paint_power_card_morph`。
- 电源展开的 QML 卡面按 `powerForm.devices` 重绘，字体抗锯齿与真实卡片可能有逐像素差；配置页仍未按阶段 1 单页门槛标记通过。

## 阶段 1 · 配置页动效（2026-12-02）

本轮只处理配置流程的动效，不改业务规则、页面静态几何或默认入口；`--widgets` 仍是视觉基准。

- **仪器排布**：入场改为与 Widgets 同一条 700ms / OutCubic 时间轴：托盘、九宫格、箭头与链路整体自下向上落位，电源卡与左右仪器卡在入场期间隐藏，由配置窗口的卡片覆盖层带入；标题行等卡片完全停下后再以 160ms / OutCubic 淡入。入场期间电源卡、“上一步/下一步”和格位点击与 Widgets 一样不可用；隐藏/恢复窗口不重播入场。点“下一步”先以 260ms / OutCubic 淡出除电源卡片外的页头、动作行与链路，再切页播放电源卡片展开。
- **电源配置**：卡片展开改为 520ms / InOutCubic，展开期间真实卡片墙隐藏，覆盖层落位后才显示；标题与底部导航随后以 180ms / OutCubic 淡入，期间导航禁用。“上一步”按 Widgets 直接回排布页，不再反向播放卡片展开；从排布页返回时也不会重播入场。
- **电源卡内部**：角色滚筒按连续档位向上滚动（OFF → DUT → Driver → OFF 时 2 继续到 3 再回到 0），700ms / OutExpo，邻档同步缩放、减淡并保留循环副本；程序化回填与上电计划同步直接落位，不播滚动。`Cal.` 改由单一 0–1 进度驱动（240ms / OutCubic）：填充渐变、描边、文字色、外圈辉光和中段轻微脉冲同源，按下时再收 0.97；外部回填直接到终态。滚筒与 `Cal.` 的悬停/按下状态、保护勾选悬停描边同步补齐。
- **卡片覆盖层**：排布 ↔ 发现沿用 700ms 卡片飞行；排布 → 电源使用电源展开的 520ms / InOutCubic 与画布遮罩；去掉了 Widgets 没有的卡片旋转和逐卡错峰，恢复窗口缩放/关闭动效时统一立即收尾。电源 → 排布不再播放 Widgets 没有的反向展开。

验证：

- 新增 `tests/integration/test_quick_configuration_wizard.py::QuickWizardTests::test_power_card_reel_wraps_upward_and_calibration_uses_oriented_progress`，在 100ms 中帧与 700/240ms 终态上核对滚筒向上换圈和 `Cal.` 单进度；排布页交互用例改为等待入场结束后再拖动，覆盖 Widgets 的过渡门禁。
- `tools/run_tests.py --layer ui` 通过（1,359 项）；`tools/run_tests.py --layer integration` 全部模块通过。记录期间的两条失败（`test_main_window_flow.py::test_rebinding_power_supplies_keeps_unsaved_power_edits` 抛 `KeyError: 'DP8B1519'`、`test_quick_configuration_wizard.py::test_unbound_supply_can_be_removed_from_the_plan_in_qml` 找不到 `DP8B1519_CH2_role`）来自上游 `6b7213a` 的整批替换规则与旧断言冲突，已按新规则改写断言。
- 锁定 `qmllint --max-warnings 0` 通过；静态复核截图保存在 `C:\Users\dell\OneDrive\opencode\config-animation-check\`（rack/power 各一对），只用于确认本轮没有改动静止画面。

剩余差异与未完成项：

- 排布页“上一步”仍由通用卡片覆盖层带回发现页，中间示意图没有单独播放下滑反向帧；这是与 Widgets 反向动画最明显的剩余差异。
- 覆盖层卡片在电源展开时使用真实通道卡面（`paint_power_card_morph`），但字体抗锯齿仍可能有逐像素差。
- 本轮没有归档配置页的逐帧双端截图，**电源配置页与测试配置页均尚未按阶段 1 单页门槛通过**，待办见[分阶段重构计划](Qt Widgets 到 QML 分阶段重构计划.md) G1、G2。

## 阶段 1 · 仪器排布页（2026-12-03）

- [仪器排布页对照记录](qml-widget-baseline/phase-1-rack/README.md)：已归档 40 张双端整页截图，覆盖未排布、部分排布、全部排布、无驱放、加载 Mock 快照，以及入场、返回和去电源配置前的淡出。五种静态状态各量取 21–23 个关键矩形，最大差均为 0 逻辑像素。
- 已对齐侧卡地址、格位/电源卡绘制和静止操作区；发现页与排布页之间改用真实卡面，返回时九宫格与链路同步向下滑。点选/键盘、只读保护及开启时可关闭动效的入口继续保留；抗锯齿等剩余差异见单页记录。
- 排布页视觉与定向回归已验证。原先阻断全量离线的电源重绑定断言已按新规则改写（`af5b9f5`），2026-12-07 复跑全量离线 4,740 项通过、10 项跳过，`launcher.py --check` 与 `--validate-config` 通过。阶段 1 保持进行中，下一单页为电源配置页；默认入口与 Widgets 回退不变。

## 现状复核记录（2026-12-11）

**共享实现依赖**

- `presentation/qt/quick/discovery_session.py`、`quick/discovery.py` 仍从 `instrument_discovery_panel.py` 导入 `DiscoveryWorker`、状态/枚举和卡片辅助逻辑。
- `presentation/qt/quick/power_form.py`、`quick/power_edit_session.py`、`quick/card_paint_types.py`、`quick/theme.py` 仍从 `power_card.py` 导入数据模型、常量和绘制函数。
- 阶段 A 已把测量控制台检查/文案、结果来源与快照时间、接线图构建/尺寸、测试配置字段/范围、电源计划状态和工作台模式文案迁到不依赖页面宿主的共享模块；剩余跨视图依赖见[技术债调研报告 PG-05](技术债调研报告.md#pg-05-双前端共享内核与-widgets-退役)。
- `quick/card_paint_types.py` 还从 `rack_overview_page.py`、`scan_card.py`、`card_deal_animation.py` 导入绘制辅助；`quick/mode_button_item.py` 从 `welcome_page.py` 导入按钮绘制。部分导入名是私有符号（如 `_RackBoard`、`_draw_pixmap`、`_render_wait_sprites`、`_POINT_SIZE`），说明 QML 依赖 Widgets 内部实现，而非稳定共享接口。
- 上述模块把共享模型/绘制与 Widgets 控件或页面放在同一文件。删除 Widgets 视图前必须先迁出共享部分；目前只有 `card_assets.py` 等少数模块接近纯共享实现，尚未形成独立可复用内核。

**会话状态**

- Quick `measurement_session.py` 与 Widgets `cable_loss_page.py` 各自管理启动待确认/提交和启动事件暂存。
- Widgets 驱动映射/功放页与 Quick 校准会话分别保存校准结果选择。
- 双端复用 `RealtimeMeasurementBuffer`、`CableLossProjection` 等同一组实现，但各自持有实例并独立编排刷新、清空与归档收尾，尚未共享页面会话状态机。

**基线与工具**

- 阶段 0 已归档九个页面的成对截图；`tools/capture_qml_widget_baseline.py` 可采集九页静态基线，并提供架位和测量专用对照模式。
- `tools/qml_widget_parity.py` 仅提供欢迎页与发现页快捷采集。
- 两个工具只采集截图、几何与状态条件，不自动判定像素差异；阶段 0 基线或局部单页通过均不替代阶段 1 尚未签收的门槛。
- 逐页签收状态与执行顺序见[技术债调研报告 PG-05](技术债调研报告.md) 和[分阶段重构计划](Qt Widgets 到 QML 分阶段重构计划.md)。
