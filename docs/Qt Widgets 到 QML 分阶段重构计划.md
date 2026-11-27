# Qt Widgets 到 QML 分阶段重构计划

把 PA 自动测试系统的界面逐步迁移到 Qt Quick。第一批交付是现有工作台里的 QML 阶段条，用它验证日常修改颜色、间距和动效的成本。随后用历史结果和线损仿真验证图表和交互。最后切换主窗口入口。

## 实施边界

- Python 继续持有测量、配置、运行和仪器状态。QML 用 Qt Quick Controls 与 Layouts 表达界面，接收 Python 发布的状态并提交用户意图。现有测量算法、运行快照、结果格式、归档和报表均沿用原有调用链。
- 迁移期由现有 `QMainWindow` 装配，每个试点通过 `QQuickWidget` 占据一个明确的布局区域。最终由 `QQmlApplicationEngine` 加载 `ApplicationWindow`。完整 QML 窗口进入试用后，启动器允许显式选择界面，每次启动只创建一套界面、协调器和控制器。
- QML 文件和 Python 适配器先放在 `presentation/qt/quick/`，沿用现有 `composition.py` 的装配边界。通过 `required property` 和 `setInitialProperties()` 注入 Python `QObject`。用带通知信号的 `Property` 发布状态，用 `Slot` 接收动作。通过 Qt 队列将 worker 事件送到 GUI 线程，再更新 QML 模型。少量固定条目用轻量属性，动态设备、频点和历史列表按需使用 `QAbstractListModel`。
- 以 `QtQuick.Controls.Basic` 为基底，复用现有主题中的颜色、字体、间距和圆角值。优先使用标准控件及 `Behavior`、`Transition`，首轮覆盖悬停、按压、焦点、状态确认和短切页过渡。发牌和扫光等装饰动效由实际使用需求决定。
- 每步交付一个组件、一组紧密相关的字段或一条用户动作链，目标是一个小提交。前一步完成后再进入后一步，步骤另有依赖时在正文注明。单步如需要修改两条独立业务链路，就拆开交付。每步结束记录测试结果及遗留问题。

### 调研基线

用项目的 Python 3.11.18 和 PySide6 6.11.2 做过离屏试验。`QQuickWidget` 可与 `FigureCanvasQTAgg` 同窗渲染，可通过 `setInitialProperties()` 注入 Python 对象并完成双向调用。独立 `ApplicationWindow` 可加载 `FileDialog`，Qt Graphs 单条折线可以在软件渲染下用 Python 批量换点后重绘。现场显示、真实结果规模与四图同时刷新仍需验收。`QQuickWidget` 有额外离屏渲染，且会禁用 Qt Quick 的线程化渲染循环，因此混合窗口只用于迁移期。 [QQuickWidget](https://doc.qt.io/qt-6.11/qquickwidget.html#performance-considerations) · [Qt Quick 最佳实践](https://doc.qt.io/qt-6.11/qtquick-bestpractices.html)

## 阶段一 · 交付 QML 阶段条

### 01 · 建立最小嵌入入口

- **执行策略**　增加一个可单独加载的 QML 根组件和 `QQuickWidget` 宿主测试，使用替身数据检查资源加载与错误输出。
- **技术决定**　宿主先注入初始属性，再加载 QML。通过 `statusChanged` 和 `errors()` 记录文件、行号与错误；组件资源以项目文件定位，测试从其他工作目录启动。
- **验收**　锁定环境能创建根对象，缺失资源有明确提示，默认窗口仍可正常启动。 [启动入口](../launcher.py) · [QQuickWidget](https://doc.qt.io/qt-6.11/qquickwidget.html)
- **交付记录**　[嵌入宿主](../presentation/qt/quick/host.py)按组件所在目录定位 QML，先注入初始属性再加载。离屏测试覆盖切换工作目录、缺失文件及语法错误的文件和行号；默认启动入口能打开欢迎页、创建 QML 根对象并正常关闭。

### 02 · 做出静态阶段条和导航交互

- **执行策略**　做四段按钮、选中态和禁用态。先用替身适配器测试键盘与鼠标，再替换工作台同一布局槽中的现有阶段条。
- **技术决定**　从 `MEASUREMENT_STAGES` 取得顺序和文案，使用标准 `Button`、焦点态及可访问名称。点击只提交阶段 key，实际选中由 `WorkspaceBinding` 导航结果驱动。适配器沿用现有阶段条调用面，避免扩大 `PageContext`。
- **验收**　Tab 跳过禁用项，Enter 和 Space 可激活，导航被拒绝后仍显示原阶段。无驱放时保留不可点的 02 阶段，可视化保持只读导航。 [阶段元数据](../presentation/qt/measurement_stage.py) · [工作台装配](../presentation/qt/measurement_workspace.py)
- **交付记录**　[QML 阶段条](../presentation/qt/quick/StageRail.qml)已装入原顶栏。回归覆盖鼠标、Tab / Shift+Tab 跨 Widgets 与 QML、Enter、Space、无驱放禁用项、只读可视化，以及目标页拒绝导航时保留原选中项。父窗口禁用时停止阶段条导航与动效，恢复后保留运行状态；截断的说明可通过悬停提示和无障碍描述完整读取。

### 03 · 接入运行态、主题和基础动效

- **执行策略**　接入阶段进度、结果摘要和动效开关，在同一现有窗口用项目仿真检查状态更新。做一次颜色、间距与滑动时长的调整演练。
- **技术决定**　沿用 `WorkspaceRunState` 保存跨阶段状态。页面发布带展示代次的摘要，切页只读取当前代次的已发布摘要；换运行或配置会话使旧摘要失效，同一运行重连保留摘要。动画仅作用于视觉属性，隐藏、禁用宿主或关闭动效时立即停止。Widgets 宿主随 QML 隐式尺寸变化更新最小宽度和固定高度。
- **验收**　完成、停止、失败、禁用均可区分，切换运行清除上一轮状态。改色、改间距、改时长都可在 QML 组件或主题内完成。 [工作台绑定](../presentation/qt/workspace_binding.py) · [QML 阶段条行为测试](../tests/ui/test_quick_stage_rail.py)
- **交付记录**　Windows 锁定环境通过完整离线套件（4,263 项，默认跳过 10 项）、`pyside6-qmllint`、启动器环境与配置检查及从其他工作目录启动的冒烟测试；默认跳过的慢速绘图测试已单独启用并通过。使用 `QT_SCALE_FACTOR=1.5` 的离屏和 Windows 原生窗口宿主回归均通过。同一窗口连续仿真两轮：第二轮首次切页和迟到通知均不会恢复旧摘要；主动载入历史线损结果和重新测量都能显示 `11 频点`。维护演练验证了选中底色、间距（8 → 12，宿主最小宽度 536 → 548）和滑动时长（180 → 240 ms），保留默认值。目标工作站的实际显示和持续渲染性能仍待现场验收。

## 阶段二 · 验证图表与线损完整流程

### 04 · 用历史结果决定图表实现

- **执行策略**　取一份代表性历史结果，先做一张含中文轴标签和单位的折线，再用同份数据检查四图批量更新。记录目标 Windows 机器上的点数、刷新耗时与操作响应，与当前绘图比较。
- **技术决定**　优先评估 Qt Graphs 6.11 的 `GraphsView` 与 `LineSeries`，通过 Python 批量更新。采用条件是 GPLv3 或商业许可适合项目分发，以及现场性能和关键视觉能力达标。若条件未满足，试用现有 Matplotlib 的 Agg 渲染，通过 `QQuickImageProvider` 把缓存帧交给 QML，按同一基准测量后再确定。界面与报表各自接收结果数据，报表继续走 `FigureCanvasAgg`。
- **验收**　记录点数、渲染方案及许可结论，验证坐标、中文、空数据和缩放。若两个方案都未达标，混合窗口继续使用现有图表，后续纯 QML 切换等图表问题解决。 [历史结果投影](../presentation/qt/history_view_model.py) · [现有绘图](../presentation/qt/realtime_plot.py) · [报表绘图](../analysis/visualization.py) · [Qt Graphs 许可](https://doc.qt.io/qt-6.11/qtgraphs-index.html#licenses-and-attributions)

### 05 · 接通历史结果曲线与频点浏览

- **执行策略**　在现有可视化页内先替换曲线区，复用历史结果选择入口，逐项补齐频点浏览、最新点标记和目标带。
- **技术决定**　结果和选中频点由 `HistoryViewModel` 持有。增益目标带的投影沿用现有 Python 逻辑，QML 使用曲线坐标、单位和目标范围绘制。
- **验收**　同一份线损、驱动映射和功放结果在两种绘图中数值一致。覆盖频点切换、空结果、缺少目标带和异常数据。 [可视化页](../presentation/qt/visualization_page.py) · [历史结果回归](../tests/integration/test_visualization_export.py)

### 06 · 迁移线损开始与停止控件

- **执行策略**　将线损控制区和只读状态换成 QML，先用现有接线对话框、图表和结果区接通开始、停止与错误提示。
- **技术决定**　Python 复用 `MeasurementStartFacade`、`MeasurementCommand` 和控制器；按钮从控制器状态绑定可用性。现有同步对话框暂作为 Python 回调使用，为下一步保留可单独验证的改动面。
- **验收**　仿真中可开始、取消首次确认和停止，连续点击只启动一个 worker，忙碌或无有效运行时沿用现有拒绝路径。 [线损页](../presentation/qt/cable_loss_page.py) · [测量启动入口](../presentation/qt/measurement_start_facade.py)

### 07 · 将线损接线确认改为异步

- **执行策略**　把两次接线确认换成可复用 QML 对话框，分别覆盖接受、取消、关闭及迟到回调。
- **技术决定**　把现有启动入口的前置检查与确认后的提交拆成两段。待确认意图由 Python 持有，绑定这次运行、控制器和已选校准文件事实。确认时复核身份、状态及输入，只消费一次；线损路径 2 只在对应 worker 等待继续时提交，取消走停止。
- **验收**　路径 1 完成后正确等待，确认路径 2 才继续。切换运行、重复回调或退出后到达的确认无法启动或恢复旧测量。 [启动决策](../presentation/qt/measurement_start_facade.py) · [控制器继续条件](../presentation/qt/measurement_controller.py)

### 08 · 接通线损实时曲线和结果展示

- **执行策略**　线损图复用步骤 04 的组件，接入实时数据、完成结果及归档状态。在线损仿真里检查开始、二次接线、完成和中途停止四条路径。
- **技术决定**　Python 完整累积测量点，延续约 10 Hz 的显示合批，隐藏时停止重绘，重新显示时发布当前快照。完成和停止时刷新最后一批数据，展示按现有结果及归档事件更新。
- **验收**　四条线缆曲线和最终点完整，频点与结果文件一致，停止响应和持续刷新不劣于旧版。仿真使用现有运行链路及独立数据根。 [实时绘图](../presentation/qt/realtime_plot.py) · [仿真接线测试](../tests/integration/test_simulated_run_lifecycle.py)

## 阶段三 · 扩展到测量工作台

### 09 · 迁移显式校准文件选择

- **执行策略**　先迁线损来源选择，再接入驱动映射结果选择，交付一个可复用的选择组件。
- **技术决定**　复用 `stage_result_selection.py` 的来源查询和加载路径。QML 按结果标识提交选择；Python 保留路径、摘要校验、取消语义和仿真自动回填。
- **验收**　取消或加载失败后原选择仍在，损坏结果显示原因。显式选中的文件和摘要随测量启动请求提交。 [阶段结果选择](../presentation/qt/stage_result_selection.py) · [文件选择回归](../tests/integration/test_stage_result_file_selection.py)

### 10 · 迁移驱动映射页

- **执行策略**　复用控制区、接线确认与曲线组件，只接入本页的线损输入、实时读数、表格和阶段摘要。
- **技术决定**　按原有视图投影显示输入输出功率及增益。复用 `RealtimeMeasurementBuffer` 的跟随最新与选频语义，保留控制器对命令与运行契约的校验。
- **验收**　有驱放仿真能完成测量并产出可选结果，无驱放时页面入口禁用，缺校准输入时提示一致。 [驱动映射页](../presentation/qt/driver_mapping_page.py) · [实时缓冲](../presentation/qt/realtime_buffer.py)

### 11 · 迁移功放页

- **执行策略**　复用驱动映射页的 QML 控件，补齐功放的校准输入、四图、表格和频点读数。
- **技术决定**　继续由 Python 按驱放模式决定所需校准来源。曲线、读数和归档提示都使用现有控制器事件与结果投影。
- **验收**　有驱放和无驱放仿真均能从配置运行到功放结果归档。检查过程中切频点、停止、失败和最后一批数据。 [功放页](../presentation/qt/amplifier_page.py) · [仿真链路回归](../tests/integration/test_simulated_run_lifecycle.py)

### 12 · 迁移历史结果列表

- **执行策略**　保留步骤 05 的曲线组件，先替换可视化页的历史结果列表与选择对话框。
- **技术决定**　历史列表绑定现有 `HistoryViewModel`。QML 提交结果标识，Python 负责读取、校验及发布加载结果。
- **验收**　分组与顺序、加载成功、取消和读取失败的行为与旧页一致，历史曲线随实际加载的条目更新。 [可视化页](../presentation/qt/visualization_page.py) · [历史视图模型](../presentation/qt/history_view_model.py)

### 13 · 迁移导出与报告操作

- **执行策略**　替换打开报告、另存和文件选择对话框，接到步骤 12 已加载的结果。
- **技术决定**　Python 根据结果标识调用原有导出与报告定位服务。`FileDialog` 返回的本地 URL 在适配器中转为路径，再沿用现有导出校验。
- **验收**　检查 JSON、CSV、报告副本、取消和定位归档报告。各动作只针对当前已加载结果，格式和提示与旧版一致。 [可视化与导出回归](../tests/integration/test_visualization_export.py)

### 14 · 完成工作台公共界面

- **执行策略**　把模式徽标、工作台进度线和公共日志区域移入可复用 QML 组件，最后接入简短切页过渡。
- **技术决定**　Python 统一发布导航状态和日志。进入测量页时从当前快照恢复显示，页面隐藏或销毁时解除专属订阅。测量中切页即时生效，空闲切页沿用动效开关。
- **验收**　切配置页、快速切页、切换运行和回到测量页时，摘要、进度、日志及当前页一致。后台测量可继续，页面反复打开后无重复事件。 [主窗口导航与状态面板](../presentation/qt/main_window.py) · [工作台绑定](../presentation/qt/workspace_binding.py)

## 阶段四 · 迁移配置向导

### 15 · 为两个表单提供共享编辑状态

- **执行策略**　先把测试配置与电源配置的读写适配到 Python 编辑状态，用旧 Widgets 字段作为首个调用方，验证后再逐组换 QML。
- **技术决定**　复用 `ConfigurationViewModel` 及现有配置页端口，迁移期由同一个编辑会话统一路由各字段的更新。沿用 `ConfigurationEditor` 的两页回填与回滚语义，保留 dirty、只读原因和最终化状态。
- **验收**　当前配置、旧配置和冻结运行快照都可回填，任一页应用失败可恢复整个编辑会话，设备绑定刷新两页后读数一致。 [配置视图模型](../application/configuration_view_model.py) · [配置编辑器](../presentation/qt/configuration_editor.py)

### 16 · 迁移测试参数基础字段

- **执行策略**　只替换频率、驱放模式和数值参数区。用旧配置回填再编辑，比较保存文档与校验提示。
- **技术决定**　用控件的用户编辑事件提交字段，加载与回填只更新显示。数值解析、单位和字段校验继续走现有 Python 规则。
- **验收**　无效或未输入完整的数值、切换驱放模式和回填都能正确显示，回填不会被误记为用户编辑。 [表单读取](../presentation/qt/config_form_state.py) · [配置回环测试](../tests/integration/test_config_save_roundtrip.py)

### 17 · 迁移多段功率扫描表单

- **执行策略**　替换扫描段列表、增删和点位预览，单独跑多段配置保存与回读。
- **技术决定**　段顺序、目标网格、边界重合与校验由现有 Python 规则计算。QML 行组件接收字段、点位摘要及错误信息。
- **验收**　多段顺序和边界点与旧版一致，非法空档或重叠有原有提示。 [扫描配置说明](运行配置说明.md) · [配置回环测试](../tests/integration/test_config_save_roundtrip.py)

### 18 · 迁移电源通道配置

- **执行策略**　先替换通道参数、角色和设备绑定展示，保留原上电计划编辑区域，分别验证绑定缺失与回填。
- **技术决定**　QML 接收同一配置会话中按设备及通道标识投影的参数。角色派生、绑定一致性和校验继续由 Python 处理。
- **验收**　设备重新绑定后通道信息正确刷新，非法输入、只读和待连接时的行为一致。 [电源配置页](../presentation/qt/power_configuration_page.py) · [设备配置会话](../presentation/qt/configuration_session.py)

### 19 · 迁移上电计划和漏极编辑

- **执行策略**　接入上电计划、漏极参数和校验提示，完成电源配置页的 QML 表单。
- **技术决定**　计划顺序和合法性继续用已有 Python 表单投影与应用服务。测试参数及电源片段仍由协调器合并为一份配置文档。
- **验收**　草稿可保存、完整配置可连接，计划回填、错误定位、返回再进入电源页均正确。 [配置协调器](../presentation/qt/application_coordinator.py) · [配置最终化回归](../tests/integration/test_gui_two_phase_flow.py)

### 20 · 迁移设备发现列表与绑定动作

- **执行策略**　先替换扫描结果列表及选择区，再接通扫描、停止和应用设备三个动作。用现有仿真与接线替身覆盖列表变化。
- **技术决定**　沿用扫描器工厂、扫描线程生命周期及 `ConfigurationSession` 的绑定端口。使用稳定的设备标识更新列表与勾选状态；页面退出仍通过原停机路径结束扫描。
- **验收**　扫描、取消、身份识别、绑定拒绝和写回都能复现既有行为，离开页面后迟到事件不会覆盖新状态。 [设备发现页面](../presentation/qt/instrument_setup_page.py) · [设备发现回归](../tests/integration/device_discovery/)

### 21 · 迁移仪器排布页

- **执行策略**　替换九宫格、设备卡片及继续与返回操作，接通快照载入后的排布恢复。
- **技术决定**　复用现有排布规则与 `rack_slots` 快照元数据。Qt Quick 布局承载卡片和简短反馈，排布选择通过稳定设备标识回传 Python。
- **验收**　带排布的快照可恢复，旧快照按默认顺序补位，返回设备扫描后仍能正确重建布局。 [排布规则](../presentation/qt/rack_layout.py) · [配置快照动作](../presentation/qt/configuration_snapshot_actions.py)

### 22 · 迁移欢迎页模式选择

- **执行策略**　替换欢迎页的模式卡片及基本过渡，接通现有新配置向导和返回动作，暂由现有对话框提供快照入口。
- **技术决定**　QML 提交选中的测试模式，Python 初始化配置会话并同步驱放模式。沿用既有会话复位与返回路由。
- **验收**　有驱放和无驱放都能进入对应向导，返回欢迎页再选择时阶段条和会话状态正确复位。 [欢迎页](../presentation/qt/welcome_page.py) · [主窗口](../presentation/qt/main_window.py)

### 23 · 迁移命名配置快照交互

- **执行策略**　替换快照选择与命名保存对话框，用已迁配置页接通加载和保存。
- **技术决定**　复用快照服务及当前工作配置入口。加载命名配置同步草稿与模式，保存结果分别报告工作配置和命名快照的写入状态。
- **验收**　取消保持原页，加载普通配置和 Mock 配置均进入正确状态。同名覆盖与部分成功提示一致，保存动作只写配置。 [配置快照与执行上下文](配置快照与执行上下文分离重构计划.md)

### 24 · 接通连接仪器与测量区交接

- **执行策略**　将配置向导出口接到现有协调器，检查运行冻结、连接中、成功、失败补偿和重连的界面反馈。
- **技术决定**　复用 `finalize_configuration()` 和 `commit_finalization()`。Python 在待提交运行和端口成功提交后才发布进入测量区的导航；保留正式运行与仿真共用的交接路径。
- **验收**　连接失败或取消保留配置页并补偿待提交运行；需人工清理时状态明确。仿真和正式接线替身都能交接到线损页。 [当前交接流程](../presentation/qt/main_window.py) · [两阶段连接回归](../tests/integration/test_gui_two_phase_flow.py)

## 阶段五 · 切换主窗口与发布

### 25 · 接管主窗口的退出收尾

- **执行策略**　先把 `MainWindow.closeEvent()` 的收尾提取成共享 Python 入口，在现有窗口复用原关窗用例验证，然后添加 QML `closing` 的事件接线。
- **技术决定**　需要用户确认时先拒绝本次关闭，由 Python 根据确认结果和最新运行状态继续。沿用测量线程、连接线程、待提交运行补偿、端口清理与扫描线程退出的既有次序；只有收尾成功才允许关闭。
- **验收**　确认取消、连接中关闭、测量中关闭和失败后重试保持原语义。线程超时、补偿失败、端口或扫描未清理时窗口保持打开，退出期间到达的旧对话框回调失效。 [当前关闭流程](../presentation/qt/main_window.py) · [关窗回归](../tests/ui/test_main_window.py)

### 26 · 装配完整 QML 窗口与试用入口

- **执行策略**　用已迁组件组合 QML 主窗口，先通过启动器可选入口运行。分别从欢迎页、新配置、旧快照与仿真流程进入工作台。
- **技术决定**　由 `QQmlApplicationEngine` 加载 `ApplicationWindow`，接入步骤 25 验证过的退出处理。窗口只持有导航和页面呈现。配置、运行和测量适配器由 Python 装配，跨页业务状态的寿命长于 QML 页面。
- **验收**　加载失败能定位 QML 文件与行号，窗口几何合理；加载、前进和返回都只触发对应的一次请求。 [启动器](../launcher.py) · [QML 引擎](https://doc.qt.io/qtforpython-6/PySide6/QtQml/QQmlApplicationEngine.html)

### 27 · 验证离线发布资源

- **执行策略**　从不同工作目录和离线发布目录启动 QML 入口，检查 QML 文件、图标、插件和最终选定的图表模块。
- **技术决定**　沿用项目 Python 3.11 和依赖锁定流程。随 `presentation/` 发布 QML 源文件及本地资源，使用装配入口定位资源。把 `pyside6-qmllint` 和 QML 加载测试接入门禁。
- **验收**　最小发布目录断网可用。在锁定环境运行完整离线套件及启动和配置校验。 [发布清单](../release_manifest.py) · [依赖与运行时契约](依赖与运行时契约.md) · [QML 静态检查](https://doc.qt.io/qtforpython-6/tools/pyside-qmllint.html)

### 28 · 验收目标工作站上的候选版本

- **执行策略**　在目标 Windows 工作站检查中文、DPI、文件对话框和四图刷新，再执行完整仿真。真机验收按项目既有授权与现场确认流程安排。
- **技术决定**　验证默认渲染及部署需要的软件回退方案。沿用步骤 04 的数据与测量方式，将性能与现有界面对照。发布清单继续记录真机验收状态。
- **验收**　目标机的启动、配置、测量、归档和退出均通过，记录绘图响应及现场验收结果。 [发布清单](../release_manifest.py) · [真机验收](../tests/hardware/README.md)

### 29 · 切换默认入口

- **执行策略**　候选版本验收通过后，单独提交默认入口切换，并在试用窗口内保留可显式启动的旧界面。
- **技术决定**　切换只涉及启动装配。两个入口继续读取同一套配置和结果契约，回退通过选择旧入口或上一发布版本完成。
- **验收**　默认启动进入 QML。回退入口能加载此前保存的配置和历史结果，切换提交可以独立回退。 [启动器](../launcher.py)

### 30 · 分批退役 Widgets 视图和旧动效

- **执行策略**　旧入口回退期结束后，按阶段条、单个测量页、单个配置页等小批次清理。每个页面组单独提交和回归，最后移除旧启动入口与混合装配。
- **技术决定**　保留 QML 仍调用的协调器、控制器、Qt worker 和 Agg 报表代码。用用户行为断言接替旧绘制细节断言，随每批清理更新门禁的文件登记。
- **验收**　每批通过对应回归。最终只保留 QML 前端入口，配置、运行目录和历史结果仍可读，全量发布检查通过。 [表现层边界门禁](../tests/test_presentation_boundaries.py)

## 验证口径

- 新 QML 组件用 Python 替身测加载、属性和键盘交互。仅改表现层时运行 `tools/run_tests.py --layer ui`。实际装配、仿真和跨页交接纳入 `tests/integration`，通过 `tools/run_tests.py --layer integration` 运行，保留现有模块进程隔离。
- 改到应用层、启动器、工具或 DTO/端口签名时运行 `tools/run_tests.py` 全量离线套件。发布前加跑 `launcher.py --check` 和 `launcher.py --validate-config`。上述命令都用 `D:\Anaconda\envs\Auto_test\python.exe`。
- 用同一历史结果与仿真数据验证 Widgets 和 QML 的数值、用户动作和归档结果。用目标工作站验证显示与性能。阶段一通过交互与维护成本验收后进入纵向验证；线损完成端到端验收后再扩展到其余测量页；发布和现场结果满足现有交付约定后切换默认入口。
