# S4.3 · 旧消费者兼容、历史正式结果保持与兼容层清零

## 判定
- 判定：通过。
- 交付：完成旧消费者兼容、历史正式结果及 `not_applicable` 保持、新阶段任务报告状态定位与兼容层清零；候选实现及本记录随本次交付提交。
- 独立审查：L3 通过，0 阻断。首次阻断的新阶段任务 manifest `not_applicable` 映射已修复为 `UNAVAILABLE` 并补持久负例；独立复审确认旧历史仍为 `NOT_APPLICABLE`、只读副作用边界及阶段独立性保持。复审回传见 `artifacts/resume-plan/S4.3/review/20261228T144409Z-na-recheck/review.md` 与 `artifacts/resume-plan/S4.3/review/20261228T150332Z-evidence-recheck/`。
- 缺口：真实硬件与断电耐久性未验证，按计划排除；D-exit 尚未触发，待 S4.1、S4.2、S4.3 交付后单独核验。
- 责任编号：无。
- 出口：D-exit 未触发。

## 证据
- 基线：业务 `main` HEAD `caa1a254acb8ea43cc00bac68ab121d1964a8db8`（S4.2 交付）；项目解释器为 `.env` 中配置的 Python 3.11.18。
- 受审版本：13 个已跟踪文件修改及新增 `tests/test_resume_compat.py`，均在 S4.3 授权修改范围内；修复候选快照 `artifacts/resume-plan/S4.3/implementation/snapshot-20261228T063222Z/snapshot.json` 与 `snapshot-20261228T063223Z/snapshot.json`。无越界变更。
- 提示词版本：本地 `prompt-system` 仓库 HEAD `fe1448367e9e0765c3afd0828b9440cf2bd4c469`，工作树干净。
- 判据与反证：正式命令 `tools/run_tests.py --evidence resume-plan/S4.3/verification`，offline/full/fast，完整离线范围 35/35 执行步骤退出码 0；修复后同版验收批次 `artifacts/resume-plan/S4.3/verification/20261228T064851Z-dc4209833581/`。验收前后快照 `snapshot-20261228T064800Z/snapshot.json` 与 `snapshot-20261228T065839Z/snapshot.json` 的 digest 均为 `eec46f564f9615875881dadbb81866a2ff43afce7b82b8d35be015e7105bebc5`，排除路径及原因相同；独立核验 `verify-20261228T065846Z/verification.json` 的文件与 Git 状态差异均为零。该工具输出的 current 摘要因 `verify` 将排除原因从 `evidence_output` 归一化为 `snapshot` 而不同；独立复采保留原排除原因后摘要与 after 相同且字段差异为空，见 `artifacts/resume-plan/S4.3/review/20261228T150332Z-evidence-recheck/independent_capture.json`。代码修复及旧历史对照由 `tests/test_resume_compat.py`、`tests/integration/test_run_history_service.py` 持久覆盖；独立审查复跑及原阻断处置见上述审查记录。开发反馈原始失败与修复后通过材料保留在 `artifacts/resume-plan/S4.3/implementation/`。
