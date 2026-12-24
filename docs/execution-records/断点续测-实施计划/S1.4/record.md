# S1.4 · 会话排他所有权、只读发现与删除协调

## 判定
- 判定：阻断
- 交付：候选及证据保留；未交付、未暂存、未提交。按用户选择暂停实施，计划已登记待决契约与恢复条件。
- 独立审查：阻断。详见 [审查报告](../../../../artifacts/resume-plan/S1.4/review/l3-review-20261224-023640-40144/review-report.md) B1–B5 与 N1。
- 缺口：先裁决删除范围及新运行容器创建责任，收敛唯一删除入口并修复所有权和清单反例；修改后重跑正式全量和独立复审。
- 责任编号：S1.4-N1、S1.4-N2、S1.4-N3、S1.4-N4（本步均新增 open）。
- 出口：A-exit 预核阻断。S1.4 未交付；S1.3 勾选与交付记录待核对，另有继承台账问题；未运行 A-exit 正式命令。

## 证据
- 基线：`main` `ce5f77d440f8a6b0d277d90708b7c53ff34659b4`；受审 Spec SHA-256 `37CA66D0975A41E25907FB7BBFF5D863F3859AA04DD40EB71111649CF3CEB8E2`，暂停修订前计划 SHA-256 `3C37EDB179684707573587394DF822E64EE6B466148582BFCC04A0B0811FC6BB`。
- 受审版本：相对基线新增 5 文件、修改 7 文件，精确清单及快照 `artifacts/resume-plan/S1.4/implementation/snapshot-post/snapshot-20261223T182235Z/snapshot.json`，digest `b72f1cdf64324030561a9b73a8e3ec0ad040238845dabdc027f9bdde51403c21`。
- 提示词版本：`1fab338f42f51ff140276d3c79c5a81f1cfaf1b1`（工作树干净）。
- 判据与反证：同版完整离线 runner 32 步退出 0，5,353 项、10 项基线跳过；独审 `--review` 退出 0。真实存档、会话锁和删除恢复反证退出 1（8 项中 7 项失败，跨线程排除正对照通过）。以独审反例为阻断依据，不能由全量退出 0 抵销。
- 出口证据：审查报告「出口」；A-exit 的正式全量、启动检查及配置检查未运行。继承台账 `open` 2 项未有效分派，另有一项非法状态；未解决或改派历史事项。
- 证据位置：以 `artifacts/resume-plan/S1.4/` 为根，正式 runner `verification/20261223T182741Z-fae9b777061d/`，验证快照 `verification/l3-20261224-022537-10712/`，独审 `review/l3-review-20261224-023640-40144/`（`probes/counterexamples.raw.stderr.log` 与 `probes/counterexamples.exit-code.txt`）。同输出根核验退出 0，跨输出根的 `exclusions_changed` 退出 1 单独保留，逐文件核对无内容漂移。
- 例外：未测试真实硬件或断电；只读发现沿用 S1.2 连接，实测未写任务行或丢失已提交点，但最后连接关闭可能触发 SQLite checkpoint 并改变库与伴随文件字节。
