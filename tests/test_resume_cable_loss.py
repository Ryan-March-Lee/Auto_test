"""S2.2 线损逐路径逐频点接入、跨重启续测、接线确认与安全/幂等边界测试。

离线仿真仪器 + 真实 ``SqliteResumeStore``（S1.3 定案 WAL/FULL 生产策略），全部临时库
放在 ``tempfile.TemporaryDirectory()`` 下；不访问真实硬件，不触发断电测试，也不替代
正式验收命令。
"""

from __future__ import annotations

import math
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from application.dto import CableLossMeasurementRequest
from application.dto.measurement_events import (
    MessageEvent,
    ProgressEvent,
    RealtimeDataEvent,
)
from application.dto.resume import (
    CreateResumeTaskRequest,
    DeliveryTransitionRequest,
    FrozenDocument,
    FrozenDocumentKind,
)
from application.errors import MeasurementError
from application.measurements.cable_loss import CableLossUseCase
from application.measurements.cable_loss_service import (
    CABLE_LOSS_GAIN_TOLERANCE_DB,
    CABLE_LOSS_MAX_LOSS_DB,
    CableLossService,
)
from application.ports.cancellation import MeasurementCancelled
from application.ports.resume_store import ResumeStoreError
from application.ports.stage_result_repository import (
    MeasurementStage,
    StageResultReference,
)
from application.resume.checkpoint import PointCommitAdapter
from domain.measurement.calculations import calculate_cable_losses
from domain.measurement.values import Decibels
from domain.resume.models import (
    DeliveryFacts,
    ProtectionRecord,
    StageTaskIdentity,
    TaskDeliveryStatus,
    build_stage_task_id,
    determine_resume_start,
    evaluate_measurement_completion,
)
from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore
from tests.contract_doubles import RecordingStageRecorder
from tests.fakes import RecordingSafetyCleanup


RUN_ID = "20261225T010203Z_abcd1234"
OTHER_RUN_ID = "20261225T020304Z_beef5678"
CREATED_AT = "2026-12-25T01:02:03Z"
FREQS_12 = tuple(round(1.0 + 0.5 * i, 3) for i in range(12))
FREQS_5 = tuple(round(1.0 + 0.25 * i, 3) for i in range(5))


class _RecordingInstrument:
    """可编排读数、记录全部硬件动作并兼任安全清理端口的仿真仪器。"""

    signal_gen = object()

    def __init__(self, readings=None, *, default_dbm: float = -4.0):
        self.operations: list[tuple] = []
        self.measured_frequencies: list[float] = []
        self.readings = list(readings) if readings is not None else []
        self.default_dbm = default_dbm
        self._current_frequency = 0.0
        self.close_calls = 0
        self.rf_on_count = 0
        self.rf_off_count = 0

    def set_power(self, power):
        self.operations.append(("set_power", power))

    def set_frequency(self, frequency):
        self._current_frequency = float(frequency)
        self.operations.append(("set_frequency", frequency))

    def set_center_frequency(self, frequency):
        self._current_frequency = float(frequency)
        self.operations.append(("set_center_frequency", frequency))

    def set_span(self, span):
        self.operations.append(("set_span", span))

    def rf_output_on(self):
        self.rf_on_count += 1
        self.operations.append(("rf_output_on",))

    def rf_output_off(self):
        self.rf_off_count += 1
        self.operations.append(("rf_output_off",))

    def measure_power_with_average(self):
        self.measured_frequencies.append(self._current_frequency)
        self.operations.append(("measure_power", self._current_frequency))
        value = self.readings.pop(0) if self.readings else self.default_dbm
        if isinstance(value, BaseException):
            raise value
        return value

    def close_all(self, close_rf=False):
        self.close_calls += 1
        self.operations.append(("close_all", close_rf))
        return []

    def cleanup(self, *, power_cleanup=None, release_resources=True):
        from application.ports.measurement_session import (
            CleanupRecord,
            CleanupStepStatus,
        )

        self.operations.append(("cleanup", release_resources))
        if power_cleanup is not None:
            power_cleanup()
        status = CleanupStepStatus.PERFORMED
        resources = status if release_resources else CleanupStepStatus.SKIPPED
        return CleanupRecord(status, status, resources)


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

    def clear(self):
        self.events.clear()


class _StageResultRepositorySpy:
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


class _ServiceResultSaver:
    def __init__(self):
        self.calls: list = []

    def __call__(self, result):
        self.calls.append(result)
        return result


def _make_task(
    store: SqliteResumeStore,
    *,
    run_id: str = RUN_ID,
    frequencies=FREQS_12,
    paths=("path1", "path2"),
):
    from domain.resume.models import PlannedMeasurementGrid

    identity = StageTaskIdentity.create(run_id, "cable_loss")
    grid = PlannedMeasurementGrid(
        stage_task_id=identity.stage_task_id,
        stage="cable_loss",
        frequencies=tuple(float(f) for f in frequencies),
        paths=tuple(paths),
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
                    body=b'{"stage": "cable_loss"}',
                ),
            ),
        )
    )
    return identity.stage_task_id, grid


def _service_config(frequencies, *, driver_enabled=False):
    return {
        "test_frequencies": [float(f) for f in frequencies],
        "driver_enabled": driver_enabled,
    }


def _build_service(
    store,
    sid,
    grid,
    instrument,
    *,
    use_adapter: bool = True,
    event_sink=None,
    token=None,
    result_saver=None,
    safety_cleanup=None,
    driver_enabled: bool = False,
    **overrides,
):
    adapter = None
    if use_adapter:
        adapter = PointCommitAdapter(
            store,
            stage_task_id=sid,
            event_sink=event_sink,
        )
        overrides.setdefault("checkpoint", adapter)
    kwargs = dict(
        run_id=RUN_ID,
        safety_cleanup=safety_cleanup if safety_cleanup is not None else instrument,
        event_sink=event_sink,
        cancellation_token=token,
        settle_delay_s=0.0,
        sleep_fn=lambda _: None,
        stage_task_id=sid,
        resume_store=store,
        grid=grid,
    )
    kwargs.update(overrides)
    if result_saver is not None:
        kwargs["result_repository"] = result_saver
    if token is None:
        kwargs.pop("cancellation_token")
    service = CableLossService(
        _service_config(grid.frequencies, driver_enabled=driver_enabled),
        instrument,
        **kwargs,
    )
    return service, adapter


def _build_use_case(
    store,
    sid,
    grid,
    instrument,
    *,
    run_id: str = RUN_ID,
    recorder=None,
    stage_repo=None,
    token=None,
    event_sink=None,
    safety_cleanup=None,
    use_adapter: bool = False,
):
    from application.ports.cancellation import CancellationToken

    adapter = (
        PointCommitAdapter(store, stage_task_id=sid, event_sink=event_sink)
        if use_adapter
        else None
    )
    token = token or CancellationToken()
    recorder = recorder or RecordingStageRecorder(run_id)
    stage_repo = stage_repo or _StageResultRepositorySpy()
    request = CableLossMeasurementRequest(
        configuration=_service_config(grid.frequencies),
        context=SimpleNamespace(run_id=run_id),
        run_directory=Path("unused-run-dir"),
        measurement_port=instrument,
        stage_recorder=recorder,
        safety_cleanup=safety_cleanup if safety_cleanup is not None else instrument,
        event_sink=event_sink,
        cancellation_token=token,
        result_repository=_StageResultRepositorySpy(),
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
    )
    return use_case, recorder, stage_repo, token


def _target_points(store, sid, *, path=None, scan_round=None):
    points = [
        p
        for p in store.load_task(sid).points
        if p.point.kind == "target" and p.valid and p.complete
    ]
    if path is not None:
        points = [p for p in points if p.point.path == path]
    if scan_round is not None:
        points = [p for p in points if p.point.scan_round == scan_round]
    return points


class _TempStoreMixin:
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = Path(self._tmp.name) / "resume.sqlite3"

    def _open_store(self, *, read_only: bool = False) -> SqliteResumeStore:
        return SqliteResumeStore.for_production(
            self.db_path, read_only=read_only, create_schema=not read_only
        )

    def _build_seed_service(self, store, sid, grid):
        service, _ = _build_service(
            store, sid, grid, _RecordingInstrument(), use_adapter=True
        )
        return service


class CableLossReviewCriterionTests(_TempStoreMixin, unittest.TestCase):
    """计划 S2.2 第 325 行五条审查判据逐条场景对照。"""

    def test_criterion1_path1_fifth_point_interruption_resume_from_sixth(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=FREQS_12)
        sink = _EventSink()

        # 路径 1 第 5 频点提交成功后立刻收到停止请求（相邻两提交之间中断）。
        stop_token_holder = {}

        def on_event(event, _sink):
            if (
                isinstance(event, ProgressEvent)
                and len(_sink.of_type(ProgressEvent)) == 5
            ):
                stop_token_holder["token"].request_stop(reason="用户停止")

        sink.on_event = on_event
        instrument1 = _RecordingInstrument(default_dbm=-6.0)
        service1, _ = _build_service(
            store, sid, grid, instrument1, use_adapter=True, event_sink=sink
        )
        stop_token_holder["token"] = service1.cancellation_token

        with self.assertRaises(MeasurementCancelled):
            service1.run(path2_confirmed=False)
        self.assertIsNotNone(service1.last_cleanup_record)
        self.assertTrue(service1.last_cleanup_record.succeeded)
        self.assertEqual(instrument1.measured_frequencies, list(FREQS_12[:5]))

        # 关闭/抛弃旧实例，重开新 store（含真只读 store）查看持久事实。
        reopened = self._open_store()
        readonly_store = self._open_store(read_only=True)
        detail_ro = readonly_store.load_task(sid)
        p1_ro = [p for p in detail_ro.points if p.point.path == "path1"]
        self.assertEqual(len(p1_ro), 5, "重开必须可见 5 个路径 1 点")
        self.assertTrue(all(p.point.path == "path1" for p in detail_ro.points))
        for point, freq in zip(p1_ro, FREQS_12[:5]):
            self.assertEqual(point.point.frequency_ghz, freq)
            self.assertTrue(math.isfinite(point.values["loss_db"]))
            self.assertAlmostEqual(point.values["loss_db"], 6.0)

        progress_ro = readonly_store.read_progress(sid)
        self.assertEqual(progress_ro.committed_valid_points, 5)
        self.assertEqual(progress_ro.planned_points_total, 24)
        self.assertEqual(progress_ro.markers.completed_frequencies, (), "无整频点完成标记")
        self.assertFalse(
            any(progress_ro.markers.is_frequency_completed(f) for f in FREQS_12)
        )
        self.assertEqual(progress_ro.markers.completed_paths, (), "路径 1 未全完不得标完成")
        self.assertFalse(progress_ro.markers.is_grid_complete(grid))
        self.assertEqual(
            readonly_store.read_summary(sid).delivery_status,
            TaskDeliveryStatus.MEASURING,
        )
        with self.assertRaises(ResumeStoreError):
            readonly_store.read_formal_result_round(sid)

        # 正式续测起点由库内持久 markers 精确算出路径 1 第 6 频点。
        start = determine_resume_start(
            sid,
            grid,
            progress_ro.markers,
            next_scan_round=progress_ro.scan_round,
        )
        self.assertIsNotNone(start)
        self.assertEqual(start.path, "path1")
        self.assertEqual(start.frequency_ghz, FREQS_12[5])

        # 重开加载查看不触发任何仪器动作，也不产生任何写。
        instrument_ro = _RecordingInstrument()
        service_ro, _ = _build_service(
            readonly_store,
            sid,
            grid,
            instrument_ro,
            use_adapter=False,
        )
        state_ro = service_ro.resume_state()
        self.assertEqual(state_ro.pending_path, "path1")
        self.assertEqual(state_ro.next_frequency_ghz, FREQS_12[5])
        self.assertEqual(len(state_ro.path1_losses), 5)
        self.assertAlmostEqual(state_ro.progress_fraction, 5 / 24)
        self.assertEqual(instrument_ro.operations, [])

        # 新实例确认路径 1 接线继续：只测第 6 至第 12 频点，绝不重测前 5 点，不碰路径 2。
        instrument2 = _RecordingInstrument(default_dbm=-7.0)
        saver2 = _ServiceResultSaver()
        service2, _ = _build_service(
            reopened,
            sid,
            grid,
            instrument2,
            use_adapter=True,
            result_saver=saver2,
        )
        out = service2.run(confirmed_path="path1")
        self.assertEqual(out.get("status"), "waiting")
        self.assertEqual(instrument2.measured_frequencies, list(FREQS_12[5:]))
        self.assertEqual(len(instrument2.measured_frequencies), 7)
        self.assertEqual(saver2.calls, [], "路径 2 未完成不得保存正式结果")
        self.assertEqual(len(_target_points(reopened, sid, path="path1")), 12)
        self.assertEqual(_target_points(reopened, sid, path="path2"), [])
        progress_mid = reopened.read_progress(sid)
        self.assertEqual(progress_mid.committed_valid_points, 12)
        self.assertEqual(progress_mid.markers.completed_paths, ("path1",))
        self.assertEqual(progress_mid.markers.completed_frequencies, ())
        self.assertFalse(progress_mid.markers.is_grid_complete(grid))
        self.assertEqual(
            reopened.read_summary(sid).delivery_status, TaskDeliveryStatus.MEASURING
        )

    def test_criterion2_spec_scenario2_path2_eighth_resume_from_ninth(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=FREQS_12)

        # 尝试 1：完整测完路径 1，确认路径 2 后测到第 8 个频点中断。
        sink1 = _EventSink()
        holder = {}

        def on_event(event, _sink):
            if (
                isinstance(event, ProgressEvent)
                and len(_sink.of_type(ProgressEvent)) == 20
            ):
                holder["token"].request_stop(reason="路径2中途停止")

        sink1.on_event = on_event
        instrument1 = _RecordingInstrument(default_dbm=-4.0)
        service1, _ = _build_service(
            store, sid, grid, instrument1, use_adapter=True, event_sink=sink1
        )
        holder["token"] = service1.cancellation_token

        waiting = service1.run(path2_confirmed=False)
        self.assertEqual(waiting["status"], "waiting")
        self.assertEqual(instrument1.measured_frequencies, list(FREQS_12))
        self.assertEqual(len(service1.partial_payload()["cable_losses"]), 0)

        with self.assertRaises(MeasurementCancelled):
            service1.run(path2_confirmed=True)
        self.assertEqual(len(_target_points(store, sid, path="path1")), 12)
        self.assertEqual(len(_target_points(store, sid, path="path2")), 8)
        self.assertEqual(store.read_progress(sid).committed_valid_points, 20)

        # 尝试 2（跨重启）：新 store、新 service；路径 2 确认状态属于尝试状态，不自动跳过。
        reopened = self._open_store()
        ro = self._open_store(read_only=True)
        self.assertEqual(len(_target_points(ro, sid)), 20)
        self.assertEqual(len(_target_points(ro, sid, path="path1")), 12)
        self.assertEqual(len(_target_points(ro, sid, path="path2")), 8)
        progress_ro = ro.read_progress(sid)
        self.assertEqual(progress_ro.committed_valid_points, 20)
        self.assertEqual(progress_ro.planned_points_total, 24)
        self.assertEqual(progress_ro.markers.completed_frequencies, ())
        self.assertFalse(progress_ro.markers.is_grid_complete(grid))
        self.assertEqual(
            ro.read_summary(sid).delivery_status, TaskDeliveryStatus.MEASURING
        )

        instrument2 = _RecordingInstrument(default_dbm=-2.0)
        saver2 = _ServiceResultSaver()
        service2, _ = _build_service(
            reopened,
            sid,
            grid,
            instrument2,
            use_adapter=True,
            result_saver=saver2,
        )
        state2 = service2.resume_state()
        self.assertFalse(
            state2.attempt_path2_confirmed, "重启后不得自动继承上次尝试的路径 2 接线确认"
        )
        self.assertEqual(state2.pending_path, "path2")
        self.assertEqual(state2.next_frequency_ghz, FREQS_12[8])

        # 未重新确认路径 2 就调用 run：不得测路径 2，不得测路径 1，不产生正式结果。
        out_unconfirmed = service2.run()
        self.assertEqual(out_unconfirmed["status"], "waiting")
        self.assertEqual(instrument2.operations, [], "未确认接线前仪器调用记录必须为 0")
        self.assertEqual(saver2.calls, [])

        # 显式确认错路径（当前待测 path2 却确认 path1）：拒绝且仪器调用 0。
        with self.assertRaises((MeasurementError, ValueError)):
            service2.run(confirmed_path="path1")
        self.assertEqual(instrument2.operations, [])
        self.assertEqual(len(_target_points(reopened, sid)), 20)

        # 确认路径 2 接线后从第 9 频点继续，不重测路径 1，也不重测路径 2 前 8 点。
        result = service2.run(confirmed_path="path2")
        self.assertIn("cable_losses", result)
        self.assertEqual(instrument2.measured_frequencies, list(FREQS_12[8:]))
        self.assertEqual(len(instrument2.measured_frequencies), 4)
        self.assertEqual(len(result["cable_losses"]), 12)

        progress_done = reopened.read_progress(sid)
        self.assertEqual(progress_done.committed_valid_points, 24)
        self.assertEqual(progress_done.planned_points_total, 24)
        self.assertTrue(progress_done.markers.is_grid_complete(grid))
        formal_round = reopened.read_formal_result_round(sid)
        self.assertEqual(formal_round.scan_round, progress_done.scan_round)
        self.assertIsNotNone(formal_round.ended_at)
        self.assertIs(
            reopened.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH
        )
        self.assertEqual(len(saver2.calls), 1, "完整两路径结果只保存一次")

        # 公式核对：路径 1 全部为尝试 1 的 -4 dBm（loss1=4 dB，绝不重测）；
        # 路径 2 前 8 点是尝试 1 的 -4 dBm（loss2=4 dB），后 4 点是本次 -2 dBm（loss2=2 dB）。
        early_expected = calculate_cable_losses(
            Decibels(4.0), Decibels(4.0), driver_enabled=False
        ).to_mapping()
        for f in FREQS_12[:8]:
            self.assertEqual(result["cable_losses"][str(f)], early_expected)
        last_expected = calculate_cable_losses(
            Decibels(4.0), Decibels(2.0), driver_enabled=False
        ).to_mapping()
        for f in FREQS_12[8:]:
            self.assertEqual(result["cable_losses"][str(f)], last_expected)

    def test_criterion3_same_path_frequency_retry_counts_once(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=(1.0, 2.0, 3.0))
        sink = _EventSink()
        instrument = _RecordingInstrument()
        service, adapter = _build_service(
            store, sid, grid, instrument, use_adapter=True, event_sink=sink
        )

        first = service.commit_path_point("path1", 1.0, 3.5)
        self.assertIsNotNone(first)
        self.assertTrue(first.accepted)
        self.assertFalse(first.idempotent_duplicate)
        second = service.commit_path_point("path1", 1.0, 3.5)
        self.assertIsNotNone(second)
        self.assertFalse(second.accepted)
        self.assertTrue(second.idempotent_duplicate)

        self.assertEqual(len(_target_points(store, sid)), 1)
        self.assertEqual(store.read_progress(sid).committed_valid_points, 1)
        self.assertEqual(
            store.read_progress(sid).markers.completed_path_frequencies,
            (("path1", 1.0),),
        )
        self.assertEqual(store.read_progress(sid).markers.completed_frequencies, ())
        # 重试不得重复发布实时/进度事件。
        self.assertEqual(len(sink.of_type(RealtimeDataEvent)), 1)
        self.assertEqual(len(sink.of_type(ProgressEvent)), 1)

        # 直接经固定 stage_task_id 适配器重试同逻辑点同样只计一次。
        third = service.checkpoint.commit_point(
            service._build_committed_point("path1", 1.0, 3.5, path2_confirmed=False),
            markers=service._build_markers({("path1", 1.0)}, 1),
            scan_round=service._current_scan_round(1, completed=False),
            publish_realtime=False,
            publish_progress=False,
        )
        self.assertTrue(third.idempotent_duplicate)
        self.assertEqual(len(_target_points(store, sid)), 1)
        self.assertEqual(store.read_progress(sid).committed_valid_points, 1)
        self.assertIs(adapter, service.checkpoint)

    def test_criterion4_out_of_bounds_and_non_finite_readings_never_commit(self):
        bad_readings = (
            -CABLE_LOSS_MAX_LOSS_DB - 0.5,  # -80.5 dBm -> 80.5 dB 损耗，低于下限
            -100.0,
            CABLE_LOSS_GAIN_TOLERANCE_DB + 0.5,  # +1.5 dBm -> 负损耗超容差
            3.0,
            float("nan"),
            float("inf"),
            float("-inf"),
        )
        for bad in bad_readings:
            with self.subTest(reading=bad):
                db = Path(self._tmp.name) / f"bad-{abs(hash(str(bad)))}.sqlite3"
                store = SqliteResumeStore.for_production(db)
                sid, grid = _make_task(store, frequencies=(1.0, 2.0, 3.0))
                sink = _EventSink()
                instrument = _RecordingInstrument(readings=[bad])
                service, _ = _build_service(
                    store,
                    sid,
                    grid,
                    instrument,
                    use_adapter=True,
                    event_sink=sink,
                )
                with self.assertRaises(MeasurementError):
                    service.run(path2_confirmed=False)

                self.assertEqual(store.load_task(sid).points, (), "越界读数不得写入点表")
                progress = store.read_progress(sid)
                self.assertEqual(progress.committed_valid_points, 0)
                self.assertEqual(progress.markers.completed_path_frequencies, ())
                self.assertEqual(progress.markers.completed_frequencies, ())
                self.assertEqual(progress.markers.completed_paths, ())
                self.assertEqual(sink.of_type(RealtimeDataEvent), [])
                self.assertEqual(sink.of_type(ProgressEvent), [])
                self.assertIn(("rf_output_off",), instrument.operations)
                self.assertIsNotNone(service.last_cleanup_record)
                self.assertTrue(service.last_cleanup_record.succeeded)
                self.assertIs(
                    store.read_summary(sid).delivery_status, TaskDeliveryStatus.MEASURING
                )

        # 精确边界 -80.0 dBm 与 +1.0 dBm 合法，可正常提交。
        boundary_store = SqliteResumeStore.for_production(
            Path(self._tmp.name) / "boundary.sqlite3"
        )
        sid_b, grid_b = _make_task(boundary_store, frequencies=(1.0, 2.0))
        service_b, _ = _build_service(
            boundary_store,
            sid_b,
            grid_b,
            _RecordingInstrument(readings=[-80.0, 1.0, -80.0, 1.0]),
            use_adapter=True,
        )
        result_b = service_b.run()
        self.assertEqual(len(_target_points(boundary_store, sid_b)), 4)
        self.assertIn("cable_losses", result_b)
        self.assertAlmostEqual(service_b.path1_losses[1.0], 80.0)
        self.assertAlmostEqual(service_b.path1_losses[2.0], -1.0)

    def test_criterion4_out_of_bounds_mid_run_keeps_prior_points_and_resumes(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=(1.0, 2.0, 3.0, 4.0))
        # 前两个频点有效，第 3 个频点读到噪声地板 -85 dBm 越界。
        instrument = _RecordingInstrument(readings=[-5.0, -6.0, -85.0])
        service1, _ = _build_service(store, sid, grid, instrument, use_adapter=True)
        with self.assertRaises(MeasurementError):
            service1.run(path2_confirmed=False)

        self.assertEqual(len(_target_points(store, sid, path="path1")), 2)
        self.assertEqual(store.read_progress(sid).committed_valid_points, 2)
        self.assertEqual(
            {p.point.frequency_ghz for p in _target_points(store, sid)},
            {1.0, 2.0},
        )

        # 跨重启从第 3 个（第 1 个未完成）频点继续，前 2 个不重测。
        reopened = self._open_store()
        instrument2 = _RecordingInstrument(default_dbm=-7.0)
        service2, _ = _build_service(
            reopened, sid, grid, instrument2, use_adapter=True
        )
        out = service2.run(path2_confirmed=False)
        self.assertEqual(out["status"], "waiting")
        self.assertEqual(instrument2.measured_frequencies, [3.0, 4.0])
        self.assertEqual(len(_target_points(reopened, sid, path="path1")), 4)

    def test_criterion5_only_complete_two_paths_generate_formal_result(self):
        for driver_enabled in (True, False):
            with self.subTest(driver_enabled=driver_enabled):
                store = SqliteResumeStore.for_production(
                    Path(self._tmp.name) / f"c5-{driver_enabled}.sqlite3"
                )
                sid, grid = _make_task(store, frequencies=FREQS_5)
                result_saver = _ServiceResultSaver()

                # 1) 路径 1 测到第 3 个频点（未全）：不产生正式结果，不能发布/不能选正式轮次。
                s1, _ = _build_service(
                    store,
                    sid,
                    grid,
                    _RecordingInstrument(default_dbm=-4.0),
                    use_adapter=True,
                    result_saver=result_saver,
                    driver_enabled=driver_enabled,
                )
                for i, f in enumerate(FREQS_5[:3]):
                    s1.commit_path_point("path1", f, 4.0, path2_confirmed=False)
                    self.assertEqual(
                        store.read_progress(sid).committed_valid_points, i + 1
                    )
                self.assertEqual(result_saver.calls, [])
                self.assertEqual(
                    s1.partial_payload()["cable_losses"], {}, "单路径频点不构成正式线缆损耗"
                )
                with self.assertRaises(ResumeStoreError):
                    store.read_formal_result_round(sid)
                decision = store.transition_delivery_status(
                    DeliveryTransitionRequest(
                        stage_task_id=sid,
                        expected_current=TaskDeliveryStatus.MEASURING,
                        target=TaskDeliveryStatus.PENDING_PUBLISH,
                        facts=DeliveryFacts(
                            valid_points_complete=True,
                            grid_complete=True,
                            complete_valid_round_exists=True,
                            protection_cleared=True,
                        ),
                    )
                )
                self.assertFalse(decision.allowed, "伪造 facts 也不能越过库内完成守卫")

                # 2) 路径 1 全完、路径 2 部分：仍不产生正式结果，进度按路径点计 7/10。
                for f in FREQS_5[3:]:
                    s1.commit_path_point("path1", f, 4.0, path2_confirmed=False)
                for f in FREQS_5[:2]:
                    s1.commit_path_point("path2", f, 6.0, path2_confirmed=True)
                self.assertEqual(store.read_progress(sid).committed_valid_points, 7)
                self.assertEqual(
                    store.read_summary(sid).delivery_status, TaskDeliveryStatus.MEASURING
                )
                self.assertFalse(s1.resume_state().measurement_complete)
                self.assertEqual(result_saver.calls, [])
                partial_doc = s1.partial_payload()["cable_losses"]
                self.assertEqual(set(partial_doc), {"1.0", "1.25"}, "部分载荷只含双路径齐的频点")
                with self.assertRaises(ResumeStoreError):
                    store.read_formal_result_round(sid)

                # 3) 跨重启补齐路径 2 剩余 3 点：全部完成才生成完整两路径正式结果。
                reopened = SqliteResumeStore.for_production(
                    Path(self._tmp.name) / f"c5-{driver_enabled}.sqlite3"
                )
                saver2 = _ServiceResultSaver()
                s2, _ = _build_service(
                    reopened,
                    sid,
                    grid,
                    _RecordingInstrument(default_dbm=-6.0),
                    use_adapter=True,
                    result_saver=saver2,
                    driver_enabled=driver_enabled,
                )
                result = s2.run(path2_confirmed=True)
                self.assertEqual(result_saver.calls, [], "仅注入新实例仓储时不重复写旧实例")
                self.assertEqual(len(saver2.calls), 1)
                self.assertEqual(len(result["cable_losses"]), 5)
                expected0 = calculate_cable_losses(
                    Decibels(4.0), Decibels(6.0), driver_enabled=driver_enabled
                ).to_mapping()
                self.assertEqual(result["cable_losses"]["1.0"], expected0)
                self.assertIs(
                    reopened.read_summary(sid).delivery_status,
                    TaskDeliveryStatus.PENDING_PUBLISH,
                )
                assessment = evaluate_measurement_completion(
                    markers=reopened.read_progress(sid).markers,
                    grid=grid,
                    progress=reopened.read_progress(sid),
                    rounds=reopened.load_task(sid).rounds,
                    protection=reopened.read_summary(sid).protection,
                )
                self.assertTrue(assessment.measurement_complete)

                # 4) 已完成的任务再次触发 run：零仪器动作、零重复保存、仍返回完整结果。
                instr_again = _RecordingInstrument()
                s3, _ = _build_service(
                    reopened,
                    sid,
                    grid,
                    instr_again,
                    use_adapter=True,
                    result_saver=_ServiceResultSaver(),
                    driver_enabled=driver_enabled,
                )
                result_again = s3.run()
                self.assertIn("cable_losses", result_again)
                self.assertEqual(len(result_again["cable_losses"]), 5)
                self.assertEqual(instr_again.operations, [])


class CableLossResumeSafetyAndBoundaryTests(_TempStoreMixin, unittest.TestCase):
    """接线确认一致性、存储失败回滚/报警/清理、只读隔离、兄弟阶段隔离。"""

    def test_explicit_wiring_mismatch_and_unconfirmed_path1_refuse_before_instrument(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=FREQS_5)
        seed = self._build_seed_service(store, sid, grid)
        for f in FREQS_5[:2]:
            seed.commit_path_point("path1", f, 3.0)

        # 待测是 path1，确认接线却是 path2 -> 拒绝，零仪器调用，库零变化。
        instrument1 = _RecordingInstrument()
        s1, _ = _build_service(store, sid, grid, instrument1, use_adapter=True)
        with self.assertRaises(MeasurementError):
            s1.run(confirmed_path="path2")
        self.assertEqual(instrument1.operations, [])
        self.assertEqual(len(_target_points(store, sid)), 2)

        # 重启后路径 1 部分完成且完全未给任何确认 -> 拒绝自动续测，零仪器调用。
        instrument2 = _RecordingInstrument()
        s2, _ = _build_service(store, sid, grid, instrument2, use_adapter=True)
        with self.assertRaises(MeasurementError):
            s2.run()
        self.assertEqual(instrument2.operations, [])
        self.assertEqual(len(_target_points(store, sid)), 2)

        # 路径 1 已全完、路径 2 测了 1 点：确认 path1 接线与待测 path2 冲突 -> 拒绝。
        for f in FREQS_5[2:]:
            seed.commit_path_point("path1", f, 3.0)
        seed.commit_path_point("path2", FREQS_5[0], 4.0, path2_confirmed=True)
        instrument3 = _RecordingInstrument()
        s3, _ = _build_service(store, sid, grid, instrument3, use_adapter=True)
        with self.assertRaises(MeasurementError):
            s3.run(confirmed_path="path1")
        self.assertEqual(instrument3.operations, [])
        # 确认 path2 从 path2 第 2 个频点继续，不重测 path1 和 path2 第 1 点。
        s3.run(confirmed_path="path2")
        self.assertEqual(instrument3.measured_frequencies, list(FREQS_5[1:]))
        self.assertEqual(len(_target_points(store, sid, path="path1")), 5)
        self.assertEqual(len(_target_points(store, sid, path="path2")), 5)

    def test_confirm_wiring_method_marks_current_attempt_only(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=(1.0, 2.0))
        seed = self._build_seed_service(store, sid, grid)
        for f in (1.0, 2.0):
            seed.commit_path_point("path1", f, 2.0)
        seed.commit_path_point("path2", 1.0, 3.0, path2_confirmed=True)

        reopened = self._open_store()
        # 显式 confirm_wiring("path2") 属于当前尝试状态，随后 run() 走 path2 第 2 点。
        instr_a = _RecordingInstrument(default_dbm=-8.0)
        sa, _ = _build_service(reopened, sid, grid, instr_a, use_adapter=True)
        self.assertFalse(sa.resume_state().attempt_path2_confirmed)
        sa.confirm_wiring("path2")
        self.assertTrue(sa.resume_state().attempt_path2_confirmed)
        res_a = sa.run()
        self.assertIn("cable_losses", res_a)
        self.assertEqual(instr_a.measured_frequencies, [2.0])

    def test_use_case_prevalidation_keeps_state_clean_and_resume_completes(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=FREQS_12)
        seed = self._build_seed_service(store, sid, grid)
        for f in FREQS_12[:5]:
            seed.commit_path_point("path1", f, 5.0)

        reopened = self._open_store()
        instrument = _RecordingInstrument(default_dbm=-5.0)
        uc, recorder, stage_repo, _ = _build_use_case(
            reopened, sid, grid, instrument
        )

        # 错路径确认在阶段开始前拒绝：不记 stage start、不改终态、零仪器调用，随后可纠正继续。
        with self.assertRaises(MeasurementError):
            uc.measure_all_frequencies(confirmed_path="path2")
        self.assertEqual(instrument.operations, [])
        self.assertEqual(recorder.started, [])
        self.assertEqual(stage_repo.calls, [])

        r1 = uc.measure_all_frequencies(confirmed_path="path1")
        self.assertEqual(r1.status.value, "waiting_for_continue")
        self.assertEqual(r1.points, ())
        self.assertEqual(instrument.measured_frequencies, list(FREQS_12[5:]))
        self.assertEqual(stage_repo.calls, [])
        self.assertEqual(recorder.started, ["cable_loss"])

        r2 = uc.continue_to_step2()
        self.assertEqual(r2.status.value, "completed")
        self.assertEqual(len(r2.points), 12)
        self.assertEqual(instrument.measured_frequencies, list(FREQS_12[5:]) + list(FREQS_12))
        self.assertEqual(len(stage_repo.calls), 1)
        self.assertEqual(len(recorder.stage_references), 1)
        self.assertIs(
            reopened.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH
        )

    def test_use_case_reopened_path2_can_continue_directly_without_remeasuring_path1(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=FREQS_12)
        seed = self._build_seed_service(store, sid, grid)
        for f in FREQS_12:
            seed.commit_path_point("path1", f, 3.0, path2_confirmed=False)
        for f in FREQS_12[:8]:
            seed.commit_path_point("path2", f, 4.0, path2_confirmed=True)

        reopened = self._open_store()
        instrument = _RecordingInstrument(default_dbm=-4.0)
        uc, recorder, stage_repo, _ = _build_use_case(reopened, sid, grid, instrument)

        # 只读查看后自动进入等待确认（由 measure_all_frequencies 默认 path2_confirmed=False）亦测零动作。
        result_wait = uc.measure_all_frequencies()
        self.assertEqual(result_wait.status.value, "waiting_for_continue")
        self.assertEqual(instrument.operations, [], "重启后未确认路径 2 时仪器零动作")

        result = uc.continue_to_step2()
        self.assertEqual(result.status.value, "completed")
        self.assertEqual(instrument.measured_frequencies, list(FREQS_12[8:]))
        self.assertEqual(len(stage_repo.calls), 1)
        self.assertEqual(len(recorder.stage_references), 1)

        # 已经终止的用例不能重复继续。
        with self.assertRaises(RuntimeError):
            uc.continue_to_step2()

    def test_storage_failure_rolls_back_alarm_safety_stop_and_last_position_kept(self):
        for use_internal_adapter in (True, False):
            with self.subTest(internal_adapter=use_internal_adapter):
                db = Path(self._tmp.name) / f"sfail-{use_internal_adapter}.sqlite3"
                store = SqliteResumeStore.for_production(db)
                sid, grid = _make_task(store, frequencies=(1.0, 2.0, 3.0, 4.0, 5.0))
                sink = _EventSink()
                instrument = _RecordingInstrument(default_dbm=-6.0)
                cleanup = RecordingSafetyCleanup()

                overrides = dict(
                    event_sink=sink,
                    safety_cleanup=cleanup,
                    use_adapter=False,
                )
                if not use_internal_adapter:
                    # 外部注入适配器即使未配 request_safety_shutdown 回调，服务自身
                    # 也必须在写失败时触发本服务安全停机请求，且适配器仍发 error 报警。
                    overrides["checkpoint"] = PointCommitAdapter(
                        store,
                        stage_task_id=sid,
                        event_sink=sink,
                    )
                service, _unused = _build_service(
                    store, sid, grid, instrument, **overrides
                )
                # 服务持有实际用于提交的适配器（内部自建或外部注入）。
                adapter = service.checkpoint
                self.assertIsNotNone(adapter)

                for f in (1.0, 2.0, 3.0):
                    service.commit_path_point("path1", f, 6.0, path2_confirmed=False)
                before_progress = store.read_progress(sid)
                before_points = store.load_task(sid).points
                sink.clear()

                with patch.object(
                    store,
                    "_write_progress",
                    side_effect=ResumeStoreError("injected disk write failure"),
                ):
                    with self.assertRaises(ResumeStoreError):
                        service.run(path2_confirmed=False)

                after_progress = store.read_progress(sid)
                self.assertEqual(len(store.load_task(sid).points), 3)
                self.assertEqual(len(store.load_task(sid).points), len(before_points))
                self.assertEqual(
                    after_progress.committed_valid_points,
                    before_progress.committed_valid_points,
                )
                self.assertEqual(
                    after_progress.last_committed.point.frequency_ghz,
                    before_progress.last_committed.point.frequency_ghz,
                )
                self.assertEqual(after_progress.markers, before_progress.markers)

                # 一等存储失败事实、最后成功位置、报警与停机信号。
                failure = adapter.last_storage_failure
                self.assertIsNotNone(failure)
                self.assertEqual(failure.last_committed.valid_points, 3)
                self.assertEqual(failure.progress.committed_valid_points, 3)
                self.assertIsNotNone(failure.point)
                self.assertEqual(failure.point.frequency_ghz, 4.0)
                self.assertTrue(service.cancellation_token.is_cancelled)

                error_messages = [
                    e for e in sink.of_type(MessageEvent) if e.level == "error"
                ]
                self.assertEqual(len(error_messages), 1, "存储失败必须恰好产出一等 error 报警")
                self.assertIn("last committed position", error_messages[0].message)
                # 失败点（第 4 点）不得发布实时/进度事件；运行起始 3 点已在清空前发出。
                self.assertEqual(sink.of_type(RealtimeDataEvent), [])
                self.assertEqual(sink.of_type(ProgressEvent), [])
                # 安全清理已执行（RF 关闭/电源/资源释放），未把失败当成功保存。
                self.assertTrue(len(cleanup.calls) >= 1)
                self.assertEqual(store.read_summary(sid).delivery_status, TaskDeliveryStatus.MEASURING)
                self.assertEqual(
                    service.cancellation_token.reason.split(":")[0],
                    "checkpoint_storage_failure",
                )

    def test_service_cleanup_not_blocked_by_blocked_checkpoint_write(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=(1.0, 2.0))
        instrument = _RecordingInstrument(default_dbm=-5.0)
        service, _ = _build_service(
            store, sid, grid, instrument, use_adapter=True
        )
        inner = store
        entered = threading.Event()
        release = threading.Event()
        real_commit = inner.commit_point

        def slow_commit(*args, **kwargs):
            entered.set()
            release.wait(10.0)
            return real_commit(*args, **kwargs)

        worker_errors = []

        def run_worker():
            try:
                service.run(path2_confirmed=False)
            except BaseException as exc:  # noqa: BLE001 - 测试线程收集原始异常
                worker_errors.append(exc)

        with patch.object(inner, "commit_point", side_effect=slow_commit):
            worker = threading.Thread(target=run_worker, daemon=True)
            worker.start()
            self.assertTrue(entered.wait(5.0), "测量线程必须已进入逐点写库")

            done = threading.Event()

            def clean_worker():
                try:
                    service.request_safety_shutdown()
                    service.cleanup()
                finally:
                    done.set()

            cleaner = threading.Thread(target=clean_worker, daemon=True)
            cleaner.start()
            cleaner.join(timeout=5.0)
            self.assertTrue(done.is_set(), "checkpoint 写库阻塞时安全清理不得等待数据库锁")
            self.assertFalse(release.is_set())
            release.set()
            worker.join(timeout=5.0)
        self.assertFalse(worker.is_alive())

    def test_sibling_stage_and_unfinished_task_lifecycle_isolation(self):
        from domain.resume.models import LogicalPointIdentity, CommittedPoint

        store = self._open_store()
        sid, grid = _make_task(store, frequencies=(1.0, 2.0))
        sibling_sid = build_stage_task_id(RUN_ID, "driver_mapping")
        from domain.resume.models import PlannedMeasurementGrid

        store.create_task(
            CreateResumeTaskRequest(
                identity=StageTaskIdentity.create(RUN_ID, "driver_mapping"),
                grid=PlannedMeasurementGrid(
                    stage_task_id=sibling_sid,
                    stage="driver_mapping",
                    frequencies=(1.0, 2.0),
                    target_inputs_dbm=(-10.0,),
                ),
                created_at=CREATED_AT,
                frozen_documents=(
                    FrozenDocument(
                        stage_task_id=sibling_sid,
                        kind=FrozenDocumentKind.CONFIG,
                        schema_version="1.0",
                        body=b'{"sibling": true}',
                    ),
                ),
            )
        )
        sibling_point = CommittedPoint(
            LogicalPointIdentity(
                stage_task_id=sibling_sid,
                measurement_type="driver_power_mapping",
                scan_round=1,
                frequency_ghz=1.0,
                target_input_dbm=-10.0,
            ),
            {
                "target_input_power_dbm": -10.0,
                "source_power_dbm": -11.0,
                "driver_output_power_dbm": -10.0,
                "gain_db": 1.0,
            },
            True,
            True,
        )
        store.commit_point(
            sibling_sid,
            sibling_point,
            markers=self._sibling_markers(sibling_sid),
            scan_round=self._sibling_round(sibling_sid),
        )
        sibling_before = store.load_task(sibling_sid)
        progress_before = store.read_progress(sibling_sid)

        service, _ = _build_service(
            store, sid, grid, _RecordingInstrument(), use_adapter=True
        )
        service.commit_path_point("path1", 1.0, 2.0)

        self.assertEqual(store.load_task(sibling_sid), sibling_before)
        self.assertEqual(store.read_progress(sibling_sid), progress_before)
        # 线损未完成、未进发布流程：满足未完成测量入口的可删除事实，不伪造 STOP。
        retired = store.retire_unfinished_task(sid)
        self.assertIsInstance(retired, str)
        self.assertEqual(store.load_task(sibling_sid), sibling_before)

    def test_protection_blocks_resume_without_instrument_or_writes(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=(1.0, 2.0))
        seed = self._build_seed_service(store, sid, grid)
        seed.commit_path_point("path1", 1.0, 2.0)
        store.save_protection(
            sid,
            ProtectionRecord(
                stage_task_id=sid,
                triggered=True,
                active=True,
                trigger_reason="测试保护未排除",
                triggered_round=1,
                triggered_point=seed._build_committed_point(
                    "path1", 1.0, 2.0, path2_confirmed=False
                ).point,
            ),
        )
        instrument = _RecordingInstrument()
        s, _ = _build_service(store, sid, grid, instrument, use_adapter=True)
        with self.assertRaises(MeasurementError):
            s.run(confirmed_path="path1")
        self.assertEqual(instrument.operations, [])
        self.assertEqual(len(_target_points(store, sid)), 1)

    def test_read_only_store_refuses_resume_writes_before_touching_instrument(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=(1.0, 2.0))
        seed = self._build_seed_service(store, sid, grid)
        seed.commit_path_point("path1", 1.0, 2.0)

        ro = self._open_store(read_only=True)
        instrument = _RecordingInstrument()
        s, _ = _build_service(
            ro, sid, grid, instrument, use_adapter=False, checkpoint=None
        )
        # 没有适配器时构造纯只读视图；即便有 store 引用也不能把只读库当可写续测。
        self.assertEqual(len(s.path1_losses), 1)
        self.assertEqual(instrument.operations, [])

        # 显式给只读 store 加 checkpoint 适配器：运行前受控拒绝且不触发仪器。
        adapter = PointCommitAdapter(ro, stage_task_id=sid)
        s2, _ = _build_service(
            ro, sid, grid, instrument, use_adapter=False, checkpoint=adapter
        )
        with self.assertRaises((ResumeStoreError, MeasurementError, ValueError)):
            s2.run(confirmed_path="path1")
        self.assertEqual(instrument.measured_frequencies, [])

    def test_stage_task_id_mismatch_between_adapter_and_service_rejected(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=(1.0, 2.0))
        other_sid = build_stage_task_id(OTHER_RUN_ID, "cable_loss")
        adapter = PointCommitAdapter(store, stage_task_id=other_sid)
        with self.assertRaises(ValueError):
            CableLossService(
                _service_config(grid.frequencies),
                _RecordingInstrument(),
                run_id=RUN_ID,
                safety_cleanup=_RecordingInstrument(),
                settle_delay_s=0.0,
                sleep_fn=lambda _: None,
                checkpoint=adapter,
                stage_task_id=sid,
                resume_store=store,
            )
        self.assertEqual(other_sid, f"{OTHER_RUN_ID}:cable_loss")

    @staticmethod
    def _sibling_markers(sid):
        from domain.resume.models import CompletionMarkers

        return CompletionMarkers(
            stage_task_id=sid,
            scan_round=1,
            completed_target_points=((1.0, -10.0),),
        )

    @staticmethod
    def _sibling_round(sid):
        from domain.resume.models import ScanRound, ScanRoundStatus

        return ScanRound(
            stage_task_id=sid,
            scan_round=1,
            status=ScanRoundStatus.IN_PROGRESS,
            started_at="2026-12-25T01:02:04Z",
        )


class CableLossMultiInterruptionTests(_TempStoreMixin, unittest.TestCase):
    """多次停止-跨重启恢复累计进度不回落、不重复计点、最终结果唯一。"""

    def test_repeated_stop_and_resume_never_remeas_and_completes_once(self):
        store = self._open_store()
        freqs = FREQS_12
        sid, grid = _make_task(store, frequencies=freqs)
        expected_committed = 0

        # 第 1 次：path1 前 4 点；第 2 次：path1 剩余 8 点（路径 1 全完）；第 3 次：path2 前 8 点。
        s1 = self._build_seed_service(store, sid, grid)
        for f in freqs[:4]:
            s1.commit_path_point("path1", f, 3.0)
        expected_committed += 4
        self.assertEqual(store.read_progress(sid).committed_valid_points, expected_committed)

        r2 = self._open_store()
        sa = self._build_seed_service(r2, sid, grid)
        for f in freqs[4:]:
            sa.commit_path_point("path1", f, 3.0)
        expected_committed += 8
        self.assertEqual(r2.read_progress(sid).committed_valid_points, expected_committed)

        r3 = self._open_store()
        sb = self._build_seed_service(r3, sid, grid)
        for f in freqs[:8]:
            sb.commit_path_point("path2", f, 4.0, path2_confirmed=True)
        expected_committed += 8
        self.assertEqual(r3.read_progress(sid).committed_valid_points, expected_committed)
        self.assertEqual(len({(p.point.path, p.point.frequency_ghz) for p in r3.load_task(sid).points}), 20)

        # 最后一次跨重启恢复（Spec 场景 2 终段）：确认 path2 后补齐第 9-12 频点，只产生一份正式结果。
        r4 = self._open_store()
        instr4 = _RecordingInstrument(default_dbm=-4.0)
        stage_repo = _StageResultRepositorySpy()
        uc, recorder, repo, _ = _build_use_case(
            r4, sid, grid, instr4, stage_repo=stage_repo
        )
        final_result = uc.continue_to_step2()
        self.assertEqual(instr4.measured_frequencies, list(freqs[8:]))
        self.assertEqual(final_result.status.value, "completed")
        self.assertEqual(len(final_result.points), 12)
        self.assertEqual(len(repo.calls), 1)
        self.assertEqual(len(recorder.stage_references), 1)
        self.assertIs(
            r4.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH
        )
        self.assertEqual(r4.read_progress(sid).committed_valid_points, 24)


class CableLossUseCaseResumeWiringConfirmationTests(_TempStoreMixin, unittest.TestCase):
    """计划 S2.2 第 323/325 行：重启后续测必须先确认当前接线对应待测路径（含 L3-OBS-3b）。"""

    def _seed_points(
        self,
        store,
        sid,
        grid,
        path1_n: int,
        path2_n: int = 0,
        *,
        path1_loss: float = 4.0,
        path2_loss: float = 4.0,
    ):
        seed = self._build_seed_service(store, sid, grid)
        freqs = tuple(float(f) for f in grid.frequencies)
        for f in freqs[:path1_n]:
            seed.commit_path_point("path1", f, path1_loss, path2_confirmed=False)
        for f in freqs[:path2_n]:
            seed.commit_path_point("path2", f, path2_loss, path2_confirmed=True)
        return seed

    @staticmethod
    def _committed_loss_rows(store, sid):
        return sorted(
            (p.point.path, p.point.frequency_ghz, p.values["loss_db"])
            for p in _target_points(store, sid)
        )

    def assert_unconfirmed_refused_clean(self, uc, instrument, recorder, stage_repo, sid):
        self.assertEqual(instrument.operations, [], "缺少接线确认时不得有任何仪器动作")
        self.assertEqual(instrument.measured_frequencies, [])
        self.assertEqual(recorder.started, [], "预检拒绝不得调用 stage_recorder.start")
        self.assertEqual(recorder.failed, [], "预检拒绝不得把阶段记为 failed")
        self.assertEqual(recorder.cancelled, [], "预检拒绝不得把阶段记为 cancelled")
        self.assertEqual(recorder.partials, [])
        self.assertEqual(recorder.stage_references, [])
        self.assertEqual(stage_repo.calls, [], "缺少接线确认不得生成正式结果")
        self.assertIsNone(uc.last_result)
        self.assertFalse(uc._started)
        self.assertFalse(uc._terminal)
        self.assertIs(uc._stage_open, False)

    def test_restarted_partial_path1_default_measure_all_refuses_and_resumes_after_confirm(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=FREQS_12)
        self._seed_points(store, sid, grid, 5, 0, path1_loss=4.0)

        reopened = self._open_store()
        instrument = _RecordingInstrument(default_dbm=-3.0)
        sink = _EventSink()
        uc, recorder, stage_repo, _ = _build_use_case(
            reopened, sid, grid, instrument, event_sink=sink, use_adapter=True
        )

        state = uc.resume_state()
        self.assertTrue(uc._service.resume_enabled)
        self.assertEqual(state.pending_path, "path1")
        self.assertEqual(state.next_frequency_ghz, FREQS_12[5])
        self.assertEqual(state.committed_valid_points, 5)
        self.assertIsNone(state.attempt_confirmed_path)
        self.assertFalse(state.attempt_path2_confirmed)
        self.assertEqual(instrument.operations, [])

        before_rows = self._committed_loss_rows(reopened, sid)
        before_progress = reopened.read_progress(sid)

        # 缺省 measure_all_frequencies() 未给 confirmed_path / 本实例确认：必须在仪器动作前拒绝。
        with self.assertRaises(MeasurementError):
            uc.measure_all_frequencies()
        self.assert_unconfirmed_refused_clean(
            uc, instrument, recorder, stage_repo, sid
        )
        self.assertEqual(sink.events, [])
        self.assertEqual(self._committed_loss_rows(reopened, sid), before_rows)
        self.assertEqual(reopened.read_progress(sid), before_progress)
        self.assertIs(
            reopened.read_summary(sid).delivery_status, TaskDeliveryStatus.MEASURING
        )

        # 错路径确认（待测 path1 却确认 path2）同样拒绝且零副作用，实例保持可纠正。
        with self.assertRaises(MeasurementError):
            uc.measure_all_frequencies(confirmed_path="path2")
        self.assert_unconfirmed_refused_clean(
            uc, instrument, recorder, stage_repo, sid
        )
        self.assertEqual(self._committed_loss_rows(reopened, sid), before_rows)

        # 操作者确认待测路径 1 接线后：从第 6 个频点继续，绝不重测前 5 点，也不碰路径 2。
        r1 = uc.measure_all_frequencies(confirmed_path=uc.resume_state().pending_path)
        self.assertEqual(r1.status.value, "waiting_for_continue")
        self.assertEqual(r1.points, ())
        self.assertEqual(instrument.measured_frequencies, list(FREQS_12[5:]))
        self.assertEqual(len(_target_points(reopened, sid, path="path1")), 12)
        self.assertEqual(_target_points(reopened, sid, path="path2"), [])
        self.assertEqual(stage_repo.calls, [])
        p1_losses = {
            p.point.frequency_ghz: p.values["loss_db"]
            for p in _target_points(reopened, sid, path="path1")
        }
        for f in FREQS_12[:5]:
            self.assertEqual(p1_losses[f], 4.0, "前 5 个已提交路径 1 点不得被重测覆盖")
        for f in FREQS_12[5:]:
            self.assertEqual(p1_losses[f], 3.0)

        # 随后路径 2 仍需确认；确认后只测路径 2 未完成频点并只生成一次正式结果。
        r2 = uc.continue_to_step2(confirmed_path="path2")
        self.assertEqual(r2.status.value, "completed")
        self.assertEqual(len(r2.points), 12)
        self.assertEqual(
            instrument.measured_frequencies,
            list(FREQS_12[5:]) + list(FREQS_12),
        )
        self.assertEqual(len(stage_repo.calls), 1)
        self.assertEqual(len(recorder.stage_references), 1)
        self.assertIs(
            reopened.read_summary(sid).delivery_status,
            TaskDeliveryStatus.PENDING_PUBLISH,
        )
        self.assertIsNotNone(reopened.read_formal_result_round(sid))

    def test_restarted_partial_path1_path2_false_alone_does_not_bypass_path1_confirm(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=FREQS_12)
        self._seed_points(store, sid, grid, 4, 0, path1_loss=4.0)

        reopened = self._open_store()
        instrument = _RecordingInstrument(default_dbm=-5.0)
        uc, recorder, stage_repo, _ = _build_use_case(
            reopened, sid, grid, instrument, use_adapter=True
        )

        # path2_confirmed=False 只表示“路径 2 未确认”，不能替代对路径 1 接线的显式确认。
        with self.assertRaises(MeasurementError):
            uc.measure_all_frequencies(path2_confirmed=False)
        self.assert_unconfirmed_refused_clean(
            uc, instrument, recorder, stage_repo, sid
        )
        self.assertEqual(len(_target_points(reopened, sid, path="path1")), 4)

        # 本实例显式 confirm_wiring("path1") 属于当前尝试确认，随后续跑路径 1 剩余频点。
        uc.confirm_wiring("path1")
        self.assertEqual(uc.resume_state().attempt_confirmed_path, "path1")
        res = uc.measure_all_frequencies()
        self.assertEqual(res.status.value, "waiting_for_continue")
        self.assertEqual(instrument.measured_frequencies, list(FREQS_12[4:]))
        self.assertEqual(len(_target_points(reopened, sid, path="path1")), 12)
        self.assertEqual(_target_points(reopened, sid, path="path2"), [])
        self.assertEqual(stage_repo.calls, [])

        done = uc.continue_to_step2()
        self.assertEqual(done.status.value, "completed")
        self.assertEqual(
            instrument.measured_frequencies,
            list(FREQS_12[4:]) + list(FREQS_12),
        )
        self.assertEqual(len(stage_repo.calls), 1)

    def test_restarted_partial_path1_wrong_instance_wiring_confirm_refuses_before_instrument(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=FREQS_12)
        self._seed_points(store, sid, grid, 3, 0, path1_loss=4.0)

        reopened = self._open_store()
        instrument = _RecordingInstrument(default_dbm=-5.0)
        uc, recorder, stage_repo, _ = _build_use_case(
            reopened, sid, grid, instrument, use_adapter=True
        )
        uc.confirm_wiring("path2")

        with self.assertRaises(MeasurementError):
            uc.measure_all_frequencies()
        self.assert_unconfirmed_refused_clean(
            uc, instrument, recorder, stage_repo, sid
        )

        # 纠正为待测 path1（含整数 1 入参形式兼容）后只测第 4 至第 12 频点。
        res = uc.measure_all_frequencies(confirmed_path=1)
        self.assertEqual(res.status.value, "waiting_for_continue")
        self.assertEqual(instrument.measured_frequencies, list(FREQS_12[3:]))

    def test_restarted_partial_path2_strict_guard_and_confirmed_pending_path(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=FREQS_12)
        self._seed_points(store, sid, grid, 12, 8, path1_loss=3.0, path2_loss=4.0)

        reopened = self._open_store()
        instrument = _RecordingInstrument(default_dbm=-2.0)
        uc, recorder, stage_repo, _ = _build_use_case(
            reopened, sid, grid, instrument, use_adapter=True
        )

        # 路径 2 仍严格守卫：默认未确认时零仪器动作返回 waiting，错路径确认拒绝。
        wait = uc.measure_all_frequencies()
        self.assertEqual(wait.status.value, "waiting_for_continue")
        self.assertEqual(instrument.operations, [])
        self.assertEqual(stage_repo.calls, [])
        with self.assertRaises(MeasurementError):
            uc.continue_to_step2(confirmed_path="path1")
        self.assertEqual(instrument.operations, [])

        done = uc.continue_to_step2(confirmed_path="path2")
        self.assertEqual(done.status.value, "completed")
        self.assertEqual(instrument.measured_frequencies, list(FREQS_12[8:]))
        self.assertEqual(len(stage_repo.calls), 1)

        # 独立新库夹具：直接在 measure_all_frequencies 传入与 pending_path 一致的 confirmed_path。
        store_b = SqliteResumeStore.for_production(
            Path(self._tmp.name) / "path2-direct.sqlite3"
        )
        sid_b, grid_b = _make_task(store_b, frequencies=FREQS_12)
        self._seed_points(store_b, sid_b, grid_b, 12, 8, path1_loss=3.0, path2_loss=4.0)
        instrument_b = _RecordingInstrument(default_dbm=-2.0)
        uc_b, recorder_b, stage_repo_b, _ = _build_use_case(
            store_b, sid_b, grid_b, instrument_b, use_adapter=True
        )

        with self.assertRaises(MeasurementError):
            uc_b.measure_all_frequencies(confirmed_path="path1")
        self.assert_unconfirmed_refused_clean(
            uc_b, instrument_b, recorder_b, stage_repo_b, sid_b
        )

        result_b = uc_b.measure_all_frequencies(
            confirmed_path=uc_b.resume_state().pending_path
        )
        self.assertEqual(result_b.status.value, "completed")
        self.assertEqual(instrument_b.measured_frequencies, list(FREQS_12[8:]))
        self.assertEqual(len(result_b.points), 12)
        self.assertEqual(len(stage_repo_b.calls), 1)
        self.assertIs(
            store_b.read_summary(sid_b).delivery_status,
            TaskDeliveryStatus.PENDING_PUBLISH,
        )
        p2_losses = {
            p.point.frequency_ghz: p.values["loss_db"]
            for p in _target_points(store_b, sid_b, path="path2")
        }
        for f in FREQS_12[:8]:
            self.assertEqual(p2_losses[f], 4.0, "路径 2 前 8 个已提交点不得重测")
        for f in FREQS_12[8:]:
            self.assertEqual(p2_losses[f], 2.0)

    def test_use_case_interrupted_path1_restart_default_refuses_then_confirm_completes(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=FREQS_12)
        sink1 = _EventSink()
        inst1 = _RecordingInstrument(default_dbm=-4.0)

        def on_event(event, _sink):
            if isinstance(event, ProgressEvent) and len(_sink.of_type(ProgressEvent)) == 5:
                token1.request_stop(reason="第 5 点后中断")

        sink1.on_event = on_event
        uc1, recorder1, stage_repo1, token1 = _build_use_case(
            store, sid, grid, inst1, event_sink=sink1, use_adapter=True
        )
        with self.assertRaises(MeasurementCancelled):
            uc1.measure_all_frequencies()
        self.assertEqual(inst1.measured_frequencies, list(FREQS_12[:5]))
        self.assertEqual(len(_target_points(store, sid, path="path1")), 5)
        self.assertEqual(stage_repo1.calls, [])

        # 重开新 store / 新用例：未确认接线默认 measure_all_frequencies() 必须在仪器动作前拒绝。
        reopened = self._open_store()
        inst2 = _RecordingInstrument(default_dbm=-6.0)
        uc2, recorder2, stage_repo2, _ = _build_use_case(
            reopened, sid, grid, inst2, use_adapter=True
        )
        self.assertEqual(uc2.resume_state().pending_path, "path1")
        with self.assertRaises(MeasurementError):
            uc2.measure_all_frequencies()
        self.assert_unconfirmed_refused_clean(
            uc2, inst2, recorder2, stage_repo2, sid
        )
        self.assertEqual(len(_target_points(reopened, sid, path="path1")), 5)

        # 确认路径 1 后从第 6 点开测至第 12 点，再确认路径 2 补齐，形成唯一正式结果。
        r1 = uc2.measure_all_frequencies(confirmed_path="path1")
        self.assertEqual(r1.status.value, "waiting_for_continue")
        self.assertEqual(inst2.measured_frequencies, list(FREQS_12[5:]))
        done = uc2.continue_to_step2(confirmed_path="path2")
        self.assertEqual(done.status.value, "completed")
        self.assertEqual(
            inst2.measured_frequencies,
            list(FREQS_12[5:]) + list(FREQS_12),
        )
        self.assertEqual(len(stage_repo2.calls), 1)
        self.assertEqual(len(_target_points(reopened, sid)), 24)
        self.assertIs(
            reopened.read_summary(sid).delivery_status,
            TaskDeliveryStatus.PENDING_PUBLISH,
        )

    def test_fresh_resume_and_legacy_use_case_keep_path1_then_path2_two_phase(self):
        # 1) 注入续测依赖的新鲜空任务首轮：默认 measure_all_frequencies() 仍先测路径 1 再等待路径 2。
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=FREQS_5)
        inst = _RecordingInstrument(default_dbm=-4.0)
        uc, recorder, stage_repo, _ = _build_use_case(
            store, sid, grid, inst, use_adapter=True
        )
        first = uc.measure_all_frequencies()
        self.assertEqual(first.status.value, "waiting_for_continue")
        self.assertEqual(inst.measured_frequencies, list(FREQS_5))
        self.assertEqual(len(_target_points(store, sid, path="path1")), 5)
        self.assertEqual(_target_points(store, sid, path="path2"), [])
        self.assertFalse(uc.resume_state().attempt_path2_confirmed)
        self.assertEqual(stage_repo.calls, [])

        second = uc.continue_to_step2(confirmed_path="path2")
        self.assertEqual(second.status.value, "completed")
        self.assertEqual(inst.measured_frequencies, list(FREQS_5) + list(FREQS_5))
        self.assertEqual(len(stage_repo.calls), 1)

        # 2) 未注入续测依赖的旧两阶段调用完全不变（不打开或创建任何存档任务）。
        legacy_inst = _RecordingInstrument(default_dbm=-4.0)
        req = CableLossMeasurementRequest(
            configuration=_service_config(FREQS_5),
            context=SimpleNamespace(run_id=RUN_ID),
            run_directory=Path("unused-run-dir"),
            measurement_port=legacy_inst,
            stage_recorder=RecordingStageRecorder(RUN_ID),
            safety_cleanup=legacy_inst,
            result_repository=_StageResultRepositorySpy(),
            stage_result_repository=_StageResultRepositorySpy(),
            safety_options={"owns_measurement_port": True},
        )
        legacy_uc = CableLossUseCase(req, sleep_fn=lambda _: None)
        self.assertFalse(legacy_uc._service.resume_enabled)
        legacy_first = legacy_uc.measure_all_frequencies()
        self.assertEqual(legacy_first.status.value, "waiting_for_continue")
        self.assertEqual(legacy_inst.measured_frequencies, list(FREQS_5))
        legacy_second = legacy_uc.continue_to_step2()
        self.assertEqual(legacy_second.status.value, "completed")
        self.assertEqual(legacy_inst.measured_frequencies, list(FREQS_5) + list(FREQS_5))


if __name__ == "__main__":
    unittest.main()
