# S5 · 证明连接准入及测前安全保持

## 判定
- 判定：通过（仅 S5）
- 交付文件为新增 `tests/test_device_registration_connection_contract.py`、本记录及计划 S5 勾选。测试 SHA-256 为 `EF449007066128687CF2F14B1F5A8CA8B151372B449B5E763F3EA53456CECAE9`（28,254 bytes），正式受验版本为 `main@a7ff062ced8cf323ad3ccdaf747341c5573833ef` 加该测试文件。当前交付改动尚未暂存或提交。
- 独立审查：通过（仅 S5）。独立复核精确异常类型、登记到人工 apply 与连接装配链、支持/拒绝边界、拒绝前 I/O、资源清理、双 guard-bypass 负对照及补丁恢复；独立复跑新契约 3 项通过，审查快照与正式候选核验均 `verified`。
- 覆盖边界包括两项非阻断盲区。S5 从登记结果构造分配，并经过真实 request/service/view-model 调用 `ConfigurationViewModel.apply_device_selection`；成功的 `apply_discovered_devices` 包装函数仅作源码核对，S4 集成覆盖 session 到 `wizard.apply_discovery` 的 stub 交接及真实 wizard 的写入阻断路径。配置/运行快照字节保持测试使用目标路径哨兵文件，实际格式及保存行为由既有套件覆盖。主台账“本轮冻结”摘要仍陈旧地描述 S3/S4 未开始，计划和 S3/S4 记录已显示其通过，留作 S6 清账交接事项。
- 责任编号：无新增；D-01、D-02 保持 closed；本步未增加 open 或未分配事项。
- 本次判定为 S5 通过，计划仅勾选 S5。S5-exit、S6 与 S6-exit 仍未勾选。

## 证据
- 基线：业务 `main@a7ff062ced8cf323ad3ccdaf747341c5573833ef`；工作树原有唯一受审输入为新增契约测试。
- 受审候选：`artifacts/device-registration/S5/implementation-exact-type/snapshot-20261222T043528Z/snapshot.json`，digest `17dde3448247b2cd6136dc32e1ce4b5db421995397594c0b1ed83c00acad2057`；测试文件 SHA-256 如上。补齐精确类型断言后仅该测试文件变化，其他 758 个文件与此前候选一致。
- 环境：从 `.env` 读取并核实 `AUTO_TEST_PYTHON=D:\Anaconda\envs\Auto_test\python.exe`，Python 3.11.18。项目命令均由该解释器运行；没有硬件层或真实 VISA 资源访问。
- 判据与反证：新增契约测试串联真实登记服务、人工选择/apply 与假 VISA 连接装配；验证支持的 Ceyear 4082F、RIGOL DP832A/DP821A 路径，未声明信号源边界，明确不支持身份的具体拒绝原因、精确 `DeviceCapabilityError` 类型、拒绝前 I/O、无写入及 manager/resource 清理。频谱与电源两个 test-scoped guard-bypass 负对照均使相同 helper 失败且外层 harness 检出，随后确认资源清理及 patch 恢复。配置和运行快照前后字节保持。S1–S4 已有通道/量程/保护、初始输出关闭、带宽回读/恢复及失败清理覆盖。
- 开发反馈：八模块 focus，162 tests，10 个步骤均 exit 0，证据 `artifacts/device-registration/S5/development-feedback-exact-type/20261222T043534Z-8b8de5c07040/`。
- 正式验收：`tools/run_tests.py --evidence device-registration/S5/formal-exact-type` exit 0；27/27 steps、25 个 unittest blocks 共 5,129 tests、10 个既有环境条件 skip、0 failures/errors、21 个独立 integration 模块，证据 `artifacts/device-registration/S5/formal-exact-type/20261222T043718Z-7f51b4dbaff5/`。新增契约模块的 3 项均执行并通过；没有硬件 scope。
- 交付检查：`launcher.py --check` exit 0，证据 `artifacts/device-registration/S5/launcher-check-exact-type/20261222T044339Z-848e0e391195/`；`launcher.py --validate-config` exit 0，配置通过，五条模拟扫描 source warning 与现有离线演示绑定一致，证据 `artifacts/device-registration/S5/config-validation-exact-type/20261222T044344Z-448d718e52ec/`。
- 验证快照：正式验证前后快照 `artifacts/device-registration/S5/verification-exact-type/snapshot-20261222T043714Z/snapshot.json` 与 `snapshot-20261222T044351Z/snapshot.json` digest 均为 `a890f4c11b4f92921596646fca98a81a31ba950465f8e6f75ca87297fdc06a46`；`verification-exact-type/verify/verify-20261222T044400Z/verification.json` 为 `verified`，无 drift。
- 最终独立审查由未参与前序调查、实现或正式验收的会话 `ses_d63e5ade2ffebUI2Fsfgg1ElZo` 完成，判定 S5 通过。复跑 `artifacts/device-registration/S5/independent-review-final/replay/20261222T045611Z-3ecf2e8eadd4/` exit 0（3 tests OK）。审查前后快照 `snapshots/snapshot-20261222T045533Z/snapshot.json` 与 `snapshot-20261222T045625Z/snapshot.json` 均为 760 files，digest 均为 `d8b5d110fc96e4881f9d680072014e23cd64fa4ccc8745b125e52dd9b0b896fb`，`verify-own/verify-20261222T045645Z/verification.json` 为 `verified`。
- 最终审查的 `independent-review-final/verify-formal/verify-20261222T045645Z/verification.json` 报告相对当前工作树 `drifted`，实际 file-map 差异恰为正式验收后授权修改的计划和新增本记录；正式前后快照内部完全一致，其他文件包含测试哈希/大小均相同。04:44 的正式核验仍是受验代码快照的 `verified` 证据。先前 `independent-review-exact-type/` 复跑与核验保留为补充证据，该复审者曾定位断言缺口，最终独立审查采用上述新会话。
- 写记录前交付快照：`artifacts/device-registration/S5/delivery-record/snapshot-20261222T045112Z/snapshot.json`，759 files；其 file map 和 git change set 与正式验证后快照逐项一致。此前缺少精确异常类型断言的候选及其证据保留在原路径，不作为本最终候选的正式验收依据。
- 交付结构检查：`plan`、`context S5 --view core`、`stats --compact` 均 exit 0，分别留证于 `artifacts/device-registration/S5/delivery-plan-check/20261222T050114Z-166a47e058ce/`、`delivery-context-check/20261222T050114Z-0cc5cdd18763/`、`delivery-stats-check/20261222T050114Z-b34f34f572ec/`。统计 6 步完成 5、6 个出口勾选 4，台账 open=0、closed=2、unassigned=0；尚未勾选 S5-exit/S6-exit。此前带 `--record` 的上下文尝试因非直接前置映射被拒绝，移除该可选参数后检查通过。
- 最终交付核验：`delivery-final/snapshot-20261222T050204Z/snapshot.json` 与 `snapshot-20261222T050219Z/snapshot.json` 均为 760 files、digest `5f0cced5397b6d3a35ea1ea70a0c3eca05beb6bc1102ed0b5076159780b4cda0`；`delivery-final/verify/verify-20261222T050230Z/verification.json` 为 `verified`，无文件变化或 drift。
