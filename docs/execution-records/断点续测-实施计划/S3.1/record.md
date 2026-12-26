# S3.1 · 停止/异常退出生命周期与多次中断恢复

## 判定
- 判定：通过
- 交付：完成停止、取消、通信失败、保护中止、写入失败与异常退出的统一续测生命周期；安全清理先于数据库收尾，停机报告与最后提交快照一致；补充连续三次停止-恢复、硬退出租约接管和写失败回归。实际变更为 S3.1 白名单内 10 个文件，计划勾选与本记录同批更新；已提交于本次交付提交。
- 独立审查：L3 独立审查通过，无阻断 finding；4 项低严重度观察已记录为后续 S3.2/S5.1 交接，不阻断本步。报告：`artifacts/resume-plan/S3.1/review/l3-20261226T191800Z-k3/review-report.md`
- 缺口：真实硬件、hardware smoke 与断电耐久性未运行，符合计划排除；S3.2 安全门/安全启动与 S5.1 生产组合根注入仍由后续步骤验收。审查观察 L3-OBS-1（分类启发式）、L3-OBS-2（非标适配器）、L3-OBS-3（测试替身）和 L3-OBS-4（交接语义）不阻断本步。
- 责任编号：S2.2-N1
- 出口：未触发（C-exit 待 S3.2、S3.3 交付后核验）

## 证据
- 基线：业务 HEAD `8536ba472189d5653eab53c07e40eeaa5be6fe40`；Spec SHA-256 `AB2B153CEFA0B7B95B01420E762B4D971169590E77BE6838234A42F1A7F65618`；`.env` Python `D:\Anaconda\envs\Auto_test\python.exe`，3.11.18。
- 受审版本：相对基线修改 8 个既有文件并新增 `tests/test_resume_interruptions.py`、`tests/integration/test_resume_repeated_stop.py`，共 10 个白名单文件；`application/lifecycle/measurement_lifecycle.py` 在白名单内但未修改。计划、台账和门禁文件仅在审后交付批次产生本记录、台账终态与 S3.1 勾选差量。最终快照：`artifacts/resume-plan/S3.1/verification-freeze/snapshot-20261226T113845Z/snapshot.json`。
- 提示词版本：`C:\Users\dell\.config\opencode\prompt-system` HEAD `fe1448367e9e0765c3afd0828b9440cf2bd4c469`，工作树干净。
- 判据与反证：正式命令 `tools/run_tests.py --evidence resume-plan/S3.1/verification` 使用 offline/full/fast，33/33 步骤退出 0，合计 5652 tests，0 failure、0 error，10 个既有环境/慢渲染 skip；证据 `artifacts/resume-plan/S3.1/verification/20261226T111134Z-5d0ef16e8246/`。首次正式批次因新增直接仪器端口访问触发边界门禁而退出 1，原始证据保留于 `artifacts/resume-plan/S3.1/verification/20261226T104950Z-a1fb9102cbd7/`；修复后定向复验与完整正式重跑通过。独立审查 `--review` 退出 0，307 tests 通过；7/7 独立探针通过，证据与观察见 `artifacts/resume-plan/S3.1/review/l3-20261226T191800Z-k3/`。本步 `S2.2-N1` 已在台账同步结为 `fixed`。
- 出口证据：未触发。B-exit 已由 S2.4 记录核证；C-exit 待 S3.2、S3.3 完成后按计划运行完整离线命令及 launcher 检查。
