# PG-05 单步执行

适用于 F5 起的步骤。按根目录 [AGENTS.md](../../AGENTS.md) 从 `.env` 读取并验证 `$python`。选步和更新记录前，按公共规则 §五 运行原统计入口，保留退出码与诊断。示例：

```powershell
$plan = 'docs/PG-05双前端共享内核与Widgets退役执行计划'
powershell -NoProfile -ExecutionPolicy Bypass -File "$HOME\.config\opencode\prompt-system\check.ps1" stats . "$plan.md" --ledger "$plan-执行记录.md" --compact
& $python tools/pg05_ledger.py context F5
```

`context` 给出本步原文、该阶段判定和剩余事项、全局 open 原行与待核实表。再按编号查[计划](../PG-05双前端共享内核与Widgets退役执行计划.md)中的阶段前置、批次、出口和涉及的退役行。`stats` 子命令给出项目进度和四态计数，`open` 列全局原文。正式清账仍须核对原统计入口的未分配、多候选、升级步骤和阻断事项，不能只查 `--step`。

拆分时对照 `3ad7608`：41 步原文及偏差、待核实两表按行完全相同。原统计工具只解析 `- [x] **编号**` 格式，已补编号并用 `-exit` 排除阶段复选框。进度 41/65，199 条偏差中 open 11、fixed 63、closed 125、escalated 0。原入口退出码 2 需人工核实：D-006、013、021、041、046 仅指定阶段，D-031、034 各有两个候选步骤。后续以实时输出为准。

步骤原文在 `ledger/<阶段>.md`；[主台账](../PG-05双前端共享内核与Widgets退役执行计划-执行记录.md)保留唯一偏差表与待核实表。按全局编号续写同一表，修订追加同号行、以最后一行为准并核对重复诊断。阶段记录用 `### F5 · 标题`，写 `- 状态：`、交付与基线、修改范围、判据及反证、台账变化、`- 剩余事项：`、`- 验证缺口：` 和证据引用。

新证据归 `artifacts/pg05/<编号>/<用途>/<运行编号>/`。执行、审查、复跑分别用 `execution`、`review`、`rerun`。在 `record.md` 记录脱敏命令、环境、退出码、内容摘要和各次日志的实际路径。历史 `test_results/pg05/` 和 `test_results/parity/` 证据保留原位，复跑时改用新目录。

```powershell
& $python tools/run_tests.py --layer ui --evidence pg05/F7/execution
& $python tools/run_logged.py --group pg05/F7/review -- $python launcher.py --check
```

两个入口都自动创建唯一目录。每步记录一行：

> 影响文件 → 调用链 → 本步受影响模块（无则写无）及理由；整层出口：F8 / G6 / H12 之一；通用门禁：核证或复跑，日志位置；专项反证：错误实现、触发条件、失败信号与盲区。

## 选择门禁

按用途分三档，多模块在同一条命令里重复对应选项：

1. **开发定向（仅反馈，不能替代正式验收）**：`--focus` 可重复传入完整离线测试模块名（仅存在的 `tests.test_*`、`tests.ui.*`、`tests.integration.*` 含嵌套、`tests.unit.*`、`tests.simulation.*` 的 `test_*.py`）。先跑编译检查与依赖核对，再逐模块独立进程运行；不附加仓库门禁、全 UI、默认发现或硬件。
2. **正式验收（现有分层/全量不改）**：纯表现层无 DTO/端口改动用 `--layer ui`；真实接线按调用链选 1–3 个完整模块，逐个重复 `--integration-module`，包含全部 UI 和门禁，超过三个跑整层；边界不清、工具、启动器、后端或 DTO/端口改动用全量离线。保留计划的契约与失败路径、实际 Mock 路径、QML 发布与采集等专项判据。阶段出口运行无筛选 integration，H12 用全量覆盖。不要再单跑同版本已覆盖且有完整结果的通用门禁。
3. **独立复审定向（不能替代正式验收）**：`--review` 可重复传入模块，必须显式指定非空 `--evidence GROUP`；与 `--focus` 共用同一套定向计划。复审先人工核对同一受审输入快照（实际受审内容，不能只以 HEAD 相同替代）、完整日志、命令/环境与实际结果；证据缺失或矛盾、版本变动、门禁自身变动时按要求补跑受影响正式范围。证据应由本次运行生成并显式双跑时照做，不得用定向结果替代计划硬要求或伪装成已复用的正式证据；控制台与 `metadata.json` 的 `scope` 标明实际模式与定向模块。

```powershell
# 开发反馈：一次指定多个模块（重复 --focus）
& $python tools/run_tests.py --focus tests.ui.test_welcome_page --focus tests.test_evidence_paths

# 独立复审：必须显式给出证据组
& $python tools/run_tests.py --review tests.ui.test_welcome_page --evidence pg05/F7/review

# 正式接线子集：仍是门禁 + 全 UI + 所选模块
& $python tools/run_tests.py --layer integration --integration-module tests.integration.test_cable_loss_wait_cancellation
```

模块表（省略 `tests.integration.`；其余步骤见计划内的确切命令）：

| 接线影响 | 查验模块 |
| --- | --- |
| F5/F6 接线确认、路径 2 取消 | `test_cable_loss_wait_cancellation`，独立窗口交接加 `test_independent_configuration_wizard` |
| F7 测量启动与结果交接 | `test_main_window_flow`、`test_simulated_run_lifecycle`，独立窗口加 `test_independent_configuration_wizard` |
| F8 功放恢复 | `test_amplifier_recovery_progress`，F 出口覆盖全层 |
| H2 结果文件、工作台或向导宿主 | 按实际消费者选 `test_stage_result_file_selection`、`test_main_window_flow`、`test_quick_configuration_wizard` |

F2 既有 `integration.log` 可按 runner 模块标题与后续 `Ran …` 对应，独立向导约 159 秒、主窗口约 54 秒；该日志没有第三个约 58 秒的接线模块。按实际发现的模块和覆盖范围选择，不按耗时排除。审查独立进行：先人工核对同一受审输入快照（不能只以 HEAD 相同替代）、受审文件摘要、命令、运行时与环境、配置、完整原始输出与退出码。显式双跑、门禁本身变更、版本/基线不符、异常跳过、证据缺失或矛盾时按要求复跑受影响正式范围；不得用 `--focus`/`--review` 定向结果替代这些正式要求。专项不变量和反证独立验证。

## 复跑证据

```powershell
& $python tools/pg05_evidence.py docs/pg05/evidence/F5.json
```

每步一份版本化 JSON，参考 [F5](evidence/F5.json)。在该步受审工作树执行，历史复跑先定位到对应交付版本。`baseline` 固定为执行前完整 Git SHA；工具导出临时基线，两侧分别在隔离进程加载源码。输出记录在本步证据中，任何失败均返回非零。

- `mapping`：纯搬移必填，键值均为仓库相对 `文件.py:符号`，覆盖所涉文件两侧的函数、类和赋值。保留项同名映射，删除项另写 `deleted` 对象（旧键 → 理由）。不支持的顶层语句报错。审查核对映射与实际 diff，检查导入差异和运行时闭包。
- `renders`：涉及绘制必填，每例写唯一 `name`、`before`/`after` 的 `模块:函数`、整数 `dpr`、固定 `args`/`kwargs`。`wiring` 比较接线图及两种窗口取整；`image` 接收 QImage；`paint` 另传逻辑 `size: [宽, 高]`，自动注入 QPainter、QRectF。各关键帧分别列例，比较真实 DPR、物理尺寸、RGBA 像素 SHA-256。页面关键矩形、交互和失败路径仍按原判据另验。
- `assertions`：至少一条有区分度的反证。`same` 比较两处导入绑定的对象身份；`absent` 指定应消失的 `模块:名字`；`import` 与 `forbid` 验证独立导入闭包。新契约须有行为用例和失败路径，结构断言不能替代。新共性需求扩展版本化工具，不在证据目录另写单步脚本。
