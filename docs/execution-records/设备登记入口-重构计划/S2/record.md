# S2 · 实现单设备登记事务和盘面冲突处理

## 判定
- 判定：通过
- 交付：修改 `infrastructure/persistence/instrument_registry.py`、`tests/test_config_write_boundary.py`；首次创建 `tests/test_instrument_registry_registration_contract.py`；与审后记录、计划勾选、台账更新同次提交交付，以本文件及上述文件版本历史定位，不预写提交 SHA。
- 独立审查：通过（S2 通过、S2-exit 通过；无阻断、无台账新增、无缺口、无未授权决定）。最终修正版独立审查完整回执判定通过（结构化回执标识 `ses_d66d29fb6ffeYOFVL6PjgADIjy`）；独立复跑 `tests.test_instrument_registry_registration_contract` 11 tests OK、exit 0；审查前后快照与 verify 均 `verified`。修正前审查的两处非阻断建议已在当前版本闭合，不复述历史过程。
- 缺口：无；S3/S4 属后续步骤，不写成缺口；无其他偏差或未验证项。
- 责任编号：无（D-01、D-02 为既 closed 历史项，原样保留；`open=0`、`unassigned=0`）。
- 出口：S2-exit → 通过；覆盖 S2；依据最终受审版本的独立审查回执与证据，已核锁内重读/判重/before-replace 暂停的受控交错、同身份（含完全相同请求）恰一方成功且等待者以已登记冲突拒绝、不同身份双方成功并同时保留、短码冲突与整表语义保留、替换前失败盘面字节与实例不变、替换后释放异常只读核对且区分已提交/未确认、旧批量 `save()` 路径未改，以及本步正式全量验收证据。S6-exit 未触发。

## 证据
- 基线：业务 `main@ddc5686e9d20036d3ec2be9c34441f359297f698`；提示词 `main@719ad59066dd0e018f82c401b3922025d15c7b8f`。
- 受审版本：相对基线仅三文件未暂存差异：`infrastructure/persistence/instrument_registry.py`（SHA-256 `7d73c6e8301ead8ddb5f69a518dc77e0e07b78e44b2d024c467db5f7346dc2a4`）、`tests/test_config_write_boundary.py`（`7845015930c47083f185cd2ca966d9c5e26a1f637706c056671f13be8b35f585`）、`tests/test_instrument_registry_registration_contract.py`（`f39b5e66461954312d264acd315bb9126d51f50864a59f8ef98fedbebd1063dd`）；最终实现修正快照 `artifacts/device-registration/S2/implementation/correction/snapshot-20261221T150103Z/snapshot.json` digest `df72fecf0a79e84edafa14e3a2a40eb117ebce7ca5d1c16b46237df5937d3c56`。审后仅新增本记录、勾选 S2/S2-exit、更新台账本轮冻结，不改受审内容。
- 提示词版本：`main@719ad59066dd0e018f82c401b3922025d15c7b8f`（工作树干净）。
- 判据与反证：存储并发 L3；正式修正版全量 `tools/run_tests.py` 全量离线 26/26 steps exit 0、24 个 unittest block 共 5093 tests、含 skipped=10 既有环境条件、20 个 integration 模块独立进程、无 hardware，耗时 399.921s；`launcher.py --check` 与 `launcher.py --validate-config` 均 exit 0；独立审查复跑新契约模块 11 tests OK、exit 0，并核锁内顺序、事务边界、可控交错/故障注入反例与旧批量保存路径未改。重验前后及两条 launcher 前后快照与 verify 均 `verified`，受审三文件哈希在写记录前复核不变。
- 出口证据：S2-exit 复用同受审快照的正式全量、launcher、快照 verify 与最终修正版独立审查证据；S6-exit 未触发，不写通过。
- 证据位置：均位于 `artifacts/device-registration/S2/` 下并持久保留供 S6，未清理：最终实现修正快照 `implementation/correction/snapshot-20261221T150103Z/`；正式全量修正版 `formal-correction/20261221T150513Z-1f6410e05f99/`；重验快照与核验 `revalidation/snapshot-20261221T150501Z/`、`revalidation/snapshot-20261221T151203Z/`、`revalidation/verify-20261221T151213Z/`、`revalidation/verify-20261221T151213Z-01/`；launcher 两轮 `launcher-check-correction/20261221T151506Z-355e6d809ba7/`、`config-validation-correction/20261221T151524Z-b2aaed6acf58/` 及 `revalidation-launchers/` 前后快照与两轮 verify；最终修正版独立审查复跑 `independent-review-correction/20261221T152246Z-efa2b674126a/`，审查快照/verify `independent-review-correction/snapshot-20261221T152235Z/`、`snapshot-20261221T152258Z/`、`verify-20261221T152325Z/`、`validation-verify/verify-20261221T152343Z/`。
- 例外：`launcher.py --validate-config` 输出五条既有模拟设备绑定 warning（`device_bindings.signal_generator.source`、`device_bindings.spectrum_analyzer.source`、`device_bindings.power_supplies.DP8B1519.source`、`DP8B0950.source`、`DP8B0885.source`），但 exit 0、配置校验通过；按证据记录为例外环境输出，不建新台账。
