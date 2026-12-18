# 计划证据落点约定（样例）

本文件是 `tests/test_evidence_paths.py` 的最小样例，只演示计划文档的两条约定：

- 未完成步骤的新证据只能指向 `artifacts/`，不得指向受保护的 `test_results/`。
- 共享证据落点规则在计划内写明一次，步骤正文按同一规则引用。

真实 PG-05 计划已退役；该约定仍适用于后续执行计划，故以本样例保留回归判据。

## Steps

- [x] **B1** 已完成示例步骤。
- [ ] **B2** 未完成示例步骤。

## 执行约定与技术边界

所有新执行、审查与复跑证据统一写到 `artifacts/pg05/<步骤>/<用途>/<运行编号>/`，用途用 `execution`、`review` 或 `rerun` 区分。测试日志使用 `tools/run_tests.py --evidence pg05/<步骤>/execution`，其他命令使用 `tools/run_logged.py --group pg05/<步骤>/review -- <程序> <参数...>`。

### B1 · 已完成示例步骤

- [x] **B1** 完成。
- **证据落点**为 `artifacts/pg05/B1/execution/`。

### B2 · 未完成示例步骤

- [ ] **B2** 待执行。
- **证据落点**为 `artifacts/pg05/B2/execution/`。
- **审查判据**为以下任一条不成立即判本步失败：命令判定日志位于 `artifacts/pg05/B2/review/`。
