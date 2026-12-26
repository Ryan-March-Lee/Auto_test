# S3.2 · 显式继续安全门与安全启动顺序

## 判定
- 判定：通过
- 交付：实现显式继续安全门、七类安全条件矩阵、同一会话租约内重检与安全启动、冻结校准恢复及默认组合根测量路径；计划勾选和本记录随本次审后交付。
- 独立审查：L3 独立复审通过，无阻断项。原审查的 3 项阻断均已修复并由正式回归覆盖；N1–N4 观察均已补齐修复。5 项非阻断观察及其适用边界见 `artifacts/resume-plan/S3.2/review/review-20261227-final/review-report.md`。
- 缺口：真实硬件、真实 VISA 重连和断电耐久性未验证，符合计划排除；默认安全门与仿真/文件探针的正式离线验证通过。非阻断观察不影响 S3.2 判定，后续接线按审查报告所列边界处理。
- 责任编号：无
- 出口：未触发（C-exit 待 S3.3 交付后核验）

## 证据
- 基线：业务 HEAD `b80853fbe08a1c8da080b598160847071e580028`；Spec SHA-256 `AB2B153CEFA0B7B95B01420E762B4D971169590E77BE6838234A42F1A7F65618`；项目 Python `D:\Anaconda\envs\Auto_test\python.exe`，3.11.18。
- 受审版本：7 个变更文件，均在 S3.2 白名单内：修改 `app/gui_runtime.py`、`application/ports/measurement_session.py`、`tests/test_measurement_session_port.py`、`tests/test_safety_flows.py`；新增 `application/resume/safety_gate.py`、`tests/test_resume_safety_gate.py`、`tests/integration/test_resume_safety_gate.py`。冻结 digest `53ecf8047115454f257e41f9e3957482ab6d56cc800fbdb675c8880e265de73b`，前后快照零差异：`artifacts/resume-plan/S3.2/final-freeze/snapshot-20261226T154531Z/snapshot.json`、`snapshot-20261226T154609Z/snapshot.json`；核验 `artifacts/resume-plan/S3.2/final-freeze/verify-20261226T154642Z/verification.json`。
- 提示词版本：`C:\Users\dell\.config\opencode\prompt-system` HEAD `fe1448367e9e0765c3afd0828b9440cf2bd4c469`，工作树干净。
- 判据与反证：正式命令 `tools/run_tests.py --evidence resume-plan/S3.2/verification` 使用完整离线 fast 范围，34/34 步退出 0，证据 `artifacts/resume-plan/S3.2/verification/20261226T154130Z-5cadcd6434bd/`。新增 S3.2 单元测试 28 项和集成测试 15 项纳入正式 runner。覆盖安全门失败零仪器动作、单租约贯穿与并发阻断、构造失败和扫描前失败的同租约安全清理、线损等待及路径 2 确认、真实默认装配、校准正文类型/摘要、驱放通信中断重扫、主功放驱动校准组合与保护重扫、恢复起点一致性及锁外伪造租约/缓存报告反例。独立 L3 复审证据：`artifacts/resume-plan/S3.2/review/review-20261227-final/review-report.md`。
