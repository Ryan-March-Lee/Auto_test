"""S3.1 停止/取消/通信失败/写入失败/异常退出统一生命周期对照测试。

覆盖计划 S3.1 审查判据与台账 S2.2-N1（UseCase 层）：
- 停止不弹保存确认框、不写新部分结果 JSON，安全清理按 RF→电源→连接顺序先完成；
- 慢/失败数据库不延误安全清理、不掩盖主异常；
- 写失败（真实 SQLite 写锁、非 ``ResumeStoreError``、交付态迁移失败）原子回滚、置停机信号、
  明确报警无成功保存提示、无正式结果，原异常类型/对象与异常链可诊断；
- 停机报告的最后提交位置、已提交进度、能否续测与 ``store.read_progress`` 逐字段一致；
- 通信失败原因可定位并记 ``COMMUNICATION_ERROR`` 与起止时间；
- 进程 ``os._exit`` 终止后只读浏览仍看到未关闭 ACTIVE 且不改写，新所有者取得 S1.4b
  测量租约后才重整为时间/原因未知的异常中断。
"""

from __future__ import annotations

import hashlib
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from application.dto import CableLossMeasurementRequest
from application.dto.measurement_events import (
    CheckpointEvent,
    CompletedEvent,
    MessageEvent,
    ProgressEvent,
    RealtimeDataEvent,
)
from application.dto.resume import (
    CreateResumeTaskRequest,
    FrozenDocument,
    FrozenDocumentKind,
)
from application.errors import PowerCommunicationError, ProtocolError
from application.measurements.cable_loss import CableLossUseCase
from application.measurements.cable_loss_service import CableLossService
from application.lifecycle.measurement_runtime import (
    MeasurementInterruptionCoordinator,
    is_storage_stop_token,
)
from application.ports.cancellation import CancellationToken, MeasurementCancelled
from application.ports.measurement_session import CleanupRecord, CleanupStepStatus
from tests.fakes import MainAmplifierPowerTestDouble
from application.ports.resume_store import ResumeStoreError
from application.ports.stage_result_repository import StageResultReference
from application.resume.checkpoint import PointCommitAdapter
from application.resume.management_service import (
    ResumeDiscoveryService,
    ResumeOwnershipError,
)
from domain.resume.models import (
    AttemptOutcome,
    InterruptionKind,
    PlannedMeasurementGrid,
    ResumeLifecycleState,
    StageTaskIdentity,
)
from infrastructure.persistence.resume_session_lock import (
    ResumeSessionLease,
    ResumeSessionOwnership,
)
from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore
from tests.contract_doubles import RecordingStageRecorder


RUN_ID = "20261226T130000Z_a31b2c3d"
CREATED_AT = "2026-12-26T13:00:00Z"
FREQS_6 = (1.0, 1.5, 2.0, 2.5, 3.0, 3.5)
FREQS_4 = (1.0, 2.0, 3.0, 4.0)


class _EventSink:
    def __init__(self, on_event=None):
        self.events: list = []
        self.on_event = on_event

    def publish(self, event):
        self.events.append(event)
        if self.on_event is not None:
            self.on_event(event, self)

    def of_type(self, event_type):
        return [item for item in self.events if isinstance(item, event_type)]

    def error_messages(self):
        return [
            item
            for item in self.events
            if isinstance(item, MessageEvent) and item.level == "error"
        ]


class _StageResultSpy:
    def __init__(self):
        self.calls: list[tuple] = []

    def save(self, stage, result):
        self.calls.append((stage, result))
        return StageResultReference(
            stage=stage,
            measurement_id=result.measurement_id,
            path=Path("test_results") / "cable_loss" / f"{result.measurement_id}.json",
            sha256="0" * 64,
            size_bytes=100,
        )


class _Instrument(MainAmplifierPowerTestDouble):
    """记录带时间戳动作的线损仪器替身；``cleanup`` 严格按 RF→电源→连接执行。"""

    signal_gen = object()

    def __init__(
        self,
        *,
        reading: float = -5.0,
        gain: float | None = None,
        fail_at_read: int | None = None,
        fail_error: BaseException | None = None,
        on_measure=None,
    ):
        self.reading = reading
        self.gain = gain
        self._power = 0.0
        self.fail_at_read = fail_at_read
        self.fail_error = fail_error
        self.on_measure = on_measure
        self.operations: list[tuple] = []
        self.timeline: list[tuple[str, float]] = []
        self.measured_frequencies: list[float] = []
        self.read_count = 0
        self._freq = 1.0
        self.cleanup_calls = 0

    def _log(self, name: str, *args) -> None:
        self.operations.append((name, *args))
        self.timeline.append((name, time.monotonic()))

    def set_power(self, power):
        self._power = float(power)
        self._log("set_power", power)

    def set_frequency(self, frequency):
        self._freq = float(frequency)
        self._log("set_frequency", frequency)

    def set_center_frequency(self, frequency):
        self._log("set_center_frequency", frequency)

    def set_span(self, span):
        self._log("set_span", span)

    def rf_output_on(self):
        self._log("rf_output_on")

    def rf_output_off(self):
        self._log("rf_output_off")

    def power_off(self):
        self._log("power_off")

    def measure_power_with_average(self):
        self.read_count += 1
        self.measured_frequencies.append(self._freq)
        self._log("read", self._freq)
        if self.on_measure is not None:
            self.on_measure(self, self.read_count)
        if self.fail_at_read is not None and self.read_count == self.fail_at_read:
            raise self.fail_error
        if self.gain is not None:
            return self._power + self.gain
        return self.reading

    def close_all(self, close_rf=False):
        self._log("close_all", close_rf)
        return []

    def setup_dut_power(self):
        self._log("setup_dut_power")

    def power_on_sequence(self):
        self._log("power_on_sequence")

    def power_off_sequence(self):
        self._log("power_off_sequence")

    def read_voltage(self, _supply_id, _channel):
        return 28.0

    def read_current(self, _supply_id, _channel):
        return 1.0

    def cleanup(self, *, power_cleanup=None, release_resources=True):
        self.cleanup_calls += 1
        self._log("cleanup_begin")
        self.rf_output_off()
        if power_cleanup is not None:
            power_cleanup()
        else:
            self.power_off()
        if release_resources:
            self.close_all(close_rf=False)
        self._log("cleanup_end")
        done = CleanupStepStatus.PERFORMED
        return CleanupRecord(
            rf_output=done,
            power_supplies=done,
            resources=done if release_resources else CleanupStepStatus.SKIPPED,
        )
    def assert_last_cleanup_order(self, test: unittest.TestCase) -> None:
        names = [row[0] for row in self.timeline]
        close_idx = max(i for i, name in enumerate(names) if name == "close_all")
        power_idx = max(
            i for i, name in enumerate(names[:close_idx]) if name == "power_off"
        )
        rf_idx = max(
            i for i, name in enumerate(names[:power_idx]) if name == "rf_output_off"
        )
        begin_idx = max(
            i for i, name in enumerate(names[:rf_idx]) if name == "cleanup_begin"
        )
        test.assertLess(begin_idx, rf_idx)
        test.assertLess(rf_idx, power_idx)
        test.assertLess(power_idx, close_idx)
        # 清理段内不得再发生开 RF 或继续采样动作。
        segment = names[begin_idx : close_idx + 1]
        test.assertNotIn("rf_output_on", segment)
        test.assertNotIn("read", segment)
        test.assertNotIn("set_power", segment)
        # cleanup_end 紧跟在 close_all 之后。
        test.assertEqual(names[close_idx + 1], "cleanup_end")


class _TempStoreMixin:
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.db_path = self.base / "resume.sqlite3"

    def _open_store(self, *, read_only: bool = False) -> SqliteResumeStore:
        return SqliteResumeStore.for_production(
            self.db_path, read_only=read_only, create_schema=not read_only
        )


def _make_task(
    store: SqliteResumeStore,
    *,
    run_id: str = RUN_ID,
    stage: str = "cable_loss",
    frequencies=FREQS_6,
    paths=("path1", "path2"),
):
    identity = StageTaskIdentity.create(run_id, stage)
    grid = PlannedMeasurementGrid(
        stage_task_id=identity.stage_task_id,
        stage=stage,
        frequencies=tuple(float(f) for f in frequencies),
        paths=tuple(paths) if stage == "cable_loss" else (),
        target_inputs_dbm=(
            (-20.0, -19.0) if stage == "driver_mapping" else ()
        ),
    )
    store.create_task(
        CreateResumeTaskRequest(
            identity=identity,
            grid=grid,
            created_at=CREATED_AT,
            frozen_documents=(
                FrozenDocument(
                    stage_task_id=identity.stage_task_id,
                    kind=FrozenDocumentKind.CONFIG,
                    schema_version="1.0",
                    body=b'{"stage": "' + stage.encode("ascii") + b'"}',
                ),
            ),
        )
    )
    return identity.stage_task_id, grid


def _seed_cable_path1(store, sid, grid, count: int) -> None:
    service = CableLossService(
        {"test_frequencies": list(grid.frequencies), "driver_enabled": False},
        _Instrument(),
        run_id=RUN_ID,
        safety_cleanup=_Instrument(),
        sleep_fn=lambda _: None,
        settle_delay_s=0.0,
        resume_store=store,
        stage_task_id=sid,
        grid=grid,
    )
    for f in tuple(grid.frequencies)[:count]:
        service.commit_path_point("path1", f, 4.0, path2_confirmed=False)


def _build_cable_use_case(
    store,
    sid,
    grid,
    instrument,
    *,
    run_id: str = RUN_ID,
    token: CancellationToken | None = None,
    sink: _EventSink | None = None,
    recorder=None,
    stage_repo=None,
    checkpoint="internal",
    lease=None,
    safety_cleanup=None,
):
    token = token or CancellationToken()
    recorder = recorder or RecordingStageRecorder(run_id)
    stage_repo = stage_repo or _StageResultSpy()
    if checkpoint == "internal":
        adapter = None
    elif checkpoint is None:
        adapter = None
    else:
        adapter = checkpoint
    request = CableLossMeasurementRequest(
        configuration={"test_frequencies": list(grid.frequencies), "driver_enabled": False},
        context=SimpleNamespace(run_id=run_id),
        run_directory=Path(run_id) if not isinstance(run_id, Path) else run_id,
        measurement_port=instrument,
        stage_recorder=recorder,
        safety_cleanup=safety_cleanup if safety_cleanup is not None else instrument,
        event_sink=sink,
        cancellation_token=token,
        result_repository=SimpleNamespace(save=lambda result: result),
        stage_result_repository=stage_repo,
        safety_options={"owns_measurement_port": True},
    )
    use_case = CableLossUseCase(
        request,
        sleep_fn=lambda _: None,
        checkpoint=adapter,
        resume_store=store,
        stage_task_id=sid,
        grid=grid,
        lease=lease,
    )
    return use_case, recorder, stage_repo, token


def _assert_report_matches_snapshot(test, report, snapshot) -> None:
    test.assertIsNotNone(report.committed_progress)
    test.assertEqual(report.committed_progress, snapshot)
    test.assertEqual(report.last_saved_position, snapshot.last_committed)
    test.assertEqual(report.committed_valid_points, snapshot.committed_valid_points)
    test.assertEqual(report.planned_points_total, snapshot.planned_points_total)
    if snapshot.last_committed is not None and snapshot.last_committed.point is not None:
        lp = report.last_saved_position.point
        ep = snapshot.last_committed.point
        test.assertEqual(
            (lp.frequency_ghz, lp.path, lp.scan_round, lp.target_input_dbm, lp.power_dbm),
            (ep.frequency_ghz, ep.path, ep.scan_round, ep.target_input_dbm, ep.power_dbm),
        )
    test.assertTrue(report.matches_progress_snapshot(snapshot))


def _assert_no_save_success_wording(test, text: str) -> None:
    for phrase in ("成功保存", "保存成功", "已保存", "部分结果已保存"):
        test.assertNotIn(phrase, text)


class ManualStopLifecycleTests(_TempStoreMixin, unittest.TestCase):
    def test_stop_no_confirmation_cleanup_order_and_report_matches_snapshot(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=FREQS_6)
        sink = _EventSink()
        instrument = _Instrument()
        holder = {}

        def on_event(event, _sink):
            if isinstance(event, ProgressEvent) and len(_sink.of_type(ProgressEvent)) == 3:
                # 重复点击停止两次：只应记一次中断，不覆盖首因。
                holder["uc"].stop_measurement()
                holder["uc"].stop_measurement()

        sink.on_event = on_event
        with ResumeSessionOwnership(self.base).session(RUN_ID, store) as lease:
            uc, recorder, stage_repo, token = _build_cable_use_case(
                store, sid, grid, instrument, sink=sink, lease=lease
            )
            holder["uc"] = uc
            save_confirm_spy = lambda *_a, **_k: self.fail("停止不得弹出保存确认框")
            self.assertIsNone(uc.last_partial_result)

            with self.assertRaises(MeasurementCancelled) as ctx:
                uc.measure_all_frequencies(
                    path2_confirmed=False, confirmed_path="path1"
                )
            error = ctx.exception
            del save_confirm_spy
            self.assertIs(getattr(error, "stop_report", None), uc.last_stop_report)
            report = uc.last_stop_report
            self.assertIsNotNone(report)

            self.assertIs(report.interruption_kind, InterruptionKind.MANUAL_STOP)
            self.assertTrue(report.time_known)
            self.assertTrue(report.reason_known)
            self.assertFalse(report.abnormal)
            self.assertIsNotNone(report.started_at)
            self.assertIsNotNone(report.ended_at)
            self.assertGreaterEqual(report.ended_at, report.started_at)
            self.assertFalse(report.save_confirmation_requested)
            self.assertFalse(report.partial_result_saved)
            self.assertFalse(report.formal_result_saved)
            self.assertTrue(report.stop_signal_requested)
            self.assertTrue(report.can_resume)
            self.assertIsNone(report.resume_block_reason)
            self.assertIn("用户停止", report.reason)
            _assert_no_save_success_wording(self, report.user_message())

            self.assertIsNotNone(report.cleanup_record)
            self.assertTrue(report.cleanup_succeeded)
            self.assertEqual(report.cleanup_record.rf_output, CleanupStepStatus.PERFORMED)
            self.assertEqual(report.cleanup_record.power_supplies, CleanupStepStatus.PERFORMED)
            self.assertEqual(report.cleanup_record.resources, CleanupStepStatus.PERFORMED)
            instrument.assert_last_cleanup_order(self)

            snapshot = store.read_progress(sid)
            self.assertEqual(snapshot.committed_valid_points, 3)
            _assert_report_matches_snapshot(self, report, snapshot)

            # 不写部分结果 JSON、不调用阶段取消/失败终态记账、不生成正式结果。
            self.assertIsNone(uc.last_partial_result)
            self.assertEqual(recorder.partials, [])
            self.assertEqual(recorder.cancelled, [])
            self.assertEqual(recorder.failed, [])
            self.assertEqual(recorder.stage_references, [])
            self.assertEqual(stage_repo.calls, [])
            # 停在路径 1 中途不会走到路径 2 确认提示。
            self.assertEqual(sink.of_type(CheckpointEvent), [])
            self.assertEqual(sink.of_type(CompletedEvent), [])

            detail = store.load_task(sid)
            self.assertEqual(len(detail.attempts), 1)
            attempt = detail.attempts[0]
            self.assertIs(attempt.outcome, AttemptOutcome.STOPPED)
            self.assertIsNotNone(attempt.interruption)
            self.assertIs(attempt.interruption.kind, InterruptionKind.MANUAL_STOP)
            self.assertTrue(attempt.interruption.time_known)
            self.assertTrue(attempt.interruption.reason_known)
            self.assertFalse(attempt.interruption.abnormal)
            self.assertEqual(attempt.interruption.recovery_position, snapshot.last_committed)

            # 重复停止收尾幂等：协调器再次 close 不新增 attempt 或 interruption 行。
            closed_again, _ = uc.interruption_coordinator.close_attempt(
                InterruptionKind.MANUAL_STOP
            )
            self.assertEqual(closed_again.attempt_id, attempt.attempt_id)
            self.assertEqual(len(store.load_task(sid).attempts), 1)
            self.assertTrue(token.is_cancelled)

    def test_finish_pending_stop_is_resumable_and_idempotent(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=FREQS_4)
        with ResumeSessionOwnership(self.base).session(RUN_ID, store) as lease:
            instrument = _Instrument()
            uc, recorder, stage_repo, _ = _build_cable_use_case(
                store, sid, grid, instrument, lease=lease
            )
            first = uc.measure_all_frequencies(path2_confirmed=False, confirmed_path="path1")
            self.assertEqual(first.status.value, "waiting_for_continue")
            # waiting 阶段尝试尚未关闭，属同一次连续测量的中间边界。
            self.assertEqual(len(lease._open_attempts), 1)

            uc.stop_measurement()
            with self.assertRaises(MeasurementCancelled) as ctx:
                uc.finish_pending_stop()
            report = uc.last_stop_report
            self.assertIsNotNone(report)
            self.assertIs(ctx.exception.stop_report, report)
            self.assertIs(report.interruption_kind, InterruptionKind.MANUAL_STOP)
            _assert_report_matches_snapshot(self, report, store.read_progress(sid))
            instrument.assert_last_cleanup_order(self)
            self.assertIsNone(uc.last_partial_result)
            self.assertEqual(recorder.partials, [])
            self.assertEqual(recorder.cancelled, [])
            self.assertEqual(stage_repo.calls, [])

            # 重复 finish_pending_stop 直接幂等返回，不再抛错也不再记中断。
            uc.finish_pending_stop()
            detail = store.load_task(sid)
            self.assertEqual(len(detail.attempts), 1)
            self.assertIs(detail.attempts[0].outcome, AttemptOutcome.STOPPED)
            self.assertIsNotNone(detail.attempts[0].interruption)
            self.assertEqual(len(lease._open_attempts), 0)

    def test_slow_database_close_and_reads_happen_after_cleanup(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=FREQS_6)
        sink = _EventSink()
        # 顺序事件表用共享列表精确排序（避免时钟粒度歧义），时长单独用 monotonic 度量。
        shared_order: list[str] = []

        class _OrderInstrument(_Instrument):
            def cleanup(self, *, power_cleanup=None, release_resources=True):
                self.cleanup_calls += 1
                shared_order.append("cleanup:begin")
                self._log("cleanup_begin")
                self.rf_output_off()
                shared_order.append("cleanup:rf")
                if power_cleanup is not None:
                    power_cleanup()
                else:
                    self.power_off()
                shared_order.append("cleanup:power")
                if release_resources:
                    self.close_all(close_rf=False)
                shared_order.append("cleanup:close")
                record = CleanupRecord(
                    rf_output=CleanupStepStatus.PERFORMED,
                    power_supplies=CleanupStepStatus.PERFORMED,
                    resources=(
                        CleanupStepStatus.PERFORMED
                        if release_resources
                        else CleanupStepStatus.SKIPPED
                    ),
                )
                self._log("cleanup_end")
                shared_order.append("cleanup:done")
                return record

        instrument = _OrderInstrument()
        sink = _EventSink()
        holder = {}

        def on_event(event, _sink):
            if isinstance(event, ProgressEvent) and len(_sink.of_type(ProgressEvent)) == 3:
                holder["uc"].stop_measurement()

        sink.on_event = on_event
        real_save_attempt = store.save_attempt
        slow_db = {"active": False, "start": None, "end": None}

        def slow_save_attempt(stage_task_id, attempt):
            if attempt.outcome is not AttemptOutcome.ACTIVE and slow_db["start"] is None:
                shared_order.append("db:close_begin")
                slow_db["start"] = time.monotonic()
                time.sleep(0.35)
                result = real_save_attempt(stage_task_id, attempt)
                slow_db["end"] = time.monotonic()
                shared_order.append("db:close_end")
                return result
            return real_save_attempt(stage_task_id, attempt)

        with ResumeSessionLease(self.base, RUN_ID, store) as lease:
            proxied_store = _StoreProxy(store, save_attempt=slow_save_attempt)
            lease_proxy = _LeaseStoreProxy(lease, store=proxied_store)
            uc, _, _, _ = _build_cable_use_case(
                proxied_store, sid, grid, instrument, sink=sink, lease=lease_proxy
            )
            holder["uc"] = uc
            with self.assertRaises(MeasurementCancelled):
                uc.measure_all_frequencies(confirmed_path="path1")

        self.assertIn("cleanup:rf", shared_order)
        self.assertIn("cleanup:power", shared_order)
        self.assertIn("cleanup:close", shared_order)
        self.assertIn("cleanup:done", shared_order)
        self.assertIn("db:close_begin", shared_order)
        self.assertIn("db:close_end", shared_order)
        self.assertLess(shared_order.index("cleanup:rf"), shared_order.index("cleanup:power"))
        self.assertLess(shared_order.index("cleanup:power"), shared_order.index("cleanup:close"))
        self.assertLess(shared_order.index("cleanup:close"), shared_order.index("cleanup:done"))
        self.assertLess(shared_order.index("cleanup:done"), shared_order.index("db:close_begin"))
        # 慢数据库（0.35s）确实发生在关闭尝试阶段，且未延误此前的清理动作。
        self.assertIsNotNone(slow_db["end"])
        self.assertGreaterEqual(slow_db["end"] - slow_db["start"], 0.30)
        instrument.assert_last_cleanup_order(self)

    def test_failing_database_does_not_mask_cancellation_or_delay_cleanup(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=FREQS_6)
        sink = _EventSink()
        instrument = _Instrument()
        holder = {}
        fail_db = {"on": False}
        close_call_times: list[float] = []

        def on_event(event, _sink):
            if isinstance(event, ProgressEvent) and len(_sink.of_type(ProgressEvent)) == 3:
                holder["uc"].stop_measurement()
                fail_db["on"] = True

        sink.on_event = on_event
        real_save_attempt = store.save_attempt
        real_read_progress = store.read_progress

        def flaky_save_attempt(stage_task_id, attempt):
            if fail_db["on"]:
                close_call_times.append(time.monotonic())
                raise ResumeStoreError(
                    "注入：保存尝试记录时磁盘故障",
                    stage_task_id=stage_task_id,
                    operation="save_attempt",
                )
            return real_save_attempt(stage_task_id, attempt)

        def flaky_read_progress(stage_task_id):
            # 只让“关闭尝试阶段之后”的报告读取失败；关闭尝试内部先正常读到位置，
            # 再由 save_attempt 失败触发统一的容错收尾。
            if fail_db["on"] and close_call_times:
                raise ResumeStoreError(
                    "注入：读取进度时数据库不可读",
                    stage_task_id=stage_task_id,
                    operation="read_progress",
                )
            return real_read_progress(stage_task_id)

        with ResumeSessionLease(self.base, RUN_ID, store) as lease:
            proxied_store = _StoreProxy(
                store,
                save_attempt=flaky_save_attempt,
                read_progress=flaky_read_progress,
            )
            lease_with_proxy = _LeaseStoreProxy(lease, store=proxied_store)
            uc, recorder, stage_repo, token = _build_cable_use_case(
                proxied_store, sid, grid, instrument, sink=sink, lease=lease_with_proxy
            )
            holder["uc"] = uc
            with self.assertRaises(MeasurementCancelled) as ctx:
                uc.measure_all_frequencies(confirmed_path="path1")

        error = ctx.exception
        self.assertIs(type(error), MeasurementCancelled)
        self.assertTrue(token.is_cancelled)
        instrument.assert_last_cleanup_order(self)
        self.assertTrue(close_call_times, "应当尝试过在库内关闭尝试")
        cleanup_end = [
            ts for name, ts in instrument.timeline if name == "cleanup_end"
        ][-1]
        self.assertLessEqual(cleanup_end, min(close_call_times))

        report = uc.last_stop_report
        self.assertIsNotNone(report)
        self.assertIs(error.stop_report, report)
        self.assertIs(report.interruption_kind, InterruptionKind.MANUAL_STOP)
        self.assertFalse(report.save_confirmation_requested)
        self.assertFalse(report.partial_result_saved)
        self.assertFalse(report.formal_result_saved)
        self.assertTrue(report.close_notes, "数据库失败必须如实记录到 close_notes")
        joined = "\n".join(report.close_notes)
        self.assertIn("关闭测量尝试失败", joined)
        self.assertIn("读取最后提交进度失败", joined)
        # 进度读取失败时回退到适配器最后一次已提交快照（3 点），不伪造 0 点或成功保存。
        self.assertEqual(report.committed_valid_points, 3)
        self.assertIsNotNone(report.last_saved_position)
        self.assertIsNone(uc.last_partial_result)
        self.assertEqual(recorder.partials, [])
        self.assertEqual(stage_repo.calls, [])

        # 数据库恢复后，库内该尝试仍为未关闭 ACTIVE（未被谎报关闭），交下次租约重整。
        detail = store.load_task(sid)
        self.assertEqual(len(detail.attempts), 1)
        self.assertIs(detail.attempts[0].outcome, AttemptOutcome.ACTIVE)


class _StoreProxy:
    """只覆盖指定方法的 store 代理（其余属性原样委托给真实 store）。"""

    def __init__(self, inner, **overrides):
        self._inner = inner
        self._overrides = overrides

    def __getattr__(self, name):
        if name in self._overrides:
            return self._overrides[name]
        return getattr(self._inner, name)

    @property
    def read_only(self):
        return self._inner.read_only


class _LeaseStoreProxy:
    """包装 ``ResumeSessionLease`` 并替换其内部读写的 store（委托其余方法）。"""

    def __init__(self, inner, store=None, save_attempt=None):
        self._inner = inner
        if store is not None:
            self.store = store
        elif save_attempt is not None:
            self.store = _StoreProxy(inner.store, save_attempt=save_attempt)
        else:
            self.store = inner.store

    def __getattr__(self, name):
        return getattr(self._inner, name)

    @property
    def held(self):
        return self._inner.held

    @property
    def _open_attempts(self):
        return self._inner._open_attempts

    def close_attempt(self, stage_task_id, *, kind=InterruptionKind.MANUAL_STOP):
        # 复制 ResumeSessionLease.close_attempt 语义但使用 self.store（故障注入代理）。
        self._inner._require_held()
        attempt_id, started_at = self._inner._open_attempts.pop(stage_task_id)
        from domain.resume.models import AttemptOutcome, InterruptionRecord
        from infrastructure.persistence.resume_session_lock import validate_utc_timestamp

        now = max(validate_utc_timestamp(utc_now(), "ended_at"), started_at)
        outcome = (
            AttemptOutcome.STOPPED
            if kind in (InterruptionKind.MANUAL_STOP, InterruptionKind.NORMAL_EXIT)
            else AttemptOutcome.INTERRUPTED
        )
        position = self.store.read_progress(stage_task_id).last_committed
        interruption = InterruptionRecord(
            stage_task_id=stage_task_id,
            attempt_id=attempt_id,
            started_at=started_at,
            interrupted_at=now,
            time_known=True,
            reason_known=True,
            kind=kind,
            abnormal=kind
            not in (InterruptionKind.MANUAL_STOP, InterruptionKind.NORMAL_EXIT),
            recovery_position=position,
        )
        from domain.resume.models import AttemptRecord

        record = AttemptRecord(
            stage_task_id=stage_task_id,
            attempt_id=attempt_id,
            started_at=started_at,
            ended_at=now,
            outcome=outcome,
            interruption=interruption,
        )
        self.store.save_attempt(stage_task_id, record)
        return record

    def start_attempt(self, stage_task_id, *, started_at=None):
        self._inner._require_held()
        from domain.resume.models import AttemptRecord, AttemptOutcome
        from infrastructure.persistence.resume_session_lock import validate_utc_timestamp

        now = validate_utc_timestamp(started_at or utc_now(), "started_at")
        existing = self.store.load_task(stage_task_id).attempts
        attempt_id = max((item.attempt_id for item in existing), default=0) + 1
        record = AttemptRecord(
            stage_task_id=stage_task_id,
            attempt_id=attempt_id,
            started_at=now,
            ended_at=None,
            outcome=AttemptOutcome.ACTIVE,
        )
        self.store.save_attempt(stage_task_id, record)
        self._inner._open_attempts[stage_task_id] = (attempt_id, now)
        return record


def utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class WriteFailureLifecycleTests(_TempStoreMixin, unittest.TestCase):
    """S2.2-N1 与 S3.1 写失败统一生命周期（UseCase 调用链）。"""

    def _run_with_lock(
        self,
        *,
        adapter_event_sink: bool,
        use_lease: bool = False,
    ):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=FREQS_6)
        # 先在库内预提交 2 点（锁外），再在运行中第 1 个新点提交后由外部连接夺取写锁，
        # 使失败发生在逐点提交（PointCommitAdapter）阶段而非尝试开始阶段。
        _seed_cable_path1(store, sid, grid, 2)
        sink = _EventSink()
        instrument = _Instrument()
        caller_token = CancellationToken()
        # 外部裸注入的逐点适配器：不配置 request_safety_shutdown，也不配置 cancellation_token。
        adapter = PointCommitAdapter(
            store,
            stage_task_id=sid,
            event_sink=sink if adapter_event_sink else None,
        )
        self.assertIsNone(adapter._request_safety_shutdown)
        self.assertIsNone(adapter._cancellation_token)

        lease_cm = (
            ResumeSessionOwnership(self.base).session(RUN_ID, store)
            if use_lease
            else None
        )
        if lease_cm is not None:
            lease = lease_cm.__enter__()
        else:
            lease = None

        holder_box = {"conn": None}
        lock_progress = {}

        def acquire_lock_on_second_read(_instrument, read_count: int):
            # 第 1 次新点已在 read_count=1 后提交；第 2 次读数时由外部连接夺取写锁，
            # 第 2 次读数对应的新点即将在 commit_point 写库时撞上真实写锁。
            if read_count == 2 and holder_box["conn"] is None:
                conn = sqlite3.connect(str(self.db_path), isolation_level=None)
                conn.execute("BEGIN IMMEDIATE")
                holder_box["conn"] = conn
                lock_progress["snapshot"] = store.read_progress(sid)

        instrument.on_measure = acquire_lock_on_second_read

        try:
            uc, recorder, stage_repo, token = _build_cable_use_case(
                store,
                sid,
                grid,
                instrument,
                token=caller_token,
                sink=sink,
                checkpoint=adapter,
                lease=lease,
            )
            self.assertIs(uc._service.cancellation_token, caller_token)
            with self.assertRaises(ResumeStoreError) as ctx:
                uc.measure_all_frequencies(confirmed_path="path1")
            error = ctx.exception
            # 写失败发生在外部写锁仍持有时：token 已置位、RF/电源/连接清理已完成、报告已生成。
            self.assertIsNotNone(holder_box["conn"], "外部写锁必须在测量中被实际持有")
            self.assertTrue(caller_token.is_cancelled)
            self.assertTrue(token.is_cancelled)
            self.assertTrue(is_storage_stop_token(token))
            instrument.assert_last_cleanup_order(self)
            report = uc.last_stop_report
            self.assertIsNotNone(report)
            lock_held_progress = store.read_progress(sid)
            self.assertEqual(lock_held_progress, lock_progress["snapshot"])
        finally:
            conn = holder_box["conn"]
            if conn is not None:
                conn.execute("ROLLBACK")
                conn.close()
            if lease_cm is not None:
                lease_cm.__exit__(None, None, None)

        before_progress = lock_progress["snapshot"]
        self.assertIsInstance(error.__cause__, sqlite3.OperationalError)
        self.assertIn("locked", str(error.__cause__).lower())

        # 原子回滚：释放锁后库内仍停留在锁前最后提交快照，未写入失败点。
        after_progress = store.read_progress(sid)
        after_detail = store.load_task(sid)
        self.assertEqual(after_progress, before_progress)
        committed_freqs = sorted(
            p.point.frequency_ghz for p in after_detail.points if p.point.kind == "target"
        )
        self.assertEqual(committed_freqs, list(FREQS_6[:3]))
        _assert_report_matches_snapshot(self, report, after_progress)
        self.assertEqual(report.last_saved_position, before_progress.last_committed)
        self.assertEqual(report.last_saved_position.point.frequency_ghz, FREQS_6[2])

        # 无成功事件、无正式结果、无部分结果文件、无保存确认提示。
        self.assertTrue(report.cleanup_succeeded)
        self.assertTrue(report.cleanup_succeeded)
        self.assertEqual(report.interruption_kind, InterruptionKind.WRITE_FAILURE)
        self.assertTrue(report.stop_signal_requested)
        self.assertFalse(report.save_confirmation_requested)
        self.assertFalse(report.partial_result_saved)
        self.assertFalse(report.formal_result_saved)
        self.assertTrue(report.can_resume)
        self.assertIsNone(uc.last_result)
        self.assertIsNone(uc.last_partial_result)
        self.assertIs(uc._service.checkpoint.last_storage_failure.error, error)
        self.assertEqual(stage_repo.calls, [])
        self.assertEqual(recorder.partials, [])
        self.assertEqual(recorder.stage_references, [])
        self.assertEqual(recorder.cancelled, [])
        # 只有锁前成功提交的第 3 点可能发成功事件（取决于适配器是否接 event_sink）；
        # 写失败的第 4 点零成功事件。
        expected_ok_events = 1 if adapter_event_sink else 0
        self.assertEqual(len(sink.of_type(RealtimeDataEvent)), expected_ok_events)
        self.assertEqual(len(sink.of_type(ProgressEvent)), expected_ok_events)
        self.assertEqual(sink.of_type(CompletedEvent), [])
        self.assertEqual(sink.of_type(CheckpointEvent), [])

        errors = sink.error_messages()
        self.assertGreaterEqual(len(errors), 1)
        for event in errors:
            _assert_no_save_success_wording(self, event.message)
            self.assertIn("locked", event.message.lower())
        if not adapter_event_sink:
            # 裸适配器未接 event_sink：协调器补发一次明确中文写失败报警，含最后提交位置。
            self.assertEqual(len(errors), 1)
            self.assertIn("存档写入失败", errors[0].message)
            self.assertIn("最后提交位置", errors[0].message)
        else:
            self.assertEqual(len(errors), 1, "适配器已报警时不应重复刷屏")

        if use_lease:
            # 写锁释放前 close_attempt 也无法写库：按契约只记入 close_notes，库内保持
            # 未关闭 ACTIVE 行（不被谎报为已关闭停止）；新所有者取得租约后再重整为异常中断。
            self.assertTrue(any("关闭测量尝试失败" in n for n in report.close_notes))
            detail_now = store.load_task(sid)
            self.assertIs(detail_now.attempts[-1].outcome, AttemptOutcome.ACTIVE)
            with ResumeSessionOwnership(self.base).session(RUN_ID, store) as next_lease:
                self.assertEqual(len(next_lease.reconciled_attempts), 1)
            detail_reconciled = store.load_task(sid)
            last = detail_reconciled.attempts[-1]
            self.assertIs(last.outcome, AttemptOutcome.INTERRUPTED)
            self.assertFalse(last.interruption.time_known)
            self.assertFalse(last.interruption.reason_known)
            self.assertEqual(last.interruption.recovery_position, after_progress.last_committed)
        else:
            self.assertEqual(store.load_task(sid).attempts, ())

    def test_real_sqlite_write_lock_with_bare_adapter_and_sink(self):
        self._run_with_lock(adapter_event_sink=True, use_lease=True)

    def test_real_sqlite_write_lock_with_bare_adapter_without_event_sink(self):
        self._run_with_lock(adapter_event_sink=False, use_lease=False)

    def test_non_resume_store_error_from_bare_adapter_keeps_identity_and_stops(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=FREQS_6)
        _seed_cable_path1(store, sid, grid, 2)
        before = store.read_progress(sid)
        sink = _EventSink()
        instrument = _Instrument()
        token = CancellationToken()
        adapter = PointCommitAdapter(store, stage_task_id=sid, event_sink=None)
        injected = OSError("EIO: 磁盘写入介质故障")

        real_commit = store.commit_point

        def failing_commit(stage_task_id, point, **kwargs):
            raise injected

        with patch.object(store, "commit_point", failing_commit):
            uc, recorder, stage_repo, _ = _build_cable_use_case(
                store,
                sid,
                grid,
                instrument,
                token=token,
                sink=sink,
                checkpoint=adapter,
            )
            with self.assertRaises(OSError) as ctx:
                uc.measure_all_frequencies(confirmed_path="path1")

        error = ctx.exception
        self.assertIs(error, injected, "原始非 ResumeStoreError 异常对象必须原样抛出")
        self.assertIs(type(error), OSError)
        self.assertTrue(token.is_cancelled)
        self.assertTrue(is_storage_stop_token(token))
        instrument.assert_last_cleanup_order(self)

        self.assertEqual(store.read_progress(sid), before)
        self.assertEqual(store.load_task(sid).points and len(store.load_task(sid).points), 2)
        self.assertEqual(stage_repo.calls, [])
        self.assertIsNone(uc.last_result)
        self.assertIsNone(uc.last_partial_result)
        self.assertEqual(recorder.partials, [])
        self.assertEqual(sink.of_type(RealtimeDataEvent), [])
        self.assertEqual(sink.of_type(ProgressEvent), [])

        report = uc.last_stop_report
        self.assertIsNotNone(report)
        self.assertIs(error.stop_report, report)
        self.assertIs(report.interruption_kind, InterruptionKind.WRITE_FAILURE)
        self.assertEqual(report.error_type, "OSError")
        self.assertIn("EIO", report.error_detail or "")
        _assert_report_matches_snapshot(self, report, store.read_progress(sid))
        errors = sink.error_messages()
        self.assertEqual(len(errors), 1)
        self.assertIn("存档写入失败", errors[0].message)
        _assert_no_save_success_wording(self, errors[0].message)
        del real_commit

    def test_delivery_transition_failures_rollback_alarm_and_signal_stop(self):
        for case_index, injected in enumerate((
            ResumeStoreError(
                "注入：交付状态迁移写失败",
                operation="transition_delivery_status",
            ),
            RuntimeError("注入：迁移 PENDING_PUBLISH 时存储介质故障"),
            sqlite3.OperationalError("database or disk is full"),
        )):
            with self.subTest(error_type=type(injected).__name__):
                store = SqliteResumeStore.for_production(
                    self.base / f"transition_{case_index}.sqlite3",
                    create_schema=True,
                )
                task_run_id = f"20261226T13000{case_index}Z_b2c3d4e5"
                sid, grid = _make_task(
                    store,
                    run_id=task_run_id,
                    frequencies=(1.0, 2.0),
                )
                # 先测完路径 1（两点入库存档，交付状态仍 MEASURING）。
                seed_instrument = _Instrument()
                uc1, _, _, _ = _build_cable_use_case(
                    store, sid, grid, seed_instrument, run_id=task_run_id
                )
                r1 = uc1.measure_all_frequencies(path2_confirmed=False, confirmed_path="path1")
                self.assertEqual(r1.status.value, "waiting_for_continue")
                self.assertIs(
                    store.read_summary(sid).delivery_status.value, "MEASURING"
                )

                sink = _EventSink()
                instrument2 = _Instrument()

                def fail_transition(*_args, **kwargs):
                    raise injected

                with patch.object(store, "transition_delivery_status", fail_transition):
                    uc2, recorder2, stage_repo2, token2 = _build_cable_use_case(
                        store, sid, grid, instrument2, sink=sink, run_id=task_run_id
                    )
                    with self.assertRaises(type(injected)) as ctx:
                        uc2.measure_all_frequencies(
                            path2_confirmed=True, confirmed_path="path2"
                        )

                self.assertIs(ctx.exception, injected, "交付态迁移异常必须原对象抛出")
                self.assertTrue(token2.is_cancelled, "迁移失败后本地/共享停机令牌须置位")
                self.assertTrue(is_storage_stop_token(token2))
                instrument2.assert_last_cleanup_order(self)

                # 交付状态原子保持 MEASURING（未部分迁移到 PENDING_PUBLISH），不产正式结果。
                summary_after = store.read_summary(sid)
                self.assertEqual(summary_after.delivery_status.value, "MEASURING")
                self.assertEqual(stage_repo2.calls, [])
                self.assertIsNone(uc2.last_result)
                self.assertIsNone(uc2.last_partial_result)
                self.assertEqual(recorder2.partials, [])
                self.assertEqual(recorder2.stage_references, [])
                self.assertEqual(sink.of_type(CompletedEvent), [])

                report = uc2.last_stop_report
                self.assertIsNotNone(report)
                self.assertIs(ctx.exception.stop_report, report)
                self.assertIs(report.interruption_kind, InterruptionKind.WRITE_FAILURE)
                self.assertTrue(report.stop_signal_requested)
                self.assertFalse(report.formal_result_saved)
                self.assertFalse(report.partial_result_saved)
                self.assertTrue(report.cleanup_succeeded)
                _assert_report_matches_snapshot(
                    self, report, store.read_progress(sid)
                )

                errors = sink.error_messages()
                self.assertGreaterEqual(len(errors), 1)
                for event in errors:
                    _assert_no_save_success_wording(self, event.message)
                self.assertTrue(
                    any("存档写入失败" in event.message for event in errors)
                )



class CommunicationAndProtectionLifecycleTests(_TempStoreMixin, unittest.TestCase):
    def test_power_communication_failure_reason_locatable_and_attempt_closed(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=FREQS_6)
        injected = PowerCommunicationError(
            "PS1/CH2", ProtocolError("SCPI 查询超时 VI_ERROR_TMO: OUTP:POW?")
        )
        # 前 2 点各测 1 次成功，第 3 次读数抛通信异常。
        instrument = _Instrument(fail_at_read=3, fail_error=injected)

        with ResumeSessionOwnership(self.base).session(RUN_ID, store) as lease:
            uc, recorder, stage_repo, _ = _build_cable_use_case(
                store, sid, grid, instrument, lease=lease
            )
            with self.assertRaises(PowerCommunicationError) as ctx:
                uc.measure_all_frequencies(confirmed_path="path1")

        error = ctx.exception
        self.assertIs(error, injected, "通信异常对象必须原样抛出")
        instrument.assert_last_cleanup_order(self)

        report = uc.last_stop_report
        self.assertIsNotNone(report)
        self.assertIs(error.stop_report, report)
        self.assertIs(report.interruption_kind, InterruptionKind.COMMUNICATION_ERROR)
        self.assertTrue(report.reason_known)
        self.assertTrue(report.time_known)
        self.assertTrue(report.abnormal)
        self.assertIsNotNone(report.started_at)
        self.assertIsNotNone(report.ended_at)
        self.assertIn("PS1/CH2", report.reason)
        self.assertIn("VI_ERROR_TMO", report.reason)
        self.assertEqual(report.error_type, "PowerCommunicationError")
        self.assertFalse(report.partial_result_saved)
        self.assertFalse(report.formal_result_saved)
        self.assertIsNone(uc.last_partial_result)
        self.assertEqual(recorder.partials, [])
        self.assertEqual(recorder.cancelled, [])
        self.assertEqual(stage_repo.calls, [])
        self.assertTrue(report.can_resume)

        _assert_report_matches_snapshot(self, report, store.read_progress(sid))
        detail = store.load_task(sid)
        self.assertEqual(len(detail.attempts), 1)
        attempt = detail.attempts[0]
        self.assertIs(attempt.outcome, AttemptOutcome.INTERRUPTED)
        self.assertIs(attempt.interruption.kind, InterruptionKind.COMMUNICATION_ERROR)
        self.assertTrue(attempt.interruption.reason_known)
        self.assertTrue(attempt.interruption.time_known)
        self.assertTrue(attempt.interruption.abnormal)
        self.assertEqual(
            attempt.interruption.recovery_position,
            store.read_progress(sid).last_committed,
        )
        # 已提交的 2 点在库内完整保留。
        committed_targets = [p for p in detail.points if p.point.kind == "target"]
        self.assertEqual(len(committed_targets), 2)

    def test_protection_abort_records_kind_and_timestamps_without_formal_result(self):
        # 主功放保护场景：使用真实 AmplifierMeasurementUseCase 走保护返回路径。
        from dataclasses import replace as dc_replace
        from application.dto import AmplifierMeasurementRequest
        from application.measurements.amplifier_service import AmplifierProtectionError
        from application.measurements.amplifier_test import AmplifierMeasurementUseCase
        from application.measurements.amplifier_scan_plan import planned_amplifier_grid
        from domain.measurement.values import Frequency
        from tests.contract_doubles import (
            MappingInputReader,
            amplifier_inputs,
            loaded_stage_result,
        )

        run_id = "20261226T140000Z_d4e5f6a7"
        inputs = amplifier_inputs(
            frequency_ghz=1.0,
            start_power_dbm=-20.0,
            stop_power_dbm=-10.0,
            step_db=2.0,
            compression_db=1.0,
            attenuator_db=0.0,
            max_input_power_dbm=50.0,
            supplies=(("PS1", "CH2"),),
            drain=("PS1", "CH2"),
        )
        inputs = dc_replace(
            inputs,
            frequencies=(Frequency.from_ghz(1.0), Frequency.from_ghz(2.0)),
        )
        store = SqliteResumeStore.for_production(self.base / "amp.sqlite3")
        grid = planned_amplifier_grid(inputs, f"{run_id}:amplifier")
        sid = grid.stage_task_id
        store.create_task(
            CreateResumeTaskRequest(
                identity=StageTaskIdentity.create(run_id, "amplifier"),
                grid=grid,
                created_at=CREATED_AT,
                frozen_documents=(
                    FrozenDocument(
                        stage_task_id=sid,
                        kind=FrozenDocumentKind.CONFIG,
                        schema_version="1.0",
                        body=b"{}",
                    ),
                ),
            )
        )

        # 用桩服务返回保护 payload，直接检验 UseCase 统一保护中止收尾与租约关闭。
        instrument = _Instrument()
        loss_data = {
            "cable_losses": {
                f.key: {"cable1": 0.0, "cable2": 0.0, "cable3": 0.0, "cable4": 0.0}
                for f in inputs.frequencies
            }
        }

        class _StageRepo:
            def __init__(self):
                self.saved = []

            def load(self, stage, path):
                return loaded_stage_result(stage, cable_losses=loss_data["cable_losses"])

            def save(self, stage, result):
                self.saved.append((stage, result))
                raise AssertionError("保护中止不得保存正式结果")

        stage_repo = _StageRepo()
        req = AmplifierMeasurementRequest(
            configuration={
                "test_frequencies": [1.0, 2.0],
                "attenuator": {"type": "0dB"},
                "signal_source": {"start_power": -20, "stop_power": -10, "step": 2},
                "compression_point": {"type": "1dB"},
                "driver_mode": {"enabled": False},
                "power_supply_assignment": {"dut_amplifier": {"supplies": {}}},
                "dut_config": {"max_input_power": 50},
            },
            context=SimpleNamespace(run_id=run_id),
            run_directory=self.base / "run",
            measurement_port=instrument,
            inputs=inputs,
            stage_recorder=RecordingStageRecorder(run_id),
            safety_cleanup=instrument,
            cancellation_token=CancellationToken(),
            result_repository=SimpleNamespace(save=lambda r, **kw: r),
            input_reader=MappingInputReader(cable_loss=loss_data),
            stage_result_repository=stage_repo,
            cable_loss_path=Path("test_results/cable_loss/x.json"),
            safety_options={"owns_measurement_port": True},
        )
        uc = AmplifierMeasurementUseCase(
            req,
            sleep_fn=lambda _: None,
            resume_store=store,
            stage_task_id=sid,
            grid=grid,
            lease=None,
        )
        uc.archival_service = None

        protection_payload = {
            "status": "protection_aborted",
            "complete": False,
            "protection_triggered": True,
            "reason_code": "dut_input_power_protection",
            "protection": {},
            "results": {},
            "configuration_snapshot": {},
        }

        with ResumeSessionOwnership(self.base, default_timeout=1.0).session(
            run_id, store
        ) as lease:
            uc._lease = lease
            uc.interruption_coordinator.lease = lease
            with patch.object(uc._service, "run", return_value=protection_payload), patch.object(
                uc, "_uses_resume_archive", return_value=True
            ):
                with self.assertRaises(AmplifierProtectionError) as ctx:
                    uc.measure_all_frequencies()

            report = uc.last_stop_report
            self.assertIsNotNone(report)
            self.assertIs(ctx.exception.stop_report, report)
            self.assertIs(report.interruption_kind, InterruptionKind.PROTECTION_TRIGGERED)
            self.assertTrue(report.reason_known)
            self.assertTrue(report.time_known)
            self.assertTrue(report.abnormal)
            self.assertIsNotNone(report.started_at)
            self.assertIsNotNone(report.ended_at)
            self.assertFalse(report.formal_result_saved)
            self.assertFalse(report.partial_result_saved)
            self.assertFalse(report.save_confirmation_requested)
            self.assertEqual(stage_repo.saved, [])
            detail_amp = store.load_task(sid)
            self.assertEqual(len(detail_amp.attempts), 1)
            self.assertIs(detail_amp.attempts[0].outcome, AttemptOutcome.PROTECTION_ABORTED)
            self.assertIs(
                detail_amp.attempts[0].interruption.kind,
                InterruptionKind.PROTECTION_TRIGGERED,
            )


_CRASH_CHILD_SCRIPT = r"""
import os
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, sys.argv[1])
from application.dto import CableLossMeasurementRequest
from application.measurements.cable_loss import CableLossUseCase
from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore
from infrastructure.persistence.resume_session_lock import ResumeSessionOwnership
from tests.test_resume_interruptions import RUN_ID

db_path = Path(sys.argv[2])
grid_freqs = (1.0, 1.5, 2.0, 2.5, 3.0, 3.5)
sid = RUN_ID + ":cable_loss"

class CrashInstrument:
    signal_gen = object()
    def __init__(self):
        self.reads = 0
        self.f = 1.0
    def set_power(self, p): pass
    def set_frequency(self, f): self.f = float(f)
    def set_center_frequency(self, f): pass
    def set_span(self, s): pass
    def rf_output_on(self): pass
    def rf_output_off(self): pass
    def measure_power_with_average(self):
        self.reads += 1
        if self.reads == 4:
            # 在第 3 点提交之后、第 4 点提交之前硬终止进程（不执行任何清理/finally/exit）。
            os._exit(17)
        return -5.0
    def cleanup(self, *, power_cleanup=None, release_resources=True):
        raise RuntimeError("硬退出测试绝不应执行到安全清理")
    def close_all(self, close_rf=False): return []

inst = CrashInstrument()
req = CableLossMeasurementRequest(
    configuration={"test_frequencies": list(grid_freqs), "driver_enabled": False},
    context=SimpleNamespace(run_id=RUN_ID),
    run_directory=db_path.parent,
    measurement_port=inst,
    stage_recorder=SimpleNamespace(start=lambda *a, **k: None),
    safety_cleanup=inst,
    cancellation_token=None,
    result_repository=SimpleNamespace(save=lambda r: r),
    stage_result_repository=SimpleNamespace(save=lambda s, r: None),
    safety_options={"owns_measurement_port": True},
)
store = SqliteResumeStore.for_production(db_path, create_schema=False)
grid = store.load_task(sid).summary.progress
del grid
from domain.resume.models import PlannedMeasurementGrid
g = PlannedMeasurementGrid(stage_task_id=sid, stage="cable_loss", frequencies=grid_freqs, paths=("path1", "path2"))
ownership = ResumeSessionOwnership(db_path.parent)
lease = ownership.session(RUN_ID, store)
lease.__enter__()
uc = CableLossUseCase(
    req, sleep_fn=lambda _: None, resume_store=store, stage_task_id=sid, grid=g, lease=lease
)
uc.measure_all_frequencies(confirmed_path="path1")
os._exit(99)
"""


class OtherStageWriteFailureTests(_TempStoreMixin, unittest.TestCase):
    """验证驱放与主功放 UseCase 也走统一写失败收尾（清理、停机信号、无正式/部分结果）。"""

    def test_driver_mapping_write_failure_cleans_driver_power_and_preserves_error(self):
        from application.dto import DriverPowerMappingRequest
        from application.measurements.driver_mapping import DriverPowerMappingUseCase

        store = self._open_store()
        sid = f"{RUN_ID}:driver_mapping"
        grid = PlannedMeasurementGrid(
            stage_task_id=sid,
            stage="driver_mapping",
            frequencies=(1.0, 2.0),
            target_inputs_dbm=(-20.0, -19.0),
        )
        store.create_task(
            CreateResumeTaskRequest(
                identity=StageTaskIdentity.create(RUN_ID, "driver_mapping"),
                grid=grid,
                created_at=CREATED_AT,
                frozen_documents=(
                    FrozenDocument(
                        stage_task_id=sid,
                        kind=FrozenDocumentKind.CONFIG,
                        schema_version="1.0",
                        body=b"{}",
                    ),
                ),
            )
        )

        class _DmInstrument(_Instrument):
            def setup_driver_amplifier_power(self):
                self._log("setup_driver")

            def power_on_driver(self):
                self._log("power_on_driver")

            def power_off_driver(self):
                self._log("power_off_driver")

            def cleanup(self, *, power_cleanup=None, release_resources=True):
                # 模拟驱放服务清理：RF 关 -> 驱放电源关 -> 连接关闭。
                self.rf_output_off()
                if power_cleanup is not None:
                    power_cleanup()
                else:
                    self.power_off_driver()
                if release_resources:
                    self.close_all(close_rf=False)
                done = CleanupStepStatus.PERFORMED
                return CleanupRecord(done, done, done if release_resources else CleanupStepStatus.SKIPPED)

        instrument = _DmInstrument(gain=1.0)
        sink = _EventSink()
        token = CancellationToken()
        injected = OSError("驱放映射存档介质不可写")

        commits = {"n": 0}
        real_commit = store.commit_point

        def failing_after_one(*args, **kwargs):
            commits["n"] += 1
            if commits["n"] >= 2:
                raise injected
            return real_commit(*args, **kwargs)

        cfg = {
            "test_frequencies": [1.0, 2.0],
            "attenuator": {"type": "10dB"},
            "signal_source": {
                "power_scan_plans": [{"start_power": -20.0, "step": 1.0, "stop_power": -19.0}]
            },
            "max_dut_input_power": 100.0,
            "driver_gain_estimate_db": 1.0,
            "driver_max_input_power": 20.0,
        }
        loss_data = {"cable_losses": {"1": {"cable2": 0.0}, "2": {"cable2": 0.0}}}
        req = DriverPowerMappingRequest(
            configuration=cfg,
            context=SimpleNamespace(run_id=RUN_ID),
            run_directory=self.base / "run_dm",
            measurement_port=instrument,
            stage_recorder=RecordingStageRecorder(RUN_ID),
            safety_cleanup=instrument,
            event_sink=sink,
            cancellation_token=token,
            result_repository=SimpleNamespace(save=lambda r: r),
            stage_result_repository=_StageResultSpy(),
            input_reader=SimpleNamespace(read_cable_loss_result=lambda _r: loss_data),
            loss_data=loss_data,
            safety_options={"owns_measurement_port": True},
        )
        uc = DriverPowerMappingUseCase(
            req,
            sleep_fn=lambda _: None,
            resume_store=store,
            stage_task_id=sid,
            grid=grid,
        )
        with patch.object(store, "commit_point", failing_after_one):
            with self.assertRaises(OSError) as ctx:
                uc.measure_all_frequencies()

        self.assertIs(ctx.exception, injected)
        self.assertTrue(token.is_cancelled)
        self.assertTrue(is_storage_stop_token(token))
        names = [row[0] for row in instrument.timeline]
        self.assertIn("power_off_driver", names)
        self.assertIn("close_all", names)
        self.assertLess(max(i for i, n in enumerate(names) if n == "power_off_driver"), len(names))
        rf_off_after_on = max(i for i, n in enumerate(names) if n == "rf_output_off") > min(
            i for i, n in enumerate(names) if n == "rf_output_on"
        )
        self.assertTrue(rf_off_after_on)

        report = uc.last_stop_report
        self.assertIsNotNone(report)
        self.assertIs(report.interruption_kind, InterruptionKind.WRITE_FAILURE)
        self.assertFalse(report.partial_result_saved)
        self.assertFalse(report.formal_result_saved)
        snapshot_after = store.read_progress(sid)
        _assert_report_matches_snapshot(self, report, snapshot_after)
        # 驱放首个 raw probe 已提交（计入 last_committed 但不计入 target 完成计数），
        # 第 2 次 commit 失败后库内仅保留该 1 次已提交事实，绝无未提交半成品。
        committed_rows = [p for p in store.load_task(sid).points if p.valid and p.complete]
        self.assertEqual(len(committed_rows), 1)
        self.assertEqual(snapshot_after.last_committed.point.frequency_ghz, 1.0)
        self.assertIsNone(uc.last_result)
        self.assertIsNone(uc.last_partial_result)
        self.assertEqual(uc.request.stage_result_repository.calls, [])
        # 写失败不调用 _record_failure -> 不写 _save_failure_diagnostics 部分 JSON、不标 failed/cancelled。
        self.assertEqual(uc.stage_recorder.partials, [])
        self.assertEqual(uc.stage_recorder.failed, [])
        self.assertEqual(uc.stage_recorder.cancelled, [])
        errors = sink.error_messages()
        self.assertGreaterEqual(len(errors), 1)
        for event in errors:
            _assert_no_save_success_wording(self, event.message)

    def test_amplifier_write_failure_cleans_up_and_preserves_error(self):
        from dataclasses import replace as dc_replace
        from application.dto import AmplifierCalibrationInputs, AmplifierMeasurementRequest
        from application.measurements.amplifier_scan_plan import planned_amplifier_grid
        from application.measurements.amplifier_test import AmplifierMeasurementUseCase
        from domain.measurement.values import Frequency
        from tests.contract_doubles import amplifier_inputs

        run_id = "20261226T150000Z_b7c8d9e0"
        inputs = amplifier_inputs(
            frequency_ghz=1.0,
            start_power_dbm=-20.0,
            stop_power_dbm=-10.0,
            step_db=2.0,
            compression_db=1.0,
            attenuator_db=0.0,
            max_input_power_dbm=50.0,
            supplies=(("PS1", "CH2"),),
            drain=("PS1", "CH2"),
        )
        inputs = dc_replace(
            inputs, frequencies=tuple(Frequency.from_ghz(f) for f in (1.0, 2.0, 3.0))
        )
        store = SqliteResumeStore.for_production(self.base / "amp_wf.sqlite3")
        sid = f"{run_id}:amplifier"
        grid = planned_amplifier_grid(inputs, sid)
        store.create_task(
            CreateResumeTaskRequest(
                identity=StageTaskIdentity.create(run_id, "amplifier"),
                grid=grid,
                created_at=CREATED_AT,
                frozen_documents=(
                    FrozenDocument(
                        stage_task_id=sid,
                        kind=FrozenDocumentKind.CONFIG,
                        schema_version="1.0",
                        body=b"{}",
                    ),
                ),
            )
        )
        loss_data = {
            "cable_losses": {
                f.key: {"cable1": 0.0, "cable2": 0.0, "cable3": 0.0, "cable4": 0.0}
                for f in inputs.frequencies
            }
        }

        class _AmpInstrument(_Instrument):
            def measure_power_with_average(self):
                self.read_count += 1
                self.measured_frequencies.append(self._freq)
                if self.read_count >= 4:
                    # 先让第 3 次读数正常返回，由 store.commit_point 控制第 3 点写库失败。
                    pass
                return self._power + 20.0

            def cleanup(self, *, power_cleanup=None, release_resources=True):
                self.rf_output_off()
                self.power_off_sequence()
                if release_resources:
                    self.close_all(close_rf=False)
                done = CleanupStepStatus.PERFORMED
                return CleanupRecord(done, done, done if release_resources else CleanupStepStatus.SKIPPED)

        instrument = _AmpInstrument()
        sink = _EventSink()
        token = CancellationToken()
        stage_saves: list = []
        injected = sqlite3.OperationalError("database is locked")
        commits = {"n": 0}
        real_commit = store.commit_point

        def fail_third_commit(*args, **kwargs):
            commits["n"] += 1
            if commits["n"] == 3:
                raise injected
            return real_commit(*args, **kwargs)

        cfg = {
            "test_frequencies": [f.ghz for f in inputs.frequencies],
            "attenuator": {"type": "0dB"},
            "signal_source": {"start_power": -20, "stop_power": -10, "step": 2},
            "compression_point": {"type": "1dB"},
            "driver_mode": {"enabled": False},
            "power_supply_assignment": {"dut_amplifier": {"supplies": {}}},
            "dut_config": {"max_input_power": 50},
        }
        req = AmplifierMeasurementRequest(
            configuration=cfg,
            context=SimpleNamespace(run_id=run_id),
            run_directory=self.base / "run_amp",
            measurement_port=instrument,
            inputs=inputs,
            calibration_inputs=AmplifierCalibrationInputs(loss_data=loss_data),
            stage_recorder=RecordingStageRecorder(run_id),
            safety_cleanup=instrument,
            cancellation_token=token,
            result_repository=SimpleNamespace(save=lambda r, **kw: r),
            input_reader=None,
            stage_result_repository=SimpleNamespace(
                save=lambda s, r: stage_saves.append((s, r))
            ),
            safety_options={"owns_measurement_port": True},
            event_sink=sink,
        )
        uc = AmplifierMeasurementUseCase(
            req,
            sleep_fn=lambda _: None,
            resume_store=store,
            stage_task_id=sid,
            grid=grid,
        )
        uc.archival_service = None

        with ResumeSessionOwnership(self.base).session(run_id, store) as lease:
            uc._lease = lease
            uc.interruption_coordinator.lease = lease
            uc._token = token
            uc.interruption_coordinator.token = token
            with patch.object(store, "commit_point", fail_third_commit):
                with self.assertRaises(sqlite3.OperationalError) as ctx:
                    uc.measure_all_frequencies()

            self.assertIs(ctx.exception, injected)
            self.assertTrue(token.is_cancelled)
            names = [row[0] for row in instrument.timeline]
            self.assertIn("power_off_sequence", names)
            self.assertIn("close_all", names)
            report = uc.last_stop_report
            self.assertIsNotNone(report)
            self.assertIs(report.interruption_kind, InterruptionKind.WRITE_FAILURE)
            self.assertFalse(report.partial_result_saved)
            self.assertFalse(report.formal_result_saved)
            self.assertFalse(report.save_confirmation_requested)
            _assert_report_matches_snapshot(self, report, store.read_progress(sid))
            self.assertEqual(stage_saves, [])
            self.assertIsNone(uc.last_result)
            self.assertEqual(uc.stage_recorder.partials, [])
            for event in sink.error_messages():
                _assert_no_save_success_wording(self, event.message)


class AbnormalExitLeaseReconciliationTests(_TempStoreMixin, unittest.TestCase):
    def test_crash_active_attempt_readonly_untouched_then_lease_reconciles_unknown(self):
        store = self._open_store()
        sid, _grid = _make_task(store, frequencies=FREQS_6)
        repo_root = str(Path(__file__).resolve().parents[1])

        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                _CRASH_CHILD_SCRIPT,
                repo_root,
                str(self.db_path),
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(
            proc.returncode,
            17,
            f"子进程应以 os._exit(17) 终止，实际 {proc.returncode}\n{proc.stdout}\n{proc.stderr}",
        )

        def snapshot_files():
            result = {}
            for candidate in (self.db_path, Path(f"{self.db_path}-wal")):
                if candidate.exists():
                    data = candidate.read_bytes()
                    result[candidate.name] = hashlib.sha256(data).hexdigest()
            return result

        before_ro_bytes = snapshot_files()

        # 只读浏览不得改写尝试行、中断记录或进度事实（WAL 文件在只读连接关闭后
        # 由 SQLite 自身回收属正常机制，改由前后只读加载到的完整领域对象逐字段比对）。
        for cycle in range(3):
            ro_store = SqliteResumeStore(
                self.db_path, read_only=True, create_schema=False
            )
            discovery = ResumeDiscoveryService(ro_store)
            listed = discovery.list_incomplete_tasks()
            self.assertEqual([item.stage_task_id for item in listed], [sid])
            self.assertIs(listed[0].resume_state, ResumeLifecycleState.MEASURING)
            detail = discovery.load_task(sid)
            self.assertTrue(detail.read_only_view)
            self.assertEqual(len(detail.attempts), 1)
            self.assertIs(detail.attempts[0].outcome, AttemptOutcome.ACTIVE)
            self.assertIsNone(detail.attempts[0].ended_at)
            self.assertIsNone(detail.attempts[0].interruption)
            self.assertEqual(detail.recoveries, ())
            progress_ro = discovery.read_progress(sid)
            self.assertEqual(progress_ro.committed_valid_points, 3)
            self.assertIsNotNone(progress_ro.last_committed)
            self.assertEqual(progress_ro.last_committed.point.frequency_ghz, FREQS_6[2])
            if cycle == 0:
                baseline_detail = detail
                baseline_progress = progress_ro
            else:
                self.assertEqual(detail.attempts, baseline_detail.attempts)
                self.assertEqual(detail.points, baseline_detail.points)
                self.assertEqual(progress_ro, baseline_progress)

        ro_check = SqliteResumeStore(self.db_path, read_only=True, create_schema=False)
        self.assertEqual(
            hashlib.sha256(self.db_path.read_bytes()).hexdigest(),
            before_ro_bytes[self.db_path.name],
            "只读连接不得写入 SQLite 主数据库文件",
        )
        self.assertEqual(ro_check.load_task(sid).attempts, baseline_detail.attempts)
        del ro_check

        # 2) 无有效租约凭证调用内部重整接口：拒绝并抛 ResumeOwnershipError，不改写 ACTIVE。
        rw_store = self._open_store()
        coordinator_no_lease = MeasurementInterruptionCoordinator(
            run_id=RUN_ID,
            stage="cable_loss",
            stage_task_id=sid,
            store=rw_store,
        )
        with self.assertRaises(ResumeOwnershipError):
            coordinator_no_lease.reconcile_unclosed_attempts()
        self.assertIs(
            rw_store.load_task(sid).attempts[0].outcome, AttemptOutcome.ACTIVE
        )

        # 3) 新所有者取得 S1.4b 测量租约后才完成内部重整：判异常中断且时间/原因未知。
        with ResumeSessionOwnership(self.base).session(RUN_ID, rw_store) as lease:
            self.assertTrue(lease.held)
            self.assertEqual(len(lease.reconciled_attempts), 1)
            coordinator = MeasurementInterruptionCoordinator(
                run_id=RUN_ID,
                stage="cable_loss",
                stage_task_id=sid,
                store=rw_store,
                lease=lease,
            )
            # 再次显式触发协调器重整方法：已关闭后幂等返回空集合，不新增重复记录。
            self.assertEqual(coordinator.reconcile_unclosed_attempts(lease=lease), ())

            detail_after = rw_store.load_task(sid)
            self.assertEqual(len(detail_after.attempts), 1)
            attempt = detail_after.attempts[0]
            self.assertIs(attempt.outcome, AttemptOutcome.INTERRUPTED)
            interruption = attempt.interruption
            self.assertIsNotNone(interruption)
            self.assertIsNone(interruption.kind)
            self.assertFalse(interruption.time_known)
            self.assertFalse(interruption.reason_known)
            self.assertIsNone(interruption.interrupted_at)
            self.assertIsNone(attempt.ended_at)
            self.assertTrue(interruption.abnormal)
            self.assertEqual(interruption.recovery_position, progress_ro.last_committed)

            progress_after = rw_store.read_progress(sid)
            self.assertEqual(progress_after, progress_ro)
            self.assertEqual(len(detail_after.points), len(detail.points))

            report = coordinator.build_unknown_exit_report(
                stage_task_id=sid,
                store=rw_store,
                attempt=attempt,
            )
            self.assertIsNone(report.interruption_kind)
            self.assertFalse(report.time_known)
            self.assertFalse(report.reason_known)
            self.assertIsNone(report.ended_at)
            self.assertTrue(report.abnormal)
            _assert_report_matches_snapshot(self, report, progress_ro)

        # 4) 库内 `RunStatus.INTERRUPTED` 或 manifest 状态本身不被用来推断尝试异常：
        # 新取得的租约不会重复改写已关闭的历史尝试。
        with ResumeSessionOwnership(self.base).session(RUN_ID, rw_store) as lease2:
            self.assertEqual(lease2.reconciled_attempts, ())
        self.assertEqual(len(rw_store.load_task(sid).attempts), 1)


if __name__ == "__main__":
    unittest.main()
