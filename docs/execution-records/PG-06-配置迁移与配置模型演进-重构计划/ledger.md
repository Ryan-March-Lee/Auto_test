# 执行记录

提示词系统版本：main @ 147880ae6c73afc82d8a1275878340fcbb17647d（clean；由草稿期 42e6dbbc2f3011da907f4a1c9477d4352b942201 dirty 的同一内容提交而来，内容未变）
计划：docs/PG-06-配置迁移与配置模型演进-重构计划.md

## 偏差台账
| 编号 | 步骤 | 现象 | 类别 | 严重度 | 阻断 | 状态 | 处置与依据 | 责任步骤/位置 | 证据 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| D-01 | S1.3 | `tests/ui/test_application_coordinator.py` 不在计划修改范围，其 `test_load_configuration_reads_through_the_gui_data_service` 原夹具无 `schema_version`，新契约下磁盘读取失败关闭导致既有测试失败 | 范围偏差 | 低 | 否 | closed | 主控授权落点调整（授权最小适配）：仅补有效 `schema_version: "1.2"`，保留原身份/拷贝断言与硬不变量；审查核证并追认 | S1.3 / `tests/ui/test_application_coordinator.py:1843-1849` | 正式验证 `artifacts/pg06/S1.3/verification/run-20261219T043142Z`；独立审查 `artifacts/pg06/S1.3/review/` |
| D-02 | S1.3 | `application/configuration_authoring.py` 新增公开委托方法 `ConfigurationAuthoringService.classify_version`，计划只点名模块级 `classify_configuration_version` | 未授权决定 | 低 | 否 | closed | 主控追认该最小委托入口（满足协调器用已登记导入的 `ConfigurationAuthoringService` 注入、不扩 Qt 业务导入基线）；唯一实现仍为模块级 `classify_configuration_version`，不构成第二版本集合/判断；`S1.4/S1.5/S3.2` 继续复用同一分类不另写判断 | S1.3 / `application/configuration_authoring.py:404-408` | 同 D-01：`artifacts/pg06/S1.3/verification/run-20261219T043142Z`、`artifacts/pg06/S1.3/review/` |
| D-03 | S1.4 | `application/configuration_authoring.py` 不在计划 S1.4 修改范围，新增公开 `validate_template_document` 与 `configuration.template` 问题码 | 范围偏差（授权落点调整） | 低 | 否 | closed | 用户执行前明确批准最小范围修订（加入该文件、新增模板校验委托、不改 Qt 业务导入基线/硬不变量）；计划 S1.4 修改范围补注；唯一实现、无第二版本集合 | S1.4 / `application/configuration_authoring.py` | `fix2/targeted/20261219T085303Z-d947db1b4671`、`verification-r3/run-20261219T090259Z`、`review-r3/` |
| D-04 | S1.4 | 根 1.0 `load_combined_configuration` 在停止支持错误外仍产生 domain 拒绝细节错误 | 计划冲突 | 低 | 否 | closed | 1.0 根在备份/写盘前被拒绝；额外错误只是同一拒绝细节，不读取转换/不保留现场值；首错明确含停止支持/重新创建；按保守解释接受 | S1.4 / `infrastructure/config/json_config_repository.py:101-111` | `review-r3/probe_f3_legacy_shape.log` |
| D-05 | S1.4 | 模板根/段均 1.2 但编辑段与正式段 stale 时模板校验不报问题，重建写盘后重读报 stale | 计划冲突 | 低 | 否 | fixed | S3.1 已补模板 stale 检查并将 stale 比较收窄到 authoring 派生键（用户明确批准，同步修订模板校验原不调用 authoring 入口契约）；模板校验对 stale 返回 `configuration.template` 并保留段路径，真实控制器重建在频率/通道电压场景均拒绝、保存调用 0、原字节与页面状态不变且无备份；主控核证独立审查通过、无未授权决定。原发现处置：下一动作：S3.1 补模板 stale 检查或计划书面接受；验收：stale 模板重建被拒绝且原文件/无备份不变，或计划明确接受；不阻塞 S1.4 | S1.4 / `application/configuration_authoring.py` stale 检查（S3.1 解决） | 原发现 `review-r3/probe_f6_stale_template.log`；S3.1 正式验证 `artifacts/pg06/S3.1/verification/formal-run/run-20261219T143856Z/`、独立审查 `artifacts/pg06/S3.1/review/`（`probe-d05/20261219T145128Z-7439b0d61561/stdout.log`、`probe-oldnew/20261219T145142Z-f7abc93936c2/stdout.log`、`verify-end/verify-20261219T145209Z/verification.json`）、`S3.1/record.md` |
| D-06 | S1.4 | 1.0 命名快照加载后暴露根重建，点击覆盖根 config 且无备份、虚假“已备份”提示 | 缺陷修复 | 高 | 是（已解除） | closed | `_root_configuration_loaded` 区分根/快照；快照不提供根重建，根 1.0 仍可重建；回归用例与 QML 探针通过 | S1.4 / `presentation/qt/configuration_editing.py` | `fix1/probes/f1_snapshot_rebuild.log`、`fix1/targeted/20261219T074237Z-d02ee43b0406`、`review-r3/` |
| D-07 | S1.4 | save 成功后 `commit_draft` 未捕获 `ConfigBackfillError`，可能抛出并造成“已写盘/提示失败”歧义 | 缺陷修复 | 中 | 否 | closed | 精确捕获、告警“已写入但页面回填失败”、返回 False、保留原只读现场；注入失败对照通过 | S1.4 / `presentation/qt/configuration_editing.py` | `fix1/targeted/20261219T074237Z-d02ee43b0406`、`review-r3/` |
| D-08 | S1.4 | 模板校验接受根 1.2+正式段 1.1 混合版本，写盘后重读失败 | 缺陷修复 | 高 | 是（已解除） | closed | 模板根/`test_plan`/`run_mapping` 版本必须同为 `OFFICIAL_SCHEMA_VERSION`；混合/缺失/更高版本拒绝；端到端负例通过 | S1.4 / `application/configuration_authoring.py` | `fix2/targeted/20261219T085303Z-d947db1b4671`、`review-r3/probe_f6_f4.json` |
| D-09 | S1.4 | 同秒同名备份被静默覆盖，威胁“保留全部代际” | 缺陷修复 | 中 | 否 | closed | 目标备份已存在时写前抛 `ConfigurationBackupError`，不覆盖既有副本/不写回；正常备份格式不变；冲突/秒级重试用例通过 | S1.4 / `infrastructure/config/json_config_repository.py` | `fix2/targeted/20261219T085303Z-d947db1b4671`、`review-r3/probe_f6_f4.json` |
| D-10 | S2.1 | 计划 S2.1 符号清单未列出 `_version_tuple`（仅列 `_validate_version` 等）；该方法实际由 `_validate_version` 唯一消费，随其同模块迁入 `validation_common.py` | 计划冲突 | 低 | 否 | closed | 主控核证为同模块纯搬移，AST 与函数签名等价，唯一消费者 `_validate_version` 保持等价；无需后续行动 | S2.1 / `domain/configuration/validation_common.py` | `artifacts/pg06/S2.1/implementation/ast-symbol-map.json`；`artifacts/pg06/S2.1/review/independent_review_check.log` |
| D-11 | S2.1 | 计划 S2.1 引用 `tests/ui/test_gui_config_readers.py:747-752` 的内联导入，实际位置为 817-822（此前行号漂移）；改动已按符号定位完成，仅迁移 `validate_run_configuration`，模型类导入留待 S2.2 | 文档 | 低 | 否 | closed | 计划行号与落盘不符属文档偏差；按符号定位的实际落点已正确迁移并核证，无需后续行动 | S2.1 / `tests/ui/test_gui_config_readers.py` | 基线 `626bdee5613e75bc5b142b29d233ffc12e0a7db9` 与当前工作树 `tests/ui/test_gui_config_readers.py`；`artifacts/pg06/S2.1/review/independent_review_check.log` |

（S1.4 当时记录）本步新增 7 条，closed 6、open 1（D-05→S3.1），无未分配；D-05 非阻断，不影响本步交付。

## 待核实
| 编号 | 来源 | 待核实事项 | 核实方法/责任 | 结论与证据 |
| --- | --- | --- | --- | --- |
