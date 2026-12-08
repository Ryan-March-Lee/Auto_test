"""PG-02 F1：清理意图/结果事实、顺序关联与重启未知语义。"""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from application.ports.cleanup_events import (
    CLEANUP_EVENT_VERSION,
    CleanupEvent,
    CleanupEventKind,
    CleanupEventPort,
    CleanupLifecycle,
)
from application.ports.terminal_accounting import (
    CleanupFacts,
    CleanupState,
    TerminalTarget,
)
from application.run_stages import RunStageRecorder
from domain.run.models import RunStatus, StageStatus
from infrastructure.persistence.cleanup_events import FileCleanupEvents
from infrastructure.persistence.operation_log import append_event, iter_operations
from infrastructure.persistence.run_coordinator import run_lock_identity
from infrastructure.persistence.run_repository import RunRepository
from infrastructure.persistence.terminal_accounting import FileTerminalAccounting


RUN_ID = "20261208T010203Z_abcdef12"
STAGE = "cable_loss"
CREATED_AT = datetime(2026, 12, 8, 1, 2, 3, tzinfo=timezone.utc)
NOW = datetime(2026, 12, 8, 1, 2, 4, tzinfo=timezone.utc)


def _intent(operation_id: str = "a" * 32, **changes) -> CleanupEvent:
    values = {
        "operation_id": operation_id,
        "run_id": RUN_ID,
        "stage": STAGE,
        "kind": CleanupEventKind.INTENT,
        "created_at": "2026-12-08T01:02:03Z",
        "reason": "normal",
    }
    values.update(changes)
    return CleanupEvent(**values)


def _result(operation_id: str = "a" * 32, state=CleanupState.SUCCEEDED, **changes) -> CleanupEvent:
    values = {
        "operation_id": operation_id,
        "run_id": RUN_ID,
        "stage": STAGE,
        "kind": CleanupEventKind.RESULT,
        "created_at": "2026-12-08T01:02:04Z",
        "cleanup": CleanupFacts(state),
        "reason": "cleanup observed",
    }
    values.update(changes)
    return CleanupEvent(**values)


class CleanupEventFactTests(unittest.TestCase):
    def test_round_trip_preserves_identity_and_cleanup_evidence(self):
        facts = CleanupFacts(
            CleanupState.FAILED,
            {"rf_output": "failed"},
            ("rf close failed",),
        )
        event = _result(cleanup=facts, reason="measurement_error")

        restored = CleanupEvent.from_dict(event.to_dict())

        self.assertEqual(restored, event)
        self.assertEqual(restored.record_version, CLEANUP_EVENT_VERSION)
        self.assertEqual(restored.cleanup.evidence, {"rf_output": "failed"})

    def test_intent_cannot_claim_success_and_result_cannot_be_unknown(self):
        with self.assertRaises(ValueError):
            _intent(cleanup=CleanupFacts(CleanupState.SUCCEEDED))
        with self.assertRaises(ValueError):
            _result(state=CleanupState.UNKNOWN)

    def test_unsupported_version_is_rejected(self):
        with self.assertRaises(ValueError):
            replace(_intent(), record_version=2)

    def test_intent_only_projects_to_unknown(self):
        lifecycle = CleanupLifecycle.from_events((_intent(),))

        self.assertTrue(lifecycle.cleanup_unknown)
        self.assertIs(lifecycle.cleanup.state, CleanupState.UNKNOWN)

    def test_result_without_intent_and_cross_stage_identity_are_rejected(self):
        with self.assertRaises(ValueError):
            CleanupLifecycle.from_events((_result(),))
        with self.assertRaises(ValueError):
            CleanupLifecycle.from_events((_intent(), _result(stage="amplifier")))


class FileCleanupEventTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "runs"
        self.runs = RunRepository(self.root)
        self.layout, _ = self.runs.create_run({}, run_id=RUN_ID, now=CREATED_AT)
        self.events = FileCleanupEvents(self.root)
        self.assertIsInstance(self.events, CleanupEventPort)

    def test_persisted_envelope_keeps_fact_inside_details(self):
        intent = _intent()
        self.events.record_cleanup_intent(intent)

        identity = run_lock_identity(self.root, RUN_ID)
        records = [record for _path, record in iter_operations(identity)]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["event"], "cleanup_intent")
        self.assertEqual(records[0]["details"], {"fact": intent.to_dict()})
        self.assertNotIn("stage", records[0])

    def test_restart_after_intent_never_reports_success(self):
        self.events.record_cleanup_intent(_intent())

        restarted = FileCleanupEvents(self.root).get_cleanup(RUN_ID, "a" * 32)

        self.assertEqual(len(restarted.events), 1)
        self.assertTrue(restarted.cleanup_unknown)
        self.assertIs(restarted.cleanup.state, CleanupState.UNKNOWN)

    def test_result_round_trip_and_stage_filter_after_restart(self):
        self.events.record_cleanup_intent(_intent())
        facts = CleanupFacts(CleanupState.FAILED, {"resources": "failed"}, ("close failed",))
        self.events.record_cleanup_result(_result(cleanup=facts))

        restarted = FileCleanupEvents(self.root)
        lifecycle = restarted.get_cleanup(RUN_ID, "a" * 32)

        self.assertEqual(lifecycle.cleanup, facts)
        self.assertEqual(restarted.list_cleanup(run_id=RUN_ID, stage=STAGE), (lifecycle,))
        self.assertEqual(restarted.list_cleanup(run_id=RUN_ID, stage="amplifier"), ())

    def test_result_without_intent_fails_without_writing_an_event(self):
        with self.assertRaises(ValueError):
            self.events.record_cleanup_result(_result())

        identity = run_lock_identity(self.root, RUN_ID)
        self.assertEqual(tuple(iter_operations(identity)), ())

    def test_idempotent_replay_and_conflicting_intent(self):
        intent = _intent()
        self.events.record_cleanup_intent(intent)
        self.events.record_cleanup_intent(intent)
        self.events.record_cleanup_result(_result())
        self.events.record_cleanup_result(_result())

        with self.assertRaises(ValueError):
            self.events.record_cleanup_intent(replace(intent, reason="cancelled"))
        with self.assertRaises(ValueError):
            self.events.record_cleanup_result(_result(state=CleanupState.FAILED))

        lifecycle = self.events.get_cleanup(RUN_ID, intent.operation_id)
        self.assertEqual(len(lifecycle.events), 2)
        self.assertIs(lifecycle.cleanup.state, CleanupState.SUCCEEDED)

    def test_out_of_order_timestamp_is_rejected(self):
        self.events.record_cleanup_intent(_intent())

        with self.assertRaises(ValueError):
            self.events.record_cleanup_result(_result(created_at="2026-12-08T01:02:02Z"))

    def test_missing_operation_is_not_synthesized(self):
        with self.assertRaises(FileNotFoundError):
            self.events.get_cleanup(RUN_ID, "b" * 32)

    def test_envelope_identity_mismatch_requires_manual_review(self):
        identity = run_lock_identity(self.root, RUN_ID)
        append_event(
            identity,
            "a" * 32,
            "cleanup_intent",
            run_id="another-run",
            details={"fact": _intent().to_dict()},
        )

        with self.assertRaises(ValueError):
            self.events.list_cleanup(run_id="another-run")

    def test_normal_completion_is_distinct_from_cleanup_success(self):
        self.events.record_cleanup_intent(_intent(reason="normal"))
        self.events.record_cleanup_result(_result())
        recorder = RunStageRecorder(self.runs, RUN_ID)
        recorder.complete(STAGE, {"value": 1}, now=NOW)
        recorder.skip("driver_mapping", now=NOW)
        recorder.skip("amplifier", now=NOW)
        recorder.complete_run(now=NOW)

        restarted = FileCleanupEvents(self.root)
        lifecycle = restarted.get_cleanup(RUN_ID, "a" * 32)
        manifest = self.runs.load_manifest(RUN_ID)

        self.assertIs(lifecycle.cleanup.state, CleanupState.SUCCEEDED)
        self.assertIs(manifest.stage(STAGE).status, StageStatus.COMPLETED)
        self.assertIs(manifest.status, RunStatus.COMPLETED)

    def test_recorder_accepts_cleanup_operation_identity_for_both_terminal_targets(self):
        cases = (
            (TerminalTarget.CANCELLED, "cable_loss", "cancelled", CleanupState.SUCCEEDED, "c" * 32),
            (TerminalTarget.FAILED, "driver_mapping", "measurement_error", CleanupState.FAILED, "d" * 32),
        )
        for target, stage, trigger, cleanup_state, operation_id in cases:
            with self.subTest(target=target):
                import shutil

                shutil.rmtree(self.root / RUN_ID, ignore_errors=True)
                self.runs.create_run({}, run_id=RUN_ID, now=CREATED_AT)
                recorder = RunStageRecorder(
                    self.runs, RUN_ID, accounting=FileTerminalAccounting(self.root)
                )
                facts = CleanupFacts(cleanup_state)
                self.events.record_cleanup_intent(_intent(operation_id, stage=stage, reason=trigger))
                self.events.record_cleanup_result(_result(operation_id, stage=stage, state=cleanup_state))
                recorder.start(stage, now=NOW)
                if target is TerminalTarget.CANCELLED:
                    recorder.cancel(stage, cleanup=facts, now=NOW, operation_id=operation_id)
                else:
                    recorder.fail(stage, trigger, cleanup=facts, now=NOW, operation_id=operation_id)

                lifecycle = self.events.get_cleanup(RUN_ID, operation_id)
                terminal = FileTerminalAccounting(self.root).get_terminal(RUN_ID, operation_id)
                self.assertEqual(lifecycle.operation_id, terminal.operation_id)
                self.assertEqual(lifecycle.run_id, terminal.run_id)
                self.assertEqual(lifecycle.stage, terminal.stage)
                self.assertEqual(lifecycle.cleanup, terminal.cleanup)
                self.assertIs(terminal.target_status, target)


if __name__ == "__main__":
    unittest.main()
