# 阶段 1 · 功放测试

生产窗口采集以 `e1be8c4fd553a6fca153bdf5851f948f6864c251` 为基准。两端均为 1280×820 逻辑像素、96 DPI、DPR 1、Microsoft YaHei UI 9.5 pt、Qt 6.11.2，使用相同的有驱放 Mock、线损文件、映射文件和两组实时样本。[采集元数据](baseline.json) · [截图哈希](sha256.json) · [几何明细](geometry.json)

| 状态 | Widgets | 独立 QML |
| --- | --- | --- |
| 修改前空态 | [截图](amplifier-before-widgets.png) | [截图](amplifier-before-qml.png) |
| 空态，两种校准输入待选择 | [截图](amplifier-widgets.png) | [截图](amplifier-qml.png) |
| 校准输入已选择，正在测量 | [截图](amplifier-running-widgets.png) | [截图](amplifier-running-qml.png) |
| 测量完成 | [截图](amplifier-completed-widgets.png) | [截图](amplifier-completed-qml.png) |
| 失败并保留部分数据 | [截图](amplifier-failed-widgets.png) | [截图](amplifier-failed-qml.png) |
| 查看接线图 | [对话框客户区](amplifier-wiring-widgets.png) | [工作台浮层](amplifier-wiring-qml.png) |
| 切回页面 | [截图](amplifier-revisited-widgets.png) | [截图](amplifier-revisited-qml.png) |

- 四种状态各测 26 项主体矩形，最大差 1 个逻辑像素。启动、停止、加载可用性和控制区文案一致。读数条显示输出功率、增益、效率和 DC 功耗；输入功率保留在 QML 的折叠明细表。曲线显示四个面板，归档数据保留压缩目标带。
- 集成用例覆盖两种驱放模式所需校准输入、接线确认、停止、失败后刷新部分数据、归档曲线和频点切换。无驱放 Mock 另测空态、实时、完成、失败四态，各 26 项矩形，最大差 1 个逻辑像素，控制状态一致。[无驱放几何](no-driver/geometry.json) · [Widgets 空态](no-driver/amplifier-widgets.png) · [QML 空态](no-driver/amplifier-qml.png) · [Widgets 实时](no-driver/amplifier-running-widgets.png) · [QML 实时](no-driver/amplifier-running-qml.png) · [无驱放接线图 Widgets](no-driver/amplifier-wiring-widgets.png) · [无驱放接线图 QML](no-driver/amplifier-wiring-qml.png)
- 从线损进入时 220 ms 从 `x=+10` 淡入。取帧目标 0、110、400 ms，Widgets 实际为 0、110、407 ms，QML 为 16、110、422 ms。反向打断后的偏移和关闭动效的终态都与 Widgets 一致。
- 切换帧：[Widgets 首帧](amplifier-reveal-000-widgets.png) · [QML 首帧](amplifier-reveal-000-qml.png) · [Widgets 中间帧](amplifier-reveal-110-widgets.png) · [QML 中间帧](amplifier-reveal-110-qml.png) · [Widgets 终帧](amplifier-reveal-400-widgets.png) · [QML 终帧](amplifier-reveal-400-qml.png) · [Widgets 关闭动效](amplifier-motion-disabled-widgets.png) · [QML 关闭动效](amplifier-motion-disabled-qml.png)
- 上一频点触发 180 ms 读数淡入，两个入口从不透明度 0.55 到 1。[Widgets 首帧](amplifier-readout-000-widgets.png) · [QML 首帧](amplifier-readout-000-qml.png) · [Widgets 中间帧](amplifier-readout-090-widgets.png) · [QML 中间帧](amplifier-readout-090-qml.png) · [Widgets 终帧](amplifier-readout-400-widgets.png) · [QML 终帧](amplifier-readout-400-qml.png)
- 剩余差异包括文字抗锯齿、QML 浮层和独立查看接线图的「关闭」按钮。文件选择器由集成用例覆盖。

共享改动、复现及验证见 [测量页对照说明](../phase-1-measurement.md)。
