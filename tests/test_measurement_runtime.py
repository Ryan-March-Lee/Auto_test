import unittest
from types import SimpleNamespace

from application.dto.measurement_events import MessageEvent
from application.dto.measurement_results import MeasurementStatus
from application.errors import PowerCommunicationError, ProtocolError
from application.lifecycle import MeasurementRuntimeCoordinator, StopIntent
from application.lifecycle.measurement_runtime import (
    InterruptionCause,
    MeasurementInterruptionCoordinator,
    MeasurementLaunchIdentity,
    MeasurementStopReport,
    MeasurementTerminalFact,
    MeasurementTerminalSettlement,
    build_measurement_terminal_fact,
    classify_interruption,
    is_communication_failure,
    is_storage_failure,
    is_storage_stop_token,
)
from application.measurements.amplifier_service import AmplifierProtectionError
from application.ports.cancellation import CancellationToken, MeasurementCancelled
from application.ports.resume_store import ResumeStoreError
from application.resume.management_service import ResumeOwnershipError
from domain.resume.models import (
    CompletionMarkers,
    InterruptionKind,
    ProgressSnapshot,
    RecoveryPosition,
    StageTaskIdentity,
    TaskDeliveryStatus,
)


RUN_ID = "20261226T010203Z_a31b2c3d"
SID = f"{RUN_ID}:cable_loss"
STAMP = "2026-12-26T01:02:03Z"


class MeasurementRuntimeCoordinatorTests(unittest.TestCase):
    def test_finished_without_result_is_failed(self):
        decision = MeasurementRuntimeCoordinator().finished(None)
        self.assertEqual(decision.status, MeasurementStatus.FAILED)
        self.assertEqual(decision.error, "worker 完成但未提供测量结果")

    def test_stop_reason_is_user_stop(self):
        runtime = MeasurementRuntimeCoordinator()
        runtime.request(StopIntent.STOP)
        decision = runtime.stopped()
        self.assertEqual(decision.status, MeasurementStatus.CANCELLED)
        self.assertEqual(decision.reason, "用户停止")


def _progress(count: int = 3) -> ProgressSnapshot:
    identity = StageTaskIdentity.create(RUN_ID, "cable_loss")
    return ProgressSnapshot(
        stage_task_id=identity.stage_task_id,
        scan_round=1,
        planned_points_total=12,
        committed_valid_points=count,
        markers=CompletionMarkers(stage_task_id=identity.stage_task_id, scan_round=1),
        last_committed=RecoveryPosition(
            stage_task_id=identity.stage_task_id,
            scan_round=1,
            point=None,
            valid_points=count,
        ),
    )


class _Sink:
    def __init__(self):
        self.events = []

    def publish(self, event):
        self.events.append(event)


class _FakeLease:
    """鸭子类型租约替身：模拟 ``ResumeSessionLease`` 的 ``_open_attempts`` 与 held 契约。"""

    def __init__(self):
        self.held = True
        self._open_attempts = {}
        self.started = []
        self.closed = []
        self.completed = []
        self.entered = 0
        self.exited = 0
        self.closed_failure = None
        self._next_attempt_id = 1
        self._closed_records = {}
        self._store = None
        self._sid = None

    def __enter__(self):
        raise AssertionError("协调器绝不能进入调用方持有的租约")

    def __exit__(self, *args):
        raise AssertionError("协调器绝不能退出或释放调用方持有的租约")

    def start_attempt(self, sid):
        if sid in self._open_attempts:
            raise ResumeStoreError("重复开启尝试", stage_task_id=sid, operation="start_attempt")
        attempt_id = self._next_attempt_id
        self._next_attempt_id += 1
        self.started.append((sid, attempt_id))
        self._open_attempts[sid] = (attempt_id, STAMP)
        self._sid = sid
        return SimpleNamespace(
            stage_task_id=sid,
            attempt_id=attempt_id,
            started_at=STAMP,
            ended_at=None,
            interruption=None,
            outcome="active",
        )

    def close_attempt(self, sid, *, kind):
        self.closed.append((sid, kind))
        if self.closed_failure is not None:
            error = self.closed_failure
            self.closed_failure = None
            raise error
        attempt_id, started = self._open_attempts.pop(sid)
        outcome = "stopped" if kind is InterruptionKind.MANUAL_STOP else "interrupted"
        progress = self._store.read_progress(sid) if self._store is not None else _progress()
        record = SimpleNamespace(
            stage_task_id=sid,
            attempt_id=attempt_id,
            started_at=started,
            ended_at=STAMP,
            outcome=SimpleNamespace(value=outcome),
            interruption=SimpleNamespace(
                kind=kind,
                reason_known=True,
                time_known=True,
                abnormal=kind is not InterruptionKind.MANUAL_STOP,
                recovery_position=progress.last_committed,
            ),
        )
        self._closed_records[attempt_id] = record
        return record

    def complete_attempt(self, sid):
        self.completed.append(sid)
        attempt_id, started = self._open_attempts.pop(sid)
        return SimpleNamespace(
            stage_task_id=sid,
            attempt_id=attempt_id,
            started_at=started,
            ended_at=STAMP,
            outcome=SimpleNamespace(value="completed"),
            interruption=None,
        )


class _FakeStore:
    def __init__(self, progress=None):
        self.progress = progress or _progress(3)
        self.read_calls = 0
        self.delivery_status = TaskDeliveryStatus.MEASURING

    def read_progress(self, sid):
        self.read_calls += 1
        return self.progress

    def read_summary(self, sid):
        return SimpleNamespace(
            delivery_status=self.delivery_status,
            progress=self.progress,
            protection=None,
        )

    def load_task(self, sid):
        return SimpleNamespace(attempts=())


class InterruptionClassificationTests(unittest.TestCase):
    def test_manual_stop_and_storage_stop_token_distinguished(self):
        token = CancellationToken()
        token.request_stop(reason="用户点击停止")
        cause = classify_interruption(MeasurementCancelled(token.mode, token.reason), token=token)
        self.assertIs(cause.kind, InterruptionKind.MANUAL_STOP)
        self.assertTrue(cause.reason_known)
        self.assertTrue(cause.time_known)
        self.assertFalse(cause.abnormal)

        token.request_stop(reason="checkpoint_storage_failure: ResumeStoreError")
        self.assertTrue(is_storage_stop_token(token))
        cause2 = classify_interruption(MeasurementCancelled(token.mode, token.reason), token=token)
        self.assertIs(cause2.kind, InterruptionKind.WRITE_FAILURE)

    def test_storage_failure_detection_covers_resume_store_and_native_sqlite(self):
        native = __import__("sqlite3").OperationalError("database is locked")
        wrapped = ResumeStoreError(
            "存档写入失败", stage_task_id=SID, operation="commit_point"
        )
        wrapped.__cause__ = native
        self.assertTrue(is_storage_failure(wrapped))
        self.assertTrue(is_storage_failure(native))
        self.assertFalse(is_storage_failure(RuntimeError("普通测量失败")))

        failure_error = RuntimeError("disk io")
        checkpoint = SimpleNamespace(last_storage_failure=SimpleNamespace(error=failure_error))
        wrapped_io = RuntimeError("上层包装失败")
        wrapped_io.__cause__ = failure_error
        self.assertTrue(is_storage_failure(wrapped_io, checkpoint=checkpoint))

    def test_communication_failure_is_locatable(self):
        comm = PowerCommunicationError("PS1/CH2", ProtocolError("SCPI 查询超时 SYST:ERR?"))
        self.assertTrue(is_communication_failure(comm))
        cause = classify_interruption(comm)
        self.assertIs(cause.kind, InterruptionKind.COMMUNICATION_ERROR)
        self.assertIn("PS1/CH2", cause.reason)
        self.assertIn("SYST:ERR?", cause.reason)
        self.assertTrue(cause.reason_known)

        plain_protocol = ProtocolError("频谱仪 VI_ERROR_TMO 读取超时")
        cause2 = classify_interruption(plain_protocol)
        self.assertIs(cause2.kind, InterruptionKind.COMMUNICATION_ERROR)
        self.assertIn("VI_ERROR_TMO", cause2.reason)

    def test_protection_abort_takes_priority_over_cancel_token(self):
        token = CancellationToken()
        token.request_stop(reason="checkpoint_storage_failure")
        protection = AmplifierProtectionError(
            "DUT 输入功率保护触发", reason_code="dut_input_power_protection"
        )
        cause = classify_interruption(protection, token=token)
        self.assertIs(cause.kind, InterruptionKind.PROTECTION_TRIGGERED)
        self.assertTrue(cause.abnormal)
        self.assertTrue(cause.reason_known)

    def test_unknown_exception_is_abnormal_exit_not_manual_stop(self):
        cause = classify_interruption(RuntimeError("未预期软件故障"))
        self.assertIs(cause.kind, InterruptionKind.ABNORMAL_EXIT)
        self.assertTrue(cause.abnormal)
        self.assertTrue(cause.reason_known)
        self.assertIn("RuntimeError", cause.reason)


class MeasurementStopReportAndCoordinatorTests(unittest.TestCase):
    def test_report_fields_match_progress_snapshot_and_never_imply_saved_confirmation(self):
        progress = _progress(4)
        report = MeasurementStopReport(
            run_id=RUN_ID,
            stage="cable_loss",
            stage_task_id=SID,
            interruption_kind=InterruptionKind.MANUAL_STOP,
            reason="用户停止",
            started_at=STAMP,
            ended_at=STAMP,
            time_known=True,
            reason_known=True,
            abnormal=False,
            attempt_id=1,
            last_saved_position=progress.last_committed,
            committed_progress=progress,
            can_resume=True,
            resume_block_reason=None,
            cleanup_record=None,
        )
        self.assertTrue(report.matches_progress_snapshot(progress))
        self.assertFalse(report.save_confirmation_requested)
        self.assertFalse(report.partial_result_saved)
        self.assertFalse(report.formal_result_saved)
        self.assertEqual(report.committed_valid_points, 4)
        self.assertIn("可以继续测量", report.user_message())
        self.assertNotIn("已保存", report.user_message())
        self.assertNotIn("保存成功", report.user_message())
        self.assertEqual(report.to_dict()["interruption_kind"], "manual_stop")

    def test_begin_close_complete_are_idempotent_and_never_enter_or_exit_lease(self):
        store = _FakeStore(_progress(2))
        lease = _FakeLease()
        lease._store = store
        token = CancellationToken()
        coordinator = MeasurementInterruptionCoordinator(
            run_id=RUN_ID,
            stage="cable_loss",
            stage_task_id=SID,
            store=store,
            lease=lease,
            token=token,
        )
        first = coordinator.begin_attempt()
        again = coordinator.begin_attempt()
        self.assertEqual(first, 1)
        self.assertEqual(again, 1)
        self.assertEqual(len(lease.started), 1)

        # 模拟 S3.2 已在同一租约开好尝试的情况：begin_attempt 直接复用而不重复 start。
        other_coord = MeasurementInterruptionCoordinator(
            run_id=RUN_ID, stage="cable_loss", stage_task_id=SID, store=store, lease=lease
        )
        self.assertEqual(other_coord.begin_attempt(), 1)
        self.assertEqual(len(lease.started), 1)

        cause = InterruptionCause(InterruptionKind.MANUAL_STOP, "用户停止", "manual_stop")
        closed1, notes1 = coordinator.close_attempt(InterruptionKind.MANUAL_STOP)
        closed2, notes2 = coordinator.close_attempt(InterruptionKind.MANUAL_STOP)
        self.assertEqual(notes1, ())
        self.assertEqual(notes2, ())
        self.assertEqual(closed1.attempt_id, closed2.attempt_id)
        self.assertEqual(len(lease.closed), 1)

        report = coordinator.build_report(cause, closed_attempt=closed1, store=store)
        self.assertTrue(report.matches_progress_snapshot(store.progress))
        self.assertEqual(report.attempt_id, 1)
        self.assertTrue(report.time_known)
        self.assertTrue(report.reason_known)
        self.assertTrue(lease.held)
        self.assertEqual(lease.exited, 0)

        second_attempt = other_coord.begin_attempt()
        self.assertEqual(second_attempt, 2)
        completed, complete_notes = other_coord.complete_attempt()
        self.assertEqual(complete_notes, ())
        self.assertEqual(completed.outcome.value, "completed")
        self.assertEqual(lease.completed, [SID])

    def test_slow_or_failing_close_attempt_does_not_raise_and_leaves_note(self):
        store = _FakeStore(_progress(2))
        lease = _FakeLease()
        lease._store = store
        lease.closed_failure = ResumeStoreError(
            "模拟 DB 关闭尝试失败", stage_task_id=SID, operation="save_attempt"
        )
        coordinator = MeasurementInterruptionCoordinator(
            run_id=RUN_ID, stage="cable_loss", stage_task_id=SID, store=store, lease=lease
        )
        coordinator.begin_attempt()
        closed, notes = coordinator.close_attempt(InterruptionKind.WRITE_FAILURE)
        self.assertIsNone(closed)
        self.assertTrue(notes)
        self.assertIn("不影响已完成的硬件安全清理", notes[0])

        cause = InterruptionCause(
            InterruptionKind.WRITE_FAILURE, "存档写入失败", "storage_write_failed", abnormal=True
        )
        report = coordinator.build_report(cause, store=store)
        self.assertEqual(report.close_notes, notes)
        self.assertFalse(report.save_confirmation_requested)
        self.assertFalse(report.formal_result_saved)

    def test_write_failure_alarm_deduplicated_and_contains_no_success_save_phrase(self):
        store = _FakeStore(_progress(3))
        sink = _Sink()
        coordinator = MeasurementInterruptionCoordinator(
            run_id=RUN_ID,
            stage="cable_loss",
            stage_task_id=SID,
            store=store,
            token=CancellationToken(),
            event_sink=sink,
        )
        cause = InterruptionCause(
            InterruptionKind.WRITE_FAILURE, "存档写入失败", "store_write_error", abnormal=True
        )
        base_report = coordinator.build_report(cause, store=store)
        error = ResumeStoreError("database is locked", stage_task_id=SID, operation="commit_point")
        enriched1 = coordinator.publish_write_failure_alarm(error, base_report)
        enriched2 = coordinator.publish_write_failure_alarm(error, enriched1)
        self.assertEqual(len(sink.events), 1)
        event = sink.events[0]
        self.assertIsInstance(event, MessageEvent)
        self.assertEqual(event.level, "error")
        self.assertIn("存档写入失败", event.message)
        self.assertNotIn("成功保存", event.message)
        self.assertNotIn("保存成功", event.message)
        self.assertNotIn("已保存", event.message)
        self.assertEqual(enriched1.error_type, "ResumeStoreError")
        self.assertEqual(enriched2.error_detail, "database is locked")
        self.assertIsNone(enriched1.attempt_id)

        coordinator.attach_report_to_error(error, enriched1)
        self.assertIs(error.stop_report, enriched1)
        self.assertTrue(any("停机报告" in note for note in error.__notes__))

    def test_unknown_exit_report_marks_time_and_reason_unknown(self):
        progress = _progress(5)
        store = _FakeStore(progress)
        coordinator = MeasurementInterruptionCoordinator(
            run_id=RUN_ID, stage="cable_loss", stage_task_id=SID, store=store
        )
        attempt = SimpleNamespace(
            stage_task_id=SID,
            attempt_id=7,
            started_at=STAMP,
            ended_at=None,
            interruption=None,
        )
        report = coordinator.build_unknown_exit_report(
            stage_task_id=SID, store=store, attempt=attempt
        )
        self.assertIsNone(report.interruption_kind)
        self.assertFalse(report.time_known)
        self.assertFalse(report.reason_known)
        self.assertIsNone(report.ended_at)
        self.assertEqual(report.started_at, STAMP)
        self.assertTrue(report.abnormal)
        self.assertTrue(report.matches_progress_snapshot(progress))

    def test_reconcile_unclosed_attempts_without_lease_is_rejected(self):
        coordinator = MeasurementInterruptionCoordinator(
            run_id=RUN_ID, stage="cable_loss", stage_task_id=SID, store=_FakeStore()
        )
        with self.assertRaises(ResumeOwnershipError):
            coordinator.reconcile_unclosed_attempts()

        invalid_lease = SimpleNamespace(held=False, _lease_token=None)
        with self.assertRaises(ResumeOwnershipError):
            coordinator.reconcile_unclosed_attempts(lease=invalid_lease)


class MeasurementTerminalFactTests(unittest.TestCase):
    def _report_and_cleanup(self):
        cleanup = SimpleNamespace(
            rf_output="performed",
            power_supplies="skipped",
            resources="performed",
            succeeded=True,
        )
        report = SimpleNamespace(
            run_id=RUN_ID,
            stage="cable_loss",
            stage_task_id=SID,
            attempt_id=3,
            time_known=True,
            ended_at=STAMP,
            interruption_kind=InterruptionKind.MANUAL_STOP,
            close_notes=(),
            cleanup_record=cleanup,
        )
        return report, cleanup

    def test_complete_fact_has_no_gaps_and_matches_identity(self):
        report, cleanup = self._report_and_cleanup()
        fact = build_measurement_terminal_fact(
            mode="mock",
            prepared_run=SimpleNamespace(run_id=RUN_ID),
            stage="cable_loss",
            service=SimpleNamespace(
                last_stop_report=report,
                last_cleanup_record=cleanup,
                stage_task_id=SID,
            ),
            outcome="stopped",
            reason="用户停止",
        )
        self.assertEqual(fact.gaps(), ())
        self.assertTrue(fact.identity_matches(mode="mock", run_id=RUN_ID, stage="cable_loss"))
        self.assertFalse(fact.identity_matches(mode="formal", run_id=RUN_ID, stage="cable_loss"))
        self.assertFalse(fact.identity_matches(mode="mock", run_id="other", stage="cable_loss"))
        self.assertFalse(
            fact.identity_matches(
                mode="mock", run_id=RUN_ID, stage="cable_loss",
                stage_task_id="other:cable_loss",
            )
        )
        self.assertFalse(
            fact.identity_matches(
                mode="mock", run_id=RUN_ID, stage="cable_loss",
                stage_task_id=SID, attempt_id=4,
            )
        )
        launch = MeasurementLaunchIdentity(
            mode="mock", run_id=RUN_ID, stage="cable_loss",
            stage_task_id=SID, attempt_id=3,
        )
        self.assertTrue(launch.identity_matches(fact))
        self.assertFalse(
            MeasurementLaunchIdentity(
                mode="mock", run_id=RUN_ID, stage="cable_loss",
                stage_task_id=SID, attempt_id=4,
            ).identity_matches(fact)
        )
        settlement = MeasurementTerminalSettlement(
            stage="cable_loss", fact=fact, thread_exited=True,
            port_released=True, launch=launch,
        )
        self.assertEqual(settlement.gaps(), ())

    def test_missing_or_failed_terminal_facts_are_reported_as_gaps(self):
        report, cleanup = self._report_and_cleanup()
        report.time_known = False
        report.ended_at = None
        cleanup.rf_output = "failed"
        cleanup.succeeded = False
        fact = build_measurement_terminal_fact(
            mode=None,
            prepared_run=SimpleNamespace(run_id=RUN_ID),
            stage="cable_loss",
            service=SimpleNamespace(
                last_stop_report=report,
                last_cleanup_record=cleanup,
                stage_task_id=SID,
            ),
            outcome="failed",
            reason="boom",
        )
        gaps = fact.gaps()
        self.assertIn("启动模式", gaps)
        self.assertIn("尝试结束未确认", gaps)
        self.assertIn("输出关闭未确认", gaps)
        self.assertIn("所需清理未确认成功", gaps)
        launch = MeasurementLaunchIdentity(mode="mock", run_id=RUN_ID, stage="cable_loss")
        settlement = MeasurementTerminalSettlement(
            stage="cable_loss", fact=fact, thread_exited=False,
            port_released=False, launch=launch,
        )
        self.assertIn("线程退出未确认", settlement.gaps())
        self.assertIn("端口释放未确认", settlement.gaps())
        no_fact = MeasurementTerminalSettlement(
            stage="cable_loss", fact=None, thread_exited=True,
            port_released=True, launch=launch,
        )
        self.assertIn("停止/报错报告与清理事实", no_fact.gaps())
        no_launch = MeasurementTerminalSettlement(
            stage="cable_loss", fact=None, thread_exited=True, port_released=True
        )
        self.assertIn("启动身份快照", no_launch.gaps())


if __name__ == "__main__":
    unittest.main()
