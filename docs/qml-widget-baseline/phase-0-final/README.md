# QML / Widgets 逐页视觉基线

- 基准提交：`c87e8d1d601d80b198833d90db42882d979248c5`。
- 客户区：1280 × 820 逻辑像素；实际屏幕、DPI、DPR、字体和 Qt 版本见 `baseline.json`。
- 配置：两个生产入口各自使用隔离的 fixture 根；扫描走固定的模拟响应，不使用项目正式数据根、不连接真实仪器。
- 原始截图与 `sha256.json` 保存在本目录。
- `baseline.json` 记录页面源文件、相关测试、主要交互、未对照状态、条件和实际截图/窗口尺寸。

| 页面 | Widgets | QML | 状态 |
| --- | --- | --- | --- |
| welcome | `welcome-widgets.png` 1280×820 | `welcome-qml.png` 1280×820 | 相同像素尺寸 |
| discovery | `discovery-widgets.png` 1280×820 | `discovery-qml.png` 1280×820 | 相同像素尺寸 |
| rack | `rack-widgets.png` 1280×820 | `rack-qml.png` 1280×820 | 相同像素尺寸 |
| power | `power-widgets.png` 1280×820 | `power-qml.png` 1280×820 | 相同像素尺寸 |
| test_configuration | `test_configuration-widgets.png` 1280×820 | `test_configuration-qml.png` 1280×820 | 相同像素尺寸 |
| cable_loss | `cable_loss-widgets.png` 1280×820 | `cable_loss-qml.png` 1280×820 | 相同像素尺寸 |
| driver_mapping | `driver_mapping-widgets.png` 1280×820 | `driver_mapping-qml.png` 1280×820 | 相同像素尺寸 |
| amplifier | `amplifier-widgets.png` 1280×820 | `amplifier-qml.png` 1280×820 | 相同像素尺寸 |
| history | `history-widgets.png` 1280×820 | `history-qml.png` 1280×820 | 相同像素尺寸 |

## 差异与边界

本文件是采集清单。静态基线只用于阶段 0；逐页差异列在 `baseline.json`，验收顺序见仓库 `docs/QML视觉等价与Widgets退役短路线图.md`。

## 已观察差异

- **welcome**：静态截图中 QML 右上角仍显示生产动效开关“开启动效”；Widgets 窗口没有对应悬浮控件。
- **discovery**：两端均显示四台可选设备和一台未知设备；卡片宽度、图片比例、操作区几何位置及返回链接位置存在可见差异。
- **rack**：两端的两台电源格位及仪器链路一致；QML 动效开关与页脚状态控件的表达不同。
- **power**：两端均显示 DP8B1519、DP8B0885 且四个通道均为 OFF；卡片文字度量、间距、阴影和控件细节仍待量测。
- **test_configuration**：两端主要表单事实和分区均存在；顶栏操作入口及细部宽度/间距仍有差异。
- **cable_loss**：QML 图表绘制区被压缩在结果面的底部，Widgets 则使用可用结果高度；这是阻断级布局差异。
- **driver_mapping**：QML 图表绘制区被压缩在结果面的底部，Widgets 则使用可用结果高度；这是阻断级布局差异。
- **amplifier**：QML 图表绘制区被压缩在结果面的底部，Widgets 则使用可用结果高度；这是阻断级布局差异。
- **history**：QML 历史空态缺少 Widgets 左侧完整的操作/频点控件布局。

首个阶段 1 页面：`welcome`。当前仍保留 Widgets 作为基准和回退路径。

## 验证记录

最终矩阵生成时完成逐页状态与截图条件校验；发布前验证记录见路线图的阶段 0 收尾记录。
测试日志归档于 `C:\Users\dell\OneDrive\opencode\phase0-test-staging`，完整命令及统计写在路线图中。

## 复现

```powershell
$line = Select-String -LiteralPath .env -Pattern '^AUTO_TEST_PYTHON=' | Select-Object -First 1
$python = ($line.Line -split '=', 2)[1].Trim().Trim('"').Trim("'")
& $python tools/capture_qml_widget_baseline.py --output test_results/parity/c87e8d1d601d80b198833d90db42882d979248c5/recheck
```
