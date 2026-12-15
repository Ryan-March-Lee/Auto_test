# 阶段 1：历史结果页对照

- 基准提交：`e31ccd9b2d7a8a9fcedca6133b390837a7ff954`（F2 提交）。改动后成对截图位于 `test_results/parity/e31ccd9/history/`；阶段 0 的成对截图保留在 [`../phase-0-final/`](../phase-0-final/)。本页改动前的历史页截图不存在独立归档，改动前的行为证据以阶段 0 与 Widgets 基线为准。
- 采集使用两个生产入口：混合 Widgets 窗口（`MainWindow`，历史页左栏动作经 `QuickHost` 加载 `HistoryActions.qml`，曲线经 `QuickPlotWidget`）与独立 QML 窗口（`build_configuration_window`，`HistoryWorkspace.qml` 直接加载同一 `HistoryActions.qml` 与 `PlotFrame`）。客户区 1280×820 逻辑像素、DPI 96、DPR 1、Microsoft YaHei UI、Qt 6.11.2、Qt Quick 软件渲染。两端使用独立临时 Mock fixture，未连接真实仪器。
- 四态采集共三轮：`test_results/parity/e31ccd9/history-parity-r1/`（较早源码树，保留作轨迹）、`-r2`、`-r3`（产品文件最终版；此后测试文件只新增断言，证据工具只改门禁与元数据）。10 张 PNG 与 `geometry.json` 在三轮间逐项相同。归档取审查修正后的复采 `history-parity-reviewfix`，其 10 张 PNG 与 `-r3` 逐字节相同，`baseline.json` 的源码/测试摘要为当前版本。
- `baseline.json` 包含采集条件、源码/测试摘要与采集助手、逐态业务事实；本页归档的摘要取自审查修正后的复采，`tests/integration/test_independent_configuration_wizard.py` 为当前版本（本轮该测试新增了空态文件名行与报告副本拒绝两处断言，不参与截图/几何）。`geometry.json` 包含四个状态的关键矩形差值；`sha256.json` 包含本轮 10 张截图的哈希。

## 静态状态

| 状态 | 构造方式 | Widgets / QML | 矩形数 | 最大差 |
| --- | --- | --- | ---: | ---: |
| 空态（未加载结果） | 模拟运行进入数据可视化页，无已加载结果 | [Widgets](history-empty-widgets.png) / [QML](history-empty-qml.png) | 13 / 13 | 0 |
| 已加载（报告可用） | 在阶段目录写入带 `<id>_report.html` 的功放结果并加载 | [Widgets](history-loaded-widgets.png) / [QML](history-loaded-qml.png) | 14 / 15 | 0 |
| 忙碌（定位报告） | 加载后把 `report_for_result` 暂时阻塞，页面进入后台任务 | [Widgets](history-busy-widgets.png) / [QML](history-busy-qml.png) | 14 / 15 | 0 |
| 报告缺失 | 加载同目录中没有报告文件的第二份功放结果 | [Widgets](history-missing-widgets.png) / [QML](history-missing-qml.png) | 14 / 15 | 0 |

后三态的 QML 侧比 Widgets 侧多一个 `loadedName` 键：计划要求的「已加载文件名」在 Widgets 基线里不存在（见「保留差异」第 1 条），该键是 QML 独有事实，`QML_ONLY_KEYS` 把它排除在矩形键集合与差值之外；空态文件名行不可见且宽度为 0，工具不再写占位矩形。矩形覆盖左栏容器与控制面、三个动作按钮、上一频点/频点文本/下一频点、右侧结果面、已加载频点带（仅后三态），以及曲线缩放三按钮与绘图视窗。

四态的已加载文件名、频点文本、报告可用性、动作/频点按钮可用性与后台忙碌标志逐项一致；忙碌态两端都保持「加载测试数据」可用、报告与另存不可用；空态频点文本两端均为「未加载数据」。报告提示（`reportHint`）只在「报告可用」态豁免事实等式（Widgets 是工具提示、QML 是页面文案）；忙碌态「正在定位测试报告…」与报告缺失态的长提示两端逐字相同，仍参与比较。

## 保留差异

1. Widgets 基线不渲染已加载文件名、忙碌/报告缺失提示与反馈；独立 QML 页把这些放在控制面下方的留白（`historyLoadedName`/`historyHint`/`historyFeedback`）。已加载时文件名行占 `[16,338,288,16]`，不参与关键矩形；文件名与提示文本按业务事实核对：四态分别为 `""` / `20261201T023200Z_a1b2c3d4.json` / 忙碌提示 / 报告缺失原因，与 Widgets 的 `loaded_filename`、`report_available`、`report_hint` 一致。
2. 频点带内部 chip 形状与文案不同：Widgets `FrequencyFilmstrip` 是直角 chip「✓ 1」，QML `FrequencyStrip` 是胶囊「1 GHz」，因此 chip 宽度不同；带容器同为 918×30，选中态同为浅主色底 + 主色描边。属固有控件样式/文本差异，未登记为布局差。
3. 报告可用时的提示文案不同：Widgets 工具提示为「打开这次运行归档的最终报告」，QML 为「打开归档报告」。属既有文案差异，未改任一端。
4. 像素归因（`pixel_compare.py`，与审查者独立复算一致）：
   - 已加载绘图视窗 `[333,173,918,619]`：0 个不同像素（绘图内核输出逐像素相同）。
   - 空态绘图视窗：1,179 个 >0 差异，其中 908 个 >16，集中在 x 轴中文标题「输出功率 (dBm)」的基线/抗锯齿。
   - QML 独有文件名行：1,226 像素；频点 chips：4,648 像素（文案/形状/宽度差）。
   - 跨四态恒定的 1px 底边差：右侧结果面 `y=802–805` 936 像素、左栏 `y=324–327` 272 像素，合计 1,208 像素。来源是 QML `MeasurementSurface` 与 Widgets `build_surface` 的既有 1px 承托带差，所有使用该组件的页面都存在，非本步引入。已加载右带 5,584 = chips 4,648 + 底边 936；左带 1,500 = 文件名 1,226 + 底边 272 + 2。所有关键矩形差为 0。
5. 历史结果选择器：Widgets 使用模态 `QDialog`（内部同样是 `HistoryResults.qml`），独立 QML 使用窗口内 `Popup`；选择器像素不在本页四态对照内，行内容、忙碌/空态/错误文案沿用同一组件。
6. 盲区：只覆盖 1280×820 / DPR 1 / Microsoft YaHei UI；未覆盖导出/另存原生对话框、系统打开报告、其它频点数与长列表滚动。

## 复现与验证

使用 `.env` 中的 `AUTO_TEST_PYTHON` 对应解释器运行：

```powershell
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$out = "artifacts/parity/$(git rev-parse HEAD)/history-$stamp"
& $python tools/capture_qml_widget_baseline.py --page history --output $out
& $python tools/capture_qml_widget_baseline.py --page history --history-parity --output "$out-parity"
& $python test_results/pg05/F3/pixel_compare.py "$out-parity"
& $python test_results/pg05/F3/parity-gate-probe.py
```

`--history-parity` 采集四态、关键矩形与业务事实；任一矩形超 2 逻辑像素、状态事实或共享矩形键不一致时采集目录被删除并以非零退出。事实等式只在「报告可用」态豁免 `reportHint`；`QML_ONLY_KEYS` 让 QML 独有 `loadedName` 既不进入键集合也不进入差值。

本轮主要改动：`presentation/qt/quick/HistoryWorkspace.qml`（左栏复用 `HistoryActions.qml`、右侧频点带 + 双端共用 `PlotFrame`、空态曲线面不再隐藏）、`presentation/qt/quick/history_session.py`（`historyActions` 适配器、频点浏览公开入口、频点文本与 Widgets 同格式、未加载提示文案）、`tools/capture_qml_widget_baseline.py`（新增 `--history-parity`、`app.qt_composition.prepare_simulated_run` 补丁目标修复、去重源码清单）、新增 `tools/capture_history_parity.py`；`tests/integration/test_independent_configuration_wizard.py` 同步复用组件后的控件对象名、空态事实，并补空态文件名行与非功放报告副本拒绝断言。
