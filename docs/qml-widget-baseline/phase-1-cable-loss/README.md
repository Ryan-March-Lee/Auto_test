# 阶段 1 · 线损测量（F6 签收）

本目录在 F6 重新采集了成对截图：生产窗口以 `33aff143111049cb8ce61b11a0b3456a0ed80f3d`（F5 收口提交）为基准，使用 1280×820 逻辑像素客户区、96 DPI、DPR 1、Microsoft YaHei UI 9.5 pt、Qt 6.11.2 和软件渲染。Widgets 与独立 QML 分进程、使用隔离的 Mock 数据根，不连接真实仪器。页面静态截图在进入页面后等待首帧落定（360 ms）再抓取；两次独立采集的空态除状态行运行编号外逐像素一致。[采集元数据](baseline.json) · [截图哈希](sha256.json)（76 个 PNG）· [几何与读数明细](geometry.json)

```powershell
& $python tools/capture_qml_widget_baseline.py --page cable_loss --measurement-parity --output test_results/parity/<commit>/cable-loss
```

## 状态覆盖与成对截图

| 状态 | Widgets | 独立 QML |
| --- | --- | --- |
| 修改前空态（更早一次采集，保留） | [截图](cable_loss-before-widgets.png) | [截图](cable_loss-before-qml.png) |
| 空态 | [截图](cable_loss-widgets.png) | [截图](cable_loss-qml.png) |
| 结果加载（11 个频点） | [截图](cable_loss-loaded-widgets.png) | [截图](cable_loss-loaded-qml.png) |
| 开始（已进入运行态、尚无频点） | [截图](cable_loss-started-widgets.png) | [截图](cable_loss-started-qml.png) |
| 首点（1 个频点） | [截图](cable_loss-first-point-widgets.png) | [截图](cable_loss-first-point-qml.png) |
| 运行中（2 个频点） | [截图](cable_loss-running-widgets.png) | [截图](cable_loss-running-qml.png) |
| 路径切换：等待路径 2 确认 | [截图](cable_loss-waiting-path2-widgets.png) | [截图](cable_loss-waiting-path2-qml.png) |
| 路径切换：确认后恢复运行 | [截图](cable_loss-path2-resumed-widgets.png) | [截图](cable_loss-path2-resumed-qml.png) |
| 正在停止（保留部分曲线） | [截图](cable_loss-stopping-widgets.png) | [截图](cable_loss-stopping-qml.png) |
| 已停止（部分结果未归档） | [截图](cable_loss-stopped-widgets.png) | [截图](cable_loss-stopped-qml.png) |
| 测量完成 | [截图](cable_loss-completed-widgets.png) | [截图](cable_loss-completed-qml.png) |
| 失败并保留部分曲线 | [截图](cable_loss-failed-widgets.png) | [截图](cable_loss-failed-qml.png) |
| 查看接线图 | [对话框客户区](cable_loss-wiring-widgets.png) | [工作台浮层](cable_loss-wiring-qml.png) |
| 切回页面 | [截图](cable_loss-revisited-widgets.png) | [截图](cable_loss-revisited-qml.png) |

- 十一个状态各量取 26 项主体矩形，逐坐标最大差均为 1 个逻辑像素（容差 2）。`geometry.json` 的 `statesEqual`、`controlStatesEqual`、`businessEqual`、`readoutFrameConditionsEqual` 均为 `true`；唯一逐字段 false 是失败态的状态行措辞（见“剩余差异”）。
- 业务事实取自两侧同一共享快照：总览带四条线缆的 Max/Min/Avg 显示文本、来源文件、底部摘要、频点数与四个控制事实（statusText/canStart/canStop/canLoad）逐状态逐项相同。开始（0 频点）总览带为「—」；首点（1 频点）是线缆1–4 各 1.100/2.100/3.100/4.100。停止中三个动作全部禁用，已停止后「加载数据」恢复可用；结果加载与 Widgets 一样关闭开始、保留加载。
- 状态行新增日志逐状态对照：结果加载两侧都是「已清空…」「已加载线损测量结果，共 11 个频点」；开始与停止前的清空都是「已清空上一次线损测量结果」；已停止两侧都是同一条归档警告（停止原因与阶段结果已清理）。失败态的归档错误行相同，末条前缀不同（见下）。
- 接线两阶段的确认、取消、停止、迟到确认、四曲线与归档对照、加载取消及重新开始清理旧来源，使用 `test_independent_configuration_wizard.py` 的线损用例验证（F6 复跑 54 项 `OK`）。QML 原有的单频点值和跟随最新从「查看明细」打开。

## 读数帧与图表帧

每个状态的读数和图表分两张图取帧，不把整窗截图当作同一取证时刻：文本帧是总览带（`cable_loss-<状态>-text-*.png`），图表帧是四幅曲线区（`cable_loss-<状态>-chart-*.png`）。`geometry.json` 的 `readoutFrames` 记录每帧的取证条件与时刻：文本帧在整窗截图与 120 ms 落定等待后抓取（相对状态记录起点 0–31 ms），图表帧在同一记录起点等待 160 ms 后抓取（187–204 ms）。两者都晚于共享快照 flush，故只作为各自渲染条件下的帧，不与 flush 时刻混记为同一取证瞬间；业务事实仍取同一状态下的共享快照。

- 图表帧：加载态 918×484，开始态 918×558，其余数据态 918×520；跨端逐像素平均差 0.06、最大 1 级（同一曲线由 Agg 渲染）。
- 文本帧：均为 918×127，文字内容与数值位置相同；逐像素平均差：开始 5.39（>16 级占 5.09%）、结果加载 9.59（7.94%）、首点/运行/路径切换/完成/失败 9.53（7.84%）、停止中/已停止 9.53（7.88%），集中在字形栅格（QML 与 Widgets 的字体粗细/抗锯齿不同）。该差异单独判断，不放宽 2 像素几何门槛。

## 动效

从驱动映射切回线损触发 220 ms 淡入，从 `x=-10` 到 `x=0`。取帧目标为 0、110、400 ms；`baseline.json` 的 `measurement_parity` 记录实际采样：Widgets 为 0、109、406 ms，QML 为 16、125、406 ms，三帧都处于动效中/终态。中间帧成对保存在 `cable_loss-reveal-000/110/400-*.png`。反向打断后重新从 `x=-10` 进入；关闭动效直接到 `x=0`、不透明度 1（`cable_loss-motion-disabled-*.png`）。

## 单页门槛核对

- 静态：页面边界、左栏、运行控制台、控制面、结果面、总览带、绘图区与底部摘要 26 项矩形差 ≤ 1；无未解释的遮挡、裁切、溢出或留白差异。
- 交互：开始、首点、路径切换（等待/恢复）、停止（停止中/已停止）、结果加载与完成、失败的按钮可用性逐状态一致；切回页面保留浏览状态。
- 动效：淡入起点/中间帧/终点成对记录，反向打断与关闭动效符合 Widgets。
- 门禁：`& $python tools/run_tests.py --layer integration --integration-module tests.integration.test_cable_loss_wait_cancellation --integration-module tests.integration.test_independent_configuration_wizard` 退出码 0：仓库门禁 176 项（含锁定 `qmllint --max-warnings 0`）、UI 2089 项（含 `test_cable_loss_page` 51 项）、`test_cable_loss_wait_cancellation` 3 项、`test_independent_configuration_wizard` 54 项。完整日志见 `test_results/pg05/F6/`。

## 剩余差异与盲区

- 失败态状态行末条措辞：QML 归属「测量：<原因>」，Widgets 上报「错误: <原因>」；同一失败事实（归档错误行、保留曲线、按钮可用性、状态文本）一致，措辞差异按已登记项接受。
- 文本字形栅格差（字体粗细与抗锯齿）保留；数值、单位、位置与颜色层级一致。
- QML 独有的「查看明细」入口（驱动映射/功放的结果面共用，线损页顶部右上角出现）。
- 状态行最后一条含本次模拟运行编号；两个进程各自创建隔离运行，编号不同，空态截图的差异只在该文本区（重复采集时其余像素为 0 差异）。
- 接线图：Widgets 为原生对话框客户区，QML 为工作台遮罩浮层；语义、确认/取消与背景阻断见 [测量页对照说明](../phase-1-measurement.md)（F5 已签收）。
- 盲区：真实屏幕 DPR≠1、其它窗口尺寸、真实 GPU 渲染与真实仪器未运行（计划未要求）；每组状态为固定条件单次采集，仅空态做了两次重复对比；中间帧受采样节拍影响，110 ms 目标实际为 109/125 ms。
