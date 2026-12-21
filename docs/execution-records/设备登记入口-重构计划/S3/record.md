# S3 · 接入应用登记用例、端口与组合根

## 判定
- 判定：通过
- 交付：首次创建 `application/dto/device_registration.py`、`application/ports/device_registration.py`、`application/device_registration.py`、`infrastructure/persistence/device_registration.py`、`tests/test_device_registration.py`；修改 `app/qt_composition.py`、`presentation/qt/quick/configuration_window.py`、`tests/integration/test_qt_composition.py`。与本记录及计划勾选同次提交交付，以文件版本历史定位，不预写提交 SHA。
- 独立审查：通过（S3 通过、S3-exit 通过；无代码缺陷、无缺口、无未授权决定、无新增台账事项）。独立审查回执/会话 `ses_d667e2a30ffeoeRgjz5tUMWaNn`；审查针对同一八文件快照，目标复跑 7 个 `tests.test_device_registration` 用例及 12 个 `tests.integration.test_qt_composition` 用例，exit 0。
- 缺口：无；无待核事项。首次正式全量尝试因测试夹具顺序问题退出 1，后续修正并在同一八文件哈希版本上正式全量通过；该历史失败不属于生产缺陷，原证据保留。
- 责任编号：无（无新增台账事项；D-01、D-02 为既有已关闭记录，本步未改台账）。
- 出口：S3 → 通过；S3-exit → 通过。独立审查核对应用/端口边界、S1 型号投影、S2 登记事务消费、指定路径组合根接线、扫描只读及正式全量证据；S1/S1-exit 与 S2/S2-exit 既有通过记录作为前置跨步依据复用。S6-exit 未触发。

## 证据
- 基线：业务 `main@ce8caf531410e274eabdf06db9d2a100e85ed5fd`；提示词仓 `main@719ad59066dd0e018f82c401b3922025d15c7b8f`（干净基线）。
- 受审版本：恰为八个 S3 源码/测试文件，哈希以 `artifacts/device-registration/S3/independent-review/snapshot-after-20261221T171533Z/snapshot.json` 为准：`application/dto/device_registration.py`、`application/ports/device_registration.py`、`application/device_registration.py`、`infrastructure/persistence/device_registration.py`、`tests/test_device_registration.py`、`app/qt_composition.py`、`presentation/qt/quick/configuration_window.py`、`tests/integration/test_qt_composition.py`。审查后复核八文件哈希与该快照一致；正式前后快照与审查前后快照均对照同一内容。
- 提示词版本：`main@719ad59066dd0e018f82c401b3922025d15c7b8f`（计划/台账所用提示词仓基线）。
- 判据与反证：测试覆盖用例及适配器双层拒绝模拟且不改设备表字节、非法请求不达端口、完整结构化身份与独立原始 IDN 传递；预览、登记及提交确认结果逐项保留 S1 的四组状态/原因投影，预览不写入且可解析的 unsupported 仍可登记；替换后释放异常只读核盘匹配/缺失/冲突/读取失败分支且写入口仅调用一次；schema 4 不持久化投影字段，配置与命名/运行快照字节不变。组合根使用指定设备表路径并注入登记服务，发现扫描维持只读。正式全量 `tools/run_tests.py` exit 0：5,101 tests、277 modules、26 steps、20 个 integration 模块、无 hardware，371.078s；证据 `artifacts/device-registration/S3/formal/20261221T163720Z-d966c4dfb2f5/`。交付 launcher `launcher.py --check` 与 `launcher.py --validate-config` 均 exit 0，分别见 `artifacts/device-registration/S3/delivery-launcher-check/20261221T172106Z-e3c1e4025cff/`、`artifacts/device-registration/S3/delivery-config-validation/20261221T172122Z-75991e94bf5a/`。
- 出口证据：S3-exit 复用 S3 同一受审快照、正式全量与独立审查复跑；交叉核对已通过的 `docs/execution-records/设备登记入口-重构计划/S1/record.md`、`S2/record.md` 及各自出口记录，不重写前步记录。提示词仓计划基线保持为 `main@719ad59066dd0e018f82c401b3922025d15c7b8f`。
- 证据位置：正式全量 `artifacts/device-registration/S3/formal/20261221T163720Z-d966c4dfb2f5/`；首次全量失败（exit 1，测试夹具顺序问题）`artifacts/device-registration/S3/formal/20261221T161602Z-3a4d6a7e0f06/`；修正后开发反馈（7 tests，exit 0）`artifacts/device-registration/S3/development-feedback/20261221T163239Z-ee13eeb72a8c/`；独立审查目标复跑 `artifacts/device-registration/S3/independent-review/20261221T170029Z-e6e127b9a335/`；审查前/后快照 `artifacts/device-registration/S3/independent-review/snapshot-before-20261221T164806Z/`、`snapshot-after-20261221T171533Z/`；正式验证前/后快照 `artifacts/device-registration/S3/verification/formal-after-correction-before-20261221T163614Z/`、`formal-after-correction-post-20261221T164332Z/`；delivery launcher 检查 `artifacts/device-registration/S3/delivery-launcher-check/20261221T172106Z-e3c1e4025cff/`；delivery 配置校验 `artifacts/device-registration/S3/delivery-config-validation/20261221T172122Z-75991e94bf5a/`。均保留，未清理。
