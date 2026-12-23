# 执行记录

提示词系统版本：0d2000ebf21ce30ab6da8d32800dc9d2d2625e76（工作树干净）
计划：docs/断点续测-实施计划.md

## 偏差台账
| 编号 | 步骤 | 现象 | 类别 | 严重度 | 阻断 | 状态 | 处置与依据 | 责任步骤/位置 | 证据 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| S1.2-N4 | S1.2 | SQLite schema 版本仍为 1，未提供历史库迁移；当前仓库无受支持旧续测库，故本步不阻断 | 未授权决定 | 中 | 否 | open | 后续接线/发布前定版版本号或迁移策略；验收条件为旧库处理策略明确且相应测试通过 | S1.2；后续发布前步骤 | artifacts/resume-plan/S1.2/review/final-contract-20261223T091242Z/review-report.md |
| S1.2-N5 | S1.2 | 正式验证使用外部提交 5f116fb 后的 fast runner，门禁基线相较旧审查基线少 6 个既有用例 | 环境 | 中 | 否 | open | 后续收尾按当前基线重新核对门禁覆盖；不得将本观察解释为 S1.2 源码缺陷 | 主控/收尾 | artifacts/resume-plan/S1.2/verification/final-contract-20261223T081749Z/verification-notes.md |
| S1.3-N1 | S1.3 | 原固定提交延迟门槛在当前 D: 卷未达；用户已授权移除首版固定性能门槛 | 环境/已授权取舍 | 高 | 否 | resolved | 按修订 Spec 重判既有正式原始矩阵；WAL+FULL 通过剩余事务完整性、恢复、只读、checkpoint、FULL 与停止安全门禁，`--assert-budget` 退出 0。性能优化留待后续；真实硬件与断电仍未验证 | S1.3 | [步骤判定与修订验收证据](S1.3/record.md)；`artifacts/resume-plan/S1.3/verification/probe-20261223T130316Z/assert-budget-revised-20261224T020000Z/`；`artifacts/resume-plan/S1.3/review/revised-budget-audit-20261224T010000Z/review-report.md` |

## 待核实
| 编号 | 来源 | 待核实事项 | 核实方法/责任 | 结论与证据 |
| --- | --- | --- | --- | --- |
