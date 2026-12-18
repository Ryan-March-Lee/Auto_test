# 阶段 1 · 仪表发现页验收

## 基准与静态对照

- 修改前：阶段 0 的 [发现页 Widgets](../phase-0-final/discovery-widgets.png) 与 [发现页 QML](../phase-0-final/discovery-qml.png)，以及本页开工时复现的差异（见下文“已处理差异”）。修改后的生产窗口：[Widgets](discovery-widgets.png)、[QML](discovery-qml.png)，见 [PNG 哈希](sha256.json)。
- 采集基于 `80ca9080498d69c7ec3ee3e8d1cf4d04b74f68dd` 之后的工作树（本页全部改动尚未提交）。两端使用同一 Windows 屏幕、1280×820 逻辑像素客户区、96 DPI、DPR 1、Microsoft YaHei UI 9.5 pt 应用字体、Qt 6.11.2、Qt Quick 软件渲染；每个入口使用独立临时数据根，从同一 bundled Mock 派生。静态截图在四台可选设备已选中、一台未知设备不可选的同一状态下取得，指针在窗口之外。
- 复现命令（仓库根，输出目录须为新目录）：

```powershell
$line = Select-String -LiteralPath .env -Pattern '^AUTO_TEST_PYTHON=' | Select-Object -First 1
$python = ($line.Line -split '=', 2)[1].Trim().Trim('"').Trim("'")
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw 'Configured Python interpreter not found' }
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$output = "artifacts/parity/$(git rev-parse HEAD)-discovery-$stamp"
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

### 动效关键帧（2026-12-15 F4 补齐）

**复核既有 20 张。** `interaction/` 里原有的 20 张（未查找 / 查找设备卡片 2 帧 / 等待牌堆 4 帧 / 结果 / 全选 / 空态）由提交 `dbfd09d`（`feat: 完成阶段 1 仪表发现页的 QML 视觉与交互对齐`）引入（20 张的 `git log -1` 均为该提交，工作树内未被修改），本记录在本次之前最近一次改动为 `77e4ad1`（仅文档）。F4 用同一工具、同一条件下重采，20 张与归档逐字节相同（SHA-256 相同），因此沿用原图并登记其来源提交。

**无法复现的部分。** 旧路线图（2026-12-11 现状复核）记载的发牌关键帧存放在本地临时目录 `C:\Users\dell\OneDrive\opencode\animation-check\`（Widgets/QML 各 300/800/1500 ms）。该目录现为空目录，没有原图、原采集提交或哈希可核，故按共享时间轴重新采集发牌、翻牌、收牌与发现↔排布往返的关键帧（22 对、44 张，`interaction/{widgets,qml}-*.png`）；旧记录“落点、翻面顺序与牌背画面一致”由新帧逐项复核。真实卡面飞行已由提交 `ed16bd8` 解决（`RackCardFlightPainted` 按真实设备数据调用 `render_card_front`），本步只补 `to-rack` / `from-rack` 证据，未改产品代码。

**采集与冻结。** 条件同上文静态对照（1280×820 逻辑像素、96 DPI、DPR 1、Qt 6.11.2、Qt Quick 软件渲染、内置 Mock、独立临时数据根）。两端冻结同一个 `elapsed` 毫秒：发牌/翻牌/收牌读共享 `card_deal_scene.DealScene`，发现↔排布读共享的 700 ms OutCubic 卡片飞行时钟（QML `wizardCardTransition` 的 `progress`，Widgets `board._animation.setCurrentTime()`）。取帧时刻与时长写入 [`interaction/metadata.json`](interaction/metadata.json) 的 `motion` 段。

| 帧组（Widgets / QML 同名） | 取帧时刻（ms） | 触发动作 | 时长 |
| --- | --- | --- | --- |
| 发牌 `deal-000/200/400/600` | 发牌 0 / 200 / 400 / 600 | 等待牌堆满一轮（`finish_cycle()` / `waitCycleFinished()`）后结果返回开始发牌 | 发牌 320 ms/张、间隔 70 ms、静置 140 ms → 结束 600 ms |
| 翻牌 `flip-800/1000/1075` | 740（发牌结束 + 静置）起 | 同一时间轴 | 翻牌 260 ms/张、间隔 105 ms → 结束 1420 ms |
| 收牌 `return-000/235/470/730`、`return-end` | 0 / 235 / 470 / 730；终态 | 结果页点「返回」（`panel.back_btn.click()` / `discoveryClear`） | 翻回 230 ms/张、间隔 60 ms → 470 ms；飞回 300 ms/张、间隔 55 ms → 共 990 ms |
| 发现 → 排布 `to-rack-000/160/350/600`、`to-rack-end` | 0 / 160 / 350 / 600；终态 | 结果页点「下一步」（`connection_page.request_next()` / `discoveryApply`） | 700 ms OutCubic |
| 排布 → 发现 `from-rack-000/160/350/600`、`from-rack-end` | 0 / 160 / 350 / 600；终态 | 排布页点「返回」（`rack_page.back_btn.click()` / `rackBack`） | 700 ms OutCubic，同一时钟反向 |

**反向与动效关闭行为。**

- 反向：排布 → 发现是去程同一个 700 ms OutCubic 时钟的返程（QML 由 `wizardCardFlightClock` 暂停后改 `progress`，Widgets 暂停 `board._animation` 后 `setCurrentTime(ms)`）；采样时刻与 [`phase-1-rack/`](../phase-1-rack/README.md) 的 0/160/350/600 对齐。收牌也不是发牌的倒放：它是 `DealScene` 的返回时间轴，先逐张翻回牌背（0→470 ms），再逐张飞回「查找设备」卡片位（470→990 ms），终点与 `idle` 逐字节相同。
- 动效关闭：QML 的右上角动效开关关掉后，扫描结果直接落到可交互结果态（`states.motionOffDealStarted=false`、`motionOffInteractive=true`、`motionOffRows=5`），清空立即完成（`motionOffClearRunning=false`、`motionOffClearRows=0`），中间帧不出现；静态 `results` / `selected` / 空态与往返终态也在开关关闭条件下采集（`wizard.motionEnabled=False`），与旧 20 张同条件。Widgets 入口没有这个开关（`motionSwitchAvailable=false`），发牌/收牌恒播，宿主 `finish()` 才直接到终态。等待牌堆与「查找设备」卡片的环境光/粒子不受开关影响（见上节）。返回发现页后，结果与全选 4 张保留（`states.afterReturnRows=5`、`afterReturnDealRunning=false`；`from-rack-end` 与 `selected` 两端逐字节相同）。

**快照对照**（22 对新增帧，`test_results/pg05/F4/pixel-compare.txt`；每帧 1,049,600 像素；开关区/带内细项见 `test_results/pg05/F4/pixel-details.txt`）：

- 平均绝对差 0.07–0.58 级；除 `to-rack-end`（排布页，无该开关）外，每帧恒有的 2,524 个 >2 级像素来自 QML 独有右上角动效开关（既有差异；bbox `1186,12–1267,43`）。
- 中间帧的投影带与翻转放大：QML 的发牌场景在卡片上下沿画投影（y≈40–46 与 y≈298–310，x 145–1135）；`deal-400`/`deal-600`/`return-000` 带内 >16 为 3.1–7.7 千像素、带内最大差 77 级，Widgets 同一位置是面板底色；卡片本体与上下沿位置逐像素相同（x=500 取样：上沿 y=46、下沿 y=298 两端同值）。`flip-800/1000/1075` 与 `return-235` 的带内 >16 为 5.8–8.1 千、最大差 201–226 级，另含 `DealScene._paint_flip` 的翻转高度放大 `grow = 1 + 0.04·sin(π·p)`（卡边移入带内），不全是投影带。静态 `results` / `selected` 带内 0 个 >16（最大 5 级）。
- 收牌 470 ms 帧（翻回结束、飞回起点）除动效开关外 0 个像素 >2；收牌终态 `return-end` 与 `idle` 同端逐字节相同；跨端 `return-end` 对 `idle` 的 >2 像素 2,683 = 2,524（动效开关）+ 159（y≈156–189 扫描行文字/下拉框文字抗锯齿，与 `idle` 跨端差相同），其中 >16 为 34 个（最大差 146）。
- 飞行/翻转中的卡片轮廓与页头、按钮文字是既有的插值/字形抗锯齿差（与静态记录同源）；`to-rack-end` 的差属于已签收的排布页像素差（见 `phase-1-rack/`）。`from-rack-end` 除动效开关外与同端 `selected` 完全相同。
- `sha256.json` 66 项（2 张静态 + 64 张交互）与归档文件逐项一致（`test_results/pg05/F4/verify_hashes.py`）。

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
- F4 复采（2026-12-15）：`& $python tools/capture_discovery_interaction.py --output test_results/parity/cb5ec12/discovery-interaction` 退出码 0（64 张 PNG + `metadata.json`，`test_results/pg05/F4/final-capture.log`）；两次独立复跑（`trial8`/`trial9`）的 64 张 PNG 与 `metadata.json` 逐字节一致。`& $python -m unittest tests.integration.test_independent_configuration_wizard -v` → `Ran 54 tests in 145.763s`、`OK`（`test_results/pg05/F4/integration-wizard.log`）。`& $python test_results/pg05/F4/verify_hashes.py test_results/pg05/F4/hashes.txt` → `entries=66 assets=66 mismatched=0 missing=0 unlisted=0`；`compare_capture.py` → `compared=64 mismatched=0 new=0`。（全量复跑与采集日志见 `test_results/pg05/F4/`。）

## 剩余差异

- 右上角悬浮动效开关：QML 有、Widgets 无（阶段 1 欢迎页记录里的既定差异，保留）。
- 等待牌堆与两张卡片的旋转/投影边缘抗锯齿：两端渲染路径不同（Qt Widgets 直接画到窗口，QML 经场景图合成），只能逐像素逼近到最大差 ~115 级，几何与端点一致。
- 空态提示文字的抗锯齿差 0 级；`QComboBox` 下拉箭头有 1–2px 抗锯齿差。
- 发牌/翻牌/收牌的中间帧：QML 的发牌场景在卡片上下沿画出投影带（y≈40–46 与 y≈298–310，带内最大差 77 级；翻牌帧另含 `_paint_flip` 的 +4% 高度放大，最大差 201–226 级），Widgets 同一位置为面板底色；卡片本体与上下沿位置逐像素相同，静态结果/全选带内 0 个 >16（F4 登记，未改渲染代码）。
- 发现↔排布往返终态：`to-rack-end` 的像素差属于已签收的排布页既有像素差（见 `phase-1-rack/`）；中间帧的差来自飞行层真实卡面边缘的插值抗锯齿与动效开关。
- 本页未引入新的业务规则、未改默认入口、未删除 Widgets 回退代码。
- 电源集合的整批替换（上游 `6b7213a`）曾让两条集成用例按旧行为断言而失败：`test_rebinding_power_supplies_keeps_unsaved_power_edits` 抛 `KeyError: 'DP8B1519'`，`test_unbound_supply_can_be_removed_from_the_plan_in_qml` 找不到 `DP8B1519_CH2_role`。两条断言已改写为描述新规则（失去绑定的电源卡片离开页面，其计划/漏极引用留在文档里交给正式校验）；前者保留原名，后者更名为 `test_unbound_supply_leaves_the_card_wall_but_stays_in_the_plan_in_qml`。本页未改产品代码。

## 结论

仪表发现页通过单页门槛：成对截图与几何对照（关键矩形全部 0 差）、五态覆盖（未查找 / 查找中 / 结果 / 全选 / 空态）、等待牌堆与“查找设备”卡片的双端关键帧、交互回归与 QML 门禁均通过。下一页面按路线图为仪器排布页。
