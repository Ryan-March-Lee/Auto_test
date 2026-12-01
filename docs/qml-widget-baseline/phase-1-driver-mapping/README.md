# 阶段 1 · 驱动映射

生产窗口采集以 `e1be8c4fd553a6fca153bdf5851f948f6864c251` 为基准。两端均为 1280×820 逻辑像素、96 DPI、DPR 1、Microsoft YaHei UI 9.5 pt、Qt 6.11.2，使用同一份 Mock 校准数据和两组固定实时样本。[采集元数据](baseline.json) · [截图哈希](sha256.json) · [几何明细](geometry.json)

| 状态 | Widgets | 独立 QML |
| --- | --- | --- |
| 修改前空态 | [截图](driver_mapping-before-widgets.png) | [截图](driver_mapping-before-qml.png) |
| 空态，线损待选择 | [截图](driver_mapping-widgets.png) | [截图](driver_mapping-qml.png) |
| 线损已选择，正在测量 | [截图](driver_mapping-running-widgets.png) | [截图](driver_mapping-running-qml.png) |
| 测量完成 | [截图](driver_mapping-completed-widgets.png) | [截图](driver_mapping-completed-qml.png) |
| 失败并保留部分曲线 | [截图](driver_mapping-failed-widgets.png) | [截图](driver_mapping-failed-qml.png) |
| 查看接线图 | [对话框客户区](driver_mapping-wiring-widgets.png) | [工作台浮层](driver_mapping-wiring-qml.png) |
| 切回页面 | [截图](driver_mapping-revisited-widgets.png) | [截图](driver_mapping-revisited-qml.png) |

- 四种状态各测 26 项主体矩形，最大差 1 个逻辑像素。启动、停止、加载可用性和控制区文案一致。读数区按基准显示输入功率、输出功率、扫频点数和已测频点数。两个曲线面板及频点胶片条重用已有图表适配器。
- 集成用例验证缺线损时拦截、取消/损坏文件保留来源、提交所选路径与摘要、接线确认、归档结果、上一/下一频点和返回最新。校准来源放入「加载数据」提示，QML 结果表通过「查看明细」展开。
- 从线损进入时 220 ms 从 `x=+10` 淡入。取帧目标 0、110、400 ms，Widgets 实际为 0、109、406 ms，QML 为 16、109、406 ms。反向打断后重新从 `x=+10` 进入，关闭动效直接落在 `x=0`、不透明度 1。
- 切换帧：[Widgets 首帧](driver_mapping-reveal-000-widgets.png) · [QML 首帧](driver_mapping-reveal-000-qml.png) · [Widgets 中间帧](driver_mapping-reveal-110-widgets.png) · [QML 中间帧](driver_mapping-reveal-110-qml.png) · [Widgets 终帧](driver_mapping-reveal-400-widgets.png) · [QML 终帧](driver_mapping-reveal-400-qml.png) · [Widgets 关闭动效](driver_mapping-motion-disabled-widgets.png) · [QML 关闭动效](driver_mapping-motion-disabled-qml.png)
- 上一频点触发 180 ms 读数淡入，两个入口从不透明度 0.55 到 1。[Widgets 首帧](driver_mapping-readout-000-widgets.png) · [QML 首帧](driver_mapping-readout-000-qml.png) · [Widgets 中间帧](driver_mapping-readout-090-widgets.png) · [QML 中间帧](driver_mapping-readout-090-qml.png) · [Widgets 终帧](driver_mapping-readout-400-widgets.png) · [QML 终帧](driver_mapping-readout-400-qml.png)
- 剩余差异包括文字抗锯齿、浮层样式和查看接线图的按钮语义。QML 的独立查看动作显示「关闭」，Widgets 的单图对话框使用「取消 / 我已正确连接」。开始测量所需的确认仍由各自的接线确认流程处理。

共享改动、复现及验证见 [测量页对照说明](../phase-1-measurement.md)。
