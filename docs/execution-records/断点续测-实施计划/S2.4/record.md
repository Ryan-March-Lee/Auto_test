# S2.4 · 主功放逐功率点接入与保护隔离

## 判定
- 判定：通过。
- 交付：主功放续测按功率点事务提交；按频点选择最新有效闭合轮并累计真实采样进度；压缩早停、保护隔离、通信重扫新轮、非 canonical 正文拒绝闭合及正式 payload 发布顺序均有持久回归。包含计划授权的领域/DTO/SQLite 扩围；未改端口签名或 schema。源码、测试、计划勾选及本记录按项目策略同批本地交付。
- 独立审查：最终 L3 复审通过，无高/中/低 finding；F-1 与 B1–B4 公开反例独立复验通过，报告见 `artifacts/resume-plan/S2.4/review-final-4/review-report.md`。B-exit 独立审查通过，无 finding，报告见 `artifacts/resume-plan/B-exit/review/l3-20261226T062737Z-29c7dd/review-report.md`。
- 缺口：本步判据无阻断缺口。保护清除后的同一租约安全门、授权起点与生命周期推进留待 S3.2；完整停止/异常退出生命周期留待 S3.1/S5.1。真实硬件、hardware smoke 与断电耐久性未运行，符合计划排除。S5.1 需核对线损与驱放服务从 `checkpoint._store` 推断存储的同型边界；若要删除/收紧该逻辑，先扩围相应服务文件授权。
- 责任编号：无新增或结清；主台账 6 项 open 均按原责任步骤保留（S3.1/S4.1/S5.1）。
- 出口：B-exit → 通过；覆盖 S2.1、S2.2、S2.3、S2.4。跨步判据、完整离线验收、两个 launcher 检查、独立审查及零漂移证据见下方「出口证据」。

## 证据
- 基线：业务基线 `b1f539e23188427aeb1a8249a5110fa8b411ba99`，分支 `main`；Spec SHA-256 `AB2B153CEFA0B7B95B01420E762B4D971169590E77BE6838234A42F1A7F65618`；Python `.env` 指定 `D:\Anaconda\envs\Auto_test\python.exe`，3.11.18。
- 受审版本：S2.4 修改 12 个源/测试文件并新增 `tests/test_resume_amplifier.py`；另含本计划裁决与 checklist 差量。变更严格位于 S2.4 原白名单与计划 `:351` 扩围授权内；未改端口、schema、门禁、runner、依赖锁或台账。最终冻结快照 `artifacts/resume-plan/S2.4/verification/final-candidate-4/snapshot-20261226T071102Z/snapshot.json`，795 files；与其余代码/测试一致，仅含已核实的尾随空格清理及记录/勾选文档差量。
- 提示词版本：`C:\Users\dell\.config\opencode\prompt-system` HEAD `fe1448367e9e0765c3afd0828b9440cf2bd4c469`，工作树干净。
- 判据与反证：最终候选正式命令 `tools/run_tests.py --evidence resume-plan/S2.4/verification-final-4`，offline/full/fast，32/32 步退出 0、5620 tests、10 项既有环境 skip；证据 `artifacts/resume-plan/S2.4/verification-final-4/20261226T071144Z-f88708756f50/`。正式验收前后 `evidence.ps1 verify` 为 `verified`、零漂移：`artifacts/resume-plan/S2.4/verification-final-4/verify/verify-20261226T071449Z/verification.json`。最终 L3 复审报告 `artifacts/resume-plan/S2.4/review-final-4/review-report.md`，无高/中/低 finding；独立探针重验 F-1、B1–B4 及轮次、保护、端口兼容、写失败边界，详细矩阵与证据见该报告。历史正式失败批次未覆盖，保留于 `artifacts/resume-plan/S2.4/verification/20261226T023416Z-ed7708bf608f/`（真实 exit 1；清理能力 AST 计数及一次可视化导出超时，修复/复验后均通过）；后续正式批次均真实 exit 0。
- 出口证据：B-exit → 通过。独立新批次 `tools/run_tests.py --evidence resume-plan/B-exit/verification`，offline/full/fast，32/32 步退出 0、5620 tests、10 项既有 skip：`artifacts/resume-plan/B-exit/verification/20261226T061703Z-1feb37088070/`。`launcher.py --check` 与 `--validate-config` 分别退出 0，证据 `artifacts/resume-plan/B-exit/launcher-check/20261226T061954Z-4102649ba709/`、`artifacts/resume-plan/B-exit/launcher-validate/20261226T061955Z-193533b55574/`。B-exit 独立 L3 审查通过、无 finding：`artifacts/resume-plan/B-exit/review/l3-20261226T062737Z-29c7dd/review-report.md`。B-exit pre/post 快照与 verify `artifacts/resume-plan/B-exit/freeze/snapshot-20261226T061654Z/snapshot.json`、`snapshot-20261226T062003Z/snapshot.json`、`artifacts/resume-plan/B-exit/freeze-verify/verify-20261226T062004Z/verification.json`；S2.4 最终冻结候选、S2.4 formal、B-exit formal 与出口审查共用同一 794-file 内容快照。S2.1–S2.3 判据在 B-exit 全量及独立跨步复核中通过。当前 6 项台账 open 均为非阻断且责任指向未完成的 S3.1/S4.1/S5.1；B-exit 范围内 open 为 0，`unassigned_total=0`、`ledger.issues=[]`。交接：`S2.2-N4` 由 S5.1 处理时同时核查 `driver_mapping_service.py:411-416` 与线损同型私有 `_store` 推断；若移除需先获文件范围扩围。S2.3 历史记录的 31/31 与正式 metadata 32/32、S2.2 计数文字差异由出口审查核实为历史记录笔误，不回改原记录；当前组合候选上的全量与独审证据完整一致。
- 例外：未运行真实硬件、hardware smoke 或断电耐久性测试；未运行与本步骤无关的 launcher 门禁于 S2.4 单步阶段，已在 B-exit 两项运行并通过。B-exit 配置校验输出 5 条离线模拟扫描绑定警告，命令退出 0，属既有非阻断提示。
