"""步骤 7 测试：线损正式结果写入独立阶段目录。

覆盖验收标准：

- 正式结果落在 ``test_results/cable_loss/<measurement_id>.json``，带测量身份；
- 运行目录只登记引用，不保存同一正式结果的副本；
- 失败、取消和部分完成不会生成 ``completed`` 阶段结果文件；
- 重复测量产生多个结果文件，不覆盖旧结果；
- 旧运行目录中的完整结果文档仍可按原路径读取（只读兼容）。
"""

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from application.ports.cancellation import CancellationToken, MeasurementCancelled
from app.gui_runtime import create_cable_loss_measurement, prepare_configuration
from application.dto import (
    CableLossMeasurementRequest,
    measurement_result_from_document,
    validate_generated_measurement_id,
)
from application.measurements import CableLossUseCase
from application.ports.gui_data_service import RESULT_SOURCE_STAGE
from application.ports.stage_result_repository import MeasurementStage, StageResultReference
from application.ports.terminal_accounting import TerminalRecoveryConflict
from application.run_stages import (
    STAGE_RESULT_REFERENCE_SCHEMA,
    RunStageRecorder,
    StageInputUnavailable,
    StageResultNotRecorded,
)
from domain.run.models import (
    CABLE_LOSS_INPUT_PATH,
    RunStatus,
    StageStatus,
)
from infrastructure.filesystem.paths import PathService
from infrastructure.gui_data_service import ResultQueryAdapter
from infrastructure.persistence.result_repository import FileMeasurementResultRepository
from infrastructure.persistence.run_history_repository import FileRunHistoryRepository
from infrastructure.persistence.run_repository import RunRepository
from infrastructure.persistence.stage_result_repository import FileStageResultRepository
from application.configuration_authoring import author_official_configuration
from tests.fakes import safety_cleanup_for


RUN_ID = "20261022T153000Z_a1b2c3d4"
OTHER_RUN_ID = "20261022T160000Z_b2c3d4e5"
CREATED_AT = datetime(2026, 10, 22, 15, 30, tzinfo=timezone.utc)


def _fully_valid_gui_config() -> dict:
    """完整有效的 GUI 组合配置（驱动模式关闭，DUT 通道已确认接线）。"""
    return author_official_configuration({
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


class _Instrument:
    """最小仪器替身：可让路径2测量注入失败。"""

    def __init__(self, *, fail=False):
        self.measured = 0
        self.fail = fail
        self.close_calls = 0

    def set_frequency(self, _frequency): pass
    def set_power(self, _power): pass
    def rf_output_on(self): pass
    def set_center_frequency(self, _frequency): pass
    def set_span(self, _span): pass
    def rf_output_off(self): pass

    def measure_power_with_average(self):
        if self.fail:
            raise RuntimeError("measurement failed")
        self.measured += 1
        return -10.0

    def close_all(self, close_rf=False):
        self.close_calls += 1
        return []


class _FailingCommitRepository:
    """把线损阶段提交为 completed 时的 manifest 写入注入失败。"""

    def __init__(self, repository):
        self.repository = repository

    def __getattr__(self, name):
        return getattr(self.repository, name)

    def mutate_manifest(self, run_id, mutation, *, operation, now=None, **kwargs):
        if operation.startswith("complete:"):
            raise OSError("manifest commit failed")
        return self.repository.mutate_manifest(
            run_id, mutation, operation=operation, now=now, **kwargs
        )

    def commit_stage_files(self, run_id, stage, files, **kwargs):
        with patch(
            "infrastructure.persistence.run_repository.save_run_manifest",
            side_effect=OSError("manifest commit failed"),
        ):
            return self.repository.commit_stage_files(run_id, stage, files, **kwargs)

    def update_manifest(self, run_id, manifest, *, now=None, **kwargs):
        return self.repository.update_manifest(run_id, manifest, now=now, **kwargs)


class _UnwritableResultRepository:
    """正式运行只写运行目录结果；该对象不提供任何结果写入能力。"""


class CableLossRunStageTests(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.base = Path(self._temporary.name)
        self.paths = PathService(self.base)
        self.repository = RunRepository(self.base / "runs")
        self.result_repository = FileMeasurementResultRepository(
            results_directory=self.base / "test_results"
        )
        self.stage_repository = FileStageResultRepository(paths=self.paths)

    def _create_run(self, run_id=RUN_ID):
        layout, _manifest = self.repository.create_run(
            {"run_id": run_id}, run_id=run_id, now=CREATED_AT
        )
        return layout

    def _request(self, run_id=RUN_ID, *, instrument=None, token=None):
        layout = self._create_run(run_id)
        recorder = RunStageRecorder(
            self.repository, run_id, stage_results=self.stage_repository
        )
        instrument = instrument or _Instrument()
        return CableLossMeasurementRequest(
            configuration={"test_frequencies": [1.0], "attenuator": {"type": "10dB"}},
            context=_Context(run_id),
            run_directory=layout.run_directory,
            measurement_port=instrument,
            safety_cleanup=safety_cleanup_for(instrument),
            result_repository=self.result_repository,
            stage_result_repository=self.stage_repository,
            stage_recorder=recorder,
            cancellation_token=token,
            safety_options={"owns_measurement_port": True},
        )

    def _stage_result_files(self):
        directory = self.paths.cable_loss_results_dir
        if not directory.is_dir():
            return []
        return sorted(path.name for path in directory.iterdir())

    def _stage_result_path(self, measurement_id):
        return self.paths.cable_loss_results_dir / f"{measurement_id}.json"

    def test_completed_result_belongs_to_the_stage_directory(self):
        request = self._request()
        use_case = CableLossUseCase(request, sleep_fn=lambda _: None)

        use_case.measure_all_frequencies()
        manifest = self.repository.load_manifest(RUN_ID)
        self.assertEqual(manifest.stage("cable_loss").status, StageStatus.RUNNING)
        self.assertEqual(self._stage_result_files(), [])
        self.assertFalse((self.base / "runs" / RUN_ID / CABLE_LOSS_INPUT_PATH).exists())

        result = use_case.continue_to_step2()

        identity = validate_generated_measurement_id(result.measurement_id)
        stage_path = self._stage_result_path(identity)
        self.assertTrue(stage_path.is_file())
        document = json.loads(stage_path.read_text(encoding="utf-8"))
        self.assertEqual(document["run_id"], RUN_ID)
        self.assertEqual(document["measurement_id"], identity)
        self.assertIn("cable_losses", document)
        parsed = measurement_result_from_document(document)
        self.assertEqual(parsed.measurement_id, identity)
        self.assertIs(parsed.measurement_type, MeasurementStage.CABLE_LOSS.measurement_type)

        manifest = self.repository.load_manifest(RUN_ID)
        self.assertEqual(manifest.status, RunStatus.RUNNING)
        stage = manifest.stage("cable_loss")
        self.assertEqual(stage.status, StageStatus.COMPLETED)
        self.assertEqual(stage.result, CABLE_LOSS_INPUT_PATH)

        # 运行目录只有引用文档：路径、身份与摘要指向阶段目录文件，不含结果正文。
        reference_path = self.base / "runs" / RUN_ID / CABLE_LOSS_INPUT_PATH
        self.assertTrue(reference_path.is_file())
        pointer = json.loads(reference_path.read_text(encoding="utf-8"))
        self.assertEqual(pointer["schema"], STAGE_RESULT_REFERENCE_SCHEMA)
        self.assertEqual(pointer["stage"], MeasurementStage.CABLE_LOSS.value)
        self.assertEqual(pointer["measurement_id"], identity)
        self.assertEqual(Path(pointer["path"]), stage_path)
        self.assertNotIn("cable_losses", pointer)

        registered = {item.path: item for item in manifest.inputs}
        self.assertIn(CABLE_LOSS_INPUT_PATH, registered)
        self.assertIsNotNone(registered[CABLE_LOSS_INPUT_PATH].sha256)
        self.assertEqual(
            registered[CABLE_LOSS_INPUT_PATH].size_bytes,
            reference_path.stat().st_size,
        )

        self.assertEqual(
            result.result_reference["archive_path"], str(stage_path)
        )

    def test_stage_reference_resolves_back_to_the_stage_file(self):
        request = self._request()
        use_case = CableLossUseCase(request, sleep_fn=lambda _: None)
        use_case.measure_all_frequencies()
        result = use_case.continue_to_step2()

        verified = request.stage_recorder.verified_result_path("cable_loss")

        self.assertEqual(verified, self._stage_result_path(result.measurement_id))
        loaded = self.stage_repository.load(MeasurementStage.CABLE_LOSS, verified)
        self.assertEqual(loaded.result.measurement_id, result.measurement_id)

    def test_replaced_stage_file_is_rejected_before_consumption(self):
        request = self._request()
        use_case = CableLossUseCase(request, sleep_fn=lambda _: None)
        use_case.measure_all_frequencies()
        result = use_case.continue_to_step2()
        stage_path = self._stage_result_path(result.measurement_id)
        stage_path.write_text(
            json.dumps(
                {
                    "measurement_type": "cable_loss",
                    "status": "completed",
                    "run_id": RUN_ID,
                    "measurement_id": result.measurement_id,
                    "created_at": "2026-10-22T15:30:00+00:00",
                    "cable_losses": {"1.0": {"cable1": 9.0}},
                }
            ),
            encoding="utf-8",
        )

        with self.assertRaisesRegex(StageInputUnavailable, "已被替换"):
            request.stage_recorder.verified_result_path("cable_loss")

    def test_legacy_run_result_document_keeps_its_run_path(self):
        """旧运行目录中的完整结果文档没有引用标记，仍按原路径返回。"""
        layout = self._create_run()
        recorder = RunStageRecorder(self.repository, RUN_ID)
        recorder.start("cable_loss", now=CREATED_AT)
        recorder.complete(
            "cable_loss",
            {"run_id": RUN_ID, "cable_losses": {"1.0": {"cable1": 0.5}}},
            now=CREATED_AT,
        )

        verified = recorder.verified_result_path("cable_loss")

        self.assertEqual(verified, layout.run_directory / CABLE_LOSS_INPUT_PATH)

    def test_global_compatibility_copy_is_not_written(self):
        request = self._request()
        use_case = CableLossUseCase(request, sleep_fn=lambda _: None)
        use_case.measure_all_frequencies()
        result = use_case.continue_to_step2()

        # 正式结果只落在阶段目录，全局兼容目录不再出现结果文件。
        self.assertFalse((self.base / "test_results" / "cable_loss_results.json").exists())
        self.assertEqual(
            result.result_reference["archive_path"],
            str(self._stage_result_path(result.measurement_id)),
        )

    def test_failure_marks_stage_failed_without_result_file(self):
        request = self._request(instrument=_Instrument(fail=True))
        use_case = CableLossUseCase(request, sleep_fn=lambda _: None)

        with self.assertRaisesRegex(RuntimeError, "measurement failed"):
            use_case.measure_all_frequencies()

        manifest = self.repository.load_manifest(RUN_ID)
        stage = manifest.stage("cable_loss")
        self.assertEqual(stage.status, StageStatus.FAILED)
        self.assertIn("measurement failed", stage.error)
        self.assertEqual(self._stage_result_files(), [])
        self.assertFalse((self.base / "runs" / RUN_ID / CABLE_LOSS_INPUT_PATH).exists())

    def test_cancel_while_waiting_marks_stage_cancelled_without_result_file(self):
        request = self._request()
        use_case = CableLossUseCase(request, sleep_fn=lambda _: None)
        use_case.measure_all_frequencies()

        use_case.stop_measurement()
        with self.assertRaises(MeasurementCancelled):
            use_case.finish_pending_stop()

        manifest = self.repository.load_manifest(RUN_ID)
        self.assertEqual(manifest.stage("cable_loss").status, StageStatus.CANCELLED)
        self.assertEqual(self._stage_result_files(), [])
        self.assertFalse((self.base / "runs" / RUN_ID / CABLE_LOSS_INPUT_PATH).exists())

    def test_cancelled_token_does_not_complete_the_stage(self):
        token = CancellationToken()
        token.request_stop(reason="test")
        request = self._request(token=token)
        use_case = CableLossUseCase(request, sleep_fn=lambda _: None)

        with self.assertRaises(MeasurementCancelled):
            use_case.measure_all_frequencies()

        manifest = self.repository.load_manifest(RUN_ID)
        self.assertEqual(manifest.stage("cable_loss").status, StageStatus.CANCELLED)
        self.assertEqual(self._stage_result_files(), [])
        self.assertFalse((self.base / "runs" / RUN_ID / CABLE_LOSS_INPUT_PATH).exists())

    def test_completed_stage_is_not_overwritten_by_later_failure_or_cancel(self):
        request = self._request()
        recorder = request.stage_recorder
        use_case = CableLossUseCase(request, sleep_fn=lambda _: None)
        use_case.measure_all_frequencies()
        use_case.continue_to_step2()

        with self.assertRaises(TerminalRecoveryConflict):
            recorder.fail("cable_loss", "迟到的失败")
        with self.assertRaises(TerminalRecoveryConflict):
            recorder.cancel("cable_loss", "迟到的取消")

        manifest = self.repository.load_manifest(RUN_ID)
        stage = manifest.stage("cable_loss")
        self.assertEqual(stage.status, StageStatus.COMPLETED)
        with self.assertRaisesRegex(ValueError, "终态"):
            recorder.complete("cable_loss", {"cable_losses": {}})

    def test_commit_failure_rolls_back_result_and_keeps_stage_unfinished(self):
        layout = self._create_run()
        recorder = RunStageRecorder(_FailingCommitRepository(self.repository), RUN_ID)
        recorder.start("cable_loss", now=CREATED_AT)

        with self.assertRaisesRegex(OSError, "manifest commit failed"):
            recorder.complete("cable_loss", {"cable_losses": {"1.0": 0.5}}, now=CREATED_AT)

        result_path = layout.run_directory / CABLE_LOSS_INPUT_PATH
        self.assertFalse(result_path.exists())
        manifest = self.repository.load_manifest(RUN_ID)
        self.assertEqual(manifest.stage("cable_loss").status, StageStatus.RUNNING)
        self.assertEqual(manifest.inputs, ())

    def test_fail_removes_uncommitted_stage_result(self):
        layout = self._create_run()
        recorder = RunStageRecorder(self.repository, RUN_ID)
        recorder.start("cable_loss", now=CREATED_AT)
        self.repository.write_run_json(RUN_ID, CABLE_LOSS_INPUT_PATH, {"cable_losses": {}})
        self.repository.register_file(RUN_ID, CABLE_LOSS_INPUT_PATH, stage="cable_loss")

        manifest = recorder.fail("cable_loss", "硬件异常", now=CREATED_AT)

        self.assertFalse((layout.run_directory / CABLE_LOSS_INPUT_PATH).exists())
        self.assertEqual(manifest.stage("cable_loss").status, StageStatus.FAILED)
        self.assertEqual(manifest.inputs, ())

    def test_fail_from_pending_fails_the_run(self):
        self._create_run()
        recorder = RunStageRecorder(self.repository, RUN_ID)
        manifest = recorder.fail("cable_loss", "未开始即失败", now=CREATED_AT)
        self.assertEqual(manifest.status, RunStatus.FAILED)
        self.assertEqual(manifest.stage("cable_loss").status, StageStatus.FAILED)

    def test_cancel_removes_uncommitted_stage_result(self):
        layout = self._create_run()
        recorder = RunStageRecorder(self.repository, RUN_ID)
        recorder.start("cable_loss", now=CREATED_AT)
        self.repository.write_run_json(RUN_ID, CABLE_LOSS_INPUT_PATH, {"cable_losses": {}})
        self.repository.register_file(RUN_ID, CABLE_LOSS_INPUT_PATH, stage="cable_loss")

        manifest = recorder.cancel("cable_loss", "用户停止", now=CREATED_AT)

        self.assertFalse((layout.run_directory / CABLE_LOSS_INPUT_PATH).exists())
        self.assertEqual(manifest.stage("cable_loss").status, StageStatus.CANCELLED)
        self.assertEqual(manifest.inputs, ())

    def test_save_partial_keeps_an_output_after_the_stage_is_cancelled(self):
        layout = self._create_run()
        recorder = RunStageRecorder(self.repository, RUN_ID)
        recorder.start("cable_loss", now=CREATED_AT)
        payload = {
            "status": "cancelled",
            "termination": {"intent": "stop", "reason": "用户停止"},
            "cable_losses": {"1.0": {"cable1": 0.1, "cable2": 0.2, "cable3": 0.3, "cable4": 0.4}},
        }

        reference = recorder.save_partial("cable_loss", payload, now=CREATED_AT)
        manifest = recorder.cancel("cable_loss", "用户停止", now=CREATED_AT)

        self.assertEqual(reference.path, "results/cable_loss_partial.json")
        self.assertTrue((layout.run_directory / reference.path).is_file())
        self.assertEqual(manifest.stage("cable_loss").status, StageStatus.CANCELLED)
        self.assertIsNone(manifest.stage("cable_loss").result)
        self.assertIn(reference.path, [item.path for item in manifest.outputs])
        # 部分结果不是正式输入：阶段不是 completed，verified_result_path 仍拒绝。
        with self.assertRaises(StageInputUnavailable):
            recorder.verified_result_path("cable_loss")

        history = FileRunHistoryRepository(runs=self.repository)
        entries = history.list_results(RUN_ID)
        self.assertIn(
            reference.path,
            [entry.result_id for entry in entries],
        )
        self.assertEqual(history.load(RUN_ID, reference.path)["status"], "cancelled")
        # 部分结果可以查看，但不是正式结果：历史列表的正式结果计数保持 0。
        [entry] = [item for item in history.list_runs() if item.run_id == RUN_ID]
        self.assertEqual(entry.result_count, 0)

    def test_save_partial_discards_the_file_when_registration_fails(self):
        """登记失败时不得留下历史列表看不到的半截部分结果。"""
        layout = self._create_run()
        recorder = RunStageRecorder(self.repository, RUN_ID)
        recorder.start("cable_loss", now=CREATED_AT)
        target = layout.run_directory / "results" / "cable_loss_partial.json"

        with patch.object(
            self.repository, "register_file", side_effect=OSError("registry down")
        ):
            with self.assertRaises(OSError):
                recorder.save_partial(
                    "cable_loss", {"status": "cancelled"}, now=CREATED_AT
                )

        self.assertFalse(target.exists())
        manifest = self.repository.load_manifest(RUN_ID)
        self.assertNotIn(
            "results/cable_loss_partial.json",
            [item.path for item in manifest.outputs],
        )

    def test_run_contract_never_touches_the_compatibility_copy_api(self):
        layout = self._create_run()
        instrument = _Instrument()
        request = CableLossMeasurementRequest(
            configuration={"test_frequencies": [1.0], "attenuator": {"type": "10dB"}},
            context=_Context(RUN_ID),
            run_directory=layout.run_directory,
            measurement_port=instrument,
            safety_cleanup=safety_cleanup_for(instrument),
            result_repository=_UnwritableResultRepository(),
            stage_result_repository=self.stage_repository,
            stage_recorder=RunStageRecorder(
                self.repository, RUN_ID, stage_results=self.stage_repository
            ),
            safety_options={"owns_measurement_port": True},
        )
        use_case = CableLossUseCase(request, sleep_fn=lambda _: None)
        use_case.measure_all_frequencies()

        result = use_case.continue_to_step2()

        self.assertEqual(self._stage_result_files(), [f"{result.measurement_id}.json"])
        reference_path = layout.run_directory / CABLE_LOSS_INPUT_PATH
        self.assertTrue(reference_path.is_file())
        manifest = self.repository.load_manifest(RUN_ID)
        self.assertEqual(manifest.stage("cable_loss").status, StageStatus.COMPLETED)
        self.assertEqual(
            result.result_reference["archive_path"],
            str(self._stage_result_path(result.measurement_id)),
        )
        self.assertNotIn("legacy_copy_path", result.result_reference)

    def test_composition_entry_creates_contract_run_and_writes_stage_result(self):
        config_path = self.base / "config.json"
        config_path.write_text(json.dumps(_fully_valid_gui_config()), encoding="utf-8")
        prepared = prepare_configuration(
            str(config_path),
            run_id=RUN_ID,
            run_repository=self.repository,
        )

        self.assertTrue(prepared.has_run_contract)
        self.assertEqual(prepared.run_id, RUN_ID)
        self.assertTrue((prepared.run_directory / "config.json").is_file())
        self.assertTrue((prepared.run_directory / "manifest.json").is_file())

        use_case = create_cable_loss_measurement(
            prepared_run=prepared,
            measurement_port=_Instrument(),
            result_repository=self.result_repository,
            paths=self.paths,
            sleep_fn=lambda _: None,
        )
        use_case.measure_all_frequencies()
        result = use_case.continue_to_step2()

        result_path = prepared.run_directory / "inputs" / "cable_loss.json"
        self.assertTrue(result_path.is_file())
        self.assertEqual(
            json.loads(result_path.read_text(encoding="utf-8"))["run_id"], RUN_ID
        )
        stage_path = self._stage_result_path(result.measurement_id)
        self.assertTrue(stage_path.is_file())
        self.assertEqual(
            json.loads(stage_path.read_text(encoding="utf-8"))["run_id"], RUN_ID
        )
        self.assertEqual(
            self.repository.load_manifest(RUN_ID).stage("cable_loss").status,
            StageStatus.COMPLETED,
        )
        self.assertFalse(
            (self.base / "test_results" / "cable_loss_results.json").is_file()
        )

    def test_repeated_measurements_do_not_overwrite_old_results(self):
        first = CableLossUseCase(self._request(RUN_ID), sleep_fn=lambda _: None)
        first.measure_all_frequencies()
        first_result = first.continue_to_step2()

        second = CableLossUseCase(self._request(OTHER_RUN_ID), sleep_fn=lambda _: None)
        second.measure_all_frequencies()
        second_result = second.continue_to_step2()

        self.assertNotEqual(first_result.measurement_id, second_result.measurement_id)
        self.assertEqual(
            self._stage_result_files(),
            sorted(
                [
                    f"{first_result.measurement_id}.json",
                    f"{second_result.measurement_id}.json",
                ]
            ),
        )
        first_document = json.loads(
            self._stage_result_path(first_result.measurement_id).read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(first_document["run_id"], RUN_ID)

    def test_registration_failure_keeps_the_formal_result_and_reports_it(self):
        """阶段文件已保存、运行引用登记失败：保留正式结果，错误说明给出位置。"""
        layout = self._create_run()
        instrument = _Instrument()
        recorder = RunStageRecorder(
            _FailingCommitRepository(self.repository),
            RUN_ID,
            stage_results=self.stage_repository,
        )
        request = CableLossMeasurementRequest(
            configuration={"test_frequencies": [1.0], "attenuator": {"type": "10dB"}},
            context=_Context(RUN_ID),
            run_directory=layout.run_directory,
            measurement_port=instrument,
            safety_cleanup=safety_cleanup_for(instrument),
            result_repository=self.result_repository,
            stage_result_repository=self.stage_repository,
            stage_recorder=recorder,
            safety_options={"owns_measurement_port": True},
        )
        use_case = CableLossUseCase(request, sleep_fn=lambda _: None)
        use_case.measure_all_frequencies()

        with self.assertRaisesRegex(StageResultNotRecorded, "已保存到") as caught:
            use_case.continue_to_step2()

        reference = caught.exception.reference
        self.assertEqual(
            reference.path, self._stage_result_path(reference.measurement_id)
        )
        # 已提交的正式结果没有被删除或截断，阶段仓库仍能按正式契约读回。
        self.assertTrue(reference.path.is_file())
        loaded = self.stage_repository.load(
            MeasurementStage.CABLE_LOSS, reference.path
        )
        self.assertEqual(loaded.result.measurement_id, reference.measurement_id)
        self.assertEqual(loaded.result.status.value, "completed")

        # 运行阶段仍收敛为 failed，但说明里给出阶段文件位置，而不是“没有结果”。
        manifest = self.repository.load_manifest(RUN_ID)
        stage = manifest.stage("cable_loss")
        self.assertEqual(stage.status, StageStatus.FAILED)
        self.assertIn(str(reference.path), stage.error)
        # 无法兑现的引用文档与 manifest 登记都已回滚，不留下“完成但无结果”的记录。
        self.assertFalse((layout.run_directory / CABLE_LOSS_INPUT_PATH).exists())
        self.assertNotIn(
            CABLE_LOSS_INPUT_PATH, [item.path for item in manifest.inputs]
        )

    def test_complete_with_stage_result_verifies_the_stage_file(self):
        """登记引用前复核阶段目录文件：缺失或摘要不符时拒绝登记。"""
        first = CableLossUseCase(self._request(RUN_ID), sleep_fn=lambda _: None)
        first.measure_all_frequencies()
        result = first.continue_to_step2()

        layout = self._create_run(OTHER_RUN_ID)
        recorder = RunStageRecorder(
            self.repository, OTHER_RUN_ID, stage_results=self.stage_repository
        )
        recorder.start("cable_loss", now=CREATED_AT)
        stage_path = self._stage_result_path(result.measurement_id)
        tampered = StageResultReference(
            stage=MeasurementStage.CABLE_LOSS,
            measurement_id=result.measurement_id,
            path=stage_path,
            sha256="0" * 64,
            size_bytes=stage_path.stat().st_size,
        )

        with self.assertRaisesRegex(ValueError, "不一致"):
            recorder.complete_with_stage_result(
                "cable_loss", tampered, now=CREATED_AT
            )

        missing_identity = "20261022T160000Z_0123456789abcdef0123456789abcdef"
        missing = StageResultReference(
            stage=MeasurementStage.CABLE_LOSS,
            measurement_id=missing_identity,
            path=self._stage_result_path(missing_identity),
            sha256="0" * 64,
            size_bytes=0,
        )
        with self.assertRaisesRegex(ValueError, "不存在"):
            recorder.complete_with_stage_result(
                "cable_loss", missing, now=CREATED_AT
            )

        # 权威结果不受影响，第二个运行也没有登记任何“完成”声明。
        self.assertEqual(self._stage_result_files(), [f"{result.measurement_id}.json"])
        manifest = self.repository.load_manifest(OTHER_RUN_ID)
        self.assertEqual(manifest.stage("cable_loss").status, StageStatus.RUNNING)
        self.assertIsNone(manifest.stage("cable_loss").result)
        self.assertFalse((layout.run_directory / CABLE_LOSS_INPUT_PATH).exists())

    def test_adopt_external_stage_result_registers_reference_and_preserves_measurement(self):
        external_result = self._request(OTHER_RUN_ID)
        measured_case = CableLossUseCase(external_result, sleep_fn=lambda _: None)
        measured_case.measure_all_frequencies()
        external_result_dto = measured_case.continue_to_step2()
        loaded = self.stage_repository.load(
            MeasurementStage.CABLE_LOSS,
            self._stage_result_path(external_result_dto.measurement_id),
        )

        # 第一个运行通过外部引用完成，不复制正式结果到运行目录。
        imported_run_id = RUN_ID
        imported_layout = self._create_run(imported_run_id)
        imported_recorder = RunStageRecorder(
            self.repository, imported_run_id, stage_results=self.stage_repository
        )
        self.assertTrue(
            imported_recorder.adopt_external_stage_result(
                "cable_loss", loaded.reference, note="采用外部导入的线损结果"
            )
        )
        imported_manifest = self.repository.load_manifest(imported_run_id)
        imported_stage = imported_manifest.stage("cable_loss")
        pointer = self.repository.read_run_json(imported_run_id, imported_stage.result)
        self.assertEqual(imported_stage.status, StageStatus.COMPLETED)
        self.assertEqual(imported_stage.note, "采用外部导入的线损结果")
        self.assertEqual(pointer["measurement_id"], external_result_dto.measurement_id)
        self.assertNotIn("cable_losses", pointer)
        self.assertTrue(loaded.path.is_file())
        self.assertFalse((imported_layout.run_directory / loaded.path.name).exists())

        # 已实测完成的阶段保持原结果，不因后续选择另一份文件而被覆盖。
        measured_run_id = "20261112T010203Z_c3d4e5f6"
        measured_case = CableLossUseCase(
            self._request(measured_run_id), sleep_fn=lambda _: None
        )
        measured_case.measure_all_frequencies()
        measured_result = measured_case.continue_to_step2()
        self.assertFalse(
            RunStageRecorder(
                self.repository, measured_run_id, stage_results=self.stage_repository
            ).adopt_external_stage_result(
                "cable_loss", loaded.reference, note="采用外部导入的线损结果"
            )
        )
        measured_manifest = self.repository.load_manifest(measured_run_id)
        measured_pointer = self.repository.read_run_json(
            measured_run_id, measured_manifest.stage("cable_loss").result
        )
        self.assertEqual(
            measured_manifest.stage("cable_loss").status,
            StageStatus.COMPLETED,
        )
        self.assertEqual(measured_pointer["measurement_id"], measured_result.measurement_id)

    def test_result_query_adapter_browses_the_stage_directory(self):
        """步骤 19：浏览直接扫描阶段目录，运行引用不再重复列出。"""
        request = self._request()
        use_case = CableLossUseCase(request, sleep_fn=lambda _: None)
        use_case.measure_all_frequencies()
        result = use_case.continue_to_step2()

        query = ResultQueryAdapter(
            self.paths,
            run_history=FileRunHistoryRepository(runs=self.repository),
            stage_results=self.stage_repository,
        )
        rows = [row for row in query.list_results() if row.run_id == RUN_ID]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row.source, RESULT_SOURCE_STAGE)
        self.assertEqual(
            row.result_id, f"stage::cable_loss::{result.measurement_id}"
        )
        self.assertEqual(row.filename, f"{result.measurement_id}.json")
        self.assertIsNone(row.source_result)

        loaded = query.load(row.result_id)
        self.assertEqual(loaded.result.measurement_id, result.measurement_id)
        self.assertTrue(loaded.result.points)
        exported = json.loads(query.read_bytes(row.result_id))
        self.assertEqual(exported["measurement_id"], result.measurement_id)
        self.assertIn("cable_losses", exported)
        self.assertEqual(exported["run_id"], RUN_ID)

    def test_two_runs_are_isolated(self):
        first = CableLossUseCase(self._request(RUN_ID), sleep_fn=lambda _: None)
        first.measure_all_frequencies()
        first.continue_to_step2()

        self._create_run(OTHER_RUN_ID)
        second_dir = self.base / "runs" / OTHER_RUN_ID
        self.assertFalse((second_dir / CABLE_LOSS_INPUT_PATH).exists())
        second_manifest = self.repository.load_manifest(OTHER_RUN_ID)
        self.assertEqual(second_manifest.stage("cable_loss").status, StageStatus.PENDING)
        self.assertEqual(
            json.loads(
                (first.run_directory / "inputs" / "cable_loss.json").read_text(
                    encoding="utf-8"
                )
            )["run_id"],
            RUN_ID,
        )


class _Context:
    def __init__(self, run_id):
        self.run_id = run_id


class RunStageRecorderTests(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.base = Path(self._temporary.name)
        self.repository = RunRepository(self.base / "runs")
        self.repository.create_run({}, run_id=RUN_ID, now=CREATED_AT)
        self.recorder = RunStageRecorder(self.repository, RUN_ID)

    def test_start_advances_stage_and_run_status(self):
        manifest = self.recorder.start("cable_loss", now=CREATED_AT)
        self.assertEqual(manifest.status, RunStatus.RUNNING)
        self.assertEqual(manifest.stage("cable_loss").status, StageStatus.RUNNING)
        self.assertEqual(manifest.stage("driver_mapping").status, StageStatus.PENDING)

    def test_complete_registers_file_and_checksum(self):
        self.recorder.start("cable_loss", now=CREATED_AT)
        reference = self.recorder.complete(
            "cable_loss", {"cable_losses": {"1.0": 0.5}}, now=CREATED_AT
        )
        self.assertEqual(reference.path, CABLE_LOSS_INPUT_PATH)
        self.assertIsNotNone(reference.sha256)

        manifest = self.repository.load_manifest(RUN_ID)
        self.assertEqual(manifest.stage("cable_loss").status, StageStatus.COMPLETED)
        self.assertEqual(manifest.stage("cable_loss").result, CABLE_LOSS_INPUT_PATH)

    def test_is_completed_and_result_path_track_committed_stage(self):
        self.assertFalse(self.recorder.is_completed("cable_loss"))
        self.assertIsNone(self.recorder.result_path("cable_loss"))

        self.recorder.start("cable_loss", now=CREATED_AT)
        self.assertFalse(self.recorder.is_completed("cable_loss"))

        self.recorder.complete("cable_loss", {"cable_losses": {}}, now=CREATED_AT)
        self.assertTrue(self.recorder.is_completed("cable_loss"))
        self.assertEqual(self.recorder.result_path("cable_loss"), CABLE_LOSS_INPUT_PATH)

    def test_fail_from_pending_records_error(self):
        manifest = self.recorder.fail("cable_loss", "硬件未就绪", now=CREATED_AT)
        stage = manifest.stage("cable_loss")
        self.assertEqual(stage.status, StageStatus.FAILED)
        self.assertEqual(stage.error, "硬件未就绪")

    def test_skip_only_accepts_pending_and_is_idempotent(self):
        self.recorder.start("driver_mapping", now=CREATED_AT)
        with self.assertRaisesRegex(ValueError, "skipped"):
            self.recorder.skip("driver_mapping", now=CREATED_AT)

        self.recorder.cancel("driver_mapping", "停止", now=CREATED_AT)
        with self.assertRaisesRegex(ValueError, "skipped"):
            self.recorder.skip("driver_mapping", now=CREATED_AT)

    def test_skip_is_idempotent_for_already_skipped_stage(self):
        self.recorder.skip("driver_mapping", now=CREATED_AT)
        manifest = self.recorder.skip("driver_mapping", now=CREATED_AT)
        self.assertEqual(manifest.stage("driver_mapping").status, StageStatus.SKIPPED)

    def test_complete_run_rejects_unfinished_stages(self):
        self.recorder.start("cable_loss", now=CREATED_AT)
        with self.assertRaisesRegex(ValueError, "未完成"):
            self.recorder.complete_run(now=CREATED_AT)
        self.assertEqual(self.repository.load_manifest(RUN_ID).status, RunStatus.RUNNING)

    def test_complete_run_rejects_while_any_stage_still_pending(self):
        self.recorder.start("cable_loss", now=CREATED_AT)
        self.recorder.complete("cable_loss", {"cable_losses": {}}, now=CREATED_AT)
        self.recorder.skip("driver_mapping", now=CREATED_AT)
        # amplifier 仍为 pending。
        with self.assertRaisesRegex(ValueError, "amplifier"):
            self.recorder.complete_run(now=CREATED_AT)

    def test_complete_run_marks_run_completed_when_all_stages_finish(self):
        self.recorder.start("cable_loss", now=CREATED_AT)
        self.recorder.complete("cable_loss", {"cable_losses": {}}, now=CREATED_AT)
        self.recorder.skip("driver_mapping", now=CREATED_AT)
        self.recorder.start("amplifier", now=CREATED_AT)
        self.recorder.complete(
            "amplifier",
            {"results": {}},
            result_path="results/amplifier_measurement.json",
            now=CREATED_AT,
        )

        manifest = self.recorder.complete_run(now=CREATED_AT)

        self.assertEqual(manifest.status, RunStatus.COMPLETED)
        self.assertEqual(manifest.stage("amplifier").status, StageStatus.COMPLETED)

    def test_cancel_converges_run_status_and_blocks_new_stages(self):
        self.recorder.start("cable_loss", now=CREATED_AT)
        manifest = self.recorder.cancel("cable_loss", "用户停止", now=CREATED_AT)

        self.assertEqual(manifest.status, RunStatus.CANCELLED)
        with self.assertRaisesRegex(ValueError, "终态"):
            self.recorder.start("driver_mapping", now=CREATED_AT)

    def test_fail_converges_run_status(self):
        self.recorder.start("cable_loss", now=CREATED_AT)
        manifest = self.recorder.fail("cable_loss", "硬件异常", now=CREATED_AT)

        self.assertEqual(manifest.status, RunStatus.FAILED)
        with self.assertRaisesRegex(ValueError, "终态"):
            self.recorder.start("driver_mapping", now=CREATED_AT)

    def test_complete_rollback_keeps_preexisting_split_file(self):
        layout = self.repository.layout(RUN_ID)
        preexisting = layout.results_dir / "amplifier_measurement_1.0.json"
        preexisting.write_text('{"old": true}', encoding="utf-8")
        self.recorder.start("amplifier", now=CREATED_AT)

        with self.assertRaises(FileExistsError):
            self.recorder.complete(
                "amplifier",
                {"results": {}},
                result_path="results/amplifier_measurement.json",
                extra_files={"results/amplifier_measurement_1.0.json": {"frequency": 1.0}},
                now=CREATED_AT,
            )

        # 主结果属于本次提交，回滚后删除；预先存在的拆分文件必须原样保留。
        self.assertFalse((layout.results_dir / "amplifier_measurement.json").exists())
        self.assertEqual(preexisting.read_text(encoding="utf-8"), '{"old": true}')
        self.assertEqual(self.repository.load_manifest(RUN_ID).outputs, ())

    def test_complete_rejects_missing_result_path_for_dynamic_stage(self):
        with self.assertRaisesRegex(ValueError, "固定结果路径"):
            self.recorder.complete("amplifier", {"results": {}})

    def test_restart_of_terminal_stage_is_rejected(self):
        self.recorder.start("cable_loss", now=CREATED_AT)
        self.recorder.complete("cable_loss", {"cable_losses": {}}, now=CREATED_AT)
        with self.assertRaisesRegex(ValueError, "不能重新开始"):
            self.recorder.start("cable_loss", now=CREATED_AT)

    def test_write_run_json_rejects_paths_outside_run_directories(self):
        with self.assertRaisesRegex(ValueError, "inputs/ 或 results/"):
            self.repository.write_run_json(RUN_ID, "cable_loss.json", {})
        with self.assertRaisesRegex(ValueError, "不能包含"):
            self.repository.write_run_json(RUN_ID, "inputs/../escape.json", {})


if __name__ == "__main__":
    unittest.main()
