"""PG-01 B-1/B-3：可重复交错、mutation 提交内核与旧写入口兼容性。"""

from __future__ import annotations

import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from application.ports.run_repository import (
    RecursiveManifestMutationError,
    RunManifestBaselineError,
    RunManifestConflictError,
    RunRepositoryBusyError,
    RunRepositoryLockError,
)
from domain.run.models import (
    AMPLIFIER_RESULT_PATH,
    CABLE_LOSS_INPUT_PATH,
    STAGE_AMPLIFIER,
    STAGE_CABLE_LOSS,
    ArtifactKind,
    ArtifactRecord,
    ArtifactStatus,
    FileReference,
    RunStatus,
    StageStatus,
)
from infrastructure.persistence.run_coordinator import RunCoordinator
from infrastructure.persistence.run_directory import save_run_manifest
from infrastructure.persistence.run_repository import RunRepository


RUN_ID = "20261022T153000Z_a1b2c3d4"
OTHER_ID = "20261022T160000Z_deadbeef"
CREATED_AT = datetime(2026, 10, 22, 15, 30, tzinfo=timezone.utc)
STARTED_AT = datetime(2026, 10, 22, 15, 32, tzinfo=timezone.utc)
CONFIG = {"test_plan": {"name": "demo"}}


def _reference(path: str, digit: str) -> FileReference:
    return FileReference(path=path, sha256=digit * 64, size_bytes=16)


class ManifestMutationTests(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name) / "runs"
        self.repository = RunRepository(self.root)
        self.layout, self.initial = self.repository.create_run(
            CONFIG, run_id=RUN_ID, now=CREATED_AT
        )

    def test_two_interleaved_mutations_preserve_both_changes(self):
        barrier = threading.Barrier(2)
        first = _reference("results/first.json", "a")
        second = _reference("results/second.json", "b")

        def mutate(reference):
            def apply(manifest):
                return replace(manifest, outputs=manifest.outputs + (reference,))

            barrier.wait(timeout=5)
            return self.repository.mutate_manifest(
                RUN_ID, apply, operation="concurrent-mutation", now=STARTED_AT
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(mutate, (first, second)))

        self.assertEqual({item.updated_at for item in results}, {"2026-10-22T15:32:00Z"})
        loaded = self.repository.load_manifest(RUN_ID)
        self.assertCountEqual(loaded.outputs, (first, second))

    def test_stale_legacy_snapshot_conflicts_instead_of_losing_update(self):
        left_repository = RunRepository(self.root)
        right_repository = RunRepository(self.root)
        left_base = left_repository.load_manifest(RUN_ID)
        right_base = right_repository.load_manifest(RUN_ID)
        left = _reference("results/left.json", "a")
        right = _reference("results/right.json", "b")
        barrier = threading.Barrier(2)

        def update(repository, base, reference):
            barrier.wait(timeout=5)
            try:
                return repository.update_manifest(
                    RUN_ID,
                    replace(base, outputs=(reference,)),
                    baseline=base,
                    operation="stale-legacy-write",
                    now=STARTED_AT,
                )
            except RunManifestConflictError as error:
                return error

        with ThreadPoolExecutor(max_workers=2) as pool:
            left_future = pool.submit(update, left_repository, left_base, left)
            right_future = pool.submit(update, right_repository, right_base, right)
            results = (left_future.result(), right_future.result())

        conflicts = [item for item in results if isinstance(item, RunManifestConflictError)]
        self.assertEqual(len(conflicts), 1, "必须恰好一个旧快照显式冲突")
        conflict = conflicts[0]
        self.assertEqual(conflict.run_id, RUN_ID)
        self.assertEqual(conflict.operation, "stale-legacy-write")
        self.assertIn(RUN_ID, str(conflict))
        self.assertIn("stale-legacy-write", str(conflict))
        self.assertTrue(conflict.manifest_summary["available"])

        loaded = self.repository.load_manifest(RUN_ID)
        self.assertEqual(len(loaded.outputs), 1, "旧整文档写入口只允许胜者提交")
        self.assertIn(loaded.outputs[0], (left, right))

    def test_same_repository_threads_keep_independent_actual_baselines(self):
        repository = self.repository
        left = _reference("results/left-thread.json", "a")
        right = _reference("results/right-thread.json", "b")
        barrier = threading.Barrier(2)

        def update(reference):
            baseline = repository.load_manifest(RUN_ID)
            barrier.wait(timeout=5)
            try:
                return repository.update_manifest(
                    RUN_ID,
                    replace(baseline, outputs=(reference,)),
                    operation="same-instance-stale-write",
                    baseline=baseline,
                    now=STARTED_AT,
                )
            except RunManifestConflictError as error:
                return error

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(update, (left, right)))

        self.assertEqual(
            sum(isinstance(item, RunManifestConflictError) for item in results), 1
        )
        self.assertEqual(len(repository.load_manifest(RUN_ID).outputs), 1)

    def test_unobserved_legacy_document_requires_an_actual_baseline(self):
        unobserved = RunRepository(self.root)
        changed = replace(self.initial, notes="no baseline")
        with self.assertRaises(RunManifestBaselineError):
            unobserved.update_manifest(RUN_ID, changed, operation="missing-baseline")
        self.assertEqual(self.repository.load_manifest(RUN_ID), self.initial)

    def test_discard_file_manifest_failure_restores_file_and_reference(self):
        result = self.layout.results_dir / "registered.json"
        result.write_text('{"ok": true}', encoding="utf-8")
        self.repository.register_file(RUN_ID, result)
        before = self.layout.manifest_path.read_bytes()
        with patch(
            "infrastructure.persistence.run_repository.save_run_manifest",
            side_effect=OSError("manifest failed"),
        ):
            with self.assertRaisesRegex(OSError, "manifest failed"):
                self.repository.discard_file(RUN_ID, "results/registered.json")
        self.assertTrue(result.is_file())
        self.assertEqual(self.layout.manifest_path.read_bytes(), before)
        self.assertEqual(len(self.repository.load_manifest(RUN_ID).outputs), 1)

    def test_interrupted_file_discard_recovers_original_reference(self):
        result = self.layout.results_dir / "recover.json"
        result.write_text('{"ok": true}', encoding="utf-8")
        self.repository.register_file(RUN_ID, result)
        with patch(
            "infrastructure.persistence.run_repository.save_run_manifest",
            side_effect=KeyboardInterrupt("simulated crash"),
        ):
            with self.assertRaises(KeyboardInterrupt):
                self.repository.discard_file(RUN_ID, "results/recover.json")
        self.assertFalse(result.exists())
        self.assertEqual(len(self.repository.recover_interrupted_deletions()), 1)
        self.assertTrue(result.is_file())
        self.assertEqual(len(self.repository.load_manifest(RUN_ID).outputs), 1)

    def test_discard_run_stale_baseline_preserves_started_run(self):
        baseline = self.repository.load_manifest(RUN_ID)
        self.repository.mutate_manifest(
            RUN_ID,
            lambda manifest: manifest.with_status(RunStatus.RUNNING),
            operation="start",
        )
        with self.assertRaises(RunManifestConflictError):
            self.repository.discard_run(RUN_ID, expected_manifest=baseline)
        self.assertTrue(self.layout.run_directory.is_dir())

    def test_interrupted_run_deletion_is_recoverable(self):
        with patch(
            "infrastructure.persistence.run_repository.shutil.rmtree",
            side_effect=OSError("cleanup failed"),
        ):
            with self.assertRaises(RunRepositoryLockError):
                self.repository.discard_run(RUN_ID)
        self.assertFalse(self.layout.run_directory.exists())
        with self.assertRaises(RunRepositoryLockError):
            self.repository.create_run(CONFIG, run_id=RUN_ID)
        self.assertEqual(len(self.repository.recover_interrupted_deletions()), 1)
        self.repository.create_run(CONFIG, run_id=RUN_ID)

    def test_missing_run_does_not_create_control_directory(self):
        root = Path(self._temporary.name) / "missing" / "runs"
        repository = RunRepository(root)
        manifest = replace(self.initial, notes="ghost")
        with self.assertRaises(FileNotFoundError):
            repository.update_manifest(RUN_ID, manifest, operation="missing-run")
        self.assertFalse((root.parent / ".run-control").exists())

    def test_create_run_returned_manifest_is_a_valid_baseline(self):
        changed = replace(self.initial, notes="from-create")
        committed = self.repository.update_manifest(
            RUN_ID, changed, baseline=self.initial, operation="create-baseline", now=STARTED_AT
        )
        self.assertEqual(committed.notes, "from-create")

    def test_callback_failure_leaves_original_manifest_bytes_unchanged(self):
        before = self.layout.manifest_path.read_bytes()

        def fail(_manifest):
            raise RuntimeError("mutation failed")

        with self.assertRaisesRegex(RuntimeError, "mutation failed"):
            self.repository.mutate_manifest(RUN_ID, fail, operation="failing-mutation")
        self.assertEqual(self.layout.manifest_path.read_bytes(), before)

    def test_atomic_replace_failure_keeps_old_manifest_and_releases_lock(self):
        before = self.layout.manifest_path.read_bytes()

        def annotate(manifest):
            return replace(manifest, notes="committed-once")

        with patch(
            "infrastructure.filesystem.atomic_json.os.replace",
            side_effect=OSError("replace failed"),
        ):
            with self.assertRaisesRegex(OSError, "replace failed"):
                self.repository.mutate_manifest(
                    RUN_ID, annotate, operation="replace-failure", now=STARTED_AT
                )
        self.assertEqual(self.layout.manifest_path.read_bytes(), before)
        committed = self.repository.mutate_manifest(
            RUN_ID, annotate, operation="replace-retry", now=STARTED_AT
        )
        self.assertEqual(committed.notes, "committed-once")

    def test_expected_status_conflict_is_explicit_and_diagnostic(self):
        with self.assertRaises(RunManifestConflictError) as raised:
            self.repository.mutate_manifest(
                RUN_ID,
                lambda manifest: manifest,
                operation="expected-running",
                expected_status=RunStatus.RUNNING,
            )
        error = raised.exception
        self.assertEqual(error.run_id, RUN_ID)
        self.assertEqual(error.operation, "expected-running")
        self.assertIn("created", str(error))
        self.assertIn("running", str(error))
        self.assertTrue(error.manifest_summary["available"])

    def test_illegal_run_transition_through_replace_is_rejected(self):
        before = self.layout.manifest_path.read_bytes()
        with self.assertRaisesRegex(ValueError, "状态不允许"):
            self.repository.mutate_manifest(
                RUN_ID,
                lambda manifest: replace(manifest, status=RunStatus.COMPLETED),
                operation="illegal-run-transition",
            )
        self.assertEqual(self.layout.manifest_path.read_bytes(), before)

    def test_illegal_stage_transition_through_replace_is_rejected(self):
        def illegal(manifest):
            stage = replace(
                manifest.stage(STAGE_CABLE_LOSS),
                status=StageStatus.COMPLETED,
                result=CABLE_LOSS_INPUT_PATH,
            )
            return replace(manifest, stages={**manifest.stages, STAGE_CABLE_LOSS: stage})

        # 结构合法的 completed 记录仍不能绕过 pending→running→completed 转换表。
        with self.assertRaisesRegex(ValueError, "状态不允许"):
            self.repository.mutate_manifest(RUN_ID, illegal, operation="illegal-stage-transition")

    def test_artifact_transitions_follow_domain_table(self):
        failed = ArtifactRecord(
            kind=ArtifactKind.CSV,
            status=ArtifactStatus.FAILED,
            source_result=AMPLIFIER_RESULT_PATH,
            error="generation failed",
        )
        self.repository.mutate_manifest(
            RUN_ID,
            lambda manifest: manifest.with_artifact(failed, now=STARTED_AT),
            operation="add-failed-artifact",
            now=STARTED_AT,
        )
        completed = ArtifactRecord(
            kind=ArtifactKind.CSV,
            status=ArtifactStatus.COMPLETED,
            path="artifacts/amplifier.csv",
            source_result=AMPLIFIER_RESULT_PATH,
            sha256="a" * 64,
            size_bytes=10,
        )
        with self.assertRaisesRegex(ValueError, "状态不允许"):
            self.repository.mutate_manifest(
                RUN_ID,
                lambda manifest: replace(manifest, artifacts=(completed,)),
                operation="illegal-artifact-transition",
                now=STARTED_AT,
            )

    def test_same_status_completed_artifact_cannot_be_rewritten(self):
        completed = ArtifactRecord(
            kind=ArtifactKind.CSV,
            status=ArtifactStatus.COMPLETED,
            path="artifacts/amplifier.csv",
            source_result=AMPLIFIER_RESULT_PATH,
            sha256="a" * 64,
            size_bytes=10,
        )
        self.repository.mutate_manifest(
            RUN_ID,
            lambda manifest: manifest.with_artifact(completed, now=STARTED_AT),
            operation="add-completed-artifact",
            now=STARTED_AT,
        )
        with self.assertRaisesRegex(ValueError, "同状态记录不得改写"):
            self.repository.mutate_manifest(
                RUN_ID,
                lambda manifest: replace(
                    manifest,
                    artifacts=(replace(completed, sha256="b" * 64),),
                ),
                operation="rewrite-completed-artifact",
                now=STARTED_AT,
            )

    def test_completed_stage_result_cannot_be_rewritten_in_place(self):
        self.repository.mutate_manifest(
            RUN_ID,
            lambda manifest: manifest.transition_stage(
                STAGE_AMPLIFIER, StageStatus.RUNNING, now=STARTED_AT
            ),
            operation="start-stage",
            now=STARTED_AT,
        )
        self.repository.mutate_manifest(
            RUN_ID,
            lambda manifest: manifest.transition_stage(
                STAGE_AMPLIFIER,
                StageStatus.COMPLETED,
                result=AMPLIFIER_RESULT_PATH,
                now=STARTED_AT,
            ),
            operation="complete-stage",
            now=STARTED_AT,
        )
        with self.assertRaisesRegex(ValueError, "终态记录不得改写"):
            self.repository.mutate_manifest(
                RUN_ID,
                lambda manifest: replace(
                    manifest,
                    stages={
                        **manifest.stages,
                        STAGE_AMPLIFIER: replace(
                            manifest.stage(STAGE_AMPLIFIER),
                            result="results/other.json",
                        ),
                    },
                ),
                operation="rewrite-completed-stage",
                now=STARTED_AT,
            )

    def test_mutation_rejects_changed_identity_schema_and_config(self):
        mutations = (
            lambda manifest: replace(manifest, run_id=OTHER_ID),
            lambda manifest: replace(manifest, created_at="2000-01-01T00:00:00Z"),
            lambda manifest: replace(manifest, schema_version=1),
            lambda manifest: replace(manifest, config=None),
        )
        for mutation in mutations:
            with self.subTest(mutation=mutation):
                with self.assertRaises((TypeError, ValueError)):
                    self.repository.mutate_manifest(
                        RUN_ID, mutation, operation="invalid-mutation"
                    )

    def test_same_run_and_cross_run_recursive_writes_are_rejected(self):
        other = RunRepository(self.root)
        other.create_run(CONFIG, run_id=OTHER_ID, now=CREATED_AT)

        def same_run(_manifest):
            return self.repository.load_manifest(RUN_ID)

        # 读取允许；真正递归提交必须失败。
        def recursive_same_run(_manifest):
            return self.repository.mutate_manifest(
                RUN_ID, lambda current: current, operation="nested"
            )

        def recursive_cross_run(_manifest):
            other.write_run_json(OTHER_ID, "results/nested.json", {"x": 1})
            return self.repository.load_manifest(RUN_ID)

        self.repository.mutate_manifest(
            RUN_ID, same_run, operation="read-only-callback", now=STARTED_AT
        )
        with self.assertRaises(RecursiveManifestMutationError):
            self.repository.mutate_manifest(
                RUN_ID, recursive_same_run, operation="outer-same"
            )
        with self.assertRaises(RecursiveManifestMutationError):
            self.repository.mutate_manifest(
                RUN_ID, recursive_cross_run, operation="outer-cross"
            )
        self.assertFalse((other.root / OTHER_ID / "results/nested.json").exists())

    def test_same_thread_stale_object_cannot_reuse_a_newer_cached_baseline(self):
        base = self.repository.load_manifest(RUN_ID)
        self.repository.update_manifest(
            RUN_ID,
            replace(base, notes="first"),
            baseline=base,
            operation="first",
        )
        with self.assertRaises(RunManifestBaselineError):
            self.repository.update_manifest(
                RUN_ID,
                replace(base, product_name="stale"),
                operation="stale-second",
            )
        self.assertEqual(self.repository.load_manifest(RUN_ID).notes, "first")
        self.assertIsNone(self.repository.load_manifest(RUN_ID).product_name)

    def test_legacy_update_uses_the_same_invariants_as_mutation(self):
        base = self.repository.load_manifest(RUN_ID)
        invalid = replace(base, created_at="2000-01-01T00:00:00Z")
        with self.assertRaisesRegex(ValueError, "创建时间"):
            self.repository.update_manifest(RUN_ID, invalid, baseline=base)
        running = base.with_status(RunStatus.RUNNING, now=STARTED_AT)
        self.repository.update_manifest(RUN_ID, running, baseline=base)
        base = self.repository.load_manifest(RUN_ID)
        invalid = replace(base, status=RunStatus.COMPLETED)
        with self.assertRaisesRegex(ValueError, "未完成阶段"):
            self.repository.update_manifest(RUN_ID, invalid, baseline=base)

    def test_v1_manifest_remains_readable_and_mutable_with_existing_upgrade(self):
        v1 = replace(self.initial, schema_version=1, artifacts=())
        save_run_manifest(self.layout.manifest_path, v1)
        reader = RunRepository(self.root)
        self.assertEqual(reader.load_manifest(RUN_ID).schema_version, 2)
        committed = reader.mutate_manifest(
            RUN_ID,
            lambda manifest: replace(manifest, notes="v1-compatible"),
            operation="mutate-v1",
            now=STARTED_AT,
        )
        self.assertEqual(committed.schema_version, 2)
        self.assertEqual(committed.notes, "v1-compatible")

    def test_busy_timeout_contains_run_operation_and_final_manifest_summary(self):
        with RunCoordinator(timeout=1).hold(
            self.root, RUN_ID, operation="external-holder"
        ):
            with self.assertRaises(RunRepositoryBusyError) as raised:
                self.repository.mutate_manifest(
                    RUN_ID,
                    lambda manifest: manifest,
                    operation="blocked-mutation",
                    timeout=0.02,
                )
        error = raised.exception
        self.assertEqual(error.run_id, RUN_ID)
        self.assertEqual(error.operation, "blocked-mutation")
        self.assertTrue(error.manifest_summary["available"])
        self.assertIn(RUN_ID, str(error))
        self.assertIn("blocked-mutation", str(error))
        self.assertIn("最终 manifest 摘要", str(error))


if __name__ == "__main__":
    unittest.main()
