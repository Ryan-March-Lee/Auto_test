# C1 · 驱动映射未闭合频点新轮重扫与旧档只读

## 判定
- 判定：通过
- 交付：按 B3 裁决落实驱动映射未闭合频点新开轮重扫及旧档缺失轮次状态只读兼容。`application/measurements/driver_mapping_service.py` 的 `_plan_resume` 让新轮号晚于库内所有已持久化轮次、点事实及大于 1 的当前进度轮；旧档缺轮次登记不复用旧点轮号或回填，全新无事实任务仍从第 1 轮开始。`domain/resume/models.py` 对点事实所属的最新轮缺失状态行返回 `None`，不回退旧完整轮或推断闭合。`infrastructure/persistence/sqlite_resume_store.py` 对已有点事实但缺少轮次登记的旧轮拒绝补写状态或写入新点。三项 C1 测试模块补充旧档缺状态、跨轮结果拒绝、raw/目标命中中断后新轮恢复、闭合与仅发布零采点回归。增加默认关闭、显式隔离目录启用的证据导出，保存 SQLite 快照/哈希、模拟端口顺序、归档状态和发布观察。未修改 `application/measurements/driver_mapping_search.py`、`application/resume/checkpoint.py`、计划、ledger 或其他业务范围文件；未暂存、未提交；未读取、复制或改动未跟踪 `simulation_resume/`。
- 独立审查：通过，无阻断；复审核验 C1 候选、opt-in 证据导出、正式验收日志及 15 份 SQLite 快照的内容和哈希。结构化回传 `ses_d2e813896ffexmkwzsErIdClsQ`。
- 缺口：安全门对旧档缺失轮次状态点事实的轮次起点推导尚未与服务一致，另有页面下一位置可能继续依赖旧进度标记；涉及显式继续安全门及页面展示的补证归 C2/E2，须核对安全门起点、服务首点、端口首笔和页面位置一致后关闭。未验证进程强杀/WAL 断电窄窗口、真实硬件安全门、完整页面两条路径及功放相关路径（按计划归 C2、D/E 步骤）。未引入或回填逐点搜索状态、目标游标或版本化轮次状态。
- 责任编号：B1-01（C1 实施）
- 出口：未触发

## 证据
- 基线：`af0287a334707311db2b51f88737301279cbbde6`；改前 `git status --short` 仅有未跟踪 `simulation_resume/` 业务运行材料，业务文件无差异。
- 受审版本：工作树修改 `application/measurements/driver_mapping_service.py`、`domain/resume/models.py`、`infrastructure/persistence/sqlite_resume_store.py`、`tests/test_resume_driver_mapping.py`、`tests/test_resume_compat.py`、`tests/test_resume_formal_result_builder.py`，首次创建本记录；无暂存/提交，计划与 ledger 未改，未跟踪 `simulation_resume/` 未读取、未复制、未修改。
- 提示词版本：`c01d81376a99da923fc044e8330c2ca147632ae0`；执行模型 `ds-backup/deepseek-v4.1-flash`（用户指定）。
- 判据与反证：从 `.env` 读取并验证绝对解释器 `D:\Python_project\Auto_test\.venv\Scripts\python.exe`（Python 3.11.16）后执行以下定向反馈（均为开发反馈，不是正式验收）：
  - `& 'D:\Python_project\Auto_test\.venv\Scripts\python.exe' tools/run_tests.py --focus tests.test_resume_driver_mapping --focus tests.test_resume_compat --focus tests.test_resume_formal_result_builder`：首次 Run ID `pa-auto-test-20270101T133056Z` 与第二次 `pa-auto-test-20270101T133132Z` 均因新增用例 `test_single_frequency_multi_target_resume_after_interruptions_starts_from_new_round` 的 `before_first_raw_commit` 子场景把全新任务第 1 轮新点误当旧点比较而有 1 项断言失败（实现未改，仅修正测试断言）；第三次 Run ID `pa-auto-test-20270101T133158Z` 编译检查与依赖锁检查通过，3 个模块全部通过（driver_mapping 26 项、compat 9 项、formal_result_builder 8 项，共 43 项，exit 0）。
  - `& 'D:\Python_project\Auto_test\.venv\Scripts\python.exe' tools/run_tests.py --focus tests.test_resume_contract --focus tests.test_resume_store --focus tests.test_resume_amplifier`：Run ID `pa-auto-test-20270101T133223Z` 编译检查与依赖锁检查通过，3 个模块全部通过（contract 65 项、store 108 项、amplifier 36 项，共 209 项，exit 0），用于确认共享领域/存储改动未破坏既有约据。
- 定向开发反馈：增加 opt-in 证据导出后，`tests.test_resume_driver_mapping` 27 项、`tests.test_resume_compat` 9 项、`tests.test_resume_formal_result_builder` 8 项共 44 项通过，Run ID `pa-auto-test-20270101T140112Z`；runner 编译与依赖锁检查通过。导出器首次处理 `MappingProxyType` 时有 1 项 ERROR，修复序列化后重跑通过，失败现场留在 `artifacts/pg05/C1/evidence-probe-failed-run1/`。
  - `git diff --check` 无空白错误（Git 提示部分文件 LF 将被换行为 CRLF）。
- 正式验证：按项目 runner 对最终业务候选执行全量离线正式验收，Run ID `pa-auto-test-20270101T140416Z`，exit 0，38 个执行步骤全部通过，含编译、依赖锁、仓库门禁、UI、根目录/单元/仿真及逐模块隔离接线；证据目录 `artifacts/pg05/C1/final-acceptance/20270101T140416Z-5194fe7061b4/`。正式日志中三个受影响模块分别 27、9、8 项通过。runner 的 `metadata.json` 不含候选内容哈希；审查者以验收开始时间、实际日志中的新增测试及验收后候选未变动核实匹配。
- 专项证据：`artifacts/pg05/C1/evidence-probe/` 含 7 个 UTF-8 `evidence.json` 和 15 个 SQLite 快照，覆盖缺状态旧档、三个中断边界、多频点闭合/重扫与仅发布、唯一正式发布；主控与独立审查者逐一复算快照 SHA-256/大小并核对快照归档内容，全部匹配。每份记录包含中断前后数据库副本、模拟端口操作/读数顺序、旧点保留、正式轮次、交付状态及发布观察。
- 判据与反证：新增回归断言覆盖——缺轮次状态旧档只读加载、不推断/回填，续测新轮晚于旧点且正式结果不含旧点；更高位置点事实缺状态时不回退旧闭合轮；单频点双目标在首笔 raw 前、raw 后目标前及首个目标命中后中断，续测均从新轮起点重新探测，raw/target 正式内容仅来自新轮；闭合轮与仅发布恢复零采点，结果发布及重复调用行为符合唯一发布契约；正式结果构建拒绝跨轮拼接和缺状态轮次回退。全量正式结果与独立审查结论支持本步判定；未覆盖安全门/页面路径未写为通过。
