"""PG-01 R-1：启动续清与待恢复发现的生产入口。"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import launcher
from application.run_stages import RunStageRecorder
from infrastructure.persistence.operation_log import append_event, iter_operations
from infrastructure.persistence.run_coordinator import run_lock_identity
from infrastructure.persistence.run_repository import RunRepository
from tests.support.process_crash import assert_crashes


RUN_ID = "20261022T153000Z_a1b2c3d4"
NOW = datetime(2026, 10, 22, 15, 30, tzinfo=timezone.utc)


def _crash_after_file_discard_intent(root: str) -> None:
    from unittest.mock import patch

    runs = RunRepository(root)
    layout, _ = runs.create_run({"demo": True}, run_id=RUN_ID, now=NOW)
    target = layout.results_dir / "result.json"
    target.write_text('{"ok": true}', encoding="utf-8")
    runs.register_file(RUN_ID, target)
    with patch(
        "infrastructure.persistence.run_repository.save_run_manifest",
        side_effect=lambda *_args: os._exit(7),
    ):
        runs.discard_file(RUN_ID, "results/result.json")


class PendingRecoveryEntryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "runs"
        self.runs = RunRepository(self.root)

    def _interrupt_file_discard(self):
        layout, _ = self.runs.create_run({"demo": True}, run_id=RUN_ID, now=NOW)
        target = layout.results_dir / "result.json"
        target.write_text('{"ok": true}', encoding="utf-8")
        self.runs.register_file(RUN_ID, target)
        with patch(
            "infrastructure.persistence.run_repository.save_run_manifest",
            side_effect=KeyboardInterrupt("crash"),
        ):
            with self.assertRaises(KeyboardInterrupt):
                self.runs.discard_file(RUN_ID, "results/result.json")

    def test_exception_interrupt_after_discard_intent_recovers_with_fresh_repository(self):
        self._interrupt_file_discard()
        target = self.root / RUN_ID / "results" / "result.json"
        self.assertFalse(target.exists())

        restarted = RunRepository(self.root)
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(
                launcher.list_pending_recovery(runs_root=self.root), launcher.EXIT_SUCCESS
            )
            self.assertEqual(
                launcher.recover_pending(runs_root=self.root), launcher.EXIT_SUCCESS
            )
            self.assertEqual(
                launcher.recover_pending(runs_root=self.root), launcher.EXIT_SUCCESS
            )

        self.assertIn("待恢复已认领隔离项: 1", output.getvalue())
        self.assertIn("file_discard_intent", output.getvalue())
        self.assertIn("没有需要续清", output.getvalue())
        self.assertTrue(target.is_file())
        manifest = restarted.load_manifest(RUN_ID)
        reference = next(item for item in manifest.outputs if item.path == "results/result.json")
        self.assertEqual(reference.sha256, hashlib.sha256(target.read_bytes()).hexdigest())

    def test_process_crash_after_discard_intent_recovers_with_fresh_repository(self):
        assert_crashes(self, _crash_after_file_discard_intent, str(self.root))
        target = self.root / RUN_ID / "results" / "result.json"
        self.assertFalse(target.exists())

        restarted = RunRepository(self.root)
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(
                launcher.recover_pending(runs_root=self.root), launcher.EXIT_SUCCESS
            )
            self.assertEqual(
                launcher.recover_pending(runs_root=self.root), launcher.EXIT_SUCCESS
            )
        self.assertIn("已续清 operation_id:", output.getvalue())
        self.assertIn("没有需要续清", output.getvalue())
        self.assertTrue(target.is_file())
        reference = next(
            item for item in restarted.load_manifest(RUN_ID).outputs
            if item.path == "results/result.json"
        )
        self.assertEqual(reference.sha256, hashlib.sha256(target.read_bytes()).hexdigest())

    def test_cli_lists_and_recovers_all_three_claimed_operation_types_idempotently(self):
        self._interrupt_file_discard()
        self.runs.create_run({"demo": True}, run_id="delete-me", now=NOW)
        with patch(
            "infrastructure.persistence.run_repository.shutil.rmtree",
            side_effect=OSError("busy"),
        ):
            with self.assertRaises(Exception):
                self.runs.discard_run("delete-me")
        self.runs.create_run({"demo": True}, run_id="stage-me", now=NOW)
        with patch(
            "infrastructure.persistence.run_repository.save_run_manifest",
            side_effect=OSError("replace failed"),
        ):
            with self.assertRaises(OSError):
                RunStageRecorder(self.runs, "stage-me").complete(
                    "amplifier", {"new": True}, result_path="results/main.json", now=NOW,
                )

        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(
                launcher.list_pending_recovery(runs_root=self.root), launcher.EXIT_SUCCESS
            )
        self.assertIn("待恢复已认领隔离项: 3", output.getvalue())
        for event in ("file_discard_intent", "run_delete_intent", "stage_files_intent"):
            self.assertIn(event, output.getvalue())
        self.assertIn(".run-control", output.getvalue())

        with redirect_stdout(io.StringIO()):
            self.assertEqual(
                launcher.recover_pending(runs_root=self.root), launcher.EXIT_SUCCESS
            )
        self.assertTrue((self.root / RUN_ID / "results" / "result.json").is_file())
        self.assertFalse((self.root / "delete-me").exists())
        self.assertFalse((self.root / "stage-me" / "results" / "main.json").exists())
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(
                launcher.list_pending_recovery(runs_root=self.root), launcher.EXIT_SUCCESS
            )
            self.assertEqual(
                launcher.recover_pending(runs_root=self.root), launcher.EXIT_SUCCESS
            )
        self.assertIn("没有待恢复的已认领隔离项", output.getvalue())
        self.assertIn("没有需要续清", output.getvalue())

    def test_read_only_discovery_does_not_create_or_change_control_files(self):
        self._interrupt_file_discard()
        identity = run_lock_identity(self.root, "recovery")
        before = {
            path: path.read_bytes()
            for path in identity.control_directory.rglob("*") if path.is_file()
        }
        with redirect_stdout(io.StringIO()):
            self.assertEqual(
                launcher.list_pending_recovery(runs_root=self.root), launcher.EXIT_SUCCESS
            )
        after = {
            path: path.read_bytes()
            for path in identity.control_directory.rglob("*") if path.is_file()
        }
        self.assertEqual(after, before)

    def test_corrupt_record_requires_manual_review_and_recovery_does_not_run(self):
        self._interrupt_file_discard()
        identity = run_lock_identity(self.root, "recovery")
        records = [record for _path, record in iter_operations(identity)]
        operation_id = records[0]["operation_id"]
        event_path = identity.control_directory / "operations" / operation_id / "broken.json"
        event_path.write_text("{bad", encoding="utf-8")
        for command in (launcher.list_pending_recovery, launcher.recover_pending):
            error = io.StringIO()
            with redirect_stderr(error), patch.object(
                self.runs, "recover_interrupted_deletions"
            ) as recover:
                self.assertEqual(command(runs_root=self.root), launcher.EXIT_RUN_INTEGRITY_ERROR)
            self.assertIn("人工核查", error.getvalue())
            self.assertIn("broken.json", error.getvalue())
            recover.assert_not_called()
        self.assertFalse((self.root / RUN_ID / "results" / "result.json").exists())

    def test_unknown_recovery_record_is_reported_not_silently_succeeded(self):
        self._interrupt_file_discard()
        identity = run_lock_identity(self.root, "recovery")
        operation_id = next(iter_operations(identity))[1]["operation_id"]
        append_event(
            identity, operation_id, "file_discard_recovery_result", run_id=RUN_ID,
            details={"state": "unknown"},
        )
        error = io.StringIO()
        with redirect_stderr(error):
            self.assertEqual(
                launcher.recover_pending(runs_root=self.root), launcher.EXIT_RUN_INTEGRITY_ERROR
            )
        self.assertIn(operation_id, error.getvalue())
        self.assertIn("人工核查", error.getvalue())

    def test_recovery_failure_reports_operation_id_and_preserves_claim(self):
        layout, _ = self.runs.create_run({"demo": True}, run_id=RUN_ID, now=NOW)
        with patch(
            "infrastructure.persistence.run_repository.shutil.rmtree",
            side_effect=OSError("busy"),
        ):
            with self.assertRaises(Exception):
                self.runs.discard_run(RUN_ID)
        identity = run_lock_identity(self.root, "recovery")
        record = next(iter_operations(identity))[1]
        operation_id = record["operation_id"]
        quarantine = Path(record["details"]["quarantine"])
        error = io.StringIO()
        with patch(
            "infrastructure.persistence.run_repository.shutil.rmtree",
            side_effect=OSError("still busy"),
        ), redirect_stderr(error):
            self.assertEqual(
                launcher.recover_pending(runs_root=self.root), launcher.EXIT_RUN_INTEGRITY_ERROR
            )
        self.assertIn(operation_id, error.getvalue())
        self.assertIn("人工核查", error.getvalue())
        self.assertTrue(quarantine.is_dir())

    def test_legacy_claim_is_discovered_without_event_log(self):
        self._interrupt_file_discard()
        identity = run_lock_identity(self.root, "recovery")
        run_identity = run_lock_identity(self.root, RUN_ID)
        quarantine = identity.control_directory / "discards" / f"{run_identity.digest}-legacy"
        quarantine.parent.mkdir(parents=True, exist_ok=True)
        quarantine.write_text("quarantined", encoding="utf-8")
        claim_path = identity.control_directory / "discards" / "legacy.json"
        claim_path.write_text(json.dumps({
            "root": str(identity.root), "run_id": RUN_ID, "quarantine": str(quarantine),
            "protocol": "pg01-file-discard-v1", "relative_path": "results/result.json",
        }), encoding="utf-8")
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(
                launcher.list_pending_recovery(runs_root=self.root), launcher.EXIT_SUCCESS
            )
        self.assertIn("legacy\tpg01-file-discard-v1", output.getvalue())
        with redirect_stdout(io.StringIO()):
            self.assertEqual(
                launcher.recover_pending(runs_root=self.root), launcher.EXIT_SUCCESS
            )
        self.assertFalse(claim_path.exists())
        self.assertFalse(quarantine.exists())

    def test_legacy_run_deletion_claim_is_discovered_and_recovered(self):
        self.runs.create_run({"demo": True}, run_id=RUN_ID, now=NOW)
        identity = run_lock_identity(self.root, "recovery")
        run_identity = run_lock_identity(self.root, RUN_ID)
        quarantine = identity.control_directory / "runs" / f"{run_identity.digest}-legacy"
        quarantine.parent.mkdir(parents=True, exist_ok=True)
        quarantine.mkdir()
        claim_path = quarantine.parent / "legacy.json"
        claim_path.write_text(json.dumps({
            "root": str(identity.root), "run_id": RUN_ID, "quarantine": str(quarantine),
            "protocol": "pg01-run-deletion-v1",
        }), encoding="utf-8")
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(
                launcher.list_pending_recovery(runs_root=self.root), launcher.EXIT_SUCCESS
            )
            self.assertEqual(
                launcher.recover_pending(runs_root=self.root), launcher.EXIT_SUCCESS
            )
        self.assertIn("legacy\tpg01-run-deletion-v1", output.getvalue())
        self.assertFalse(claim_path.exists())
        self.assertFalse(quarantine.exists())
        self.assertTrue(self.runs.layout(RUN_ID).run_directory.exists())

    def test_completed_operations_are_not_reported_as_pending(self):
        self.runs.create_run({"demo": True}, run_id=RUN_ID, now=NOW)
        layout = self.runs.layout(RUN_ID)
        target = layout.results_dir / "result.json"
        target.write_text('{"ok": true}', encoding="utf-8")
        self.runs.register_file(RUN_ID, target)
        self.runs.discard_file(RUN_ID, "results/result.json")
        RunStageRecorder(self.runs, RUN_ID).complete(
            "amplifier", {"new": True}, result_path="results/main.json", now=NOW,
        )
        self.runs.create_run({"demo": True}, run_id="delete-me", now=NOW)
        self.runs.discard_run("delete-me")

        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(
                launcher.list_pending_recovery(runs_root=self.root), launcher.EXIT_SUCCESS
            )
            self.assertEqual(
                launcher.recover_pending(runs_root=self.root), launcher.EXIT_SUCCESS
            )
        self.assertIn("没有待恢复的已认领隔离项", output.getvalue())
        self.assertIn("没有需要续清", output.getvalue())

    def test_committed_file_discard_with_leftover_quarantine_stays_pending(self):
        layout, _ = self.runs.create_run({"demo": True}, run_id=RUN_ID, now=NOW)
        target = layout.results_dir / "result.json"
        target.write_text('{"ok": true}', encoding="utf-8")
        self.runs.register_file(RUN_ID, target)
        identity = run_lock_identity(self.root, "recovery")
        original_unlink = Path.unlink

        def fail_quarantine_unlink(path, *args, **kwargs):
            if path.parent == identity.control_directory / "discards":
                raise OSError("busy")
            return original_unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", new=fail_quarantine_unlink):
            self.runs.discard_file(RUN_ID, "results/result.json")
        self.assertFalse(target.exists())
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(
                launcher.list_pending_recovery(runs_root=self.root), launcher.EXIT_SUCCESS
            )
        self.assertIn("待恢复已认领隔离项: 1", output.getvalue())
        self.assertIn("file_discard_intent", output.getvalue())
        self.assertIn("committed", output.getvalue())
        with redirect_stdout(io.StringIO()):
            self.assertEqual(
                launcher.recover_pending(runs_root=self.root), launcher.EXIT_SUCCESS
            )
        output = io.StringIO()
        with redirect_stdout(output):
            launcher.list_pending_recovery(runs_root=self.root)
        self.assertIn("没有待恢复的已认领隔离项", output.getvalue())

    def test_intent_only_run_deletion_is_discovered_and_converged(self):
        self.runs.create_run({"demo": True}, run_id=RUN_ID, now=NOW)
        with patch.object(Path, "replace", side_effect=KeyboardInterrupt("crash")):
            with self.assertRaises(KeyboardInterrupt):
                self.runs.discard_run(RUN_ID)
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(
                launcher.list_pending_recovery(runs_root=self.root), launcher.EXIT_SUCCESS
            )
        self.assertIn("待恢复已认领隔离项: 1", output.getvalue())
        self.assertIn("run_delete_intent", output.getvalue())
        self.assertIn("interrupted", output.getvalue())
        with redirect_stdout(io.StringIO()):
            self.assertEqual(
                launcher.recover_pending(runs_root=self.root), launcher.EXIT_SUCCESS
            )
        self.assertTrue(self.runs.layout(RUN_ID).run_directory.exists())
        output = io.StringIO()
        with redirect_stdout(output):
            launcher.list_pending_recovery(runs_root=self.root)
        self.assertIn("没有待恢复的已认领隔离项", output.getvalue())

    def test_intent_only_run_deletion_with_missing_evidence_is_not_hidden(self):
        self.runs.create_run({"demo": True}, run_id=RUN_ID, now=NOW)
        with patch.object(Path, "replace", side_effect=KeyboardInterrupt("crash")):
            with self.assertRaises(KeyboardInterrupt):
                self.runs.discard_run(RUN_ID)
        self.runs.layout(RUN_ID).run_directory.rename(
            self.runs.layout(RUN_ID).run_directory.with_name("removed-externally")
        )
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(
                launcher.list_pending_recovery(runs_root=self.root), launcher.EXIT_SUCCESS
            )
        self.assertIn("待恢复已认领隔离项: 1", output.getvalue())
        error = io.StringIO()
        with redirect_stderr(error):
            self.assertEqual(
                launcher.recover_pending(runs_root=self.root), launcher.EXIT_RUN_INTEGRITY_ERROR
            )
        self.assertIn("人工核查", error.getvalue())

    def test_deleted_run_stage_history_does_not_block_pending_deletion_recovery(self):
        self.runs.create_run({"demo": True}, run_id=RUN_ID, now=NOW)
        recorder = RunStageRecorder(self.runs, RUN_ID)
        recorder.complete(
            "amplifier", {"new": True}, result_path="results/main.json", now=NOW,
        )
        for stage in recorder.repository.load_manifest(RUN_ID).stages:
            if stage != "amplifier":
                recorder.skip(stage, now=NOW)
        recorder.complete_run(now=NOW)
        with patch(
            "infrastructure.persistence.run_repository.shutil.rmtree",
            side_effect=OSError("busy"),
        ):
            with self.assertRaises(Exception):
                self.runs.discard_run(RUN_ID)
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(
                launcher.list_pending_recovery(runs_root=self.root), launcher.EXIT_SUCCESS
            )
        self.assertIn("待恢复已认领隔离项: 1", output.getvalue())
        self.assertIn("run_delete_intent", output.getvalue())
        self.assertNotIn("stage_files_intent", output.getvalue())
        with redirect_stdout(io.StringIO()):
            self.assertEqual(
                launcher.recover_pending(runs_root=self.root), launcher.EXIT_SUCCESS
            )
            self.assertEqual(
                launcher.recover_pending(runs_root=self.root), launcher.EXIT_SUCCESS
            )
        self.assertFalse(self.runs.layout(RUN_ID).run_directory.exists())

    def test_cross_type_events_fail_closed_without_touching_quarantine(self):
        conflicting_events = (
            ("run_delete_result", {"state": "committed"}),
            ("run_delete_recovery_result", {"state": "committed"}),
            ("stage_files_recovery_result", {"state": "committed"}),
        )
        for event, details in conflicting_events:
            with self.subTest(event=event), tempfile.TemporaryDirectory() as directory:
                runs = RunRepository(Path(directory) / "runs")
                layout, _ = runs.create_run({"demo": True}, run_id=RUN_ID, now=NOW)
                target = layout.results_dir / "result.json"
                target.write_text('{"ok": true}', encoding="utf-8")
                runs.register_file(RUN_ID, target)
                with patch(
                    "infrastructure.persistence.run_repository.save_run_manifest",
                    side_effect=KeyboardInterrupt("crash"),
                ):
                    with self.assertRaises(KeyboardInterrupt):
                        runs.discard_file(RUN_ID, "results/result.json")
                identity = run_lock_identity(runs.root, "recovery")
                record = next(iter_operations(identity))[1]
                operation_id = record["operation_id"]
                quarantine = Path(record["details"]["quarantine"])
                append_event(identity, operation_id, event, run_id=RUN_ID, details=details)
                for command in (launcher.list_pending_recovery, launcher.recover_pending):
                    error = io.StringIO()
                    with redirect_stderr(error):
                        self.assertEqual(
                            command(runs_root=runs.root), launcher.EXIT_RUN_INTEGRITY_ERROR
                        )
                    self.assertIn(operation_id, error.getvalue())
                    self.assertIn("人工核查", error.getvalue())
                    self.assertTrue(quarantine.exists())
                    self.assertFalse(target.exists())
                with self.assertRaisesRegex(ValueError, "事件类型冲突"):
                    runs.recover_interrupted_deletions()
                self.assertTrue(quarantine.exists())


class StartupRecoveryTests(unittest.TestCase):
    def test_gui_composition_recovers_claimed_items_on_start(self):
        from presentation.qt.composition import build_gui_data_service

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "runs"
            runs = RunRepository(root)
            layout, _ = runs.create_run({"demo": True}, run_id=RUN_ID, now=NOW)
            with patch(
                "infrastructure.persistence.run_repository.shutil.rmtree",
                side_effect=OSError("busy"),
            ):
                with self.assertRaises(Exception):
                    runs.discard_run(RUN_ID)
            with patch(
                "presentation.qt.composition.RunRepository", return_value=runs
            ) as repository_type, self.assertLogs("pa_auto_test.presentation.qt.composition", level="INFO") as logs:
                build_gui_data_service(runs_root=root)
            repository_type.assert_called_once()
            self.assertFalse(layout.run_directory.exists())
            self.assertTrue(any("启动续清" in item and "operation_id=" in item for item in logs.output))

    def test_recovery_failure_does_not_block_gui_and_requires_manual_review(self):
        from presentation.qt.composition import build_gui_data_service

        with tempfile.TemporaryDirectory() as directory:
            with patch("presentation.qt.composition.RunRepository") as repository_type:
                repository_type.return_value.recover_interrupted_deletions.side_effect = OSError(
                    "disk busy"
                )
                with self.assertLogs("pa_auto_test.presentation.qt.composition", level="ERROR") as logs:
                    service = build_gui_data_service(runs_root=Path(directory) / "runs")
            self.assertIsNotNone(service)
            self.assertIn("disk busy", "\n".join(logs.output))
            self.assertIn("operation_id=", "\n".join(logs.output))
            self.assertIn("人工核查", "\n".join(logs.output))

    def test_legacy_claim_failure_logs_its_operation_id(self):
        from presentation.qt.composition import build_gui_data_service

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "runs"
            runs = RunRepository(root)
            runs.create_run({"demo": True}, run_id="legacy-run", now=NOW)
            identity = run_lock_identity(root, "recovery")
            run_identity = run_lock_identity(root, "legacy-run")
            quarantine = identity.control_directory / "runs" / f"{run_identity.digest}-legacy"
            quarantine.parent.mkdir(parents=True, exist_ok=True)
            quarantine.mkdir()
            claim_path = quarantine.parent / "legacy.json"
            claim_path.write_text(json.dumps({
                "root": str(identity.root), "run_id": "legacy-run", "quarantine": str(quarantine),
                "protocol": "pg01-run-deletion-v1",
            }), encoding="utf-8")
            with patch(
                "infrastructure.persistence.run_repository.shutil.rmtree",
                side_effect=OSError("busy"),
            ), self.assertLogs("pa_auto_test.presentation.qt.composition", level="ERROR") as logs:
                service = build_gui_data_service(runs_root=root)
            self.assertIsNotNone(service)
            self.assertIn("operation_id=legacy", "\n".join(logs.output))
            self.assertIn("人工核查", "\n".join(logs.output))
            self.assertTrue(claim_path.exists())
            self.assertTrue(quarantine.exists())

    def test_recovery_failure_is_written_to_application_log_file(self):
        from infrastructure.logging import app_logging
        from presentation.qt.composition import build_gui_data_service

        with tempfile.TemporaryDirectory() as directory:
            app_logging.reset_logging()
            try:
                log_path = app_logging.setup_logging(Path(directory) / "logs")
                with patch("presentation.qt.composition.RunRepository") as repository_type:
                    repository_type.return_value.recover_interrupted_deletions.side_effect = OSError(
                        "disk busy"
                    )
                    build_gui_data_service(runs_root=Path(directory) / "runs")
                for handler in logging.getLogger(app_logging.ROOT_LOGGER_NAME).handlers:
                    handler.flush()
                content = log_path.read_text(encoding="utf-8")
            finally:
                app_logging.reset_logging()
        self.assertIn("disk busy", content)
        self.assertIn("operation_id=", content)
        self.assertIn("人工核查", content)
        self.assertIn("pa_auto_test.presentation.qt.composition", content)
