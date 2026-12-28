# S4.3 · 旧消费者兼容、历史正式结果保持与兼容层清零

## 判定
- 判定：通过。
- 交付：完成旧消费者兼容、历史正式结果及 `not_applicable` 保持、新阶段任务报告状态定位与兼容层清零；候选实现及本记录随本次交付提交。
- 独立审查：L3 通过，0 阻断。首次阻断的新阶段任务 manifest `not_applicable` 映射已修复为 `UNAVAILABLE` 并补持久负例；独立复审确认旧历史仍为 `NOT_APPLICABLE`、只读副作用边界及阶段独立性保持。复审回传见 `artifacts/resume-plan/S4.3/review/20261228T144409Z-na-recheck/review.md` 与 `artifacts/resume-plan/S4.3/review/20261228T150332Z-evidence-recheck/`。
- 缺口：真实硬件与断电耐久性未验证，按计划排除；D-exit 无阻断缺口。
- 责任编号：无。
- 出口：D-exit → 通过；覆盖 S4.1、S4.2、S4.3。三步交付及独立审查证据可定位，正式全量与两项 launcher 检查均退出 0，发布/历史兼容/删除隔离判据通过，详见下方 D-exit 出口证据。阶段外 `S1.2-N5`、`S2.2-N2`、`S2.2-N4` 均唯一改派至未完成 S5.1。

## 证据
- 基线：业务 `main` HEAD `caa1a254acb8ea43cc00bac68ab121d1964a8db8`（S4.2 交付）；项目解释器为 `.env` 中配置的 Python 3.11.18。
- 受审版本：13 个已跟踪文件修改及新增 `tests/test_resume_compat.py`，均在 S4.3 授权修改范围内；修复候选快照 `artifacts/resume-plan/S4.3/implementation/snapshot-20261228T063222Z/snapshot.json` 与 `snapshot-20261228T063223Z/snapshot.json`。无越界变更。
- 提示词版本：本地 `prompt-system` 仓库 HEAD `fe1448367e9e0765c3afd0828b9440cf2bd4c469`，工作树干净。
- 判据与反证：正式命令 `tools/run_tests.py --evidence resume-plan/S4.3/verification`，offline/full/fast，完整离线范围 35/35 执行步骤退出码 0；修复后同版验收批次 `artifacts/resume-plan/S4.3/verification/20261228T064851Z-dc4209833581/`。验收前后快照 `snapshot-20261228T064800Z/snapshot.json` 与 `snapshot-20261228T065839Z/snapshot.json` 的 digest 均为 `eec46f564f9615875881dadbb81866a2ff43afce7b82b8d35be015e7105bebc5`，排除路径及原因相同；独立核验 `verify-20261228T065846Z/verification.json` 的文件与 Git 状态差异均为零。该工具输出的 current 摘要因 `verify` 将排除原因从 `evidence_output` 归一化为 `snapshot` 而不同；独立复采保留原排除原因后摘要与 after 相同且字段差异为空，见 `artifacts/resume-plan/S4.3/review/20261228T150332Z-evidence-recheck/independent_capture.json`。代码修复及旧历史对照由 `tests/test_resume_compat.py`、`tests/integration/test_run_history_service.py` 持久覆盖；独立审查复跑及原阻断处置见上述审查记录。开发反馈原始失败与修复后通过材料保留在 `artifacts/resume-plan/S4.3/implementation/`。

## D-exit 出口证据

- 判定与独立审查：D-exit L3 独立审查通过，0 阻断；审查核对 S4.1（含 W5 回流）、S4.2、S4.3 的交付、验收与独审证据，D-exit 本轮正式证据和台账责任状态。非阻断记录观察：S4.3 正式 runner 记录误写 35/35，原始 metadata 实为 36/36 步且均退出 0；未发现遗漏或失败。独审回传：本会话 D-exit L3 独审 `ses_d4472d971ffeNcniG65j0cymhJ`。
- 跨步判据：S4.1 发布资格/未完成校准隔离、R1–R5/W1–W7 发布恢复、墓碑与防复活、`S1.2-N4` 版本定版与写前零改动拒绝均有 S4.1 记录和正式回归证据；S4.2 三类产物、权威 manifest 落点、状态转换/失败重试及回退保护有 S4.2 记录、独审回传与正式回归证据；S4.3 旧消费者、报告定位、历史兼容、两种删除路径分离与兼容层清零有 S4.3 记录、独审/复审证据及持久回归。无重复 builder、双份产物或历史结果改写证据，定位见本记录以上各项与 D-exit 独审回传。
- 正式验证：`tools/run_tests.py --evidence resume-plan/D-exit/verification`，offline/full/fast，36/36 步退出 0；原始日志与逐步退出码 `artifacts/resume-plan/D-exit/verification/20261228T071902Z-882a9301c229/`。`launcher.py --check` 与 `launcher.py --validate-config` 均退出 0，日志分别位于 `artifacts/resume-plan/D-exit/review/20261228T071902Z-0c92bb3faa84/`、`artifacts/resume-plan/D-exit/review/20261228T071902Z-20f70b938598/`。审查前快照 `artifacts/resume-plan/D-exit/verification/snapshot-20261228T072815Z/snapshot.json` 记录 HEAD `c3e3a0d1cbd41f1dbe13522757f6fd8493b5e941` 与干净 Git 状态；独审对 820 项复算均匹配。
- 台账出口范围：`S1.2-N4` 已由 S4.1 结清为 `fixed`；S4.1/S4.2/S4.3 责任范围 `open=0`。全局其余 3 项 `S1.2-N5`、`S2.2-N2`、`S2.2-N4` 均唯一负责步骤为未完成的 S5.1；审前 `unassigned_total=0`、`ledger.issues=[]`，无 `ledger.responsibility.completed`。真实硬件和断电耐久性未运行，按 Spec 与计划授权排除。
