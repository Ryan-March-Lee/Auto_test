import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from application.ports.cancellation import CancellationToken, MeasurementCancelled
from application.dto import (
    AmplifierCalibrationInputs,
    AmplifierMeasurementInputs,
    AmplifierMeasurementRequest,
)
from application.measurements import AmplifierMeasurementUseCase
from application.measurements.amplifier_test import AMPLIFIER_RESULT_PATH
from application.dto.measurement_requests import StageResultDigest
from application.dto.measurement_results import measurement_result_filename
from application.ports.stage_artifacts import (
    StageArtifactReference,
    stage_artifact_filename,
)
from application.ports.stage_result_repository import (
    MeasurementStage,
    StageResultReference,
)
from application.run_stages import StageInputUnavailable, StageResultNotRecorded
from domain.configuration.document import RunConfiguration
from domain.configuration.mapping import RunResourceMapping
from domain.configuration.plan import TestPlan
from domain.measurement.values import CableLossTable, Decibels, Frequency, PowerDbm
from domain.run.models import STAGE_AMPLIFIER, ArtifactKind
from tests.contract_doubles import (
    MappingInputReader,
    RecordingStageRecorder,
    amplifier_inputs,
    loaded_stage_result,
)
from tests.fakes import safety_cleanup_for


class _Instrument:
    def __init__(self):
        self.measured = 0
        self.close_calls = 0

    def setup_dut_power(self): pass
    def power_on_sequence(self): pass
    def set_power(self, _power): pass
    def set_frequency(self, _frequency): pass
    def set_center_frequency(self, _frequency): pass
    def set_span(self, _span): pass
    def rf_output_on(self): pass
    def rf_output_off(self): pass
    def measure_power_with_average(self):
        self.measured += 1
        return 0.0
    def read_voltage(self, _name, _channel): return 10.0
    def read_current(self, _name, _channel): return 1.0
    def power_off_sequence(self): pass
    def setup_driver_amplifier_power(self): pass
    def power_on_driver(self): pass
    def power_off_driver(self): pass
    def main_amplifier_power_plan(self): return ()
    def power_on_main_amplifier(self, *, check_cancelled=None):
        if check_cancelled is not None:
            check_cancelled()
        return ()
    def verify_main_amplifier_power(self, *, check_cancelled=None):
        if check_cancelled is not None:
            check_cancelled()
    def power_off_main_amplifier(self, *, timeout_s=10.0): pass
    def close_all(self, close_rf=False):
        self.close_calls += 1
        return []


class _Repository:
    def __init__(self): self.calls = []
    def save(self, result, **kwargs):
        self.calls.append((result, kwargs))
        return SimpleNamespace(run_directory=Path("saved-run"))


CABLE_LOSSES = {
    "1.0": {"cable1": 0.0, "cable2": 0.0, "cable3": 0.0, "cable4": 0.0}
}
# 步骤 17：新测量链路只接受显式选择的阶段结果文件；用例替身默认给出一条
# 合法外观的阶段路径，具体阶段目录边界由真实仓库用例覆盖。
SELECTED_CABLE_LOSS = (
    Path("test_results") / "cable_loss" / "20260101T000000Z_abcd.json"
)


class _StageRepository:
    """阶段结果仓库替身：按阶段返回预置的已加载结果，记录加载与保存调用。"""

    def __init__(self, loaded=None):
        self.loaded = dict(loaded or {})
        self.loads = []
        self.saved = []

    def load(self, stage, path):
        self.loads.append((stage, Path(path)))
        if stage not in self.loaded:
            self.loaded[stage] = loaded_stage_result(
                stage, cable_losses=CABLE_LOSSES
            )
        return self.loaded[stage]

    def save(self, stage, result):
        target_stage = MeasurementStage(stage)
        reference = StageResultReference(
            stage=target_stage,
            measurement_id=result.measurement_id,
            path=(
                Path("test_results")
                / target_stage.value
                / measurement_result_filename(result.measurement_id)
            ),
            sha256="a" * 64,
            size_bytes=1,
        )
        self.saved.append((target_stage, result, reference))
        return reference


class _ArtifactStore:
    """阶段交付产物替身：按产物类型返回引用，可让指定类型抛错。"""

    def __init__(self, failing=(), error_type=OSError):
        self.failing = frozenset(failing)
        self.error_type = error_type
        self.calls = []

    def save(self, stage, measurement_id, kind, result):
        kind = ArtifactKind(kind)
        self.calls.append((stage, measurement_id, kind))
        if kind in self.failing:
            raise self.error_type(f"故意拒绝 {kind.value}")
        target_stage = MeasurementStage(stage)
        return StageArtifactReference(
            stage=target_stage,
            measurement_id=measurement_id,
            kind=kind,
            path=Path("test_results")
            / target_stage.value
            / stage_artifact_filename(measurement_id, kind),
            sha256="b" * 64,
            size_bytes=1,
        )


def _request(
    instrument,
    *,
    token=None,
    repository=None,
    recorder=None,
    reader=None,
    stage_repository=None,
    artifacts=None,
    cable_loss_path=SELECTED_CABLE_LOSS,
    cable_loss_digest=None,
    driver_mapping_path=None,
    driver_mapping_digest=None,
):
    configuration = {
        "test_frequencies": [1.0],
        "attenuator": {"type": "10dB"},
        "signal_source": {"start_power": -20, "stop_power": -20, "step": 1},
        "compression_point": {"type": "1dB"},
        "driver_mode": {"enabled": False},
        "power_supply_assignment": {"dut_amplifier": {"supplies": {}}},
        "dut_config": {"max_input_power": 100},
    }
    return AmplifierMeasurementRequest(
        configuration=configuration,
        context=SimpleNamespace(run_id="run-amplifier"),
        run_directory=Path("run-directory"),
        measurement_port=instrument,
        inputs=amplifier_inputs(),
        stage_recorder=recorder or RecordingStageRecorder("run-amplifier"),
        safety_cleanup=safety_cleanup_for(instrument),
        cancellation_token=token,
        result_repository=repository or _Repository(),
        input_reader=reader or MappingInputReader(cable_loss={"cable_losses": CABLE_LOSSES}),
        stage_result_repository=stage_repository or _StageRepository(),
        stage_artifact_repository=artifacts,
        cable_loss_path=cable_loss_path,
        cable_loss_digest=cable_loss_digest,
        driver_mapping_path=driver_mapping_path,
        driver_mapping_digest=driver_mapping_digest,
        safety_options={"owns_measurement_port": True},
    )


class AmplifierMeasurementUseCaseTests(unittest.TestCase):
    def test_split_run_configuration_is_converted_to_formal_inputs(self):
        configuration = RunConfiguration(
            test_plan=TestPlan(
                frequencies=[1.0],
                start_power=-20,
                stop_power=-20,
                power_step=1,
                power_reference="dut_input",
                compression_point="1dB",
                attenuator_value=10,
                max_input_power=100,
                drain_channel={"supply_id": "PS1", "channel": "CH2"},
                channel_settings=[
                    {
                        "supply_id": "PS1",
                        "channel": "CH2",
                        "voltage": 28,
                        "current": 1,
                        "voltage_protection": 30,
                        "current_protection": 2,
                        "unit_voltage": "V",
                        "unit_current": "A",
                    }
                ],
            ),
            run_mapping=RunResourceMapping(
                instruments={},
                dut_power_plan={
                    "power_sequence": [{"supply_id": "PS1", "channel": "CH2"}],
                    "inter_channel_delay_s": 0.0,
                },
            ),
        )
        request = _request(_Instrument())
        request = AmplifierMeasurementRequest(
            configuration=configuration,
            context=request.context,
            run_directory=request.run_directory,
            measurement_port=request.measurement_port,
            inputs=AmplifierMeasurementInputs.from_run_configuration(configuration),
            stage_recorder=request.stage_recorder,
            safety_cleanup=request.safety_cleanup,
            result_repository=request.result_repository,
            input_reader=request.input_reader,
            stage_result_repository=request.stage_result_repository,
            cable_loss_path=request.cable_loss_path,
        )

        use_case = AmplifierMeasurementUseCase(request, sleep_fn=lambda _: None)

        self.assertEqual(
            [item.ghz for item in use_case.inputs.frequencies], [1.0]
        )
        self.assertEqual(use_case.inputs.attenuator, Decibels.parse("10dB"))
        plan = use_case.inputs.power_scan_schedule.plans[0]
        self.assertEqual(plan.start, PowerDbm(-20))
        self.assertEqual(plan.stop, PowerDbm(-20))
        self.assertEqual(plan.step, Decibels(1))
        self.assertEqual(use_case.inputs.target_input_powers, (PowerDbm(-20),))
        self.assertEqual(
            use_case.inputs.dut_supplies(), {"PS1": ("CH2",)}
        )
        self.assertEqual(
            [route.token for route in use_case.inputs.dut_power_plan.power_sequence],
            ["PS1/CH2"],
        )
        self.assertEqual(
            use_case.inputs.drain_channel.routes[0].token, "PS1/CH2"
        )
        self.assertEqual(
            use_case.inputs.channel_settings[
                next(iter(use_case.inputs.channel_settings))
            ].current_a,
            1.0,
        )

    def test_calculate_actual_power_delegates_to_pure_function(self):
        instrument = _Instrument()
        use_case = AmplifierMeasurementUseCase(
            _request(instrument), sleep_fn=lambda _: None
        )

        with patch(
            "application.measurements.amplifier_test.measurement_calculations"
            ".compensate_amplifier_output_power",
            return_value=PowerDbm(123.4),
        ) as calculate:
            result = use_case.calculate_actual_power(1.0, -10.0)

        self.assertEqual(result, 123.4)
        calculate.assert_called_once_with(
            measured_power=PowerDbm(-10.0),
            frequency=Frequency.from_ghz(1.0),
            loss_table=CableLossTable.from_mapping(
                use_case.loss_data["cable_losses"], source="线损输入"
            ),
            attenuator_value=Decibels.parse("10dB"),
        )

    def test_preloaded_calibration_inputs_are_reused_without_reading_the_run(self):
        """组合入口预检过的校准输入随请求复用，不再二次读取运行目录。"""

        class _UnreadableReader:
            def read_cable_loss(self, path):
                raise AssertionError(f"不应再次读取线损: {path}")

            def read_driver_mapping(self, path):
                raise AssertionError(f"不应再次读取驱动映射: {path}")

        loss_data = {"cable_losses": CABLE_LOSSES}
        request = replace(
            _request(_Instrument(), reader=_UnreadableReader()),
            calibration_inputs=AmplifierCalibrationInputs(loss_data=loss_data),
        )

        use_case = AmplifierMeasurementUseCase(request, sleep_fn=lambda _: None)

        self.assertIs(use_case.loss_data, loss_data)
        self.assertIsNone(use_case.driver_mapping)

    def test_explicit_cable_loss_path_is_used_without_preloaded_inputs(self):
        """没有预检对象时，显式选择（含摘要）仍是校准输入的权威来源。"""
        reader = MappingInputReader(cable_loss={"cable_losses": CABLE_LOSSES})
        selected = Path("test_results") / "cable_loss" / "20260101T000000Z_abcd.json"
        digest = StageResultDigest(sha256="a" * 64, size_bytes=32)
        loaded = loaded_stage_result(
            MeasurementStage.CABLE_LOSS, sha256="a" * 64, size_bytes=32
        )
        stage_repository = _StageRepository(
            {MeasurementStage.CABLE_LOSS: loaded}
        )

        use_case = AmplifierMeasurementUseCase(
            _request(
                _Instrument(),
                reader=reader,
                stage_repository=stage_repository,
                cable_loss_path=selected,
                cable_loss_digest=digest,
            ),
            sleep_fn=lambda _: None,
        )

        self.assertEqual(use_case.loss_data, {"cable_losses": CABLE_LOSSES})
        self.assertIsNone(use_case.driver_mapping)
        self.assertEqual(
            stage_repository.loads,
            [(MeasurementStage.CABLE_LOSS, selected)],
        )
        self.assertEqual(reader.paths, [])
        self.assertEqual(reader.results, [("cable_loss", loaded.result)])

    def test_explicit_cable_loss_path_without_digest_still_uses_the_stage_repository(
        self,
    ):
        """省略选择时摘要只跳过内容比对，阶段契约仍由仓库完整校验。"""
        reader = MappingInputReader(cable_loss={"cable_losses": CABLE_LOSSES})
        stage_repository = _StageRepository()

        use_case = AmplifierMeasurementUseCase(
            _request(
                _Instrument(),
                reader=reader,
                stage_repository=stage_repository,
            ),
            sleep_fn=lambda _: None,
        )

        self.assertEqual(use_case.loss_data, {"cable_losses": CABLE_LOSSES})
        self.assertEqual(
            stage_repository.loads,
            [(MeasurementStage.CABLE_LOSS, SELECTED_CABLE_LOSS)],
        )
        self.assertEqual(reader.paths, [])
        self.assertEqual(len(reader.results), 1)

    def test_explicit_driver_mapping_path_is_used_without_preloaded_inputs(self):
        """没有预检对象时，显式选择的驱动映射同样是校准输入的权威来源。"""
        reader = MappingInputReader(
            cable_loss={"cable_losses": CABLE_LOSSES},
            driver_mapping={"1.0": {"-20.0": -20.0}},
        )
        selected = (
            Path("test_results")
            / "driver_mapping"
            / "20260102T000000Z_ef01.json"
        )
        digest = StageResultDigest(sha256="b" * 64, size_bytes=64)
        loaded = loaded_stage_result(
            MeasurementStage.DRIVER_MAPPING, sha256="b" * 64, size_bytes=64
        )
        stage_repository = _StageRepository(
            {MeasurementStage.DRIVER_MAPPING: loaded}
        )

        request = replace(
            _request(
                _Instrument(),
                reader=reader,
                stage_repository=stage_repository,
                driver_mapping_path=selected,
                driver_mapping_digest=digest,
            ),
            inputs=amplifier_inputs(driver_enabled=True),
        )

        use_case = AmplifierMeasurementUseCase(request, sleep_fn=lambda _: None)

        # 线损与映射都按各自阶段加载并核对摘要；映射结果直接转成正式输入。
        self.assertEqual(
            stage_repository.loads,
            [
                (MeasurementStage.CABLE_LOSS, SELECTED_CABLE_LOSS),
                (MeasurementStage.DRIVER_MAPPING, selected),
            ],
        )
        self.assertEqual(
            [
                (
                    point.frequency_ghz,
                    point.source_power_dbm,
                    point.driver_output_power_dbm,
                )
                for point in use_case.driver_mapping.raw_points
            ],
            [("1.0", -20.0, -20.0)],
        )
        self.assertEqual(reader.paths, [])
        self.assertEqual(
            [kind for kind, _result in reader.results],
            ["cable_loss", "driver_mapping"],
        )
        self.assertIs(reader.results[1][1], loaded.result)

    def test_replaced_explicit_driver_mapping_is_rejected_before_measurement(self):
        """显式驱动映射在选择后被替换时，构造阶段就失败，不消费被替换的内容。"""
        instrument = _Instrument()
        reader = MappingInputReader(
            cable_loss={"cable_losses": CABLE_LOSSES},
            driver_mapping={"1.0": {"-20.0": -20.0}},
        )
        selected = (
            Path("test_results")
            / "driver_mapping"
            / "20260102T000000Z_ef01.json"
        )
        digest = StageResultDigest(sha256="b" * 64, size_bytes=64)
        loaded = loaded_stage_result(
            MeasurementStage.DRIVER_MAPPING, sha256="c" * 64, size_bytes=64
        )
        stage_repository = _StageRepository(
            {MeasurementStage.DRIVER_MAPPING: loaded}
        )

        request = replace(
            _request(
                instrument,
                reader=reader,
                stage_repository=stage_repository,
                driver_mapping_path=selected,
                driver_mapping_digest=digest,
            ),
            inputs=amplifier_inputs(driver_enabled=True),
        )

        with self.assertRaisesRegex(StageInputUnavailable, "已被修改或替换"):
            AmplifierMeasurementUseCase(request, sleep_fn=lambda _: None)

        self.assertEqual(
            stage_repository.loads,
            [
                (MeasurementStage.CABLE_LOSS, SELECTED_CABLE_LOSS),
                (MeasurementStage.DRIVER_MAPPING, selected),
            ],
        )
        # 被替换的映射不会转成校准输入；线损仍按显式选择的阶段文件读取。
        self.assertEqual(
            [kind for kind, _result in reader.results], ["cable_loss"]
        )
        self.assertEqual(reader.paths, [])
        # 构造阶段的失败发生在任何仪器动作之前。
        self.assertEqual(instrument.measured, 0)
        self.assertEqual(instrument.close_calls, 0)

    def test_replaced_explicit_cable_loss_is_rejected_before_measurement(self):
        reader = MappingInputReader(cable_loss={"cable_losses": CABLE_LOSSES})
        selected = Path("test_results") / "cable_loss" / "20260101T000000Z_abcd.json"
        digest = StageResultDigest(sha256="a" * 64, size_bytes=32)
        loaded = loaded_stage_result(
            MeasurementStage.CABLE_LOSS, sha256="b" * 64, size_bytes=32
        )
        stage_repository = _StageRepository(
            {MeasurementStage.CABLE_LOSS: loaded}
        )

        with self.assertRaisesRegex(StageInputUnavailable, "已被修改或替换"):
            AmplifierMeasurementUseCase(
                _request(
                    _Instrument(),
                    reader=reader,
                    stage_repository=stage_repository,
                    cable_loss_path=selected,
                    cable_loss_digest=digest,
                ),
                sleep_fn=lambda _: None,
            )

        self.assertEqual(reader.paths, [])
        self.assertEqual(reader.results, [])

    def test_completes_and_saves_structured_result(self):
        instrument = _Instrument()
        recorder = RecordingStageRecorder("run-amplifier")
        stage_repository = _StageRepository()
        use_case = AmplifierMeasurementUseCase(
            _request(instrument, recorder=recorder, stage_repository=stage_repository),
            sleep_fn=lambda _: None,
        )

        result = use_case.measure_all_frequencies()

        self.assertEqual(result, use_case.last_result)
        self.assertEqual(
            use_case.measurement_results,
            {item.frequency_ghz: item for item in result.frequencies},
        )
        # 步骤 20：正式结果写入阶段目录，运行目录只登记引用与拆分审计文件。
        [(stage, saved_result, reference)] = stage_repository.saved
        self.assertIs(stage, MeasurementStage.AMPLIFIER)
        self.assertEqual(saved_result.measurement_id, result.measurement_id)
        self.assertEqual(
            recorder.result_paths(), {STAGE_AMPLIFIER: AMPLIFIER_RESULT_PATH}
        )
        self.assertEqual(recorder.completed_runs, 1)
        self.assertEqual(
            result.result_reference["archive_path"], str(reference.path)
        )
        self.assertEqual(use_case.last_stage_artifact_references, ())
        self.assertEqual(use_case.run_directory, Path("run-directory"))
        self.assertEqual(instrument.close_calls, 1)

    def test_stage_bookkeeping_failure_reports_the_saved_result(self):
        """阶段文件已提交后运行登记失败：保留结果并明确报告它的位置。"""

        class _FailingRecorder(RecordingStageRecorder):
            def complete_with_stage_result(self, *args, **kwargs):
                raise RuntimeError("manifest 不可写")

        stage_repository = _StageRepository()
        recorder = _FailingRecorder("run-amplifier")
        use_case = AmplifierMeasurementUseCase(
            _request(_Instrument(), recorder=recorder, stage_repository=stage_repository),
            sleep_fn=lambda _: None,
        )

        with self.assertRaises(StageResultNotRecorded) as caught:
            use_case.measure_all_frequencies()

        self.assertEqual(caught.exception.stage, MeasurementStage.AMPLIFIER)
        self.assertEqual(caught.exception.reference, stage_repository.saved[0][2])
        self.assertIn(str(stage_repository.saved[0][2].path), str(caught.exception))
        # 正式结果已提交：阶段仍记为失败，但结果文件没有被撤销或删除。
        self.assertEqual(len(stage_repository.saved), 1)
        self.assertEqual([stage for stage, _ in recorder.failed], [STAGE_AMPLIFIER])

    def test_run_completion_failure_keeps_the_stage_result(self):
        """阶段已登记、运行级完成写入失败时同样不能把测量报成“没有结果”。"""

        class _FailingCompleteRun(RecordingStageRecorder):
            def complete_run(self, *, now=None):
                raise RuntimeError("运行状态不可写")

        stage_repository = _StageRepository()
        recorder = _FailingCompleteRun("run-amplifier")
        use_case = AmplifierMeasurementUseCase(
            _request(_Instrument(), recorder=recorder, stage_repository=stage_repository),
            sleep_fn=lambda _: None,
        )

        with self.assertRaises(StageResultNotRecorded):
            use_case.measure_all_frequencies()

        self.assertEqual(len(stage_repository.saved), 1)
        self.assertEqual(len(recorder.stage_references), 1)
        # 阶段已登记完成，不能再把它改写成 failed。
        self.assertEqual(recorder.failed, [])

    def test_without_stage_repository_keeps_the_run_directory_contract(self):
        """未装配阶段结果仓库的旧兼容调用方仍把完整结果写进运行目录。"""
        recorder = RecordingStageRecorder("run-amplifier")
        request = replace(
            _request(_Instrument(), recorder=recorder),
            stage_result_repository=None,
            cable_loss_path=None,
            cable_loss_digest=None,
            calibration_inputs=AmplifierCalibrationInputs(
                loss_data={"cable_losses": CABLE_LOSSES}
            ),
        )
        use_case = AmplifierMeasurementUseCase(request, sleep_fn=lambda _: None)

        result = use_case.measure_all_frequencies()

        self.assertEqual(
            recorder.result_paths(), {STAGE_AMPLIFIER: AMPLIFIER_RESULT_PATH}
        )
        self.assertEqual(
            result.result_reference["archive_path"],
            str(Path("run-directory") / AMPLIFIER_RESULT_PATH),
        )
        self.assertIsNone(use_case.last_archival_outcome)
        self.assertEqual(use_case.last_stage_artifact_references, ())

    def test_artifact_failure_keeps_the_formal_result_and_tries_both_kinds(self):
        """S4.2：CSV 归档失败不影响正式结果与报告尝试；权威产物只经 manifest 归档。

        权威归档按 (CSV, REPORT) 顺序分别尝试：CSV 失败登记为 manifest ``failed`` 并记录
        WARNING，报告仍生成 ``completed``；正式结果 JSON 与阶段完成保持不变，且不再调用
        阶段目录 sidecar ``save``、不输出旧 sidecar 专属 ERROR 日志。
        """
        import tempfile

        from application.archival_service import ResultArchivalService
        from application.dto.archival import ArchivalStatus
        from application.dto.measurement_results import MeasurementStatus
        from application.ports.result_artifacts import ArtifactGenerationError
        from application.run_stages import RunStageRecorder
        from domain.run.models import ArtifactStatus, StageStatus
        from infrastructure.filesystem.paths import PathService
        from infrastructure.persistence.artifact_generator import ArchiveArtifactGenerator
        from infrastructure.persistence.run_repository import RunRepository
        from infrastructure.persistence.stage_result_repository import (
            FileStageResultRepository,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runs = RunRepository(root=root / "runs")
            run_id = "20261227T010203Z_amfail1"
            layout, _ = runs.create_run({"run_id": run_id}, run_id=run_id)
            stage_repo = FileStageResultRepository(paths=PathService(root))
            recorder = RunStageRecorder(runs, run_id, stage_results=stage_repo)
            recorder.skip("cable_loss")
            recorder.skip("driver_mapping")
            recorder.start(STAGE_AMPLIFIER)
            sidecar = _ArtifactStore(failing={ArtifactKind.CSV}, error_type=TypeError)

            real_gen = ArchiveArtifactGenerator(runs)

            class _FailingCsvGenerator:
                def __init__(self):
                    self.kinds = []

                def generate(self, gen_request):
                    self.kinds.append(gen_request.kind)
                    if gen_request.kind is ArtifactKind.CSV:
                        raise ArtifactGenerationError("模拟 CSV 写盘失败")
                    return real_gen.generate(gen_request)

            gen = _FailingCsvGenerator()
            base_req = _request(_Instrument(), stage_repository=stage_repo)
            request = replace(
                base_req,
                cable_loss_path=None,
                cable_loss_digest=None,
                calibration_inputs=AmplifierCalibrationInputs(
                    loss_data={"cable_losses": CABLE_LOSSES}
                ),
                context=SimpleNamespace(run_id=run_id),
                run_directory=layout.run_directory,
                stage_recorder=recorder,
                stage_artifact_repository=sidecar,
                archival_service=ResultArchivalService(runs=runs, generator=gen),
            )
            use_case = AmplifierMeasurementUseCase(request, sleep_fn=lambda _: None)

            with self.assertLogs(
                "pa_auto_test.application.archival_service", level="WARNING"
            ):
                result = use_case.measure_all_frequencies()

            self.assertIs(result, use_case.last_result)
            self.assertIs(result.status, MeasurementStatus.COMPLETED)
            outcome = use_case.last_archival_outcome
            self.assertIsNotNone(outcome)
            self.assertIs(outcome.archive_status, ArchivalStatus.PARTIAL)
            self.assertIs(outcome.csv.status, ArtifactStatus.FAILED)
            self.assertIn("模拟 CSV 写盘失败", outcome.csv.reason)
            self.assertIs(outcome.report.status, ArtifactStatus.COMPLETED)
            self.assertEqual(outcome.report.path, "artifacts/amplifier_report.html")
            self.assertEqual(gen.kinds, [ArtifactKind.CSV, ArtifactKind.REPORT])
            self.assertTrue(
                (layout.run_directory / "artifacts" / "amplifier_report.html").is_file()
            )
            self.assertFalse(
                (layout.run_directory / "artifacts" / "amplifier.csv").exists()
            )

            manifest = runs.load_manifest(run_id)
            self.assertIs(manifest.stage(STAGE_AMPLIFIER).status, StageStatus.COMPLETED)
            self.assertEqual(
                manifest.stage(STAGE_AMPLIFIER).result, AMPLIFIER_RESULT_PATH
            )
            self.assertEqual(
                {r.kind: r.status for r in manifest.artifacts},
                {
                    ArtifactKind.CSV: ArtifactStatus.FAILED,
                    ArtifactKind.REPORT: ArtifactStatus.COMPLETED,
                },
            )
            self.assertEqual(sidecar.calls, [])
            self.assertEqual(use_case.last_stage_artifact_references, ())
            stage_files = sorted(
                item.name
                for item in (root / "test_results" / "amplifier").iterdir()
                if item.is_file()
            )
            self.assertEqual(stage_files, [f"{result.measurement_id}.json"])

    def test_measurement_port_is_required_before_input_loading(self):
        request = _request(None)
        with self.assertRaisesRegex(ValueError, "注入 measurement_port"):
            AmplifierMeasurementUseCase(request)

    def test_cancelled_request_is_cleaned_by_service(self):
        instrument = _Instrument()
        token = CancellationToken()
        token.request_stop(reason="test")
        use_case = AmplifierMeasurementUseCase(
            _request(instrument, token=token), sleep_fn=lambda _: None
        )

        with self.assertRaises(MeasurementCancelled):
            use_case.measure_all_frequencies()

        self.assertEqual(instrument.measured, 0)

    def test_stop_saves_only_frequencies_that_finished_the_sweep(self):
        token = CancellationToken()

        class _StoppingInstrument(_Instrument):
            def measure_power_with_average(self):
                value = super().measure_power_with_average()
                if self.measured == 1:
                    token.request_stop(reason="用户停止")
                return value

        inputs = replace(
            amplifier_inputs(),
            frequencies=(Frequency.from_ghz(1.0), Frequency.from_ghz(2.0)),
        )
        losses = {
            "1.0": {"cable1": 0.0, "cable2": 0.0, "cable3": 0.0, "cable4": 0.0},
            "2.0": {"cable1": 0.0, "cable2": 0.0, "cable3": 0.0, "cable4": 0.0},
        }
        recorder = RecordingStageRecorder("run-amplifier")
        request = replace(
            _request(
                _StoppingInstrument(),
                token=token,
                recorder=recorder,
                reader=MappingInputReader(cable_loss={"cable_losses": losses}),
            ),
            inputs=inputs,
        )
        use_case = AmplifierMeasurementUseCase(request, sleep_fn=lambda _: None)

        with self.assertRaises(MeasurementCancelled):
            use_case.measure_all_frequencies()

        self.assertEqual(len(recorder.partials), 1)
        stage, payload, path = recorder.partials[0]
        self.assertEqual(stage, STAGE_AMPLIFIER)
        self.assertEqual(path, "results/amplifier_partial.json")
        self.assertEqual(payload["status"], "cancelled")
        self.assertEqual(set(payload["results"]), {"1.0"})
        self.assertEqual(use_case.last_partial_result.status.value, "cancelled")
        self.assertEqual(len(use_case.last_partial_result.frequencies), 1)
        self.assertIn((STAGE_AMPLIFIER, "用户停止"), recorder.cancelled)

    def test_unexpected_partial_save_failure_still_cancels_the_stage(self):
        """部分结果保存抛出意外异常时，阶段仍必须落到 cancelled，不能停在 running。"""
        token = CancellationToken()

        class _FailingPartialRecorder(RecordingStageRecorder):
            def save_partial(self, *args, **kwargs):
                raise RuntimeError("partial registry down")

        class _StoppingInstrument(_Instrument):
            def measure_power_with_average(self):
                value = super().measure_power_with_average()
                if self.measured == 1:
                    token.request_stop(reason="用户停止")
                return value

        inputs = replace(
            amplifier_inputs(),
            frequencies=(Frequency.from_ghz(1.0), Frequency.from_ghz(2.0)),
        )
        losses = {
            "1.0": {"cable1": 0.0, "cable2": 0.0, "cable3": 0.0, "cable4": 0.0},
            "2.0": {"cable1": 0.0, "cable2": 0.0, "cable3": 0.0, "cable4": 0.0},
        }
        recorder = _FailingPartialRecorder("run-amplifier")
        request = replace(
            _request(
                _StoppingInstrument(),
                token=token,
                recorder=recorder,
                reader=MappingInputReader(cable_loss={"cable_losses": losses}),
            ),
            inputs=inputs,
        )
        use_case = AmplifierMeasurementUseCase(request, sleep_fn=lambda _: None)

        with self.assertRaises(MeasurementCancelled) as raised:
            use_case.measure_all_frequencies()
        self.assertIsInstance(raised.exception.partial_result_error, RuntimeError)
        self.assertTrue(any("部分结果保存失败" in reason for _stage, reason in use_case.stage_recorder.cancelled))

        self.assertTrue(recorder.cancelled[0][1].startswith("用户停止\n部分结果保存失败"))
        self.assertEqual(recorder.failed, [])
        self.assertIsNone(use_case.last_partial_result)


if __name__ == "__main__":
    unittest.main()


class AmplifierProtectionPublicationBoundaryTests(unittest.TestCase):
    """S2.4：用例层在保护触发时禁止正式保存、完成记账、产物生成与归档。"""

    def _legacy_protection_use_case(self):
        from application.measurements.amplifier_scan_plan import AmplifierScanPoint
        from domain.measurement.values import PowerDbm

        instrument = _Instrument()
        # 无驱动模式 dut_input = dut_target；令目标点本身越限以触发真实保护。
        inputs = amplifier_inputs(
            frequency_ghz=1.0,
            start_power_dbm=0.0,
            stop_power_dbm=10.0,
            step_db=10.0,
            max_input_power_dbm=5.0,
            supplies=(("PS1", "CH2"),),
            drain=("PS1", "CH2"),
        )
        recorder = RecordingStageRecorder("run-amplifier")
        stage_repo = _StageRepository()
        artifacts = _ArtifactStore()
        repo = _Repository()
        request = _request(
            instrument,
            recorder=recorder,
            stage_repository=stage_repo,
            artifacts=artifacts,
            repository=repo,
        )
        request = replace(request, inputs=inputs)
        use_case = AmplifierMeasurementUseCase(request, sleep_fn=lambda _: None)
        return use_case, instrument, recorder, stage_repo, artifacts, repo

    def test_legacy_protection_raises_protection_error_and_never_saves_or_archives(self):
        from application.measurements.amplifier_service import AmplifierProtectionError
        from application.measurements.amplifier_scan_plan import AmplifierScanPoint
        from domain.measurement.values import PowerDbm

        use_case, instrument, recorder, stage_repo, artifacts, repo = self._legacy_protection_use_case()
        custom_points = (
            AmplifierScanPoint(PowerDbm(-20.0), PowerDbm(-20.0), None),
            AmplifierScanPoint(PowerDbm(20.0), PowerDbm(20.0), None),
        )
        use_case.inputs = replace(
            use_case.inputs,
            max_dut_input_power=PowerDbm(10.0),
        )
        use_case._service.inputs = use_case.inputs
        patched_plans = {
            frequency: custom_points for frequency in use_case.inputs.frequencies
        }
        with patch(
            "application.measurements.amplifier_service.plan_amplifier_run_points",
            return_value=patched_plans,
        ):
            with self.assertRaises(AmplifierProtectionError):
                use_case.measure_all_frequencies()
        self.assertEqual(instrument.measured, 1, "触发保护的第二个点不得执行采样")
        self.assertEqual(stage_repo.saved, [])
        self.assertEqual(artifacts.calls, [])
        self.assertEqual(recorder.completed, [])
        self.assertEqual(recorder.stage_references, [])
        self.assertEqual(recorder.completed_runs, 0)
        self.assertEqual(repo.calls, [], "保护结果绝不写入 legacy result_repository")
        self.assertEqual(len(recorder.failed), 1)
        self.assertTrue(use_case.last_cleanup_record is not None)
        self.assertGreater(instrument.close_calls, 0)

    def test_legacy_protection_after_valid_prefix_does_not_calculate_protected_sweep(self):
        from application.measurements.amplifier_service import AmplifierProtectionError
        from application.measurements.amplifier_scan_plan import AmplifierScanPoint
        from domain.measurement.values import PowerDbm
        import domain.measurement.calculations as dc
        from unittest.mock import patch as _patch

        inputs = amplifier_inputs(
            frequency_ghz=1.0,
            start_power_dbm=-20.0,
            stop_power_dbm=-10.0,
            step_db=5.0,
            max_input_power_dbm=10.0,
            supplies=(("PS1", "CH2"),),
            drain=("PS1", "CH2"),
        )
        # 把第 3 个点的 driver_output（dut_input）抬到 50 dBm 触发保护，前 2 点正常采样。
        custom_points = (
            AmplifierScanPoint(PowerDbm(-20.0), PowerDbm(-20.0), None),
            AmplifierScanPoint(PowerDbm(-15.0), PowerDbm(-15.0), None),
            AmplifierScanPoint(PowerDbm(-10.0), PowerDbm(-10.0), PowerDbm(50.0)),
        )
        instrument = _Instrument()
        use_case, recorder, stage_repo, artifacts = None, None, None, None
        recorder = RecordingStageRecorder("run-amplifier")
        stage_repo = _StageRepository()
        artifacts = _ArtifactStore()
        repo = _Repository()
        request = replace(
            _request(instrument, recorder=recorder, stage_repository=stage_repo, artifacts=artifacts, repository=repo),
            inputs=inputs,
        )
        use_case = AmplifierMeasurementUseCase(request, sleep_fn=lambda _: None)
        patched_plans = {frequency: custom_points for frequency in inputs.frequencies}
        with _patch(
            "application.measurements.amplifier_service.plan_amplifier_run_points",
            return_value=patched_plans,
        ), _patch.object(
            dc, "calculate_compression_result", wraps=dc.calculate_compression_result
        ) as calc_spy:
            with self.assertRaises(AmplifierProtectionError):
                use_case.measure_all_frequencies()
        self.assertEqual(calc_spy.call_count, 0, "已有 2 点有效采样但触发保护时也不得调用压缩计算")
        self.assertEqual(stage_repo.saved, [])
        self.assertEqual(artifacts.calls, [])
        self.assertEqual(repo.calls, [])
        self.assertEqual(recorder.completed_runs, 0)


class S41AmplifierFormalPublishUseCaseTests(unittest.TestCase):
    """S4.1 主功放用例续测正式发布：唯一正文、无 not_applicable、不写 DELIVERED。"""

    def setUp(self):
        import tempfile

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.run_id = "20261227T050203Z_ucamp0001"

    def _env(self, *, provide_stage_repo=True):
        from infrastructure.filesystem.paths import PathService
        from infrastructure.persistence.run_repository import RunRepository
        from infrastructure.persistence.stage_result_repository import FileStageResultRepository
        from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore
        from application.run_stages import RunStageRecorder
        from application.dto import CableLossMeasurementResult

        runs_repo = RunRepository(self.root / "runs")
        layout, _ = runs_repo.create_run({"run_id": self.run_id}, run_id=self.run_id)
        store = SqliteResumeStore(layout.resume_store_path, create_schema=True, journal_mode="WAL")
        stage_repo = FileStageResultRepository(paths=PathService(self.root)) if provide_stage_repo else None
        recorder = RunStageRecorder(runs_repo, self.run_id, stage_results=stage_repo)
        cl_res = CableLossMeasurementResult.from_service_payload(
            {"cable_losses": {"1.0": {"cable1": 0.0, "cable2": 0.0, "cable3": 0.0, "cable4": 0.0, "total_path1": 0.0, "total_path2": 0.0}}},
            run_id=self.run_id, measurement_id="20261227T010000Z_cable002",
        )
        cl_ref = FileStageResultRepository(paths=PathService(self.root)).save(MeasurementStage.CABLE_LOSS, cl_res)
        return store, stage_repo, runs_repo, recorder, layout, cl_ref.path

    def _make_grid_and_task(self, store, *, commit_point=True):
        from application.measurements.amplifier_service import planned_amplifier_grid
        from application.dto.resume import CreateResumeTaskRequest, FrozenDocument, FrozenDocumentKind
        from domain.resume.models import (
            CommittedPoint, CompletionMarkers, LogicalPointIdentity,
            ScanRound, ScanRoundStatus, StageTaskIdentity,
        )

        inputs = amplifier_inputs(frequency_ghz=1.0, start_power_dbm=-20.0, stop_power_dbm=-20.0)
        sid = f"{self.run_id}:amplifier"
        grid = planned_amplifier_grid(inputs, sid)
        store.create_task(CreateResumeTaskRequest(
            identity=StageTaskIdentity.create(self.run_id, "amplifier"), grid=grid,
            created_at="2026-12-27T01:02:03Z",
            frozen_documents=(FrozenDocument(
                stage_task_id=sid, kind=FrozenDocumentKind.CONFIG, schema_version="stage-config/1.0",
                body=b'{"run_config": {}}',
            ),),
        ))
        if commit_point:
            p = float(grid.power_points_dbm[0])
            vals = {
                "target_input_power_dbm": p, "input_power_dut_dbm": p, "sg_power_dbm": p,
                "output_power_dut_dbm": p + 20.0, "gain_db": 20.0, "dc_power_w": 28.0, "efficiency_percent": 50.0,
                "voltages": {"PS1_CH2": 28.0}, "currents": {"PS1_CH2": 1.0},
                "compression_db": 0.0, "compression_reached": True,
            }
            store.commit_point(
                sid,
                CommittedPoint(
                    point=LogicalPointIdentity(
                        stage_task_id=sid, measurement_type="amplifier", scan_round=1,
                        frequency_ghz=1.0, power_dbm=p, kind="target",
                    ),
                    values=vals, valid=True, complete=True,
                ),
                markers=CompletionMarkers(stage_task_id=sid, scan_round=1, completed_frequencies=(1.0,)),
                scan_round=ScanRound(
                    stage_task_id=sid, scan_round=1, status=ScanRoundStatus.COMPLETED,
                    started_at="2026-12-27T01:02:03Z", ended_at="2026-12-27T01:05:00Z",
                ),
            )
        return sid, grid, inputs

    def _use_case(self, store, stage_repo, recorder, layout, cable_loss_path, grid, inputs):
        from application.resume.checkpoint import PointCommitAdapter

        sid = grid.stage_task_id
        req = replace(
            _request(
                _Instrument(), stage_repository=stage_repo,
                recorder=recorder, cable_loss_path=cable_loss_path,
            ),
            context=SimpleNamespace(run_id=self.run_id),
            run_directory=layout.run_directory,
            inputs=inputs,
        )
        return AmplifierMeasurementUseCase(
            req, sleep_fn=lambda _: None,
            checkpoint=PointCommitAdapter(store, stage_task_id=sid),
            resume_store=store, stage_task_id=sid, grid=grid,
        )

    def test_resume_amplifier_run_publishes_single_formal_result_without_artifacts(self):
        from domain.resume.models import TaskDeliveryStatus
        from domain.run.models import RunStatus, StageStatus
        from application.dto import measurement_result_from_document
        import hashlib
        import json

        store, stage_repo, runs_repo, recorder, layout, cable_loss_path = self._env()
        sid, grid, inputs = self._make_grid_and_task(store)
        use_case = self._use_case(store, stage_repo, recorder, layout, cable_loss_path, grid, inputs)

        result = use_case.measure_all_frequencies()

        self.assertEqual(result.status.value, "completed")
        formal_dir = self.root / "test_results" / "amplifier"
        formal_files = [p for p in formal_dir.iterdir() if p.is_file()]
        self.assertEqual(len(formal_files), 1)
        self.assertEqual(formal_files[0].name, f"{result.measurement_id}.json")
        self.assertEqual(Path(result.result_reference["archive_path"]), formal_files[0])
        self.assertEqual(len(stage_repo.list_results("amplifier")), 1)

        manifest = runs_repo.load_manifest(self.run_id)
        self.assertEqual(manifest.stage("amplifier").status, StageStatus.COMPLETED)
        self.assertEqual(manifest.artifacts, (), "主功放首次发布不写 not_applicable 或 CSV/报告")
        # 本测试线损与驱放阶段仍 pending，RunStatus 不得被强行标成 COMPLETED；SQLite 交付态也不写 DELIVERED。
        self.assertNotEqual(manifest.status, RunStatus.COMPLETED)
        self.assertNotEqual(store.read_summary(sid).delivery_status, TaskDeliveryStatus.DELIVERED)
        # 运行目录只有指针引用文档（不含结果正文副本），正文唯一在阶段目录
        run_results = list((layout.run_directory / "results").iterdir())
        self.assertEqual([p.name for p in run_results], ["amplifier_measurement.json"])
        pointer_doc = json.loads(run_results[0].read_text(encoding="utf-8"))
        self.assertEqual(Path(pointer_doc["path"]), formal_files[0])
        self.assertEqual(pointer_doc["measurement_id"], result.measurement_id)
        self.assertEqual(pointer_doc["sha256"], hashlib.sha256(formal_files[0].read_bytes()).hexdigest())
        self.assertNotIn("frequency_results", pointer_doc)

        intents = store.read_publish_intents(sid)
        self.assertEqual(len(intents), 1)
        intent = intents[0]
        self.assertEqual(intent["status"], "registered")
        self.assertEqual(intent["schema_version"], "1.0")
        for col in (
            "measurement_id", "result_path", "staging_path", "planned_sha256",
            "size_bytes", "source_rounds", "source_rounds_digest", "points_digest",
        ):
            self.assertIsNotNone(intent[col], col)
        self.assertEqual(intent["result_path"], f"test_results/amplifier/{result.measurement_id}.json")
        body = formal_files[0].read_bytes()
        self.assertEqual(intent["planned_sha256"], hashlib.sha256(body).hexdigest())
        self.assertEqual(intent["size_bytes"], len(body))
        dto = measurement_result_from_document(json.loads(body.decode("utf-8")))
        self.assertEqual(dto.measurement_id, result.measurement_id)
        self.assertEqual(dto.run_id, self.run_id)
        self.assertEqual(store.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH)

    def test_resume_without_stage_repository_refuses_run_directory_fallback(self):
        from application.errors import MeasurementError
        from domain.resume.models import TaskDeliveryStatus

        store, _unused, runs_repo, recorder, layout, cable_loss_path = self._env(provide_stage_repo=False)
        sid, grid, inputs = self._make_grid_and_task(store)
        use_case = self._use_case(store, None, recorder, layout, cable_loss_path, grid, inputs)
        use_case.stage_result_repository = None

        from application.dto import AmplifierMeasurementResult

        dto = AmplifierMeasurementResult.from_service_payload(
            {"status": "completed", "results": {}}, run_id=self.run_id,
        )
        with self.assertRaises(MeasurementError):
            use_case._save(dto)
        self.assertEqual(store.read_publish_intents(sid), ())
        self.assertEqual(store.read_summary(sid).delivery_status, TaskDeliveryStatus.MEASURING)
        self.assertFalse(list((layout.run_directory / "results").glob("*.json")))

    def test_measuring_all_points_and_active_protection_rejected_without_publish(self):
        from application.errors import MeasurementError
        from domain.resume.models import ProtectionRecord, TaskDeliveryStatus
        from application.resume.formal_result_builder import build_formal_result
        from application.dto import measurement_result_from_document

        store, stage_repo, runs_repo, recorder, layout, cable_loss_path = self._env()
        sid, grid, inputs = self._make_grid_and_task(store)
        use_case = self._use_case(store, stage_repo, recorder, layout, cable_loss_path, grid, inputs)

        # 点齐但仍为 MEASURING：_save 拒绝，不写 intent/正式文件/部分结果
        snap = store.read_formal_publish_snapshot(sid)
        dto = measurement_result_from_document(build_formal_result(snap).document)
        with self.assertRaises((ValueError, MeasurementError)):
            use_case._save(dto)
        self.assertEqual(store.read_publish_intents(sid), ())
        self.assertEqual(store.read_summary(sid).delivery_status, TaskDeliveryStatus.MEASURING)
        self.assertEqual(stage_repo.list_results("amplifier"), ())

        # 激活保护同样拒绝发布，且无 partial/正式文件落入 amplifier 目录
        from domain.resume.models import LogicalPointIdentity

        point = LogicalPointIdentity(
            stage_task_id=sid, measurement_type="amplifier", scan_round=1,
            frequency_ghz=1.0, power_dbm=float(grid.power_points_dbm[0]), kind="target",
        )
        store.save_protection(
            sid,
            ProtectionRecord(
                stage_task_id=sid, triggered=True, active=True,
                trigger_reason="过功率保护", triggered_round=1, triggered_point=point,
            ),
        )
        with self.assertRaises((ValueError, MeasurementError)):
            use_case._save(dto)
        self.assertEqual(store.read_publish_intents(sid), ())
        self.assertEqual(stage_repo.list_results("amplifier"), ())
        self.assertFalse((self.root / "test_results" / "amplifier").exists() and any(
            p.is_file() for p in (self.root / "test_results" / "amplifier").rglob("*")
        ))
