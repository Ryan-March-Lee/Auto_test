# S4.1 · 未完成阶段任务存档正式输入隔离与目录发布前资格

## 判定
- 判定：通过。
- 交付：S4.1 候选在业务基线 `e668abc857ccf635f73f529aa93cbb7f7b46a6e5` 上完成正式输入资格隔离、SQLite schema v3 与发布意图、共享正式结果 builder、R1–R5 恢复及 W1–W7 对账，并修复 S2.2-N3 线损越序完成后的 waiting/清理问题。已提交交付；共 25 个候选变更路径（19 个已跟踪修改、6 个新增），另含本步骤计划、台账和正式记录的审后交付材料；包含两份用户授权的 schema 测试同步及获授权的 `cable_loss_service.py` 修复。
- 独立审查：通过，0 阻断；报告 `artifacts/resume-plan/S4.1/review/l3-review-20261227T092105Z-6d7e49bc/review-report.md`。独立审查核对正式快照、全部阻断修复、S2.2-N3 持久回归及授权范围，结论为 pass。
- 缺口：真实硬件与断电耐久性未验证，均不属于本计划授权范围；非阻断观察 O1/O2 见独立审查报告。无阻断缺口。
- 责任编号：`S1.2-N4`、`S2.2-N3` 均由本步骤解决并转为 `fixed`。
- 出口：D-exit 未触发；待 S4.2、S4.3 完成后统一核验。

## 证据
- 基线：业务 `main` HEAD `e668abc857ccf635f73f529aa93cbb7f7b46a6e5`；项目 Python 由 `.env` 的 `AUTO_TEST_PYTHON` 指定，为 Python 3.11.18。
- 受审版本：最终正式验收前后快照分别为 `artifacts/resume-plan/S4.1/verification/snapshot-20261227T090316Z/snapshot.json` 与 `artifacts/resume-plan/S4.1/verification/snapshot-20261227T090659Z/snapshot.json`，digest 均为 `157caffbb97d53a611c15d1bb0c89c8c8c6f57c539bdf392301fc110bc7dff24`；正式验收期间变化 0。审后同批仅更新本计划复选框、台账和本记录。
- 提示词版本：`1fab338f42f51ff140276d3c79c5a81f1cfaf1b1`（本地 prompt-system 工作树干净）。
- 判据与反证：正式命令 `tools/run_tests.py --evidence resume-plan/S4.1/verification`，offline/full/fast，35/35 步退出 0，累计 5829 项；七道仓库门禁、runner 契约、UI、unit、simulation 与 25 个独立进程 integration 模块均通过。完整日志和每步退出码见 `artifacts/resume-plan/S4.1/verification/20261227T090329Z-2d0b6038a4da/`。证据工具 verify 为 `verified`、changes/drift 均为 0：`artifacts/resume-plan/S4.1/verification/verify-20261227T091542Z/verification.json`。
- 判据与反证：独立审查报告 `artifacts/resume-plan/S4.1/review/l3-review-20261227T092105Z-6d7e49bc/review-report.md` 及其探针/复跑证据确认 B1–B6、RB-B3/B4/B6、NB-1/NB-2 均解除；B6 在物理完整性检查失败时按裁决优先只读拒写，所有入口返回非成功并发出台账，不绕过 SQLite 检查。`tests.integration.test_resume_publish_intent` 持久覆盖 R5 首次无 intent 恢复与摘要冲突台账；`tests.test_cable_loss_use_case.CableLossS22N3CompletionRegressionTests` 覆盖越序双路径完成当次清理、RF→电源→连接顺序、幂等重入、finalize_existing 与未完成网格负例。
- 判据与反证：S1.2-N4 的 S1.4a/S1.4d 前置规则、schema v3 定版/旧版本写前零改动拒绝、墓碑结构与防复用由 `tests.test_resume_store.S12N4FinalizationAndTombstoneInvariantTests`、`tests.test_resume_sqlite_contract.S12N4PublishIntentFinalizedSchemaTests` 及独立审查核实；台账 S1.2-N4 已在本次审后交付同步结清。
