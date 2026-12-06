"""PG-01 B-1/C/D-2：固定交错的运行提交与删除认领回归测试。"""

from __future__ import annotations

import hashlib
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from application.archival_service import ResultArchivalService
from application.ports.run_repository import RunManifestConflictError
from application.run_stages import RunStageRecorder
from domain.run.models import (
    AMPLIFIER_RESULT_PATH,
    STAGE_AMPLIFIER,
    STAGE_CABLE_LOSS,
    ArtifactKind,
    ArtifactRecord,
    ArtifactStatus,
    StageStatus,
)
from infrastructure.persistence.run_deletion import FileRunDeletion
from infrastructure.persistence.run_repository import RunRepository


RUN_ID = "20261022T153000Z_a1b2c3d4"
CREATED_AT = datetime(2026, 10, 22, 15, 30, tzinfo=timezone.utc)
STARTED_AT = datetime(2026, 10, 22, 15, 32, tzinfo=timezone.utc)
FINISHED_AT = datetime(2026, 10, 22, 15, 40, tzinfo=timezone.utc)
CONFIG = {"test_plan": {"name": "demo"}}


class _BarrierRepository(RunRepository):
    def __init__(self, root: Path, barrier: threading.Barrier, operations):
        super().__init__(root)
        self.barrier = barrier
        self.operations = operations

    def commit_stage_files(self, run_id, stage, files, **kwargs):
        if f"complete:{stage}" in self.operations:
            self.barrier.wait(timeout=5)
        return super().commit_stage_files(run_id, stage, files, **kwargs)

    def mutate_manifest(self, run_id, mutation, *, operation, **kwargs):
        if operation in self.operations:
            self.barrier.wait(timeout=5)
        return super().mutate_manifest(run_id, mutation, operation=operation, **kwargs)


class RunInterleavingTests(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name) / "runs"
        self.repository = RunRepository(self.root)
        self.layout, _ = self.repository.create_run(CONFIG, run_id=RUN_ID, now=CREATED_AT)

    def test_stage_start_and_file_registration_merge_both_changes(self):
        result = self.layout.results_dir / "stage-start.json"
        result.write_text('{"ok": true}', encoding="utf-8")
        barrier = threading.Barrier(2)
        recorder = RunStageRecorder(
            _BarrierRepository(self.root, barrier, {"start:cable_loss"}), RUN_ID
        )
        file_repository = _BarrierRepository(self.root, barrier, {"register_file"})
        with ThreadPoolExecutor(max_workers=2) as pool:
            left = pool.submit(recorder.start, STAGE_CABLE_LOSS, now=STARTED_AT)
            right = pool.submit(
                file_repository.register_file, RUN_ID, result,
                stage=STAGE_CABLE_LOSS, now=STARTED_AT,
            )
            left.result()
            right.result()
        loaded = self.repository.load_manifest(RUN_ID)
        self.assertIs(loaded.stage(STAGE_CABLE_LOSS).status, StageStatus.RUNNING)
        self.assertEqual(len(loaded.outputs), 1)
        self.assertEqual(loaded.outputs[0].sha256, hashlib.sha256(result.read_bytes()).hexdigest())

    def test_stage_completion_and_archive_merge_both_changes(self):
        recorder = RunStageRecorder(self.repository, RUN_ID)
        recorder.start(STAGE_AMPLIFIER, now=STARTED_AT)
        recorder.complete(
            STAGE_AMPLIFIER, {"measurement": "amplifier"},
            result_path=AMPLIFIER_RESULT_PATH, now=FINISHED_AT,
        )
        recorder.start(STAGE_CABLE_LOSS, now=STARTED_AT)
        artifact_path = "artifacts/amplifier.csv"
        artifact_file = self.layout.run_directory / artifact_path
        artifact_file.parent.mkdir(parents=True, exist_ok=True)
        payload = b"csv:amplifier"
        artifact_file.write_bytes(payload)
        artifact = ArtifactRecord(
            kind=ArtifactKind.CSV, status=ArtifactStatus.COMPLETED,
            path=artifact_path, source_result=AMPLIFIER_RESULT_PATH,
            sha256=hashlib.sha256(payload).hexdigest(), size_bytes=len(payload),
        )
        barrier = threading.Barrier(2)
        stage_recorder = RunStageRecorder(
            _BarrierRepository(self.root, barrier, {"complete:cable_loss"}), RUN_ID
        )
        archive_repository = _BarrierRepository(self.root, barrier, {"archive"})
        archive = ResultArchivalService(runs=archive_repository)
        with ThreadPoolExecutor(max_workers=2) as pool:
            left = pool.submit(
                stage_recorder.complete, STAGE_CABLE_LOSS, {"loss_db": 1.5}, now=FINISHED_AT
            )
            right = pool.submit(
                archive_repository.mutate_manifest, RUN_ID,
                lambda manifest: manifest.with_artifact(artifact, now=FINISHED_AT),
                operation="archive", now=FINISHED_AT,
            )
            left.result()
            right.result()
        loaded = self.repository.load_manifest(RUN_ID)
        self.assertIs(loaded.stage(STAGE_CABLE_LOSS).status, StageStatus.COMPLETED)
        self.assertEqual(loaded.artifacts, (artifact,))
        self.repository.verify_artifact(RUN_ID, artifact)

    def test_delete_and_start_share_claim_boundary(self):
        checked = threading.Event()
        continue_delete = threading.Event()
        errors: list[BaseException] = []

        class _PausingDeletionRepository(RunRepository):
            def load_manifest(self, run_id):
                manifest = super().load_manifest(run_id)
                checked.set()
                if not continue_delete.wait(5):
                    raise TimeoutError("delete continuation timeout")
                return manifest

        deletion = FileRunDeletion(runs=_PausingDeletionRepository(self.root))
        thread = threading.Thread(
            target=lambda: self._delete_quietly(deletion, errors)
        )
        thread.start()
        self.assertTrue(checked.wait(5))
        try:
            recorder = RunStageRecorder(RunRepository(self.root), RUN_ID)
            recorder.start(STAGE_CABLE_LOSS, now=STARTED_AT)
        finally:
            continue_delete.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], RunManifestConflictError)
        self.assertTrue(self.layout.run_directory.is_dir())
        self.assertIs(
            self.repository.load_manifest(RUN_ID).stage(STAGE_CABLE_LOSS).status,
            StageStatus.RUNNING,
        )

    @staticmethod
    def _delete_quietly(deletion, errors):
        try:
            deletion.delete_run(RUN_ID)
        except BaseException as error:
            errors.append(error)


if __name__ == "__main__":
    unittest.main()
