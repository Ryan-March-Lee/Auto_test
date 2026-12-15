# 阶段 1 · 欢迎页验收

## 基准与静态对照

- 修改前：[阶段 0 Widgets](../phase-0-final/welcome-widgets.png)、[阶段 0 QML](../phase-0-final/welcome-qml.png)。修改后的生产窗口：[Widgets](welcome-widgets.png)、[QML](welcome-qml.png)，见 [PNG 哈希](sha256.json)。Widgets 截图的 SHA-256 与阶段 0 一致。
- 采集工作树基于 `c4afcb8922c93883ad6e4446b242c4c43416f88c`，包含本次两处 QML 修改。两端为同一 Windows 屏幕、1280×820 逻辑像素客户区、96 DPI、DPR 1、Microsoft YaHei UI 9.5 pt 应用字体、Qt 6.11.2、Qt Quick 软件渲染；每个入口使用独立临时数据根，从同一 bundled Mock 派生。静态截图均在未选择模式、未加载配置、未启动运行且指针离开按钮时取得。
- `ConfigurationWindow.qml` 在欢迎页隐藏右上角的悬浮动效开关，仪表发现等后续向导页面仍可操作该开关。`Welcome.qml` 将标题、副标题的布局矩形延展至同样的页边距并保持文字居中，加载链接使用文字固有尺寸。两端保留同一背景图、蒙版、文案和操作顺序。

下表为生产窗口坐标 `(x, y, 宽, 高)`；逐项容差为 2 个逻辑像素。原始量测在 [交互元数据](interaction/metadata.json) 中。

| 对象 | Widgets 与 QML 实测 | 最大差 |
| --- | --- | --- |
| 页面边界 | `(0, 0, 1280, 820)` | 0 |
| 标题 | `(48, 177, 1184, 84)` | 0 |
| 副标题 | `(48, 267, 1184, 18)` | 0 |
| 无驱放测试 | `(450, 313, 182, 77)` | 0 |
| 有驱放测试 | `(648, 313, 182, 77)` | 0 |
| 加载配置 | `(616, 404, 48, 15)` | 0 |

静态对照未见遮挡、裁切或明显空白差异。背景采样、阴影透明合成及文字抗锯齿存在边缘像素差；整页 RGB 平均绝对差约为 `1.46 / 1.39 / 1.35`（每通道 0–255），标题区域每通道最大差为 2。QML 加载链接保留键盘可见的焦点描边，以便辨认当前焦点。

## 控件状态与动效

下列图片从同尺寸的生产窗口裁取同一个矩形 `(442, 305, 396, 122)`，不缩放。鼠标移到“无驱放测试”中心，绿色圆形色块由左向右扫入，文字随覆盖转白；箭头与圆描边先完成过渡（300 ms），色块继续至终点（700 ms）。在第二次扫入尚未完成时移向窗口左上角，两条进度从当前值回退，回退用时按剩余距离缩短。中间帧随 Qt 调度略有浮动，实际取帧时间与进度见 `interaction/metadata.json`。

| 状态 | Widgets | QML |
| --- | --- | --- |
| 起点，未悬停 | [静止](interaction/widgets-rest.png) | [静止](interaction/qml-rest.png) |
| 扫入中间帧（188 / 187 ms） | [扫入](interaction/widgets-enter-middle.png) | [扫入](interaction/qml-enter-middle.png) |
| 悬停终点（797 / 781 ms） | [悬停](interaction/widgets-hover.png) | [悬停](interaction/qml-hover.png) |
| 悬停时按下 | [按下](interaction/widgets-pressed.png) | [按下](interaction/qml-pressed.png) |
| 第二次扫入，反向前（328 / 328 ms） | [打断前](interaction/widgets-interrupted.png) | [打断前](interaction/qml-interrupted.png) |
| 反向中间帧（离开后 63 / 63 ms） | [回退](interaction/widgets-reverse-middle.png) | [回退](interaction/qml-reverse-middle.png) |
| 反向终点，两条进度归零 | [复位](interaction/widgets-reverse-end.png) | [复位](interaction/qml-reverse-end.png) |
| 键盘焦点 | [焦点](interaction/widgets-focus.png) | [焦点](interaction/qml-focus.png) |

关闭 QML 动效时，两条进度立即到达当前悬停状态的终点，移出时立即归零。回归同时验证可在仪表发现页关闭动效，返回欢迎页后设置仍有效。Widgets 欢迎页本身没有可操作的动效开关。

## 交互回归

- 两个模式入口分别开始有驱放和无驱放会话；到仪表发现页后返回欢迎页，再选另一模式，沿用同一协调器且不会带入上一会话的实时数据。QML 验证 Tab 与 Shift+Tab 依序聚焦三个入口，Return 激活模式按钮。
- “加载配置”打开快照选择器。取消留在欢迎页；成功加载旧版快照或内置 Mock 后进入测试配置页，并沿用已有的格位、可编辑性和仿真规则。加载失败时两端都留在欢迎页，保留原状态；QML 使用顶部消息，Widgets 沿用现有日志反馈。常规和失败回归见 `tests/integration/test_independent_configuration_wizard.py` 与 `tests/integration/test_main_window_flow.py`。
- 欢迎页本身不展示测量数据，也没有忙碌、禁用或只读模式。快照选择器未选中条目时“加载选中配置”动作禁用；内置 Mock 使本次 fixture 的快照列表非空。选择器和下一页的版式不计入欢迎页整页几何。

## 复现与验证

在 Windows 桌面上以仓库根为工作目录运行，输出目录需为新目录。静态采集器生成的 `baseline.json` 中差异清单是阶段 0 的历史说明；本页的修复后结论以本记录及交互元数据为准。

```powershell
$python = 'D:\Anaconda\envs\Auto_test\python.exe'
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$output = "artifacts/parity/$(git rev-parse HEAD)/stage-1-welcome-$stamp"
& $python tools/capture_qml_widget_baseline.py --page welcome --output "$output/static"
& $python tools/capture_welcome_interaction.py --output "$output/interaction"
& $python tools/run_tests.py
& $python launcher.py --check
& $python launcher.py --validate-config
```

`tools/run_tests.py` 全量离线回归 4,404 项通过、10 项跳过，其中独立 QML 窗口集成测试 44 项通过。锁定的 `qmllint --max-warnings 0` 和 QML 发布隔离加载门禁均通过；应用环境检查、配置校验通过，配置校验仅报告现有模拟绑定警告。所有采集与测试均离线，没有连接真实仪器。
