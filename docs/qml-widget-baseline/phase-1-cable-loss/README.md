# 阶段 1 · 线损测量

生产窗口采集以 `e1be8c4fd553a6fca153bdf5851f948f6864c251` 为基准，使用 1280×820 逻辑像素客户区、96 DPI、DPR 1、Microsoft YaHei UI 9.5 pt、Qt 6.11.2 和软件渲染。Widgets 和独立 QML 分进程使用隔离的 Mock 数据根。[采集元数据](baseline.json) · [截图哈希](sha256.json) · [几何明细](geometry.json)

| 状态 | Widgets | 独立 QML |
| --- | --- | --- |
| 修改前空态 | [截图](cable_loss-before-widgets.png) | [截图](cable_loss-before-qml.png) |
| 空态 | [截图](cable_loss-widgets.png) | [截图](cable_loss-qml.png) |
| 加载 11 个频点 | [截图](cable_loss-loaded-widgets.png) | [截图](cable_loss-loaded-qml.png) |
| 正在测量 | [截图](cable_loss-running-widgets.png) | [截图](cable_loss-running-qml.png) |
| 等待路径 2 | [截图](cable_loss-waiting-path2-widgets.png) | [截图](cable_loss-waiting-path2-qml.png) |
| 测量完成 | [截图](cable_loss-completed-widgets.png) | [截图](cable_loss-completed-qml.png) |
| 失败并保留部分曲线 | [截图](cable_loss-failed-widgets.png) | [截图](cable_loss-failed-qml.png) |
| 查看接线图 | [对话框客户区](cable_loss-wiring-widgets.png) | [工作台浮层](cable_loss-wiring-qml.png) |
| 切回页面 | [截图](cable_loss-revisited-widgets.png) | [截图](cable_loss-revisited-qml.png) |

- 六种状态各测 26 项主体矩形，最大差 1 个逻辑像素。启动、停止、加载可用性和测量控制状态一致。四格 Max、Min、Avg、加载来源、四幅曲线及底部摘要回到基准位置。
- 接线两阶段的确认、取消、停止、迟到确认、四曲线与归档对照、加载取消及重新开始清理旧来源，使用 `test_independent_configuration_wizard.py` 的线损用例验证。QML 原有的单频点值和跟随最新从「查看明细」打开。
- 从驱动映射切回线损触发 220 ms 淡入，从 `x=-10` 到 `x=0`。取帧目标为 0、110、400 ms，Widgets 实际为 0、110、407 ms，QML 为 31、109、406 ms。反向打断后重新从 `x=-10` 进入，关闭动效直接到 `x=0`、不透明度 1。
- 切换关键帧：[Widgets 首帧](cable_loss-reveal-000-widgets.png) · [QML 首帧](cable_loss-reveal-000-qml.png) · [Widgets 中间帧](cable_loss-reveal-110-widgets.png) · [QML 中间帧](cable_loss-reveal-110-qml.png) · [Widgets 终帧](cable_loss-reveal-400-widgets.png) · [QML 终帧](cable_loss-reveal-400-qml.png) · [Widgets 关闭动效](cable_loss-motion-disabled-widgets.png) · [QML 关闭动效](cable_loss-motion-disabled-qml.png)
- 剩余差异包括文字抗锯齿、QML 独有的明细入口，以及原生对话框与带遮罩的 QML 浮层。路径 2 的等待截图量取后台页面，接线确认与取消由真实 Mock 集成用例验证。

共享改动、复现及验证见 [测量页对照说明](../phase-1-measurement.md)。
