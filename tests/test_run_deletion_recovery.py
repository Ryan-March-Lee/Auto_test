"""运行删除认领、文件撤销重放与多文件阶段提交回归。"""

from __future__ import annotations

import tempfile
import threading
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from application.dto.run_deletion import RunDeletionOutcome
from application.ports.run_repository import RunRepositoryLockError
from application.run_history_service import RunHistoryService
from application.run_stages import RunStageRecorder
from domain.run.models import RunStatus, StageStatus
from infrastructure.persistence.operation_log import append_event, iter_operations
from infrastructure.persistence.resume_session_lock import hold_session_lock
from infrastructure.persistence.run_coordinator import run_lock_identity
from infrastructure.persistence.run_deletion import FileRunDeletion
from infrastructure.filesystem.atomic_json import publish_file_no_replace
from infrastructure.persistence.run_repository import RunRepository, load_run_manifest
from infrastructure.persistence.terminal_accounting import FileTerminalAccounting
from application.ports.terminal_accounting import TerminalAccountingError, TerminalRecoveryConflict


RUN_ID = "20261022T153000Z_a1b2c3d4"
NOW = datetime(2026, 10, 22, 15, 30, tzinfo=timezone.utc)


class PhaseDDeletionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "runs"
        self.runs = RunRepository(self.root)
        self.layout, _ = self.runs.create_run({"demo": True}, run_id=RUN_ID, now=NOW)

    def test_bad_manifest_fails_closed_and_batch_continues(self):
        bad_layout, _ = self.runs.create_run({"demo": True}, run_id="broken", now=NOW)
        bad_layout.manifest_path.write_text("{bad", encoding="utf-8")
        statuses = SimpleNamespace(
            list_run_summaries=lambda: [
                SimpleNamespace(run_id="broken", run_status=RunStatus.CREATED),
                SimpleNamespace(run_id=RUN_ID, run_status=RunStatus.CREATED),
            ]
        )
        service = RunHistoryService(statuses=statuses, deletions=FileRunDeletion(runs=self.runs))
        outcome = service.delete_runs(["broken", RUN_ID])
        self.assertIsInstance(outcome, RunDeletionOutcome)
        self.assertTrue(bad_layout.run_directory.is_dir())
        self.assertEqual(outcome.deleted_run_ids, (RUN_ID,))
        self.assertEqual(tuple(item.run_id for item in outcome.failures), ("broken",))

    def test_running_manifest_is_never_deleted(self):
        self.runs.mutate_manifest(
            RUN_ID, lambda manifest: manifest.with_status(RunStatus.RUNNING), operation="start"
        )
        with self.assertRaisesRegex(ValueError, "正在进行"):
            FileRunDeletion(runs=self.runs).delete_run(RUN_ID)
        self.assertTrue(self.layout.run_directory.is_dir())

    def test_missing_manifest_is_preserved(self):
        self.layout.manifest_path.unlink()
        with self.assertRaises(FileNotFoundError):
            FileRunDeletion(runs=self.runs).delete_run(RUN_ID)
        self.assertTrue(self.layout.run_directory.is_dir())

    def test_run_delete_intent_failure_preserves_directory(self):
        with patch(
            "infrastructure.persistence.run_repository.append_event",
            side_effect=OSError("control disk full"),
        ):
            with self.assertRaisesRegex(OSError, "control disk full"):
                self.runs.discard_run(RUN_ID)
        self.assertTrue(self.layout.run_directory.is_dir())
        self.assertTrue(self.layout.manifest_path.is_file())

    def test_intent_write_failure_preserves_file_and_manifest(self):
        target = self.layout.results_dir / "result.json"
        target.write_text('{"ok": true}', encoding="utf-8")
        self.runs.register_file(RUN_ID, target)
        manifest = self.layout.manifest_path.read_bytes()
        with patch(
            "infrastructure.persistence.run_repository.append_event",
            side_effect=OSError("control disk full"),
        ):
            with self.assertRaisesRegex(OSError, "control disk full"):
                self.runs.discard_file(RUN_ID, "results/result.json")
        self.assertEqual(target.read_text(encoding="utf-8"), '{"ok": true}')
        self.assertEqual(self.layout.manifest_path.read_bytes(), manifest)

    def test_file_discard_replays_after_manifest_interruption(self):
        target = self.layout.results_dir / "result.json"
        target.write_text('{"ok": true}', encoding="utf-8")
        self.runs.register_file(RUN_ID, target)
        with patch(
            "infrastructure.persistence.run_repository.save_run_manifest",
            side_effect=KeyboardInterrupt("crash"),
        ):
            with self.assertRaises(KeyboardInterrupt):
                self.runs.discard_file(RUN_ID, "results/result.json")
        self.assertFalse(target.exists())
        self.assertEqual(len(self.runs.recover_interrupted_deletions()), 1)
        self.assertTrue(target.is_file())
        self.assertEqual(self.runs.recover_interrupted_deletions(), ())
        # 中断后再次直接撤销，先恢复原引用再执行本次撤销，幂等且不误删新文件。
        with patch(
            "infrastructure.persistence.run_repository.save_run_manifest",
            side_effect=KeyboardInterrupt("crash again"),
        ):
            with self.assertRaises(KeyboardInterrupt):
                self.runs.discard_file(RUN_ID, "results/result.json")
        self.runs.discard_file(RUN_ID, "results/result.json")
        self.assertFalse(target.exists())
        self.assertEqual(self.runs.load_manifest(RUN_ID).outputs, ())

    def test_recovery_preserves_later_file_at_same_path(self):
        target = self.layout.results_dir / "result.json"
        target.write_text('{"old": true}', encoding="utf-8")
        self.runs.register_file(RUN_ID, target)
        with patch(
            "infrastructure.persistence.run_repository.save_run_manifest",
            side_effect=KeyboardInterrupt("crash"),
        ):
            with self.assertRaises(KeyboardInterrupt):
                self.runs.discard_file(RUN_ID, "results/result.json")
        target.write_text('{"new": true}', encoding="utf-8")
        self.runs.register_file(RUN_ID, target)
        self.runs.recover_interrupted_deletions()
        self.assertEqual(target.read_text(encoding="utf-8"), '{"new": true}')
        self.assertEqual(len(self.runs.load_manifest(RUN_ID).outputs), 1)

    def test_quarantine_cleanup_can_fail_then_retry_idempotently(self):
        with patch(
            "infrastructure.persistence.run_repository.shutil.rmtree",
            side_effect=OSError("busy"),
        ):
            with self.assertRaises(RunRepositoryLockError):
                self.runs.discard_run(RUN_ID)
        with patch(
            "infrastructure.persistence.run_repository.shutil.rmtree",
            side_effect=OSError("still busy"),
        ):
            with self.assertRaises(OSError):
                self.runs.recover_interrupted_deletions()
        self.assertEqual(len(self.runs.recover_interrupted_deletions()), 1)
        self.assertEqual(self.runs.recover_interrupted_deletions(), ())
        self.runs.create_run({"demo": True}, run_id=RUN_ID, now=NOW)

    def test_delete_first_rejects_late_stage_start(self):
        self.runs.discard_run(RUN_ID)
        recorder = RunStageRecorder(self.runs, RUN_ID)
        with self.assertRaises((RunRepositoryLockError, FileNotFoundError)):
            recorder.start("cable_loss", now=NOW)
        self.runs.recover_interrupted_deletions()

    def test_recovery_never_deletes_replacement_run_with_same_id(self):
        with patch(
            "infrastructure.persistence.run_repository.shutil.rmtree",
            side_effect=OSError("busy"),
        ):
            with self.assertRaises(RunRepositoryLockError):
                self.runs.discard_run(RUN_ID)
        self.assertEqual(len(self.runs.recover_interrupted_deletions()), 1)
        self.runs.create_run({"replacement": True}, run_id=RUN_ID, now=NOW)
        self.assertEqual(self.runs.recover_interrupted_deletions(), ())
        self.assertEqual(self.runs.read_config(RUN_ID), {"replacement": True})

    def test_multifile_failure_rolls_back_and_preserves_preexisting_file(self):
        recorder = RunStageRecorder(self.runs, RUN_ID)
        recorder.start("amplifier", now=NOW)
        old = self.layout.results_dir / "old.json"
        old.write_text('{"old": true}', encoding="utf-8")
        with self.assertRaises(FileExistsError):
            recorder.complete(
                "amplifier", {"new": True}, result_path="results/main.json",
                extra_files={"results/old.json": {"new": True}}, now=NOW,
            )
        self.assertFalse((self.layout.results_dir / "main.json").exists())
        self.assertEqual(old.read_text(encoding="utf-8"), '{"old": true}')
        self.assertEqual(self.runs.load_manifest(RUN_ID).stage("amplifier").status, StageStatus.RUNNING)

    def test_multifile_commit_failure_leaves_no_false_completion(self):
        recorder = RunStageRecorder(self.runs, RUN_ID)
        with patch(
            "infrastructure.persistence.run_repository.save_run_manifest",
            side_effect=OSError("replace failed"),
        ):
            with self.assertRaisesRegex(OSError, "replace failed"):
                recorder.complete(
                    "amplifier", {"new": True}, result_path="results/main.json",
                    extra_files={"results/split.json": {"new": True}}, now=NOW,
                )
        self.assertFalse((self.layout.results_dir / "main.json").exists())
        self.assertFalse((self.layout.results_dir / "split.json").exists())
        manifest = self.runs.load_manifest(RUN_ID)
        self.assertEqual(manifest.stage("amplifier").status, StageStatus.PENDING)
        self.assertEqual(manifest.outputs, ())
        # 失败意图由恢复器确认已回滚，不留下伪完成或永久待清理状态。
        self.assertEqual(len(self.runs.recover_interrupted_deletions()), 1)

    def test_unknown_manifest_commit_preserves_files_for_recovery(self):
        recorder = RunStageRecorder(self.runs, RUN_ID)
        calls = 0

        def uncertain_load(path):
            nonlocal calls
            calls += 1
            if calls == 2:
                return load_run_manifest(path).with_status(RunStatus.INTERRUPTED)
            return load_run_manifest(path)

        with patch(
            "infrastructure.persistence.run_repository.save_run_manifest",
            side_effect=OSError("replace outcome unknown"),
        ), patch(
            "infrastructure.persistence.run_repository.load_run_manifest",
            side_effect=uncertain_load,
        ):
            with self.assertRaises(RunRepositoryLockError) as caught:
                recorder.complete("amplifier", {"new": True}, result_path="results/main.json", now=NOW)
        self.assertEqual(caught.exception.commit_state, "unknown")
        self.assertTrue((self.layout.results_dir / "main.json").is_file())
        self.assertEqual(len(self.runs.recover_interrupted_deletions()), 1)
        self.assertFalse((self.layout.results_dir / "main.json").exists())

    def test_terminal_accounting_survives_restart_and_retries_idempotently(self):
        recorder = RunStageRecorder(
            self.runs, RUN_ID, accounting=FileTerminalAccounting(self.root)
        )
        recorder.start("cable_loss", now=NOW)
        with patch.object(self.runs, "mutate_manifest", side_effect=OSError("manifest busy")):
            with self.assertRaises(TerminalAccountingError) as caught:
                recorder.fail("cable_loss", "measurement failed", now=NOW)
        self.assertIsNotNone(caught.exception.pending_recovery)
        restarted = RunStageRecorder(
            RunRepository(self.root), RUN_ID, accounting=FileTerminalAccounting(self.root)
        )
        self.assertEqual(len(restarted.list_pending_terminal()), 1)
        first = restarted.retry_terminal(caught.exception.operation_id, now=NOW)
        second = restarted.retry_terminal(caught.exception.operation_id, now=NOW)
        self.assertEqual(first, second)
        self.assertEqual(second.status, RunStatus.FAILED)
        self.assertEqual(second.stage("cable_loss").status, StageStatus.FAILED)
        self.assertEqual(restarted.list_pending_terminal(), ())
        forged = replace(caught.exception.pending_recovery, reason="forged")
        with self.assertRaises(TerminalRecoveryConflict):
            restarted.retry_terminal(forged, now=NOW)

    def test_operation_event_rejects_envelope_overrides(self):
        identity = run_lock_identity(self.root, RUN_ID)
        with self.assertRaisesRegex(ValueError, "固定封套"):
            append_event(
                identity, "ab" * 16, "run_delete_intent", run_id=RUN_ID,
                details={"run_id": "other"},
            )

    def test_missing_quarantine_with_live_reference_requires_manual_review(self):
        target = self.layout.results_dir / "result.json"
        target.write_text('{"ok": true}', encoding="utf-8")
        self.runs.register_file(RUN_ID, target)
        with patch(
            "infrastructure.persistence.run_repository.save_run_manifest",
            side_effect=KeyboardInterrupt("crash"),
        ):
            with self.assertRaises(KeyboardInterrupt):
                self.runs.discard_file(RUN_ID, "results/result.json")
        identity = run_lock_identity(self.root, RUN_ID)
        intent = next(
            record for _path, record in iter_operations(identity)
            if record["event"] == "file_discard_intent"
        )
        Path(intent["details"]["quarantine"]).unlink()
        with self.assertRaisesRegex(ValueError, "人工核查"):
            self.runs.recover_interrupted_deletions()
        with self.assertRaisesRegex(ValueError, "人工核查"):
            self.runs.recover_interrupted_deletions()
        self.assertIsNotNone(next(
            item for item in self.runs.load_manifest(RUN_ID).outputs
            if item.path == "results/result.json"
        ))

    def test_lost_run_delete_result_recovers_aborted_without_deleting_run(self):
        original = append_event

        def lose_result(identity, operation_id, event, **kwargs):
            if event == "run_delete_result":
                raise OSError("result unavailable")
            return original(identity, operation_id, event, **kwargs)

        with patch(
            "infrastructure.persistence.run_repository.append_event", side_effect=lose_result
        ), patch.object(Path, "replace", side_effect=OSError("rename failed")):
            with self.assertRaises(OSError):
                self.runs.discard_run(RUN_ID)
        self.assertEqual(len(self.runs.recover_interrupted_deletions()), 1)
        self.assertTrue(self.layout.run_directory.is_dir())

    def test_missing_run_and_quarantine_requires_manual_review(self):
        original = append_event

        def lose_result(identity, operation_id, event, **kwargs):
            if event == "run_delete_result":
                raise OSError("result unavailable")
            return original(identity, operation_id, event, **kwargs)

        with patch(
            "infrastructure.persistence.run_repository.append_event", side_effect=lose_result
        ), patch.object(Path, "replace", side_effect=OSError("rename failed")):
            with self.assertRaises(OSError):
                self.runs.discard_run(RUN_ID)
        self.layout.run_directory.rename(self.layout.run_directory.with_name("removed-externally"))
        with self.assertRaisesRegex(ValueError, "人工核查"):
            self.runs.recover_interrupted_deletions()
        with self.assertRaises(RunRepositoryLockError):
            self.runs.create_run({}, run_id=RUN_ID, now=NOW)

    def test_stage_publish_never_overwrites_late_target(self):
        def late_writer(staging, destination):
            destination.write_text('{"external": true}', encoding="utf-8")
            publish_file_no_replace(staging, destination)

        recorder = RunStageRecorder(self.runs, RUN_ID)
        with patch(
            "infrastructure.persistence.run_repository.publish_file_no_replace",
            side_effect=late_writer,
        ):
            with self.assertRaises(FileExistsError):
                recorder.complete("amplifier", {"new": True}, result_path="results/main.json", now=NOW)
        self.assertEqual(
            (self.layout.results_dir / "main.json").read_text(encoding="utf-8"),
            '{"external": true}',
        )
        self.assertIs(self.runs.load_manifest(RUN_ID).stage("amplifier").status, StageStatus.PENDING)

    def test_stage_commit_rejects_normalized_duplicate_paths(self):
        recorder = RunStageRecorder(self.runs, RUN_ID)
        with self.assertRaisesRegex(ValueError, "重复"):
            self.runs.commit_stage_files(
                RUN_ID, "amplifier",
                {"results/main.json": {}, "results\\main.json": {}},
                result_path="results/main.json", now=NOW,
            )

    def test_completed_stage_recovery_verifies_file_digest(self):
        recorder = RunStageRecorder(self.runs, RUN_ID)
        recorder.complete("amplifier", {"new": True}, result_path="results/main.json", now=NOW)
        (self.layout.results_dir / "main.json").unlink()
        identity = run_lock_identity(self.root, RUN_ID)
        path, intent = next(
            (path, record) for path, record in iter_operations(identity)
            if record["event"] == "stage_files_intent"
        )
        # 模拟 manifest 已提交但结果事件丢失，同时正式文件被外部删除。
        path.unlink()
        with self.assertRaises((FileNotFoundError, ValueError)):
            self.runs.recover_interrupted_deletions()

    def test_multifile_success_publishes_both_digests(self):
        recorder = RunStageRecorder(self.runs, RUN_ID)
        reference = recorder.complete(
            "amplifier", {"new": True}, result_path="results/main.json",
            extra_files={"results/split.json": {"split": True}}, now=NOW,
        )
        manifest = self.runs.load_manifest(RUN_ID)
        self.assertEqual(manifest.stage("amplifier").status, StageStatus.COMPLETED)
        self.assertEqual({item.path for item in manifest.outputs}, {"results/main.json", "results/split.json"})
        self.assertEqual(reference.sha256, manifest.outputs[0].sha256)
        self.assertTrue(all(item.sha256 for item in manifest.outputs))

    def test_active_session_is_excluded_from_automatic_deletion_recovery(self):
        from infrastructure.persistence.resume_session_lock import hold_session_lock

        with patch(
            "infrastructure.persistence.run_repository.shutil.rmtree",
            side_effect=OSError("busy"),
        ):
            with self.assertRaises(RunRepositoryLockError):
                self.runs.discard_run(RUN_ID)
        identity = run_lock_identity(self.root, RUN_ID)
        quarantine = next(
            Path(record["details"]["quarantine"])
            for _path, record in iter_operations(identity)
            if record["event"] == "run_delete_intent"
        )
        self.assertTrue(quarantine.is_dir())

        held = threading.Event()
        release = threading.Event()

        def holder():
            with hold_session_lock(self.root, RUN_ID):
                held.set()
                release.wait(timeout=5.0)

        worker = threading.Thread(target=holder)
        worker.start()
        try:
            self.assertTrue(held.wait(timeout=5.0))
            # 会话锁仍被活动进程/线程持有时，不纳入自动恢复，现场完全保留。
            self.assertEqual(self.runs.recover_interrupted_deletions(), ())
            self.assertTrue(quarantine.is_dir())
        finally:
            release.set()
            worker.join(timeout=5.0)

        # 活动会话退出后，按同一 operation_id 续清完成。
        self.assertEqual(len(self.runs.recover_interrupted_deletions()), 1)
        self.assertFalse(quarantine.exists())
        self.assertFalse(self.layout.run_directory.exists())

    def test_recovery_rejects_quarantine_manifest_tampering(self):
        import hashlib as _hashlib

        with patch(
            "infrastructure.persistence.run_repository.shutil.rmtree",
            side_effect=OSError("busy"),
        ):
            with self.assertRaises(RunRepositoryLockError):
                self.runs.discard_run(RUN_ID)
        identity = run_lock_identity(self.root, RUN_ID)
        quarantine = next(
            Path(record["details"]["quarantine"])
            for _path, record in iter_operations(identity)
            if record["event"] == "run_delete_intent"
        )
        manifest_copy = quarantine / "manifest.json"
        self.assertTrue(manifest_copy.is_file())
        original = manifest_copy.read_bytes()
        # 隔离目录内 manifest 摘要与认领记录不一致：拒绝清理，保护未知归属材料。
        manifest_copy.write_bytes(b'{"run_id": "unknown-owner"}')
        with self.assertRaisesRegex(ValueError, "人工核查"):
            self.runs.recover_interrupted_deletions()
        self.assertTrue(quarantine.is_dir())
        self.assertNotEqual(
            _hashlib.sha256(manifest_copy.read_bytes()).hexdigest(),
            _hashlib.sha256(original).hexdigest(),
        )

        # 部分清理已经移除 manifest.json 的重试场景则允许完成剩余清理。
        manifest_copy.unlink()
        (quarantine / "leftover.txt").write_text("residue", encoding="utf-8")
        self.assertEqual(len(self.runs.recover_interrupted_deletions()), 1)
        self.assertFalse(quarantine.exists())

    def test_legacy_deletion_claim_consumed_only_for_matching_quarantine(self):
        import json as _json

        other_layout, _ = self.runs.create_run({"other": True}, run_id="other-run-001", now=NOW)
        identity = run_lock_identity(self.root, "recovery")
        target_identity = run_lock_identity(self.root, RUN_ID)
        other_identity = run_lock_identity(self.root, "other-run-001")

        deletions_dir = identity.control_directory / "deletions"
        runs_dir = identity.control_directory / "runs"
        deletions_dir.mkdir(parents=True, exist_ok=True)
        runs_dir.mkdir(parents=True, exist_ok=True)

        target_quarantine = runs_dir / f"{target_identity.digest}-legacy"
        target_quarantine.mkdir()
        (target_quarantine / "stale.txt").write_text("stale", encoding="utf-8")
        target_claim = deletions_dir / "legacy-target.json"
        target_claim.write_text(
            _json.dumps({
                "root": str(identity.root),
                "run_id": RUN_ID,
                "quarantine": str(target_quarantine),
                "protocol": "pg01-run-deletion-v1",
            }),
            encoding="utf-8",
        )
        other_quarantine = runs_dir / f"{other_identity.digest}-legacy"
        other_quarantine.mkdir()
        other_claim = deletions_dir / "legacy-other.json"
        other_claim.write_text(
            _json.dumps({
                "root": str(identity.root),
                "run_id": "other-run-001",
                "quarantine": str(other_quarantine),
                "protocol": "pg01-run-deletion-v1",
            }),
            encoding="utf-8",
        )
        # 另一个活动会话正持有 RUN_ID 的会话锁时：只跳过该运行的 legacy claim，
        # 其它未被持有的 legacy claim 仍可被正常消费；RUN_ID claim 等释放后再消费。
        release = threading.Event()
        held = threading.Event()

        def holder():
            with hold_session_lock(self.root, RUN_ID):
                held.set()
                release.wait(timeout=5.0)

        worker = threading.Thread(target=holder)
        worker.start()
        try:
            self.assertTrue(held.wait(timeout=5.0))
            recovered = self.runs.recover_interrupted_deletions()
            self.assertIn("legacy-other", recovered)
            self.assertNotIn("legacy-target", recovered)
            self.assertFalse(other_claim.exists())
            self.assertFalse(other_quarantine.exists())
            self.assertTrue(other_layout.run_directory.is_dir(), "legacy 恢复绝不删除原运行目录")
            self.assertTrue(target_claim.exists())
            self.assertTrue(target_quarantine.is_dir())
        finally:
            release.set()
            worker.join(timeout=5.0)

        self.assertEqual(self.runs.recover_interrupted_deletions(), ("legacy-target",))
        self.assertFalse(target_claim.exists())
        self.assertFalse(target_quarantine.exists())
        self.assertTrue(self.layout.run_directory.is_dir())


if __name__ == "__main__":
    unittest.main()
