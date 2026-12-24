# S1.4a · 契约修订回流

## 判定

- 判定：非阻断。
- 交付：交付提交含统一冻结快照核验的全部受审状态：12 个白名单文件、两次获准计划修订、本记录与勾选，以及快照依赖的 9 个原 S1.4 候选过渡文件（7 个已跟踪修改与 `application/resume/__init__.py`、`infrastructure/persistence/resume_session_lock.py`）。用户明确授权本次提交并推送；部分提交会使两个本步回归模块在干净检出因缺失 `resume_session_lock.py` 导入而无法收集测试。S1.4b–S1.4f 候选过渡代码随快照一并验证，但步骤保持未勾选、台账不变。行为要点：阶段删除经 `retire_unfinished_task` 原子写入墓碑与审计摘要并防身份复用；重新开始要求新 `run_id`、同阶段；SQLite 写入要求 schema `"2"`，旧版 `"1"` 真只读，关闭连接后主库与已提交 WAL 字节保持。
- 独立审查：非阻断，0 阻断、0 需裁决、1 项夹具偏差。报告 `artifacts/resume-plan/S1.4a/review/l3-review-20261224T081851Z-cb8hpgw6/review-report.md`。
- 缺口：整运行清单集成夹具 `_populate_container(persistent_wal=True)` 的自赋值只留下 0 字节 WAL。本步热 WAL 回归另有真实已提交帧。交接 S1.4b 写入有实际 WAL 帧的非业务标记并断言 WAL 非空，S1.4f 复验清单读取不改既有 WAL。其余 b–f 的剩余反例归属见独审报告 §4，S1.4c 保留发现服务、租约接管与命名验收。真实硬件、断电和目录 ACL 边界未验证；启动与配置检查留给 A-exit。
- 责任编号：无本步主责项。`S1.4-N2` 契约前置已验收，保持 `open`，由 S1.4d 实现完整删除守卫并结清；`S1.2-N4` 最终定版仍由 S4.1 核对。主台账未变。
- 出口：未触发。A-exit 仍待 S1.4b–S1.4f 交付与出口验收。

## 证据

- 基线：业务 HEAD `af1ca005d34bdc244191ae1a6fce0ad88d05b2b0`，原候选代码基线 `ce5f77d440f8a6b0d277d90708b7c53ff34659b4`。提示词 HEAD `1fab338f42f51ff140276d3c79c5a81f1cfaf1b1`，干净。
- 受审版本：`artifacts/resume-plan/S1.4a/implementation/-impl2-9d6d4268/l3-snapshots/snapshot-20261224T075902Z/snapshot.json`，digest `7f6187ae668dc29977f6f94f664e4d724e32ff2158946924c9678bbc1f5f7ba4`。精确变更清单见独审报告「范围」。归档 `artifacts/resume-plan/S1.4a/pre-candidate-archive/20261224T061223Z-cb0eeb2e/manifest.json`，12 文件隔离重放退出 0。交付前 `verify` 退出 0、零漂移，见 `artifacts/resume-plan/S1.4a/delivery/frozen-verify/verify-20261224T084546Z/verification.json`。
- 正式验证：`.env` 的 Python 3.11.18、SQLite 3.54.1，`tools/run_tests.py --evidence resume-plan/S1.4a/verification` 退出 0。32/32 执行步骤、5373 个测试（含 10 个既有跳过）、171 个续测用例无跳过。原始日志 `artifacts/resume-plan/S1.4a/verification/20261224T080343Z-0c147a753a58/`，同版快照核对见 `verification/l3-r2-20261224T080110Z/verification-notes.md`（相对本步证据根）。首轮历史导出超时日志保留于 `verification/20261224T065446Z-0055c45bfd36/steps/29/stderr.log`，该用例在本轮全量通过。
- 反证：独审 16 模块复跑退出 0，9 类错误实现均被测试捕获，独立回滚、版本竞争、并发幂等及 WAL 字节探针通过。原始日志、修复前后对照及 `S1.4-N2` 端口／DTO／墓碑原语定位见独审报告 §2–§5。
