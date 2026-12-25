"""运行删除认领、文件撤销重放与多文件阶段提交回归。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import nullcontext
import subprocess
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from application.dto.run_deletion import RunDeletionFailure, RunDeletionOutcome
from application.ports.run_repository import RunRepositoryLockError
from application.run_history_service import RunHistoryService
from application.run_stages import RunStageRecorder
from domain.run.models import RunStatus, StageStatus
from infrastructure.persistence import run_repository as run_repository_module
from infrastructure.persistence.operation_log import append_event, iter_operations, new_operation_id
from infrastructure.persistence.resume_session_lock import hold_session_lock
from infrastructure.persistence.run_coordinator import run_lock_identity
from infrastructure.persistence.run_deletion import FileRunDeletion
from infrastructure.persistence.run_recovery import RecoveryOperationError
from infrastructure.filesystem.atomic_json import publish_file_no_replace
from infrastructure.persistence.run_repository import RunRepository, load_run_manifest
from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore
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


def _sha256_map(root: Path) -> dict[str, str]:
    if not root.exists():
        return {}
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _child_hold_session_lock_until_release(
    root_text: str, run_id: str, ready_path_text: str, release_path_text: str
) -> None:
    """模块顶层可 pickle 目标：子进程持会话锁直到收到释放文件后退出。"""
    import os
    import time

    from infrastructure.persistence.resume_session_lock import hold_session_lock as _hsl

    with _hsl(Path(root_text), run_id, timeout=0.0):
        Path(ready_path_text).write_text("ready", encoding="utf-8")
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            if Path(release_path_text).exists():
                break
            time.sleep(0.05)
    os._exit(0)


class RunDeletionRecoveryS14fTests(unittest.TestCase):
    """S1.4f 固化：恢复三类分流（锁跳过 / 拒清抛人工核查 / 既有 OSError 与协议路径原样）。"""

    def setUp(self):
        self._stack_dirs: list[tempfile.TemporaryDirectory] = []

    def tearDown(self):
        for item in reversed(self._stack_dirs):
            item.cleanup()

    def _make_root(self) -> Path:
        temporary = tempfile.TemporaryDirectory()
        self._stack_dirs.append(temporary)
        return Path(temporary.name) / "runs"

    def _seed_quarantined_run(self, *, with_store: bool = True):
        root = self._make_root()
        repo = RunRepository(root)
        layout, manifest = repo.create_run(
            {"s14f": True}, run_id=RUN_ID, now=NOW
        )
        if with_store:
            store = SqliteResumeStore.for_production(layout.resume_store_path)
            from tests.test_run_repository import _resume_task_request

            store.create_task(_resume_task_request(RUN_ID, "cable_loss"))
            store.create_task(_resume_task_request(RUN_ID, "amplifier"))
        result = layout.results_dir / "result.json"
        result.write_text('{"points": 1}', encoding="utf-8")
        repo.register_file(RUN_ID, result)
        manifest_bytes = layout.manifest_path.read_bytes()
        manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
        with patch(
            "infrastructure.persistence.run_repository.shutil.rmtree",
            side_effect=OSError("seed cleanup busy"),
        ):
            with self.assertRaises(RunRepositoryLockError):
                repo.discard_run(RUN_ID)
        identity = run_lock_identity(root, RUN_ID)
        records = [r for _p, r in iter_operations(identity)]
        intents = [r for r in records if r["event"] == "run_delete_intent"]
        self.assertEqual(len(intents), 1)
        intent = intents[0]
        operation_id = intent["operation_id"]
        quarantine = Path(intent["details"]["quarantine"])
        self.assertTrue(quarantine.is_dir())
        self.assertFalse(layout.run_directory.exists())
        return root, repo, layout, identity, operation_id, quarantine, manifest_sha

    @staticmethod
    def _append_manual_intent(
        repo: RunRepository, root: Path, layout, *, run_id: str = RUN_ID
    ) -> tuple[str, Path]:
        identity = run_lock_identity(root, run_id)
        operation_id = new_operation_id()
        quarantine = identity.control_directory / "runs" / (
            f"{run_lock_identity(root, run_id).digest}-{operation_id}"
        )
        manifest_sha = hashlib.sha256(layout.manifest_path.read_bytes()).hexdigest()
        details = {
            "protocol": "pg01-run-deletion-v2",
            "quarantine": str(quarantine),
            "target": str(layout.run_directory),
            "manifest_sha256": manifest_sha,
            "inventory": repo._build_run_deletion_inventory(layout, repo.load_manifest(run_id)),
        }
        append_event(identity, operation_id, "run_delete_intent", run_id=run_id, details=details)
        layout.run_directory.replace(quarantine)
        return operation_id, quarantine

    def test_recovery_lock_skip_three_scopes_and_legacy_mixed(self):
        """第一类：同线程持锁（租约/守卫）、跨线程持锁、跨进程持锁均正常返回且跳过、零事件。"""
        import multiprocessing
        import time

        for scenario in ("same_thread_guard", "same_thread_lease", "other_thread", "subprocess"):
            with self.subTest(scenario=scenario):
                root, repo, layout, identity, op_id, quarantine, _msha = self._seed_quarantined_run()
                ops_root = identity.control_directory / "operations"
                session_lock = (
                    identity.control_directory / "sessions" / f"{identity.digest}.lock"
                )
                runs_lock = identity.control_directory / "runs.lock"
                before_ops = _sha256_map(ops_root)
                before_quarantine = _sha256_map(quarantine)
                session_bytes_before = session_lock.read_bytes() if session_lock.exists() else None
                runs_bytes_before = runs_lock.read_bytes()

                # 同时放置另一个运行 legacy claim（无锁合法）验证只推进无锁项。
                other_run_id = "20261023T153000Z_other001"
                other_layout, _ = repo.create_run({"other": True}, run_id=other_run_id, now=NOW)
                other_ident = run_lock_identity(root, other_run_id)
                legacy_dir = identity.control_directory / "deletions"
                legacy_dir.mkdir(parents=True, exist_ok=True)
                legacy_quarantine = (
                    identity.control_directory / "runs" / f"{other_ident.digest}-legacy-free"
                )
                legacy_quarantine.mkdir(parents=True, exist_ok=True)
                (legacy_quarantine / "stale.bin").write_bytes(b"legacy-stale-bytes")
                legacy_claim_path = legacy_dir / "legacy-unlocked.json"
                legacy_claim_bytes = json.dumps(
                    {
                        "root": str(identity.root),
                        "run_id": other_run_id,
                        "quarantine": str(legacy_quarantine),
                        "protocol": "pg01-run-deletion-v1",
                    }
                ).encode("utf-8")
                legacy_claim_path.write_bytes(legacy_claim_bytes)

                # 还放一个被本线程锁持有的 legacy claim，验证其也不被消费、claim 字节不变。
                locked_legacy_quarantine = (
                    identity.control_directory / "runs" / f"{identity.digest}-legacy-locked"
                )
                locked_legacy_quarantine.mkdir(parents=True, exist_ok=True)
                (locked_legacy_quarantine / "keep.txt").write_bytes(b"keep-locked-legacy")
                locked_claim_path = legacy_dir / "legacy-locked.json"
                locked_claim_bytes = json.dumps(
                    {
                        "root": str(identity.root),
                        "run_id": RUN_ID,
                        "quarantine": str(locked_legacy_quarantine),
                        "protocol": "pg01-run-deletion-v1",
                    }
                ).encode("utf-8")
                locked_claim_path.write_bytes(locked_claim_bytes)

                holder_cm = None
                worker = None
                child = None
                release_event = threading.Event()
                ready_event = threading.Event()
                signal_dir = Path(root).parent
                ready_file = signal_dir / "child.ready"
                release_file = signal_dir / "child.release"

                try:
                    if scenario == "same_thread_guard":
                        holder_cm = hold_session_lock(root, RUN_ID, timeout=0.0)
                        holder_cm.__enter__()
                    elif scenario == "same_thread_lease":
                        from infrastructure.persistence.resume_session_lock import (
                            ResumeSessionOwnership,
                        )
                        from tests.test_run_repository import _resume_task_request

                        lease_db = Path(root).parent / "lease_session_store.sqlite3"
                        lease_store = SqliteResumeStore.for_production(lease_db)
                        lease_store.create_task(_resume_task_request(RUN_ID, "cable_loss"))
                        holder_cm = ResumeSessionOwnership(root).session(RUN_ID, lease_store)
                        holder_cm.__enter__()
                    elif scenario == "other_thread":
                        def _thread_hold():
                            with hold_session_lock(root, RUN_ID, timeout=0.0):
                                ready_event.set()
                                release_event.wait(timeout=20.0)

                        worker = threading.Thread(target=_thread_hold)
                        worker.start()
                        self.assertTrue(ready_event.wait(timeout=5.0))
                    else:
                        ctx = multiprocessing.get_context("spawn")
                        child = ctx.Process(
                            target=_child_hold_session_lock_until_release,
                            args=(str(root), RUN_ID, str(ready_file), str(release_file)),
                        )
                        child.start()
                        deadline = time.monotonic() + 20.0
                        while time.monotonic() < deadline and not ready_file.exists():
                            self.assertTrue(child.is_alive(), "持锁子进程提前退出")
                            time.sleep(0.05)
                        self.assertTrue(ready_file.exists(), "子进程未按时持锁")

                    # 活动锁期间：正常返回不抛错；只推进无锁 legacy claim，不含被锁 operation_id。
                    recovered = repo.recover_interrupted_deletions()
                    self.assertNotIn(op_id, recovered)
                    self.assertEqual(recovered, ("legacy-unlocked",))
                    self.assertEqual(_sha256_map(ops_root), before_ops, "锁跳过绝不新增事件文件")
                    self.assertEqual(_sha256_map(quarantine), before_quarantine)
                    self.assertTrue(quarantine.is_dir())
                    self.assertEqual(locked_claim_path.read_bytes(), locked_claim_bytes)
                    self.assertTrue(locked_legacy_quarantine.is_dir())
                    self.assertEqual(runs_lock.read_bytes(), runs_bytes_before)
                    # 区域锁持有期间 Windows 拒绝外部读句柄，先核对文件存在与字节数不变。
                    self.assertTrue(session_lock.exists(), "锁跳过不得删除 sessions/*.lock")
                    if session_bytes_before is not None:
                        self.assertEqual(session_lock.stat().st_size, len(session_bytes_before))

                    # 再次调用：被锁项依然跳过，已消费 legacy 不重复返回，返回 ()。
                    self.assertEqual(repo.recover_interrupted_deletions(), ())
                    self.assertEqual(_sha256_map(ops_root), before_ops)
                finally:
                    if holder_cm is not None:
                        holder_cm.__exit__(None, None, None)
                    release_event.set()
                    if worker is not None:
                        worker.join(timeout=20.0)
                        self.assertFalse(worker.is_alive())
                    if child is not None:
                        release_file.write_text("release", encoding="utf-8")
                        child.join(timeout=20.0)
                        if child.is_alive():
                            child.kill()
                            child.join(timeout=5.0)
                        exitcode = child.exitcode
                        child.close()
                        self.assertEqual(exitcode, 0)

                # 释放全部锁后再次调用：按原 operation_id 完成续清并消费剩余 legacy claim，二次幂等 ()。
                recovered_after = repo.recover_interrupted_deletions()
                self.assertIn(op_id, recovered_after)
                self.assertIn("legacy-locked", recovered_after)
                self.assertFalse(quarantine.exists())
                self.assertFalse(locked_legacy_quarantine.exists())
                self.assertFalse(locked_claim_path.exists())
                after_ops = _sha256_map(ops_root)
                added_files = sorted(set(after_ops) - set(before_ops))
                self.assertTrue(added_files)
                for relative in added_files:
                    self.assertTrue(relative.startswith(op_id + "/"))
                    self.assertEqual(
                        Path(relative).parts[0], op_id
                    )
                for relative, digest in before_ops.items():
                    self.assertEqual(after_ops[relative], digest, "既有事件文件字节不得改变")
                self.assertEqual(repo.recover_interrupted_deletions(), ())
                self.assertEqual(runs_lock.read_bytes(), runs_bytes_before)
                self.assertEqual(session_lock.read_bytes(), session_bytes_before)

    def test_recovery_refuses_store_read_error_ownership_bad_db_and_manifest_conflict(self):
        """第二类 i)-iv)：抛含「人工核查」的 ValueError，隔离与 operations 字节零变化，去错后完成续清。"""
        for case in (
            "i_store_read_error_marker",
            "ii_bad_header_quarantine_db",
            "ii_truncated_quarantine_db",
            "iii_quarantine_store_ownership_mismatch",
            "iv_manifest_digest_tampered",
            "i_inventory_store_read_error_marker",
        ):
            with self.subTest(case=case):
                root, repo, layout, identity, op_id, quarantine, manifest_sha = self._seed_quarantined_run()
                # 预置其它无关已收敛操作目录/其它运行 claim，断言其亦完全不变。
                other_layout, _ = repo.create_run(
                    {"other": True}, run_id="20261024T153000Z_unrelat", now=NOW
                )
                other_claim = identity.control_directory / "deletions" / "unrelated.keep"
                other_claim.parent.mkdir(parents=True, exist_ok=True)
                other_claim.write_bytes(b'{"unrelated": "keep-bytes"}')

                db_file = quarantine / "resume.sqlite3"
                def _intent_event_path() -> Path:
                    matches = []
                    for candidate in (identity.control_directory / "operations" / op_id).glob("*.json"):
                        data = json.loads(candidate.read_text(encoding="utf-8"))
                        if data.get("event") == "run_delete_intent":
                            matches.append(candidate)
                    self.assertEqual(len(matches), 1)
                    return matches[0]

                if case == "i_store_read_error_marker":
                    event_path = _intent_event_path()
                    record = json.loads(event_path.read_text(encoding="utf-8"))
                    # 修改 intent 事件文件需同步改写文件内容（模拟历史损坏认领）。
                    record["details"]["store_read_error"] = "injected claim store_read_error"
                    event_path.write_text(json.dumps(record), encoding="utf-8")
                elif case == "i_inventory_store_read_error_marker":
                    event_path = _intent_event_path()
                    record = json.loads(event_path.read_text(encoding="utf-8"))
                    record["details"]["inventory"]["store_read_error"] = "inventory error"
                    event_path.write_text(json.dumps(record), encoding="utf-8")
                elif case == "ii_bad_header_quarantine_db":
                    db_file.write_bytes(b"THIS IS NOT A SQLITE HEADER" * 8)
                elif case == "ii_truncated_quarantine_db":
                    data = db_file.read_bytes()
                    db_file.write_bytes(data[: min(len(data), 4096)])
                elif case == "iii_quarantine_store_ownership_mismatch":
                    # 构造带 uncheckpointed WAL + -shm 的外属 run_id 库替换隔离库，且 manifest 原样未动。
                    child_script = (
                        "import sqlite3, os, sys\n"
                        "db = sys.argv[1]\n"
                        "c = sqlite3.connect(db)\n"
                        "c.execute('DROP TABLE IF EXISTS stage_tasks')\n"
                        "c.execute('CREATE TABLE stage_tasks (stage_task_id TEXT, run_id TEXT)')\n"
                        "c.execute(\"INSERT INTO stage_tasks VALUES ('foreign_owner:amplifier', 'foreign_owner')\")\n"
                        "c.commit()\n"
                        "c.execute('PRAGMA journal_mode=WAL')\n"
                        "c.execute(\"INSERT INTO stage_tasks VALUES ('foreign_owner:cable_loss', 'foreign_owner')\")\n"
                        "c.commit()\n"
                        "os._exit(7)\n"
                    )
                    subprocess.run([sys.executable, "-c", child_script, str(db_file)], check=False)
                    self.assertTrue(Path(f"{db_file}-wal").is_file())
                    self.assertTrue(Path(f"{db_file}-shm").is_file())
                    ro = sqlite3.connect(f"{db_file.resolve().as_uri()}?mode=ro", uri=True, isolation_level=None)
                    try:
                        self.assertEqual(
                            [tuple(r) for r in ro.execute("SELECT DISTINCT run_id FROM stage_tasks")],
                            [("foreign_owner",)],
                        )
                        self.assertEqual(ro.execute("PRAGMA quick_check").fetchall(), [("ok",)])
                    finally:
                        ro.close()
                elif case == "iv_manifest_digest_tampered":
                    (quarantine / "manifest.json").write_bytes(b'{"run_id": "tampered-owner"}')

                ops_root = identity.control_directory / "operations"
                before_quarantine = _sha256_map(quarantine)
                before_op_dir = _sha256_map(ops_root / op_id)
                before_other_claim = other_claim.read_bytes()

                with self.assertRaisesRegex(ValueError, "人工核查") as caught:
                    repo.recover_interrupted_deletions()
                self.assertIsInstance(caught.exception, ValueError)
                self.assertTrue(quarantine.is_dir(), "第二类拒清必须保留隔离目录")
                self.assertEqual(
                    _sha256_map(quarantine), before_quarantine,
                    "第二类拒清后隔离目录内全部文件字节/SHA-256 不得变化",
                )
                self.assertEqual(
                    _sha256_map(ops_root / op_id), before_op_dir,
                    "第二类拒清后 operations/<op_id>/ 零新增事件且既有字节不变",
                )
                self.assertEqual(other_claim.read_bytes(), before_other_claim)
                self.assertTrue(other_layout.run_directory.is_dir())

                # 再次调用仍抛相同拒清错误，现场依旧不变（非「返回空元组」语义）。
                with self.assertRaisesRegex(ValueError, "人工核查"):
                    repo.recover_interrupted_deletions()
                self.assertEqual(_sha256_map(ops_root / op_id), before_op_dir)

                # 撤掉故障（把隔离库/清单标记恢复为健康事实）后按既有协议完成续清（iv 保留篡改现场以核对零破坏）。
                self.assertEqual(other_claim.read_bytes(), before_other_claim)
                if case in (
                    "i_store_read_error_marker",
                    "i_inventory_store_read_error_marker",
                ):
                    event_path = _intent_event_path()
                    record = json.loads(event_path.read_text(encoding="utf-8"))
                    record["details"].pop("store_read_error", None)
                    record["details"].get("inventory", {}).pop("store_read_error", None)
                    event_path.write_text(json.dumps(record), encoding="utf-8")
                    recovered = repo.recover_interrupted_deletions()
                    self.assertEqual(recovered, (op_id,))
                    self.assertFalse(quarantine.exists())
                elif case in ("ii_bad_header_quarantine_db", "ii_truncated_quarantine_db"):
                    # 模拟先前部分清理已删除 manifest.json（其余现场仍损坏）：按既有协议完成剩余清理。
                    (quarantine / "manifest.json").unlink()
                    recovered = repo.recover_interrupted_deletions()
                    self.assertEqual(recovered, (op_id,))
                    self.assertFalse(quarantine.exists())
                elif case == "iii_quarantine_store_ownership_mismatch":
                    (quarantine / "resume.sqlite3").unlink()
                    for suffix in ("-wal", "-shm"):
                        Path(f"{quarantine / 'resume.sqlite3'}{suffix}").unlink(missing_ok=True)
                    recovered = repo.recover_interrupted_deletions()
                    self.assertEqual(recovered, (op_id,))
                    self.assertFalse(quarantine.exists())
                else:
                    self.assertTrue(quarantine.is_dir())
                    self.assertEqual(_sha256_map(quarantine), before_quarantine)
                    with self.assertRaisesRegex(ValueError, "人工核查"):
                        repo.recover_interrupted_deletions()
                    self.assertEqual(_sha256_map(quarantine), before_quarantine)
                    self.assertEqual(_sha256_map(ops_root / op_id), before_op_dir)
                    self.assertEqual(other_claim.read_bytes(), before_other_claim)
                    continue
                self.assertEqual(other_claim.read_bytes(), before_other_claim)
                self.assertEqual(repo.recover_interrupted_deletions(), ())

    def test_recovery_positive_controls_crash_before_isolation_and_healthy_quarantine(self):
        """第三类正对照：认领后未隔离→aborted 保留原目录；隔离后健康库→committed 幂等完成。"""
        # A. 认领后未隔离（KeyboardInterrupt 在 target.replace 前中断）
        root = self._make_root()
        repo = RunRepository(root)
        layout, _ = repo.create_run({"a": 1}, run_id=RUN_ID, now=NOW)
        manifest_sha = hashlib.sha256(layout.manifest_path.read_bytes()).hexdigest()
        with patch.object(Path, "replace", side_effect=KeyboardInterrupt("crash-before-isolation")):
            with self.assertRaises(KeyboardInterrupt):
                repo.discard_run(RUN_ID)
        self.assertTrue(layout.run_directory.is_dir())
        identity = run_lock_identity(root, RUN_ID)
        before_ops = _sha256_map(identity.control_directory / "operations")
        recovered = repo.recover_interrupted_deletions()
        self.assertEqual(len(recovered), 1)
        self.assertTrue(layout.run_directory.is_dir())
        self.assertEqual(
            hashlib.sha256(layout.manifest_path.read_bytes()).hexdigest(), manifest_sha
        )
        added = sorted(set(_sha256_map(identity.control_directory / "operations")) - set(before_ops))
        self.assertEqual(len(added), 1)
        record = json.loads(
            (identity.control_directory / "operations" / added[0]).read_text(encoding="utf-8")
        )
        self.assertEqual(record["event"], "run_delete_recovery_result")
        self.assertEqual(record["details"]["state"], "aborted")
        self.assertEqual(repo.recover_interrupted_deletions(), ())

        # B. 隔离后清理前崩溃（库健康且含 WAL）→ committed 清理完成，二次幂等 ()
        with patch(
            "infrastructure.persistence.run_repository.shutil.rmtree",
            side_effect=OSError("stop before cleanup"),
        ):
            with self.assertRaises(RunRepositoryLockError):
                repo.discard_run(RUN_ID)
        self.assertFalse(layout.run_directory.exists())
        recovered_b = repo.recover_interrupted_deletions()
        self.assertEqual(len(recovered_b), 1)
        self.assertNotEqual(recovered_b[0], recovered[0])
        recovery_records = [
            r for _p, r in iter_operations(identity)
            if r["operation_id"] == recovered_b[0]
        ]
        self.assertEqual(
            {r["event"] for r in recovery_records},
            {"run_delete_intent", "run_delete_result", "run_delete_recovery_result"},
        )
        result_events = [r for r in recovery_records if r["event"] == "run_delete_recovery_result"]
        self.assertEqual(result_events[0]["details"]["state"], "committed")
        self.assertEqual(repo.recover_interrupted_deletions(), ())

    def test_p5_bad_store_refused_at_claim_and_recovery_before_cleanup(self):
        """固化 P5 认领前与恢复清理前双闸门：坏头/截断/store_read_error/归属未知绝不清理并保留现场。"""
        for fixture in (
            "non_sqlite_header",
            "truncated_sqlite",
            "store_read_error_from_inventory",
            "ownership_error_from_stage_tasks",
        ):
            with self.subTest(fixture=fixture):
                root = self._make_root()
                repo = RunRepository(root)
                bad_layout, _ = repo.create_run(
                    {"bad": fixture}, run_id=RUN_ID, now=NOW
                )
                good_id = "20261025T153000Z_p5good"
                good_layout, _ = repo.create_run({"good": True}, run_id=good_id, now=NOW)
                result = good_layout.results_dir / "formal.json"
                result.write_text('{"ok": true}', encoding="utf-8")
                repo.register_file(good_id, result)
                bad_result = bad_layout.results_dir / "bad_formal.json"
                bad_result.write_text('{"keep": true}', encoding="utf-8")
                repo.register_file(RUN_ID, bad_result)

                db_path = bad_layout.resume_store_path
                store = SqliteResumeStore.for_production(db_path)
                from tests.test_run_repository import _resume_task_request

                store.create_task(_resume_task_request(RUN_ID, "cable_loss"))
                store.create_task(_resume_task_request(RUN_ID, "amplifier"))
                conn = sqlite3.connect(str(db_path))
                try:
                    conn.execute("PRAGMA journal_mode=DELETE")
                finally:
                    conn.close()

                patcher = None
                if fixture == "non_sqlite_header":
                    db_path.write_bytes(b"\x00\xffP5-BAD-HEADER-NOT-SQLITE" * 32)
                elif fixture == "truncated_sqlite":
                    raw = db_path.read_bytes()
                    self.assertGreater(len(raw), 8192)
                    db_path.write_bytes(raw[:3500])
                elif fixture == "ownership_error_from_stage_tasks":
                    writer = sqlite3.connect(str(db_path), isolation_level=None)
                    try:
                        writer.execute("PRAGMA foreign_keys = OFF")
                        writer.execute(
                            "UPDATE stage_tasks SET run_id = 'unknown_owner_77', "
                            "stage_task_id = 'unknown_owner_77:cable_loss' "
                            "WHERE stage = 'cable_loss'"
                        )
                    finally:
                        writer.close()
                elif fixture == "store_read_error_from_inventory":
                    real_connect = sqlite3.connect
                    bad_path_str = str(db_path.resolve())

                    def failing_connect(target, *args, **kwargs):
                        inner = real_connect(target, *args, **kwargs)
                        text = str(target)
                        if text.startswith("file:") and bad_path_str.replace("\\", "/") in text:

                            class _ErrConn:
                                def __init__(self, c):
                                    self._c = c

                                def execute(self, sql, *a, **kw):
                                    if str(sql).lstrip().upper().startswith("SELECT"):
                                        raise sqlite3.OperationalError("p5 injected store read error")
                                    return self._c.execute(sql, *a, **kw)

                                def __getattr__(self, name):
                                    return getattr(self._c, name)

                            return _ErrConn(inner)
                        return inner

                    patcher = patch.object(
                        run_repository_module.sqlite3,
                        "connect",
                        side_effect=failing_connect,
                    )

                context = patcher if patcher is not None else nullcontext()
                with context:
                    before_bad = _sha256_map(bad_layout.run_directory)
                    identity = run_lock_identity(root, "recovery")
                    ops_before = _sha256_map(identity.control_directory / "operations")

                    for action in (
                        lambda: repo.discard_run(RUN_ID),
                        lambda: FileRunDeletion(runs=repo).delete_run(RUN_ID),
                    ):
                        with self.assertRaises(ValueError) as caught:
                            action()
                        self.assertNotIsInstance(caught.exception, sqlite3.Error)
                        self.assertEqual(_sha256_map(bad_layout.run_directory), before_bad)
                        self.assertEqual(_sha256_map(identity.control_directory / "operations"), ops_before)

                    statuses = SimpleNamespace(
                        list_run_summaries=lambda: [
                            SimpleNamespace(run_id=RUN_ID, run_status=RunStatus.CREATED),
                            SimpleNamespace(run_id=good_id, run_status=RunStatus.CREATED),
                        ]
                    )
                    outcome = RunHistoryService(
                        statuses=statuses,
                        deletions=FileRunDeletion(runs=repo),
                    ).delete_runs([RUN_ID, good_id])
                    self.assertEqual(outcome.deleted_run_ids, (good_id,))
                    self.assertEqual(tuple(f.run_id for f in outcome.failures), (RUN_ID,))
                    self.assertTrue(bad_layout.run_directory.is_dir())
                    self.assertEqual(_sha256_map(bad_layout.run_directory), before_bad)
                    records = [r for _p, r in iter_operations(identity)]
                    self.assertFalse(
                        any(r["event"] == "run_delete_intent" and r["run_id"] == RUN_ID for r in records)
                    )

    def test_b7_inventory_uses_single_sqlite_snapshot(self):
        """固化 test_b7/C5 在删除协调链路的清单自洽与真交叉核对（并发写 + 磁盘交叉核对）。"""
        root = self._make_root()
        repo = RunRepository(root)
        layout, manifest = repo.create_run({"b7": True}, run_id=RUN_ID, now=NOW)
        store = SqliteResumeStore.for_production(layout.resume_store_path)
        from tests.test_run_repository import _resume_task_request

        store.create_task(_resume_task_request(RUN_ID, "cable_loss"))
        store.create_task(_resume_task_request(RUN_ID, "amplifier"))
        db_path = layout.resume_store_path
        real_connect = sqlite3.connect
        fired = {"done": False}

        def hooked_connect(target, *args, **kwargs):
            conn = real_connect(target, *args, **kwargs)
            if isinstance(target, str) and target.startswith("file:") and kwargs.get("uri") and "mode=ro" in target:
                def trace(sql):
                    if not fired["done"] and sql.strip().upper().startswith("SELECT STAGE_TASK_ID, KIND, SHA256"):
                        fired["done"] = True
                        writer = real_connect(str(db_path), isolation_level=None, timeout=5.0)
                        try:
                            src = writer.execute(
                                "SELECT * FROM stage_tasks WHERE stage = 'amplifier'"
                            ).fetchone()
                            cols = [row[1] for row in writer.execute("PRAGMA table_info(stage_tasks)").fetchall()]
                            vals = dict(zip(cols, src))
                            vals.update(
                                stage_task_id=f"{RUN_ID}:driver_mapping",
                                stage="driver_mapping",
                                measurement_type="driver_power_mapping",
                                formal_result_schema_version="2.0",
                            )
                            writer.execute(
                                f"INSERT INTO stage_tasks ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
                                tuple(vals[c] for c in cols),
                            )
                            writer.commit()
                        finally:
                            writer.close()

                conn.set_trace_callback(trace)
            return conn

        with patch.object(run_repository_module.sqlite3, "connect", side_effect=hooked_connect):
            inventory = repo._build_run_deletion_inventory(layout, manifest)
        self.assertTrue(fired["done"], "并发写者必须在清单读取期间提交")
        self.assertNotIn("store_read_error", inventory)
        self.assertEqual(
            set(inventory["stage_task_ids"]),
            set(inventory["stage_task_row_counts"]["stage_tasks"]),
        )
        self.assertEqual(len(inventory["stage_task_ids"]), 2)
        for table, counts in inventory["stage_task_row_counts"].items():
            self.assertEqual(
                sum(counts.values()), inventory["table_row_totals"][table]
            )

        # 真交叉核对：monkeypatch 独立磁盘扫描函数改变集合 -> discard_run 认领前抛 ValueError 且零事件。
        identity = run_lock_identity(root, RUN_ID)
        ops_before = [record for _p, record in iter_operations(identity)]
        real_scan = run_repository_module._scan_run_regular_files
        with patch.object(
            run_repository_module,
            "_scan_run_regular_files",
            side_effect=lambda _dir: real_scan(layout.run_directory) | {"results/injected-ghost.json"},
        ):
            with self.assertRaises(ValueError):
                repo.discard_run(RUN_ID)
        self.assertTrue(layout.run_directory.is_dir())
        self.assertEqual([r for _p, r in iter_operations(identity)], ops_before)

        # 撤掉扫描故障后：正常认领隔离，若清理失败再恢复也只按同一 operation_id 续清。
        with patch(
            "infrastructure.persistence.run_repository.shutil.rmtree",
            side_effect=OSError("cleanup busy"),
        ):
            with self.assertRaises(RunRepositoryLockError):
                repo.discard_run(RUN_ID)
        quarantine = next(
            Path(r["details"]["quarantine"])
            for _p, r in iter_operations(identity)
            if r["event"] == "run_delete_intent"
        )
        self.assertTrue(quarantine.is_dir())
        intents = [r for _p, r in iter_operations(identity) if r["event"] == "run_delete_intent"]
        self.assertEqual(len(intents), 1)
        recorded_inventory = intents[0]["details"]["inventory"]
        self.assertNotIn("store_read_error", recorded_inventory)
        recovered = repo.recover_interrupted_deletions()
        self.assertEqual(recovered, (intents[0]["operation_id"],))
        self.assertFalse(quarantine.exists())
        self.assertEqual(repo.recover_interrupted_deletions(), ())

    def test_recovery_cleanup_oserror_still_propagates_and_succeeds_after_fault_removed(self):
        """第三类 a)：清理 rmtree 的 OSError 原样外抛、不写恢复事件，故障撤掉后重试成功。"""
        root, repo, layout, identity, op_id, quarantine, _msha = self._seed_quarantined_run()
        ops_root = identity.control_directory / "operations"
        before_ops = _sha256_map(ops_root)
        before_q = _sha256_map(quarantine)
        with patch(
            "infrastructure.persistence.run_repository.shutil.rmtree",
            side_effect=PermissionError(32, "simulated lock"),
        ):
            with self.assertRaises(OSError) as caught:
                repo.recover_interrupted_deletions()
            self.assertIsInstance(caught.exception, PermissionError)
            self.assertNotIsInstance(caught.exception, RecoveryOperationError)
        self.assertEqual(_sha256_map(ops_root), before_ops)
        self.assertEqual(_sha256_map(quarantine), before_q)
        self.assertEqual(repo.recover_interrupted_deletions(), (op_id,))
        self.assertFalse(quarantine.exists())
        self.assertEqual(repo.recover_interrupted_deletions(), ())


if __name__ == "__main__":
    unittest.main()
