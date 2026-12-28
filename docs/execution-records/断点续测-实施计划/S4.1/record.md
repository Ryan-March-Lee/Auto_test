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

## S4.1 W5 回流增量判定（2026-12-28）

- 判定：通过（增量回流通过；原 S4.1 首次交付判定与证据保持不变）。
- 交付：在既有 W5 修复窗口内纳入 `DELIVERED` + manifest CSV/REPORT 均为 `completed`、无 extra 产物事实、但 completed 文件缺失或摘要不符的情形；由唯一 S4.1 分类器判为 W5，经 `SqliteResumeStore` 执行 `DELIVERED→REPAIRING` 并持久非空 reason，后续显式修复验证通过后 `REPAIRING→DELIVERED`。半套记录、extra 事实和身份/元数据冲突仍按 W7 阻断。未改变 schema、状态枚举或转换表。
- 独立审查：通过，0 阻断；增量复审确认 W5/W7 边界、S4.1 原判据与失败模式恢复、正式证据版本匹配。复审回传：本会话 `ses_d455309aeffeBbM2gvv5YNb5c0`；正式前后快照 `artifacts/resume-plan/S4.1/verification/snapshot-20261228T033147Z/snapshot.json`、`snapshot-20261228T034038Z/snapshot.json`，核验 `artifacts/resume-plan/S4.1/verification/verify-20261228T034046Z/verification.json`。
- 缺口：无新增阻断缺口；真实硬件与断电耐久性未验证，仍按原计划排除。
- 责任编号：无新增；`S1.2-N4` 原 fixed 状态未改。
- 出口：D-exit 未触发；待 S4.2、S4.3 完成后统一核验。

### 回流证据

- 受审差量：`application/resume/formal_publish_intent.py`、`tests/integration/test_resume_publish_intent.py` 的 W5 回流，以及 `docs/断点续测-实施计划.md` 第 397、408、432 行 W5 定义同步。计划第 399 行 S4.1 审查判据、第 400 行 S4.1 失败模式均恢复为原文；本记录原有 S4.1 首次判定与原受审 digest 保持不变，S4.1 复选框保持 `[x]`。
- 正式判据与反证：`tools/run_tests.py --evidence resume-plan/S4.1/verification`，offline/full/fast，36/36 步退出 0，5919 项；日志及 metadata 见 `artifacts/resume-plan/S4.1/verification/20261228T033156Z-f4aab6286d4a/`。修复前新增分类反例红证据（14 项 W7/W5 不匹配）与修复后 24 个定向模块证据见 `artifacts/resume-plan/S4.1/implementation/s41_backflow_summary.json`。
- 启动/配置检查：`launcher.py --check` 与 `launcher.py --validate-config` 均退出 0，证据分别见 `artifacts/resume-plan/S4.1/verification/20261228T034028Z-6a47bc7cef21/`、`artifacts/resume-plan/S4.1/verification/20261228T034028Z-f2fd541fd624/`。
- 版本核验：业务 HEAD `26168e9562c60824406ac6d9b52832056d78f888`；正式前后快照 digest 均为 `53a5c49ba9bdb6607b1f5f2522865bb26dd0dffc757ac36781d6e965c71e0d0a`，`verify` 为 `verified`、差异与漂移均为 0。
