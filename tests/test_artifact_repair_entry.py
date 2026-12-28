"""历史归档产物修复的生产入口。"""

from __future__ import annotations

import hashlib
import io
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import launcher
from application.archival_service import ResultArchivalService
from application.dto.archival import ArchivalRequest
from application.dto.measurement_results import (
    CableLossMeasurementResult,
    CableLossRow,
)
from application.ports.result_artifacts import ArtifactGenerationError
from application.ports.run_repository import RunRepositoryLockError
from application.run_stages import RunStageRecorder
from domain.run.models import (
    AMPLIFIER_RESULT_PATH,
    STAGE_AMPLIFIER,
    STAGE_CABLE_LOSS,
    STAGE_DRIVER_MAPPING,
    ArtifactKind,
    ArtifactStatus,
)
from infrastructure.persistence.artifact_generator import ArchiveArtifactGenerator
from infrastructure.persistence.run_repository import RunRepository
from tests.support.process_crash import assert_crashes


RUN_ID = "20261207T010203Z_abcdef12"
CREATED_AT = datetime(2026, 12, 7, 1, 2, 3, tzinfo=timezone.utc)
CSV_PATH = "artifacts/amplifier.csv"


def _amplifier_payload() -> dict:
    return {
        "measurement_type": "amplifier",
        "status": "completed",
        "run_id": RUN_ID,
        "results": {
            "5.2": {
                "compression_type": "1dB",
                "compression_point": {},
                "small_signal_gain_db": 20.0,
                "compression_achieved": False,
                "sweep_data": {
                    "sg_power": [-20.0, -15.0],
                    "input_power_dut": [-10.0, -5.0],
                    "output_power_dut": [10.0, 14.0],
                    "gain": [20.0, 19.0],
                },
            }
        },
    }


def _fake_report_plots(result, output_dir):
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / "amplifier_p_in_vs_p_out.png"
    path.write_bytes(b"fake-plot")
    return {"p_in_vs_p_out": path}, ()


class _FailOnceCsvGenerator:
    """CSV 首次失败、之后成功；报告始终使用真实生成器。"""

    supported_kinds = frozenset({ArtifactKind.CSV, ArtifactKind.REPORT})

    def __init__(self, inner):
        self.inner = inner
        self.csv_attempts = 0

    def generate(self, request):
        if request.kind is ArtifactKind.CSV:
            self.csv_attempts += 1
            if self.csv_attempts == 1:
                raise ArtifactGenerationError("CSV 首次故意失败")
        return self.inner.generate(request)


def _crash_during_completed_artifact_repair(root: str) -> None:
    runs = RunRepository(root)
    runs.create_run({}, run_id=RUN_ID, now=CREATED_AT)
    generator = ArchiveArtifactGenerator(runs, report_plot_renderer=_fake_report_plots)
    recorder = RunStageRecorder(runs, RUN_ID)
    recorder.start(STAGE_CABLE_LOSS, now=CREATED_AT)
    recorder.complete(
        STAGE_CABLE_LOSS,
        {
            "run_id": RUN_ID,
            "cable_losses": {
                "1.0": {
                    "cable1": 0.5,
                    "cable2": 0.5,
                    "cable3": 0.0,
                    "cable4": 0.0,
                }
            },
        },
        now=CREATED_AT,
    )
    recorder.skip(STAGE_DRIVER_MAPPING, now=CREATED_AT)
    recorder.start(STAGE_AMPLIFIER, now=CREATED_AT)
    recorder.complete(
        STAGE_AMPLIFIER, _amplifier_payload(),
        result_path=AMPLIFIER_RESULT_PATH, now=CREATED_AT,
    )
    recorder.complete_run(now=CREATED_AT)
    ResultArchivalService(runs=runs, generator=generator).archive(
        ArchivalRequest(RUN_ID, STAGE_AMPLIFIER), now=CREATED_AT
    )
    (runs.layout(RUN_ID).run_directory / CSV_PATH).unlink()

    class CrashAfterGenerate:
        supported_kinds = generator.supported_kinds

        def generate(self, request):
            generator.generate(request)
            os._exit(7)

    with patch(
        "infrastructure.persistence.artifact_generator.ArchiveArtifactGenerator",
        return_value=CrashAfterGenerate(),
    ):
        launcher.repair_artifacts(RUN_ID, runs_root=root)


class ArtifactRepairEntryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "runs"
        self.runs = RunRepository(self.root)
        self.runs.create_run({}, run_id=RUN_ID, now=CREATED_AT)
        self.generator = ArchiveArtifactGenerator(
            self.runs, report_plot_renderer=_fake_report_plots
        )

    def _complete_cable_loss(self):
        recorder = RunStageRecorder(self.runs, RUN_ID)
        payload = CableLossMeasurementResult(
            run_id=RUN_ID,
            measurement_id="20261207T010203Z_cable01",
            created_at="2026-12-07T01:02:03Z",
            points=(
                CableLossRow(
                    frequency_ghz="1.0",
                    cable_losses={
                        "cable1": 0.5,
                        "cable2": 0.5,
                        "cable3": 0.0,
                        "cable4": 0.0,
                    },
                ),
            ),
        ).to_dict()
        recorder.start(STAGE_CABLE_LOSS, now=CREATED_AT)
        recorder.complete(
            STAGE_CABLE_LOSS,
            payload,
            now=CREATED_AT,
        )

    def _complete_amplifier(self, *, archive=True):
        self._complete_cable_loss()
        recorder = RunStageRecorder(self.runs, RUN_ID)
        recorder.skip(STAGE_DRIVER_MAPPING, now=CREATED_AT)
        recorder.start(STAGE_AMPLIFIER, now=CREATED_AT)
        recorder.complete(
            STAGE_AMPLIFIER,
            _amplifier_payload(),
            result_path=AMPLIFIER_RESULT_PATH,
            now=CREATED_AT,
        )
        recorder.complete_run(now=CREATED_AT)
        if archive:
            ResultArchivalService(
                runs=self.runs, generator=self.generator
            ).archive(ArchivalRequest(RUN_ID, STAGE_AMPLIFIER), now=CREATED_AT)

    def _call(self, run_id=RUN_ID, *, retry_failed=False, generator=None):
        output = io.StringIO()
        error = io.StringIO()
        selected = generator or self.generator
        with patch(
            "infrastructure.persistence.artifact_generator.ArchiveArtifactGenerator",
            return_value=selected,
        ), patch(
            "instrument.measurement_factory.create_measurement_port",
            side_effect=AssertionError("产物修复不得连接仪器"),
        ), patch.object(
            launcher,
            "check_environment",
            side_effect=AssertionError("产物修复不应检查 GUI 环境"),
        ), patch.object(
            launcher,
            "setup_logging",
            side_effect=AssertionError("产物修复不应初始化 GUI 日志"),
        ), redirect_stdout(output), redirect_stderr(error):
            code = launcher.repair_artifacts(
                run_id, retry_failed=retry_failed, runs_root=self.root
            )
        return code, output.getvalue(), error.getvalue()

    def test_cli_restores_deleted_completed_artifact_with_registered_digest(self):
        self._complete_amplifier()
        csv_file = self.root / RUN_ID / CSV_PATH
        original = csv_file.read_bytes()
        record = self.runs.load_manifest(RUN_ID).find_artifact(
            ArtifactKind.CSV, source_result=AMPLIFIER_RESULT_PATH
        )
        result_before = (self.root / RUN_ID / AMPLIFIER_RESULT_PATH).read_bytes()
        csv_file.unlink()

        code, output, error = self._call()

        self.assertEqual(code, launcher.EXIT_SUCCESS, error)
        self.assertIn("已修复产物: csv", output)
        self.assertEqual(csv_file.read_bytes(), original)
        self.assertEqual(
            hashlib.sha256(csv_file.read_bytes()).hexdigest(), record.sha256
        )
        stored = self.runs.load_manifest(RUN_ID).find_artifact(
            ArtifactKind.CSV, source_result=AMPLIFIER_RESULT_PATH
        )
        self.assertEqual(stored, record)
        self.assertEqual(
            (self.root / RUN_ID / AMPLIFIER_RESULT_PATH).read_bytes(), result_before
        )
        self.runs.verify_artifact_files(RUN_ID)

        code, output, error = self._call()
        self.assertEqual(code, launcher.EXIT_SUCCESS, error)
        self.assertIn("无需修复", output)
        self.assertEqual(csv_file.read_bytes(), original)

    def test_exception_interrupt_during_repair_recovers_with_fresh_repository(self):
        self._complete_amplifier()
        csv_file = self.root / RUN_ID / CSV_PATH
        original = csv_file.read_bytes()
        record = self.runs.load_manifest(RUN_ID).find_artifact(
            ArtifactKind.CSV, source_result=AMPLIFIER_RESULT_PATH
        )
        csv_file.unlink()

        inner_generator = self.generator

        class InterruptAfterGenerate:
            supported_kinds = inner_generator.supported_kinds

            def generate(self, request):
                inner_generator.generate(request)
                raise KeyboardInterrupt("process crashed after staging repaired artifact")

        with self.assertRaises(KeyboardInterrupt):
            self._call(generator=InterruptAfterGenerate())

        restarted = RunRepository(self.root)
        self.assertFalse(csv_file.exists())
        self.assertEqual(
            restarted.load_manifest(RUN_ID).find_artifact(
                ArtifactKind.CSV, source_result=AMPLIFIER_RESULT_PATH
            ),
            record,
        )
        self.assertEqual(list((self.root / RUN_ID / "artifacts").glob("*.tmp")), [])

        code, output, error = self._call()

        self.assertEqual(code, launcher.EXIT_SUCCESS, error)
        self.assertIn("已修复产物: csv", output)
        self.assertEqual(csv_file.read_bytes(), original)
        self.assertEqual(
            restarted.load_manifest(RUN_ID).find_artifact(
                ArtifactKind.CSV, source_result=AMPLIFIER_RESULT_PATH
            ),
            record,
        )
        restarted.verify_artifact_files(RUN_ID)

    def test_process_crash_during_repair_recovers_artifact_without_deleting_stale_staging(self):
        # 子进程自行建立运行；父进程只负责崩溃后的重试与状态断言。
        shutil.rmtree(self.root / RUN_ID)

        assert_crashes(self, _crash_during_completed_artifact_repair, str(self.root))

        csv_file = self.root / RUN_ID / CSV_PATH
        self.runs = RunRepository(self.root)
        self.generator = ArchiveArtifactGenerator(
            self.runs, report_plot_renderer=_fake_report_plots
        )
        record = self.runs.load_manifest(RUN_ID).find_artifact(
            ArtifactKind.CSV, source_result=AMPLIFIER_RESULT_PATH
        )
        restarted = RunRepository(self.root)
        self.assertFalse(csv_file.exists())
        stale = list((self.root / RUN_ID / "artifacts").glob("amplifier.csv.repair-*.tmp"))
        self.assertEqual(len(stale), 1)
        original = stale[0].read_bytes()
        stale_bytes = original
        self.assertEqual(
            restarted.load_manifest(RUN_ID).find_artifact(
                ArtifactKind.CSV, source_result=AMPLIFIER_RESULT_PATH
            ),
            record,
        )

        code, output, error = self._call()

        self.assertEqual(code, launcher.EXIT_SUCCESS, error)
        self.assertIn("已修复产物: csv", output)
        self.assertEqual(csv_file.read_bytes(), original)
        # R-4 不新增清理机制：硬崩溃遗留的旧暂存文件独立存在，不被本次恢复冒充成果。
        self.assertEqual(stale[0].read_bytes(), stale_bytes)
        self.assertEqual(
            set((self.root / RUN_ID / "artifacts").glob("amplifier.csv.repair-*.tmp")),
            set(stale),
        )
        self.assertEqual(
            restarted.load_manifest(RUN_ID).find_artifact(
                ArtifactKind.CSV, source_result=AMPLIFIER_RESULT_PATH
            ),
            record,
        )
        restarted.verify_artifact_files(RUN_ID)

    def test_empty_run_id_returns_invalid_without_creating_files(self):
        code, _output, error = self._call("")

        self.assertEqual(code, launcher.EXIT_RUN_INVALID)
        self.assertIn("参数无效", error)
        self.assertFalse((self.root / RUN_ID / CSV_PATH).exists())

    def test_failed_artifact_requires_explicit_retry_and_retry_is_idempotent(self):
        failing = _FailOnceCsvGenerator(self.generator)
        self._complete_amplifier(archive=False)
        ResultArchivalService(runs=self.runs, generator=failing).archive(
            ArchivalRequest(RUN_ID, STAGE_AMPLIFIER), now=CREATED_AT
        )
        before = self.runs.load_manifest(RUN_ID).find_artifact(
            ArtifactKind.CSV, source_result=AMPLIFIER_RESULT_PATH
        )
        self.assertIs(before.status, ArtifactStatus.FAILED)

        code, output, error = self._call(generator=failing)
        self.assertEqual(code, launcher.EXIT_SUCCESS, error)
        self.assertIn("无需修复", output)
        self.assertEqual(
            self.runs.load_manifest(RUN_ID).find_artifact(
                ArtifactKind.CSV, source_result=AMPLIFIER_RESULT_PATH
            ),
            before,
        )
        self.assertEqual(failing.csv_attempts, 1)

        code, output, error = self._call(retry_failed=True, generator=failing)
        self.assertEqual(code, launcher.EXIT_SUCCESS, error)
        self.assertIn("已修复产物: csv", output)
        self.assertIs(
            self.runs.load_manifest(RUN_ID)
            .find_artifact(ArtifactKind.CSV, source_result=AMPLIFIER_RESULT_PATH)
            .status,
            ArtifactStatus.COMPLETED,
        )
        self.assertEqual(failing.csv_attempts, 2)

        code, output, error = self._call(retry_failed=True, generator=failing)
        self.assertEqual(code, launcher.EXIT_SUCCESS, error)
        self.assertIn("无需修复", output)
        self.assertEqual(failing.csv_attempts, 2)

    def test_cable_loss_only_run_traverses_cable_loss_without_sidecars(self):
        self._complete_cable_loss()

        code, _output, error = self._call()

        # 线损是可交付完成阶段；没有已登记产物记录时不伪造修复成功，也不写 sidecar。
        self.assertEqual(code, launcher.EXIT_RUN_INVALID)
        self.assertIn("没有可修复的已登记交付产物", error)
        self.assertEqual(list((self.root / RUN_ID / "artifacts").glob("*")), [])

    def test_run_without_registered_artifacts_is_rejected(self):
        self._complete_amplifier(archive=False)

        code, _output, error = self._call()

        self.assertEqual(code, launcher.EXIT_RUN_INVALID)
        self.assertIn("没有可修复的已登记交付产物", error)
        self.assertFalse((self.root / RUN_ID / CSV_PATH).exists())

    def test_unknown_run_returns_not_found(self):
        code, _output, error = self._call("20261207T010203Z_ffffffff")

        self.assertEqual(code, launcher.EXIT_RUN_NOT_FOUND)
        self.assertIn("运行不存在或未登记", error)

    def test_repository_conflict_cleans_repair_temporary_file(self):
        self._complete_amplifier()
        csv_file = self.root / RUN_ID / CSV_PATH
        csv_file.unlink()
        with patch.object(
            RunRepository,
            "publish_artifact",
            side_effect=RunRepositoryLockError("artifact locked"),
        ):
            code, _output, error = self._call()

        self.assertEqual(code, launcher.EXIT_RUN_INTEGRITY_ERROR)
        self.assertIn("artifact locked", error)
        self.assertFalse(csv_file.exists())
        self.assertEqual(list((self.root / RUN_ID / "artifacts").glob("*.tmp")), [])

    def test_repair_failure_preserves_missing_file_and_requests_manual_review(self):
        self._complete_amplifier()
        csv_file = self.root / RUN_ID / CSV_PATH
        csv_file.unlink()
        with patch.object(
            RunRepository, "publish_artifact", side_effect=OSError("artifact busy")
        ):
            code, _output, error = self._call(generator=ArchiveArtifactGenerator(
                self.runs, report_plot_renderer=_fake_report_plots
            ))

        self.assertEqual(code, launcher.EXIT_RUN_INTEGRITY_ERROR)
        self.assertIn("需人工核查", error)
        self.assertFalse(csv_file.exists())


if __name__ == "__main__":
    unittest.main()
