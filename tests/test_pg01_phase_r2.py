"""PG-01 R-2：待记账终态的只读发现与显式重放入口。"""

from __future__ import annotations

import io
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

import launcher
from application.ports.run_repository import RunRepositoryLockError
from application.ports.terminal_accounting import (
    TerminalAccountingError,
    TerminalTarget,
)
from application.run_stages import RunStageRecorder
from domain.run.models import StageStatus
from infrastructure.persistence.operation_log import iter_operations
from infrastructure.persistence.run_coordinator import run_lock_identity
from infrastructure.persistence.run_repository import RunRepository
from infrastructure.persistence.terminal_accounting import FileTerminalAccounting
from tests.support.process_crash import assert_crashes


RUN_ID = "20261207T010203Z_abcdef12"
NOW = datetime(2026, 12, 7, 1, 2, 3, tzinfo=timezone.utc)


def _crash_after_terminal_intent(root: str) -> None:
    from unittest.mock import patch

    runs = RunRepository(root)
    recorder = RunStageRecorder(runs, RUN_ID, accounting=FileTerminalAccounting(root))
    recorder.start("cable_loss", now=NOW)
    with patch.object(
        RunRepository, "mutate_manifest", side_effect=lambda *_args, **_kwargs: os._exit(7)
    ):
        recorder.fail("cable_loss", "measurement failed", now=NOW)


class PendingTerminalEntryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "runs"
        self.runs = RunRepository(self.root)
        self.accounting = FileTerminalAccounting(self.root)
        self.runs.create_run({}, run_id=RUN_ID, now=NOW)

    def _recorder(self):
        return RunStageRecorder(self.runs, RUN_ID, accounting=self.accounting)

    def _interrupt_terminal(self, *, stage="cable_loss", target=TerminalTarget.FAILED):
        recorder = self._recorder()
        recorder.start(stage, now=NOW)
        with patch.object(self.runs, "mutate_manifest", side_effect=OSError("manifest busy")):
            with self.assertRaises(TerminalAccountingError) as caught:
                if target is TerminalTarget.FAILED:
                    recorder.fail(stage, "measurement failed", now=NOW)
                else:
                    recorder.cancel(stage, "operator stop", now=NOW)
        self.assertIsNotNone(caught.exception.pending_recovery)
        pending = self.accounting.get_terminal(RUN_ID, caught.exception.operation_id)
        self.assertEqual(self.accounting.list_pending(run_id=RUN_ID), (pending,))
        return pending

    def _control_files(self):
        identity = run_lock_identity(self.root, RUN_ID)
        return {
            path: path.read_bytes()
            for path in identity.control_directory.rglob("*")
            if path.is_file()
        }

    def test_cli_lists_pending_without_writing_manifest_or_control_files(self):
        pending = self._interrupt_terminal()
        manifest_before = (self.root / RUN_ID / "manifest.json").read_bytes()
        control_before = self._control_files()
        output = io.StringIO()

        with redirect_stdout(output):
            self.assertEqual(
                launcher.list_pending_terminal(RUN_ID, runs_root=self.root),
                launcher.EXIT_SUCCESS,
            )

        self.assertIn(f"operation_id={pending.operation_id}", output.getvalue())
        self.assertIn("stage=cable_loss", output.getvalue())
        self.assertIn("target=failed", output.getvalue())
        self.assertIn("reason=measurement failed", output.getvalue())
        self.assertIn("cleanup=unknown", output.getvalue())
        self.assertIn("created_at=", output.getvalue())
        self.assertEqual((self.root / RUN_ID / "manifest.json").read_bytes(), manifest_before)
        self.assertEqual(self._control_files(), control_before)

    def test_cli_list_unknown_run_is_not_reported_as_empty(self):
        error = io.StringIO()
        with redirect_stderr(error):
            self.assertEqual(
                launcher.list_pending_terminal("20261207T010203Z_ffffffff", runs_root=self.root),
                launcher.EXIT_RUN_NOT_FOUND,
            )
        self.assertIn("运行不存在", error.getvalue())

    def test_cli_list_survives_missing_run_directory_with_pending(self):
        pending = self._interrupt_terminal()
        shutil.rmtree(self.root / RUN_ID)
        output = io.StringIO()
        error = io.StringIO()

        with redirect_stdout(output), redirect_stderr(error):
            self.assertEqual(
                launcher.list_pending_terminal(RUN_ID, runs_root=self.root),
                launcher.EXIT_SUCCESS,
            )

        self.assertIn(pending.operation_id, output.getvalue())
        self.assertIn("目录缺失", error.getvalue())
        self.assertIn("需人工核查", error.getvalue())
        self.assertEqual(self.accounting.list_pending(run_id=RUN_ID), (pending,))

    def test_cli_retry_with_and_without_operation_id_is_idempotent(self):
        pending = self._interrupt_terminal()
        for operation_id in (None, pending.operation_id):
            with self.subTest(operation_id=operation_id), redirect_stdout(io.StringIO()):
                self.assertEqual(
                    launcher.retry_terminal(
                        RUN_ID, operation_id=operation_id, runs_root=self.root
                    ),
                    launcher.EXIT_SUCCESS,
                )

        manifest = self.runs.load_manifest(RUN_ID)
        self.assertIs(manifest.stage("cable_loss").status, StageStatus.FAILED)
        self.assertEqual(manifest.stage("cable_loss").error, "measurement failed")
        self.assertEqual(self.accounting.list_pending(run_id=RUN_ID), ())
        results = [
            event
            for _path, event in iter_operations(run_lock_identity(self.root, RUN_ID))
            if event["event"] == "terminal_accounting_result"
            and event["operation_id"] == UUID(pending.operation_id).hex
        ]
        self.assertEqual(len(results), 1)

        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(
                launcher.list_pending_terminal(RUN_ID, runs_root=self.root),
                launcher.EXIT_SUCCESS,
            )
        self.assertIn("没有待记账", output.getvalue())

    def test_exception_interrupt_after_terminal_intent_recovers_with_fresh_repository(self):
        self._recorder().start("cable_loss", now=NOW)
        with patch.object(
            RunRepository,
            "mutate_manifest",
            side_effect=KeyboardInterrupt("process crashed after terminal intent"),
        ):
            with self.assertRaises(KeyboardInterrupt):
                self._recorder().fail("cable_loss", "measurement failed", now=NOW)

        restarted = RunRepository(self.root)
        restarted_accounting = FileTerminalAccounting(self.root)
        [pending] = restarted_accounting.list_pending(run_id=RUN_ID)
        self.assertIs(restarted.load_manifest(RUN_ID).stage("cable_loss").status, StageStatus.RUNNING)

        for _ in range(2):
            with self.subTest(retry=_), redirect_stdout(io.StringIO()):
                self.assertEqual(
                    launcher.retry_terminal(
                        RUN_ID, operation_id=pending.operation_id, runs_root=self.root
                    ),
                    launcher.EXIT_SUCCESS,
                )

        manifest = restarted.load_manifest(RUN_ID)
        self.assertIs(manifest.stage("cable_loss").status, StageStatus.FAILED)
        self.assertEqual(manifest.stage("cable_loss").error, "measurement failed")
        self.assertEqual(restarted_accounting.list_pending(run_id=RUN_ID), ())
        results = [
            event
            for _path, event in iter_operations(run_lock_identity(self.root, RUN_ID))
            if event["event"] == "terminal_accounting_result"
            and event["operation_id"] == UUID(pending.operation_id).hex
        ]
        self.assertEqual(len(results), 1)

    def test_process_crash_after_terminal_intent_recovers_with_fresh_repository(self):
        assert_crashes(self, _crash_after_terminal_intent, str(self.root))
        restarted = RunRepository(self.root)
        restarted_accounting = FileTerminalAccounting(self.root)
        [pending] = restarted_accounting.list_pending(run_id=RUN_ID)
        self.assertIs(restarted.load_manifest(RUN_ID).stage("cable_loss").status, StageStatus.RUNNING)

        for _ in range(2):
            with self.subTest(retry=_), redirect_stdout(io.StringIO()):
                self.assertEqual(
                    launcher.retry_terminal(
                        RUN_ID, operation_id=pending.operation_id, runs_root=self.root
                    ),
                    launcher.EXIT_SUCCESS,
                )

        manifest = restarted.load_manifest(RUN_ID)
        self.assertIs(manifest.stage("cable_loss").status, StageStatus.FAILED)
        self.assertEqual(manifest.stage("cable_loss").error, "measurement failed")
        self.assertEqual(restarted_accounting.list_pending(run_id=RUN_ID), ())
        results = [
            event
            for _path, event in iter_operations(run_lock_identity(self.root, RUN_ID))
            if event["event"] == "terminal_accounting_result"
            and event["operation_id"] == UUID(pending.operation_id).hex
        ]
        self.assertEqual(len(results), 1)

    def test_cli_retry_uses_pending_facts_and_never_assembles_hardware(self):
        pending = self._interrupt_terminal(target=TerminalTarget.CANCELLED)
        with patch(
            "instrument.measurement_factory.create_measurement_port",
            side_effect=AssertionError("恢复不得连接仪器"),
        ), patch.object(
            launcher, "check_environment", side_effect=AssertionError("不应检查 GUI 环境")
        ), patch.object(
            launcher, "setup_logging", side_effect=AssertionError("不应初始化日志")
        ):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(
                    launcher.retry_terminal(
                        RUN_ID, operation_id=pending.operation_id, runs_root=self.root
                    ),
                    launcher.EXIT_SUCCESS,
                )
        self.assertIs(self.runs.load_manifest(RUN_ID).status.value, "cancelled")

    def test_cli_retry_rejects_ambiguous_multiple_pending_without_operation_id(self):
        first = self._interrupt_terminal()
        second = replace(
            first,
            operation_id="11111111111111111111111111111111",
            stage="driver_mapping",
        )
        self.accounting.record_terminal_intent(second)
        manifest_before = (self.root / RUN_ID / "manifest.json").read_bytes()
        error = io.StringIO()

        with redirect_stderr(error):
            self.assertEqual(
                launcher.retry_terminal(RUN_ID, runs_root=self.root),
                launcher.EXIT_RUN_INTEGRITY_ERROR,
            )

        self.assertIn("--operation-id", error.getvalue())
        self.assertCountEqual(self.accounting.list_pending(run_id=RUN_ID), (first, second))
        self.assertEqual((self.root / RUN_ID / "manifest.json").read_bytes(), manifest_before)

    def test_cli_retry_rejects_opposite_terminal_and_keeps_pending(self):
        pending = self._interrupt_terminal()
        recorder = self._recorder()
        recorder.cancel("cable_loss", "later stop", now=NOW)
        error = io.StringIO()

        with redirect_stderr(error):
            self.assertEqual(
                launcher.retry_terminal(
                    RUN_ID, operation_id=pending.operation_id, runs_root=self.root
                ),
                launcher.EXIT_RUN_INTEGRITY_ERROR,
            )

        self.assertIn("人工核查", error.getvalue())
        self.assertIn(pending.operation_id, error.getvalue())
        self.assertIs(self.runs.load_manifest(RUN_ID).status.value, "cancelled")
        self.assertEqual(self.accounting.list_pending(run_id=RUN_ID), (pending,))

    def test_cli_retry_rejects_completed_stage_and_keeps_pending(self):
        pending = self._interrupt_terminal(stage="amplifier")
        self._recorder().complete(
            "amplifier", {"value": 1}, result_path="results/amplifier.json", now=NOW
        )

        with redirect_stderr(io.StringIO()):
            self.assertEqual(
                launcher.retry_terminal(
                    RUN_ID, operation_id=pending.operation_id, runs_root=self.root
                ),
                launcher.EXIT_RUN_INTEGRITY_ERROR,
            )
        self.assertIs(self.runs.load_manifest(RUN_ID).stage("amplifier").status, StageStatus.COMPLETED)
        self.assertEqual(self.accounting.list_pending(run_id=RUN_ID), (pending,))

    def test_cli_retry_rejects_skipped_stage_and_keeps_pending(self):
        first = self._interrupt_terminal()
        pending = replace(
            first,
            operation_id="11111111111111111111111111111111",
            stage="driver_mapping",
        )
        self.accounting.record_terminal_intent(pending)
        self._recorder().skip("driver_mapping", now=NOW)
        manifest_before = (self.root / RUN_ID / "manifest.json").read_bytes()
        error = io.StringIO()

        with redirect_stderr(error):
            self.assertEqual(
                launcher.retry_terminal(
                    RUN_ID, operation_id=pending.operation_id, runs_root=self.root
                ),
                launcher.EXIT_RUN_INTEGRITY_ERROR,
            )

        self.assertIn("人工核查", error.getvalue())
        self.assertIn(pending.operation_id, error.getvalue())
        self.assertIs(
            self.runs.load_manifest(RUN_ID).stage("driver_mapping").status,
            StageStatus.SKIPPED,
        )
        self.assertCountEqual(self.accounting.list_pending(run_id=RUN_ID), (first, pending))
        self.assertEqual((self.root / RUN_ID / "manifest.json").read_bytes(), manifest_before)

    def test_cli_retry_rejects_forged_control_dto_and_keeps_pending(self):
        pending = self._interrupt_terminal()
        forged = replace(pending, reason="forged")
        with patch.object(FileTerminalAccounting, "get_terminal", return_value=forged), patch.object(
            self.runs, "mutate_manifest", wraps=self.runs.mutate_manifest
        ) as mutate:
            with redirect_stderr(io.StringIO()):
                self.assertEqual(
                    launcher.retry_terminal(
                        RUN_ID, operation_id=pending.operation_id, runs_root=self.root
                    ),
                    launcher.EXIT_RUN_INTEGRITY_ERROR,
                )
        mutate.assert_not_called()
        self.assertIs(self.runs.load_manifest(RUN_ID).stage("cable_loss").status, StageStatus.RUNNING)
        self.assertEqual(self.accounting.list_pending(run_id=RUN_ID), (pending,))

    def test_cli_retry_without_intent_fails_and_preserves_running_manifest(self):
        self._recorder().start("cable_loss", now=NOW)
        missing_id = "22222222222222222222222222222222"
        error = io.StringIO()

        with redirect_stderr(error):
            self.assertEqual(
                launcher.retry_terminal(
                    RUN_ID, operation_id=missing_id, runs_root=self.root
                ),
                launcher.EXIT_RUN_INTEGRITY_ERROR,
            )

        self.assertIn(missing_id, error.getvalue())
        self.assertIn("人工核查", error.getvalue())
        self.assertIs(self.runs.load_manifest(RUN_ID).stage("cable_loss").status, StageStatus.RUNNING)
        self.assertEqual(self.accounting.list_pending(run_id=RUN_ID), ())

    def test_cli_result_event_failure_reports_committed_but_pending(self):
        pending = self._interrupt_terminal()
        with patch.object(
            FileTerminalAccounting, "retry_terminal", side_effect=OSError("result event unavailable")
        ):
            error = io.StringIO()
            with redirect_stderr(error):
                self.assertEqual(
                    launcher.retry_terminal(
                        RUN_ID, operation_id=pending.operation_id, runs_root=self.root
                    ),
                    launcher.EXIT_RUN_INTEGRITY_ERROR,
                )

        self.assertIn("终态已提交", error.getvalue())
        self.assertIn("人工核查", error.getvalue())
        self.assertIn(pending.operation_id, error.getvalue())
        self.assertIs(self.runs.load_manifest(RUN_ID).status.value, "failed")
        self.assertEqual(self.accounting.list_pending(run_id=RUN_ID), (pending,))

    def test_cli_commit_then_lock_release_failure_reports_committed_but_pending(self):
        pending = self._interrupt_terminal()
        original = RunRepository.mutate_manifest

        def commit_then_fail(repository, *args, **kwargs):
            original(repository, *args, **kwargs)
            raise RunRepositoryLockError(
                "manifest committed but lock release failed",
                run_id=RUN_ID,
                operation="retry-terminal",
                commit_state="committed",
            )

        with patch.object(RunRepository, "mutate_manifest", autospec=True, side_effect=commit_then_fail):
            error = io.StringIO()
            with redirect_stderr(error):
                self.assertEqual(
                    launcher.retry_terminal(
                        RUN_ID, operation_id=pending.operation_id, runs_root=self.root
                    ),
                    launcher.EXIT_RUN_INTEGRITY_ERROR,
                )

        self.assertIn("终态已提交但记账未持久化", error.getvalue())
        self.assertIn("人工核查", error.getvalue())
        self.assertIn(pending.operation_id, error.getvalue())
        self.assertIs(self.runs.load_manifest(RUN_ID).status.value, "failed")
        self.assertEqual(self.accounting.list_pending(run_id=RUN_ID), (pending,))

    def test_cli_unknown_commit_state_is_not_reported_as_uncommitted(self):
        pending = self._interrupt_terminal()
        with patch.object(
            RunRepository,
            "mutate_manifest",
            autospec=True,
            side_effect=RunRepositoryLockError(
                "commit result unknown",
                run_id=RUN_ID,
                operation="retry-terminal",
                commit_state="unknown",
            ),
        ):
            error = io.StringIO()
            with redirect_stderr(error):
                self.assertEqual(
                    launcher.retry_terminal(
                        RUN_ID, operation_id=pending.operation_id, runs_root=self.root
                    ),
                    launcher.EXIT_RUN_INTEGRITY_ERROR,
                )

        self.assertIn("提交结果不确定", error.getvalue())
        self.assertNotIn("待记账终态重放失败", error.getvalue())
        self.assertIs(self.runs.load_manifest(RUN_ID).stage("cable_loss").status, StageStatus.RUNNING)
        self.assertEqual(self.accounting.list_pending(run_id=RUN_ID), (pending,))

    def test_cli_corrupt_record_fails_closed_for_list_and_retry(self):
        pending = self._interrupt_terminal()
        identity = run_lock_identity(self.root, RUN_ID)
        event_path = (
            identity.control_directory / "operations" / UUID(pending.operation_id).hex / "broken.json"
        )
        event_path.write_text("{bad", encoding="utf-8")

        for command in (launcher.list_pending_terminal, launcher.retry_terminal):
            with self.subTest(command=command.__name__):
                error = io.StringIO()
                with redirect_stderr(error):
                    self.assertEqual(
                        command(RUN_ID, runs_root=self.root),
                        launcher.EXIT_RUN_INTEGRITY_ERROR,
                    )
                self.assertIn("人工核查", error.getvalue())
                self.assertIn("broken.json", error.getvalue())
        self.assertIs(self.runs.load_manifest(RUN_ID).stage("cable_loss").status, StageStatus.RUNNING)


if __name__ == "__main__":
    unittest.main()
