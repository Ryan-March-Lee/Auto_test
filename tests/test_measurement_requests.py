import unittest
from application.ports.cancellation import CancellationToken
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.gui_runtime import create_cable_loss_measurement
from instrument.flow.cleanup import SafetyCleanupAdapter
from application.dto import (
    CableLossMeasurementRequest,
    CableLossMeasurementResult,
    DriverPowerMappingMeasurementResult,
    DriverPowerMappingRequest,
    MeasurementResult,
    MeasurementStatus,
    MeasurementType,
)
from application.dto.measurement_requests import StageResultDigest
from application.inputs import ResultInputReader
from application.run_service import configuration_snapshot
from domain.configuration.document import RunConfiguration
from domain.configuration.mapping import (
    InstrumentMapping,
    PowerSupplyMapping,
    RunResourceMapping,
)
from domain.configuration.plan import TestPlan
from domain.run.models import HARDWARE_CONFIG_INPUT_PATH
from tests.contract_doubles import RecordingStageRecorder


def _valid_domain_snapshot(run_id: str) -> dict:
    """构造一份可通过完整运行校验的领域配置快照（供契约替身返回）。"""
    plan = TestPlan(
        schema_version="1.2",
        frequencies=[2.4],
        start_power=-10.0,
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
    return configuration_snapshot(RunConfiguration(plan, mapping), run_id=run_id)


class _VerifiedContractRepository:
    """组合层测试用的最小运行契约仓储替身：校验能力完整，返回固定快照内容。

    运行契约仓储必须具备 ``read_config`` / ``read_run_json`` / ``load_manifest`` /
    ``verify_file``，否则组合层会拒绝继续；归档服务还要求 ``mutate_manifest`` 与
    ``verify_artifact`` 可调用。这里只用于验证组合层在快照可用时能正常组装，因此直接
    返回已校验的内容而不触碰磁盘。
    """

    def __init__(self, *, config_payload, hardware_payload):
        self.config_payload = config_payload
        self.hardware_payload = hardware_payload
        self.read_run_json_paths = []

    def read_config(self, run_id, *, verify=True):
        return self.config_payload

    def read_run_json(self, run_id, relative_path, *, verify=True):
        self.read_run_json_paths.append(relative_path)
        return self.hardware_payload

    def load_manifest(self, run_id):
        raise AssertionError("该替身不通过 manifest 读取硬件快照")

    def mutate_manifest(self, run_id, mutation, *, operation, now=None):
        raise AssertionError("该替身不写回 manifest；本测试只验证组装")

    def verify_file(self, run_id, reference):
        raise AssertionError("该替身不通过 manifest 校验文件")

    def verify_artifact(self, run_id, artifact):
        raise AssertionError("该替身不校验交付产物；本测试只验证组装")



def _contract_run(run_id="run-request"):
    """运行契约替身：冻结快照解析为固定路径，用于断言请求装配。

    三个前置校验（快照完整性、阶段输入、主功放校准输入）在本文件里被替换成空动作，
    它们各自有专门用例（tests/test_*_run_stage.py 与门禁）。
    """
    snapshot = Path("runs") / run_id / "inputs" / "hardware_config.json"
    return type(
        "ContractRunStub",
        (),
        {
            "run_id": run_id,
            "context": SimpleNamespace(run_id=run_id),
            "configuration": object(),
            "run_directory": Path("runs") / run_id,
            "run_repository": object(),
            "hardware_connection_path": lambda self=None: snapshot,
        },
    )()


ASSEMBLY_CHECKS = (
    "app.gui_runtime._ensure_run_snapshots_are_intact",
    "app.gui_runtime._preflight_amplifier_inputs",
    "app.gui_runtime.ArchiveArtifactGenerator",
    "app.gui_runtime.ResultArchivalService",
)


class MeasurementRequestAssemblyTests(unittest.TestCase):
    def setUp(self):
        for target in ASSEMBLY_CHECKS:
            self.enterContext(patch(target))

    def test_runtime_factory_assembles_explicit_request(self):
        port = object()
        prepared = _contract_run()
        with patch("app.gui_runtime.connect_instruments", return_value=port), patch(
            "app.gui_runtime.CableLossUseCase", return_value=object()
        ) as measurement:
            create_cable_loss_measurement(prepared_run=prepared)

        request = measurement.call_args.args[0]
        self.assertIsInstance(request, CableLossMeasurementRequest)
        self.assertIs(request.measurement_port, port)
        self.assertIsInstance(request.safety_cleanup, SafetyCleanupAdapter)
        self.assertIs(request.safety_cleanup.instrument_control, port)
        self.assertEqual(request.run_id, "run-request")
        self.assertEqual(request.run_directory, Path("runs") / "run-request")
        self.assertIsNotNone(request.stage_recorder)
        self.assertEqual(request.stage_recorder.run_id, "run-request")
        self.assertIsInstance(request.input_reader, ResultInputReader)

    def test_runtime_factory_creates_port_when_call_does_not_inject_one(self):
        prepared = _contract_run()
        with patch("app.gui_runtime.connect_instruments", return_value=object()), patch(
            "app.gui_runtime.CableLossUseCase", return_value=object()
        ) as measurement:
            create_cable_loss_measurement(prepared_run=prepared)
        self.assertIsNotNone(measurement.call_args.args[0].measurement_port)

    def test_port_factory_failure_preserves_original_exception(self):
        prepared = _contract_run()
        with patch("app.gui_runtime.connect_instruments", side_effect=OSError("连接失败")):
            with self.assertRaisesRegex(OSError, "连接失败"):
                create_cable_loss_measurement(prepared_run=prepared)

    def test_request_carries_injected_runtime_dependencies(self):
        port = object()
        token = CancellationToken()
        sink = object()
        repository = object()
        prepared = _contract_run()
        with patch("app.gui_runtime.connect_instruments", return_value=port), patch(
            "app.gui_runtime.CableLossUseCase", return_value=object()
        ) as measurement:
            create_cable_loss_measurement(
                prepared_run=prepared,
                cancellation_token=token,
                event_sink=sink,
                result_repository=repository,
            )
        request = measurement.call_args.args[0]
        self.assertIs(request.cancellation_token, token)
        self.assertIs(request.event_sink, sink)
        self.assertIs(request.result_repository, repository)

    def test_explicit_input_reader_is_injected_only_into_request(self):
        port = object()
        reader = object()
        prepared = _contract_run()
        with patch("app.gui_runtime.connect_instruments", return_value=port), patch(
            "app.gui_runtime.CableLossUseCase", return_value=object()
        ) as measurement:
            create_cable_loss_measurement(
                prepared_run=prepared,
                input_reader=reader,
            )

        self.assertIs(measurement.call_args.args[0].input_reader, reader)
        self.assertNotIn("input_reader", measurement.call_args.kwargs)

    def test_run_contract_prepared_run_injects_stage_recorder(self):
        # 运行契约准备对象必须由能力完整的仓储提供，组合层才会执行快照校验并组装。
        repository = _VerifiedContractRepository(
            config_payload=_valid_domain_snapshot("run-contract"),
            hardware_payload={"instruments": {}},
        )
        prepared = SimpleNamespace(
            configuration=object(),
            context=SimpleNamespace(run_id="run-contract"),
            run_id="run-contract",
            run_directory=Path("runs") / "run-contract",
            run_repository=repository,
            hardware_config_path=Path("runs") / "run-contract" / "inputs" / "hardware_config.json",
            hardware_connection_path=lambda self=None: Path("runs") / "run-contract" / "inputs" / "hardware_config.json",
        )
        with patch("app.gui_runtime.connect_instruments", return_value=object()), patch(
            "app.gui_runtime.CableLossUseCase", return_value=object()
        ) as measurement:
            create_cable_loss_measurement(prepared_run=prepared)

        recorder = measurement.call_args.args[0].stage_recorder
        self.assertIsNotNone(recorder)
        self.assertEqual(recorder.run_id, "run-contract")
        # 运行契约运行同时装配自动归档服务。
        self.assertIsNotNone(measurement.call_args.args[0].archival_service)

    def test_request_without_a_stage_recorder_is_rejected(self):
        """D1：请求构造即要求运行记录器，没有记录器的测量不属于正式链路。"""
        with self.assertRaisesRegex(ValueError, "stage_recorder"):
            CableLossMeasurementRequest(
                configuration={},
                context=SimpleNamespace(run_id="run-request"),
                run_directory=Path("run-directory"),
                measurement_port=object(),
                stage_recorder=None,
            )

    def test_request_exposes_common_runtime_shape(self):
        configuration = SimpleNamespace(
            test_plan=SimpleNamespace(
                frequencies=(900.0, 1800.0),
                start_power=-20.0,
                stop_power=5.0,
                power_step=1.0,
            )
        )
        request = CableLossMeasurementRequest(
            configuration=configuration,
            context=SimpleNamespace(run_id="run-request"),
            run_directory=Path("run-directory"),
            measurement_port=object(),
            stage_recorder=RecordingStageRecorder("run-request"),
        )
        self.assertEqual(request.measurement_type, "cable_loss")
        self.assertEqual(request.frequency_range, (900.0, 1800.0))
        self.assertEqual(request.power_range, (-20.0, 5.0, 1.0))
        self.assertEqual(request.safety_options["owns_measurement_port"], False)
        with self.assertRaises(TypeError):
            request.safety_options["close_rf_on_cleanup"] = False

    def test_runtime_factory_records_owned_port_in_safety_options(self):
        prepared = _contract_run()
        with patch("app.gui_runtime.connect_instruments", return_value=object()), patch(
            "app.gui_runtime.CableLossUseCase", return_value=object()
        ) as measurement:
            create_cable_loss_measurement(prepared_run=prepared)
        self.assertTrue(measurement.call_args.args[0].safety_options["owns_measurement_port"])

    def test_result_dto_has_explicit_fields_without_mapping_view(self):
        result = DriverPowerMappingMeasurementResult.from_service_payload(
            {
                "raw_points": {
                    "900.0": [
                        {"source_power_dbm": -40.0, "driver_output_power_dbm": 10.0}
                    ]
                }
            },
            run_id="run-result",
        )
        self.assertIs(result.measurement_type, MeasurementType.DRIVER_POWER_MAPPING)
        self.assertIs(result.status, MeasurementStatus.COMPLETED)
        self.assertEqual(result.raw_points[0].frequency_ghz, "900.0")
        self.assertEqual(result.raw_points[0].source_power_dbm, -40.0)
        self.assertEqual(result.raw_points[0].driver_output_power_dbm, 10.0)
        self.assertEqual(result.raw_points[0].gain_db, 50.0)
        self.assertEqual(result.to_dict()["run_id"], "run-result")
        self.assertEqual(result.to_dict()["schema_version"], "2.0")
        with self.assertRaises(TypeError):
            result["power_mapping"]

    def test_result_dto_freezes_nested_values_and_validates_status(self):
        source = {
            "raw_points": {
                "900.0": [
                    {"source_power_dbm": -40.0, "driver_output_power_dbm": 1.0}
                ]
            }
        }
        result = DriverPowerMappingMeasurementResult.from_service_payload(
            source, run_id="run-result"
        )
        source["raw_points"]["900.0"][0]["driver_output_power_dbm"] = 2.0
        self.assertEqual(result.raw_points[0].driver_output_power_dbm, 1.0)
        with self.assertRaises(TypeError):
            result.configuration_snapshot["new"] = True
        with self.assertRaises(ValueError):
            MeasurementResult(
                measurement_type="driver_power_mapping",
                status=MeasurementStatus.FAILED,
                run_id="run-result",
            )
        with self.assertRaises(ValueError):
            MeasurementResult(
                measurement_type="driver_power_mapping",
                status="stopped",
                run_id="run-result",
            )

    def test_result_dto_records_structured_termination(self):
        result = MeasurementResult(
            measurement_type="amplifier",
            status=MeasurementStatus.CANCELLED,
            run_id="run-result",
            termination={"intent": "cancel", "reason": "任务已取消"},
        )
        self.assertEqual(result.termination["intent"], "cancel")
        self.assertEqual(result.to_dict()["termination"]["reason"], "任务已取消")
        emergency = MeasurementResult(
            measurement_type="amplifier",
            status=MeasurementStatus.EMERGENCY_STOPPED,
            run_id="run-emergency",
            termination={"intent": "emergency_stop", "reason": "过流保护"},
        )
        self.assertEqual(emergency.termination["intent"], "emergency_stop")

    def test_result_dto_keeps_explicit_references(self):
        result = MeasurementResult(
            measurement_type="amplifier",
            status=MeasurementStatus.COMPLETED,
            run_id="run-reference",
            raw_data_reference={"raw_data_path": "raw.csv"},
            result_reference={"archive_path": "archive.json"},
            errors=("warning-1", "warning-2"),
            cleanup_records=({"power_off": "ok"}, {"close": "ok"}),
        )
        self.assertEqual(result.raw_data_reference["raw_data_path"], "raw.csv")
        self.assertEqual(result.result_reference["archive_path"], "archive.json")
        self.assertEqual(result.errors, ("warning-1", "warning-2"))
        self.assertEqual(len(result.cleanup_records), 2)
        saved = result.with_saved_result(archive_path="new-archive.json")
        self.assertEqual(saved.result_reference["archive_path"], "new-archive.json")
        self.assertEqual(saved.raw_data_reference["raw_data_path"], "raw.csv")

    def test_service_status_alias_is_normalized_by_the_result_builder(self):
        waiting = CableLossMeasurementResult.from_service_payload(
            {"status": "waiting"}, run_id="run-result"
        )
        self.assertIs(waiting.status, MeasurementStatus.WAITING_FOR_CONTINUE)

    def test_specialized_request_rejects_mismatched_measurement_type(self):
        with self.assertRaises(ValueError):
            CableLossMeasurementRequest(
                configuration={},
                context=SimpleNamespace(run_id="run-request"),
                run_directory=Path("run-directory"),
                measurement_port=object(),
                stage_recorder=RecordingStageRecorder("run-request"),
                measurement_type="amplifier",
            )


class MeasurementRequestInputPathTests(unittest.TestCase):
    """步骤 13：请求显式表达校准输入来源，且不依赖运行身份。"""

    def _request(self, **overrides):
        arguments = {
            "configuration": {},
            "context": SimpleNamespace(run_id="run-request"),
            "run_directory": Path("runs") / "run-request",
            "measurement_port": object(),
            "stage_recorder": RecordingStageRecorder("run-request"),
        }
        arguments.update(overrides)
        return CableLossMeasurementRequest(**arguments)

    def test_input_paths_default_to_none_and_are_not_derived_from_run_id(self):
        request = self._request()
        self.assertIsNone(request.cable_loss_path)
        self.assertIsNone(request.driver_mapping_path)

    def test_input_paths_are_normalized_to_path_objects(self):
        cable_loss = Path("test_results") / "cable_loss" / "20260101T000000Z_abcd.json"
        request = self._request(
            cable_loss_path=f"  {cable_loss}  ",
            driver_mapping_path=str(Path("elsewhere") / "mapping.json"),
        )
        self.assertEqual(request.cable_loss_path, cable_loss)
        self.assertEqual(
            request.driver_mapping_path, Path("elsewhere") / "mapping.json"
        )
        self.assertIsInstance(request.cable_loss_path, Path)
        self.assertIsInstance(request.driver_mapping_path, Path)

    def test_empty_input_path_is_rejected_with_the_field_name(self):
        for value in ("", "   "):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "cable_loss_path"):
                    self._request(cable_loss_path=value)
                with self.assertRaisesRegex(ValueError, "driver_mapping_path"):
                    self._request(driver_mapping_path=value)
        with self.assertRaisesRegex(ValueError, "cable_loss_path"):
            self._request(cable_loss_path=Path(""))
        with self.assertRaisesRegex(ValueError, "driver_mapping_path"):
            self._request(driver_mapping_path=Path("/"))

    def test_non_path_input_is_rejected(self):
        for value in (123, object(), ["path"]):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "cable_loss_path"):
                    self._request(cable_loss_path=value)
                with self.assertRaisesRegex(ValueError, "driver_mapping_path"):
                    self._request(driver_mapping_path=value)

    def test_digests_default_to_none_and_require_their_path(self):
        request = self._request()
        self.assertIsNone(request.cable_loss_digest)
        self.assertIsNone(request.driver_mapping_digest)
        digest = StageResultDigest(sha256="a" * 64, size_bytes=10)
        with self.assertRaisesRegex(ValueError, "cable_loss_path"):
            self._request(cable_loss_digest=digest)
        with self.assertRaisesRegex(ValueError, "driver_mapping_path"):
            self._request(driver_mapping_digest=digest)

    def test_digests_are_kept_with_their_paths(self):
        cable = Path("test_results") / "cable_loss" / "20260101T000000Z_abcd.json"
        digest = StageResultDigest(sha256="a" * 64, size_bytes=10)
        request = self._request(cable_loss_path=cable, cable_loss_digest=digest)
        self.assertEqual(request.cable_loss_digest, digest)

    def test_digest_contract_rejects_invalid_facts(self):
        cases = (
            ("x", 1),
            ("a" * 63, 1),
            ("A" * 64, 1),
            ("a" * 64, -1),
            ("a" * 64, True),
            ("a" * 64, "10"),
        )
        for sha256, size_bytes in cases:
            with self.subTest(sha256=sha256, size_bytes=size_bytes):
                with self.assertRaises(ValueError):
                    StageResultDigest(sha256=sha256, size_bytes=size_bytes)


class DriverMappingRequestLossDataTests(unittest.TestCase):
    """组合入口预检读取的线损文档随请求交给用例，避免二次读取/来源漂移。"""

    def _request(self, **overrides):
        arguments = {
            "configuration": {},
            "context": SimpleNamespace(run_id="run-request"),
            "run_directory": Path("runs") / "run-request",
            "measurement_port": object(),
            "stage_recorder": RecordingStageRecorder("run-request"),
        }
        arguments.update(overrides)
        return DriverPowerMappingRequest(**arguments)

    def test_loss_data_defaults_to_none(self):
        self.assertIsNone(self._request().loss_data)

    def test_loss_data_accepts_the_preloaded_document(self):
        document = {"cable_losses": {"2.4": {"cable2": 1.0}}}
        self.assertIs(self._request(loss_data=document).loss_data, document)

    def test_loss_data_rejects_values_that_are_not_documents(self):
        for value in (123, object(), ["cable_losses"]):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "loss_data"):
                    self._request(loss_data=value)


class RunContractSnapshotCheckTests(unittest.TestCase):
    """连接仪器前按登记的硬件快照读取：这里不替换任何前置校验。"""

    def test_registered_hardware_snapshot_is_read_from_the_run_repository(self):
        repository = _VerifiedContractRepository(
            config_payload=_valid_domain_snapshot("run-contract"),
            hardware_payload={"instruments": {}},
        )
        prepared = SimpleNamespace(
            configuration=object(),
            context=SimpleNamespace(run_id="run-contract"),
            run_id="run-contract",
            run_directory=Path("runs") / "run-contract",
            run_repository=repository,
            hardware_config_path=Path("runs") / "run-contract" / "inputs" / "hardware_config.json",
            hardware_connection_path=lambda self=None: Path("runs") / "run-contract" / "inputs" / "hardware_config.json",
        )
        with patch("app.gui_runtime.connect_instruments", return_value=object()), patch(
            "app.gui_runtime.CableLossUseCase", return_value=object()
        ), patch("app.gui_runtime.ArchiveArtifactGenerator"), patch(
            "app.gui_runtime.ResultArchivalService"
        ):
            create_cable_loss_measurement(prepared_run=prepared)

        # 硬件快照通过统一入口按已登记 JSON 读取，而不是再次解析领域配置。
        self.assertEqual(repository.read_run_json_paths, [HARDWARE_CONFIG_INPUT_PATH])


if __name__ == "__main__":
    unittest.main()
