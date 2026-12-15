# 阶段 1：电源配置页对照

- 基准提交：`10e0d567b3cf33443c7e62b263eb92f177cd17fb`。改动前成对截图位于 `test_results/parity/10e0d56/power/`；阶段 0 的成对截图保留在 [`../phase-0-final/`](../phase-0-final/)。
- 采集使用 `--widgets` 与 `--quick-preview` 对应的生产窗口实现（`MainWindow` / `build_configuration_window`），客户区 1280×820 逻辑像素、DPI 96、DPR 1、Microsoft YaHei UI、Qt 6.11.2、Qt Quick 软件渲染。两端使用独立临时 Mock fixture，未连接真实仪器。
- `baseline.json` 包含采集条件、源码哈希与逐态/逐帧元数据；`geometry.json` 包含关键矩形差值；`sha256.json` 包含本轮全部 34 张整页截图的哈希。
- 静态「绑定」帧与改动前采集（`test_results/parity/10e0d56/power/`）逐字节一致；独立重复采集（`power-final`）也逐字节一致。

## 静态状态

| 状态 | 构造方式 | Widgets / QML | 矩形数 | 最大差 |
| --- | --- | --- | ---: | ---: |
| 绑定（两台电源，通道全 OFF） | 模拟发现 → 排布 → 电源配置 | [Widgets](power-bound-widgets.png) / [QML](power-bound-qml.png) | 39 | 0 |
| 空态（无绑定电源） | 同一生产回填路径传入电源与绑定均为空的配置 | [Widgets](power-empty-widgets.png) / [QML](power-empty-qml.png) | 5 | 0 |
| 无驱放（驱放模式关闭） | 发现流程以 `driver_enabled=False` 进入 | [Widgets](power-direct-drive-widgets.png) / [QML](power-direct-drive-qml.png) | 39 | 0 |
| 只读（载入内置 Mock 快照） | 欢迎页载入快照后回到电源配置 | [Widgets](power-read-only-widgets.png) / [QML](power-read-only-qml.png) | 57 | 0.824 |

矩形覆盖标题、滚动区、动作行与两枚导航按钮、每张电源卡的外框，以及每个通道的角色滚筒、`Cal.`、VS/IS 数值框、电压/电流保护、顺序与间隔控件。只读快照含第三台电源 DP8B0950，因此矩形数多于其余状态。四态的 `readOnly`、`driver`、`nextEnabled`、`backVisible` 与只读提示文案逐项一致；无驱放态两端 `driver=False`，滚筒只提供 OFF/DUT。

## 动效与交互

- 角色滚筒：点角色按钮 OFF→DUT，700ms OutExpo，向上滚动一档（邻档缩小、减淡并保留循环副本）。取 0/100/350/700ms 帧，进度 0 / 0.6291 / 0.9697 / 1。参考 `power-reel-{000,100,350,700}-{widgets,qml}.png`。
- `Cal.` 标记：在 DUT 通道按下，240ms OutCubic，填充、描边、文字色与外圈辉光同一进度；取 0/100/240ms 帧，进度 0 / 0.8015 / 1。参考 `power-calibration-{000,100,240}-{widgets,qml}.png`。
- 卡片展开：排布页点「下一步」进入电源配置，520ms InOutCubic；前 60% 格位淡出、真实卡面从排布格位拉开到卡片墙格位，后 40% 画布底色淡出。取 0/180/300/520ms 帧，进度 0 / 0.1659 / 0.6971 / 1，另有跳过剩余动效的终态帧。参考 `power-expand-{000,180,300,520,end}-{widgets,qml}.png`。
- 帧值由同一缓动进度驱动，双端记录的 `elapsedMs`、`progress` 与 `reelMs=700` / `calibrationMs=240` / `expandMs=520` 一致。reel 帧在两台电源计划清空、通道全 OFF 时取帧；`Cal.` 与展开帧在 DP8B1519 CH1=DUT（顺序 1、保护勾选、数值保留）时取帧，双端为同一业务状态。关闭动效时 QML 立即收尾到电源配置页，Widgets 调用 `finish_card_morph()`，均无残留中间帧；「上一步」在两端都不播放反向展开。
- 定向回归：`tests/ui/test_quick_power_calibration_fill.py`、`tests/ui/test_quick_power_card.py`、`tests/integration/test_quick_configuration_wizard.py`（滚筒向上换圈与 `Cal.` 单进度，100ms 中帧 + 700/240ms 终态）、`tests/integration/test_independent_configuration_wizard.py`（展开进度与矩形、返回为静态）。

## 保留差异

- QML 在动效开启时保留右上角「开启动效」；Widgets 没有该控件，动效帧截图会同时出现它。
- 卡片文字、控件字体度量与抗锯齿边缘存在逐像素差；关键矩形在容差内，布局像素未变。
- 只读提示的一行行高：QLabel 比 QML `Label` 的隐式高度多 2 个逻辑像素；QML 以 `height: implicitHeight + 2` 补偿，仅影响只读提示行本身。
- 只读提示文案来源不同：独立向导会话给出原因原文，混合宿主给出已带前缀的文本；QML 视图统一输出「当前配置只读：<原因>」，与 Widgets 一致。
- 空态没有生产入口（排布页要求两台电源都落位才能继续），Widgets 在该态是空白墙面；QML 原有一句「当前没有绑定电源。」与 Widgets 不对应，已删除，两端空态均为空白。
- 顺序下拉的箭头与描边、`Cal.` 终态辉光边缘仍有抗锯齿级差异。
- 门禁盲区：`--power-parity` 只比较双端自报的帧进度（同一缓动函数），不校验实际渲染锚点或帧像素；本轮的帧画面由归档 4× 裁图、双端像素对指标与独立重采逐字节一致作 L2 核证。F 收口可加帧像素哈希/渲染锚点门禁。

## 复现与验证

使用 `.env` 中的 `AUTO_TEST_PYTHON` 对应解释器运行：

```powershell
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$out = "artifacts/parity/$(git rev-parse HEAD)/power-recheck-$stamp"
& $python tools/capture_qml_widget_baseline.py --page power --output $out
& $python tools/capture_qml_widget_baseline.py --page power --power-parity --output "$out-parity"
```

`--power-parity` 在静态对之外采集四态、关键矩形与滚筒/`Cal.`/展开帧；几何、状态事实或帧进度不一致时采集目录会被删除并以非零退出。主要改动：`PowerConfigurationForm.qml`、`PowerSupplyCard.qml`（注释）、`tools/capture_qml_widget_baseline.py`、新增 `tools/capture_power_parity.py`。

- 判据命令：静态采集成功（退出码 0）；`--power-parity` 退出码 0，四态最大矩形差 0 / 0 / 0 / 0.824（≤ 2）；`& $python tools/run_tests.py --layer ui` 2,088 项通过；`& $python tools/run_tests.py --layer integration` 全层通过（27 个接线模块）；`& $python -m unittest tests.test_qml_release_gate -v` 3 项通过（含锁定 `qmllint --max-warnings 0`）；审查复跑全量离线 `& $python tools/run_tests.py` 退出码 0（10 项既有 slow-rendering 用例显式跳过）。
- 门禁反证：`test_results/pg05/F1/parity-gate-probe.py` 以录制的采集包证明对照门禁会拒绝 3px 矩形偏移、状态事实差异和帧进度差异；静态回归用 `test_results/pg05/F1/static-compare.py` 对改动前与改动后成对截图作逐字节核证。
- 日志：`test_results/pg05/F1/commands.log`、`ui.log`、`integration.log`、`qml-release.log`、`parity-gate-probe.log`。
