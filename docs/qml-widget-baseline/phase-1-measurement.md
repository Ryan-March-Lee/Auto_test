# 阶段 1 · 三个测量页复测

- [线损](phase-1-cable-loss/README.md)
- [驱动映射](phase-1-driver-mapping/README.md)
- [功放](phase-1-amplifier/README.md)

三页共用工作台外壳、运行控制台、控制面、最近状态、结果面、图表和接线浮层。实现集中在 `presentation/qt/quick/MeasurementWorkspace.qml`、`WorkspaceTopBar.qml`、`RunConsole.qml`、`StatusLine.qml`、`MeasurementSurface.qml`、`MeasurementControls.qml`、`MeasurementButton.qml`、`MeasurementResults.qml`、`ReadoutGlass.qml`、`PlotFrame.qml`、`MeasurementDialogs.qml`、`measurement_session.py` 和 `wiring.py`。

空态来自两个生产窗口装配后的同一 bundled Mock。采集器使用已有加载接口读取校准及线损文件，通过控制器信号注入固定频点、等待、完成和失败状态。完整 Mock 测量、归档和交互由 `tests/integration/test_independent_configuration_wizard.py` 和 Widgets 的测量工作台集成用例覆盖。静态图表区域和控件以窗口客户区坐标比较。采集的失败图在 Widgets 错误消息框关闭后的等效状态取样，QML 的错误详情进入最近状态。接线图取样包含生产窗口各自的模态呈现。

动效截图使用各入口运行时的事件循环。中帧受 Agg 渲染及截图耗时影响，元数据保留实际取帧时间、偏移和不透明度。端点、切换方向、反向打断和关闭动效终态通过对照，中帧存在进度差。

原始截图及量测保存在各页目录。`baseline.json` 中的 `measurementParity` 保存扩展截图、动效时刻和控制状态，`geometry.json` 保存双端矩形及逐项差值。原始阶段 0 字段供追溯修改前的差异。

## 复现

从仓库根目录执行，每次使用新的输出目录。

```powershell
$entry = Get-Content .env | Where-Object { $_ -like '*AUTO_TEST_PYTHON=*' } | Select-Object -First 1
$python = ($entry -split '=', 2)[1].Trim().Trim('"').Trim("'")
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw 'Configured Python interpreter not found' }
$root = "test_results/parity/$(git rev-parse HEAD)"
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
foreach ($page in @('cable_loss', 'driver_mapping', 'amplifier')) {
    & $python tools/capture_qml_widget_baseline.py --page $page --measurement-parity --output "$root/phase-1-$page-$stamp"
    if ($LASTEXITCODE) { throw "Capture failed for $page" }
}
& $python tools/capture_qml_widget_baseline.py --page amplifier --measurement-parity --no-driver --output "$root/phase-1-amplifier-no-driver-$stamp"
```

## 回归结果

- `tools/run_tests.py` 的编译、锁定校验、根目录门禁、单元、仿真、UI 和独立 QML 的 44 项集成测试均通过。运行器在 `test_main_window_flow` 的电源重绑用例退出，后续接线模块按相同的逐模块隔离方式补跑。
- 全量与补跑合计 4,475 项通过、10 项跳过、2 项失败。两项电源配置失败在干净的 `e1be8c4` 上均可复现。`test_rebinding_power_supplies_keeps_unsaved_power_edits` 抛出 `KeyError: 'DP8B1519'`，`test_unbound_supply_can_be_removed_from_the_plan_in_qml` 找不到 `DP8B1519_CH2_role`。（后续修正：两项失败源于上游 `6b7213a` 的电源集合整批替换规则与旧断言冲突，相关断言已按新规则改写，用例不再失败。）
- 锁定 `qmllint --max-warnings 0`、QML 发布边界和隔离加载门禁均通过。`launcher.py --check`、`launcher.py --validate-config` 均通过，配置校验报告既有模拟绑定警告。本机项目环境按现有 `requirements.lock.txt` 补齐了 5 项缺失依赖。
- 最终编译、依赖核对和指定的 138 项架构、表现层、质量与 QML 发布门禁通过。测试日志位于 `C:\Users\dell\OneDrive\opencode` 的 `phase1-measurement-verification.log`、`phase1-measurement-offline-remainder.log` 和 `phase1-measurement-final-gates.log`。
