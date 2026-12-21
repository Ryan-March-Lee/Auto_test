# 执行记录

提示词系统版本：`main@c0dfd6b2888669e91f7d6d9db4ff3fcf21719bdb`（起草前工作树干净）
业务基线：`main@55be6eae39544a2ee2bbbe7014b6840b590fb222`（起草前工作树干净）
计划：docs/设备登记入口-重构计划.md

## 本轮冻结
- 状态：S1 审后交付（S1、S1-exit 通过并已勾选；S2–S6、S2-exit–S6-exit 保持未勾选且未开始）。S1 已实现并经独立审查核证通过，S1-exit 附用户明确批准的 Known Offscreen Test Flake 例外；S6-exit 未触发。
- 计划受审指纹：`c73703fa5762a1df0ff3449b4615d7729403b34ab5b0064653a59301a2c52f89`（S4 修订版、S1/S1-exit 勾选前指纹；勾选及审后记录使工作树文件版本变化，提交以文件版本历史定位）。
- 输入 SHA-256：Spec `86f9c39564483b2ca9bd687f75d4d8055954691b74cd1ea70e6d2f1c4271a243`；调研报告 `31f3e6e316f8c07e30a614b8237a72df01776bdceb01ec8e4afbf8e3f296c124`（与计划第 13 行一致，未变）。
- S1 审后证据摘要：首次全量 `formal-wrapper/run-20261221T130038Z` 退出 1（2 failures），例外后全量 `formal-after-exception-wrapper/run-20261221T132948Z` 退出 1（1 failure），均保留且不记全量 exit 0；补测 `formal-after-exception-subset-wrapper/run-20261221T133713Z` 9 个接线模块 92 项通过，启动器 `formal-after-exception-launchers-wrapper/run-20261221T134323Z` 2 条通过；独立审查最终 `verification.json` `status=verified`，回执 `ses_d672674f7ffeSUsXD7ixpOnr86`；失败调查见 `failure-investigation/REPORT.md`。均在 `artifacts/device-registration/S1/` 下持久保留供 S6，未清理、未删隔离树。
- 历史冻结事实（仅作追溯，不代表当前状态）：此前记录的“修订版计划待独立复审、未开始代码实施、未运行项目测试或 launcher 核验、S1–S6 与各阶段出口保持未勾选”属旧时点事实，已被本次审后交付取代；上一计划快照 `0258aa2f0eea1f342280d63b679e8f7d1e1b29c65c9c7b2f72289f5e55bdbe0a` 及其修订说明与审查结论仅适用当时版本。
- 结构/只读检查：审后记录与勾选完成后实际运行 `plan`、`context S1 --view core`、`stats --compact` 均退出 0（dependency/link/structure pass、`unresolved` 为空、`notes` 无异常）；统计步骤 6 完成 1/未完成 5、阶段出口 6 已勾 1/未勾 5，仅 S1 与 S1-exit 勾选；台账 `open=0`、`closed=2`、`unassigned_total=0`；`git diff --check` 退出 0。
- 偏差/待核实：偏差台账 D-01、D-02 均 closed，无 open、无未分配；待核实为空。

## 偏差台账
| 编号 | 步骤 | 现象 | 类别 | 严重度 | 阻断 | 状态 | 处置与依据 | 责任步骤/位置 | 证据 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| D-01 | 计划（S4 范围） | S4 正式验收原限定 1–3 个已知接线模块且出口仅要求指定模块，与 AGENTS.md 完整接线层及逐模块隔离要求冲突 | 计划冲突 | 非阻断 | 否 | closed | 用户授权修订计划第 88、139 行：S4 正式验收改为 `--layer integration` 并覆盖 repository gates、全部 UI 与全部 `tests/integration` 模块（逐模块隔离）；修订版计划经独立复审判定非阻断可交付，无后续修复责任 | `docs/设备登记入口-重构计划.md:88,139`（已修订） | 计划 SHA-256 `c73703fa5762a1df0ff3449b4615d7729403b34ab5b0064653a59301a2c52f89`；独立复审回执 `ses_d675c51a2ffeBle1UGkDJaEeMh` |
| D-02 | S1（全量验证） | 首次及例外后全量离线均因既有基线测试点击竞态退出 1（`tests.integration.test_independent_configuration_wizard` 两项：save spy 0 次 / migration_pending 为真），非 S1 回归；补测其余 9 个接线模块 92 项通过、2 条 launcher 通过 | 环境 | 非阻断 | 否 | closed | 用户明确批准 Known Offscreen Test Flake 例外并写入 AGENTS.md；竞态无需在 S1 修复（不跳过测试、不改断言，不称修复）；两次全量退出 1 原证据保留，以失败调查 REPORT、补测/启动器证据与独立审查判定作为通过依据 | AGENTS.md「Known Offscreen Test Flake」；S1 正式验证（无需修复） | `artifacts/device-registration/S1/failure-investigation/REPORT.md`；`formal-wrapper/run-20261221T130038Z`；`formal-after-exception-wrapper/run-20261221T132948Z`；`formal-after-exception-subset-wrapper/run-20261221T133713Z`；`formal-after-exception-launchers-wrapper/run-20261221T134323Z`（均在 `artifacts/device-registration/S1/` 下） |

## 待核实
| 编号 | 来源 | 待核实事项 | 核实方法/责任 | 结论与证据 |
| --- | --- | --- | --- | --- |
