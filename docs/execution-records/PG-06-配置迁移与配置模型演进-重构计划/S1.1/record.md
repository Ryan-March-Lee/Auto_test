## 判定
- 判定：通过。
- 交付：本步实现、S1.1 勾选和本记录将随本步交付提交；实现快照与验证/审查核验一致。
- 独立审查：通过；compile、lock、`tests.test_run_service`、`tests.test_launcher` 定向审查均退出码 0，快照独立核验为 `verified`，无新增台账事项。
- 缺口：无。
- 责任编号：无。
- 出口：P1-exit → 未触发；覆盖 S1.1、S1.2、S1.3、S1.4、S1.5。当前仅 S1.1 交付，后续覆盖步骤尚未交付，未作阶段出口判定，不勾选 P1-exit。

## 证据
- 基线：业务项目 `main@317975464017d16e6308490d42b88ffef899a43b`，当前工作树 dirty（5 个受审文件未暂存；记录写入后新增本记录）；提示词项目 `main@147880ae6c73afc82d8a1275878340fcbb17647d`，clean。计划与主台账：`docs/PG-06-配置迁移与配置模型演进-重构计划.md`、`docs/execution-records/PG-06-配置迁移与配置模型演进-重构计划/ledger.md`。
- 受审版本：`app/run_context.py`、`application/run_service.py`、`launcher.py`、`tests/test_launcher.py`、`tests/test_run_service.py`，均为未暂存修改；无未跟踪受审输入。最终实现快照 `artifacts/pg06/S1.1/impl-wrapper-revision/snapshot-20261218T162433Z/snapshot.json`，digest `c128831ff80d2d8bdc4c31c4cc61db8502c1a57265b2b36b530448f385501c14`；前后修订快照为 `snapshot-20261218T162352Z`、`snapshot-20261218T162433Z`。
- 判据与反证：实现替换保持旧版运行快照只读查看、版本归因与运行快照/结果 schema 不变量。L3 关键反例已覆盖：非终态 1.0/1.1 在模型与硬件读取前按版本归因；终态 1.0 先命中终态原因且不读配置；`--run-id` 只读 manifest/登记文件清单；1.2 有效快照仍可恢复；缺段、非映射、缺失/不可识别版本回落结构/完整性失败；错误 digest 先报完整性；GUI 重开复用同一归因。正式验证与审查输出分别见下列路径。
- 计划澄清：已核对“非映射段回落结构错误、外层包装校验保留基线”实现说明；不改变硬不变量，不新增台账项。
- 证据位置：正式验证 `artifacts/pg06/S1.1/verification/run-20261218T162658Z/summary.md`、`run.json`、`commands.json`：4/4 命令通过，offline 4828 tests/0 fail，退出码 0；offline 原始证据 `artifacts/pg06/S1.1/execution/20261218T162659Z-a641dec736a7`，交接检查 `artifacts/pg06/S1.1/execution-check/20261218T163403Z-473c6ad58c64` 与 `20261218T163406Z-ef27b2529d8f` 均退出码 0；最终验证快照 `artifacts/pg06/S1.1/verification/snapshot-20261218T163751Z`。独立审查定向批次 `artifacts/pg06/S1.1/review/20261218T164334Z-84dd7a7180fd`；快照核验 `artifacts/pg06/S1.1/review/verify-20261218T171054Z/verification.md` 判定 `verified`、无漂移。
- 例外：正式验证有 10 条条件跳过，均已保留在 `artifacts/pg06/S1.1/execution/20261218T162659Z-a641dec736a7\stderr.log`：7 条符号链接逃逸/链接文件反例因当前环境不支持创建符号链接，3 条慢速 matplotlib 渲染用例因未启用 `AUTO_TEST_SLOW_RENDERING=1`；不影响本步判定。按计划未执行 `tests/hardware`，未连接真实仪器；硬件烟雾属于明确排除边界。
