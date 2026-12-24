# S1.4c · 只读发现与命名

## 判定
- 判定：通过。
- 交付：完成真 `mode=ro` + `query_only=ON` 未 checkpoint WAL 只读保护复验、只读写方法零连接拒绝、只读版本/坏库受控报错、命名会话守卫+存储锁协调及仅 `MEASURING` 可命名守卫；8 个计划白名单文件与审查冻结候选逐字节一致，计划 S1.4c 已勾选。
- 独立审查：通过，0 阻断、0 需裁决、3 项非阻断提示性观察；报告 `artifacts/resume-plan/S1.4c/review/l3-review-20261224T161515Z/review-report.md`。
- 缺口：无本步功能或验收判据缺口；真实硬件与断电耐久性不在本步授权范围；`launcher.py --check`/`--validate-config` 按 S1.4 系列计划留 `A-exit` 统一核验。
- 责任编号：无本步名下 `S1.4-N*` 台账责任项。本步承接原独审非阻断观察 N2 的只读 WAL 行为、用户裁决 4 与 `P7_rename_pending_publish` 命名边界；台账 `S1.4-N2` 仍归 `S1.4d` 保持 `open`，`S1.2-N4` 保持归 `S4.1` 不变。
- 出口：未触发；`A-exit` 仍待 S1.4d–S1.4f 交付后统一核验。

## 证据
- 基线：业务 `main` `0253dcbc7dc7094552c84ba8d07b93eb13524cc1`；当前 Spec SHA-256 `AB2B153CEFA0B7B95B01420E762B4D971169590E77BE6838234A42F1A7F65618`；Python 按 `.env` `AUTO_TEST_PYTHON=D:\Anaconda\envs\Auto_test\python.exe`（3.11.18）。
- 受审版本：修改范围精确 8 个白名单文件，新增/删除 0；冻结快照 `artifacts/resume-plan/S1.4c/review-freeze/snapshot-20261224T161407Z/snapshot.json`（digest `338410c693bf34de98f402c8a77951d69d099628aad3ca853bf1de74dda22fb8`）；独审逐文件 782/782 SHA-256 复核与 `prompt-evidence verify` 退出 0。
- 正式验证：`tools/run_tests.py --evidence resume-plan/S1.4c/verification` 使用 `.env` Python，offline/full/fast，编译检查、依赖核对、全部仓库门禁及 32/32 步均退出 0；原始证据 `artifacts/resume-plan/S1.4c/verification/20261224T160902Z-786410200458/`。
- 独立复核：`--review` 复跑 5 个受影响模块共 204 项，0 失败、0 跳过，退出 0；独立对抗探针、缺基础表/0 字节库探针、端口签名核对均退出 0。证据位于 `artifacts/resume-plan/S1.4c/review/l3-review-20261224T161515Z/`。
- 反证：修复前 `artifacts/resume-plan/S1.4c/implementation/prefix-counterexamples/20261224T155153Z-7240e42d9c54/` 退出 1，暴露 `P7` 改名及只读非法参数错误分类；修复后 `postfix-counterexamples/20261224T160350Z-85cd3ca81a41/` 退出 0。首次跨快照 `verify` 退出 1 仅因两份快照排除项集合不同，文件差异与漂移均为空；同排除集合的冻结核验退出 0。

## 只读与命名边界追溯
1. S1.2 原记录与 S1.4 阻断记录保持不变。本步按用户裁决 4 将只读查询复验为 `file:<resolved.as_uri()>?mode=ro`、`uri=True`、`query_only=ON`，不使用 `immutable=1`，不执行 `journal_mode`/`synchronous`/DDL，不依赖 keeper；主库与已提交未 checkpoint WAL 字节保持不变，`-shm` 仅记录存在状态与变化。
2. 只读版本矩阵为版本 `"1"`（12 张基础表）与当前 `"2"` 可读；未知版本、缺版本元数据、缺基础表、坏库均受控报错且不补表、不改文件。只读发现不取会话锁、不改 ACTIVE 尝试；异常中断重整仍只由新所有者在有效租约内执行。
3. “命名仅 `TaskDeliveryStatus.MEASURING`”是本计划工程定案，由 Spec 的未完成测量管理语义推导，不是用户逐字指定条款。命名按会话守卫→短存储锁→store 事务执行，墓碑、目标存在、名称、交付态镜像一致性均受守卫；只更新目标 `display_name`。
