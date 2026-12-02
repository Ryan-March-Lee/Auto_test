# 阶段 1：仪器排布页对照

- 基准提交：`734335e25fc9005f22efe985e86d976c9c4356b1`。改动前截图位于 `test_results/parity/734335e/phase-1-rack-before/`；阶段 0 的成对截图也保留在 [`../phase-0-final/`](../phase-0-final/)。
- 采集使用 `--widgets` 和 `--quick-preview` 对应的生产窗口实现，客户区 1280×820 逻辑像素、DPI 96、DPR 1、Microsoft YaHei UI、Qt 6.11.2、Qt Quick 软件渲染。两端使用独立临时 Mock fixture，未连接真实仪器。
- `baseline.json` 包含采集条件、源码哈希和每帧元数据；`geometry.json` 包含关键矩形差值；`sha256.json` 包含 40 张整页截图的哈希。

## 静态状态

| 状态 | Widgets / QML | 矩形数 | 最大差 |
| --- | --- | ---: | ---: |
| 电源均在托盘，「下一步」禁用 | [Widgets](rack-tray-widgets.png) / [QML](rack-tray-qml.png) | 22 | 0 |
| 部分排布，「下一步」禁用 | [Widgets](rack-partial-widgets.png) / [QML](rack-partial-qml.png) | 22 | 0 |
| 全部排布，「下一步」可用 | [Widgets](rack-placed-widgets.png) / [QML](rack-placed-qml.png) | 22 | 0 |
| 无驱放，链路仅绘制 DUT | [Widgets](rack-direct-drive-widgets.png) / [QML](rack-direct-drive-qml.png) | 21 | 0 |
| 加载内置 Mock 快照后回到排布 | [Widgets](rack-mock-snapshot-widgets.png) / [QML](rack-mock-snapshot-qml.png) | 23 | 0 |

矩形覆盖标题、操作区和两枚导航按钮、画布格、托盘、九个架位、可见电源卡、两张仪器侧卡、箭头及功放三角。模拟扫描进入时两端侧卡显示发现结果中的 IP；从快照进入时两端显示保存的连接地址。QML 与 Widgets 共用格位虚线、卡片描边、设备码和仪器卡面绘制。静止页面的可见页脚只保留两枚导航按钮；点选已排布电源时仍有「退回托盘」，屏幕阅读器可从「下一步」读取排布进度。

## 动效与交互

- 发现页点「下一步」：700ms OutCubic，真实仪器卡片飞向侧卡与托盘，电源卡片逐步收拢、设备码移动到中心，九宫格与链路上滑。飞行结束后标题用 160ms 淡入。参考 `rack-entry-{000,160,350,600,end}-{widgets,qml}.png`。
- 排布页点「上一步」：700ms OutCubic，标题立即隐藏，九宫格与链路下滑；卡片从当时的架位飞回发现页，终态才显示发现页。参考 `rack-return-{000,160,350,600,end}-{widgets,qml}.png`。入场中点返回，先结束入场再反向飞行；返回期间重复点击不会重启。
- 排布页点「下一步」：260ms OutCubic，除电源卡片外的页面元素淡出，再进入电源配置页。参考 `rack-next-{000,100,200,end}-{widgets,qml}.png`。从电源配置返回仍保留架位，不重播入场。
- 固定中间帧使用同一时刻的缓动进度。`end` 帧通过跳过剩余动效采集稳定终态。QML 在飞行或淡出期间关闭动效可直接到达目标页面；没有残留覆盖层。
- 定向回归覆盖无效落点、拖放、点选、占用格位交换、退回托盘、键盘放置、前后导航和只读保护。锁定快照在独立 QML 中禁止修改架位，保留其业务保护。排布页无独立忙碌或错误流程；未排布和过渡期间按现有规则控制导航可用性。

## 保留差异

- QML 在动效开启时保留右上角「关闭动效」；关闭后排布页隐藏该控件，可在相邻向导页重新开启。点选与键盘焦点也仅在操作时呈现。Widgets 使用系统拖放位图，QML 的拖动预览未做逐像素对照。
- 功放三角、按钮圆角与焦点框、卡片细边仍有抗锯齿或绘制差异。电源配置页 `next-end` 画面仅证明导航达到终态，其卡片布局归电源配置页验收。

## 复现与验证

使用 `.env` 中的 `AUTO_TEST_PYTHON` 对应解释器运行：

```powershell
& $python tools/capture_qml_widget_baseline.py --page rack --rack-parity --output test_results/parity/734335e/phase-1-rack-recheck
```

主要改动：`RackOverview.qml`、`ConfigurationWindow.qml`、`WizardCardTransition.qml`、`card_paint_types.py`、`rack_overview_page.py`，发现与排布绑定，以及 `tools/capture_rack_parity.py`。

- `tools/run_tests.py --layer ui`：1,363 项通过。独立 QML 向导模块 45 项通过；最后调整后，排布及相邻导航定向回归 5 项通过。锁定 `qmllint --max-warnings 0`、发布清单和隔离加载门禁 3 项通过。
- `tools/run_tests.py --layer integration` 和 `tools/run_tests.py` 都执行到既有的 `test_main_window_flow.py::test_rebinding_power_supplies_keeps_unsaved_power_edits`，因 `KeyError: 'DP8B1519'` 停止。该问题已在路线图前几轮的干净基准验证中记录；运行器在该模块后未继续。日志位于 `C:\Users\dell\OneDrive\opencode\phase1-rack-integration.log` 和 `phase1-rack-offline.log`。
- `launcher.py --check`、`launcher.py --validate-config` 通过；后者只报告现有模拟绑定警告。
