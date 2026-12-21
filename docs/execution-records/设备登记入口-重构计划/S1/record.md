# S1 · 抽取型号准入领域契约并迁移连接消费者

## 判定
- 判定：通过
- 交付：首次创建 `domain/instruments/model_support.py`、`tests/unit/test_model_support.py`；修改 `instrument/power_supply_models.py`、`instrument/spectrum_bandwidth.py`；与审后记录、计划勾选、台账及用户授权的 `AGENTS.md` Known Offscreen Test Flake 同次提交交付，以本文件及上述文件版本历史定位，不预写提交 SHA。
- 独立审查：通过（S1 与 S1-exit 均通过；S1-exit 附用户明确批准的 Known Offscreen Test Flake 例外）。最终 `verification.json` `status=verified`，受审快照与提交前内容一致；结构化回执 `ses_d672674f7ffeSUsXD7ixpOnr86`。详细报告不复制。
- 缺口：非阻断测试盲区：信号源非 `None` 空字段组合未设显式单测，有实现代码与独立审查探针核验；无效类型不在原函数有效输入合同，不要求补测。全量正式命令两次退出 1 按例外保留，非 S1 修复项；无其他未验证缺口。
- 责任编号：D-01（S4 计划冲突已修订并独立复审非阻断可交付，closed）；D-02（全量已知竞态用户接受例外，closed）；无 open、无未分配。
- 出口：S1-exit → 通过；覆盖 S1；独立审查已核三态值与四原因码真值表、完整/不足身份与信号源三态反例、频谱原始 IDN 与电源结构化身份语义、既有连接异常类型/文本、拒绝前 I/O 顺序与安全断言；正式验证依据为两次全量退出 1 原证据、9 个接线模块 92 项补测通过、2 条 launcher 通过、独立复跑 6 模块 143 项通过及用户明确批准的 Known Offscreen Test Flake 例外，缺口责任见 D-02 且已闭合。S6-exit 未触发。

## 证据
- 基线：业务 `main@2b9a7900cb10901be4d73034a94a73a6d255e07a`；提示词 `main@c0dfd6b2888669e91f7d6d9db4ff3fcf21719bdb`。
- 受审版本：相对基线仅七处预期变化：`AGENTS.md`（新增 Known Offscreen Test Flake 例外）、`docs/设备登记入口-重构计划.md`、`docs/execution-records/设备登记入口-重构计划/ledger.md`，及 S1 四文件：`domain/instruments/model_support.py`（SHA-256 `95c3ccc3b0551d0d8a487f39f7aa2205996c6ee240238e0f44d7f24965c7ae11`）、`tests/unit/test_model_support.py`（`09f4e3ea0486cdfa5510bb1018aadbe05633ee8ee47a818b98b88b26211a03b1`）、`instrument/power_supply_models.py`（`6e7ab0c96e89fd51d3051fa1d12ffcd89c360bbf9d377064ce90a1ca4a939e63`）、`instrument/spectrum_bandwidth.py`（`f432e20040240296a97f327bf4215c602560eb6ae1d7fa97ad57ec8527f725a9`）。正式冻结 `artifacts/device-registration/S1/formal-after-exception-launchers-wrapper/run-20261221T134323Z/snapshot-after.json`；提交前复核四文件哈希不变，审后仅新增本记录、勾选 S1/S1-exit、更新台账，并在用户授权 AGENTS 小节之外不改受审内容。
- 提示词版本：`main@c0dfd6b2888669e91f7d6d9db4ff3fcf21719bdb`（计划/台账记录基线）。
- 判据与反证：新契约 L2；表驱动用例冻结 `supported/none`、`unsupported/known_rule_rejection`、`undeclared/rule_undeclared`、`undeclared/identity_insufficient` 组合及频谱原始 `idn` 大小写/分段、电源厂商/型号/无订单号条件；连接消费者委托同一规则并保持原异常类型/文本、拒绝前命令序列及安全断言。开发反馈 `artifacts/device-registration/S1/development-feedback/20261221T125722Z-b4a6e2874a7c` 退出 0（19+13+17+18+40 项通过，非验收）；独立复跑 6 模块 143 项通过（19+13+17+18+40+36）。
- 出口证据：S1-exit 复用同受审快照的正式与审查证据；独立审查已核正式命令范围、完整日志与关键反例，并对冻结快照最终核验 `verified`；S6-exit 未触发，不写通过。
- 证据位置：均在 `artifacts/device-registration/S1/` 下——首次全量 `formal-wrapper/run-20261221T130038Z/`（退出 1，2 failures）；例外后全量 `formal-after-exception-wrapper/run-20261221T132948Z/`（退出 1，1 failure）；补测 `formal-after-exception-subset-wrapper/run-20261221T133713Z/`（3 批共 9 个接线模块 92 项通过，3/3 命令退出 0）；启动器 `formal-after-exception-launchers-wrapper/run-20261221T134323Z/`（`launcher-check`、`launcher-validate-config` 2/2 退出 0）；失败调查 `failure-investigation/REPORT.md`；独立核验 `independent-review/verify-20261221T134905Z/`、`independent-review/verify-20261221T134907Z/`、`independent-review/verify-20261221T134908Z/`、`independent-review/verify-20261221T135131Z/`；独立复跑 `independent-review/replay/20261221T134940Z-bfa632361f54/`。全部保留供 S6，未清理、未删隔离树。
- 例外：用户明确批准 Known Offscreen Test Flake 例外并写入 `AGENTS.md`；`tests.integration.test_independent_configuration_wizard.RootConfigurationMigrationWizardTests` 两项点击竞态为既有基线测试时序问题，非 S1 回归，无需在 S1 修复，不跳过测试、不改断言。首次全量（2 failures）与例外后全量（1 failure）均保留退出 1，不记全量 exit 0；以补测 9 模块 92 项通过、2 条 launcher 通过、独立复跑 6 模块 143 项通过及独立审查通过共同构成通过依据。
