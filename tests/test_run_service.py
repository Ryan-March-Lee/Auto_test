"""步骤 3 测试：把配置保存改为创建运行快照。"""

import json
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from application.dto.prepared_run import PreparedRun
from app.run_context import create_prepared_run, load_prepared_run
from application.dto.amplifier_inputs import DrainChannel, PowerPlan, SupplyChannel
from application.ports.config_repository import ConfigurationLoadResult
import application.run_service as run_service_module
from application.run_service import (
    RUN_CONFIG_SNAPSHOT_SCHEMA_VERSION,
    STAGE_CONFIG_DOCUMENT_SCHEMA_VERSION,
    RunNotDiscardable,
    RunNotResumable,
    RunSnapshot,
    build_stage_config_document_body,
    configuration_snapshot,
    create_run_snapshot,
    discard_unstarted_run,
    ensure_domain_snapshot_is_intact,
    find_run_hardware_config,
    load_hardware_config,
    load_run_configuration,
    inspect_run,
)
from infrastructure.persistence import resume_files as infra_resume_files
from domain.configuration.document import RunConfiguration
from domain.configuration.mapping import (
    InstrumentMapping,
    PowerSupplyMapping,
    RunResourceMapping,
)
from domain.configuration.plan import TestPlan
from domain.configuration.types import ConfigIssue, ConfigValidationResult
from domain.configuration.validation_document import validate_run_configuration
from domain.models import SCHEMA_VERSION
from domain.run.models import (
    HARDWARE_CONFIG_INPUT_PATH,
    MANIFEST_FILENAME,
    RunStatus,
    StageStatus,
    default_manifest,
    default_stage_result_path,
)
from infrastructure.config.json_config_repository import ConfigurationRepository
from infrastructure.filesystem.paths import PathService
from infrastructure.persistence.run_directory import file_reference, save_run_manifest
from infrastructure.persistence.run_repository import RunRepository
from application.configuration_authoring import author_official_configuration


CREATED_AT = datetime(2026, 10, 22, 15, 30, tzinfo=timezone.utc)
RUN_ID = "20261022T153000Z_a1b2c3d4"


def _valid_configuration(*, start_power: float = -10.0) -> RunConfiguration:
    plan = TestPlan(
        schema_version="1.2",
        frequencies=[2.2, 2.4],
        start_power=start_power,
        stop_power=0.0,
        power_step=1.0,
        power_reference="dut_input",
        compression_point="5dB",
        attenuator_value=30.0,
        max_input_power=30.0,
        drain_channel={"supply_id": "PS", "channel": "CH1"},
        channel_settings=[
            {
                "supply_id": "PS",
                "channel": "CH1",
                "voltage": 2.0,
                "current": 1.0,
                "voltage_protection": None,
                "current_protection": None,
                "unit_voltage": "V",
                "unit_current": "A",
            }
        ],
        driver_enabled=False,
    )
    mapping = RunResourceMapping(
        schema_version="1.2",
        instruments={
            "signal_generator": InstrumentMapping("SG", "sim::sg"),
            "spectrum_analyzer": InstrumentMapping("SA", "sim::sa"),
        },
        power_supplies={
            "PS": PowerSupplyMapping(
                label="PS",
                model="PS",
                full_code="PS",
                device_key="sim:ps",
                visa_address="sim::ps",
            )
        },
        dut_power_plan={
            "power_sequence": [{"supply_id": "PS", "channel": "CH1"}],
            "inter_channel_delay_s": 0.0,
        },
        driver_power_plan={"power_sequence": [], "inter_channel_delay_s": 0.0},
    )
    return RunConfiguration(test_plan=plan, run_mapping=mapping)


def _loaded(configuration: RunConfiguration) -> ConfigurationLoadResult:
    return ConfigurationLoadResult(configuration, validate_run_configuration(configuration))


def _gui_config(*, start_power: float = -10.0) -> dict:
    """GUI 保存的组合配置（含正式 test_plan / run_mapping 段）。"""
    return author_official_configuration({
        "schema_version": "1.1",
        "test_frequencies": [2.4],
        "signal_source": {"start_power": start_power, "stop_power": 0.0, "step": 1.0},
        "compression_point": {"type": "5dB"},
        "driver_mode": {"enabled": False},
        "attenuator": {"type": "30dB"},
        "dut_config": {
            "max_input_power": 30.0,
            "power_supply_count": 1,
            "drain_channel": {"supply_id": "DP8B1519", "channel": "CH2"},
        },
        "instruments": {
            "signal_generator": {"address": "sim::sg", "model": "SG", "enabled": True},
            "spectrum_analyzer": {"address": "sim::sa", "model": "SA", "enabled": True},
            "power_supplies": {
                "DP8B1519": {
                    "label": "DP8B1519",
                    "model": "DP832A",
                    "full_code": "DP8B214901519",
                    "device_key": "rigol technologies:dp8b214901519",
                    "address": "sim::ps1",
                    "enabled": True,
                    "channels": {
                        "CH1": {
                            "voltage": {"value": 2.8},
                            "current": {"value": 0.1},
                        },
                        "CH2": {
                            "voltage": {"value": 28.0},
                            "current": {"value": 2.0},
                        },
                    },
                }
            },
        },
        "power_supply_assignment": {
            "driver_amplifier": {
                "power_supply_count": 0,
                "supplies": {},
                "power_plan": {"power_sequence": [], "inter_channel_delay_s": 0.0},
            },
            "dut_amplifier": {
                "power_supply_count": 1,
                "supplies": {
                    "carrier": {
                        "supply_id": "DP8B1519",
                        "channel": ["CH1", "CH2"],
                    }
                },
                "power_plan": {
                    "power_sequence": [
                        {"supply_id": "DP8B1519", "channel": "CH1"},
                        {"supply_id": "DP8B1519", "channel": "CH2"},
                    ],
                    "inter_channel_delay_s": 2.0,
                },
            },
        },
    })


class CreateRunSnapshotTests(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name)
        self.repository = RunRepository(self.root / "runs")
        self.loaded = _loaded(_valid_configuration())
        self.assertTrue(self.loaded.valid, self.loaded.validation.errors)

    def test_create_run_snapshot_freezes_validated_configuration(self):
        snapshot = create_run_snapshot(
            self.loaded,
            run_repository=self.repository,
            run_id=RUN_ID,
            software_version="test-runner",
            notes="现场调试",
            product_name="PA-100",
            hardware_config=_gui_config(),
            now=CREATED_AT,
        )

        self.assertEqual(snapshot.run_id, RUN_ID)
        self.assertEqual(snapshot.run_directory, self.repository.root / RUN_ID)
        self.assertTrue(snapshot.config_path.is_file())
        # 运行契约快照必定携带冻结的硬件配置文件。
        self.assertEqual(
            snapshot.hardware_config_path,
            snapshot.run_directory / HARDWARE_CONFIG_INPUT_PATH,
        )
        self.assertTrue(snapshot.hardware_config_path.is_file())
        self.assertEqual(snapshot.manifest.status, RunStatus.CREATED)
        self.assertEqual(snapshot.manifest.product_name, "PA-100")
        self.assertEqual(snapshot.manifest.notes, "现场调试")
        self.assertTrue(
            all(item.status is StageStatus.PENDING for item in snapshot.manifest.stages.values())
        )

        payload = json.loads(snapshot.config_path.read_text(encoding="utf-8"))
        self.assertEqual(payload["run_id"], RUN_ID)
        self.assertEqual(payload["created_at"], "2026-10-22T15:30:00Z")
        self.assertEqual(payload["test_plan"]["frequencies"]["values"], [2.2, 2.4])
        # 现场接线不再是配置字段：快照里只冻结参数与仪器映射。
        self.assertNotIn("wiring", payload["run_mapping"])

    def test_create_run_snapshot_rejects_driver_mode_without_input_limit(self):
        configuration = _valid_configuration()
        configuration = RunConfiguration(
            test_plan=replace(configuration.test_plan, driver_enabled=True),
            run_mapping=replace(configuration.run_mapping, driver_enabled=True),
        )
        loaded = _loaded(configuration)

        with self.assertRaisesRegex(ValueError, "max_input_power"):
            create_run_snapshot(
                loaded,
                run_repository=self.repository,
                run_id=RUN_ID,
                software_version="test-runner",
                notes="现场调试",
                product_name="PA-100",
                hardware_config=_gui_config(),
                now=CREATED_AT,
            )

        self.assertFalse((self.repository.root / RUN_ID).exists())

    def test_snapshot_serializes_route_and_plan_value_objects(self):
        """正式模型直接持有路由/计划值对象时，快照仍必须是 JSON 原生形状。

        domain 不能反向依赖 application，因此 ``to_dict`` 只按 ``supply_id`` /
        ``channel`` 与 ``power_sequence`` / ``inter_channel_delay_s`` 投影；否则运行
        仓储写盘会在 json 序列化阶段失败，而不是在装配前给出可读的配置错误。
        """
        route = SupplyChannel("PS", "CH1")
        configuration = _valid_configuration()
        configuration = RunConfiguration(
            replace(
                configuration.test_plan,
                drain_channel=DrainChannel(routes=(route,)),
            ),
            replace(
                configuration.run_mapping,
                dut_power_plan=PowerPlan(power_sequence=(route,)),
                driver_power_plan=PowerPlan(),
            ),
        )

        payload = configuration_snapshot(configuration, run_id=RUN_ID)

        json.dumps(payload)
        self.assertEqual(
            payload["test_plan"]["dut"]["drain_channel"],
            {"supply_id": "PS", "channel": "CH1"},
        )
        self.assertEqual(
            payload["run_mapping"]["dut_power_plan"]["power_sequence"],
            [{"supply_id": "PS", "channel": "CH1"}],
        )
        self.assertEqual(
            payload["run_mapping"]["driver_mode"]["power_plan"],
            {"power_sequence": [], "inter_channel_delay_s": 0.0},
        )

    def test_invalid_configuration_cannot_create_a_runnable_snapshot(self):
        invalid = ConfigurationLoadResult(
            _valid_configuration(),
            ConfigValidationResult(
                errors=[ConfigIssue("error", "frequencies.values", "必须是非空列表")],
                warnings=[],
            ),
        )

        with self.assertRaisesRegex(ValueError, "frequencies.values"):
            create_run_snapshot(
                invalid,
                run_repository=self.repository,
                run_id=RUN_ID,
                hardware_config=_gui_config(),
                now=CREATED_AT,
            )

        self.assertFalse((self.repository.root / RUN_ID).exists())
        self.assertEqual(self.repository.list_run_ids(), ())

    def test_missing_power_range_semantics_cannot_create_a_run(self):
        """缺少功率语义标记的配置在校验阶段就失败，不能创建运行。"""
        configuration = _valid_configuration()
        configuration = RunConfiguration(
            test_plan=replace(configuration.test_plan, power_reference=None),
            run_mapping=configuration.run_mapping,
        )
        loaded = _loaded(configuration)
        self.assertFalse(loaded.valid)
        self.assertTrue(
            any(
                issue.path.endswith("signal_source.power_reference")
                for issue in loaded.validation.errors
            ),
            loaded.validation.messages(),
        )

        with self.assertRaisesRegex(ValueError, "运行配置校验失败"):
            create_run_snapshot(
                loaded,
                run_repository=self.repository,
                run_id=RUN_ID,
                hardware_config=_gui_config(),
                now=CREATED_AT,
            )

        self.assertFalse((self.repository.root / RUN_ID).exists())
        self.assertEqual(self.repository.list_run_ids(), ())

    def test_stage_valid_but_incomplete_run_is_rejected(self):
        # 阶段专用校验通过（loaded.valid 为真），但完整运行配置不合法：
        # 缺少频率、DUT 通道和仪器映射。
        stage_only = ConfigurationLoadResult(
            RunConfiguration(TestPlan(), RunResourceMapping()),
            ConfigValidationResult(errors=[], warnings=[]),
        )
        self.assertTrue(stage_only.valid)
        self.assertFalse(validate_run_configuration(stage_only.configuration).valid)

        with self.assertRaisesRegex(ValueError, "完整运行配置校验失败"):
            create_run_snapshot(
                stage_only,
                run_repository=self.repository,
                run_id=RUN_ID,
                hardware_config=_gui_config(),
                now=CREATED_AT,
            )
        self.assertFalse((self.repository.root / RUN_ID).exists())

    def test_invalid_power_scan_plan_is_rejected_before_the_run_directory_exists(self):
        """阶段专用校验通过不代表能创建运行：完整校验在冻结快照前再次执行。"""
        base = _valid_configuration()
        document = base.test_plan.to_dict()
        document["signal_source"] = {
            "power_scan_plans": [
                {"start_power": -38.0, "step": 1.0, "stop_power": -10.0},
                {"start_power": -9.0, "step": 0.5, "stop_power": -2.0},
            ],
            "unit": "dBm",
            "power_reference": "dut_input",
        }
        configuration = RunConfiguration(
            TestPlan.from_dict(document), base.run_mapping
        )
        self.assertIn(
            "signal_source.power_scan_plans[1]",
            {issue.path for issue in validate_run_configuration(configuration).errors},
        )
        # 即使调用方把“阶段专用校验通过”当成 loaded.valid，创建运行仍会完整校验，
        # 硬件动作前不会留下任何运行目录。
        stage_only = ConfigurationLoadResult(
            configuration, ConfigValidationResult(errors=[], warnings=[])
        )

        with self.assertRaisesRegex(ValueError, "完整运行配置校验失败"):
            create_run_snapshot(
                stage_only,
                run_repository=self.repository,
                run_id=RUN_ID,
                hardware_config=_gui_config(),
                now=CREATED_AT,
            )

        self.assertFalse((self.repository.root / RUN_ID).exists())
        self.assertEqual(self.repository.list_run_ids(), ())

    def test_snapshot_is_immutable_after_gui_config_is_modified_and_saved(self):
        config_path = self.root / "config.json"
        config_path.write_text(json.dumps(_gui_config(start_power=-10.0)), encoding="utf-8")
        first = ConfigurationRepository().load_for_run(config_path)
        self.assertTrue(first.valid, first.validation.errors)
        create_run_snapshot(
            first,
            run_repository=self.repository,
            run_id=RUN_ID,
            hardware_config=_gui_config(start_power=-10.0),
            now=CREATED_AT,
        )
        frozen = (self.repository.root / RUN_ID / "config.json").read_text(encoding="utf-8")

        # 模拟用户在 GUI 修改配置并“保存配置”。
        config_path.write_text(json.dumps(_gui_config(start_power=-20.0)), encoding="utf-8")
        second = ConfigurationRepository().load_for_run(config_path)
        self.assertTrue(second.valid, second.validation.errors)
        self.assertEqual(second.configuration.test_plan.start_power, -20.0)

        # 已创建的运行快照不受 GUI 配置修改影响。
        self.assertEqual(
            (self.repository.root / RUN_ID / "config.json").read_text(encoding="utf-8"),
            frozen,
        )
        restored = load_run_configuration(self.repository, RUN_ID)
        self.assertEqual(restored.configuration.test_plan.start_power, -10.0)

    def test_snapshot_can_be_loaded_and_revalidated_without_gui(self):
        create_run_snapshot(
            self.loaded,
            run_repository=self.repository,
            run_id=RUN_ID,
            hardware_config=_gui_config(),
            now=CREATED_AT,
        )

        restored = load_run_configuration(self.repository, RUN_ID)
        self.assertTrue(restored.valid, restored.validation.errors)
        self.assertEqual(restored.configuration.test_plan.frequencies, [2.2, 2.4])
        self.assertEqual(restored.configuration.test_plan.start_power, -10.0)
        self.assertEqual(
            restored.configuration.run_mapping.instruments["signal_generator"].visa_address,
            "sim::sg",
        )
        self.assertEqual(
            restored.configuration.run_mapping.dut_power_plan["power_sequence"],
            [{"supply_id": "PS", "channel": "CH1"}],
        )

    def test_load_rejects_unsupported_snapshot_schema(self):
        self.repository.create_run(
            {"schema_version": 99, "test_plan": {}, "run_mapping": {}},
            run_id=RUN_ID,
            now=CREATED_AT,
        )
        with self.assertRaisesRegex(ValueError, "schema_version"):
            load_run_configuration(self.repository, RUN_ID)

    def test_manifest_records_the_config_snapshot_checksum(self):
        snapshot = create_run_snapshot(
            self.loaded,
            run_repository=self.repository,
            run_id=RUN_ID,
            hardware_config=_gui_config(),
            now=CREATED_AT,
        )
        manifest = self.repository.load_manifest(RUN_ID)
        self.assertIsNotNone(manifest.config)
        self.assertEqual(manifest.config.path, "config.json")
        self.assertEqual(manifest.config.size_bytes, snapshot.config_path.stat().st_size)

    def test_hardware_config_is_frozen_and_registered(self):
        hardware = {
            "instruments": {"signal_generator": {"address": "sim::sg", "enabled": True}},
            "power_supply_assignment": {},
        }

        snapshot = create_run_snapshot(
            self.loaded,
            run_repository=self.repository,
            run_id=RUN_ID,
            hardware_config=hardware,
            now=CREATED_AT,
        )

        self.assertIsNotNone(snapshot.hardware_config_path)
        self.assertTrue(snapshot.hardware_config_path.is_file())
        self.assertEqual(
            json.loads(snapshot.hardware_config_path.read_text(encoding="utf-8")),
            hardware,
        )
        manifest = self.repository.load_manifest(RUN_ID)
        registered = {item.path: item for item in manifest.inputs}
        self.assertIn(HARDWARE_CONFIG_INPUT_PATH, registered)
        self.assertIsNotNone(registered[HARDWARE_CONFIG_INPUT_PATH].sha256)
        self.assertEqual(
            registered[HARDWARE_CONFIG_INPUT_PATH].size_bytes,
            snapshot.hardware_config_path.stat().st_size,
        )

    def test_hardware_config_write_failure_discards_run(self):
        class _FailingWriteRepository(RunRepository):
            def write_run_json(self, run_id, relative_path, payload, **kwargs):
                raise OSError("disk full")

        repository = _FailingWriteRepository(self.root / "runs")
        with self.assertRaisesRegex(OSError, "disk full"):
            create_run_snapshot(
                self.loaded,
                run_repository=repository,
                run_id=RUN_ID,
                hardware_config={"instruments": {}},
                now=CREATED_AT,
            )

        self.assertFalse((repository.root / RUN_ID).exists())
        self.assertEqual(repository.list_run_ids(), ())

    def test_hardware_config_write_failure_after_side_effects_discards_run(self):
        # 文件已真实落盘后才失败：补偿清理仍必须撤销整个运行目录，
        # 而不是只删掉硬件快照文件、留下“看似有效”的运行。
        class _WriteThenFailRepository(RunRepository):
            file_existed_at_failure = False

            def write_run_json(self, run_id, relative_path, payload, **kwargs):
                super().write_run_json(run_id, relative_path, payload, **kwargs)
                self.file_existed_at_failure = (
                    self.root / run_id / relative_path
                ).is_file()
                raise OSError("write failed after flushing")

        repository = _WriteThenFailRepository(self.root / "runs")
        with self.assertRaisesRegex(OSError, "write failed after flushing"):
            create_run_snapshot(
                self.loaded,
                run_repository=repository,
                run_id=RUN_ID,
                hardware_config={"instruments": {}},
                now=CREATED_AT,
            )

        self.assertTrue(repository.file_existed_at_failure)
        self.assertFalse((repository.root / RUN_ID).exists())
        self.assertEqual(repository.list_run_ids(), ())

    def test_hardware_config_register_failure_discards_run(self):
        class _FailingRegisterRepository(RunRepository):
            def register_file(self, run_id, path, **kwargs):
                raise OSError("register failed")

        repository = _FailingRegisterRepository(self.root / "runs")
        with self.assertRaisesRegex(OSError, "register failed"):
            create_run_snapshot(
                self.loaded,
                run_repository=repository,
                run_id=RUN_ID,
                hardware_config={"instruments": {}},
                now=CREATED_AT,
            )

        self.assertFalse((repository.root / RUN_ID).exists())
        self.assertEqual(repository.list_run_ids(), ())

    def test_hardware_config_manifest_failure_discards_run(self):
        class _FailingManifestRepository(RunRepository):
            def mutate_manifest(self, run_id, mutation, *, operation, **kwargs):
                raise OSError("manifest write failed")

        repository = _FailingManifestRepository(self.root / "runs")
        with self.assertRaisesRegex(OSError, "manifest write failed"):
            create_run_snapshot(
                self.loaded,
                run_repository=repository,
                run_id=RUN_ID,
                hardware_config={"instruments": {}},
                now=CREATED_AT,
            )

        self.assertFalse((repository.root / RUN_ID).exists())
        self.assertEqual(repository.list_run_ids(), ())

    def test_hardware_config_manifest_failure_after_side_effects_discards_run(self):
        # manifest 已真实更新后才失败（例如登记后的收尾步骤抛错）：
        # 运行目录同样必须被整体撤销，不遗留登记了一半的 manifest。
        class _RegisterThenFailRepository(RunRepository):
            registered_at_failure = False

            def register_file(self, run_id, path, **kwargs):
                reference = super().register_file(run_id, path, **kwargs)
                self.registered_at_failure = (
                    self.load_manifest(run_id).inputs[-1].path == reference.path
                )
                raise OSError("failed after manifest update")

        repository = _RegisterThenFailRepository(self.root / "runs")
        with self.assertRaisesRegex(OSError, "failed after manifest update"):
            create_run_snapshot(
                self.loaded,
                run_repository=repository,
                run_id=RUN_ID,
                hardware_config={"instruments": {}},
                now=CREATED_AT,
            )

        self.assertTrue(repository.registered_at_failure)
        self.assertFalse((repository.root / RUN_ID).exists())
        self.assertEqual(repository.list_run_ids(), ())

    def test_original_creation_error_is_preserved(self):
        # 写入和补偿清理都失败时，调用方看到的仍然是原始创建错误，
        # 清理异常不允许覆盖它；清理失败上下文必须进入项目 logger 树，
        # 以便运维从 setup_logging 的日志文件中发现残留的半成品运行。
        class _FailingWriteAndCleanupRepository(RunRepository):
            def write_run_json(self, run_id, relative_path, payload, **kwargs):
                raise OSError("original write error")

            def discard_run(self, run_id):
                raise RuntimeError("cleanup also failed")

        repository = _FailingWriteAndCleanupRepository(self.root / "runs")
        with self.assertLogs("pa_auto_test", level="ERROR") as captured:
            with self.assertRaisesRegex(OSError, "original write error"):
                create_run_snapshot(
                    self.loaded,
                    run_repository=repository,
                    run_id=RUN_ID,
                    hardware_config={"instruments": {}},
                    now=CREATED_AT,
                )

        self.assertEqual(len(captured.records), 1)
        record = captured.records[0]
        self.assertEqual(record.levelname, "ERROR")
        # 清理失败日志挂在项目专用 logger 树下，携带运行 ID 与清理异常。
        self.assertTrue(record.name.startswith("pa_auto_test."))
        self.assertIn(RUN_ID, record.getMessage())
        self.assertIsNotNone(record.exc_info)
        self.assertIn("cleanup also failed", str(record.exc_info[1]))

    def test_create_run_snapshot_requires_hardware_config(self):
        # 缺少 hardware_config 的调用必须立即失败：
        # - 显式传入 None 在入口被拒绝（签名缺省会直接 TypeError）；
        # - 两种失败都不允许创建任何运行目录。
        with self.assertRaisesRegex(ValueError, "hardware_config"):
            create_run_snapshot(
                self.loaded,
                run_repository=self.repository,
                run_id=RUN_ID,
                hardware_config=None,
                now=CREATED_AT,
            )
        with self.assertRaises(TypeError):
            create_run_snapshot(
                self.loaded,
                run_repository=self.repository,
                run_id=RUN_ID,
                now=CREATED_AT,
            )

        self.assertFalse((self.repository.root / RUN_ID).exists())
        self.assertEqual(self.repository.list_run_ids(), ())

    def test_successful_run_snapshot_is_resumable(self):
        # 成功创建的运行一定登记 inputs/hardware_config.json，
        # 并且可以被 load_prepared_run() 按当前恢复规则重新加载。
        snapshot = create_run_snapshot(
            self.loaded,
            run_repository=self.repository,
            run_id=RUN_ID,
            hardware_config=_gui_config(),
            now=CREATED_AT,
        )
        manifest = self.repository.load_manifest(RUN_ID)
        registered = {item.path for item in manifest.inputs}
        self.assertIn(HARDWARE_CONFIG_INPUT_PATH, registered)
        self.assertTrue(snapshot.hardware_config_path.is_file())

        reopened = load_prepared_run(RUN_ID, run_repository=self.repository)
        self.assertTrue(reopened.has_run_contract)
        self.assertEqual(reopened.run_id, RUN_ID)
        self.assertEqual(reopened.run_directory, snapshot.run_directory)
        self.assertEqual(reopened.hardware_config_path, snapshot.hardware_config_path)
        self.assertEqual(
            reopened.hardware_connection_path(), snapshot.hardware_config_path
        )
        # 重新加载得到的内容副本与冻结写入的硬件配置一致。
        self.assertEqual(reopened.hardware_config, _gui_config())

    def test_non_mapping_hardware_config_is_rejected_without_creating_a_run(self):
        # 非法参数（非映射）在创建运行目录之前就被拒绝，不依赖补偿清理。
        with self.assertRaisesRegex(ValueError, "配置映射"):
            create_run_snapshot(
                self.loaded,
                run_repository=self.repository,
                run_id=RUN_ID,
                hardware_config=["not", "a", "mapping"],
                now=CREATED_AT,
            )

        self.assertFalse((self.repository.root / RUN_ID).exists())
        self.assertEqual(self.repository.list_run_ids(), ())

    def test_run_snapshot_rejects_empty_hardware_config_path(self):
        # RunSnapshot 的运行时契约：即便显式传入 None 也不能构造出
        # 缺少硬件配置路径的运行契约快照。
        manifest = default_manifest(RUN_ID, created_at="2026-10-22T15:30:00Z")
        with self.assertRaisesRegex(ValueError, "hardware_config_path"):
            RunSnapshot(
                run_id=RUN_ID,
                run_directory=Path("runs") / RUN_ID,
                config_path=Path("runs") / RUN_ID / "config.json",
                manifest=manifest,
                hardware_config_path=None,
            )


SECOND_RUN_ID = "20261022T160000Z_b2c3d4e5"


class RunSnapshotIsolationTests(unittest.TestCase):
    """步骤 G：运行之间完全隔离，快照篡改与全局配置变化不相互串扰。"""

    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name)
        self.repository = RunRepository(self.root / "runs")

    def _hardware_config(self, *, start_power: float, address: str) -> dict:
        hardware = _gui_config(start_power=start_power)
        hardware["instruments"]["signal_generator"]["address"] = address
        # 修改编辑段后重新编写正式段：1.1 加载会比对两者，手改一份而留下旧派生段
        # 应按“文件被改过”报告，而不是被当成一份可用的配置。
        return author_official_configuration(hardware)

    def _create(self, run_id: str, *, start_power: float, address: str) -> RunSnapshot:
        return create_run_snapshot(
            _loaded(_valid_configuration(start_power=start_power)),
            run_repository=self.repository,
            run_id=run_id,
            hardware_config=self._hardware_config(start_power=start_power, address=address),
            now=CREATED_AT,
        )

    def _snapshot_payload(self, plan_version="1.2", mapping_version="1.2"):
        configuration = _valid_configuration()
        return configuration_snapshot(
            RunConfiguration(
                replace(configuration.test_plan, schema_version=plan_version),
                replace(configuration.run_mapping, schema_version=mapping_version),
            ),
            run_id=RUN_ID,
        )

    def _create_from_payload(self, payload):
        # 旧版快照在仓储层按原始文档入库：当前正式创建入口本身拒绝旧版。
        layout, _ = self.repository.create_run(payload, run_id=RUN_ID, now=CREATED_AT)
        hardware = self.repository.write_run_json(RUN_ID, HARDWARE_CONFIG_INPUT_PATH, _gui_config())
        self.repository.register_file(RUN_ID, hardware)
        return layout

    def test_offline_inspection_accepts_created_run(self):
        self._create(RUN_ID, start_power=-10.0, address="sim::sg-a")
        before = (self.repository.root / RUN_ID / "manifest.json").read_bytes()
        result = inspect_run(self.repository, RUN_ID)
        self.assertTrue(result.resumable, result.reason)
        self.assertEqual(result.manifest.status, RunStatus.CREATED)
        self.assertEqual((self.repository.root / RUN_ID / "manifest.json").read_bytes(), before)
        with patch.object(self.repository, "read_config", wraps=self.repository.read_config) as read:
            reopened = load_prepared_run(RUN_ID, run_repository=self.repository)
        read.assert_called_once_with(RUN_ID)
        self.assertEqual(reopened.configuration.test_plan.schema_version, "1.2")
        self.assertEqual(reopened.configuration.run_mapping.schema_version, "1.2")
        self.assertEqual(self.repository.read_config(RUN_ID)["schema_version"], 1)
        self.assertEqual(RUN_CONFIG_SNAPSHOT_SCHEMA_VERSION, 1)
        self.assertEqual(SCHEMA_VERSION, "1.0")

    def test_created_legacy_snapshots_are_rejected_before_model_and_hardware_reads(self):
        for versions, instructions in (
            (("1.0", "1.0"), ("重新创建", "重新创建")),
            (("1.1", "1.1"), ("重新保存", "重新保存")),
            (("1.0", "1.1"), ("重新创建", "重新保存")),
        ):
            with self.subTest(versions=versions), tempfile.TemporaryDirectory() as directory:
                self.repository = RunRepository(Path(directory) / "runs")
                layout = self._create_from_payload(self._snapshot_payload(*versions))
                before = layout.manifest_path.read_bytes()
                with patch.object(
                    self.repository, "read_run_json", side_effect=OSError("硬件装配读取故障")
                ), patch.object(
                    TestPlan, "from_dict", side_effect=ValueError("模型解析故障")
                ):
                    result = inspect_run(self.repository, RUN_ID)
                    self.assertEqual(result.manifest.status, RunStatus.CREATED)
                    self.assertFalse(result.resumable)
                    self.assertEqual(result.failure_kind, "integrity")
                    self.assertIn("运行使用旧版配置，不能继续测量", result.reason)
                    self.assertNotIn("配置快照校验失败", result.reason)
                    for path, instruction in zip(("test_plan", "run_mapping"), instructions):
                        self.assertRegex(result.reason, rf"{path}\.schema_version: [^;]*{instruction}")
                    with self.assertRaises(RunNotResumable) as reopened:
                        load_prepared_run(RUN_ID, run_repository=self.repository)
                    with self.assertRaises(RunNotResumable) as snapshot_guard:
                        ensure_domain_snapshot_is_intact(self.repository, RUN_ID)
                    self.assertEqual(str(reopened.exception), result.reason)
                    self.assertEqual(str(snapshot_guard.exception), result.reason)
                self.assertEqual(layout.manifest_path.read_bytes(), before)

    def test_incomplete_or_unrecognized_snapshots_fail_without_legacy_attribution(self):
        old = {"schema_version": "1.1"}
        for overrides, detail in (
            ({"test_plan": old}, "缺少必需的配置段"),
            ({"run_mapping": old}, "缺少必需的配置段"),
            ({"test_plan": [], "run_mapping": old}, "缺少必需的配置段"),
            ({"test_plan": old, "run_mapping": None}, "缺少必需的配置段"),
            ({"test_plan": {}, "run_mapping": old}, "配置快照校验失败.*schema_version"),
            ({"test_plan": old, "run_mapping": {"schema_version": "1.x"}},
             "配置快照校验失败.*schema_version"),
            ({"test_plan": {"schema_version": 1.0}, "run_mapping": old},
             "配置快照校验失败.*schema_version"),
            ({"test_plan": old, "run_mapping": {"schema_version": []}},
             "配置快照校验失败.*schema_version"),
            ({"test_plan": old, "run_mapping": old, "schema_version": 99},
             "config.json schema_version 不受支持"),
            ({"test_plan": old, "run_mapping": old, "schema_version": "1"},
             "config.json schema_version 不受支持"),
        ):
            with self.subTest(overrides=overrides), tempfile.TemporaryDirectory() as directory:
                self.repository = RunRepository(Path(directory) / "runs")
                self._create_from_payload({"schema_version": 1, **overrides})
                self._assert_snapshot_rejected_without_legacy_attribution(detail)

    def test_old_and_current_sections_do_not_reopen_even_if_domain_validation_passes(self):
        payload = self._snapshot_payload("1.1", "1.2")
        mixed = RunConfiguration(
            TestPlan.from_dict(payload["test_plan"]),
            RunResourceMapping.from_dict(payload["run_mapping"]),
        )
        self.assertTrue(validate_run_configuration(mixed).valid)
        self._create_from_payload(payload)
        self._assert_snapshot_rejected_without_legacy_attribution(
            r"配置快照校验失败.*test_plan\.schema_version"
        )

    def test_unreadable_snapshot_bytes_are_not_attributed_to_legacy_version(self):
        for content in (b"", b'{"schema_version": 1,', b"[]"):
            with self.subTest(content=content), tempfile.TemporaryDirectory() as directory:
                self.repository = RunRepository(Path(directory) / "runs")
                layout = self._create_from_payload(self._snapshot_payload("1.1", "1.1"))
                # 摘要匹配但配置无法读取：校验通过不能掩盖 JSON/根节点错误。
                layout.config_path.write_bytes(content)
                manifest = self.repository.load_manifest(RUN_ID)
                save_run_manifest(layout.manifest_path, replace(
                    manifest, config=file_reference(layout.config_path, layout=layout)
                ))
                self._assert_snapshot_rejected_without_legacy_attribution(
                    "根节点必须是对象" if content == b"[]" else "line 1 column"
                )

    def test_legacy_snapshot_with_wrong_digest_reports_integrity_first(self):
        payload = self._snapshot_payload("1.0", "1.0")
        layout = self._create_from_payload(payload)
        layout.config_path.write_text(json.dumps({**payload, "tampered": True}), encoding="utf-8")
        result = inspect_run(self.repository, RUN_ID)
        self.assertFalse(result.resumable)
        self.assertEqual(result.failure_kind, "integrity")
        self.assertIn("文件完整性错误", result.reason)
        self.assertNotIn("旧版配置", result.reason)
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            load_prepared_run(RUN_ID, run_repository=self.repository)

    def _assert_snapshot_rejected_without_legacy_attribution(self, detail):
        result = inspect_run(self.repository, RUN_ID)
        self.assertFalse(result.resumable)
        self.assertEqual(result.failure_kind, "integrity")
        self.assertRegex(result.reason, detail)
        self.assertNotIn("运行使用旧版配置，不能继续测量", result.reason)
        with self.assertRaisesRegex(ValueError, detail) as reopened:
            load_prepared_run(RUN_ID, run_repository=self.repository)
        self.assertNotIn("运行使用旧版配置，不能继续测量", str(reopened.exception))

    def test_completed_1_0_run_rejects_reopening_without_reading_config(self):
        self._create_from_payload(self._snapshot_payload("1.0", "1.0"))
        baseline = self.repository.load_manifest(RUN_ID)
        running = self.repository.update_manifest(
            RUN_ID, baseline.with_status(RunStatus.RUNNING), baseline=baseline
        )
        completed = running.with_status(RunStatus.COMPLETED)
        for name in running.stages:
            completed = completed.transition_stage(name, StageStatus.SKIPPED)
        self.repository.update_manifest(
            RUN_ID, completed, baseline=running
        )
        with patch.object(self.repository, "read_config", side_effect=OSError("配置读取故障")) as read:
            result = inspect_run(self.repository, RUN_ID, verify_files=True)
            self.assertFalse(result.resumable)
            self.assertEqual(result.failure_kind, "not_resumable")
            self.assertRegex(result.reason, "已处于终态 completed.*请创建新运行")
            self.assertNotIn("旧版配置", result.reason)
            with self.assertRaisesRegex(RunNotResumable, "已处于终态 completed.*请创建新运行"):
                load_prepared_run(RUN_ID, run_repository=self.repository)
            read.assert_not_called()

    def test_offline_inspection_rejects_running_run_without_mutation(self):
        self._create(RUN_ID, start_power=-10.0, address="sim::sg-a")
        baseline = self.repository.load_manifest(RUN_ID)
        manifest = baseline.with_status(RunStatus.RUNNING)
        self.repository.update_manifest(RUN_ID, manifest, baseline=baseline)
        before = (self.repository.root / RUN_ID / "manifest.json").read_bytes()
        result = inspect_run(self.repository, RUN_ID)
        self.assertFalse(result.resumable)
        self.assertIn("running", result.reason)
        self.assertEqual((self.repository.root / RUN_ID / "manifest.json").read_bytes(), before)

    def test_offline_inspection_reports_tampered_hardware_snapshot(self):
        snapshot = self._create(RUN_ID, start_power=-10.0, address="sim::sg-a")
        snapshot.hardware_config_path.write_text("{}", encoding="utf-8")
        result = inspect_run(self.repository, RUN_ID, verify_files=True)
        self.assertFalse(result.resumable)
        self.assertTrue(any(not item.valid for item in result.files))

    def test_offline_inspection_reports_tampered_domain_snapshot(self):
        snapshot = self._create(RUN_ID, start_power=-10.0, address="sim::sg-a")
        snapshot.config_path.write_text("{}", encoding="utf-8")
        result = inspect_run(self.repository, RUN_ID)
        self.assertFalse(result.resumable)
        self.assertTrue(any(item.path == "config.json" and not item.valid for item in result.files))

    def test_two_contract_runs_keep_independent_snapshots(self):
        first = self._create(RUN_ID, start_power=-10.0, address="sim::sg-a")
        second = self._create(SECOND_RUN_ID, start_power=-20.0, address="sim::sg-b")

        # 两个运行都被登记且目录互不覆盖。
        self.assertEqual(self.repository.list_run_ids(), (RUN_ID, SECOND_RUN_ID))
        self.assertNotEqual(first.run_directory, second.run_directory)

        # 领域配置快照各自独立。
        first_domain = load_run_configuration(self.repository, RUN_ID)
        second_domain = load_run_configuration(self.repository, SECOND_RUN_ID)
        self.assertEqual(first_domain.configuration.test_plan.start_power, -10.0)
        self.assertEqual(second_domain.configuration.test_plan.start_power, -20.0)
        self.assertEqual(first_domain.configuration.test_plan.frequencies, [2.2, 2.4])

        # 硬件装配快照各自独立，不会串用另一个运行的仪器地址。
        first_hardware = load_hardware_config(self.repository, RUN_ID)
        second_hardware = load_hardware_config(self.repository, SECOND_RUN_ID)
        self.assertEqual(
            first_hardware["instruments"]["signal_generator"]["address"],
            "sim::sg-a",
        )
        self.assertEqual(
            second_hardware["instruments"]["signal_generator"]["address"],
            "sim::sg-b",
        )

        second_config_before = second.config_path.read_bytes()
        second_hardware_before = second.hardware_config_path.read_bytes()
        second_manifest_before = (second.run_directory / "manifest.json").read_bytes()

        # 修改运行 A 的快照文件不会改变运行 B 自己的快照、manifest 或可恢复性。
        first_config_payload = json.loads(first.config_path.read_text(encoding="utf-8"))
        first_config_payload["test_plan"]["signal_source"]["start_power"] = -99.0
        first.config_path.write_text(json.dumps(first_config_payload), encoding="utf-8")
        first_hardware_payload = json.loads(
            first.hardware_config_path.read_text(encoding="utf-8")
        )
        first_hardware_payload["instruments"]["signal_generator"]["address"] = "sim::tampered"
        first.hardware_config_path.write_text(
            json.dumps(first_hardware_payload), encoding="utf-8"
        )

        self.assertEqual(second.config_path.read_bytes(), second_config_before)
        self.assertEqual(second.hardware_config_path.read_bytes(), second_hardware_before)
        self.assertEqual(
            (second.run_directory / "manifest.json").read_bytes(), second_manifest_before
        )
        reopened_second = load_prepared_run(
            SECOND_RUN_ID, run_repository=self.repository
        )
        self.assertEqual(reopened_second.configuration.test_plan.start_power, -20.0)
        self.assertEqual(
            reopened_second.hardware_config["instruments"]["signal_generator"]["address"],
            "sim::sg-b",
        )

        # 撤销运行 A 后，运行 B 仍独立存在并可恢复。
        self.repository.discard_run(RUN_ID)
        self.assertEqual(self.repository.list_run_ids(), (SECOND_RUN_ID,))
        self.assertFalse(first.run_directory.exists())
        self.assertTrue(second.run_directory.exists())
        self.assertEqual(
            load_run_configuration(self.repository, SECOND_RUN_ID)
            .configuration.test_plan.start_power,
            -20.0,
        )

    def test_global_config_change_does_not_affect_created_run(self):
        global_config_path = self.root / "config.json"
        source = self._hardware_config(start_power=-10.0, address="sim::sg-frozen")
        global_config_path.write_text(json.dumps(source), encoding="utf-8")
        loaded = ConfigurationRepository().load_for_run(global_config_path)
        self.assertTrue(loaded.valid, loaded.validation.errors)
        snapshot = create_run_snapshot(
            loaded,
            run_repository=self.repository,
            run_id=RUN_ID,
            hardware_config=source,
            now=CREATED_AT,
        )
        frozen_domain = snapshot.config_path.read_text(encoding="utf-8")
        frozen_hardware = snapshot.hardware_config_path.read_text(encoding="utf-8")

        # 修改磁盘上的全局兼容配置，再按 run_id 恢复时必须只使用运行目录快照。
        changed_global_config = self._hardware_config(
            start_power=-20.0, address="sim::sg-changed"
        )
        changed_global_config["test_frequencies"] = [9.9]
        global_config_path.write_text(json.dumps(changed_global_config), encoding="utf-8")
        reopened = load_prepared_run(
            RUN_ID,
            config_path=global_config_path,
            run_repository=self.repository,
        )

        self.assertEqual(reopened.configuration.test_plan.start_power, -10.0)
        self.assertEqual(reopened.hardware_config["test_frequencies"], [2.4])
        self.assertEqual(
            reopened.hardware_config["instruments"]["signal_generator"]["address"],
            "sim::sg-frozen",
        )
        self.assertEqual(reopened.hardware_connection_path(), snapshot.hardware_config_path)
        self.assertEqual(
            load_hardware_config(self.repository, RUN_ID)["instruments"]["signal_generator"]["address"],
            "sim::sg-frozen",
        )
        self.assertEqual(snapshot.config_path.read_text(encoding="utf-8"), frozen_domain)
        self.assertEqual(
            snapshot.hardware_config_path.read_text(encoding="utf-8"), frozen_hardware
        )

    def test_tampered_hardware_snapshot_is_rejected(self):
        snapshot = self._create(RUN_ID, start_power=-10.0, address="sim::sg-a")
        frozen = snapshot.hardware_config_path
        payload = json.loads(frozen.read_text(encoding="utf-8"))
        payload["test_frequencies"] = [9.9]
        # 只改文件、不更新 manifest：SHA-256 不再匹配。
        frozen.write_text(json.dumps(payload), encoding="utf-8")

        with self.assertRaises(RunNotResumable):
            load_hardware_config(self.repository, RUN_ID)
        with self.assertRaises(RunNotResumable):
            find_run_hardware_config(self.repository, RUN_ID)
        with self.assertRaisesRegex(RunNotResumable, "硬件配置快照"):
            load_prepared_run(RUN_ID, run_repository=self.repository)

    def test_tampered_domain_snapshot_is_rejected(self):
        snapshot = self._create(RUN_ID, start_power=-10.0, address="sim::sg-a")
        domain_snapshot = snapshot.run_directory / "config.json"
        payload = json.loads(domain_snapshot.read_text(encoding="utf-8"))
        payload["test_plan"]["signal_source"]["start_power"] = -99.0
        domain_snapshot.write_text(json.dumps(payload), encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "SHA-256"):
            load_run_configuration(self.repository, RUN_ID)
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            load_prepared_run(RUN_ID, run_repository=self.repository)


class _RecordingRunRepository:
    """只记录底层删除/读取调用的运行仓储替身，运行目录事先不存在。"""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.discarded: list[str] = []
        self.manifest_reads: list[str] = []

    def layout(self, run_id: str):
        return SimpleNamespace(run_id=run_id, run_directory=self.root / run_id)

    def load_manifest(self, run_id: str):
        self.manifest_reads.append(run_id)
        raise AssertionError(f"运行目录不存在时不应读取 manifest: {run_id}")

    def discard_run(self, run_id: str) -> str:
        self.discarded.append(run_id)
        return run_id


class DiscardUnstartedRunTests(unittest.TestCase):
    """阶段三：只有“已创建且从未开始”的运行允许被补偿/放弃撤销。"""

    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name)
        self.repository = RunRepository(self.root / "runs")

    def _create(self, run_id: str = RUN_ID) -> RunSnapshot:
        return create_run_snapshot(
            _loaded(_valid_configuration()),
            run_repository=self.repository,
            run_id=run_id,
            hardware_config=_gui_config(),
            now=CREATED_AT,
        )

    def _mark_run_status(self, run_id: str, status: RunStatus) -> None:
        baseline = self.repository.load_manifest(run_id)
        manifest = baseline.with_status(status)
        self.repository.update_manifest(run_id, manifest, baseline=baseline)

    def _mark_stage(self, run_id: str, status: StageStatus) -> None:
        manifest = self.repository.load_manifest(run_id)
        baseline = manifest
        name = next(iter(manifest.stages))
        record = manifest.stage(name).transition_to(StageStatus.RUNNING)
        if status is StageStatus.COMPLETED:
            record = record.transition_to(
                StageStatus.COMPLETED, result=default_stage_result_path(name)
            )
        if status is StageStatus.RUNNING:
            self.repository.mutate_manifest(
                run_id,
                lambda current: current.with_stage(record),
                operation="fixture-stage",
            )
        else:
            self.repository.mutate_manifest(
                run_id,
                lambda current: current.with_stage(
                    current.stage(name).transition_to(StageStatus.RUNNING)
                ),
                operation="fixture-start",
            )
            self.repository.mutate_manifest(
                run_id,
                lambda current: current.with_stage(
                    current.stage(name).transition_to(
                        StageStatus.COMPLETED, result=default_stage_result_path(name)
                    )
                ),
                operation="fixture-complete",
            )

    def test_created_and_unstarted_run_is_discarded(self):
        snapshot = self._create()
        self.assertTrue(snapshot.run_directory.is_dir())

        discarded = discard_unstarted_run(self.repository, RUN_ID)

        self.assertEqual(discarded, RUN_ID)
        self.assertFalse(snapshot.run_directory.exists())
        self.assertEqual(self.repository.list_run_ids(), ())

    def test_missing_run_directory_is_idempotent(self):
        # 重复补偿或目录已被人工删除时不应失败。
        self.assertEqual(discard_unstarted_run(self.repository, RUN_ID), RUN_ID)
        self.assertEqual(discard_unstarted_run(self.repository, RUN_ID), RUN_ID)

    def test_missing_directory_is_not_a_delete_command(self):
        """目录已不存在时只返回运行标识，不调用底层删除。

        检查与删除之间可能有另一个进程用同一 ``run_id`` 写出新的运行目录；
        幂等分支再调用 ``discard_run()`` 会把那份新运行一起删掉。
        """
        repository = _RecordingRunRepository(self.root / "runs")

        self.assertEqual(discard_unstarted_run(repository, RUN_ID), RUN_ID)
        self.assertEqual(repository.discarded, [])
        self.assertEqual(repository.manifest_reads, [])

    def test_incomplete_run_directory_is_left_for_manual_diagnosis(self):
        snapshot = self._create()
        (snapshot.run_directory / MANIFEST_FILENAME).unlink()

        with self.assertRaises(FileNotFoundError):
            discard_unstarted_run(self.repository, RUN_ID)

        # 结构不完整时不能猜测性删除：补偿失败交给人工诊断。
        self.assertTrue(snapshot.run_directory.is_dir())

    def test_path_that_is_not_a_run_directory_is_refused(self):
        target = self.root / "runs" / RUN_ID
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("{}", encoding="utf-8")

        with self.assertRaises(NotADirectoryError):
            discard_unstarted_run(self.repository, RUN_ID)

        self.assertTrue(target.is_file(), "同名普通文件不能被当成运行目录删除")

    def test_started_run_is_never_discarded(self):
        snapshot = self._create()
        self._mark_run_status(RUN_ID, RunStatus.RUNNING)

        with self.assertRaisesRegex(RunNotDiscardable, "running"):
            discard_unstarted_run(self.repository, RUN_ID)

        self.assertTrue(snapshot.run_directory.is_dir())

    def test_run_with_any_started_stage_is_never_discarded(self):
        snapshot = self._create()
        self._mark_stage(RUN_ID, StageStatus.RUNNING)

        with self.assertRaisesRegex(RunNotDiscardable, "阶段"):
            discard_unstarted_run(self.repository, RUN_ID)

        self.assertTrue(snapshot.run_directory.is_dir())

    def test_run_with_a_completed_stage_is_never_discarded(self):
        snapshot = self._create()
        self._mark_stage(RUN_ID, StageStatus.COMPLETED)

        with self.assertRaises(RunNotDiscardable):
            discard_unstarted_run(self.repository, RUN_ID)

        self.assertTrue(snapshot.run_directory.is_dir())

    def test_terminal_run_is_never_discarded(self):
        snapshot = self._create()
        self._mark_run_status(RUN_ID, RunStatus.CANCELLED)

        with self.assertRaises(RunNotDiscardable):
            discard_unstarted_run(self.repository, RUN_ID)

        self.assertTrue(snapshot.run_directory.is_dir())

    def test_discarding_one_run_leaves_other_runs_intact(self):
        other_id = "20261022T153000Z_deadbeef"
        first = self._create()
        second = self._create(other_id)

        discard_unstarted_run(self.repository, RUN_ID)

        self.assertFalse(first.run_directory.exists())
        self.assertTrue(second.run_directory.exists())
        self.assertEqual(self.repository.list_run_ids(), (other_id,))


class CreatePreparedRunTests(unittest.TestCase):
    def test_run_context_is_assembly_only_and_does_not_reexport_the_dto(self):
        """G1：``PreparedRun`` 只由 application DTO 定义；app 只保留装配函数。"""
        import app.run_context as run_context

        self.assertNotIn("PreparedRun", run_context.__all__)
        self.assertFalse(hasattr(run_context, "PreparedRun"))
        for name in ("create_prepared_run", "load_prepared_run"):
            self.assertIn(name, run_context.__all__)

    def test_prepared_run_has_one_definition(self):
        from dataclasses import FrozenInstanceError

        with tempfile.TemporaryDirectory() as directory:
            repository = RunRepository(Path(directory) / "runs")
            prepared = create_prepared_run(
                _loaded(_valid_configuration()),
                run_id=RUN_ID,
                run_repository=repository,
                hardware_config=_gui_config(),
            )
            self.assertIs(type(prepared), PreparedRun)
            self.assertEqual(prepared.frozen_config_path, prepared.run_directory / "config.json")
            self.assertEqual(
                prepared.hardware_connection_path(),
                prepared.run_directory / HARDWARE_CONFIG_INPUT_PATH,
            )
            with self.assertRaises(FrozenInstanceError):
                prepared.run_id = "changed"  # type: ignore[misc]

    def test_create_prepared_run_carries_the_new_run_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = RunRepository(Path(directory) / "runs")
            prepared = create_prepared_run(
                _loaded(_valid_configuration()),
                run_id=RUN_ID,
                software_version="test-runner",
                run_repository=repository,
                hardware_config=_gui_config(),
            )
            self.assertEqual(prepared.run_id, RUN_ID)
            self.assertEqual(prepared.run_directory, repository.root / RUN_ID)
            self.assertTrue((prepared.run_directory / "config.json").is_file())
            self.assertEqual(repository.read_config(RUN_ID)["run_id"], RUN_ID)
            # 运行契约 PreparedRun 携带创建它的仓储，供步骤 4 之后的阶段记录使用。
            self.assertTrue(prepared.has_run_contract)
            self.assertIs(prepared.run_repository, repository)

    def test_create_prepared_run_does_not_use_the_legacy_snapshot_names(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = RunRepository(Path(directory) / "runs")
            prepared = create_prepared_run(
                _loaded(_valid_configuration()),
                run_id=RUN_ID,
                run_repository=repository,
                hardware_config=_gui_config(),
            )
            self.assertFalse((prepared.run_directory / "test_plan_snapshot.json").exists())
            self.assertFalse((prepared.run_directory / "run_mapping_snapshot.json").exists())

    def test_create_prepared_run_rejects_power_connection_conflicts(self):
        """供电连接冲突（步骤 11）必须发生在写任何运行目录之前。"""
        conflicting = _gui_config()
        # 两台会被连接的电源抢同一个 VISA 地址：正式 run_mapping 只看冻结快照里的条目，
        # 但硬件装配读的是这一段，因此必须在创建运行前失败。
        conflicting["instruments"]["power_supplies"]["DP8B0885"] = {
            "label": "DP8B0885",
            "model": "DP832A",
            "full_code": "DP8B174400885",
            "device_key": "rigol technologies:dp8b174400885",
            "address": "sim::ps1",
            "enabled": True,
            "channels": {"CH1": {"voltage": {"value": 5.0}, "current": {"value": 0.5}}},
        }
        with tempfile.TemporaryDirectory() as directory:
            repository = RunRepository(Path(directory) / "runs")
            with self.assertRaisesRegex(ValueError, "共用同一 VISA 地址"):
                create_prepared_run(
                    _loaded(_valid_configuration()),
                    run_id=RUN_ID,
                    run_repository=repository,
                    hardware_config=conflicting,
                )
            self.assertEqual(repository.list_run_ids(), ())

    def test_create_prepared_run_does_not_treat_missing_field_roles_as_a_conflict(self):
        """门禁只拦连接冲突：通道没声明供电角色时不得被拒成“连接冲突”。"""
        incomplete = _gui_config()
        for supply in incomplete["instruments"]["power_supplies"].values():
            for channel in supply.get("channels", {}).values():
                channel.pop("role", None)
        with tempfile.TemporaryDirectory() as directory:
            repository = RunRepository(Path(directory) / "runs")
            prepared = create_prepared_run(
                _loaded(_valid_configuration()),
                run_id=RUN_ID,
                run_repository=repository,
                hardware_config=incomplete,
            )
            self.assertTrue((prepared.run_directory / "config.json").is_file())

    def test_create_prepared_run_requires_hardware_config(self):
        # 运行契约入口同样拒绝缺少硬件配置的创建请求，且不产生运行目录。
        with tempfile.TemporaryDirectory() as directory:
            repository = RunRepository(Path(directory) / "runs")
            with self.assertRaisesRegex(ValueError, "hardware_config"):
                create_prepared_run(
                    _loaded(_valid_configuration()),
                    run_id=RUN_ID,
                    run_repository=repository,
                    hardware_config=None,
                )
            with self.assertRaises(TypeError):
                create_prepared_run(
                    _loaded(_valid_configuration()),
                    run_id=RUN_ID,
                    run_repository=repository,
                )
            self.assertEqual(repository.list_run_ids(), ())


class StageConfigDocumentBodyTests(unittest.TestCase):
    """S1.4e：应用层纯函数 ``build_stage_config_document_body`` 与基础设施逐字节一致。"""

    def test_schema_version_constant_and_module_boundaries(self):
        import ast

        self.assertEqual(STAGE_CONFIG_DOCUMENT_SCHEMA_VERSION, "stage-config/1.0")
        self.assertEqual(
            STAGE_CONFIG_DOCUMENT_SCHEMA_VERSION,
            infra_resume_files.STAGE_CONFIG_DOCUMENT_SCHEMA_VERSION,
        )
        self.assertIn(
            "STAGE_CONFIG_DOCUMENT_SCHEMA_VERSION", run_service_module.__all__
        )
        self.assertIn("build_stage_config_document_body", run_service_module.__all__)

        source = Path(run_service_module.__file__).read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            else:
                continue
            for name in names:
                self.assertNotEqual(name.split(".", 1)[0], "infrastructure")
                self.assertNotEqual(name.split(".", 1)[0], "sqlite3")

    def test_body_is_byte_for_byte_identical_to_infrastructure_helper(self):
        run_cfg = _gui_config(start_power=-12.5)
        cases = (
            ({"b": 2, "a": 1}, {"z": 1, "a": [1, 2, 3]}),
            (run_cfg, {"硬件": {"供电": {"电压": 2.8, "说明": "中文/é/😀"}, "开关": True}}),
            ({}, {}),
            ({"嵌套": {"频率": [1.0, 2.4, 1e-3], "整数": 7}}, {"nested": {"k": "v"}}),
            ({"order": {"x": 1, "y": 2, "z": 3}}, {"order": {"3": 3, "1": 1}}),
        )
        for run_config, hardware_config in cases:
            with self.subTest(run_keys=tuple(sorted(run_config)[:3])):
                app_body = build_stage_config_document_body(run_config, hardware_config)
                infra_body = infra_resume_files.build_stage_config_document_body(
                    run_config, hardware_config
                )
                self.assertIsInstance(app_body, bytes)
                self.assertEqual(app_body, infra_body)
                self.assertEqual(
                    json.loads(app_body.decode("utf-8")),
                    {
                        "schema_version": "stage-config/1.0",
                        "run_config": run_config,
                        "hardware_config": hardware_config,
                    },
                )
        # 键插入顺序不影响规范输出
        self.assertEqual(
            build_stage_config_document_body({"a": 1, "b": 2}, {"c": 3}),
            build_stage_config_document_body({"b": 2, "a": 1}, {"c": 3}),
        )
        self.assertNotIn(b'": ', build_stage_config_document_body({"a": 1}, {"b": 2}))

    def test_non_mapping_and_non_finite_inputs_rejected_identically(self):
        for bad_run, bad_hw in (
            (None, {}),
            ([], {}),
            ("not-mapping", {}),
            ({}, None),
            ({}, ["list"]),
            (42, {}),
        ):
            with self.subTest(bad_run=bad_run, bad_hw=bad_hw):
                with self.assertRaises(TypeError) as app_err:
                    build_stage_config_document_body(bad_run, bad_hw)
                with self.assertRaises(TypeError) as infra_err:
                    infra_resume_files.build_stage_config_document_body(bad_run, bad_hw)
                self.assertEqual(str(app_err.exception), str(infra_err.exception))
        for bad_float in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(bad_float=bad_float):
                with self.assertRaises(ValueError):
                    build_stage_config_document_body({"x": bad_float}, {})
                with self.assertRaises(ValueError):
                    infra_resume_files.build_stage_config_document_body(
                        {"x": bad_float}, {}
                    )


if __name__ == "__main__":
    unittest.main()
