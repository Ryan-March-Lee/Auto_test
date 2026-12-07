# 阶段 1 · 仪表发现页验收

## 基准与静态对照

- 修改前：阶段 0 的 [发现页 Widgets](../phase-0-final/discovery-widgets.png) 与 [发现页 QML](../phase-0-final/discovery-qml.png)，以及本页开工时复现的差异（见下文“已处理差异”）。修改后的生产窗口：[Widgets](discovery-widgets.png)、[QML](discovery-qml.png)，见 [PNG 哈希](sha256.json)。
- 采集基于 `80ca9080498d69c7ec3ee3e8d1cf4d04b74f68dd` 之后的工作树（本页全部改动尚未提交）。两端使用同一 Windows 屏幕、1280×820 逻辑像素客户区、96 DPI、DPR 1、Microsoft YaHei UI 9.5 pt 应用字体、Qt 6.11.2、Qt Quick 软件渲染；每个入口使用独立临时数据根，从同一 bundled Mock 派生。静态截图在四台可选设备已选中、一台未知设备不可选的同一状态下取得，指针在窗口之外。
- 复现命令（仓库根，输出目录须为新目录）：

```powershell
$line = Select-String -LiteralPath .env -Pattern '^AUTO_TEST_PYTHON=' | Select-Object -First 1
$python = ($line.Line -split '=', 2)[1].Trim().Trim('"').Trim("'")
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw 'Configured Python interpreter not found' }
$output = "test_results/parity/$(git rev-parse HEAD)-discovery"
& $python tools/capture_qml_widget_baseline.py --page discovery --output "$output/static"
& $python tools/capture_discovery_interaction.py --output "$output/interaction"
```

下表为生产窗口坐标 `(x, y, 宽, 高)`；逐项容差 2 个逻辑像素，实测全部为 0。原始量测在 [交互元数据](interaction/metadata.json) 中。

| 对象 | Widgets 与 QML 实测 | 最大差 |
| --- | --- | --- |
| 结果区（有结果） | `(66, 32, 1148, 614)` | 0 |
| 第 1–5 张卡片 | `(145/345/545/745/945, 46, 190, 252)` | 0 |
| 动作行 | `(78, 308, 1124, 46)` | 0 |
| 全选 | `(543, 308, 86, 46)` | 0 |
| 下一步 | `(639, 308, 99, 46)` | 0 |
| 返回 | `(1146, 315, 56, 32)` | 0 |
| 结果区（未查找） | `(66, 283, 1148, 527)` | 0 |
| 查找设备卡片 | `(545, 426, 190, 252)` | 0 |
| 等待牌堆舞台 | `(430, 382, 420, 340)` | 0 |
| 扫描网段输入框 | `(439, 155, 160, 36)` | 0 |
| 扫描方式下拉框 | `(700, 155, 218, 36)` | 0 |
| 动作行（未查找） | `(78, 686, 1124, 46)` | 0 |

整页对照的残余差异为 3,888 个像素超过 2 级（全页 1,049,600 像素，平均绝对差 `0.089` 级），其中约 2,524 个像素来自 QML 独有的右上角悬浮动效开关（见“有意保留的差异”）。其余残余是文字抗锯齿与投影边缘：

- 卡片正文、状态行与页头文字的边缘抗锯齿（整页文字覆盖区域内最大差 11–12 级）；
- 扫描行文字与下拉框文字的 1px 抗锯齿差（QComboBox 的下拉箭头与文字在 QML 里是另一套字形缓存，实测矩形与起笔列一致）；
- “查找设备”卡片本体：卡片、光带、扫描线、粒子、两行字与描边逐项来自同一份 `scan_card.paint_scan_card`，整张卡在冻结动画后最大差 2 级、0 个像素超过 2 级。

## 已处理差异

开工时两端在生产窗口上的实测差异与处理：

| 差异 | 处理 |
| --- | --- |
| 卡片正文整体偏上 11–15px、仪器图偏小、未选中图仍是彩色 | `InstrumentCard.qml` 改为 `CardFrontPainted`（`QQuickPaintedItem`），内部直接调用 `card_assets.render_card_front`；行位置由 `device_cards.card_row_plan` 算定，仪器图按主体包围盒等比放入、未选中时去色。 |
| 卡片没有独立的状态行高度与选中态底色 | 同一份 `render_card_front` 负责，行高与 `_status_line_height()`、选中/未选中底色与 QSS 一致。 |
| “全选”/“下一步”胶囊的蓝色填充溢出圆角，是硬直边方块 | `ActionPill.qml` 改为 `ActionPillPainted`（`QQuickPaintedItem`），调用与 `action_button.AnimatedActionButton` 同一份画法：圆形色块按胶囊轮廓裁剪。 |
| 描边胶囊（“全选”）外沿比 Widgets 细 1–2px | 笔宽 `w` 沿轮廓居中落笔，QML 的 `Rectangle` 边框只在内侧，因此矩形外扩 `w`；实测外沿 `549–622`（Widgets 同值）。 |
| “全选”落在 542.5，Widgets 543 | 居中位置取整（Widgets 的 `QHBoxLayout` 把半个像素进位到整数）。 |
| 等待牌堆静止时只叠正放，扫描中不摊开 | 新增 `WaitDeckPainted` + `scan_card.wait_poses_at` 纯函数；Widgets 的 `ScanWaitStack` 与 QML 牌堆都读它，摊开、停顿、捻牌、叠回逐刻一致。 |
| 等牌堆时 QML 状态行写“正在查找设备…”，Widgets 写“… 192.168.1.0/24” | 扫描状态写成与 `LOADING_TEXT` 同一条（含网段与进度）。 |
| 空态只写“未发现设备”且是橙色 | 文案改为与 `_results_message` 相同的一句处置建议；颜色改为 `QLabel[role="hint"]` 的次要文字色。 |
| “查找设备”卡片投影四边都露出，Widgets 只露左右与上方 | Widgets 的覆盖层下沿落在父控件底边，投影下沿被裁；QML 用同样大小的裁剪覆盖层加 `CardShadowPainted` 的四边 inset 重现。 |
| 返回按钮宽 54px（Widgets 56px） | `MeasurementButton.qml` 的隐式宽度改为 QSS 的 `sizeHint` 公式（左右 14 + 两侧 1px 描边），并声明 `ghost` 层级。 |
| 返回欢迎页链接中心落在 612，Widgets 613 | 居中位置取整到与 Widgets 同一像素列。 |
| 扫描网段 / 扫描方式文字起笔列差 2–3px | 输入框与下拉框的左内边距按 Widgets 实测起笔列调齐（`12` / `10`）。 |

**有意保留的差异**：QML 保留右上角悬浮动效开关（阶段 1 欢迎页记录已说明：欢迎页隐藏、后续向导页仍可操作），Widgets 入口没有这个控件，因此整页对照在 `(1150, 0)` 右上角有约 2,524 像素差。

## 控件状态与动效

下列图片从同尺寸的生产窗口裁取同一个矩形（等待牌堆整段舞台外扩 12px），不缩放。等待牌堆的四个关键帧在两端冻结同一个 `elapsedMs`（0 / 260 / 640 / 1300 ms，一整轮 2140 ms）；“查找设备”卡片在两端冻结同一组 `ambient` / `particlePhase`（0 / 0 与 0.45 / 0.8）。

| 状态 | Widgets | QML |
| --- | --- | --- |
| 未查找 | [静止](interaction/widgets-idle.png) | [静止](interaction/qml-idle.png) |
| 查找设备卡片，环境光起点 | [起点](interaction/widgets-prompt-0-0.png) | [起点](interaction/qml-prompt-0-0.png) |
| 查找设备卡片，扫描线中段 | [中段](interaction/widgets-prompt-45-80.png) | [中段](interaction/qml-prompt-45-80.png) |
| 等待牌堆，叠在原样（0 ms） | [叠起](interaction/widgets-deck-0.png) | [叠起](interaction/qml-deck-0.png) |
| 等待牌堆，摊开中段（260 ms） | [摊开](interaction/widgets-deck-260.png) | [摊开](interaction/qml-deck-260.png) |
| 等待牌堆，摊满（640 ms） | [摊满](interaction/widgets-deck-640.png) | [摊满](interaction/qml-deck-640.png) |
| 等待牌堆，叠回中段（1300 ms） | [叠回](interaction/widgets-deck-1300.png) | [叠回](interaction/qml-deck-1300.png) |
| 结果，未选 | [结果](interaction/widgets-results.png) | [结果](interaction/qml-results.png) |
| 结果，全选后 | [全选](interaction/widgets-selected.png) | [全选](interaction/qml-selected.png) |
| 空结果 | [空态](interaction/widgets-empty.png) | [空态](interaction/qml-empty.png) |

快照对照结果：

- “查找设备”卡片冻结后 **0 个像素超过 2 级、最大差 2 级**：卡面、四条光带、扫描线、六个粒子、渐变标题与副标题、3px 描边全部同源。
- 等待牌堆静止帧（0 ms）整张同时差 35 像素、最大 22 级；摊开 / 叠回的中间帧主要差异在旋转后的边缘抗锯齿（每帧约 0.7–0.9 级平均绝对差，最大 102–115），端点、角度、扇形宽度与两端完全一致（蓝角标包围盒相同，`deck-640` 右侧多出 2px 来自 QML 1px 的抗锯齿覆盖）。
- 结果态与全选态：动作行、返回按钮、文字与卡片 0 差；残余 175 / 203 个像素来自卡片圆角与投影边缘。

## 交互回归

- 扫描 → 等待牌堆（至少完整一轮）→ 发牌/翻牌 → 结果 → 全选 → 下一步：两端都经 `wizard.discovery` / 页面 `request_*` 进入同一业务接口，`apply` 后进入仪器排布页。QML 与 Widgets 的逐张选择、全选、返回（重设扫描）在 `tests/integration/test_independent_configuration_wizard.py` 与 `tests/integration/device_discovery/*` 覆盖，未改断言。
- 空结果：两端都显示“未发现设备，可调整网段或扫描方式后重新查找”，返回后重新出现“查找设备”卡片；扫描网段/扫描方式在空态与空结果之间保持原值。
- 动效开关：本次把等待牌堆的“推进毫秒”与“查找设备”卡片的粒子相位改成根属性，截图工具可以冻结两端同一帧；正常运行时两者仍按 `scan_card` 的时长走，不受开关影响（Widgets 的牌堆同样没有开关）。
- 清除结果（返回）不再让 QML 窗口失效：见“实现备注”。

## 实现备注

- `CardFrontPainted` / `ScanCardPainted` / `WaitDeckPainted` / `ActionPillPainted` 把整块绘制搬进 `QQuickPaintedItem`，因此 QML 与 Widgets 读同一份绘制函数，不再各自维护第二套行高、图片算法、圆角裁剪与时间轴。
- 绘制项在 `paint()` 里**不建位图、不访问窗口**：位图在属性/尺寸变化时重建，屏幕像素比只问 `QGuiApplication.primaryScreen()`。开工时在 `paint()` 里调用 `render_card_front` 并读 `self.window()`，清空结果（卡片随模型销毁）会让 Qt 在窗口析构中重入、把整个 `QQuickWindow` 一并销毁；这条约束写在 `card_paint_types.py` 的模块说明里。
- `scan_card.wait_open_amounts_at` / `wait_poses_at` 现在是纯函数，Widgets 的 `ScanWaitStack` 与 QML 的 `WaitDeckPainted` 共用；`tests/ui/test_quick_wait_deck.py` 断言两端姿态逐刻相等。

## 验证

```powershell
& $python tools/run_tests.py --layer ui
& $python tools/run_tests.py --layer integration
& $python tools/run_tests.py
```

- `--layer ui`：1,358 项通过（含新增 `tests/ui/test_quick_wait_deck.py`），仓库门禁（架构依赖、呈现边界、异常分类、静态质量、QML 发布门禁、运行时依赖契约、控件清理）全部通过。
- `--layer integration`：全部模块通过（每个 `tests/integration` 模块独立进程）。
- 全量离线套件 `tools/run_tests.py`：编译检查、依赖锁校验、仓库门禁、`tests/ui` 与全部 `tests/integration` 模块通过。记录期间出现的 `test_rebinding_power_supplies_keeps_unsaved_power_edits`（`KeyError: 'DP8B1519'`）与本页无关，来自上游 `6b7213a`“应用设备选择时整批替换电源集合”与两条仍按旧行为断言的用例；这些断言已改写为新规则（见“剩余差异”）。2026-12-07 复跑为 4,740 项通过、10 项跳过。
- 锁定 `qmllint --max-warnings 0`（全部 `presentation/qt/quick/**/*.qml`）通过；QML 发布隔离加载门禁随 `--layer ui` 一起通过。
- `launcher.py --check` 与 `launcher.py --validate-config` 均通过（配置校验只报告既有的模拟绑定警告）。

## 剩余差异

- 右上角悬浮动效开关：QML 有、Widgets 无（阶段 1 欢迎页记录里的既定差异，保留）。
- 等待牌堆与两张卡片的旋转/投影边缘抗锯齿：两端渲染路径不同（Qt Widgets 直接画到窗口，QML 经场景图合成），只能逐像素逼近到最大差 ~115 级，几何与端点一致。
- 空态提示文字的抗锯齿差 0 级；`QComboBox` 下拉箭头有 1–2px 抗锯齿差。
- 本页未引入新的业务规则、未改默认入口、未删除 Widgets 回退代码。
- 电源集合的整批替换（上游 `6b7213a`）曾让两条集成用例按旧行为断言而失败：`test_rebinding_power_supplies_keeps_unsaved_power_edits` 抛 `KeyError: 'DP8B1519'`，`test_unbound_supply_can_be_removed_from_the_plan_in_qml` 找不到 `DP8B1519_CH2_role`。两条断言已改写为描述新规则（失去绑定的电源卡片离开页面，其计划/漏极引用留在文档里交给正式校验）；前者保留原名，后者更名为 `test_unbound_supply_leaves_the_card_wall_but_stays_in_the_plan_in_qml`。本页未改产品代码。

## 结论

仪表发现页通过单页门槛：成对截图与几何对照（关键矩形全部 0 差）、五态覆盖（未查找 / 查找中 / 结果 / 全选 / 空态）、等待牌堆与“查找设备”卡片的双端关键帧、交互回归与 QML 门禁均通过。下一页面按路线图为仪器排布页。
