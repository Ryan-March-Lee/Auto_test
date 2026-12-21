# 执行记录

提示词系统版本：`main@c0dfd6b2888669e91f7d6d9db4ff3fcf21719bdb`（起草前工作树干净）
业务基线：`main@55be6eae39544a2ee2bbbe7014b6840b590fb222`（起草前工作树干净）
计划：docs/设备登记入口-重构计划.md

## 本轮冻结
- 状态：计划待独立审查；未开始代码实施，未运行项目测试或 launcher 核验。步骤 S1–S6 与各阶段出口保持未勾选。上一快照的审查结论不适用于本次修订。
- 本轮增量：S1 将变更类别校正为规范枚举 `新契约（API/状态机/接口）`，并在技术决定中保留新增共享状态/原因投影及既有连接行为保持的说明；S2 增加事件屏障控制、确认第二事务实际阻塞并证明等待者重读盘面的并发反例；S3 增加型号状态/原因在预览 DTO、登记结果 DTO 与只读核盘结果中的原样传递及合法 `unsupported` 可登记约束；S4 保留异步 runner 与完整生命周期边界，并补齐 `unsupported`/`undeclared`/`identity_insufficient` 从 DTO 经 session、model roles 到 QML 对话框/卡片的可见文案与可执行断言；S5 增加可运行的 test-scoped guard-bypass 负对照、正常/变异预期及连接期既有异常类型/具体原因和拒绝前 I/O 保持断言。发现数据的结构化 `identity` 与原始 `idn`/DTO `raw_idn` 分开描述。
- 输入 SHA-256：Spec `86f9c39564483b2ca9bd687f75d4d8055954691b74cd1ea70e6d2f1c4271a243`；调研报告 `31f3e6e316f8c07e30a614b8237a72df01776bdceb01ec8e4afbf8e3f296c124`。本轮先在业务根执行 `Get-FileHash -Algorithm SHA256 -LiteralPath 'docs/设备登记入口-调研报告.md','docs/设备登记入口-Spec.md'`，两值均为 64 位十六进制且与计划第 13 行、台账本行逐字一致，因此无需改动输入指纹；以磁盘实际值为准。
- 计划 SHA-256：`0258aa2f0eea1f342280d63b679e8f7d1e1b29c65c9c7b2f72289f5e55bdbe0a`；S1 步骤索引与正文标题已统一为领域新契约，S1 变更类别已校正为规范枚举。
- 结构检查：本轮 `check.ps1 plan` 退出 0，dependency/link/structure 均 pass、unresolved 为空（提示 `index.absent`）；最终台账快照下 S1–S6 各自 `context --view core` 均退出 0、unresolved 均为空，六步/六出口均未勾选。
- 只读状态：`git diff --check` 退出 0；两目标文件另作直接检查，均无 UTF-8 BOM、无行尾空白（未跟踪文件不由 `git diff --check` 覆盖）；最终 `git status --short --untracked-files=all` 仅列计划与台账两目标文件，未见其他路径改动。
- 剩余缺口：本轮独立审查尚未进行；结构检查不表示审查或实施验收通过。

## 偏差台账
| 编号 | 步骤 | 现象 | 类别 | 严重度 | 阻断 | 状态 | 处置与依据 | 责任步骤/位置 | 证据 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |

## 待核实
| 编号 | 来源 | 待核实事项 | 核实方法/责任 | 结论与证据 |
| --- | --- | --- | --- | --- |
