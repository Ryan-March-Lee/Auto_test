# 阶段 1 · 驱动映射

生产窗口采集以 `ff51957025fdb5cb21f6550f9ff38668c6bd8060` + 本次 F7 改动的工作树为基准。两端均为 1280×820 逻辑像素、96 DPI、DPR 1、Microsoft YaHei UI 9.5 pt、Qt 6.11.2，使用同一份 bundled Mock 运行、同一份固定线损校准结果（`20261117T060245Z_9b2e7d10.json`）和两组固定实时样本。[采集元数据](baseline.json) · [截图哈希](sha256.json) · [几何明细](geometry.json)

> 归档时由本页记录改写 `baseline.json` 的 `data_state`、`observed_differences`、`not_compared`、`baseline_status`，并移除通用的 `next_page`。工具重新采集会回退成通用 phase-0 文案；复采成对证据后须按本页记录重写同一组字段，否则归档文本与实测不符。源码与夹具摘要、截图哈希由工具生成，不手改。

| 状态 | Widgets | 独立 QML |
| --- | --- | --- |
| 空态，线损待选择 | [截图](driver_mapping-widgets.png) | [截图](driver_mapping-qml.png) |
| 校准选择完成 | [截图](driver_mapping-selected-widgets.png) | [截图](driver_mapping-selected-qml.png) |
| 线损已选择，正在测量 | [截图](driver_mapping-running-widgets.png) | [截图](driver_mapping-running-qml.png) |
| 测量完成 | [截图](driver_mapping-completed-widgets.png) | [截图](driver_mapping-completed-qml.png) |
| 失败并保留部分曲线 | [截图](driver_mapping-failed-widgets.png) | [截图](driver_mapping-failed-qml.png) |
| 查看接线图（只读预览） | [对话框客户区](driver_mapping-wiring-widgets.png) | [工作台浮层](driver_mapping-wiring-qml.png) |
| 切回页面 | [截图](driver_mapping-revisited-widgets.png) | [截图](driver_mapping-revisited-qml.png) |
| 关闭动效 | [截图](driver_mapping-motion-disabled-widgets.png) | [截图](driver_mapping-motion-disabled-qml.png) |

## 关键矩形与业务事实

- 五个状态（空态、校准选择完成、运行中、完成、失败）各测 26 项主体矩形，最大差 1 个逻辑像素，无超差项。唯一差异来源是左侧运行控制台在 QML 里高 1 px（192 → 193），其下控制面、状态行与四个动作按钮整体下移 1 px；矩形差均在 2 px 容差内。
- 校准选择：两端“加载数据”tooltip 逐字相同（`加载数据` + `线损数据：<文件名>` + `测量时间：<ISO 时间>`），控制台四行检查（`执行会话 已连接运行`、`线损结果 已选择`、`接线确认 开始时确认`、`结果归档 已就绪`）逐项相同；来源取自 E2 的 `CalibrationSelection` 快照，两端共用同一模型、同一文案格式。
- 测量读数：运行中、完成与失败三态两端同为 `2.0 GHz`、`输入功率 -10.0 dBm`、`输出功率 8.2 dBm`、`扫频点 3 点`、`已测频点 2 个`；空态与校准选择态同为 `—`。浏览上一频点后两端同为 `1.0 GHz`、`-10.0 dBm / 8.1 dBm`，`browsing=true`；读数条目名称、数值与单位逐字相同。
- 控制面事实：`等待测量 / 测量进行中 / 等待测量 / 等待测量` 与开始、停止、加载、查看四个可用性逐状态相同。已登记例外只有状态行措辞：校准选择（QML「已选择驱动映射的校准输入：…」，Widgets「已选择驱动映射线损测量结果：…（测量时间：…）」）与失败末条（QML「测量：…」，Widgets「错误: …」）；来源文件、测量时间、失败原因及其余日志逐条相同。

## 查看接线图与启动确认

- 查看态两端都是只读预览「驱动映射连接图」：920×280（差 0），只有一个「关闭」主操作，无确认动作；`confirmation=false`。原生窗口外框/标题栏与 QML 浮层边框仍是保留差异。
- 查看与启动确认是两个独立操作：启动时的现场接线确认继续使用「取消 / 我已正确连接」，各自进入启动会话；查看结果不再被当成启动确认。
- 本页把查看动作从原先与启动确认共用的单图对话框改为 `driver_mapping_view` 只读类型（`presentation/qt/connection_diagram_model.py` 的 `driver_mapping_diagram_type()`）。回归用例：`tests/ui/test_driver_mapping_page.py`（查看 → 只读类型，启动 → 确认类型）、`tests/ui/test_connection_dialog.py`（只读窗口只有「关闭」主按钮、标题「驱动映射连接图」）、`tests/integration/test_independent_configuration_wizard.py`（QML 查看态 `confirmation=false` 且标题一致）。

## 切页与读数动效

- 从线损进入驱动映射时 220 ms 从 `x=+10` 淡入。取帧目标 0、110、400 ms，Widgets 实际为 0、125、407 ms，QML 为 15、125、406 ms；起点两端都是 `x=+10`、不透明度 0，终点归零到 1，中间帧不透明度 0.808 / 0.689。[首帧 Widgets](driver_mapping-reveal-000-widgets.png) · [首帧 QML](driver_mapping-reveal-000-qml.png) · [中间帧 Widgets](driver_mapping-reveal-110-widgets.png) · [中间帧 QML](driver_mapping-reveal-110-qml.png) · [终帧 Widgets](driver_mapping-reveal-400-widgets.png) · [终帧 QML](driver_mapping-reveal-400-qml.png)
- 反向打断后重新从 `x=+10` 进入；关闭动效时直接落在 `x=0`、不透明度 1。[关闭动效 Widgets](driver_mapping-motion-disabled-widgets.png) · [关闭动效 QML](driver_mapping-motion-disabled-qml.png)
- 上一频点触发 180 ms 读数淡入，取帧目标 0、90、400 ms，Widgets 实际 0、94、407 ms，QML 实际 0、93、406 ms；从不透明度 0.55 到 1，中间帧 0.916 / 0.880；三帧的读数事实逐项相同。[首帧 Widgets](driver_mapping-readout-000-widgets.png) · [首帧 QML](driver_mapping-readout-000-qml.png) · [中间帧 Widgets](driver_mapping-readout-090-widgets.png) · [中间帧 QML](driver_mapping-readout-090-qml.png) · [终帧 Widgets](driver_mapping-readout-400-widgets.png) · [终帧 QML](driver_mapping-readout-400-qml.png)
- 连续两次采集（本归档一次 + 同条件复采一次）的 20/28 张 PNG 逐字节相同；两次的 5 个状态矩形、业务事实、接线事实与全部 flag 完全一致。有差异的 8 张为两张基准截图的状态行运行标识尾段（两端各自的随机运行编号）、动效中间帧的取样相位（含首帧绘制瞬态与淡入终帧文字栅格），不作为布局差异。

## 剩余差异与盲区

- 文字与图标抗锯齿、字重栅格：静态态整窗逐像素最大差 232，平均差 1.67–1.91 级；排除状态行运行标识后为 1.40–1.61 级。差异集中在状态行、左侧动作按钮和图表刻度文字；布局矩形不因此移动。
- 左侧运行控制台在 QML 里高 1 个逻辑像素（与 F6 线损页同一共享残差），使控制面、状态行和动作行整体下移 1 px；在 2 px 容差内，未在本步改动共享左栏。
- 状态行尾段显示本次运行的随机标识（`20261201T023200Z_<随机串>`），两端、各次采集都不相同；截图逐像素比较时该区域不参与结论。
- 查看态的原生窗口外框/标题栏、QML 浮层边框与阴影不同；图的内容与尺寸相同。
- 已登记的状态行措辞差异（校准选择、失败末条）见上一节；两端显示的是同一文件、同一时间、同一失败原因。
- 未对照：真实屏幕 DPR≠1、其它窗口尺寸、真实 GPU 渲染与真实仪器；非 2 频点的长频点列表滚动与胶片条裁切；确认态连接图渲染失败时两端的呈现位置差异（与 F5 已登记项同类）；原生窗口外框、标题栏与系统级窗口激活。
- 旧归档的“修改前空态”一对截图取自更早的测量页重写前基线，无法在当前生产入口复现；本步换成本次采集的成对证据时一并移除，历史版本仍可在 Git 历史中查阅。

## 单页门槛核对（[短路线图](../../QML视觉等价与Widgets退役短路线图.md#单页验收)）

- [x] 固定窗口尺寸、DPI、字体、数据与状态，保留成对截图与对照记录：见上表、`baseline.json` 的 `capture_conditions`/`fixture_digests_sha256` 与 `geometry.json`。
- [x] 页面边界、分区、标题、关键控件与操作区对齐，关键矩形差 ≤ 2 个逻辑像素：5 个状态各 26 项，最大 1 px，无超差（`geometry.json`）。
- [x] 无未解释的缺项、遮挡、裁切、溢出、错位、颜色/字号层级或明显留白差异；有意保留差异逐条说明：见「剩余差异与盲区」。
- [x] 覆盖主要状态，且显示的业务事实与 Widgets 相同：空态、校准选择完成、运行中、完成、失败五态；校准 tooltip/检查行、读数、浏览状态逐字相同（`geometry.json` 的 `business`）。
- [x] 覆盖主要操作与前后导航，提交经既有接口、数据不被页隐藏或重建丢失：查看接线图、加载校准、开始/停止（既有会话/controller 用例）、线损 ↔ 驱动映射 ↔ 功放往返（`driver_mapping-revisited` 与接线层用例）。
- [x] 特有动效保留同一操作的起点、中间帧、终点三组成对截图，记录触发动作、时长与取帧时刻，并覆盖打断/反向与关闭动效终态：切页 0/110/400 ms、读数淡入 0/90/400 ms、反向重入与关闭动效见「切页与读数动效」。
- [x] 对照步骤可由其他执行者复现：固定 fixture、源码摘要、截图哈希与命令见下文；本归档的同条件复采 20/28 逐字节相同（独立审查复采 21/28，差异同为状态行运行标识尾段与动效中间帧取样相位），矩形/事实/flag 一致。
- [x] 按改动范围运行 UI/integration 测试，QML 通过锁定 `qmllint --max-warnings 0` 与发布加载门禁：UI 2,092 项、接线 3 模块（向导 54、主窗口 94、仿真生命周期 9）、全量复跑 27 个接线模块全部 `OK`，门禁含 QML 门禁 3 项。采集与门禁数据见本目录归档文件。

## 验证与复现

```powershell
$python = ((Get-Content .env | Where-Object { $_ -match '^AUTO_TEST_PYTHON=' } | Select-Object -First 1) -replace '^AUTO_TEST_PYTHON=', '').Trim().Trim('"').Trim("'")
& $python tools/capture_qml_widget_baseline.py --page driver_mapping --measurement-parity
& $python -m unittest tests.ui.test_connection_diagram_model tests.ui.test_connection_dialog tests.ui.test_driver_mapping_page -v
```

采集工具报告唯一的 `artifacts/parity/<commit>/<run-id>/` 目录；`geometry.json` 汇总 5 个状态的矩形差、业务事实、读数淡入与切页关键帧、接线查看语义，任一 flag 不成立或矩形超差即非零退出并删除输出。查看语义门禁只对已签收页面（线损、驱动映射）生效；功放页的接线事实仍写入 `geometry.json`（`wiringEqual=false`），其查看/确认残留交 F8。本次采集数据见本目录 `baseline.json`/`geometry.json`/`sha256.json`。

共享改动、复现及三测量页的公共细节见 [测量页对照说明](../phase-1-measurement.md)。
