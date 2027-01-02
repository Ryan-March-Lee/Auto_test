# D3 · 功放保护重扫后安全门起点、服务首点一致性与普通读数故障跨进程恢复

## 判定
- 判定：通过（D3 与 D-exit 均已勾选）
- 交付：授权范围内已修改 9 个源码/测试文件（源码 6：`application/measurements/amplifier_service.py`、`application/resume/management_service.py`、`application/resume/safety_gate.py`、`domain/resume/models.py`、`app/gui_runtime.py`、`presentation/qt/resume_view_model.py`；测试 3：`tests/test_resume_amplifier.py`、`tests/integration/test_resume_flow.py`、`tests/ui/test_resume_ui.py`），并更新 `docs/断点续测.md` 的 D3 修改范围与勾选、更新台账 B2-01、首次创建本记录；D3 交付阶段未暂存、未提交，本记录随 D-exit 阶段交付一并提交。
- 主控扩展授权：原 D3 缺口为页面下一位置投影 `presentation/qt/resume_view_model.py` 不在初始修改范围；经主控明确授权，将该投影文件与对应 UI 测试 `tests/ui/test_resume_ui.py` 纳入 D3，仅补足原缺口。计划 D3 修改范围已如实登记该授权依据。
- 修复结果：`presentation/qt/resume_view_model.py::compute_next_start_position` 的主功放分支已改为与安全门/服务/管理服务共用 `plan_amplifier_resume` 权威计划；授权重扫闭合触发频点后再中断另一频点时，页面投影与安全门起点、服务首点、端口首笔采样均指向未闭合频点 `1.1 GHz` 的首个计划功率点（`-20.0 dBm`）和新轮次。未授权闭合仍返回触发频点 `protection_rescan`，活动保护返回 `None` 保持 fail-closed，旧档（无保护行/旧投影用例如 `protection=None`）兼容回归通过。另一 `driver_mapping` 保护分支已核对：其触发频点不在待测首点时返回 `None` 保守阻断，未被本次修改，也不存在本缺口中的旧触发起点误投影。
- 独立审查：通过，无阻断（审查者 `ses_d2a56b5bdffeJ5P0edP6dUsdpo` 只读复审当前候选、D3 扩展范围依据及正式验收 evidence；共享权威计划在 domain/安全门/管理服务/测量服务/UI 投影一致，保护未知 fail-closed、授权闭合后才进入下一未闭合频点，跨进程恢复/失败读未提交/闭合频点跳过/旧轮点不入正式选轮/页面与安全门及端口首点对齐均有测试，清理失败与配置/冻结读数/模式漂移均在测量前拒绝且零端口、存档不变；正式全量 37 steps exit 0，无阻断。剩余边界：E3 页面完整两路径未测；未授权真机未测）。
- 责任编号：B2-01
- 出口：D3 与 D-exit 均已达标并勾选；D-exit 仅覆盖 D1/D2/D3，三阶段统一不中断基准对照为 E4 独立后续义务（见下方 D-exit 出口判定）。

## 证据
- 基线：`483e0f21d806e4d652bce19d0751abc2ea702fcb`（`Complete D2 amplifier protection fail-closed`；工作树仅既有未跟踪 `simulation_resume/`，未读取、未复制、未修改，也未进入候选）。
- 受审候选：相对基线修改授权源码/测试 9 文件 `+2236/-146`（`git diff --shortstat -- app application domain presentation tests`），另更新计划 `docs/断点续测.md` 与台账 `docs/execution-records/断点续测/ledger.md`（两者共 `+3/-3`）并新增本记录；工作树合计 `+2239/-149`。未修改 Spec、D2 记录、真实仪器、业务存档或 `simulation_resume/`。
- 解释器：`.env` 的 `AUTO_TEST_PYTHON=D:\Python_project\Auto_test\.venv\Scripts\python.exe`（Python 3.11.16）。
- 定向最终证据（均为开发反馈，不替代正式验收；runner 已先执行编译检查与依赖锁核对并返回 exit 0；已覆盖页面投影修复后的最终候选）：
  - 命令：`& $python tools/run_tests.py --focus tests.test_resume_amplifier --focus tests.test_resume_safety_gate --focus tests.test_resume_contract --focus tests.test_resume_compat --focus tests.integration.test_resume_safety_gate --focus tests.integration.test_resume_repeated_stop --focus tests.ui.test_resume_ui --focus tests.test_architecture_dependencies --focus tests.test_presentation_boundaries --focus tests.test_exception_taxonomy --focus tests.test_static_quality_gate --focus tests.test_runtime_dependency_contract --focus tests.test_qml_release_gate --focus tests.test_qt_widget_cleanup --evidence pg05/D3/final9`
    - 实际证据：`artifacts/pg05/D3/final9/20270102T084858Z-6d61a733aa2d/`，exit 0（47/44/65/11/16/5/49/76/22/16/18/43/4/2 tests 全部 OK；含 D3 单元用例、新增 UI 投影用例、既有校准/配置/租约/安全门测试及 7 个仓库门禁）。
  - 命令：`& $python tools/run_tests.py --focus tests.integration.test_resume_flow --evidence pg05/D3/final10`
    - 实际证据：`artifacts/pg05/D3/final10/20270102T085128Z-dd4650978fb8/`，exit 0（87 tests OK；含两项新增 D3 跨进程 Mock 主功放用例及页面投影与安全门/服务/端口首点一致性断言）。
  - 正式全量离线验收：命令 `& $python tools/run_tests.py --evidence pg05/D3/acceptance`；解释器为 `.env` 指定的 `D:\Python_project\Auto_test\.venv\Scripts\python.exe`（Python 3.11.16）。实际证据：`artifacts/pg05/D3/acceptance/20270102T085854Z-82f5dbeafe9e/`；metadata `scope.mode=offline`、`scope.selection=full`、`schedule=fast`、`status=passed`，总 `exit_code=0`，37 steps 全部 `exit_code=0`，0 failed、0 unrun；独立 `exit-code.txt` 为 `0`。
  - 页面投影修复对照证据：`artifacts/pg05/D3/ui-fixed/probe-output.txt`（`ui_next_start` 与 `gate_aligned_start` 均为 `unfinished_frequency / 1.1 GHz / -20.0 dBm / round 4`）；原缺口失败证据保留于 `artifacts/pg05/D3/ui-gap/probe-output.txt`（修复前 `1.0/protection_rescan`）。
  - 格式自检：`git diff --check` 无空白错误（仅 Git 提示 LF→CRLF 转换）。
- 核心实现与判据：
  - 共享权威计划：`domain/resume/models.py` 新增 `AmplifierResumePlan`、`amplifier_protection_rescan_required`、`plan_amplifier_resume`；`ResumeFacts` 增加 `protection_rescan_required`（默认 `True` 保持保守校验）；安全门 `_compute_service_aligned_start`、管理服务 `resume_in_active_lease`、功放服务 `_plan_resume` 与页面投影 `compute_next_start_position` 共用同一计划，授权闭合的触发频点不再触发旧保护起点投影；未授权闭合/旧轮仍要求保护重扫。
  - 服务纵深校验：`_lease_authorized_resume`/`_plan_resume` 校验授权起点与计划首频点、首目标功率、轮次及 `protection_rescan` 原因一致，不一致拒绝为 `resume_start_mismatch`；同一次已授权尝试经公开 sweep 闭合起点后再续扫剩余频点仍兼容。
  - Mock 主功放接线：`app/gui_runtime.py` 让受控持久 Mock 根启用主功放断点存档、冻结读数校验与主功放安全门/恢复入口；Mock 不支持阶段回归改为仅断言未交付的 `driver_mapping` 拒绝。
  - 清理未完成阻断：`_ProductionResumeSafetyGate` 在进入租约前/租约内读取 `FileCleanupEvents` 的最近一次该 run/stage 清理生命周期；状态非 `succeeded`（未知/失败）或不可读时以 `cleanup_incomplete`/`cleanup_state_unreadable` 拒绝且保留存档；无清理事件的旧档保持兼容。
  - 跨进程恢复：`tests/integration/test_resume_flow.py` 使用独立子进程与临时隔离持久根，记录有序端口读数地址（`frequency_ghz`/`power_dbm`）与 `close_all` 事实，并在恢复前用 `build_resume_projection` 断言页面 `next_start` 与安全门首次继续起点/服务首点/端口首笔一致。普通读数故障子进程完成收尾并退出；新进程只按持久断点恢复：失败读数未计入已完成点、1.1 从新轮首个计划功率点重扫、已闭合 1.0 跳过、旧提交保留但不入正式轮、正式结果唯一且只发布一次。保护场景中子进程在 1.0 触发保护，另一子进程清除后经安全门重扫闭合 1.0 并在 1.1 首读注入普通故障，再一新进程恢复：页面投影、安全门起点、服务首点与端口首笔采样均为 1.1 首个计划功率点，且旧保护中止轮不入正式选轮。
  - 反例覆盖：安全门/服务起点不一致（单元伪造旧 `protection_rescan` 握手被 `resume_start_mismatch` 拒绝；未授权直接闭合触发频点仍要求保护重扫）、端口首笔地址断言（首读地址错位即失败）、失败读未计入、清理失败持久化后跨进程恢复被拒且零端口/零读数/零库写、跨进程容器配置漂移/冻结读数快照篡改/模式漂移均被拒且零端口/零读数/零库写、页面投影未授权闭合仍保护重扫且活动保护无下一位置、旧档投影回归、保护未知/旧档沿用 D2 现有 fail-closed 测试通过；校准摘要不符与租约占用/串租约由 `tests.test_resume_safety_gate` 与 `tests.integration.test_resume_safety_gate` 既有测试在 final9 中通过。
- 未验边界：E3 阶段实际两条页面路径与完整 UI 交互验收仍由 E3 完成；D3 正式全量离线验收已通过，完整接线模块均包含在该全量证据中；未验证真实仪器或业务存档，未启用真机主动续测，真实主动续测默认关闭且需独立授权。
- 边界与保持：既有完整结果、有效存档、模式隔离和真机默认关闭保持；保护未知 fail-closed、已授权重扫状态与旧档只读兼容保持；故障注入仅使用临时隔离根、仿真端口与打包 Mock 数据；仓内既有未跟踪 `simulation_resume/` 未触碰。

## D-exit 阶段出口
- 出口判定：D-exit 通过并已勾选（`docs/断点续测.md` 的 D-exit 已勾选；E-exit 保持未勾选）。D-exit 判据仅覆盖 D1、D2、D3：功放未闭合频点新轮重扫、保护未知 fail-closed、安全门起点/服务首点一致性及普通读数故障跨进程恢复；三阶段统一不中断基准对照由 E4 独立后续执行，不阻断 D-exit。
- 覆盖步骤跨步依据：
  - D1（功放新轮重扫与压缩闭合）：步骤记录 [D1 记录](../D1/record.md) 判定通过，已有正式 full-offline 证据与独立复审；覆盖旧档只读不推断、未闭合频点从首个计划功率点新轮重扫、同轮压缩闭合与旧提交不入正式选轮。
  - D2（保护未知 fail-closed 与保护记录故障注入）：步骤记录 [D2 记录](../D2/record.md) 判定通过，已有正式 full-offline 证据与独立复审；覆盖保护行缺失/写失败/触发后未落库/状态矛盾 fail-closed、活动保护拒绝、清除后经受权路径恢复。
  - D3（安全门起点、首点一致性与跨进程恢复）：本记录判定通过；正式 full-offline 证据 `artifacts/pg05/D3/acceptance/20270102T085854Z-82f5dbeafe9e/`（metadata `scope.mode=offline`、`scope.selection=full`、`schedule=fast`、`status=passed`，37 steps 全部 `exit_code=0`，0 failed/unrun，独立 `exit-code.txt` 为 `0`）；独立复审 `ses_d2a56b5bdffeJ5P0edP6dUsdpo` 无阻断。覆盖共享权威 `plan_amplifier_resume`、授权闭合后进入下一未闭合频点、跨进程失败读未提交/闭合频点跳过/旧轮点不入正式选轮、页面投影与安全门/服务/端口首点对齐、清理失败及配置/冻结读数/模式漂移测量前拒绝且零端口、存档不变。
- 边界与后续：D-exit 不包含 E1/E2/E3 实际页面两条路径、E4 三阶段统一不中断基准与最终门禁（含同配置同冻结读数完整基准对照）；未授权真机主动续测未验证，仍保持默认关闭且需独立授权。未清理任何证据。
