# S1.2 · 清理过时 CI-only 说明并验证保持项

## 判定
- 判定：通过
- 交付：`docs/PG-08-调研报告.md`、`infrastructure/runtime/runtime_contract.py`、`tools/export_dependency_lock.py`（同次本地提交，以本文件项目内相对路径及版本历史定位；受审内容为基线工作树三项未暂存修改，独立核验快照摘要 `05ee72b3ca9ebce6eb00555b30460e9af7e59ac70c3df7bba9ccff1716156675`，三项 SHA-256 与冻结快照一致）
- 独立审查：通过，无阻断、无未授权决定、无新增台账项。`artifacts/pg08/s1.2/review/verify-20261221T070216Z/verification.md` 快照一致（verified，零漂移）；L2 对照语义证据 `artifacts/pg08/s1.2/review/semantic-20261221T070500Z/result.json` 与 `probe2-result.json` 确认两源文件排除 docstring 后 AST 与 HEAD 相同、`verification_commands()` 返回映射不变、旧 CI 项目方向表述已校正。
- 缺口：无（S1.2 无未验证缺口；未新开偏差或待核实，不涉及主台账增量）
- 责任编号：无（未新增或变更主台账项）
- 出口：无（未触发阶段出口；本步骤不是阶段出口）

## 证据
- 基线：`85b05323f91ea495977efa249d825a6649db6cbf`
- 受审版本：相对基线仅修改 `docs/PG-08-调研报告.md`（11 行增/11 行删，校正当前 Spec 指针、部分交接状态与 PG-08.2 无 CI 方向，保留 PG-08.1/PG-08.3 技术分析）、`infrastructure/runtime/runtime_contract.py`（1 行文档字符串删除“CI”消费者表述）、`tools/export_dependency_lock.py`（1 行示例注释将“CI 与发布前使用”改为“发布前使用”）；无其他改动、新增或删除。审后增量仅新增本记录与 `docs/PG-08-计划.md` 的 S1.2 勾选。
- 提示词版本：`c0dfd6b2888669e91f7d6d9db4ff3fcf21719bdb`（工作树干净）
- 判据与反证：L2 语义对照两源文件 AST（排除 docstring）与 HEAD 相等、`verification_commands()` 键值与映射不变、报告旧 CI 平台/runner/前提文字已校正且 PG-08.1/PG-08.3 技术分析未改；正式全量离线门禁 `tools/run_tests.py --evidence pg08/s1.2/execution` 退出 0（offline/full，26 步全部退出 0，耗时 383.56s），其中 `tests.test_hardware_smoke_contract` 9 项通过（原始 stderr 第 1870–1878 行），未运行硬件层或真实硬件冒烟；`launcher.py --check` 与 `launcher.py --validate-config` 均退出 0。
- 出口证据：无（未触发阶段出口）
- 证据位置：正式执行记录与原始日志 `artifacts/pg08/s1.2/execution/20261221T065205Z-b03a7c9c8f69/`（`metadata.json`、`stderr.log`、`stdout.log`、`exit-code.txt`）；launcher 日志 `artifacts/pg08/s1.2/launcher-check/20261221T065854Z-921192593c34/` 与 `artifacts/pg08/s1.2/config-validation/20261221T065905Z-99c2f4fa6e4b/`；正式快照 `artifacts/pg08/s1.2/verification/snapshots/snapshot-20261221T065110Z/snapshot.json` 与 `snapshot-20261221T065919Z/snapshot.json`（摘要同为 `05ee72b3ca9ebce6eb00555b30460e9af7e59ac70c3df7bba9ccff1716156675`）；独立审查核验 `artifacts/pg08/s1.2/review/verify-20261221T070216Z/` 与 L2 语义对照 `artifacts/pg08/s1.2/review/semantic-20261221T070500Z/result.json`、`probe2-result.json`。正式执行与快照由执行方生成，独立核验与 L2 对照由独立审查方生成；全部保留在 Git 忽略的 `artifacts/` 下。
- 例外：正式全量离线测试有 10 项既有条件跳过——7 项本 Windows 环境不支持创建符号链接（`tests.test_mock_data_paths` 3、`tests.test_run_directory` 1、`tests.test_run_repository` 2、`tests.test_stage_artifacts` 1），3 项慢 matplotlib 真实渲染测试默认跳过（`tests.test_visualization_rendering`）；未运行 `--layer hardware` 或真实硬件冒烟（按计划与 `AGENTS.md` 独立条件，不纳入离线门禁）；`docs/技术债调研报告.md` 按计划保留不改；持久证据保留在 `artifacts/`。
