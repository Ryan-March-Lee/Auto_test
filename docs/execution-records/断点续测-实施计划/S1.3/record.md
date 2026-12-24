# S1.3 · SQLite 日志同步与提交节奏定案

## 判定
- 判定：通过（按当前 Spec 修订后的首版验收口径）
- 交付：WAL+FULL 已选定；保留 FULL 同步、逐有效点事务、固定 busy timeout、恢复/只读/停止安全门禁。探针、预算断言、策略入口与回归测试已提交于 `ce5f77d440f8a6b0d277d90708b7c53ff34659b4`。
- 独立审查：`artifacts/resume-plan/S1.3/review/revised-budget-audit-20261224T010000Z/review-report.md` 判定通过并确认两个 finding 已修复；默认/显式输出防覆盖、普通文件路径受控返回和 legacy 选择注解回归已修复，最终定向与完整验收均通过。
- 缺口：逐点提交延迟和吞吐仅作为工程观测，性能优化留待后续；真实硬件与断电耐久性仍未测试，不能外推为已验证。
- 责任编号：S1.3-N1（S1.3；台账已按合法四态记为 closed，依据见下）。
- 出口：S1.3 已定案，允许进入 S1.4；不代表 A-exit 或真实硬件/断电验收已完成。

## 证据
- 基线：业务 HEAD `9b0303225a42031bfdcedbdef4a978b8af40537c`；Spec SHA-256 `37CA66D0975A41E25907FB7BBFF5D863F3859AA04DD40EB71111649CF3CEB8E2`；计划 SHA-256 `C67ADBDDA4342FC2717FE63DA8F140D9313410A85075E2BA0C76205EBFCD30A9`。
- 受审版本：新增 `tools/resume_storage_probe.py`、`infrastructure/persistence/resume_storage_policy.py`、`tests/simulation/test_resume_storage_budget.py`；修改 `infrastructure/persistence/sqlite_resume_store.py`。修订实现快照 digest `aaa5ac3145c51312af70591ba0605bed32cb2d90f1446e9842e526e493381aaf`；相对 Spec 修订前快照的 verify 显示 baseline 未变、drift=0、3 个预期业务文件修改。
- 提示词版本：`1fab338f42f51ff140276d3c79c5a81f1cfaf1b1`，开工时工作树干净。
- 判据与结果：正式采集的 6 配置 × 2 候选 × 3 轮原始结果沿用，不重跑耗时矩阵；按修订 Spec 重新从原始样本核对结构、摘要、序号、恢复、后台只读、checkpoint、FULL 模式和停止安全。修订后的 `--assert-budget` 退出 0，`selected_candidate=wal_full`、`overall_budget_pass=true`；DELETE+FULL 因后台只读错误未选。性能样本仍保留并可供后续优化观测，不构成首版通过门槛。
- 出口证据：正式重判 `verification/probe-20261223T130316Z/assert-budget-revised-20261224T020000Z/`；最终定向测试 `implementation/revised-budget-targeted-20261224T020000Z/20261223T170317Z-b6cc87a97719/`；最终完整离线 runner `verification/full-revised-20261224T020000Z/20261223T170331Z-e62df8c33cc4/`，31 步全部退出 0。
- 证据位置：以 `artifacts/resume-plan/S1.3/` 为根，实施首轮 `implementation/probe-20261223T112010Z/` 在 1800 秒被外层终止，矩阵未产出；完整重跑 `implementation/probe2-20261223T115445Z/`。D: 定向性能探索及原始结果 `implementation/opt-perf-20261223T153413Z/`；该探索未改源文件，前后快照核验 `implementation/snap-pre-opt-20261223T153339Z/verify/verify-20261223T155725Z/` 为 verified、0 变化。正式复跑 `verification/probe-20261223T130316Z/` 的 `probe-results.json` 与 `assert-budget/{stdout.txt,stderr.txt,exit_code.txt}`；正式验证快照核验 `verification/verify/verify-20261223T141139Z/`。完整独审 `review/s13-review-20261223T141300Z/`；增量独审 `review/opt-perf-audit-20261223T160637Z/`，同一源代码快照 verified、0 drift。
- 例外：本轮修订后的完整离线 runner 31 步全部退出 0；未发生已知 QML 迁移点击竞态。正式矩阵为既有原始结果的只读重判，没有重新采集；真实硬件与断电未测试。
- 提交核对：提交 `ce5f77d440f8a6b0d277d90708b7c53ff34659b4`（`feat: finalize resume storage policy with WAL+FULL (S1.3)`）包含上述 4 个业务/测试文件、Spec 与计划预算授权修订及本记录；`ce5f77d` 内 Spec SHA-256 同为 `37CA66D0975A41E25907FB7BBFF5D863F3859AA04DD40EB71111649CF3CEB8E2`，提交内计划 SHA-256 为 `3C37EDB179684707573587394DF822E64EE6B466148582BFCC04A0B0811FC6BB`（较上方受审快照仅增补本轮证据目录索引行，历史基线与判据保留不改）。修订后 WAL+FULL 判定与 `power_loss_tested=false`、`real_hardware_tested=false` 边界不变；`S1.3-N1` 按用户批准接受固定延迟门槛差异的事实记 `closed`（类别更正为合法原样值 `环境`），非代码缺陷或测试失败遗留。
