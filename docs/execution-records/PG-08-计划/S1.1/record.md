# S1.1 · 建立根 README 工程入口

## 判定
- 判定：通过
- 交付：`README.md`（同次本地提交，以本文件项目内相对路径及版本历史定位；受审内容为未跟踪输入，SHA-256 `8385e7a0c73fa63c9dc34816842c7e5c1bbc45c8910543d885fb9c8d3cebc199`）
- 独立审查：通过。`artifacts/pg08/s1.1-review/verify-20261221T061955Z/verification.md` 一致性通过，`artifacts/pg08/s1.1-review/run-20261221T062143Z/` 8/8 通过（独立探针 13 个负例通过、配置向导 72 项定向复跑通过）；审查摘要对跳过项归类有误，已按原始日志核对为 7 个符号链接跳过 + 3 个慢渲染跳过，不沿用误归类。
- 缺口：首轮全量在配置升级确认后 `migration_pending` 仍为 `True`，定向及完整重跑通过，根因待核实；已登记台账待核实 V01，非当前交付阻断，不改判为已解决，不建 open 偏差或后续实施范围；由配置向导维护方在复现时核对确认按钮事件与迁移结果并留定位依据，不预设归因。
- 责任编号：V01（待核实：首轮配置升级确认后 `migration_pending` 仍为 `True` 的根因）
- 出口：无（未触发阶段出口）

## 证据
- 基线：`73832158ade2e75669e90fb416bb32f1b357cabd`
- 受审版本：相对基线仅新增未跟踪 `README.md`（730 字节，SHA-256 `8385e7a0c73fa63c9dc34816842c7e5c1bbc45c8910543d885fb9c8d3cebc199`，LF、7 行）
- 提示词版本：`c0dfd6b2888669e91f7d6d9db4ff3fcf21719bdb`（工作树干净）
- 判据与反证：L1 `7/7` 通过，覆盖 README 相对链接与锚点、17 个负例、`.env` 中 Python 3.11 系列解释器校验、`launcher.py --help` 退出 0、包含未跟踪 README 的实际差异与 `git diff --check` 无输出；正式复跑 `5/5` 通过，全量离线测试 5064 项用例（含 3 个单项接线模块）、10 项跳过（7 符号链接 + 3 慢渲染）、0 失败/错误，`tests/test_hardware_smoke_contract.py` 9 项通过且未运行真实硬件，`launcher.py --check` 与 `launcher.py --validate-config` 退出 0；首轮失败与复跑通过均由原始日志核对。
- 出口证据：无（未触发阶段出口）
- 证据位置：L1 `artifacts/pg08/s1.1-validation/l1/run-20261221T054005Z/`；正式复跑 `artifacts/pg08/s1.1-validation/formal-rerun/run-20261221T060459Z/`；项目 runner 原始记录 `artifacts/pg08/s1.1/execution-rerun/20261221T060500Z-2b33922d9b87/`；首轮失败原始日志 `artifacts/pg08/s1.1/execution/20261221T054020Z-2d0a2983e4a4/stderr.log:6089` 与复跑对应日志 `artifacts/pg08/s1.1/execution-rerun/20261221T060500Z-2b33922d9b87/stderr.log:6067`；独立审查 verify `artifacts/pg08/s1.1-review/verify-20261221T061955Z/`、独立复跑及探针 `artifacts/pg08/s1.1-review/run-20261221T062143Z/`（配置向导 72 项通过见 `rerun-previously-failing-test-module.txt`）。
- 例外：未运行真实硬件冒烟（按计划与 `AGENTS.md` 独立条件，不纳入离线门禁）；独立审查摘要跳过项误归类已按原始日志更正；持久证据保留在 Git 忽略的 `artifacts/` 下。
