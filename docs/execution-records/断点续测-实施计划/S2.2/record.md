# S2.2 · 线损逐路径逐频点接入

## 判定
- 判定：通过。
- 交付：线损服务与用例接入逐路径逐频点提交和恢复；新增路径级续测回归覆盖。修订后，部分路径 1 存档重开时未确认待测接线会在任何测量副作用前拒绝，确认后从首个未完成频点继续；路径 2 确认、双路径完成边界与 legacy 两阶段流程保持成立。
- 独立审查：非阻断，通过。最终修订复审确认路径确认反例、其他核心判据和同版正式验收；报告见 `artifacts/resume-plan/S2.2/review/revision-20261225T142358Z/review-report.md`。
- 缺口：S2.2 判据无未验证项。独审保留的外部适配器写失败停机信号、重复点内存视图短暂分歧、极端越序调用边界及组合根注入约束已登记为 `S2.2-N1`–`N4`，由 S3.1、S4.1、S5.1 分别核实。真实硬件与断电耐久性未授权且不属于本步范围。
- 责任编号：新增 `S2.2-N1`（S3.1）、`S2.2-N2`（S5.1）、`S2.2-N3`（S4.1）、`S2.2-N4`（S5.1）；均为非阻断 open，下一动作与验收条件见主台账。
- 出口：B-exit 未触发；仍待 S2.3、S2.4 交付后统一核验。

## 证据
- 基线：业务 HEAD `7d2a7c7683cf9e773d184bea0dfec5d1312113c5`；Spec SHA-256 `AB2B153CEFA0B7B95B01420E762B4D971169590E77BE6838234A42F1A7F65618`；Python `D:\Anaconda\envs\Auto_test\python.exe`，3.11.18。
- 受审版本：计划白名单 5 文件：修改 `application/measurements/cable_loss_service.py`、`application/measurements/cable_loss.py`、`tests/test_cable_loss_service.py`、`tests/test_cable_loss_use_case.py`；新增 `tests/test_resume_cable_loss.py`。审后确认修订额外只改 `cable_loss.py` 与新测试文件。未暂存。
- 提示词版本：`1fab338f42f51ff140276d3c79c5a81f1cfaf1b1`，工作树干净。
- 判据与反证：正式离线全量 runner 32/32 步退出 0，5536 tests、10 个基线 skip；新增测试核实逐路径点保存、恢复位置、接线确认、幂等、读数边界与完整结果条件。旧缺陷下 4 个新增未确认路径 1 反例失败，修订后通过；复审独立复现红绿并确认新鲜任务及 legacy 两阶段正对照通过。
- 出口证据：无；B-exit 未触发。
- 证据位置：正式验证 `artifacts/resume-plan/S2.2/verification/20261225T142040Z-f126f4b1f4a5/`；最终前后快照 `artifacts/resume-plan/S2.2/verification/final-freeze/snapshot-20261225T142032Z/snapshot.json`、`snapshot-20261225T142325Z/snapshot.json`；独立 verify `artifacts/resume-plan/S2.2/verification/final-verify/verify-20261225T142332Z/verification.json`；实现修订红绿证据 `artifacts/resume-plan/S2.2/implementation/fix-confirmation/`；独立复审 `artifacts/resume-plan/S2.2/review/revision-20261225T142358Z/` 及定向复审 `artifacts/resume-plan/S2.2/review/revision-targeted/20261225T142630Z-63e6c11ae55d/`。最终快照 verify 为 `verified`，正式验收与复审受审版本一致。
- 例外：早期快照核验因输出排除项不同退出 1，后以同输出根快照重核通过；原始失败证据保留。未运行真实硬件、hardware smoke 或断电测试。
