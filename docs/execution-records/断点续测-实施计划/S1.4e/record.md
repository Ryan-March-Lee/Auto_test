# S1.4e · 重新开始

## 判定
- 判定：通过。
- 交付：`restart_task` 经应用层既有运行快照流程创建全新 `run_id`、同阶段 `stage_task_id` 与独立 SQLite 库，初始进度为 0 且不继承旧点、尝试或恢复历史；移除 `store_for_run`/`self._store_for_run` 回退，原任务通过只读工厂定位，快照创建和失败补偿均在锁外执行。新配置正文从新容器落盘快照回读构造并通过 `verify_stage_task_config_snapshot`；校准正文按摘要复制；失败只补偿本次新容器，补偿失败保留现场并继续抛出原异常，原库/WAL、原阶段行和无关运行保持不变。
- 独立审查：通过，0 阻断、0 需裁决、0 非阻断偏差项；报告 `artifacts/resume-plan/S1.4e/review/l3-review-20261225T110438/review-report.md`。独立复跑、写旧库变异、错误 CONFIG 来源变异、锁内补偿变异及盲删补偿变异均按审查报告通过/可区分。
- 缺口：`launcher.py --check`/`--validate-config` 留待 `A-exit`；真实硬件、断电耐久性和符号链接逃逸权限测试不在本步授权范围。这些限制不阻断本步判定。
- 责任编号：`S1.4-N3` 已由本步解决并转为 `fixed`；`S1.2-N4`、`S1.2-N5`、`S1.4-N4` 仍由后续责任步骤负责。
- 出口：未触发；`A-exit` 仍待 S1.4f 交付后统一核验。

## 证据
- 基线：业务 `main` HEAD `83b3c77173b49778af62cd089491aeed7f8ed2ac`；当前 Spec SHA-256 `AB2B153CEFA0B7B95B01420E762B4D971169590E77BE6838234A42F1A7F65618`；Python 按 `.env` `AUTO_TEST_PYTHON=D:\Anaconda\envs\Auto_test\python.exe`（3.11.18）。
- 受审版本：实施前快照 `artifacts/resume-plan/S1.4e/implementation/main-freeze-20261225T101933956Z/snapshot-20261225T021934Z/snapshot.json`，digest `28aeab17b927084f9b0b7b4dab6925d26825a19bb8d067dca633c94f2ad43186`；实施后快照 `artifacts/resume-plan/S1.4e/implementation/main-post-20261225T105549994Z/snapshot-20261225T025550Z/snapshot.json`，digest `9d466b4510315f3697c2e33dfde463c86ba5d6a55558f1de90e28b646a0be9de`。快照内容差异恰为计划白名单 5 个文件，无新增、删除、模式变化或未跟踪业务文件；前后 `verify` 的 `baseline_changed=false`、`drift=0`，首次比较因两次证据输出目录自排除项不同返回 `exclusions_changed`，独审收尾对 post 快照复核退出 0。
- 正式验证：`tools/run_tests.py --evidence resume-plan/S1.4e/verification`，offline/full/fast，32/32 步退出 0，完整仓库门禁、UI、unit、simulation 与独立进程 integration 均执行；正式证据 `artifacts/resume-plan/S1.4e/verification/20261225T025804Z-9f36d49ca562/`，共 5469 项测试，10 项既有基线跳过，本步 3 个核心模块 0 skip。
- 独立审查：报告及独立证据 `artifacts/resume-plan/S1.4e/review/l3-review-20261225T110438/`；三核心模块 `--review` 复跑 144 项、0 skip、退出 0。真实 `RunRepository`/`SqliteResumeStore` 正对照、写前拒绝矩阵、锁外失败补偿与原异常传播、原库/WAL 不变、应用层导入/签名/纯函数一致性及 M1–M4 变异反证均通过。
- 交接：S5.1 生产组合根须注入 `run_repository`、`ownership`、`storage_locks`、`resume_store_factory`（`create_schema=False`）与 `restart_store_factory`（`create_schema=True`），不得传 `store_for_run`；正式组合根接线仍由 S5.1 负责。
