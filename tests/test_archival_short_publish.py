"""归档短发布、锁回收与正式结果补登记回归。"""

from __future__ import annotations

import hashlib
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from application.archival_service import ResultArchivalService
from application.dto.archival import ArchivalRequest
from application.dto.measurement_results import (
    CableLossMeasurementResult,
    MeasurementStatus,
    generate_measurement_id,
)
from application.ports.result_artifacts import (
    ArtifactGenerationRequest,
    GeneratedArtifact,
)
from application.ports.run_repository import (
    RunManifestConflictError,
    RunRepositoryLockError,
)
from application.ports.stage_result_repository import (
    LoadedStageResult,
    MeasurementStage,
    StageResultReference,
)
from application.run_stages import RunStageRecorder, StageResultNotRecorded
from domain.run.models import (
    AMPLIFIER_RESULT_PATH,
    STAGE_AMPLIFIER,
    STAGE_CABLE_LOSS,
    ArtifactKind,
    ArtifactRecord,
    ArtifactStatus,
    RunStatus,
    StageStatus,
)
from infrastructure.persistence.run_repository import RunRepository


RUN_ID = "20261206T010203Z_abcdef12"
CREATED_AT = datetime(2026, 12, 6, 1, 2, 3, tzinfo=timezone.utc)
NOW = datetime(2026, 12, 6, 2, 3, 4, tzinfo=timezone.utc)


class _StageResults:
    def __init__(self, reference: StageResultReference, raw: bytes) -> None:
        result = CableLossMeasurementResult(
            run_id=RUN_ID,
            measurement_id=reference.measurement_id,
            points=(),
            status=MeasurementStatus.COMPLETED,
            created_at="2026-12-06T01:02:03Z",
        )
        self.loaded = LoadedStageResult(reference, result, raw)

    def load(self, stage, path):
        return self.loaded


class _Generator:
    def __init__(self, layout, *, entered=None, release=None, suffix=b"") -> None:
        self.layout = layout
        self.entered = entered
        self.release = release
        self.suffix = suffix

    def generate(self, request):
        if self.entered is not None:
            self.entered.set()
            if not self.release.wait(5):
                raise TimeoutError("generator release timeout")
        target = self.layout.run_directory / request.target_path
        payload = request.kind.value.encode("ascii") + self.suffix
        target.write_bytes(payload)
        return GeneratedArtifact(
            request.target_path, hashlib.sha256(payload).hexdigest(), len(payload)
        )


class PhaseCArchivalTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "runs"
        self.runs = RunRepository(self.root)
        self.layout, _ = self.runs.create_run({"demo": True}, run_id=RUN_ID, now=CREATED_AT)
        self.recorder = RunStageRecorder(self.runs, RUN_ID)
        self.recorder.skip(STAGE_CABLE_LOSS, now=CREATED_AT)
        self.recorder.skip("driver_mapping", now=CREATED_AT)
        self.recorder.start(STAGE_AMPLIFIER, now=CREATED_AT)
        self.recorder.complete(
            STAGE_AMPLIFIER, {"demo": True}, result_path=AMPLIFIER_RESULT_PATH, now=CREATED_AT
        )
        self.recorder.complete_run(now=CREATED_AT)

    def _archive(self, generator):
        return ResultArchivalService(runs=self.runs, generator=generator).archive(
            ArchivalRequest(RUN_ID, STAGE_AMPLIFIER), now=NOW
        )

    def test_blocked_generation_does_not_block_another_run(self):
        entered = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        service = ResultArchivalService(
            runs=self.runs, generator=_Generator(self.layout, entered=entered, release=release)
        )
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(service.archive, ArchivalRequest(RUN_ID, STAGE_AMPLIFIER), now=NOW)
            self.assertTrue(entered.wait(5))
            other = RunRepository(self.root)
            other_layout, _ = other.create_run(
                {"demo": True}, run_id="20261206T010204Z_abcdef12", now=CREATED_AT
            )
            file = other_layout.results_dir / "other.json"
            file.write_text("{}", encoding="utf-8")
            other.register_file("20261206T010204Z_abcdef12", file, now=NOW)
            release.set()
            future.result(timeout=5)
        self.assertEqual(len(self.runs.load_manifest("20261206T010204Z_abcdef12").outputs), 1)

    def test_late_publication_cannot_replace_completed_artifact(self):
        pending = ArtifactRecord(
            kind=ArtifactKind.CSV, status=ArtifactStatus.PENDING,
            source_result=AMPLIFIER_RESULT_PATH, created_at="now",
        )
        self.runs.mutate_manifest(
            RUN_ID, lambda manifest: manifest.with_artifact(pending, now=NOW),
            operation="test", now=NOW,
        )
        source = next(
            item for item in self.runs.load_manifest(RUN_ID).outputs
            if item.path == AMPLIFIER_RESULT_PATH
        )
        staged = self.layout.artifacts_dir / "first.tmp"
        staged.write_bytes(b"first")
        first = pending.transition_to(
            ArtifactStatus.COMPLETED, path="artifacts/amplifier.csv",
            sha256=hashlib.sha256(b"first").hexdigest(), size_bytes=5, now=NOW,
        )
        self.runs.publish_artifact(
            RUN_ID, first, "artifacts/first.tmp", expected=pending, source=source,
            operation="first", now=NOW,
        )
        late = self.layout.artifacts_dir / "late.tmp"
        late.write_bytes(b"late")
        second = pending.transition_to(
            ArtifactStatus.COMPLETED, path="artifacts/amplifier.csv",
            sha256=hashlib.sha256(b"late").hexdigest(), size_bytes=4, now=NOW,
        )
        with self.assertRaises(RunManifestConflictError):
            self.runs.publish_artifact(
                RUN_ID, second, "artifacts/late.tmp", expected=pending, source=source,
                operation="late", now=NOW,
            )
        self.assertEqual((self.layout.artifacts_dir / "amplifier.csv").read_bytes(), b"first")
        self.assertTrue(late.exists())

    def test_changed_source_reference_rejects_publication(self):
        entered = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        service = ResultArchivalService(
            runs=self.runs, generator=_Generator(self.layout, entered=entered, release=release)
        )
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(service.archive, ArchivalRequest(RUN_ID, STAGE_AMPLIFIER), now=NOW)
            self.assertTrue(entered.wait(5))
            source = self.runs.layout(RUN_ID).run_directory / AMPLIFIER_RESULT_PATH
            source.write_text('{"changed": true}', encoding="utf-8")
            self.runs.register_file(RUN_ID, source, stage=STAGE_AMPLIFIER, now=NOW)
            release.set()
            with self.assertRaises(RunManifestConflictError):
                future.result(timeout=5)
        self.assertFalse((self.layout.artifacts_dir / "amplifier.csv").exists())

    def test_changed_source_contents_reject_publication_without_reregistering(self):
        entered = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        service = ResultArchivalService(
            runs=self.runs, generator=_Generator(self.layout, entered=entered, release=release)
        )
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(service.archive, ArchivalRequest(RUN_ID, STAGE_AMPLIFIER), now=NOW)
            self.assertTrue(entered.wait(5))
            source = self.runs.layout(RUN_ID).run_directory / AMPLIFIER_RESULT_PATH
            # 只改正文，不改 manifest：发布锁内必须重新核验实际摘要。
            source.write_text('{"changed": true}', encoding="utf-8")
            release.set()
            with self.assertRaises(RunManifestConflictError):
                future.result(timeout=5)
        self.assertFalse((self.layout.artifacts_dir / "amplifier.csv").exists())
        self.assertFalse(list(self.layout.artifacts_dir.glob("*.tmp")))

    def test_invalid_artifact_transition_does_not_replace_final_file(self):
        failed = ArtifactRecord(
            kind=ArtifactKind.CSV, status=ArtifactStatus.FAILED,
            source_result=AMPLIFIER_RESULT_PATH, created_at="now", error="old failure",
        )
        self.runs.mutate_manifest(
            RUN_ID, lambda manifest: manifest.with_artifact(failed, now=NOW),
            operation="test", now=NOW,
        )
        source = next(
            item for item in self.runs.load_manifest(RUN_ID).outputs
            if item.path == AMPLIFIER_RESULT_PATH
        )
        final = self.layout.artifacts_dir / "amplifier.csv"
        final.write_bytes(b"published")
        staged = self.layout.artifacts_dir / "invalid.tmp"
        staged.write_bytes(b"new")
        completed = ArtifactRecord(
            kind=ArtifactKind.CSV, status=ArtifactStatus.COMPLETED,
            source_result=AMPLIFIER_RESULT_PATH, path="artifacts/amplifier.csv", created_at="now",
            sha256=hashlib.sha256(b"new").hexdigest(), size_bytes=3,
        )
        with self.assertRaises(ValueError):
            self.runs.publish_artifact(
                RUN_ID, completed, "artifacts/invalid.tmp", expected=failed, source=source,
                operation="invalid-transition", now=NOW,
            )
        self.assertEqual(final.read_bytes(), b"published")
        self.assertTrue(staged.is_file())
        self.assertEqual(
            self.runs.load_manifest(RUN_ID).find_artifact(
                ArtifactKind.CSV, source_result=AMPLIFIER_RESULT_PATH
            ),
            failed,
        )

    def test_manifest_failure_after_publication_is_explicit(self):
        self._archive(_Generator(self.layout))
        record = self.runs.load_manifest(RUN_ID).find_artifact(
            ArtifactKind.CSV, source_result=AMPLIFIER_RESULT_PATH
        )
        (self.layout.artifacts_dir / "amplifier.csv").unlink()
        staged = self.layout.artifacts_dir / "repair.tmp"
        staged.write_bytes(b"repaired")
        # 用同摘要内容完成一次正常修复，再单独注入 manifest 替换失败。
        original = _Generator(self.layout).generate(
            ArtifactGenerationRequest(
                RUN_ID, STAGE_AMPLIFIER, ArtifactKind.CSV, AMPLIFIER_RESULT_PATH, "artifacts/repair.tmp"
            )
        )
        with patch(
            "infrastructure.persistence.run_repository.save_run_manifest",
            side_effect=OSError("replace failed"),
        ):
            with self.assertRaises(RunRepositoryLockError) as caught:
                self.runs.publish_artifact(
                    RUN_ID, record, "artifacts/repair.tmp", expected=record,
                    source=next(
                        item for item in self.runs.load_manifest(RUN_ID).outputs
                        if item.path == AMPLIFIER_RESULT_PATH
                    ),
                    operation="repair", now=NOW,
                )
        self.assertEqual(caught.exception.commit_state, "unknown")
        self.assertEqual(record.sha256, original.sha256)
        self.assertTrue((self.layout.artifacts_dir / "amplifier.csv").is_file())

    def test_archival_has_no_historical_private_lock_table(self):
        import application.archival_service as module

        self.assertFalse(hasattr(module, "_RUN_LOCKS"))
        for index in range(20):
            run_id = f"20261206T020{index:03d}Z_abcdef12"
            self.runs.create_run({"demo": True}, run_id=run_id, now=CREATED_AT)
        self.assertFalse(hasattr(module, "_RUN_LOCKS"))


class PhaseCResultRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "runs"
        self.runs = RunRepository(self.root)
        self.runs.create_run({"demo": True}, run_id=RUN_ID, now=CREATED_AT)
        self.recorder = RunStageRecorder(self.runs, RUN_ID)
        self.recorder.start(STAGE_CABLE_LOSS, now=CREATED_AT)
        identity = generate_measurement_id()
        raw = b'{"measurement_id":"' + identity.encode("ascii") + b'"}'
        path = Path(temporary.name) / "test_results" / "cable_loss" / f"{identity}.json"
        path.parent.mkdir(parents=True)
        path.write_bytes(raw)
        self.reference = StageResultReference(
            MeasurementStage.CABLE_LOSS, identity, path,
            hashlib.sha256(raw).hexdigest(), len(raw),
        )
        self.recorder.stage_results = _StageResults(self.reference, raw)

    def _failed_registration(self):
        with patch(
            "infrastructure.persistence.run_repository.save_run_manifest",
            side_effect=OSError("disk full"),
        ):
            with self.assertRaises(OSError):
                self.recorder.complete_with_stage_result(STAGE_CABLE_LOSS, self.reference)
        error = StageResultNotRecorded(
            STAGE_CABLE_LOSS, self.reference, "disk full", run_id=RUN_ID,
            result_path="inputs/cable_loss.json", cause=OSError("disk full"),
        )
        self.recorder.fail(STAGE_CABLE_LOSS, str(error), now=NOW)
        return error

    def test_retry_replays_only_bookkeeping_and_is_idempotent(self):
        error = self._failed_registration()
        before = self.reference.path.read_bytes()
        self.recorder.retry_stage_result(error, now=NOW)
        pointer = (self.runs.layout(RUN_ID).run_directory / "inputs/cable_loss.json").read_bytes()
        self.recorder.retry_stage_result(error, now=NOW)
        self.assertEqual(self.reference.path.read_bytes(), before)
        self.assertEqual(
            (self.runs.layout(RUN_ID).run_directory / "inputs/cable_loss.json").read_bytes(), pointer
        )
        manifest = self.runs.load_manifest(RUN_ID)
        self.assertIs(manifest.stage(STAGE_CABLE_LOSS).status, StageStatus.COMPLETED)
        self.assertIs(manifest.status, RunStatus.RUNNING)

    def test_run_only_failure_retries_without_rewriting_stage_files(self):
        error = self._failed_registration()
        self.recorder.retry_stage_result(error, now=NOW)
        self.recorder.skip("driver_mapping", now=NOW)
        self.recorder.skip(STAGE_AMPLIFIER, now=NOW)
        pointer = self.runs.layout(RUN_ID).run_directory / "inputs/cable_loss.json"
        before = pointer.read_bytes()
        with patch.object(self.recorder, "complete_run", side_effect=OSError("busy")):
            with self.assertRaises(OSError):
                self.recorder.complete_run()
        run_error = StageResultNotRecorded(
            STAGE_CABLE_LOSS, self.reference, "busy", run_id=RUN_ID,
            result_path="inputs/cable_loss.json", operation="complete_run",
            cause=OSError("busy"),
        )
        self.recorder.retry_stage_result(run_error, now=NOW)
        self.assertEqual(pointer.read_bytes(), before)
        self.recorder.complete_run(now=NOW)
        self.assertIs(self.runs.load_manifest(RUN_ID).status, RunStatus.COMPLETED)

    def test_retry_rejects_a_different_completed_result(self):
        error = self._failed_registration()
        self.recorder.retry_stage_result(error, now=NOW)
        identity = generate_measurement_id()
        other = replace(
            self.reference,
            measurement_id=identity,
            path=self.reference.path.with_name(f"{identity}.json"),
        )
        different = StageResultNotRecorded(
            STAGE_CABLE_LOSS, other, "different", run_id=RUN_ID,
            result_path="inputs/cable_loss.json",
        )
        with self.assertRaises(ValueError):
            self.recorder.retry_stage_result(different, now=NOW)

    def test_concurrent_recovery_failure_preserves_files_reused_by_success(self):
        error = StageResultNotRecorded(
            STAGE_CABLE_LOSS, self.reference, "split registration failed", run_id=RUN_ID,
            result_path="inputs/cable_loss.json",
            extra_files={"results/cable_loss_split.json": {"points": []}},
        )
        original_register = self.runs.register_file
        completed = False

        def register_then_complete(run_id, path, **kwargs):
            nonlocal completed
            reference = original_register(run_id, path, **kwargs)
            if str(path).endswith("cable_loss_split.json") and not completed:
                # 模拟另一恢复调用已复用刚登记的文件并完成阶段，随后本调用才失败。
                self.recorder.retry_stage_result(error, now=NOW)
                completed = True
                raise OSError("late registration failure")
            return reference

        with patch.object(self.runs, "register_file", side_effect=register_then_complete):
            with self.assertRaises(OSError):
                self.recorder.retry_stage_result(error, now=NOW)
        self.assertTrue(completed)
        manifest = self.runs.load_manifest(RUN_ID)
        self.assertIs(manifest.stage(STAGE_CABLE_LOSS).status, StageStatus.COMPLETED)
        pointer = self.runs.layout(RUN_ID).run_directory / "inputs/cable_loss.json"
        split = self.runs.layout(RUN_ID).run_directory / "results/cable_loss_split.json"
        self.assertTrue(pointer.is_file())
        self.assertTrue(split.is_file())
        self.assertIn("inputs/cable_loss.json", {item.path for item in manifest.inputs})
        self.assertIn("results/cable_loss_split.json", {item.path for item in manifest.outputs})

    def test_failed_replay_discards_only_unregistered_files(self):
        error = StageResultNotRecorded(
            STAGE_CABLE_LOSS, self.reference, "split registration failed", run_id=RUN_ID,
            result_path="inputs/cable_loss.json",
            extra_files={"results/cable_loss_split.json": {"points": []}},
        )
        original_register = self.runs.register_file

        def fail_split_registration(run_id, path, **kwargs):
            if str(path).endswith("cable_loss_split.json"):
                raise OSError("split registration failed")
            return original_register(run_id, path, **kwargs)

        with patch.object(self.runs, "register_file", side_effect=fail_split_registration):
            with self.assertRaises(OSError):
                self.recorder.retry_stage_result(error, now=NOW)
        run_directory = self.runs.layout(RUN_ID).run_directory
        self.assertTrue((run_directory / "inputs/cable_loss.json").is_file())
        self.assertFalse((run_directory / "results/cable_loss_split.json").exists())
        # 已登记的指针保留下次重放；原异常身份仍可恢复阶段。
        self.recorder.retry_stage_result(error, now=NOW)
        self.assertIs(self.runs.load_manifest(RUN_ID).stage(STAGE_CABLE_LOSS).status, StageStatus.COMPLETED)

    def test_unrelated_failure_terminal_is_not_overwritten(self):
        error = self._failed_registration()
        unrelated = StageResultNotRecorded(
            STAGE_CABLE_LOSS, self.reference, "other", run_id=RUN_ID,
            result_path="inputs/cable_loss.json",
        )
        with self.assertRaises(ValueError):
            self.recorder.retry_stage_result(unrelated, now=NOW)
        self.assertIs(self.runs.load_manifest(RUN_ID).stage(STAGE_CABLE_LOSS).status, StageStatus.FAILED)


class S42ShortPublishMultiStageTests(unittest.TestCase):
    def test_missing_pointer_registration_keeps_records_unpublished(self):
        """未在 manifest 登记来源时，短发布拒绝并保留记录原状态且不残留正式 CSV。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "runs"
            runs = RunRepository(root)
            layout, _ = runs.create_run({"run_id": RUN_ID}, run_id=RUN_ID, now=CREATED_AT)
            rec = RunStageRecorder(runs, RUN_ID)
            rec.skip(STAGE_CABLE_LOSS, now=CREATED_AT)
            rec.start(STAGE_AMPLIFIER, now=CREATED_AT)
            rec.complete(
                STAGE_AMPLIFIER, {"run_id": RUN_ID},
                result_path=AMPLIFIER_RESULT_PATH, now=CREATED_AT,
            )
            # 把来源引用从 outputs 移除（模拟未登记正式结果引用），使 publish_artifact 的 source 复核失败。
            manifest = runs.load_manifest(RUN_ID)
            runs.mutate_manifest(
                RUN_ID,
                lambda m: replace(m, outputs=tuple(o for o in m.outputs if o.path != AMPLIFIER_RESULT_PATH)),
                operation="test-drop-source-ref",
                now=NOW,
            )
            with self.assertRaises((RunManifestConflictError, ValueError)):
                ResultArchivalService(runs=runs, generator=_Generator(layout)).archive(
                    ArchivalRequest(RUN_ID, STAGE_AMPLIFIER), now=NOW
                )
            self.assertEqual(runs.load_manifest(RUN_ID).artifacts, manifest.artifacts)


if __name__ == "__main__":
    unittest.main()
