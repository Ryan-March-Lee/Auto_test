import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.gui_runtime import (
    GuiRunPreparation,
    _preflight_amplifier_inputs,
    _preflight_driver_mapping_inputs,
    connect_instruments,
    create_amplifier_measurement,
    create_cable_loss_measurement,
    create_driver_mapping_measurement,
    prepare_configuration,
)
from application.dto import (
    AmplifierCalibrationInputs,
    AmplifierInputError,
    AmplifierMeasurementRequest,
)
from application.dto.measurement_requests import StageResultDigest
from application.errors import ConfigurationError, FailureRecord
from application.inputs import ResultInputReader
from application.measurements import (
    AmplifierMeasurementUseCase,
    CableLossUseCase,
)
from application.dto.prepared_run import PreparedRun
from application.ports.run_preparation import RunPreparationPort
from application.ports.stage_result_repository import MeasurementStage
from application.ports.measurement_session import (
    CleanupRecord,
    CleanupStepStatus,
    SafetyCleanupError,
)
from application.run_service import RunNotResumable
from application.run_stages import StageInputUnavailable
from domain.configuration.document import RunConfiguration
from domain.configuration.mapping import RunResourceMapping
from domain.configuration.plan import TestPlan
from domain.run.models import HARDWARE_CONFIG_INPUT_PATH
from infrastructure.discovery.recovery_scanner import create_recovery_scanner
from infrastructure.filesystem.paths import DEFAULT_PATHS
from infrastructure.persistence.run_repository import RunRepository
from application.configuration_authoring import author_official_configuration
from tests.contract_doubles import RecordingStageRecorder, loaded_stage_result





class GuiRunPreparationTests(unittest.TestCase):
    def test_adapter_satisfies_the_narrow_port_and_forwards_only_run_inputs(self):
        paths = Mock()
        adapter = GuiRunPreparation(paths=paths)
        self.assertIsInstance(adapter, RunPreparationPort)
        hardware = {"instruments": {}}
        with patch("app.gui_runtime.prepare_configuration", return_value=Mock(spec=PreparedRun)) as prepare:
            prepared = adapter.prepare("config.json", hardware_config=hardware, run_id="run-1")
            self.assertIs(prepared, prepare.return_value)
            prepare.assert_called_once_with(
                "config.json", run_id="run-1", paths=paths, hardware_config=hardware
            )
        config_path = Path("source.json")
        with patch("app.gui_runtime.load_prepared_run", return_value=Mock(spec=PreparedRun)) as load:
            reopened = adapter.load("run-1", config_path=config_path)
            self.assertIs(reopened, load.return_value)
            load.assert_called_once_with("run-1", config_path=config_path, paths=paths)

    def test_adapter_defaults_to_composition_owned_path_service(self):
        adapter = GuiRunPreparation()
        hardware = {"instruments": {}}
        with patch("app.gui_runtime.prepare_configuration", return_value=Mock(spec=PreparedRun)) as prepare:
            adapter.prepare("config.json", hardware_config=hardware)
            self.assertIsNone(prepare.call_args.kwargs["paths"])


FULLY_VALID_CONFIG = author_official_configuration({
    "schema_version": "1.1",
    "test_frequencies": [2.4],
    "signal_source": {"start_power": -10.0, "stop_power": 0.0, "step": 1.0},
    "compression_point": {"type": "5dB"},
    "driver_mode": {"enabled": False},
    "attenuator": {"type": "30dB"},
    "dut_config": {
        "max_input_power": 30.0,
        "power_supply_count": 1,
        "drain_channel": {"supply_id": "PS1", "channel": "CH2"},
    },
    "instruments": {
        "signal_generator": {"address": "sim::sg", "model": "SG", "enabled": True},
        "spectrum_analyzer": {"address": "sim::sa", "model": "SA", "enabled": True},
        "power_supplies": {
            "PS1": {
                "address": "sim::ps1",
                "label": "PS1",
                "model": "DP832A",
                "full_code": "SIM1519",
                "device_key": "rigol technologies:ps1",
                "enabled": True,
                "channels": {
                    "CH1": {"voltage": {"value": 2.8}, "current": {"value": 0.1}},
                    "CH2": {"voltage": {"value": 28.0}, "current": {"value": 2.0}},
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
            "supplies": {"carrier": {"supply_id": "PS1", "channel": ["CH1", "CH2"]}},
            "power_plan": {
                "power_sequence": [
                    {"supply_id": "PS1", "channel": "CH1"},
                    {"supply_id": "PS1", "channel": "CH2"},
                ],
                "inter_channel_delay_s": 2.0,
            },
        },
    },
})


class _Port:
    def __init__(self):
        self.close_calls = []

    def close_all(self, *, close_rf=False):
        self.close_calls.append(close_rf)


class _RecordingInputReader:
    """输入读取器替身：记录显式路径或已加载结果，返回预置的输入文档。"""

    def __init__(self, *, cable_loss=None, driver_mapping=None):
        self.cable_loss = cable_loss
        self.driver_mapping = driver_mapping
        self.paths = []
        self.results = []

    def read_cable_loss(self, path):
        self.paths.append(Path(path))
        return self.cable_loss

    def read_driver_mapping(self, path):
        self.paths.append(Path(path))
        return self.driver_mapping

    def read_cable_loss_result(self, result):
        self.results.append(("cable_loss", result))
        return self.cable_loss

    def read_driver_mapping_result(self, result):
        self.results.append(("driver_mapping", result))
        return self.driver_mapping


SNAPSHOT = Path("runs") / "run-assembly-test" / "inputs" / "hardware_config.json"


def _run_configuration() -> RunConfiguration:
    """由完整 GUI 文档构造运行配置，供主功放正式输入转换使用。"""
    return RunConfiguration(
        test_plan=TestPlan.from_dict(FULLY_VALID_CONFIG["test_plan"]),
        run_mapping=RunResourceMapping.from_dict(FULLY_VALID_CONFIG["run_mapping"]),
    )


def _prepared_run():
    """运行契约替身：冻结快照解析为固定路径，用于断言装配行为。

    判据与生产一致（运行标识、运行目录、运行仓储、解析入口四项齐备），只有
    ``hardware_connection_path()`` 换成固定值，避免装配测试依赖真实运行目录的
    manifest 校验（那部分由 tests/test_run_service.py 与门禁覆盖）。
    """
    return type(
        "ContractRunStub",
        (),
        {
            "run_id": "run-assembly-test",
            "context": SimpleNamespace(run_id="run-assembly-test"),
            "configuration": _run_configuration(),
            "run_directory": Path("runs") / "run-assembly-test",
            "run_repository": object(),
            "hardware_connection_path": lambda self=None: SNAPSHOT,
        },
    )()


def _bare_run():
    """既没有运行仓储、也没有冻结快照解析入口的对象（不满足运行契约）。"""
    return SimpleNamespace(
        configuration=object(),
        context=SimpleNamespace(run_id="run-without-contract"),
        run_directory=Path("run-directory"),
    )


def _contract_run_stub(*, hardware_config_path, run_repository=None):
    """运行契约替身：把 :class:`PreparedRun` 的方法作为类属性绑定，行为与生产一致。"""
    from application.dto.prepared_run import PreparedRun

    return type(
        "ContractRunStub",
        (),
        {
            "run_id": "run-contract",
            "context": SimpleNamespace(run_id="run-contract"),
            "configuration": _run_configuration(),
            "run_directory": Path("runs") / "run-contract",
            "run_repository": run_repository if run_repository is not None else object(),
            "has_run_contract": PreparedRun.has_run_contract,
            "hardware_config_path": hardware_config_path,
            "hardware_connection_path": PreparedRun.hardware_connection_path,
            "_verified_hardware_snapshot": PreparedRun._verified_hardware_snapshot,
        },
    )()


class GuiRuntimeAssemblyTests(unittest.TestCase):
    """组合根装配：运行契约是唯一的硬件配置来源。"""

    def setUp(self):
        # 三处前置校验各有专门用例（tests/test_*_run_stage.py 与门禁覆盖），装配测试
        # 只断言“端口与请求拿到同一份快照”，因此把它们替换成空动作。
        self.enterContext(patch("app.gui_runtime._ensure_run_snapshots_are_intact"))
        # 预检替身必须返回真实校准输入 DTO：正式请求会携带它交给用例复用。
        self.preflight_amplifier = self.enterContext(
            patch(
                "app.gui_runtime._preflight_amplifier_inputs",
                return_value=AmplifierCalibrationInputs(loss_data={"cable_losses": {}}),
            )
        )
        self.enterContext(
            patch("app.gui_runtime._preflight_driver_mapping_inputs", return_value=None)
        )
        # 自动归档服务要求仓储具备 read_run_json 等能力；装配测试用的替身仓储没有
        # 这些能力，也不在本用例的验证范围内。
        self.enterContext(patch("app.gui_runtime.ArchiveArtifactGenerator"))
        self.enterContext(patch("app.gui_runtime.ResultArchivalService"))

    def test_application_assembly_does_not_import_legacy_workers(self):
        runtime_source = Path(__file__).parents[1] / "app" / "gui_runtime.py"
        source = runtime_source.read_text(encoding="utf-8")
        self.assertNotIn("enhanced_workers", source)
        self.assertNotIn("EnhancedAmplifierMeasurement", source)
        self.assertNotIn("EnhancedCableLossMeasurement", source)

    def test_default_factories_create_and_inject_hardware_port(self):
        cases = (
            (create_cable_loss_measurement, "CableLossUseCase"),
            (create_driver_mapping_measurement, "DriverPowerMappingUseCase"),
            (create_amplifier_measurement, "AmplifierMeasurementUseCase"),
        )
        for factory, measurement_name in cases:
            with self.subTest(factory=factory.__name__):
                port = _Port()
                expected = object()
                prepared = _prepared_run()
                with patch("app.gui_runtime.connect_instruments", return_value=port) as connect, \
                        patch(f"app.gui_runtime.{measurement_name}", return_value=expected) as measurement:
                    result = factory(prepared_run=prepared)
                self.assertIs(result, expected)
                connect.assert_called_once()
                self.assertIs(connect.call_args.args[0], prepared)
                # 连接入口只拿运行对象：没有配置路径关键字可传（步骤 6，D17）。
                self.assertEqual(
                    connect.call_args.kwargs,
                    {},
                    "测量工厂调用连接入口时不得附加任何配置路径",
                )
                request = measurement.call_args.args[0]
                self.assertIs(request.measurement_port, port)
                self.assertEqual(request.run_id, "run-assembly-test")
                self.assertEqual(request.run_directory, Path("runs") / "run-assembly-test")
                self.assertTrue(request.safety_options["owns_measurement_port"])
                self.assertEqual(port.close_calls, [])

    def test_successful_factory_handoff_does_not_close_port_early(self):
        cases = (
            (create_cable_loss_measurement, "CableLossUseCase"),
            (create_driver_mapping_measurement, "DriverPowerMappingUseCase"),
            (create_amplifier_measurement, "AmplifierMeasurementUseCase"),
        )
        for factory, use_case_name in cases:
            with self.subTest(factory=factory.__name__):
                port = _Port()
                service = SimpleNamespace()
                with patch("app.gui_runtime.connect_instruments", return_value=port), patch(
                    f"app.gui_runtime.{use_case_name}", return_value=service
                ) as use_case:
                    result = factory(prepared_run=_prepared_run())

                self.assertIs(result, service)
                self.assertIs(use_case.call_args.args[0].measurement_port, port)
                self.assertTrue(use_case.call_args.args[0].safety_options["owns_measurement_port"])
                self.assertEqual(port.close_calls, [])
                port.close_all(close_rf=True)
                self.assertEqual(port.close_calls, [True])

    def test_default_factory_closes_owned_port_when_measurement_construction_fails(self):
        cases = (
            (create_cable_loss_measurement, "CableLossUseCase"),
            (create_driver_mapping_measurement, "DriverPowerMappingUseCase"),
            (create_amplifier_measurement, "AmplifierMeasurementUseCase"),
        )
        for factory, use_case_name in cases:
            with self.subTest(factory=factory.__name__):
                port = _Port()
                with patch("app.gui_runtime.connect_instruments", return_value=port), patch(
                    f"app.gui_runtime.{use_case_name}",
                    side_effect=OSError("use case construction failed"),
                ):
                    with self.assertRaisesRegex(OSError, "use case construction failed"):
                        factory(prepared_run=_prepared_run())
                self.assertEqual(port.close_calls, [True])

    def test_construction_cleanup_failures_keep_primary_and_port_for_retry(self):
        cases = (
            (create_cable_loss_measurement, "CableLossUseCase"),
            (create_driver_mapping_measurement, "DriverPowerMappingUseCase"),
            (create_amplifier_measurement, "AmplifierMeasurementUseCase"),
        )
        for factory, use_case_name in cases:
            for mode in ("returned", "raised"):
                with self.subTest(factory=factory.__name__, mode=mode):
                    close_error = RuntimeError(f"{mode} close failure")
                    port = Mock()
                    if mode == "returned":
                        port.close_all.return_value = [close_error]
                    else:
                        port.close_all.side_effect = close_error
                    primary = OSError("use case construction failed")
                    with patch("app.gui_runtime.connect_instruments", return_value=port), patch(
                        f"app.gui_runtime.{use_case_name}", side_effect=primary
                    ):
                        with self.assertRaises(OSError) as caught:
                            factory(prepared_run=_prepared_run())
                    self.assertIs(caught.exception, primary)
                    self.assertIsInstance(primary.cleanup_error, SafetyCleanupError)
                    self.assertIs(primary.cleanup_error.record, primary.cleanup_record)
                    self.assertFalse(primary.cleanup_record.succeeded)
                    self.assertEqual(
                        (
                            primary.cleanup_record.rf_output,
                            primary.cleanup_record.power_supplies,
                            primary.cleanup_record.resources,
                        ),
                        (CleanupStepStatus.UNKNOWN,) * 3,
                    )
                    self.assertIs(primary.unreleased_port, port)
                    port.close_all.assert_called_once_with(close_rf=True)

    def test_construction_compensation_preserves_structured_cleanup_record(self):
        cases = (
            (create_cable_loss_measurement, "CableLossUseCase"),
            (create_driver_mapping_measurement, "DriverPowerMappingUseCase"),
            (create_amplifier_measurement, "AmplifierMeasurementUseCase"),
        )
        for factory, use_case_name in cases:
            for mode in ("returned", "raised"):
                with self.subTest(factory=factory.__name__, mode=mode):
                    record = CleanupRecord(
                        rf_output=CleanupStepStatus.PERFORMED,
                        power_supplies=CleanupStepStatus.FAILED,
                        resources=CleanupStepStatus.PERFORMED,
                        failures=(
                            FailureRecord("power_supplies", RuntimeError("power still on")),
                        ),
                    )
                    port = Mock()
                    if mode == "returned":
                        port.close_all.return_value = record
                    else:
                        port.close_all.side_effect = SafetyCleanupError(record)
                    primary = OSError("use case construction failed")
                    with patch("app.gui_runtime.connect_instruments", return_value=port), patch(
                        f"app.gui_runtime.{use_case_name}", side_effect=primary
                    ):
                        with self.assertRaises(OSError) as caught:
                            factory(prepared_run=_prepared_run())
                    self.assertIs(caught.exception, primary)
                    self.assertIs(primary.cleanup_record, record)
                    self.assertIs(primary.cleanup_error.record, record)
                    self.assertEqual(primary.cleanup_record.rf_output, CleanupStepStatus.PERFORMED)
                    self.assertEqual(primary.cleanup_record.power_supplies, CleanupStepStatus.FAILED)
                    self.assertEqual(primary.cleanup_record.resources, CleanupStepStatus.PERFORMED)
                    self.assertIs(primary.unreleased_port, port)

    def test_successful_structured_compensation_does_not_retain_port(self):
        record = CleanupRecord(
            rf_output=CleanupStepStatus.PERFORMED,
            power_supplies=CleanupStepStatus.PERFORMED,
            resources=CleanupStepStatus.PERFORMED,
        )
        port = Mock()
        port.close_all.return_value = record
        primary = OSError("use case construction failed")
        with patch("app.gui_runtime.connect_instruments", return_value=port), patch(
            "app.gui_runtime.CableLossUseCase", side_effect=primary
        ):
            with self.assertRaises(OSError) as caught:
                create_cable_loss_measurement(prepared_run=_prepared_run())
        self.assertIs(caught.exception, primary)
        self.assertFalse(hasattr(primary, "unreleased_port"))
        port.close_all.assert_called_once_with(close_rf=True)

    def test_successful_construction_compensation_does_not_retain_port(self):
        cases = (
            (create_cable_loss_measurement, "CableLossUseCase"),
            (create_driver_mapping_measurement, "DriverPowerMappingUseCase"),
            (create_amplifier_measurement, "AmplifierMeasurementUseCase"),
        )
        for factory, use_case_name in cases:
            with self.subTest(factory=factory.__name__):
                port = _Port()
                primary = OSError("use case construction failed")
                with patch("app.gui_runtime.connect_instruments", return_value=port), patch(
                    f"app.gui_runtime.{use_case_name}", side_effect=primary
                ):
                    with self.assertRaises(OSError) as caught:
                        factory(prepared_run=_prepared_run())
                self.assertIs(caught.exception, primary)
                self.assertFalse(hasattr(primary, "unreleased_port"))
                self.assertEqual(port.close_calls, [True])

    def test_default_factory_does_not_close_injected_port_on_construction_failure(self):
        cases = (
            (create_cable_loss_measurement, "CableLossUseCase"),
            (create_driver_mapping_measurement, "DriverPowerMappingUseCase"),
            (create_amplifier_measurement, "AmplifierMeasurementUseCase"),
        )
        for factory, use_case_name in cases:
            with self.subTest(factory=factory.__name__):
                port = _Port()
                with patch("app.gui_runtime.connect_instruments") as connect, patch(
                    f"app.gui_runtime.{use_case_name}",
                    side_effect=OSError("use case construction failed"),
                ):
                    with self.assertRaisesRegex(OSError, "use case construction failed"):
                        factory(prepared_run=_prepared_run(), measurement_port=port)
                connect.assert_not_called()
                self.assertEqual(port.close_calls, [])

    def test_cable_loss_factory_does_not_invent_explicit_input_paths(self):
        with patch("app.gui_runtime.connect_instruments", return_value=_Port()), patch(
            "app.gui_runtime.CableLossUseCase", return_value=object()
        ) as use_case:
            create_cable_loss_measurement(prepared_run=_prepared_run())

        request = use_case.call_args.args[0]
        self.assertIsNone(request.cable_loss_path)
        self.assertIsNone(request.driver_mapping_path)

    def test_amplifier_factory_forwards_explicit_calibration_paths(self):
        cable = Path("selected") / "cable_loss" / "20260101T000000Z_abcd.json"
        mapping = Path("selected") / "driver_mapping" / "20260102T000000Z_ef01.json"
        cable_digest = StageResultDigest(sha256="a" * 64, size_bytes=100)
        mapping_digest = StageResultDigest(sha256="b" * 64, size_bytes=200)
        expected = object()
        with patch("app.gui_runtime.connect_instruments", return_value=_Port()), patch(
            "app.gui_runtime.AmplifierMeasurementUseCase", return_value=expected
        ) as use_case:
            result = create_amplifier_measurement(
                prepared_run=_prepared_run(),
                cable_loss_path=cable,
                driver_mapping_path=str(mapping),
                cable_loss_digest=cable_digest,
                driver_mapping_digest=mapping_digest,
            )

        self.assertIs(result, expected)
        request = use_case.call_args.args[0]
        self.assertIsInstance(request, AmplifierMeasurementRequest)
        self.assertEqual(request.cable_loss_path, cable)
        self.assertEqual(request.driver_mapping_path, mapping)
        self.assertEqual(request.cable_loss_digest, cable_digest)
        self.assertEqual(request.driver_mapping_digest, mapping_digest)

    def test_factories_reject_blank_input_paths_before_opening_instruments(self):
        cases = (
            (create_driver_mapping_measurement, "cable_loss_path", "   "),
            (create_amplifier_measurement, "cable_loss_path", ""),
            (create_amplifier_measurement, "driver_mapping_path", "  "),
        )
        for factory, field, value in cases:
            with self.subTest(factory=factory.__name__, field=field):
                with patch("app.gui_runtime.connect_instruments") as connect:
                    with self.assertRaisesRegex(ValueError, field):
                        factory(prepared_run=_prepared_run(), **{field: value})
                connect.assert_not_called()

    def test_factories_reject_a_digest_without_its_path_before_opening_instruments(self):
        digest = StageResultDigest(sha256="a" * 64, size_bytes=10)
        cases = (
            (create_driver_mapping_measurement, {"cable_loss_digest": digest}),
            (create_amplifier_measurement, {"cable_loss_digest": digest}),
            (create_amplifier_measurement, {"driver_mapping_digest": digest}),
        )
        for factory, kwargs in cases:
            fields = ", ".join(sorted(kwargs))
            with self.subTest(factory=factory.__name__, fields=fields):
                with patch("app.gui_runtime.connect_instruments") as connect:
                    with self.assertRaisesRegex(ValueError, "只能在同时给出"):
                        factory(prepared_run=_prepared_run(), **kwargs)
                connect.assert_not_called()

    def test_amplifier_factory_hands_explicit_paths_to_the_preflight(self):
        cable = Path("selected") / "cable_loss" / "20260101T000000Z_abcd.json"
        mapping = Path("selected") / "driver_mapping" / "20260102T000000Z_ef01.json"
        cable_digest = StageResultDigest(sha256="a" * 64, size_bytes=100)
        mapping_digest = StageResultDigest(sha256="b" * 64, size_bytes=200)
        with patch("app.gui_runtime.connect_instruments", return_value=_Port()), patch(
            "app.gui_runtime.AmplifierMeasurementUseCase", return_value=object()
        ):
            create_amplifier_measurement(
                prepared_run=_prepared_run(),
                cable_loss_path=cable,
                driver_mapping_path=str(mapping),
                cable_loss_digest=cable_digest,
                driver_mapping_digest=mapping_digest,
            )

        kwargs = self.preflight_amplifier.call_args.kwargs
        self.assertEqual(kwargs["cable_loss_path"], cable)
        self.assertEqual(kwargs["driver_mapping_path"], mapping)
        self.assertEqual(kwargs["cable_loss_digest"], cable_digest)
        self.assertEqual(kwargs["driver_mapping_digest"], mapping_digest)

    def test_invalid_explicit_calibration_inputs_fail_before_opening_instruments(self):
        self.preflight_amplifier.side_effect = ValueError(
            "线损输入必须是 cable_loss 结果"
        )
        with patch("app.gui_runtime.connect_instruments") as connect, patch(
            "app.gui_runtime.AmplifierMeasurementUseCase"
        ) as use_case:
            with self.assertRaisesRegex(ValueError, "cable_loss"):
                create_amplifier_measurement(
                    prepared_run=_prepared_run(),
                    cable_loss_path="test_results/cable_loss/broken.json",
                )
        connect.assert_not_called()
        use_case.assert_not_called()

    def test_all_measurement_factories_inject_the_same_external_port(self):
        port = _Port()
        expected = object()
        cases = (
            (create_cable_loss_measurement, "CableLossUseCase"),
            (create_driver_mapping_measurement, "DriverPowerMappingUseCase"),
            (create_amplifier_measurement, "AmplifierMeasurementUseCase"),
        )
        for factory, measurement_name in cases:
            with self.subTest(factory=factory.__name__):
                with patch("app.gui_runtime.connect_instruments") as connect, patch(
                    f"app.gui_runtime.{measurement_name}", return_value=expected
                ) as measurement:
                    result = factory(
                        prepared_run=_prepared_run(),
                        measurement_port=port,
                    )

                self.assertIs(result, expected)
                connect.assert_not_called()
                self.assertIs(measurement.call_args.args[0].measurement_port, port)
                self.assertFalse(measurement.call_args.args[0].safety_options["owns_measurement_port"])
                self.assertEqual(port.close_calls, [])

    def test_run_without_a_contract_is_rejected_before_connecting(self):
        """T2/B3：不带运行契约的对象没有硬件配置来源，必须在连接前失败。"""
        prepared = _bare_run()
        cases = (
            ("create_cable_loss_measurement", create_cable_loss_measurement, "CableLossUseCase"),
            (
                "create_driver_mapping_measurement",
                create_driver_mapping_measurement,
                "DriverPowerMappingUseCase",
            ),
            ("create_amplifier_measurement", create_amplifier_measurement, "AmplifierMeasurementUseCase"),
        )
        for label, factory, use_case_name in cases:
            with self.subTest(factory=label):
                with patch("app.gui_runtime.connect_instruments") as connect, patch(
                    f"app.gui_runtime.{use_case_name}", return_value=object()
                ):
                    with self.assertRaisesRegex(RunNotResumable, "运行契约"):
                        factory(prepared_run=prepared)
                connect.assert_not_called()

    def test_contract_run_without_hardware_snapshot_is_rejected_before_connecting(self):
        # 运行契约存在却没有冻结硬件路径：组合层必须明确失败，绝不回退全局配置。
        prepared = _contract_run_stub(hardware_config_path=None)
        with patch("app.gui_runtime.create_measurement_port") as port_factory:
            with self.assertRaisesRegex(RunNotResumable, "硬件配置快照"):
                create_cable_loss_measurement(prepared_run=prepared)
        port_factory.assert_not_called()

    def test_unusable_contract_snapshot_blocks_every_measurement_factory(self):
        cases = (
            (create_cable_loss_measurement, "CableLossUseCase"),
            (create_driver_mapping_measurement, "DriverPowerMappingUseCase"),
            (create_amplifier_measurement, "AmplifierMeasurementUseCase"),
        )
        snapshots = {
            "空路径": Path(""),
            "快照文件不存在": Path("missing-hardware.json"),
            "快照路径指向目录": Path(__file__).parent,
        }
        for factory, use_case_name in cases:
            for label, snapshot in snapshots.items():
                with self.subTest(factory=factory.__name__, case=label):
                    prepared = _contract_run_stub(hardware_config_path=snapshot)
                    with patch("app.gui_runtime.create_measurement_port") as port_factory, patch(
                        f"app.gui_runtime.{use_case_name}", return_value=object()
                    ):
                        with self.assertRaisesRegex(RunNotResumable, "硬件配置快照"):
                            factory(prepared_run=prepared)
                    port_factory.assert_not_called()

    def test_measurement_factories_open_the_port_at_the_snapshot_they_put_in_the_request(self):
        """端口消费运行仓储校验并返回的同一份硬件快照（D12）。

        这里放行真实的 :func:`app.gui_runtime.connect_instruments`，只把最底层的
        ``create_measurement_port`` 换成替身，因此断言的是生产路径的实际行为：
        硬件快照通过统一仓储入口读取一次，端口与测量请求使用同一份内容。
        """
        snapshot = Path("runs") / "run-contract" / "inputs" / "hardware_config.json"
        cases = (
            (create_cable_loss_measurement, "CableLossUseCase"),
            (create_driver_mapping_measurement, "DriverPowerMappingUseCase"),
            (create_amplifier_measurement, "AmplifierMeasurementUseCase"),
        )
        for factory, use_case_name in cases:
            hardware_config = {"instruments": {"signal_generator": {"address": "SG"}}}
            with self.subTest(factory=factory.__name__):
                repository = Mock()
                repository.root = Path("runs")
                repository.load_manifest.return_value = SimpleNamespace(inputs=())
                repository.read_run_json.return_value = hardware_config
                prepared = type(
                    "ContractRun",
                    (),
                    {
                        "run_id": "run-contract",
                        "context": SimpleNamespace(run_id="run-contract"),
                        "configuration": _run_configuration(),
                        "run_directory": Path("runs") / "run-contract",
                        "run_repository": repository,
                        "hardware_connection_path": lambda self=None: snapshot,
                    },
                )()
                port = _Port()
                with patch("app.gui_runtime.ArchiveArtifactGenerator"), patch(
                    "app.gui_runtime.ResultArchivalService"
                ), patch(
                    "app.gui_runtime.create_measurement_port", return_value=port
                ) as port_factory, patch(
                    f"app.gui_runtime.{use_case_name}"
                ):
                    factory(prepared_run=prepared)

                repository.read_run_json.assert_called_once_with(
                    "run-contract", HARDWARE_CONFIG_INPUT_PATH
                )
                self.assertEqual(port_factory.call_args.args[0], hardware_config)
                self.assertEqual(port_factory.call_args.kwargs["mode"], "hardware")
                self.assertIs(
                    port_factory.call_args.kwargs["recovery_scanner_factory"],
                    create_recovery_scanner,
                )

    def test_connect_instruments_reads_the_registered_snapshot_and_accepts_no_path(self):
        """连接入口通过运行仓储读取一次快照，且不接受任何配置路径覆盖。"""
        repository = Mock()
        repository.load_manifest.return_value = SimpleNamespace(inputs=())
        hardware_config = {"instruments": {"signal_generator": {"address": "SG"}}}
        repository.read_run_json.return_value = hardware_config
        prepared = type(
            "ContractRun",
            (),
            {
                "run_id": "run-contract",
                "context": SimpleNamespace(run_id="run-contract"),
                "run_directory": Path("runs") / "run-contract",
                "run_repository": repository,
                "hardware_connection_path": lambda self=None: Path("unused.json"),
            },
        )()
        port = _Port()
        with patch(
            "app.gui_runtime.create_measurement_port", return_value=port
        ) as factory:
            self.assertIs(connect_instruments(prepared), port)

        repository.read_run_json.assert_called_once_with(
            "run-contract", HARDWARE_CONFIG_INPUT_PATH
        )
        self.assertIs(factory.call_args.args[0], hardware_config)
        self.assertEqual(factory.call_args.kwargs["mode"], "hardware")
        self.assertIs(
            factory.call_args.kwargs["recovery_scanner_factory"],
            create_recovery_scanner,
        )

        # 没有“调用方已解析好的路径”这种入口：想连硬件只能交运行对象。
        for keyword in ("resolved_config_path", "config_path", "hardware_config_path"):
            with self.subTest(keyword=keyword):
                with self.assertRaises(TypeError):
                    connect_instruments(prepared, **{keyword: str(SNAPSHOT)})

    def test_connect_instruments_load_failure_does_not_create_port(self):
        repository = Mock()
        repository.load_manifest.return_value = SimpleNamespace(inputs=())
        failure = ValueError("冻结硬件配置无法读取")
        repository.read_run_json.side_effect = failure
        prepared = type(
            "ContractRun",
            (),
            {
                "run_id": "run-contract",
                "context": SimpleNamespace(run_id="run-contract"),
                "configuration": _run_configuration(),
                "run_directory": Path("runs") / "run-contract",
                "run_repository": repository,
                "hardware_connection_path": lambda self=None: SNAPSHOT,
            },
        )()
        with patch("app.gui_runtime.create_measurement_port") as factory:
            with self.assertRaises(RunNotResumable) as raised:
                connect_instruments(prepared)

        self.assertIs(raised.exception.__cause__, failure)
        repository.read_run_json.assert_called_once_with(
            "run-contract", HARDWARE_CONFIG_INPUT_PATH
        )
        factory.assert_not_called()

    def test_connect_instruments_rejects_an_object_without_contract(self):
        """没有运行契约的对象连一次解析都到不了（不存在回退到配置文件的出口）。"""
        with patch("app.gui_runtime.create_measurement_port") as factory:
            with self.assertRaisesRegex(RunNotResumable, "运行契约"):
                connect_instruments(_bare_run())
        factory.assert_not_called()

    def test_assembly_error_from_request_creation_closes_only_owned_port(self):
        owned_port = _Port()
        with patch("app.gui_runtime.connect_instruments", return_value=owned_port), patch(
            "app.gui_runtime.DriverPowerMappingUseCase", return_value=object()
        ), patch(
            "app.gui_runtime.DriverPowerMappingRequest",
            side_effect=RuntimeError("request assembly failed"),
        ):
            with self.assertRaisesRegex(RuntimeError, "request assembly failed"):
                create_driver_mapping_measurement(prepared_run=_prepared_run())
        self.assertEqual(owned_port.close_calls, [True])


class ExplicitStageInputPreflightTests(unittest.TestCase):
    """显式选择的阶段文件是新测量链路的唯一校准输入来源。"""

    LOSS_DOCUMENT = {
        "cable_losses": {
            "2.4": {"cable1": 1.0, "cable2": 0.5, "cable3": 0.0, "cable4": 0.5}
        }
    }
    DIGEST = StageResultDigest(sha256="c" * 64, size_bytes=512)

    def setUp(self):
        # 预检会在连接仪器前登记本次消费的校准输入来源；这里用替身记录调用，
        # 不触碰真实运行目录。
        self.recorder = RecordingStageRecorder("run-assembly-test")
        self.enterContext(
            patch("app.gui_runtime._stage_recorder", return_value=self.recorder)
        )

    def _loaded_cable_loss(self, digest=None):
        digest = digest or self.DIGEST
        return loaded_stage_result(
            MeasurementStage.CABLE_LOSS,
            run_id="run-source",
            sha256=digest.sha256,
            size_bytes=digest.size_bytes,
            cable_losses={
                "1.0": {"cable1": 0.0, "cable2": 0.0, "cable3": 0.0, "cable4": 0.0},
                "2.4": {"cable1": 0.0, "cable2": 0.0, "cable3": 0.0, "cable4": 0.0},
            },
        )

    def _loaded_driver_mapping(self, digest):
        return loaded_stage_result(
            MeasurementStage.DRIVER_MAPPING,
            run_id="run-source",
            sha256=digest.sha256,
            size_bytes=digest.size_bytes,
        )

    def test_new_measurement_chain_does_not_call_verified_result_path(self):
        """步骤 17 的静态护栏：新链路不得从运行目录取固定校准输入。"""
        root = Path(__file__).parents[1]
        for relative in (
            "app/gui_runtime.py",
            "application/measurements/driver_mapping.py",
            "application/measurements/amplifier_test.py",
        ):
            with self.subTest(file=relative):
                source = (root / relative).read_text(encoding="utf-8")
                self.assertNotIn(".verified_result_path(", source)

    def test_driver_mapping_factory_uses_the_explicit_cable_loss_path(self):
        cable = Path("selected") / "cable_loss" / "20260101T000000Z_abcd.json"
        loss_data = {
            "cable_losses": {
                "2.4": {"cable1": 0.0, "cable2": 1.0, "cable3": 0.0, "cable4": 0.0}
            }
        }
        digest = StageResultDigest(sha256="a" * 64, size_bytes=321)
        reader = _RecordingInputReader(cable_loss=loss_data)
        loaded = self._loaded_cable_loss(digest)
        expected = object()
        with patch("app.gui_runtime.connect_instruments", return_value=_Port()), patch(
            "app.gui_runtime.DriverPowerMappingUseCase", return_value=expected
        ) as use_case, patch(
            "app.gui_runtime._load_explicit_stage_result", return_value=loaded
        ) as load, patch("app.gui_runtime._ensure_run_snapshots_are_intact"), patch(
            "app.gui_runtime.ArchiveArtifactGenerator"
        ), patch("app.gui_runtime.ResultArchivalService"):
            result = create_driver_mapping_measurement(
                prepared_run=_prepared_run(),
                cable_loss_path=str(cable),
                cable_loss_digest=digest,
                input_reader=reader,
            )

        self.assertIs(result, expected)
        # 显式路径先经阶段结果仓库加载（边界 + 正式结果契约 + 选择时摘要），
        # 再用同一次读取的结果构造输入，不按路径二次读取。
        load.assert_called_once_with(
            cable,
            MeasurementStage.CABLE_LOSS,
            DEFAULT_PATHS,
            digest=digest,
            label="线损",
        )
        self.assertEqual(reader.paths, [])
        self.assertEqual(reader.results, [("cable_loss", loaded.result)])
        # 连接仪器前已把“消费了哪份线损”写进运行目录的来源记录。
        [(source,)] = self.recorder.calibration_sources
        self.assertEqual(source.measurement_type.value, "driver_power_mapping")
        self.assertEqual(source.stage, MeasurementStage.CABLE_LOSS.value)
        self.assertEqual(source.path, str(loaded.path))
        request = use_case.call_args.args[0]
        # 路径、摘要与预检读取的线损文档一起进入请求：与运行身份无关。
        self.assertEqual(request.cable_loss_path, cable)
        self.assertEqual(request.cable_loss_digest, digest)
        self.assertIs(request.loss_data, loss_data)
        self.assertIsNone(request.driver_mapping_path)
        self.assertEqual(request.run_id, "run-assembly-test")

    def test_stage_adoption_and_calibration_sources_precede_instrument_connection(self):
        """阶段与来源审计都在连接仪器前登记。"""
        order = []
        loaded = self._loaded_cable_loss()

        class _Recorder:
            def record_calibration_inputs(self, sources, *, now=None):
                order.append(("record", tuple(sources)))

            def adopt_external_stage_result(self, stage, reference, *, note, now=None):
                order.append(("adopt", stage))
                return True

        def connect(_prepared):
            order.append(("connect", None))
            return _Port()

        with patch(
            "app.gui_runtime._stage_recorder", return_value=_Recorder()
        ), patch(
            "app.gui_runtime._load_explicit_stage_result", return_value=loaded
        ), patch("app.gui_runtime.connect_instruments", side_effect=connect), patch(
            "app.gui_runtime.DriverPowerMappingUseCase"
        ), patch("app.gui_runtime._ensure_run_snapshots_are_intact"), patch(
            "app.gui_runtime.ArchiveArtifactGenerator"
        ), patch("app.gui_runtime.ResultArchivalService"):
            create_driver_mapping_measurement(
                prepared_run=_prepared_run(),
                cable_loss_path="test_results/cable_loss/20260101T000000Z_abcd.json",
            )

        self.assertEqual(
            [step for step, _payload in order], ["adopt", "record", "connect"]
        )
        [recorded] = [payload for step, payload in order if step == "record"]
        self.assertEqual(recorded[0].stage, MeasurementStage.CABLE_LOSS.value)

    def test_driver_mapping_factory_requires_an_explicit_path(self):
        """步骤 17：省略显式线损时不再读取运行目录，也不连接仪器。"""
        with patch("app.gui_runtime.connect_instruments") as connect, patch(
            "app.gui_runtime.DriverPowerMappingUseCase"
        ) as use_case:
            with self.assertRaisesRegex(StageInputUnavailable, "显式选择线损"):
                create_driver_mapping_measurement(prepared_run=_prepared_run())

        connect.assert_not_called()
        use_case.assert_not_called()

    def test_invalid_explicit_cable_loss_fails_before_opening_instruments(self):
        with patch("app.gui_runtime.connect_instruments") as connect, patch(
            "app.gui_runtime._load_explicit_stage_result",
            side_effect=ValueError("阶段结果路径必须直接位于 cable_loss 阶段目录"),
        ), patch("app.gui_runtime.DriverPowerMappingUseCase") as use_case:
            with self.assertRaisesRegex(ValueError, "阶段目录"):
                create_driver_mapping_measurement(
                    prepared_run=_prepared_run(),
                    cable_loss_path="elsewhere/cable_loss.json",
                    input_reader=_RecordingInputReader(cable_loss={}),
                )
        connect.assert_not_called()
        use_case.assert_not_called()

    def test_replaced_explicit_cable_loss_fails_before_opening_instruments(self):
        digest = StageResultDigest(sha256="a" * 64, size_bytes=10)
        with patch("app.gui_runtime.connect_instruments") as connect, patch(
            "app.gui_runtime.load_selected_stage_result",
            side_effect=StageInputUnavailable("线损结果文件在选择后已被修改或替换"),
        ), patch("app.gui_runtime.DriverPowerMappingUseCase") as use_case:
            with self.assertRaisesRegex(StageInputUnavailable, "已被修改或替换"):
                create_driver_mapping_measurement(
                    prepared_run=_prepared_run(),
                    cable_loss_path="test_results/cable_loss/20260101T000000Z_abcd.json",
                    cable_loss_digest=digest,
                    input_reader=_RecordingInputReader(cable_loss={}),
                )
        connect.assert_not_called()
        use_case.assert_not_called()

    def test_amplifier_preflight_loads_the_explicit_loss_once_and_verifies_the_digest(self):
        explicit = Path("test_results") / "cable_loss" / "20260101T000000Z_abcd.json"
        reader = _RecordingInputReader(cable_loss=self.LOSS_DOCUMENT)
        loaded = self._loaded_cable_loss()
        with patch(
            "app.gui_runtime._load_explicit_stage_result",
            return_value=loaded,
        ) as load:
            inputs = _preflight_amplifier_inputs(
                _prepared_run(),
                reader,
                None,
                cable_loss_path=explicit,
                cable_loss_digest=self.DIGEST,
            )

        self.assertIs(inputs.loss_data, self.LOSS_DOCUMENT)
        self.assertIsNone(inputs.driver_mapping)
        load.assert_called_once_with(
            explicit,
            MeasurementStage.CABLE_LOSS,
            None,
            digest=self.DIGEST,
            label="线损",
        )
        # 已加载结果是唯一读取来源：不再按路径二次读取。
        self.assertEqual(reader.paths, [])
        self.assertEqual(reader.results, [("cable_loss", loaded.result)])
        [(source,)] = self.recorder.calibration_sources
        self.assertEqual(source.stage, MeasurementStage.CABLE_LOSS.value)

    def test_amplifier_preflight_rejects_out_of_range_source_power(self):
        """组合入口在登记阶段/连接仪器前拒绝整次运行的越界源功率。"""
        explicit = Path("test_results") / "cable_loss" / "20260101T000000Z_abcd.json"
        reader = _RecordingInputReader(
            cable_loss={
                "cable_losses": {
                    "2.4": {
                        "cable1": 35.0,
                        "cable2": 0.5,
                        "cable3": 0.0,
                        "cable4": 0.5,
                    }
                }
            }
        )
        loaded = self._loaded_cable_loss()
        with patch(
            "app.gui_runtime._load_explicit_stage_result",
            return_value=loaded,
        ):
            with self.assertRaisesRegex(AmplifierInputError, "超出可设范围"):
                _preflight_amplifier_inputs(
                    _prepared_run(),
                    reader,
                    None,
                    cable_loss_path=explicit,
                    cable_loss_digest=self.DIGEST,
                )

        self.assertEqual(self.recorder.stage_references, [])
        self.assertEqual(self.recorder.calibration_sources, [])

    def test_amplifier_preflight_reads_explicit_mapping_only_in_driver_mode(self):
        cable = Path("test_results") / "cable_loss" / "20260101T000000Z_abcd.json"
        mapping = (
            Path("test_results") / "driver_mapping" / "20260102T000000Z_ef01.json"
        )
        mapping_digest = StageResultDigest(sha256="d" * 64, size_bytes=1024)
        mapping_input = object()
        reader = _RecordingInputReader(
            cable_loss=self.LOSS_DOCUMENT, driver_mapping=mapping_input
        )
        cable_loaded = self._loaded_cable_loss()
        mapping_loaded = self._loaded_driver_mapping(mapping_digest)
        calls = []

        def load(path, stage, paths, *, digest, label):
            calls.append((path, stage, digest, label))
            return (
                cable_loaded
                if stage is MeasurementStage.CABLE_LOSS
                else mapping_loaded
            )

        with patch("app.gui_runtime._driver_mode_enabled", return_value=True), patch(
            "app.gui_runtime._load_explicit_stage_result", side_effect=load
        ), patch("app.gui_runtime.validate_amplifier_calibration_inputs"):
            inputs = _preflight_amplifier_inputs(
                _prepared_run(),
                reader,
                None,
                cable_loss_path=cable,
                driver_mapping_path=mapping,
                cable_loss_digest=self.DIGEST,
                driver_mapping_digest=mapping_digest,
            )

        self.assertIs(inputs.driver_mapping, mapping_input)
        self.assertEqual(
            calls,
            [
                (cable, MeasurementStage.CABLE_LOSS, self.DIGEST, "线损"),
                (mapping, MeasurementStage.DRIVER_MAPPING, mapping_digest, "驱动映射"),
            ],
        )
        self.assertEqual(reader.paths, [])
        self.assertEqual([kind for kind, _ in reader.results], ["cable_loss", "driver_mapping"])
        # 两种输入都登记为本次消费的来源，来源运行取自阶段事实。
        [(cable_source, mapping_source)] = self.recorder.calibration_sources
        self.assertEqual(cable_source.stage, MeasurementStage.CABLE_LOSS.value)
        self.assertEqual(
            mapping_source.stage, MeasurementStage.DRIVER_MAPPING.value
        )

    def test_amplifier_preflight_ignores_a_stale_mapping_path_without_driver_mode(self):
        """驱动关闭时，页面上遗留的映射路径与摘要不参与预检，也不读取文件。"""
        cable = Path("test_results") / "cable_loss" / "20260101T000000Z_abcd.json"
        mapping = (
            Path("test_results") / "driver_mapping" / "20260102T000000Z_ef01.json"
        )
        mapping_digest = StageResultDigest(sha256="d" * 64, size_bytes=1024)
        reader = _RecordingInputReader(cable_loss=self.LOSS_DOCUMENT)
        loaded = self._loaded_cable_loss()
        with patch("app.gui_runtime._driver_mode_enabled", return_value=False), patch(
            "app.gui_runtime._load_explicit_stage_result",
            return_value=loaded,
        ) as load, patch(
            "app.gui_runtime.validate_amplifier_calibration_inputs"
        ) as validate:
            inputs = _preflight_amplifier_inputs(
                _prepared_run(),
                reader,
                None,
                cable_loss_path=cable,
                cable_loss_digest=self.DIGEST,
                driver_mapping_path=mapping,
                driver_mapping_digest=mapping_digest,
            )

        self.assertIsNone(inputs.driver_mapping)
        load.assert_called_once_with(
            cable,
            MeasurementStage.CABLE_LOSS,
            None,
            digest=self.DIGEST,
            label="线损",
        )
        # 无驱放只读取线损：既不加载映射阶段文件，也不把它转成校准输入或来源记录。
        self.assertEqual(reader.results, [("cable_loss", loaded.result)])
        self.assertEqual(reader.paths, [])
        self.assertFalse(validate.call_args.kwargs["driver_enabled"])
        self.assertEqual(
            [source.stage for source, in self.recorder.calibration_sources],
            [MeasurementStage.CABLE_LOSS.value],
        )

    def test_amplifier_preflight_requires_an_explicit_loss(self):
        """步骤 17：省略显式线损时直接失败，不读取运行目录的固定输入。"""
        reader = _RecordingInputReader(cable_loss=self.LOSS_DOCUMENT)
        with patch("app.gui_runtime.validate_amplifier_calibration_inputs"):
            with self.assertRaisesRegex(StageInputUnavailable, "显式选择线损"):
                _preflight_amplifier_inputs(_prepared_run(), reader, None)

        self.assertEqual(self.recorder.calibration_sources, [])
        self.assertEqual(reader.paths, [])
        self.assertEqual(reader.results, [])

    def test_amplifier_preflight_requires_driver_mapping_in_driver_mode(self):
        """驱动模式下省略映射路径时直接失败，不回退到运行目录。"""
        cable = Path("test_results") / "cable_loss" / "20260101T000000Z_abcd.json"
        reader = _RecordingInputReader(cable_loss=self.LOSS_DOCUMENT)
        loaded = self._loaded_cable_loss()
        with patch("app.gui_runtime._driver_mode_enabled", return_value=True), patch(
            "app.gui_runtime._load_explicit_stage_result",
            return_value=loaded,
        ), patch("app.gui_runtime.validate_amplifier_calibration_inputs") as validate:
            with self.assertRaisesRegex(StageInputUnavailable, "显式选择驱动映射"):
                _preflight_amplifier_inputs(
                    _prepared_run(),
                    reader,
                    None,
                    cable_loss_path=cable,
                )

        validate.assert_not_called()
        self.assertEqual(reader.paths, [])
        # 测量没有成立，不留下“已消费线损”的来源记录。
        self.assertEqual(self.recorder.calibration_sources, [])

    def test_driver_mapping_preflight_adopts_the_explicit_loss_stage(self):
        explicit = Path("test_results") / "cable_loss" / "20260101T000000Z_abcd.json"
        loss_data = {
            "cable_losses": {
                "2.4": {"cable1": 0.0, "cable2": 1.0, "cable3": 0.0, "cable4": 0.0}
            }
        }
        reader = _RecordingInputReader(cable_loss=loss_data)
        loaded = self._loaded_cable_loss()
        with patch(
            "app.gui_runtime._load_explicit_stage_result",
            return_value=loaded,
        ) as load:
            result = _preflight_driver_mapping_inputs(
                _prepared_run(),
                reader,
                None,
                cable_loss_path=explicit,
                cable_loss_digest=self.DIGEST,
            )

        self.assertIs(result, loss_data)
        load.assert_called_once_with(
            explicit,
            MeasurementStage.CABLE_LOSS,
            None,
            digest=self.DIGEST,
            label="线损",
        )
        self.assertEqual(reader.paths, [])
        self.assertEqual(reader.results, [("cable_loss", loaded.result)])
        [(source,)] = self.recorder.calibration_sources
        self.assertEqual(source.measurement_type.value, "driver_power_mapping")
        self.assertEqual(len(self.recorder.stage_references), 1)
        self.assertEqual(
            self.recorder.stage_references[0][0], MeasurementStage.CABLE_LOSS.value
        )

    def test_driver_mapping_preflight_requires_an_explicit_loss(self):
        """步骤 17：省略显式线损时直接失败，不读取运行目录的固定输入。"""
        reader = _RecordingInputReader()
        with patch("app.gui_runtime._stage_recorder") as recorder:
            with self.assertRaisesRegex(StageInputUnavailable, "显式选择线损"):
                _preflight_driver_mapping_inputs(
                    _prepared_run(), reader, None, cable_loss_path=None
                )

        recorder.assert_not_called()
        self.assertEqual(reader.paths, [])
        self.assertEqual(reader.results, [])


class GuiRuntimePreparationTests(unittest.TestCase):
    def _write_config(self):
        # 用一份完整配置作为“参数校验”的基线；旧的不完整 fixture 属于 1.0，
        # 按步骤 6 的版本门禁不能再进入 authoring。
        config = json.loads(json.dumps(FULLY_VALID_CONFIG))
        directory = tempfile.TemporaryDirectory()
        path = Path(directory.name) / "config.json"
        path.write_text(json.dumps(config), encoding="utf-8")
        return directory, path

    def _write_fully_valid_config(self):
        directory = tempfile.TemporaryDirectory()
        path = Path(directory.name) / "config.json"
        path.write_text(json.dumps(FULLY_VALID_CONFIG), encoding="utf-8")
        return directory, path

    def test_preparation_creates_a_run_contract_with_frozen_hardware_config(self):
        directory, path = self._write_fully_valid_config()
        try:
            prepared = SimpleNamespace(
                configuration=object(),
                context=object(),
                run_directory=Path("runs") / "run-contract",
            )
            with patch(
                "app.gui_runtime.create_prepared_run", return_value=prepared
            ) as create_prepared:
                result = prepare_configuration(str(path), run_id="run-contract")

            self.assertIs(result, prepared)
            kwargs = create_prepared.call_args.kwargs
            loaded = create_prepared.call_args.args[0]
            self.assertTrue(loaded.valid)
            self.assertEqual(kwargs["run_id"], "run-contract")
            self.assertEqual(kwargs["config_path"], path)
            # 未显式给出硬件配置时，从源配置读取并冻结进运行目录。
            self.assertEqual(
                kwargs["hardware_config"],
                json.loads(path.read_text(encoding="utf-8")),
            )
        finally:
            directory.cleanup()

    def test_preparation_requires_the_complete_run_validation(self):
        """只通过阶段专用校验的配置不再产生兼容快照，必须按完整运行校验拒绝。"""
        directory, path = self._write_fully_valid_config()
        try:
            config = json.loads(path.read_text(encoding="utf-8"))
            # 去掉 DUT 的通道参数、漏极与上电顺序：线损阶段专用校验不关心这些，
            # 因此仍然通过；完整运行校验会拒绝。
            config["test_plan"]["dut"]["channel_settings"] = []
            config["test_plan"]["dut"]["drain_channel"] = None
            config["run_mapping"]["dut_power_plan"] = {
                "power_sequence": [],
                "inter_channel_delay_s": 0.0,
            }
            config["power_supply_assignment"]["dut_amplifier"] = {
                "power_supply_count": 0,
                "supplies": {},
                "power_plan": {"power_sequence": [], "inter_channel_delay_s": 0.0},
            }
            path.write_text(json.dumps(config), encoding="utf-8")

            from application.configuration_service import load_for_run
            from domain.configuration.validation_document import validate_cable_loss_configuration
            from infrastructure.config.json_config_repository import (
                JsonConfigurationRepository,
            )
            from infrastructure.persistence.run_repository import RunRepository

            loaded = load_for_run(JsonConfigurationRepository(), str(path))
            self.assertTrue(
                validate_cable_loss_configuration(loaded.configuration).valid,
                "该配置应该仍通过线损阶段专用校验（差异证明点）",
            )
            self.assertFalse(loaded.valid, "完整运行校验必须拒绝该配置")

            runs_root = Path(directory.name) / "runs"
            with self.assertRaisesRegex(ValueError, "运行配置校验失败"):
                prepare_configuration(
                    str(path), run_repository=RunRepository(runs_root)
                )
            # 校验失败不得留下任何运行目录。
            self.assertFalse(runs_root.exists() and any(runs_root.iterdir()))
        finally:
            directory.cleanup()

    def test_preparation_rejects_simulated_device_bindings(self):
        """模拟扫描的绑定不能冻结成真实运行：一次演示点击不该产生可运行的快照。"""
        directory, path = self._write_fully_valid_config()
        try:
            config = json.loads(path.read_text(encoding="utf-8"))
            config["device_bindings"] = {
                "signal_generator": {
                    "full_code": "105462",
                    "device_key": "rohde&schwarz:105462",
                    "source": "simulated",
                }
            }
            path.write_text(json.dumps(config), encoding="utf-8")
            runs_root = Path(directory.name) / "runs"

            with self.assertRaisesRegex(
                ConfigurationError, "模拟扫描"
            ):
                prepare_configuration(
                    str(path), run_repository=RunRepository(runs_root)
                )
            # 拒绝必须发生在创建运行目录之前。
            self.assertFalse(runs_root.exists() and any(runs_root.iterdir()))
        finally:
            directory.cleanup()

    def test_preparation_accepts_real_scan_bindings(self):
        directory, path = self._write_fully_valid_config()
        try:
            config = json.loads(path.read_text(encoding="utf-8"))
            config["device_bindings"] = {
                "signal_generator": {
                    "full_code": "105462",
                    "device_key": "rohde&schwarz:105462",
                    "source": "scan",
                }
            }
            path.write_text(json.dumps(config), encoding="utf-8")
            prepared = SimpleNamespace(
                configuration=object(), context=object(), run_directory=Path("runs") / "x"
            )
            with patch(
                "app.gui_runtime.create_prepared_run", return_value=prepared
            ):
                self.assertIs(prepare_configuration(str(path)), prepared)
        finally:
            directory.cleanup()

    def test_preparation_rejects_invalid_parameters(self):
        """创建运行只做参数校验：参数不合法时在建运行目录前失败。"""
        directory, path = self._write_config()
        try:
            config = json.loads(path.read_text(encoding="utf-8"))
            config["test_plan"]["frequencies"]["values"] = []
            path.write_text(json.dumps(config), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "frequencies.values"):
                prepare_configuration(str(path))
        finally:
            directory.cleanup()

    def test_preparation_rejects_invalid_settle_delay_before_creating_run(self):
        directory, path = self._write_fully_valid_config()
        self.addCleanup(directory.cleanup)
        config = json.loads(path.read_text(encoding="utf-8"))
        config["test_plan"]["other_parameters"]["settle_delay_s"] = None
        path.write_text(json.dumps(config), encoding="utf-8")

        repository = Mock(spec=["create_run"])
        with self.assertRaisesRegex(ValueError, r"other_parameters\.settle_delay_s"):
            prepare_configuration(str(path), run_repository=repository)
        repository.create_run.assert_not_called()

    def test_legacy_preparation_switches_are_removed(self):
        """旧的 ``run_contract`` / ``operation`` 兼容快照开关必须明确失败。"""
        directory, path = self._write_config()
        try:
            with self.assertRaises(TypeError):
                prepare_configuration(str(path), run_contract=True)
            with self.assertRaises(TypeError):
                prepare_configuration(str(path), operation="cable_loss")
        finally:
            directory.cleanup()

    def test_preparation_accepts_an_injected_configuration_repository(self):
        directory, path = self._write_config()
        try:
            repository = MockConfigurationRepository()
            prepared = SimpleNamespace(
                configuration=object(), context=object(), run_directory=Path("run")
            )
            with patch("app.gui_runtime.create_prepared_run", return_value=prepared):
                result = prepare_configuration(str(path), repository=repository)
            self.assertIs(result, prepared)
            self.assertEqual(repository.loaded_paths, [(str(path), None)])
        finally:
            directory.cleanup()


class MockConfigurationRepository:
    def __init__(self):
        self.loaded_paths = []

    def load(self, path, mapping_path=None):
        from application.ports.config_repository import ConfigurationLoadResult
        from domain.configuration.document import RunConfiguration
        from domain.configuration.mapping import RunResourceMapping
        from domain.configuration.plan import TestPlan
        from domain.configuration.validation_document import validate_run_configuration

        self.loaded_paths.append((path, mapping_path))
        configuration = RunConfiguration(TestPlan(), RunResourceMapping())
        return ConfigurationLoadResult(configuration, validate_run_configuration(configuration))

    def load_for_run(self, path, mapping_path=None):
        raise AssertionError("应用服务应通过 load 后自行执行运行前门禁")


class S51CompositionDefaultsTests(unittest.TestCase):
    """S5.1 生产组合根默认参数与工厂注入探针（轻量、无硬件、无 Qt）。"""

    def test_factories_and_safety_gate_default_to_legacy_without_archive_switch(self):
        import inspect

        from app.gui_runtime import create_resume_safety_gate

        for fn in (
            create_cable_loss_measurement,
            create_driver_mapping_measurement,
            create_amplifier_measurement,
        ):
            sig = inspect.signature(fn)
            self.assertIn("enable_resume_archive", sig.parameters)
            self.assertIs(sig.parameters["enable_resume_archive"].default, False)
            self.assertEqual(sig.parameters["enable_resume_archive"].kind, inspect.Parameter.KEYWORD_ONLY)
        gate_sig = inspect.signature(create_resume_safety_gate)
        self.assertIs(gate_sig.parameters["enable_delivery_archive"].default, False)

    def test_management_service_factories_and_production_resume_services_ports(self):
        import inspect

        from app.gui_runtime import ProductionResumeServices, create_resume_management_service
        from application.resume.management_service import ResumeManagementService
        from infrastructure.persistence.run_repository import RunRepository
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        runs = RunRepository(root=root / "runs")

        sig = inspect.signature(ResumeManagementService.__init__)
        self.assertNotIn("run_deletions", sig.parameters)
        self.assertNotIn("store_for_run", sig.parameters)
        for cls_or_fn in (ResumeManagementService,):
            with self.assertRaises(TypeError):
                cls_or_fn(
                    store=Mock(),
                    ownership=Mock(),
                    run_deletions=None,
                )

        mgmt = create_resume_management_service(run_repository=runs)
        self.assertIsNotNone(mgmt.resume_store_factory)
        self.assertIsNotNone(mgmt.restart_store_factory)
        self.assertFalse(hasattr(mgmt, "run_deletions"))
        self.assertFalse(hasattr(mgmt, "store_for_run"))
        missing_db = root / "missing-container" / "resume.sqlite3"
        missing_db.parent.mkdir(parents=True)
        with self.assertRaises(Exception):
            mgmt.resume_store_factory(missing_db)
        self.assertFalse(missing_db.exists())

        fresh_db = root / "new-container" / "resume.sqlite3"
        fresh_db.parent.mkdir(parents=True)
        fresh_store = mgmt.restart_store_factory(fresh_db)
        self.assertIsInstance(fresh_store, SqliteResumeStore)
        self.assertTrue(fresh_db.is_file())
        self.assertEqual(fresh_store.list_tasks(), ())

        gate_calls = []

        def _fake_gate_factory(**kwargs):
            gate_calls.append(kwargs)
            return SimpleNamespace(kind="production-gate")

        services = ProductionResumeServices(
            runs_root=runs.root,
            run_repository=runs,
            safety_gate_factory=_fake_gate_factory,
        )
        self.assertEqual(len(gate_calls), 1)
        self.assertIs(gate_calls[0]["enable_delivery_archive"], True)
        self.assertIs(gate_calls[0]["run_repository"], runs)
        self.assertIsNotNone(gate_calls[0]["ownership"])
        self.assertTrue(services.discovery_store.read_only)
        self.assertIs(services.management.ownership, services.ownership)
        self.assertEqual(Path(mgmt.ownership.root), Path(runs.root))

        coordinator = SimpleNamespace()
        self.assertIs(services.install_on_coordinator(coordinator), services)
        self.assertIs(coordinator.resume_services, services)
        self.assertIs(coordinator.resume_discovery, services.discovery)
        self.assertIs(coordinator.resume_management, services.management)
        self.assertIs(coordinator.resume_safety_gate, services.safety_gate)
        self.assertIs(coordinator.resume_session_ownership, services.ownership)
        self.assertIs(coordinator.resume_recovery, services)
        self.assertEqual(coordinator.resume_startup_recovery, services.startup_recover)
        self.assertEqual(coordinator.resume_explicit_continue_recovery, services.explicit_continue_recover)
        self.assertEqual(coordinator.resume_management_recovery, services.management_recover)
        # 重复 install 幂等
        self.assertIs(services.install_on_coordinator(coordinator), services)


if __name__ == "__main__":
    unittest.main()
