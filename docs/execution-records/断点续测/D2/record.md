# D2 · 功放保护未知 fail-closed 与保护记录故障注入

## 判定
- 判定：通过
- 交付：本次 D2 的 10 个受权源码/测试文件改动、计划 D2 勾选、既有 ledger B2-01 行更新与首次创建本记录，已按项目策略本地提交；提交/版本以完成后实际 git 状态可追溯，不为自引用提交哈希改动受验内容。
- 独立审查：非阻断，结构化回传 `ses_d2b8dd2dcffebINLotiF7gbmiH`（第二次复审）。
- 缺口：D3 保护重扫后安全门起点、服务首点一致性与普通读数故障跨进程恢复，E 阶段完整页面验收均不属于本步且未声称完成。非阻断覆盖边界：旧 schema 无 armed 列端到端专项主要覆盖安全门，服务使用同一 resolver 但无独立无列端到端用例；正常真实扫描 arm/disarm 正向周期未单独断言（不影响 fail-closed，不得写成已测）；非主安全门的部分 `resume_detail` 调用点未扩展，审查认为不影响本候选可达的 missing/armed 路径。以上保守列入边界，不新增扩范围工作、不改断言。
- 责任编号：B2-01
- 出口：未触发（D-exit 覆盖 D1/D2/D3，D3 未完成）

## 证据
- 基线：`3dbfefdbe300c079a5bcb2835eeb28bee1287a9c`（执行时 HEAD；工作树仅既有未跟踪 `simulation_resume/`，未读取、未复制、未修改，也未进入候选）。
- 受审候选：相对基线仅修改授权 10 文件（源码 6：`application/measurements/amplifier_service.py`、`application/resume/management_service.py`、`application/resume/safety_gate.py`、`domain/resume/models.py`、`infrastructure/persistence/resume_schema.py`、`infrastructure/persistence/sqlite_resume_store.py`；tests 4：`tests/test_resume_safety_gate.py`、`tests/test_resume_amplifier.py`、`tests/test_resume_compat.py`、`tests/integration/test_resume_safety_gate.py`），返工后 `+1274/-23`（交付前 `git diff --shortstat` 实际值）；无用户未跟踪内容进入候选。
- 提示词版本：`1b989a546f9648f428412aed38466d9df330d661`（执行时提示词仓库 HEAD，工作树干净）。
- 独立审查：非阻断；结构化回传 `ses_d2b8dd2dcffebINLotiF7gbmiH`（第二次复审）。
- 定向最终证据：`artifacts/pg05/D2/rework2-final3/20270102T044206Z-d800b42fc6e7/`，4 模块 `tests.test_resume_safety_gate` 44、`tests.test_resume_amplifier` 45、`tests.test_resume_compat` 11、`tests.integration.test_resume_safety_gate` 16 均 OK，exit 0。受影响广回归 `artifacts/pg05/D2/rework2-broad/20270102T043433Z-b3bd8ae97a80/` 18 模块 exit 0。负向回归证据 `artifacts/pg05/D2/rework2-negative/20270102T044152Z-429dd6934395/` exit 1 是临时恢复旧错误顺序后的预期反例，证明 `MessageEvent` sink 回调异常会被断言检测；正式修复后 rework2-final3 exit 0，不得表述为未解释的产品失败。
- 正式证据：`artifacts/pg05/D2/acceptance-final/20270102T044826Z-4a34bd5ca588/`；`.env` 配置的 Python 3.11.16；`tools/run_tests.py --evidence pg05/D2/acceptance-final` full offline / default fast；metadata status `passed`、`exit-code.txt` 0、37 steps 全部 exit 0、0 failed、0 unrun；step 03/04 有 7/3 个环境条件 skip（Windows symlink 权限、matplotlib slow-render opt-in），按 AGENTS 正常处理；已知 offscreen flake 测试所在 step 02 报 79 OK。
- 核心判据：显式保护基线/armed 持久化；未知/缺行/矛盾/写失败 fail-closed；旧 schema 缺 armed 列从入口即 fail-closed；越限后 `MessageEvent` sink 回调异常保持 `armed=True` 且解析 unknown；活动保护拒绝；经明确确认清除并满足租约/安全检查后按 B3 规则从新轮起点恢复；普通停止/读数故障由已知 baseline 而非缺失状态解释；拒绝时零端口工厂/连接/尝试/采点且存档字节与行不变。
- 边界与保持：未声称 D3 跨进程普通读数恢复、安全门首点一致性与 E 页面验收完成；服务级无列端到端与 arm/disarm 正向周期未单独断言（保守列为边界）；不新增偏差；既有完整结果、有效存档与证据保持；本步未触发真实硬件或业务存档故障注入。
