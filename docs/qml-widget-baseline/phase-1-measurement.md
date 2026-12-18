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
$root = "artifacts/parity/$(git rev-parse HEAD)"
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

## 接线浮层签收（F5）

三页共用同一个接线浮层：独立窗口里是 `MeasurementDialogs.qml` 的遮罩 `Dialog` + `WiringConfirmation.qml` 内容，混合入口里是 `quick/wiring_confirmation.py` 的原生 `QDialog` 宿主；对照基准是 Widgets 的 `ConnectionDialog`（生产由 `connection_dialog_factory` 装配的同一实现）。三者的图都来自同一份 `connection_diagram_model.build_diagram`：两个 QML 宿主共用 `quick/wiring_render.py:render_wiring` 输出的 Agg 位图，原生 `ConnectionDialog` 用 `FigureCanvasQTAgg` 直接绘制同一 `Figure`。

对照条件：离屏 Qt、`QT_QUICK_BACKEND=software`、DPR 1、QML 窗口 1280×820 逻辑像素、原生父窗口 900×600、内置 Mock，`QMLLINT`/样式表同生产（`apply_theme`）。成对截图与哈希见 `test_results/pg05/F5/shots/`（`capture.json`：`qml-view-only.png`、`native-view-only.png`、`qml-confirm.png`、`native-confirm.png`），行为对照见 `test_results/pg05/F5/probe-before.json` 与 `probe-after.json`。

### 可见信息

- 查看态：标题「线损测量连接图」、两张图组合的连接图、右下角唯一动作「关闭」；确认态：标题「确认线损路径 1/2 接线」、单张图、「取消」次要 +「我已正确连接」主要。
- 查看态「关闭」在原生侧是 `variant=primary`；浮层 F5 改为 `highlighted: !confirmation`，现在同为一级按钮（确认态「取消」仍为次要）。
- 图不可用：查看态两端都在面板内显示原因文本（警示红）。确认态浮层沿用既有失败路径——不打开浮层，状态行给「无法打开接线确认：<原因>」并取消启动；原生侧则打开对话框、显示原因连同「连接图不可用时不能确认接线…」提示并禁用确认。双端一致的事实是「确认不可用」，呈现位置不同（已登记差异）。
- 原生外框差异：原生对话框有系统窗口外框和「连接说明」窗口标题；浮层是窗口内遮罩面板，用浮层标题呈现同一题目。查看态的窗口标题两端都是「线损测量连接图」。

### 确认/取消与查看语义

查看与确认始终是两个独立操作：查看态浮层没有确认按钮（`acceptWiring.visible=false`），只有「关闭」；确认态才有「我已正确连接」，且 `enabled` 绑定图真的就绪。`Workspace._act("diagram")` 走 `view_only=True` 的图类型，开始测量走确认回调，两条语义不共用。

### 键盘焦点与 Tab 环

原生对话框初始焦点在第一个动作（查看态「关闭」、确认态「取消」），Tab 在可用动作间循环，Enter 触发当前焦点动作。浮层修正后逐项相同：查看态初始焦点 `rejectWiring`（Enter 关闭）、确认态初始焦点「取消」、Tab 为「取消」↔「我已正确连接」、Enter 触发「取消」。修正前查看态初始焦点落在浮层容器、Enter 无动作（`probe-before.json`），与原生不一致；修正点在 `WiringConfirmation.qml` 的 `onVisibleChanged`（每次打开把焦点放到第一个动作）。

### Esc 与焦点恢复

Esc 关闭浮层并回传「未确认/取消」（确认态回调 `accepted=False`），关闭后键盘焦点回到打开前的焦点控件；原生 `QDialog` 的 Esc 同样返回 `Rejected` 并把焦点还给父窗口的最后焦点控件。

### 背景操作阻断

浮层 `modal: true`，`closePolicy` 只有 `CloseOnEscape`：遮罩打开时点击背景的「配置」与「开始」不生效、浮层保持打开，外面点击也不会关闭；同时 `Workspace.dialog_blocked()` 在浮层打开期间为真，模型层拒绝页面动作（点击窗口另一处只会被遮罩吞掉）。

### 图未就绪

图像提供者给不出位图时，确认按钮禁用、浮层显示「无法显示连接图」并可 Esc/取消；即使从 Python 直接调用 `wiring.finish(revision, True)` 也被拒绝（`accepted and not self._ready`），浮层保持打开。

### 退出冲突优先级

窗口关闭确认与接线确认并存时，接线确认的「已连接」不覆盖退出：`Wiring.finish` 在 `closing` 或 `closeConfirmationOpen` 期间直接返回，退出确认优先；关窗被取消后原接线浮层仍在。反向（路径 2 在退出确认期间到达）也不覆盖退出，由既有的 `_path2` 暂停/恢复承担。

### 剩余差异与盲区

- 原生窗口外框、窗口标题与浮层标题的差异（本节上文已登记）。
- 确认态渲染失败的呈现位置不同（已登记差异），原生对话框随 H11 退役，最终形态不再有该比较对象。
- 混合入口的原生 `QDialog` 宿主（`quick/wiring_confirmation.py`，把同一份 `WiringConfirmation.qml` 装进 `QDialog`）初始焦点仍在内容根项：该宿主创建内容时根项即 `visible=true`，`onVisibleChanged` 不触发，打开后 Enter 无动作，按一次 Tab 才到「取消」；原生 `ConnectionDialog` 同态焦点在「取消」、Enter 取消。该宿主文件不在本步修改范围，随 H10/H11 退役；本次未改其焦点行为（已登记焦点差异）。
- 初始焦点：原生 `QPushButton:focus` 的样式表描边在无键盘焦点环时也画，浮层的焦点框只在键盘焦点理由下画；离屏截图不体现该差异，未作逐像素签收。
- 未覆盖：真实屏幕 DPR ≠ 1、其它窗口尺寸、真实 GPU 渲染、系统级对话框外框、真实窗口激活状态下的键盘焦点；成对截图是单次固定条件采集，未做多轮哈希重复性验证。

### 验证

```powershell
& $python -m unittest tests.ui.test_wiring_confirmation -v        # Ran 7, OK
& $python tools/run_tests.py --layer ui                            # 门禁 176 OK + UI 2,089 OK
& $python tools/run_tests.py --layer integration --integration-module tests.integration.test_cable_loss_wait_cancellation --integration-module tests.integration.test_independent_configuration_wizard --integration-module tests.integration.test_simulated_run_lifecycle
```

最后一条：门禁 176 OK、UI 2,089 OK，`test_cable_loss_wait_cancellation` 3 OK、`test_independent_configuration_wizard` 54 OK（161.962 s）、`test_simulated_run_lifecycle` 9 OK（20.558 s），整体退出码 0。日志见 `test_results/pg05/F5/ui.log`、`integration.log`、`evidence.log`。

F5 的 `pg05_evidence` 规格依赖 H11 已退役的 `quick/wiring_confirmation.py`，不再在当前树复跑；当时输出见 `test_results/pg05/F5/evidence.log`。
