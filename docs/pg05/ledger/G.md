## 阶段 G 步骤记录

### G1 · 完整 Mock 路径验证，无驱放
- 状态：非阻断。独立审查确认路径、归档和正常关闭判据通过；冻结 diff 的中文显示问题已补存并核验原始 UTF-8 差异，受审源码未变。
- 交付：`test: G1 验证无驱放 Mock 完整路径`（测试、本记录、计划 G1 勾选同次提交，以 Git 历史定位）。
- 影响与出口：`tests/integration/test_independent_configuration_wizard.py` → `launcher --quick-preview` → 独立向导、仿真测量、报告与历史、正常关窗。向导模块新增进程级用例并加强既有配置夹具的页面核对；计划点名的 `test_simulated_run_lifecycle` 和 `test_run_history_service` 做兼容回归，无需改动；整层出口 G6，批次 G-1。
- 判据及反证：配置新建和载入、绑定、排布、电源、测试配置、线损、功放、历史及关闭逐项验证，实际子进程退出 0。归档文件清单、业务数据、历史及清理事实与执行前基线一致，独立审查补比对 HTML；跳过电源页和报告缺图均在预期断言失败并非零退出（L2）。计划三模块及提交用全量离线回归均通过；审查核证通用门禁、独立复跑专项。
- 台账变化：新增、继承本步责任、解决和改派均无。写前核对全局 11 条 `open`，其中 7 条未分配；D-217/D-218 同号修订以末行为准，无 G1 阻断。D-186 现有接受结论不变，另核已冻结配置只读前缀出现一次。D-194/D-218 本步未复现。
- 剩余事项：无 G1 待办。F 阶段出口保持独立，G1 的直接前置按计划为 F1～F8；阶段和批次出口分别核验。
- 验证缺口：报告图校验实际文件、文件签名和相对链接，未比较像素；系统浏览器打开以拦截 QDesktopServices 调用验证目标路径。连接失败或清理态的文案、真实仪器和原生窗口对话框未纳入本次无驱放离屏场景。
- 本步证据：[G1 执行与审查记录](../../../artifacts/pg05/G1/execution/b2f0f071bc094e0489852887b26d1ca5-snapshot/record.md)（本地 `artifacts/`）；复跑入口为 `tests.integration.test_independent_configuration_wizard.NoDriverMockPathTests`。
