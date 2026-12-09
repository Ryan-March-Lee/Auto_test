"""失败/取消终态待记账与只重试记账回归。"""

from __future__ import annotations

import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

from application.ports.cancellation import CancellationToken, MeasurementCancelled
from application.dto import CableLossMeasurementRequest
from application.measurements.cable_loss import CableLossUseCase
from application.ports.terminal_accounting import (
    CleanupFacts,
    CleanupState,
    ManualTerminalAccountingRequired,
    PendingTerminalRecord,
    TerminalAccountingError,
    TerminalAccountingPort,
    TerminalRecoveryConflict,
    TerminalTarget,
    as_terminal_accounting_error,
    attach_terminal_accounting_error,
)
from application.run_stages import RunStageRecorder
from domain.run.models import RunStatus, StageStatus
from infrastructure.persistence.run_repository import RunRepository
from infrastructure.persistence.operation_log import iter_operations
from infrastructure.persistence.run_coordinator import run_lock_identity
from infrastructure.persistence.terminal_accounting import FileTerminalAccounting
from tests.fakes import safety_cleanup_for


RUN_ID = "20261206T010203Z_abcdef12"
CREATED_AT = datetime(2026, 12, 6, 1, 2, 3, tzinfo=timezone.utc)
NOW = datetime(2026, 12, 6, 2, 3, 4, tzinfo=timezone.utc)


class _FakeAccounting:
    """离线终态记账端口；可固定注入意图发布/结果事件失败。"""

    def __init__(self, *, fail_intent_call: int | None = None) -> None:
        self.fail_intent_call = fail_intent_call
        self.intent_calls = 0
        self.records: dict[str, PendingTerminalRecord] = {}
        self.pending: dict[str, PendingTerminalRecord] = {}
        self.resolved: list[str] = []
        self.retry_calls = 0
        self._lock = threading.RLock()

    def record_terminal_intent(self, record: PendingTerminalRecord) -> PendingTerminalRecord:
        with self._lock:
            self.intent_calls += 1
            if self.intent_calls == self.fail_intent_call:
                raise OSError("accounting intent unavailable")
            existing = self.records.get(record.operation_id)
            if existing is not None:
                if existing.to_dict() | {"registration_error": None} != record.to_dict() | {
                    "registration_error": None
                }:
                    raise ValueError("operation identity conflict")
                if existing.registration_error is None and record.registration_error is not None:
                    record = replace(existing, registration_error=record.registration_error)
                else:
                    record = existing
            self.records[record.operation_id] = record
            self.pending[record.operation_id] = record
            return record

    def get_terminal(self, run_id, operation_id):
        with self._lock:
            record = self.records.get(operation_id)
            if record is None or record.run_id != run_id:
                raise FileNotFoundError(f"未找到终态操作: {operation_id}")
            return record

    def list_pending(self, *, run_id=None, stage=None):
        with self._lock:
            return tuple(
                record
                for record in self.pending.values()
                if (run_id is None or record.run_id == run_id)
                and (stage is None or record.stage == stage)
            )

    def retry_terminal(self, record: PendingTerminalRecord) -> PendingTerminalRecord:
        with self._lock:
            self.retry_calls += 1
            stored = self.get_terminal(record.run_id, record.operation_id)
            if stored.to_dict() | {"registration_error": None} != record.to_dict() | {
                "registration_error": None
            }:
                raise TerminalRecoveryConflict(
                    "待记账记录与持久化操作身份不一致，拒绝收敛",
                    pending_recovery=record,
                )
            self.pending.pop(record.operation_id, None)
            if record.operation_id not in self.resolved:
                self.resolved.append(record.operation_id)
            return stored


class _FailingTerminalRepository:
    """只让失败/取消终态提交失败；启动与恢复仍使用真实仓储。"""

    def __init__(self, repository: RunRepository, operation: str) -> None:
        self.repository = repository
        self.operation = operation

    def __getattr__(self, name):
        return getattr(self.repository, name)

    def mutate_manifest(self, run_id, mutation, *, operation, now=None, **kwargs):
        if operation == self.operation:
            raise OSError("manifest terminal commit failed")
        return self.repository.mutate_manifest(
            run_id, mutation, operation=operation, now=now, **kwargs
        )


class _SynchronizedTerminalRepository:
    """让两个对立终态同时进入真实仓储的锁内重试提交区。"""

    def __init__(self, repository, barrier, operations):
        self.repository = repository
        self.barrier = barrier
        self.operations = frozenset(operations)

    def __getattr__(self, name):
        return getattr(self.repository, name)

    def mutate_manifest(self, run_id, mutation, *, operation, now=None, **kwargs):
        if operation in self.operations:
            self.barrier.wait(timeout=5)
        return self.repository.mutate_manifest(
            run_id, mutation, operation=operation, now=now, **kwargs
        )


class _MisreportingTerminalRepository:
    """真实提交后返回运行状态尚未收敛的视图，验证调用方不盲目记账。"""

    def __init__(self, repository, operation):
        self.repository = repository
        self.operation = operation
        self.misreport = False

    def __getattr__(self, name):
        return getattr(self.repository, name)

    def load_manifest(self, run_id):
        manifest = self.repository.load_manifest(run_id)
        if self.misreport:
            return replace(manifest, status=RunStatus.RUNNING)
        return manifest

    def mutate_manifest(self, run_id, mutation, *, operation, now=None, **kwargs):
        committed = self.repository.mutate_manifest(
            run_id, mutation, operation=operation, now=now, **kwargs
        )
        if operation == self.operation:
            self.misreport = True
        return committed


class _AccountingWithoutRead:
    """旧式三方法适配器，不再满足强制读取契约。"""

    def __init__(self, delegate):
        self.delegate = delegate

    def record_terminal_intent(self, record):
        return self.delegate.record_terminal_intent(record)

    def list_pending(self, *, run_id=None, stage=None):
        return self.delegate.list_pending(run_id=run_id, stage=stage)

    def retry_terminal(self, record):
        return self.delegate.retry_terminal(record)


class _Instrument:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.measured = 0
        self.rf_on_calls = 0
        self.close_calls = 0

    def set_frequency(self, _frequency):
        pass

    def set_power(self, _power):
        pass

    def rf_output_on(self):
        self.rf_on_calls += 1

    def set_center_frequency(self, _frequency):
        pass

    def set_span(self, _span):
        pass

    def rf_output_off(self):
        pass

    def measure_power_with_average(self):
        self.measured += 1
        if self.fail:
            raise RuntimeError("measurement failed")
        return -10.0

    def close_all(self, close_rf=False):
        self.close_calls += 1
        return []


class _ResultRepository:
    def save(self, _result, **_kwargs):
        return SimpleNamespace(run_directory=Path("saved-run"))


class TerminalAccountingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "runs"
        self.runs = RunRepository(self.root)
        self.layout, _ = self.runs.create_run({}, run_id=RUN_ID, now=CREATED_AT)

    def _recorder(self, accounting=None, *, repository=None):
        return RunStageRecorder(
            repository or self.runs,
            RUN_ID,
            accounting=accounting,
        )

    def test_missing_accounting_keeps_legacy_commit_and_marks_manual_review(self):
        recorder = self._recorder()
        recorder.start("cable_loss", now=CREATED_AT)

        manifest = recorder.fail("cable_loss", "measurement failed", now=NOW)

        self.assertIs(manifest.stage("cable_loss").status, StageStatus.FAILED)
        self.assertIs(manifest.status, RunStatus.FAILED)
        outcome = recorder.last_accounting_outcome
        self.assertIsNotNone(outcome)
        self.assertTrue(outcome.manual_review)
        self.assertTrue(outcome.compatibility)
        self.assertEqual(outcome.commit_state, "committed")
        self.assertIsNone(outcome.pending_recovery)

    def test_injected_accounting_persists_pending_before_terminal_commit(self):
        accounting = _FakeAccounting()
        recorder = self._recorder(accounting)
        recorder.start("cable_loss", now=CREATED_AT)

        manifest = recorder.cancel(
            "cable_loss",
            "operator stop",
            cleanup=CleanupFacts(CleanupState.FAILED, {"rf_output": "failed"}, ("close",)),
            now=NOW,
        )

        self.assertIs(manifest.stage("cable_loss").status, StageStatus.CANCELLED)
        self.assertIs(manifest.status, RunStatus.CANCELLED)
        [record] = accounting.records.values()
        self.assertEqual(record.run_id, RUN_ID)
        self.assertEqual(record.stage, "cable_loss")
        self.assertIs(record.target_status, TerminalTarget.CANCELLED)
        self.assertEqual(record.reason, "operator stop")
        self.assertIs(record.cleanup.state, CleanupState.FAILED)
        self.assertEqual(record.cleanup.errors, ("close",))
        self.assertEqual(accounting.pending, {})
        self.assertEqual(accounting.resolved, [record.operation_id])
        self.assertFalse(recorder.last_accounting_outcome.manual_review)

    def test_terminal_commit_failure_returns_original_error_and_pending_record(self):
        accounting = _FakeAccounting()
        recorder = self._recorder(
            accounting,
            repository=_FailingTerminalRepository(self.runs, "fail:cable_loss"),
        )
        recorder.start("cable_loss", now=CREATED_AT)

        with self.assertRaises(TerminalAccountingError) as caught:
            recorder.fail("cable_loss", "measurement failed", now=NOW)

        error = caught.exception
        self.assertIsInstance(error.registration_error, OSError)
        self.assertIn("manifest terminal commit failed", str(error.registration_error))
        self.assertIs(error.pending_recovery, accounting.pending[error.operation_id])
        self.assertEqual(error.pending_recovery.reason, "measurement failed")
        self.assertEqual(
            error.pending_recovery.registration_error.error_type, "OSError"
        )
        self.assertFalse(error.manual_review)
        self.assertIs(self.runs.load_manifest(RUN_ID).stage("cable_loss").status, StageStatus.RUNNING)

    def test_double_failure_requires_manual_review_and_keeps_original_error(self):
        accounting = _FakeAccounting(fail_intent_call=2)
        recorder = self._recorder(
            accounting,
            repository=_FailingTerminalRepository(self.runs, "fail:cable_loss"),
        )
        recorder.start("cable_loss", now=CREATED_AT)

        with self.assertRaises(ManualTerminalAccountingRequired) as caught:
            recorder.fail("cable_loss", "measurement failed", now=NOW)

        error = caught.exception
        self.assertTrue(error.manual_review)
        self.assertIsInstance(error.registration_error, OSError)
        self.assertIn("manifest terminal commit failed", str(error.registration_error))
        self.assertIsNotNone(error.pending_recovery)
        self.assertIsNone(error.pending_recovery.registration_error)
        self.assertEqual(error.pending_recovery.operation_id, error.operation_id)

    def test_retry_twice_commits_one_terminal_and_rejects_opposite(self):
        accounting = _FakeAccounting()
        failing = self._recorder(
            accounting,
            repository=_FailingTerminalRepository(self.runs, "fail:cable_loss"),
        )
        failing.start("cable_loss", now=CREATED_AT)
        with self.assertRaises(TerminalAccountingError) as caught:
            failing.fail("cable_loss", "measurement failed", now=NOW)
        pending = caught.exception.pending_recovery

        recovery = self._recorder(accounting)
        first = recovery.retry_terminal(pending, now=NOW)
        second = recovery.retry_terminal(pending, now=NOW)

        self.assertIs(first.stage("cable_loss").status, StageStatus.FAILED)
        self.assertIs(second.stage("cable_loss").status, StageStatus.FAILED)
        self.assertIs(second.status, RunStatus.FAILED)
        self.assertEqual(first.updated_at, second.updated_at)
        self.assertEqual(accounting.pending, {})
        self.assertEqual(accounting.resolved, [pending.operation_id])

        other_pending = replace(
            pending,
            operation_id="opposite-operation",
            target_status=TerminalTarget.CANCELLED,
            reason="late cancel",
        )
        accounting.record_terminal_intent(other_pending)
        with self.assertRaises(TerminalRecoveryConflict):
            recovery.retry_terminal(other_pending, now=NOW)
        self.assertIs(self.runs.load_manifest(RUN_ID).stage("cable_loss").status, StageStatus.FAILED)

    def test_port_requires_persisted_intent_read(self):
        self.assertIsInstance(_FakeAccounting(), TerminalAccountingPort)
        legacy = _AccountingWithoutRead(_FakeAccounting())
        self.assertNotIsInstance(legacy, TerminalAccountingPort)
        with self.assertRaisesRegex(TypeError, "get_terminal"):
            self._recorder(legacy)

    def test_conflict_accounting_note_preserves_primary_and_pending(self):
        pending = PendingTerminalRecord(
            operation_id=str(uuid4()),
            run_id=RUN_ID,
            stage="cable_loss",
            target_status=TerminalTarget.CANCELLED,
            reason="stop",
            registration_error=None,
            cleanup=CleanupFacts.unknown(),
            created_at=NOW.isoformat(),
        )
        primary = RuntimeError("primary measurement error")
        conflict = TerminalRecoveryConflict("opposite terminal", pending_recovery=pending)
        accounting_error = as_terminal_accounting_error(
            conflict,
            run_id=RUN_ID,
            stage=pending.stage,
            target_status=pending.target_status,
            reason=pending.reason,
        )

        attached = attach_terminal_accounting_error(primary, accounting_error)

        self.assertIs(attached, primary)
        self.assertIs(attached.pending_recovery, pending)
        self.assertTrue(attached.manual_review)
        self.assertIn("终态记账失败", attached.__notes__[0])

    def test_forged_intent_response_is_rejected_before_manifest_commit(self):
        accounting = _FakeAccounting()
        recorder = self._recorder(accounting)
        recorder.start("cable_loss", now=CREATED_AT)
        with patch.object(
            accounting,
            "record_terminal_intent",
            side_effect=lambda record: replace(record, created_at="forged"),
        ):
            with self.assertRaises(ManualTerminalAccountingRequired):
                recorder.cancel("cable_loss", "stop", now=NOW)
        self.assertIs(self.runs.load_manifest(RUN_ID).stage("cable_loss").status, StageStatus.RUNNING)
        self.assertEqual(accounting.pending, {})

    def test_file_events_keep_fact_and_result_inside_details(self):
        accounting = FileTerminalAccounting(self.root)
        recorder = self._recorder(accounting)
        recorder.start("cable_loss", now=CREATED_AT)
        recorder.cancel("cable_loss", "operator stop", now=NOW)

        events = [
            event
            for _path, event in iter_operations(run_lock_identity(self.root, RUN_ID))
        ]
        [intent] = [event for event in events if event["event"] == "terminal_accounting_intent"]
        [result] = [event for event in events if event["event"] == "terminal_accounting_result"]
        self.assertEqual(set(intent["details"]), {"fact"})
        self.assertEqual(
            UUID(intent["details"]["fact"]["operation_id"]).hex,
            intent["operation_id"],
        )
        self.assertEqual(intent["details"]["fact"]["run_id"], intent["run_id"])
        self.assertNotIn("stage", intent)
        self.assertEqual(result["details"], {"state": "committed"})
        self.assertNotIn("stage", result)
        self.assertNotIn("run_id", result["details"])

    def test_file_retry_rejects_forged_dto_and_keeps_pending(self):
        accounting = FileTerminalAccounting(self.root)
        recorder = self._recorder(accounting)
        recorder.start("cable_loss", now=CREATED_AT)
        with patch.object(self.runs, "mutate_manifest", side_effect=OSError("manifest busy")):
            with self.assertRaises(TerminalAccountingError) as caught:
                recorder.fail("cable_loss", "measurement failed", now=NOW)
        pending = accounting.get_terminal(RUN_ID, caught.exception.operation_id)
        wrong_version = replace(pending)
        object.__setattr__(wrong_version, "record_version", pending.record_version + 1)
        forgeries = (
            replace(pending, operation_id=str(uuid4())),
            replace(pending, run_id="20261206T010203Z_ffffffff"),
            replace(pending, stage="driver_mapping"),
            replace(pending, target_status=TerminalTarget.CANCELLED),
            replace(pending, reason="forged"),
            replace(pending, cleanup=CleanupFacts(CleanupState.SUCCEEDED)),
            replace(pending, created_at="forged"),
            wrong_version,
        )
        for forged in forgeries:
            with self.subTest(field=forged.to_dict()):
                expected = FileNotFoundError if (
                    forged.operation_id != pending.operation_id
                    or forged.run_id != pending.run_id
                ) else TerminalRecoveryConflict
                with self.assertRaises(expected):
                    accounting.retry_terminal(forged)
                self.assertEqual(accounting.list_pending(run_id=RUN_ID), (pending,))
        self.assertIs(self.runs.load_manifest(RUN_ID).stage("cable_loss").status, StageStatus.RUNNING)

    def test_file_retry_without_intent_fails_closed(self):
        accounting = FileTerminalAccounting(self.root)
        pending = PendingTerminalRecord(
            operation_id=str(uuid4()),
            run_id=RUN_ID,
            stage="cable_loss",
            target_status=TerminalTarget.FAILED,
            reason="not persisted",
            registration_error=None,
            cleanup=CleanupFacts.unknown(),
            created_at=NOW.isoformat(),
        )
        with self.assertRaises(FileNotFoundError):
            accounting.retry_terminal(pending)
        self.assertEqual(accounting.list_pending(run_id=RUN_ID), ())
        self.assertIs(self.runs.load_manifest(RUN_ID).stage("cable_loss").status, StageStatus.PENDING)

    def test_concurrent_failed_and_cancelled_only_winner_converges(self):
        barrier = threading.Barrier(2)
        failed_accounting = FileTerminalAccounting(self.root)
        cancelled_accounting = FileTerminalAccounting(self.root)
        failed = self._recorder(
            failed_accounting,
            repository=_SynchronizedTerminalRepository(
                self.runs, barrier, ("fail:cable_loss",)
            ),
        )
        cancelled = self._recorder(
            cancelled_accounting,
            repository=_SynchronizedTerminalRepository(
                self.runs, barrier, ("cancel:cable_loss",)
            ),
        )
        failed.start("cable_loss", now=CREATED_AT)

        def run(recorder, action):
            try:
                action()
            except Exception as error:
                return error
            return None

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [
                executor.submit(run, failed, lambda: failed.fail("cable_loss", "failure", now=NOW)),
                executor.submit(run, cancelled, lambda: cancelled.cancel("cable_loss", "stop", now=NOW)),
            ]
            outcomes = [future.result(timeout=10) for future in futures]

        conflicts = [item for item in outcomes if isinstance(item, TerminalRecoveryConflict)]
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(sum(item is None for item in outcomes), 1)
        loser = conflicts[0]
        winner_target = (
            TerminalTarget.CANCELLED
            if loser.target_status is TerminalTarget.FAILED
            else TerminalTarget.FAILED
        )
        manifest = self.runs.load_manifest(RUN_ID)
        self.assertIs(manifest.stage("cable_loss").status, StageStatus(winner_target.value))
        self.assertIs(manifest.status, RunStatus(winner_target.value))
        self.assertEqual(
            [item.to_dict() for item in failed_accounting.list_pending(run_id=RUN_ID)],
            [loser.pending_recovery.to_dict()],
        )
        result_operations = {
            event["operation_id"]
            for _path, event in iter_operations(run_lock_identity(self.root, RUN_ID))
            if event["event"] == "terminal_accounting_result"
        }
        self.assertEqual(len(result_operations), 1)
        self.assertNotIn(loser.operation_id, result_operations)
        self.assertTrue(loser.manual_review)

    def test_same_target_is_idempotent_and_keeps_original_reason(self):
        accounting = FileTerminalAccounting(self.root)
        recorder = self._recorder(accounting)
        recorder.start("cable_loss", now=CREATED_AT)
        first = recorder.fail("cable_loss", "first failure", now=NOW)
        second = recorder.fail("cable_loss", "later failure", now=NOW)

        self.assertEqual(first.stage("cable_loss"), second.stage("cable_loss"))
        self.assertEqual(second.stage("cable_loss").error, "first failure")
        self.assertIs(second.status, RunStatus.FAILED)
        self.assertEqual(accounting.list_pending(run_id=RUN_ID), ())
        self.assertFalse(recorder.last_accounting_outcome.manual_review)

    def test_opposite_terminal_after_commit_keeps_new_intent_pending(self):
        accounting = FileTerminalAccounting(self.root)
        recorder = self._recorder(accounting)
        recorder.start("cable_loss", now=CREATED_AT)
        recorder.fail("cable_loss", "failure", now=NOW)

        with self.assertRaises(TerminalRecoveryConflict) as caught:
            recorder.cancel("cable_loss", "late stop", now=NOW)

        [pending] = accounting.list_pending(run_id=RUN_ID)
        self.assertEqual(
            caught.exception.pending_recovery.to_dict(), pending.to_dict()
        )
        self.assertIs(pending.target_status, TerminalTarget.CANCELLED)
        self.assertTrue(caught.exception.manual_review)
        self.assertTrue(recorder.last_accounting_outcome.manual_review)
        self.assertIs(self.runs.load_manifest(RUN_ID).status, RunStatus.FAILED)

    def test_post_commit_state_mismatch_never_marks_accounting_success(self):
        accounting = _FakeAccounting()
        recorder = self._recorder(
            accounting,
            repository=_MisreportingTerminalRepository(self.runs, "cancel:cable_loss"),
        )
        recorder.start("cable_loss", now=CREATED_AT)

        with self.assertRaises(TerminalRecoveryConflict) as caught:
            recorder.cancel("cable_loss", "stop", now=NOW)

        self.assertEqual(accounting.retry_calls, 0)
        self.assertEqual(accounting.resolved, [])
        [pending] = accounting.list_pending(run_id=RUN_ID)
        self.assertIs(caught.exception.pending_recovery, pending)
        self.assertTrue(recorder.last_accounting_outcome.manual_review)
        self.assertIs(self.runs.load_manifest(RUN_ID).status, RunStatus.CANCELLED)

    def test_use_case_keeps_primary_error_and_recovery_has_zero_hardware_calls(self):
        accounting = _FakeAccounting()
        instrument = _Instrument(fail=True)
        recorder = self._recorder(
            accounting,
            repository=_FailingTerminalRepository(self.runs, "fail:cable_loss"),
        )
        request = CableLossMeasurementRequest(
            configuration={
                "test_frequencies": [1.0],
                "attenuator": {"type": "10dB"},
                "driver_enabled": False,
            },
            context=SimpleNamespace(run_id=RUN_ID),
            run_directory=self.layout.run_directory,
            measurement_port=instrument,
            safety_cleanup=safety_cleanup_for(instrument),
            result_repository=_ResultRepository(),
            stage_result_repository=object(),
            stage_recorder=recorder,
            safety_options={"owns_measurement_port": True},
        )
        use_case = CableLossUseCase(request, sleep_fn=lambda _: None)

        with self.assertRaisesRegex(RuntimeError, "measurement failed") as caught:
            use_case.measure_all_frequencies()

        primary = caught.exception
        accounting_error = primary.terminal_accounting_error
        pending = primary.pending_recovery
        self.assertIs(accounting_error.pending_recovery, pending)
        self.assertIs(pending.cleanup.state, CleanupState.SUCCEEDED)
        before = (instrument.measured, instrument.rf_on_calls, instrument.close_calls)

        recovery = self._recorder(accounting)
        recovery.retry_terminal(pending, now=NOW)
        recovery.retry_terminal(pending, now=NOW)

        self.assertEqual(
            (instrument.measured, instrument.rf_on_calls, instrument.close_calls), before
        )
        self.assertIs(self.runs.load_manifest(RUN_ID).status, RunStatus.FAILED)

    def test_cancel_keeps_cancellation_reason_and_pending_facts(self):
        accounting = _FakeAccounting()
        token = CancellationToken()
        token.request_stop(reason="operator stop")
        instrument = _Instrument()
        recorder = self._recorder(
            accounting,
            repository=_FailingTerminalRepository(self.runs, "cancel:cable_loss"),
        )
        request = CableLossMeasurementRequest(
            configuration={
                "test_frequencies": [1.0],
                "attenuator": {"type": "10dB"},
                "driver_enabled": False,
            },
            context=SimpleNamespace(run_id=RUN_ID),
            run_directory=self.layout.run_directory,
            measurement_port=instrument,
            safety_cleanup=safety_cleanup_for(instrument),
            result_repository=_ResultRepository(),
            stage_result_repository=object(),
            stage_recorder=recorder,
            cancellation_token=token,
            safety_options={"owns_measurement_port": True},
        )

        with self.assertRaises(MeasurementCancelled) as caught:
            CableLossUseCase(request, sleep_fn=lambda _: None).measure_all_frequencies()

        primary = caught.exception
        self.assertEqual(primary.reason, "operator stop")
        self.assertEqual(primary.pending_recovery.reason, "operator stop")
        self.assertIs(
            primary.pending_recovery.target_status, TerminalTarget.CANCELLED
        )
        self.assertFalse(primary.manual_review)


if __name__ == "__main__":
    unittest.main()
