# S3.3 · 未完成阶段任务管理 UI、加载与重新开始

## 判定
- 判定：通过
- 交付：完成未完成阶段任务分类、发现提示、加载展示、命名、阶段删除、显式继续入口与重新开始 UI；未完成任务与校准输入/完整结果分离，管理操作经恢复管理端口，继续操作进入 S3.2 安全门。计划勾选和本记录随本次审后交付。
- 独立审查：L3 独立审查通过，0 项阻断；N1–N3 为非阻断观察，不触发返工。报告：`artifacts/resume-plan/S3.3/review/l3-review-20261226-final/review-report.md`
- 缺口：无本步骤阻断缺口。N1（整运行删除 spy 未注入）、N2（快照 digest 受排除项变化影响）、N3（管理错误替身与宽异常集合）均为非阻断观察，依据及边界见独立审查报告。
- 责任编号：无
- 出口：未触发（C-exit 待 S3.1、S3.2、S3.3 交付后核验）

## 证据
- 基线：业务 HEAD `c1bf9dd2da11c3a83828faa965e15d2f72ff8887`；Spec SHA-256 `AB2B153CEFA0B7B95B01420E762B4D971169590E77BE6838234A42F1A7F65618`；项目 Python `D:\Anaconda\envs\Auto_test\python.exe`，3.11.18。
- 受审版本：19 个白名单文件（15 个既有文件修改、4 个文件新增），无越界业务改动。新增 `presentation/qt/resume_view_model.py`、`presentation/qt/quick/resume_session.py`、`presentation/qt/quick/UnfinishedMeasurements.qml`、`tests/ui/test_resume_ui.py`；修改 `presentation/qt/calibration_selection.py`、`presentation/qt/load_target_model.py`、`presentation/qt/stage_result_loading.py`、`presentation/qt/measurement_controls.py`、`presentation/qt/measurement_page_session.py`、`presentation/qt/quick/workspace.py`、`presentation/qt/quick/measurement_session.py`、`presentation/qt/quick/measurement_controls_adapter.py`、`presentation/qt/quick/MeasurementControls.qml`、`presentation/qt/quick/MeasurementResults.qml`、`tests/ui/test_calibration_selection.py`、`tests/ui/test_measurement_controls.py`、`tests/ui/test_measurement_session.py`、`tests/ui/test_workspace_state.py`、`tests/ui/test_external_stage_result_adoption.py`。受审快照：`artifacts/resume-plan/S3.3/implementation/snapshot-20261226T172058Z/snapshot.json`，digest `054e6bf724dd9188374a8d14e518c09767e79d89d061b7b3163c12ecba2d8ea2`。
- 提示词版本：`C:\Users\dell\.config\opencode\prompt-system` HEAD `fe1448367e9e0765c3afd0828b9440cf2bd4c469`，工作树干净。
- 判据与反证：正式命令 `& <AUTO_TEST_PYTHON> tools/run_tests.py --layer ui --evidence resume-plan/S3.3/verification` 第二次运行退出 0；编译与依赖核验通过，7 项仓库门禁 180 tests 通过，UI discovery 1443 tests 通过。原始结果：`artifacts/resume-plan/S3.3/verification/20261226T172454Z-dc975f4b4d84/metadata.json`、`stderr.log`、`stdout.log`、`exit-code.txt`。正式运行前后快照使用相同排除项并经 prompt-evidence verify 核验为 `verified`、零文件差异、无基线漂移：`artifacts/resume-plan/S3.3/verification/snapshot-20261226T172435Z/snapshot.json`、`snapshot-20261226T172657Z/snapshot.json`、`artifacts/resume-plan/S3.3/verification/verify-20261226T172731Z/verification.json`。L3 独立审查报告核对 UI 端口边界、分类隔离、多阶段命名、目标阶段删除与取消零副作用、拒绝矩阵、恢复摘要与起点、配置变化分支、重启新 run、显式继续安全门、零仪器调用及 Page/Qt 边界，结论通过：`artifacts/resume-plan/S3.3/review/l3-review-20261226-final/review-report.md`。
