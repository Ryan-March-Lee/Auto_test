# 阶段 1 · 功放测试

生产窗口采集以 `0b4206a07f3d2af4a2629de605a628631407fd97` + 本次 F8 证据工具改动的工作树为基准。两端均为 1280×820 逻辑像素、96 DPI、DPR 1、Microsoft YaHei UI 9.5 pt、Qt 6.11.2，使用同一份 bundled Mock、同一份固定线损校准结果（`20261117T060245Z_9b2e7d10.json`）和固定驱动映射结果（`20261117T060600Z_5c1d9e42.json`），两组固定实时样本（1.0 / 2.0 GHz，带 1 dB 压缩元数据）。[采集元数据](baseline.json) · [截图哈希](sha256.json) · [几何明细](geometry.json)

> 归档时由本页记录改写 `baseline.json` 的 `data_state`、`observed_differences`、`not_compared`、`baseline_status`、源文件与测试清单，并移除通用的 `next_page`。工具重新采集会回退成通用 phase-0 文案；复采成对证据后须按本页记录重写同一组字段，否则归档文本与实测不符。源码与夹具摘要、截图哈希由工具生成，不手改。

有驱放（本目录）：

| 状态 | Widgets | 独立 QML |
| --- | --- | --- |
| 空态，两种校准输入待选择 | [截图](amplifier-widgets.png) | [截图](amplifier-qml.png) |
| 校准输入已选择 | [截图](amplifier-selected-widgets.png) | [截图](amplifier-selected-qml.png) |
| 正在测量 | [截图](amplifier-running-widgets.png) | [截图](amplifier-running-qml.png) |
| 正在停止 | [截图](amplifier-stopping-widgets.png) | [截图](amplifier-stopping-qml.png) |
| 已停止（保留部分数据） | [截图](amplifier-stopped-widgets.png) | [截图](amplifier-stopped-qml.png) |
| 测量完成（归档终态） | [截图](amplifier-completed-widgets.png) | [截图](amplifier-completed-qml.png) |
| 失败并保留部分数据 | [截图](amplifier-failed-widgets.png) | [截图](amplifier-failed-qml.png) |
| 切回页面（保留数据与目标带） | [截图](amplifier-revisited-widgets.png) | [截图](amplifier-revisited-qml.png) |
| 查看接线图 | [对话框客户区](amplifier-wiring-widgets.png) | [工作台浮层](amplifier-wiring-qml.png) |
| 关闭动效 | [截图](amplifier-motion-disabled-widgets.png) | [截图](amplifier-motion-disabled-qml.png) |

无驱放（同一组状态与证据保存在 [no-driver/](no-driver/) 目录）：

| 状态 | Widgets | 独立 QML |
| --- | --- | --- |
| 空态，只待线损校准 | [截图](no-driver/amplifier-widgets.png) | [截图](no-driver/amplifier-qml.png) |
| 校准输入已选择 | [截图](no-driver/amplifier-selected-widgets.png) | [截图](no-driver/amplifier-selected-qml.png) |
| 正在测量 | [截图](no-driver/amplifier-running-widgets.png) | [截图](no-driver/amplifier-running-qml.png) |
| 正在停止 / 已停止 | [截图](no-driver/amplifier-stopping-widgets.png) / [截图](no-driver/amplifier-stopped-widgets.png) | [截图](no-driver/amplifier-stopping-qml.png) / [截图](no-driver/amplifier-stopped-qml.png) |
| 测量完成（归档终态） | [截图](no-driver/amplifier-completed-widgets.png) | [截图](no-driver/amplifier-completed-qml.png) |
| 失败并保留部分数据 | [截图](no-driver/amplifier-failed-widgets.png) | [截图](no-driver/amplifier-failed-qml.png) |
| 切回页面 | [截图](no-driver/amplifier-revisited-widgets.png) | [截图](no-driver/amplifier-revisited-qml.png) |
| 查看接线图 | [对话框客户区](no-driver/amplifier-wiring-widgets.png) | [工作台浮层](no-driver/amplifier-wiring-qml.png) |

## 关键矩形与业务事实

- 有驱放与无驱放各测 8 个状态（空态、校准选择、运行、正在停止、已停止、完成、失败、切回），每态 26 项主体矩形，最大差 1 个逻辑像素，无超差项（`geometry.json`）。唯一差异来源仍是左侧运行控制台在 QML 里高 1 px（208 → 209），其下控制面、状态行与四个动作按钮整体下移 1 px；与 F6/F7 同一共享残差，在 2 px 容差内。
- 读数：空态与校准选择态两端同为 `—`；运行、停止、完成、失败与切回五态同为 `2.0 GHz / 输出功率 21.2 dBm / 增益 21.2 dB / 效率 5.2 % / DC功耗 12.00 W`，浏览状态 `browsing=false`。读数条显示输出功率、增益、效率和 DC 功耗；输入功率只保留在 QML 折叠明细表与 Widgets 结果表。
- 目标带：样本带 1 dB 压缩元数据，共享 `AmplifierResults` 按实时点计算压缩目标带，两端读到同一份只读视图 `[panel 1, 11.1–11.3 dB, 「1db 压缩目标」]`（空态/校准选择态为空）。Widgets 图表按 E10 既定事实不绘制目标带，QML 绘制；目标带来源只有实时点这一处，不与归档来源混用。
- 驱放模式与校准来源取自共享会话：有驱放 `driverMode=true`，“加载数据”tooltip 同时列出线损与驱动映射两份来源；无驱放 `driverMode=false`、只列出线损来源。`selected` 状态的 tooltip、读数与目标带逐字相同。
- 控制面事实：空态/校准选择/停止后/完成/失败/切回同为「等待测量 / 可开始 / 可加载」；运行中「测量进行中 / 可停止」；正在停止「正在停止测量 / 三个动作均不可用」。两端逐状态相同。
- 已登记的状态行措辞例外只有两处（`statusMessageExceptions`）：校准选择（Widgets「已选择主功放线损测量结果：<文件>（测量时间：<ISO>）」/ QML「已选择主功放测量的校准输入：<文件>（<ISO>）」）与失败末条（Widgets「错误: …」/ QML「测量：…」）。来源文件、测量时间、归档错误摘要及其余日志逐条相同。

## 停止与归档终态

- 正在停止与已停止：控制面文案与三个动作可用性逐项相同，曲线、读数与目标带保留；已停止时两端归档提示同为「主功放测试已停止：本次未归档结果 / 停止原因：用户停止主功放测量；阶段结果已清理，未生成交付产物。」（warning）。
- 归档终态（完成）保留读数、四面板曲线与压缩目标带；失败态保留部分数据并给出同一条「[归档错误] 主功放测试异常：本次未归档结果：失败原因：Mock: fixture interrupted。请处理异常后重新测量。」（error）。本次采集只模拟终止提示，不伪造正式归档结果；真实归档、退出与清理由集成用例覆盖。

## 恢复中（`RecoveryProgressWindow`）

- 两端主机共用同一个 `presentation/qt/recovery_progress.py` 恢复窗与 `quick/RecoveryProgressWindow.qml`：Widgets 页面与独立 QML `AmplifierSession` 各持一个实例，窗口内容相同。
- 关键矩形：窗口 480×192（`reconnecting`，不确定进度）与 480×244（`scanning`/`verifying`/`stopping`/`resent`）与 480×218（`recovered`，窗口隐藏）在两端完全相同（Δ0）；阶段、重连次数、进度数值与消息逐项相同（`geometry.json` 的 `recovery`）。
- 生命周期协议逐项覆盖：`reconnecting → scanning → verifying`；状态进入 `STOPPING` 时同一窗口改显「正在停止测量」、「停止重连」变「正在停止…」且禁用；`recovered` 清空并隐藏；迟到事件（`run_id` 不属于当前运行）被忽略、窗口保持隐藏；窗口 `close()` 被 `onClosing` 拒绝、保持可见；同一窗口在运行态重新收到事件后恢复显示。`staleIgnored` 与 `closeRejected` 两端均为 true。
- 恢复窗截图：[重连](amplifier-recovery-reconnecting-widgets.png) · [搜索](amplifier-recovery-scanning-qml.png) · [复核](amplifier-recovery-verifying-widgets.png) · [停止](amplifier-recovery-stopping-qml.png) · [恢复完成](amplifier-recovery-recovered-widgets.png) · [重开](amplifier-recovery-resent-qml.png)（两端成对文件同名）。`recovered` 截图是隐藏后抓取的窗口（480×244，保留隐藏前的最后绘制），与 `geometry.json` 中该态的 480×218 不同源；可见性以 facts 的 `visible=false` 为准。
- 真实硬件断线重连未运行（计划未要求）；恢复窗用合成 `RecoveryProgressEvent` 覆盖协议，真实屏幕模态父窗口与焦点未对照。

## 查看接线图与启动确认（已接受差异）

- 双端按钮语义比较：Widgets 查看态仍是与启动确认共用的单图对话框——标题「连接说明」、`confirmation=true`、动作「取消 / 我已正确连接」；QML 查看态是只读浮层——标题「主功放测量连接图」、`confirmation=false`、唯一主操作「关闭」。图的内容与尺寸相同（920×280，Δ0）。
- 本步接受这一差异：F5/F7 已把查看与确认拆开，功放页 Widgets 侧仍是合并实现，改动它超出 F8 的修改范围。`amplifier` 因此不加入 `VIEW_SEMANTICS_SIGNED_STAGES`，采集只记录接线事实、不作失败条件；语义差异写入本页，采集命令 `--page amplifier` 可用。
- 启动确认仍是独立操作：开始测量走确认回调，查看动作不进入启动会话。

## 切页与读数动效

- 从线损进入功放页 220 ms 从 `x=+10` 淡入。取帧目标 0、110、400 ms；有驱放 Widgets 实际 0、125、422 ms，QML 16、125、407 ms，中间帧不透明度 0.829 / 0.803、偏移 1.71 / 1.97；无驱放 Widgets 0、109、406 ms，QML 16、109、422 ms，中间帧不透明度 0.834 / 0.725、偏移 1.66 / 2.75。起点两端都是 `x=+10`、不透明度 0，终点归零到 1；反向打断后重新从 `x=+10` 进入；关闭动效直接落在 `x=0`、不透明度 1。[首帧](amplifier-reveal-000-widgets.png) · [中间帧](amplifier-reveal-110-widgets.png) · [终帧](amplifier-reveal-400-widgets.png)（QML 同名）
- 上一频点触发 180 ms 读数淡入，取帧目标 0、90、400 ms；有驱放 Widgets 实际 0、93、422 ms，QML 0、94、406 ms，中间帧不透明度 0.9055 / 0.8493；无驱放 Widgets 0、109、391 ms，QML 0、94、407 ms，中间帧 0.9107 / 0.9055。起点不透明度 0.55，终点 1，三帧读数事实逐项相同。[首帧](amplifier-readout-000-qml.png) · [中间帧](amplifier-readout-090-qml.png) · [终帧](amplifier-readout-400-qml.png)（Widgets 同名）

## 复采一致性

同一工作树、同一条件复采一次（有驱放两次采集：归档一次 + 复采一次），72 张 PNG 中 65 张逐字节相同；7 张不同——两张基准截图的状态行运行标识尾段（两端各自的随机运行编号）、读数淡入的中间/终帧文字栅格、切页中间帧取样相位、恢复窗 `reconnecting` 的不确定进度条相位。两次的 8 个状态矩形、业务事实、恢复窗事实与全部 flag 完全一致。

## 剩余差异与盲区

- 左侧运行控制台在 QML 里高 1 个逻辑像素（与 F6/F7 同一共享残差），使控制面、状态行与动作行整体下移 1 px；在 2 px 容差内，本步未改共享左栏。
- 文字与图标抗锯齿、字重栅格：静态整窗逐像素最大差集中在状态行、读数与图表刻度文字；布局矩形不因此移动。
- QML 绘制压缩目标带、Widgets 不绘制（E10 既定事实）；目标带事实由共享结果单一来源计算。
- 查看接线图的原生/浮层差异（已接受差异）与状态行措辞例外见上；原生窗口外框/标题栏与 QML 浮层边框、阴影不同。
- 状态行尾段显示本次运行的随机标识，两端、各次采集都不相同；截图逐像素比较时该区域不参与结论。
- 未对照：真实屏幕 DPR≠1、其它窗口尺寸、真实 GPU 渲染、真实仪器与真实硬件断线重连；真实归档结果（正式 `ArchivalOutcome`）与归档补生成提示条；原生对话框外框与系统级窗口激活；非 2 频点的长列表与胶片条裁切。
- 旧的「修改前空态」一对截图取自测量页重写前的更早基线，无法在当前生产入口复现；本步换成本次采集的成对证据，历史版本保留在 Git 历史中。

## 单页门槛核对（[短路线图](../../QML视觉等价与Widgets退役短路线图.md#单页验收)）

- [x] 固定窗口尺寸、DPI、字体、数据与状态，保留成对截图与对照记录：见上表、`baseline.json` 的 `capture_conditions`/`fixture_digests_sha256` 与 `geometry.json`。
- [x] 页面边界、分区、标题、关键控件与操作区对齐，关键矩形差 ≤ 2 个逻辑像素：两种驱放各 8 态 × 26 项，最大 1 px，无超差。
- [x] 无未解释的缺项、遮挡、裁切、溢出、错位、颜色/字号层级或明显留白差异；有意保留差异逐条说明：见「剩余差异与盲区」。
- [x] 覆盖主要状态，且显示的业务事实与 Widgets 相同：空态、校准选择、运行、停止、完成、失败、切回；读数、驱放模式、校准来源、目标带逐项相同。
- [x] 覆盖主要操作与前后导航，提交经既有接口、数据不被页隐藏或重建丢失：加载校准、开始/停止/完成/失败、查看接线图、三测量页往返（`amplifier-revisited` 与接线层用例）。
- [x] 特有动效保留同一操作的起点、中间帧、终点三组成对截图，记录触发动作、时长与取帧时刻，并覆盖打断/反向与关闭动效终态：切页 0/110/400 ms、读数淡入 0/90/400 ms、反向重入与关闭动效见「切页与读数动效」。
- [x] 对照步骤可由其他执行者复现：固定 fixture、源码摘要、截图哈希与命令见下文；同条件复采 65/72 逐字节相同，矩形/事实/flag 一致。
- [x] 按改动范围运行 UI/integration 测试，QML 通过锁定 `qmllint --max-warnings 0` 与发布加载门禁：最终全量与接线层结果已随 PG-05 收尾归档；本目录保留采集元数据与几何明细。

## 验证与复现

```powershell
$python = ((Get-Content .env | Where-Object { $_ -match '^AUTO_TEST_PYTHON=' } | Select-Object -First 1) -replace '^AUTO_TEST_PYTHON=', '').Trim().Trim('"').Trim("'")
& $python tools/capture_qml_widget_baseline.py --page amplifier --measurement-parity
& $python tools/capture_qml_widget_baseline.py --page amplifier --measurement-parity --no-driver
& $python -m unittest tests.ui.test_amplifier_page tests.integration.test_amplifier_recovery_progress -v
```

采集工具报告唯一的 `artifacts/parity/<commit>/<run-id>/` 目录；`geometry.json` 汇总 8 个状态的矩形差、业务事实、读数淡入/切页关键帧、恢复窗事实与接线查看语义，任一已门禁 flag 不成立、矩形超差或恢复窗事实不等即非零退出并删除输出；查看接线语义只对已签收阶段（线损、驱动映射）作为门禁，功放页按已接受差异只记录事实。本次采集数据见本目录 `baseline.json`/`geometry.json`/`sha256.json`。

共享改动、复现及三测量页的公共细节见 [测量页对照说明](../phase-1-measurement.md)。
