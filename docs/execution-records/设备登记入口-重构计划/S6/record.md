# S6 · 执行最终全量验收和只读清账

## 判定
- 判定：通过
- 交付：本记录、主台账当前状态及计划 S6/S6-exit 勾选；同批提交以本文件的 Git 历史定位。
- 独立审查：通过；`ds-only/deepseek-v4.1-flash` 会话 `ses_d63af82edffe7YmJ5K8co4ULFz` 核对同一冻结输入、原始日志、关键反例及前序出口。首次审查会话遇 TLS 证书错误，原模型重试后出具有效回执。
- 缺口：无阻断。两轮均比较受保护目录的文件路径与 SHA-256，仅保留比较结果，未单独保存逐文件哈希清单。
- 责任编号：无新增；D-01、D-02 保持 closed。
- 出口：S6-exit → 通过；覆盖 S1、S2、S3、S4、S5、S6；依据见下。

## 证据
- 基线：业务计划起点 `main@55be6eae39544a2ee2bbbe7014b6840b590fb222`；S6 受验及受审版本 `main@036a6772ffb67fa2437a20b1b0ef2674ff45e664`，工作树干净。审后差异仅 S6 记录、台账当前状态和两个计划标记。当前 Spec 与调研报告 SHA-256 均与计划一致。
- 提示词版本：`main@719ad59066dd0e018f82c401b3922025d15c7b8f`，干净；计划基线 `c0dfd6b2888669e91f7d6d9db4ff3fcf21719bdb` 为其祖先。
- 正式全量：`.env` 指定解释器 Python 3.11.18；`tools/run_tests.py --evidence device-registration/S6/final-offline-retry` exit 0。27/27 步通过，共 5,129 项，10 项既有环境条件跳过，0 failures/errors；覆盖编译、依赖锁、7 个仓库门禁、根目录、unit、simulation、UI 及逐进程执行的全部 21 个 integration 模块。新增登记、事务、连接、型号、QML 和接线测试均自动纳入，连接契约的电源和频谱 guard-bypass 负对照通过。未执行硬件层。
- 启动器：`launcher.py --check` 与 `launcher.py --validate-config` 均 exit 0；后者有 5 条既有模拟绑定警告，配置校验通过。
- 范围：两轮前后核对 HEAD、Git 工作树及 `config/`、`test_results/`、`runs/`、`hardware/` 存在目录中的文件路径和 SHA-256；均为 13,866 项、0 差异。独立审查另核得 `test_results/` 13,847 项与 `hardware/` 19 项，配置及运行快照相关格式未变，设备表仍为 schema 4。无生产代码或测试变更。
- 出口证据：S6-exit 复核 [S1](../S1/record.md)、[S2](../S2/record.md)、[S3](../S3/record.md)、[S4](../S4/record.md)、[S5](../S5/record.md) 的判定、交付与原始正式证据，包含 S1 已批准例外、S4 完整接线范围、S5 双 guard-bypass 及独立复跑；同一受审版本的最终全量和两条启动器检查通过，[台账](../ledger.md) open、未分配和待核实均为 0。
- 证据位置（项目根下 `artifacts/device-registration/S6/`）：最终全量 `final-offline-retry/20261222T054440Z-b144f24b1351/`；启动器 `launcher-check/20261222T054301Z-a7bc2c177113/`；配置 `config-validation/20261222T054305Z-701a8d8db95d/`。
- 例外：首轮 `final-offline/20261222T053446Z-effeeacebc31/` exit 1，原始 `stderr.log` 记载 AGENTS.md 所列两个迁移向导偶发失败（保存 spy 零调用、`migration_pending` 仍为真）。保留原始日志及退出码；同一输入全量复跑通过并覆盖首轮未到达的 9 个接线模块。
