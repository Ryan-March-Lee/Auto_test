# 阶段 1：测试配置页对照

- 基准提交：`636b8d0`（F1 提交）。改动前的阶段 0 成对截图保留在 [`../phase-0-final/`](../phase-0-final/)；本轮五态成对截图在 `test_results/parity/636b8d0/test-configuration-r1/`（复采 `-r2`）。
- 采集使用两个生产入口：混合 Widgets 窗口（`MainWindow`，测试配置页经 `QuickHost` 加载 `TestConfigurationForm.qml`）与独立 QML 窗口（`build_configuration_window`）。客户区 1280×820 逻辑像素、DPI 96、DPR 1、Microsoft YaHei UI、Qt 6.11.2、Qt Quick 软件渲染；两端使用独立临时 Mock fixture，未连接真实仪器。
- `baseline.json` 包含采集条件、源码/夹具哈希、逐态状态事实与 Tab 顺序；`geometry.json` 包含五个状态的关键矩形差值；`sha256.json` 包含本轮 12 张截图（五态成对 10 张 + 进页初始成对 2 张）的哈希。
- 采集前把两端 Quick 场景的焦点停在表单根元素，证据不含焦点框；`-r1`/`-r2`/`-r3` 三次独立采集的全部 PNG 哈希、几何与焦点顺序逐项相同。

## 静态状态

| 状态 | 构造方式 | Widgets / QML | 矩形数 | 最大差 |
| --- | --- | --- | ---: | ---: |
| 默认（有驱放，两段功率计划） | 模拟发现 → 排布 → 电源 → 进入测试配置 | [Widgets](test-configuration-default-widgets.png) / [QML](test-configuration-default-qml.png) | 39 | 0 |
| 无驱放 | 同一页面 `set_test_mode(False)`，驱放参数卡隐藏 | [Widgets](test-configuration-no-driver-widgets.png) / [QML](test-configuration-no-driver-qml.png) | 36 | 0 |
| 多段扫描 | 追加一段 DUT 功率扫描计划（`scanCount=3`） | [Widgets](test-configuration-multi-segment-widgets.png) / [QML](test-configuration-multi-segment-qml.png) | 45 | 0 |
| 非法输入 | `freq_stop=5.05`（不在步长网格上），保留用户输入 | [Widgets](test-configuration-invalid-widgets.png) / [QML](test-configuration-invalid-qml.png) | 39 | 0 |
| 冻结只读 | 会话 `set_read_only("…1.0 编辑文档…")` | [Widgets](test-configuration-read-only-widgets.png) / [QML](test-configuration-read-only-qml.png) | 40 | 0 |

矩形覆盖顶栏、表单根、滚动区、DUT 卡片、频率计划行与四个输入、频率预览/汇总、功率扫描标题按钮、每段扫描行（编号、三个输入、删除、预览）、扫描汇总、压缩点/衰减器/最大输入功率、驱放卡片（无驱放态不量）、仪器连接卡与运行状态、只读提示（只读态）以及动作栏、保存提示与三个动作按钮。五态 `readOnly/driver/scanCount/editable/finalizeEnabled/saveEnabled/backEnabled`、预览文本与告警色、`formErrors`、字段文本（含用户输入的 `5.05`）逐项一致。

## 焦点与导航

Tab 顺序（两端逐项相同，`<n>` 为第 n 段计划）：

- 默认（21 项）：`freq_start → freq_step → freq_stop → freq_extra → addScanPlan → <1> 起始/步长/终止/删除 → <2> 起始/步长/终止/删除 → compression → attenuator → max_input_power → driver_gain → driver_max_input_power → back → save → finalize`。
- 无驱放（19 项）：同上但缺 `driver_gain`、`driver_max_input_power`。
- 多段扫描（25 项）：默认顺序中多出第 3 段，四个控件插在 `compression` 之前。
- 非法输入（21 项）：与默认完全相同。
- 只读（1 项）：全部参数与动作禁用，仅 `back` 仍可聚焦；两端一致。

## 保留差异

- 顶栏阶段条/徽标的光栅化与分布：混合入口的顶栏由原生 `MeasurementWorkspace` 组装（阶段条为独立 `QuickStageRail`，徽标为原生宿主），独立入口是同一场景的 `WorkspaceTopBar`。两端同用 `StageRail.qml`，但阶段按钮横向分布不同：阶段 01 +5、02 +10、03 −8、徽标 +7 逻辑像素，并有 y=52–53 整行 2px 带差；该差异在阶段 0 基线中已存在。F2 的顶栏关键矩形按容器口径（差 0），内部位置差按工作台公共 chrome 单列（已登记差异）；若后续把阶段条内部位置计入单页门槛，需在 F 阶段补量/处置。
- 混合入口的滚动条与独立入口的滚动条在细节像素上不同（仅多段态出现滚动），未列入关键矩形。
- 强制只读时两端只读提示文案均为「当前配置只读：<原因>」：混合宿主的状态已带前缀，QML 视图按 F1 的做法先剥离前缀再统一输出（已登记差异）。
- 非法输入态：本态 `freq_stop=5.05` 是可解析的网格外数值，呈现为频率预览/汇总文本与 warning 色，`invalid` 映射只覆盖不可解析或越界的数值，因此没有逐字段红描边；两端同源、事实一致。
- 盲区：只覆盖 1280×820 / DPR 1 / YaHei；未覆盖最终动作进行中、连接失败与清理恢复、长表单滚动与其它窗口宽度；焦点顺序按 Tab 环采集，未覆盖 Shift+Tab、方向键与鼠标焦点。`run_edit_block_reason()` 合并导致的 finalizing/cleanup 前缀措辞未覆盖，留 F 阶段/G1 复核。

## 复现与验证

使用 `.env` 中 `AUTO_TEST_PYTHON` 对应解释器运行：

```powershell
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$out = "artifacts/parity/$(git rev-parse HEAD)/test-configuration-recheck-$stamp"
& $python tools/capture_qml_widget_baseline.py --page test_configuration --test-configuration-parity --output $out
& $python test_results/pg05/F2/pixel_compare.py $out
& $python test_results/pg05/F2/parity-gate-probe.py
```

`--test-configuration-parity` 采集五态、关键矩形、状态事实与焦点顺序；任一矩形差超过 2 逻辑像素、状态事实或焦点顺序不一致时，采集目录会被删除并以非零退出。

- 本轮变化：`TestConfigurationForm.qml`（量测用 `objectName`、只读提示统一前缀）、`TestConfigurationPage.qml`（表单补 4px 顶边距以对齐混合宿主）、`quick/configuration_form.py`（频率预览刷新后通知 QML）、`tools/capture_qml_widget_baseline.py`（新增 `--test-configuration-parity`）、新增 `tools/capture_test_configuration_parity.py`。
- 门禁反证：`test_results/pg05/F2/parity-gate-probe.py` 证明对照门禁会拒绝 +3px 矩形偏移、状态事实翻转与 Tab 顺序调换（4 项检查全部通过）。
- 像素对照：`test_results/pg05/F2/pixel-compare.txt` 记录五态成对图的逐像素差异；>2 通道值的残余差异位于顶栏（阶段条/徽标文字与 y=52–53 2px 带），表单区只余 ≤2 通道值的抗锯齿边。
- 判据命令：五态采集退出码 0、最大矩形差 0/0/0/0/0；`tests.ui.test_quick_power_scan_edit` 与 `tests.ui.test_config_page` 共 73 项通过；`tools/run_tests.py --layer ui` 2,088 项通过；`tools/run_tests.py --layer integration` 通过（末行 `EXIT=0`）；`tests.test_qml_release_gate` 3 项通过（含锁定 `qmllint --max-warnings 0`）；审查复跑全量离线 `& $python tools/run_tests.py` 退出码 0（698.6 s，3,066 项 OK，10 项既有跳过：7 符号链 + 3 慢渲染）。
