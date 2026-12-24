# S1.4b · 会话所有权与异常恢复

## 判定
- 判定：非阻断。
- 交付：完成非重入会话锁与管理守卫、租约凭证保护的异常尝试重整、原子批量关闭、公开旁路收敛及 `resume_in_active_lease` 纯重检助手；11 个受审文件与独审冻结候选一致。S3.2 交接契约见下方证据定位。
- 独立审查：非阻断，0 阻断、0 需裁决；代码、范围、判据及反证通过。报告 `artifacts/resume-plan/S1.4b/review/l3-review-20261224T113126Z-23e53a40/review-report.md`。主控核证后采纳 `AGENTS.md:82-89` 明确的迁移 checkbox 竞态例外；不把全量 runner 原始退出码改记为 0。
- 缺口：三次完整离线 runner 均退出 1。第三次只有已知迁移竞态 `test_root_confirm_upgrade_then_run_creation_succeeds` 失败；失败时复选框未勾选、保存前拒绝迁移，符合 `AGENTS.md:89` 例外。第二次同该用例及 `test_root_1_1_preview_blocks_save_and_quick_controls_confirm_upgrade` 同时失败，独审独立确认相同形态。第一次另有可视化报告导出等待超时；该模块随后隔离复跑通过，且 S1.4a 首轮已有同源超时记录。三次 runner 均执行 32/32 步，无未运行项；其余步骤通过。硬件与断电未测试且不在授权范围。
- 责任编号：`S1.4-N1` 已由本步修复并以正式回归、独审及项目例外依据核证，随本记录交付改为 `fixed`。
- 出口：未触发；A-exit 仍待 S1.4c–S1.4f 交付。

## 证据
- 基线：业务 HEAD `39b367eeefefdcf7edf46c5b67d0a44a032cde94`；提示词仓库 HEAD `1fab338f42f51ff140276d3c79c5a81f1cfaf1b1`，干净。
- 受审版本：实施前快照 `artifacts/resume-plan/S1.4b/implementation/snapshot-20261224T104057Z/snapshot.json`；候选后快照 `artifacts/resume-plan/S1.4b/implementation/snapshot-20261224T111348Z/snapshot.json`，digest `4a88015bac0d93c01416d8f099cb733e4ba6e0055908cc62d4515999555cf531`。仅计划白名单 11 个文件修改，新增/删除为 0。验收后快照核验 `artifacts/resume-plan/S1.4b/implementation/verify-post-acceptance/verify-20261224T121429Z/verification.json`，退出 0、零漂移。
- 判据与反证：同线程/跨线程/跨进程排他、持锁即真、恢复遇忙跳过与释放后续清、凭证校验和单事务回滚、租约内纯重检与 TOCTOU 由正式回归及独审 Q1–Q7 核验通过；实现前失败/实现后对照保留于 `artifacts/resume-plan/S1.4b/implementation/prefix-counterexamples/`、`postfix-counterexamples/`。S3.2 必须在同一线程、同一个 `ResumeSessionLease` 内调用 `application.resume.management_service.resume_in_active_lease(lease, request, *, resume_start=None, grid=None, clock=None)`，在其重读持久状态并重跑安全门/状态机后才启动仪器；不得释放重取租约或用锁外预检结果启动。助手只读，不登记 ACTIVE 尝试；仪器启动完成后由 S3.2 在同一租约调用 `lease.start_attempt(stage_task_id)` 并写关联 `RecoveryRecord`。完整交接及原因码、反证细节见独审报告 §3–§9。
- 证据位置：正式全量三次原始批次分别为 `artifacts/resume-plan/S1.4b/verification/20261224T111611Z-b921ca713325/`、`20261224T112302Z-069c1021aac2/`、`20261224T120723Z-cc2264205293/`，均保留真实退出码 1、完整日志与 32 步结果。定向诊断 `artifacts/resume-plan/S1.4b/verification-diagnostics/20261224T111923Z-c2664a53fbd7/` 与 `20261224T112212Z-91c3ef390ce8/`；第二批可视化导出模块退出 0。独审证据与报告位于 `artifacts/resume-plan/S1.4b/review/l3-review-20261224T113126Z-23e53a40/`，独审定向复跑 20 步退出 0，快照 verify 退出 0。
- 例外：完整离线 runner 字面退出码要求未达成；依项目 `AGENTS.md:82-89`，经三次原始失败日志与独审对失败控件状态的独立复现，按已知非阻断基线竞态处理。没有跳过或修改失败用例。`S1.4-N1` 的责任修复判定为 `fixed`，不将 runner 结果表述为全量退出 0。
