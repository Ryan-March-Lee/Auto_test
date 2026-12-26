"""S2.3 驱放映射逐点探测、目标命中、整频点完成与续测边界测试。

离线仿真仪器 + 真实 ``SqliteResumeStore``（WAL/FULL 生产策略），全部临时库位于
``tempfile.TemporaryDirectory`` 下；不访问真实硬件，不触发断电测试，也不替代
正式验收命令。
"""

from __future__ import annotations

import math
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from application.dto import DriverPowerMappingRequest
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
from application.measurements.driver_mapping import DriverPowerMappingUseCase
from application.measurements.driver_mapping_service import (
    DriverMappingError,
    DriverPowerMappingService,
)
from application.ports.cancellation import CancellationToken, MeasurementCancelled
from application.ports.measurement_session import CleanupRecord, CleanupStepStatus
from application.ports.resume_store import ResumeStoreError
from application.ports.stage_result_repository import (
    MeasurementStage,
    StageResultReference,
)
from application.resume.checkpoint import PointCommitAdapter
from domain.resume.models import (
    POINT_KIND_DRIVER_RAW,
    POINT_KIND_TARGET,
    CommittedPoint,
    CompletionMarkers,
    DeliveryFacts,
    LogicalPointIdentity,
    PlannedMeasurementGrid,
    ScanRound,
    ScanRoundStatus,
    StageTaskIdentity,
    TaskDeliveryStatus,
    build_stage_task_id,
    evaluate_measurement_completion,
)
from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore
from tests.contract_doubles import RecordingStageRecorder
from tests.fakes import RecordingSafetyCleanup


RUN_ID = "20261225T020304Z_driver01"
OTHER_RUN_ID = "20261225T030405Z_other02"
CREATED_AT = "2026-12-25T02:03:04Z"
ROUND_ENDED = "2026-12-25T02:03:05Z"


class _RecordingInstrument:
    """可编排读数、记录动作并实现安全清理端口的仿真仪器。"""

    signal_gen = object()

    def __init__(self, response=None, *, on_measure=None):
        self.response = response or (lambda _frequency, source: source + 1.0)
        self.on_measure = on_measure
        self.operations: list[tuple] = []
        self.measurements: list[tuple[float, float, float]] = []
        self.measured_frequencies: list[float] = []
        self.frequency_counts: dict[float, int] = {}
        self.power = 0.0
        self.frequency = 1.0
        self.rf_on_calls = 0
        self.rf_off_calls = 0
        self.driver_off_calls = 0
        self.cleanup_calls = 0

    def setup_driver_amplifier_power(self):
        self.operations.append(("setup_driver",))

    def power_on_driver(self):
        self.operations.append(("power_on_driver",))

    def power_off_driver(self):
        self.driver_off_calls += 1
        self.operations.append(("power_off_driver",))

    def set_power(self, power):
        self.power = float(power)
        self.operations.append(("set_power", power))

    def set_frequency(self, frequency):
        self.frequency = float(frequency)
        self.operations.append(("set_frequency", frequency))

    def set_center_frequency(self, frequency):
        self.operations.append(("set_center_frequency", frequency))

    def set_span(self, span):
        self.operations.append(("set_span", span))

    def rf_output_on(self):
        self.rf_on_calls += 1
        self.operations.append(("rf_output_on",))

    def rf_output_off(self):
        self.rf_off_calls += 1
        self.operations.append(("rf_output_off",))

    def measure_power_with_average(self):
        self.measured_frequencies.append(self.frequency)
        self.frequency_counts[self.frequency] = (
            self.frequency_counts.get(self.frequency, 0) + 1
        )
        self.operations.append(("measure_power", self.frequency, self.power))
        if self.on_measure is not None:
            self.on_measure(self)
        output = float(self.response(self.frequency, self.power))
        self.measurements.append((self.frequency, self.power, output))
        # 仿真响应直接给出补偿后输出；服务加回 10 dB 衰减器补偿。
        return output - 10.0

    def close_all(self, close_rf=False):
        self.operations.append(("close_all", close_rf))
        return []

    def cleanup(self, *, power_cleanup=None, release_resources=True):
        self.cleanup_calls += 1
        self.operations.append(("cleanup", release_resources))
        if power_cleanup is not None:
            power_cleanup()
        status = CleanupStepStatus.PERFORMED
        resources = status if release_resources else CleanupStepStatus.SKIPPED
        return CleanupRecord(status, status, resources)


class _EventSink:
    def __init__(self):
        self.events: list = []

    def publish(self, event):
        self.events.append(event)

    def of_type(self, event_type):
        return [item for item in self.events if isinstance(item, event_type)]

    def clear(self):
        self.events.clear()


class _StageResultRepositorySpy:
    def __init__(self):
        self.calls: list[tuple] = []

    def load(self, _stage, _path):
        raise AssertionError("本文件用例不应触发阶段结果加载")

    def save(self, stage, result):
        self.calls.append((stage, result))
        return StageResultReference(
            stage=stage,
            measurement_id=result.measurement_id,
            path=Path("stage-results")
            / MeasurementStage.DRIVER_MAPPING.value
            / f"{result.measurement_id}.json",
            sha256="0" * 64,
            size_bytes=128,
        )


def _default_config(targets=(-20.0, -19.0), frequencies=(1.0,)):
    targets = tuple(float(value) for value in targets)
    plans = (
        [{"start_power": targets[0], "step": 1.0, "stop_power": targets[-1]}]
        if len(targets) > 1
        else [{"start_power": targets[0], "step": 1.0, "stop_power": targets[0]}]
    )
    return {
        "test_frequencies": [float(value) for value in frequencies],
        "attenuator": {"type": "10dB"},
        "signal_source": {"power_scan_plans": plans},
        "max_dut_input_power": 100.0,
        "driver_gain_estimate_db": 1.0,
        "driver_max_input_power": 20.0,
    }


def _loss_data(frequencies=(1.0, 2.0)):
    return {
        "cable_losses": {
            f"{float(frequency):g}": {"cable2": 0.0} for frequency in frequencies
        }
    }


def _make_task(
    store: SqliteResumeStore,
    *,
    frequencies=(1.0, 2.0),
    targets=(-20.0, -19.0),
    run_id=RUN_ID,
):
    identity = StageTaskIdentity.create(run_id, "driver_mapping")
    grid = PlannedMeasurementGrid(
        stage_task_id=identity.stage_task_id,
        stage="driver_mapping",
        frequencies=tuple(float(value) for value in frequencies),
        target_inputs_dbm=tuple(float(value) for value in targets),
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
                    body=b'{"stage": "driver_mapping"}',
                ),
            ),
        )
    )
    return identity.stage_task_id, grid


def _commit_driver_round_frequency(
    store,
    stage_task_id,
    grid,
    *,
    scan_round: int,
    status: ScanRoundStatus,
    frequency: float,
    protected: bool = False,
    include_raw: bool = True,
    include_targets: bool = True,
    targets=None,
    close_round: bool | None = None,
):
    """直接向真实 SQLite 存档写入某轮某频点的 canonical raw/target 点事实。"""
    target_values = tuple(
        grid.target_inputs_dbm if targets is None else targets
    )
    round_value = ScanRound(
        stage_task_id=stage_task_id,
        scan_round=scan_round,
        status=status,
        started_at=CREATED_AT,
        ended_at=(
            None if status is ScanRoundStatus.IN_PROGRESS else ROUND_ENDED
        ),
        protection_triggered=protected,
    )
    completed_frequencies = (
        (float(frequency),)
        if include_targets and set(target_values) == set(grid.target_inputs_dbm)
        else ()
    )
    markers = CompletionMarkers(
        stage_task_id=stage_task_id,
        scan_round=scan_round,
        completed_frequencies=completed_frequencies,
        completed_target_points=tuple(
            (float(frequency), target)
            for target in target_values
            if include_targets
        ),
    )
    result = None
    if close_round is None:
        close_round = (
            status is not ScanRoundStatus.IN_PROGRESS
            and frequency == max(grid.frequencies)
        )
    commit_round = (
        ScanRound(
            stage_task_id=stage_task_id,
            scan_round=scan_round,
            status=ScanRoundStatus.IN_PROGRESS,
            started_at=CREATED_AT,
            ended_at=None,
        )
        if status is not ScanRoundStatus.IN_PROGRESS
        else round_value
    )
    if include_raw:
        for target in target_values:
            source = target - 1.0
            result = store.commit_point(
                stage_task_id,
                CommittedPoint(
                    point=LogicalPointIdentity(
                        stage_task_id=stage_task_id,
                        measurement_type="driver_power_mapping",
                        scan_round=scan_round,
                        frequency_ghz=float(frequency),
                        kind=POINT_KIND_DRIVER_RAW,
                        source_power_dbm=source,
                    ),
                    values={
                        "source_power_dbm": source,
                        "driver_output_power_dbm": target,
                        "gain_db": target - source,
                        "analyzer_raw_dbm": target - 10.0,
                    },
                    valid=True,
                    complete=True,
                ),
                markers=markers,
                 scan_round=commit_round,
            )
    if include_targets:
        for target in target_values:
            source = target - 1.0
            result = store.commit_point(
                stage_task_id,
                CommittedPoint(
                    point=LogicalPointIdentity(
                        stage_task_id=stage_task_id,
                        measurement_type="driver_power_mapping",
                        scan_round=scan_round,
                        frequency_ghz=float(frequency),
                        target_input_dbm=target,
                        kind=POINT_KIND_TARGET,
                    ),
                    values={
                        "target_input_power_dbm": target,
                        "source_power_dbm": source,
                        "driver_output_power_dbm": target,
                        "gain_db": target - source,
                    },
                    valid=True,
                    complete=True,
                ),
                markers=markers,
                 scan_round=commit_round,
            )
    if close_round:
        store.save_scan_round(stage_task_id, round_value)
    return result


def _build_service(
    store,
    stage_task_id,
    grid,
    instrument,
    *,
    event_sink=None,
    token=None,
    checkpoint="internal",
    **overrides,
):
    adapter = None
    if checkpoint == "internal":
        checkpoint_value = None
    else:
        checkpoint_value = checkpoint
    if isinstance(checkpoint_value, PointCommitAdapter):
        adapter = checkpoint_value
    config = overrides.pop(
        "_config",
        None,
    ) or _default_config(
        targets=grid.target_inputs_dbm, frequencies=grid.frequencies
    )
    kwargs = dict(
        run_id=RUN_ID,
        safety_cleanup=instrument,
        event_sink=event_sink,
        cancellation_token=token,
        sleep_fn=lambda _seconds: None,
        settle_delay_s=0.0,
        checkpoint=checkpoint_value,
        resume_store=store,
        stage_task_id=stage_task_id,
        grid=grid,
    )
    kwargs.update(overrides)
    service = DriverPowerMappingService(
        config,
        instrument,
        _loss_data(grid.frequencies),
        **kwargs,
    )
    return service, (adapter or service.checkpoint)


def _build_use_case(
    store,
    stage_task_id,
    grid,
    instrument,
    *,
    token=None,
    event_sink=None,
    stage_repo=None,
    recorder=None,
):
    token = token or CancellationToken()
    recorder = recorder or RecordingStageRecorder(RUN_ID)
    stage_repo = stage_repo or _StageResultRepositorySpy()
    config = _default_config(
        targets=grid.target_inputs_dbm, frequencies=grid.frequencies
    )
    request = DriverPowerMappingRequest(
        configuration=config,
        context=SimpleNamespace(run_id=RUN_ID),
        run_directory=Path("unused-run-directory"),
        measurement_port=instrument,
        stage_recorder=recorder,
        safety_cleanup=instrument,
        event_sink=event_sink,
        cancellation_token=token,
        result_repository=_StageResultRepositorySpy(),
        stage_result_repository=stage_repo,
        input_reader=SimpleNamespace(
            read_cable_loss_result=lambda _result: _loss_data(grid.frequencies)
        ),
        loss_data=_loss_data(grid.frequencies),
        safety_options={"owns_measurement_port": True},
    )
    use_case = DriverPowerMappingUseCase(
        request,
        sleep_fn=lambda _seconds: None,
        resume_store=store,
        stage_task_id=stage_task_id,
        grid=grid,
    )
    return use_case, recorder, stage_repo, token


class _TempStoreMixin:
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = Path(self._tmp.name) / "resume.sqlite3"

    def _open_store(self, *, read_only=False):
        return SqliteResumeStore.for_production(
            self.db_path, read_only=read_only, create_schema=not read_only
        )

    @staticmethod
    def _points(store, stage_task_id, *, kind=None, scan_round=None):
        points = [
            item
            for item in store.load_task(stage_task_id).points
            if item.is_valid_measured_point
        ]
        if kind is not None:
            points = [item for item in points if item.point.kind == kind]
        if scan_round is not None:
            points = [
                item
                for item in points
                if item.point.scan_round == scan_round
            ]
        return points


class DriverMappingResumeCriterionTests(_TempStoreMixin, unittest.TestCase):
    """S2.3 计划审查判据的场景与反例对照。"""

    def test_legacy_frequency_validation_precedes_hardware_actions(self):
        for value in (10**400, True, "1.0"):
            with self.subTest(value=repr(value)):
                instrument = _RecordingInstrument()
                config = _default_config()
                config["test_frequencies"] = [value]
                service = DriverPowerMappingService(
                    config,
                    instrument,
                    _loss_data((1.0,)),
                    run_id=RUN_ID,
                    safety_cleanup=instrument,
                    settle_delay_s=0.0,
                    sleep_fn=lambda _seconds: None,
                )
                with self.assertRaises(ValueError):
                    service.run()
                self.assertNotIn(("setup_driver",), instrument.operations)
                self.assertNotIn(("power_on_driver",), instrument.operations)

    def test_comm_failure_after_committed_probes_keeps_probes_and_no_formal(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=(1.0,), targets=(-20.0,))

        def fail_on_third_measurement(instrument):
            if instrument.measure_count == 3:
                raise RuntimeError("通信中断")

        # 用测量计数属性注入失败；前两次有效探测已逐点提交。
        instrument = _RecordingInstrument(
            lambda _frequency, source: source + 0.5,
            on_measure=fail_on_third_measurement,
        )
        instrument.measure_count = 0
        original_measure = instrument.measure_power_with_average

        def counting_measure():
            instrument.measure_count += 1
            return original_measure()

        instrument.measure_power_with_average = counting_measure
        sink = _EventSink()
        service, _adapter = _build_service(
            store, sid, grid, instrument, event_sink=sink
        )

        with self.assertRaisesRegex(RuntimeError, "通信中断"):
            service.run()

        reopened = self._open_store()
        readonly = self._open_store(read_only=True)
        raw_points = self._points(readonly, sid, kind=POINT_KIND_DRIVER_RAW)
        self.assertEqual(len(raw_points), 2, "通信失败前 2 个已提交探测必须保留")
        self.assertEqual(len(self._points(readonly, sid, kind=POINT_KIND_TARGET)), 0)
        progress = readonly.read_progress(sid)
        self.assertEqual(progress.committed_valid_points, 0)
        self.assertEqual(progress.markers.completed_frequencies, ())
        self.assertEqual(progress.markers.completed_target_points, ())
        self.assertFalse(
            progress.markers.is_frequency_group_complete(1.0, grid)
        )
        self.assertEqual(
            readonly.read_summary(sid).delivery_status,
            TaskDeliveryStatus.MEASURING,
        )
        with self.assertRaises(ResumeStoreError):
            readonly.read_formal_result_round(sid)
        self.assertEqual(service.partial_payload(), {"raw_points": {}})
        self.assertFalse(service.is_formal_result_complete())
        self.assertIsNotNone(service.last_cleanup_record)
        self.assertTrue(service.last_cleanup_record.succeeded)
        self.assertGreaterEqual(instrument.cleanup_calls, 1)
        self.assertGreaterEqual(instrument.rf_off_calls, 1)
        self.assertGreaterEqual(instrument.driver_off_calls, 1)
        for point in raw_points:
            self.assertEqual(
                set(point.values),
                {
                    "source_power_dbm",
                    "driver_output_power_dbm",
                    "gain_db",
                    "analyzer_raw_dbm",
                },
            )
            self.assertTrue(all(math.isfinite(value) for value in point.values.values()))
        self.assertEqual(
            reopened.read_progress(sid).committed_valid_points, 0
        )

    def test_use_case_communication_failure_leaves_archive_without_formal_result(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=(1.0,), targets=(-20.0,))
        instrument = _RecordingInstrument(
            lambda _frequency, source: source + 0.5,
            on_measure=lambda inst: (
                (_ for _ in ()).throw(RuntimeError("通信中断"))
                if instrument.measure_count == 3
                else None
            ),
        )
        instrument.measure_count = 0
        original_measure = instrument.measure_power_with_average

        def counting_measure():
            instrument.measure_count += 1
            return original_measure()

        instrument.measure_power_with_average = counting_measure
        recorder = RecordingStageRecorder(RUN_ID)
        stage_repo = _StageResultRepositorySpy()
        use_case, recorder, stage_repo, _token = _build_use_case(
            store,
            sid,
            grid,
            instrument,
            recorder=recorder,
            stage_repo=stage_repo,
        )

        with self.assertRaisesRegex(RuntimeError, "通信中断"):
            use_case.measure_all_frequencies()

        reopened = self._open_store(read_only=True)
        self.assertEqual(
            len(self._points(reopened, sid, kind=POINT_KIND_DRIVER_RAW)), 2
        )
        self.assertEqual(len(self._points(reopened, sid, kind=POINT_KIND_TARGET)), 0)
        self.assertFalse(
            reopened.read_progress(sid).markers.is_frequency_group_complete(1.0, grid)
        )
        self.assertEqual(stage_repo.calls, [], "未完成目标网格不得写正式结果")
        self.assertIn(("driver_mapping", "通信中断"), recorder.failed)

    def test_search_failure_diagnostic_file_does_not_replace_archive(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=(1.0,), targets=(-20.0,))
        # 平坦响应无法命中目标：搜索耗尽前每次有效探测都已归档，诊断文件只是副本。
        instrument = _RecordingInstrument(lambda _frequency, _source: -50.0)
        recorder = RecordingStageRecorder(RUN_ID)
        stage_repo = _StageResultRepositorySpy()
        use_case, recorder, stage_repo, _token = _build_use_case(
            store,
            sid,
            grid,
            instrument,
            recorder=recorder,
            stage_repo=stage_repo,
        )

        with self.assertRaises(DriverMappingError):
            use_case.measure_all_frequencies()

        reopened = self._open_store(read_only=True)
        raw_points = self._points(reopened, sid, kind=POINT_KIND_DRIVER_RAW)
        self.assertGreater(len(raw_points), 0)
        self.assertEqual(len(self._points(reopened, sid, kind=POINT_KIND_TARGET)), 0)
        self.assertFalse(
            reopened.read_progress(sid).markers.is_frequency_group_complete(1.0, grid)
        )
        # 失败诊断 JSON 只是部分文档，不能替代阶段任务库内的探测存档或形成正式结果。
        diagnostics = [path for path in recorder.partials]
        self.assertTrue(
            any(
                isinstance(payload, dict)
                and payload.get("frequency_ghz") == 1.0
                for _stage, payload, _path in diagnostics
            )
        )
        self.assertEqual(stage_repo.calls, [])
        self.assertEqual(
            reopened.read_summary(sid).delivery_status,
            TaskDeliveryStatus.MEASURING,
        )

    def test_resume_skips_completed_frequency_and_rescans_interrupted_in_new_round(self):
        store = self._open_store()
        sid, grid = _make_task(
            store, frequencies=(1.0, 2.0), targets=(-20.0, -19.0)
        )

        def response1(frequency, source):
            if frequency == 2.0:
                return source + 1.2
            return source + 1.0

        def fail_third_measurement_of_second_frequency(instrument):
            if (
                instrument.frequency == 2.0
                and instrument.frequency_counts.get(2.0) == 3
            ):
                raise RuntimeError("通信中断")

        instrument1 = _RecordingInstrument(
            response1, on_measure=fail_third_measurement_of_second_frequency
        )
        service1, _ = _build_service(store, sid, grid, instrument1)

        with self.assertRaisesRegex(RuntimeError, "通信中断"):
            service1.run()

        reopened = self._open_store()
        readonly = self._open_store(read_only=True)
        detail_ro = readonly.load_task(sid)
        self.assertIsNone(
            detail_ro.formal_result_round,
            "频点级已完成轮不能在阶段整体发布前暴露为正式结果轮",
        )
        round1_raw = self._points(readonly, sid, kind=POINT_KIND_DRIVER_RAW)
        self.assertGreater(len(round1_raw), 3)
        self.assertIn(1, {item.point.scan_round for item in round1_raw})
        progress_ro = readonly.read_progress(sid)
        self.assertEqual(progress_ro.scan_round, 2)
        self.assertEqual(progress_ro.markers.completed_frequencies, ())
        self.assertTrue(
            any(
                item.point.frequency_ghz == 1.0
                and item.point.scan_round == 1
                and item.point.kind == POINT_KIND_TARGET
                for item in detail_ro.points
            ),
            "已完成频点 A 必须在独立轮次中保留全部目标命中",
        )
        self.assertFalse(
            progress_ro.markers.is_frequency_group_complete(2.0, grid)
        )
        self.assertEqual(
            readonly.read_summary(sid).delivery_status,
            TaskDeliveryStatus.MEASURING,
        )
        with self.assertRaises(ResumeStoreError):
            readonly.read_formal_result_round(sid)
        old_round_f2 = [
            item
            for item in detail_ro.points
            if item.point.frequency_ghz == 2.0 and item.point.scan_round == 2
        ]
        self.assertTrue(old_round_f2, "旧轮次中断频点探测必须可按轮次查看")
        old_f2_target_ids = [
            item.point.target_input_dbm
            for item in old_round_f2
            if item.point.kind == POINT_KIND_TARGET
        ]
        self.assertIn(-20.0, old_f2_target_ids, "旧轮次已确定目标命中可查看")
        old_f2_raw_sources = {
            item.point.source_power_dbm
            for item in old_round_f2
            if item.point.kind == POINT_KIND_DRIVER_RAW
        }
        expected_round2_sources = {-31.0, -21.0, -20.0}
        self.assertTrue(
            old_f2_raw_sources - expected_round2_sources,
            "旧轮中断频点应包含新一轮不会产生的探测源功率以区分轮次",
        )
        old_f2_target_rows = [
            item
            for item in old_round_f2
            if item.point.kind == POINT_KIND_TARGET
        ]

        # 续测只重扫中断频点 B；它从新轮次整组重测，完成频点 A 不重复扫描。
        instrument2 = _RecordingInstrument(
            lambda _frequency, source: source + 1.0
        )
        service2, _ = _build_service(reopened, sid, grid, instrument2)
        payload = service2.run()

        self.assertTrue(instrument2.measured_frequencies)
        self.assertEqual(
            set(instrument2.measured_frequencies),
            {2.0},
            "正常服务路径必须跳过已完成频点，只重扫中断频点",
        )
        self.assertEqual(instrument2.frequency_counts.get(1.0, 0), 0)
        self.assertGreaterEqual(instrument2.frequency_counts.get(2.0, 0), 1)

        detail_after = reopened.load_task(sid)
        progress_after = reopened.read_progress(sid)
        self.assertEqual(progress_after.scan_round, 3)
        self.assertEqual(
            service2._completed_frequency_rounds(detail_after),
            {1.0: 1, 2.0: 3},
            "只有最新轮自身完整有效且非保护的频点才可进入正式结果",
        )
        round3_points = [
            item for item in detail_after.points if item.point.scan_round == 3
        ]
        self.assertTrue(round3_points)
        self.assertEqual(
            {item.point.frequency_ghz for item in round3_points},
            {2.0},
        )
        self.assertTrue(
            progress_after.markers.is_frequency_group_complete(2.0, grid)
        )
        self.assertEqual(progress_after.committed_valid_points, 2)
        round3 = next(item for item in detail_after.rounds if item.scan_round == 3)
        self.assertEqual(round3.status.value, "completed")
        self.assertIsNotNone(round3.ended_at)
        round1 = next(item for item in detail_after.rounds if item.scan_round == 1)
        self.assertEqual(round1.status.value, "completed")
        round2 = next(item for item in detail_after.rounds if item.scan_round == 2)
        self.assertNotEqual(round2.status.value, "completed")
        self.assertEqual(
            reopened.read_formal_result_round(sid).scan_round, 3
        )
        self.assertTrue(service2.is_formal_result_complete())
        self.assertEqual(
            reopened.read_summary(sid).delivery_status,
            TaskDeliveryStatus.PENDING_PUBLISH,
            "新轮闭合全部频点后应允许整体驱放阶段进入 PENDING_PUBLISH",
        )
        # 进度只描述当前轮 3 的目标点；较早轮次的频点事实未复制进当前轮。
        self.assertEqual(progress_after.committed_valid_points, 2)
        self.assertEqual(progress_after.markers.completed_frequencies, (2.0,))
        self.assertFalse(progress_after.markers.is_grid_complete(grid))
        # 重复运行已完成任务保持幂等：不新增点、不改轮次/进度/交付状态。
        after_points = len(reopened.load_task(sid).points)
        after_rounds = reopened.load_task(sid).rounds
        repeated_payload = service2.run()
        self.assertEqual(repeated_payload, payload)
        self.assertEqual(len(reopened.load_task(sid).points), after_points)
        self.assertEqual(reopened.load_task(sid).rounds, after_rounds)
        self.assertEqual(
            reopened.read_summary(sid).delivery_status,
            TaskDeliveryStatus.PENDING_PUBLISH,
        )

        # 正式映射只采用各频点最新完整有效轮次：A 来自轮 1，B 来自轮 3；
        # B 的旧轮残缺探测/目标命中不混入正式映射。
        self.assertEqual(set(payload["target_mapping"]), {"1.0", "2.0"})
        self.assertEqual(set(payload["raw_points"]), {"1.0", "2.0"})
        self.assertEqual(len(payload["target_mapping"]["1.0"]), 2)
        self.assertEqual(len(payload["target_mapping"]["2.0"]), 2)
        self.assertEqual(
            [row["target_input_power_dbm"] for row in payload["target_mapping"]["1.0"]],
            [-20.0, -19.0],
        )
        self.assertEqual(
            [row["target_input_power_dbm"] for row in payload["target_mapping"]["2.0"]],
            [-20.0, -19.0],
        )
        formal_f2_sources = {
            row["source_power_dbm"] for row in payload["target_mapping"]["2.0"]
        }
        old_f2_target_sources = {
            item.values["source_power_dbm"] for item in old_f2_target_rows
        }
        self.assertFalse(
            formal_f2_sources & old_f2_target_sources,
            "旧轮中断频点目标命中不得进入正式 target_mapping",
        )
        self.assertTrue(
            all(
                row["source_power_dbm"] in {-21.0, -20.0}
                for row in payload["target_mapping"]["2.0"]
            )
        )
        formal_f2_raw_sources = {
            row["source_power_dbm"] for row in payload["raw_points"]["2.0"]
        }
        self.assertEqual(
            formal_f2_raw_sources, expected_round2_sources
        )
        self.assertFalse(
            formal_f2_raw_sources
            & (old_f2_raw_sources - expected_round2_sources),
            "旧轮中断频点非完整轮次的探测不得进入正式 raw_points",
        )
        # 旧轮次仍只读可查看且点数不变。
        old_points_after = [
            item
            for item in detail_after.points
            if item.point.scan_round == 2 and item.point.frequency_ghz == 2.0
        ]
        self.assertEqual(len(old_points_after), len(old_round_f2))
        self.assertEqual(
            len(self._points(reopened, sid, kind=POINT_KIND_DRIVER_RAW)), 8
        )
        self.assertEqual(
            len(self._points(reopened, sid, kind=POINT_KIND_TARGET)), 5
        )

    def test_formal_result_uses_latest_complete_non_protected_round_per_frequency(self):
        store = self._open_store()
        sid, grid = _make_task(
            store, frequencies=(1.0,), targets=(-20.0, -19.0)
        )
        service, _ = _build_service(store, sid, grid, _RecordingInstrument())

        def commit_complete_round(
            round_number: int,
            *,
            shift: float,
            protected: bool = False,
        ) -> None:
            status = (
                ScanRoundStatus.PROTECTION_ABORTED
                if protected
                else ScanRoundStatus.COMPLETED
            )
            scan_round = ScanRound(
                stage_task_id=sid,
                scan_round=round_number,
                status=status,
                started_at=CREATED_AT,
                ended_at=(
                    None if protected else "2026-12-25T02:03:05Z"
                ),
                protection_triggered=protected,
            )
            commit_scan_round = (
                ScanRound(
                    stage_task_id=sid,
                    scan_round=round_number,
                    status=ScanRoundStatus.IN_PROGRESS,
                    started_at=CREATED_AT,
                    ended_at=None,
                )
                if status is ScanRoundStatus.COMPLETED
                else scan_round
            )
            markers = CompletionMarkers(
                stage_task_id=sid,
                scan_round=round_number,
                completed_frequencies=(1.0,),
                completed_target_points=((1.0, -20.0), (1.0, -19.0)),
            )
            for target in (-20.0, -19.0):
                source = target - 1.0 - shift
                output = target
                raw_point = CommittedPoint(
                    point=LogicalPointIdentity(
                        stage_task_id=sid,
                        measurement_type="driver_power_mapping",
                        scan_round=round_number,
                        frequency_ghz=1.0,
                        kind=POINT_KIND_DRIVER_RAW,
                        source_power_dbm=source,
                    ),
                    values={
                        "source_power_dbm": source,
                        "driver_output_power_dbm": output,
                        "gain_db": output - source,
                        "analyzer_raw_dbm": output - 10.0,
                    },
                    valid=True,
                    complete=True,
                )
                store.commit_point(
                    sid, raw_point, markers=markers, scan_round=commit_scan_round
                )
                target_point = CommittedPoint(
                    point=LogicalPointIdentity(
                        stage_task_id=sid,
                        measurement_type="driver_power_mapping",
                        scan_round=round_number,
                        frequency_ghz=1.0,
                        target_input_dbm=target,
                        kind=POINT_KIND_TARGET,
                    ),
                    values={
                        "target_input_power_dbm": target,
                        "source_power_dbm": source,
                        "driver_output_power_dbm": output,
                        "gain_db": output - source,
                    },
                    valid=True,
                    complete=True,
                )
                store.commit_point(
                    sid, target_point, markers=markers, scan_round=commit_scan_round
                )
            if status is ScanRoundStatus.COMPLETED:
                store.save_scan_round(sid, scan_round)

        # 旧完整轮 1、新完整轮 2 都存在时取最新非保护完整轮 2。
        commit_complete_round(1, shift=0.0)
        commit_complete_round(2, shift=1.0)

        detail = store.load_task(sid)
        self.assertEqual(
            service._completed_frequency_rounds(detail), {1.0: 2}
        )
        payload = service._build_formal_payload_from_detail(detail)
        self.assertEqual(
            {
                row["source_power_dbm"]
                for row in payload["target_mapping"]["1.0"]
            },
            {-22.0, -21.0},
            "正式目标表只采用最新完整非保护轮的目标命中",
        )
        self.assertEqual(
            {row["source_power_dbm"] for row in payload["raw_points"]["1.0"]},
            {-22.0, -21.0},
            "正式原始点与目标命中来自同一完整非保护轮",
        )
        self.assertTrue(service.is_formal_result_complete())
        self.assertEqual(
            store.read_formal_result_round(sid).scan_round,
            2,
            "正式结果轮次读取选最新完整有效非保护轮",
        )
        detail = store.load_task(sid)
        current_progress = store.read_progress(sid)
        assessment = evaluate_measurement_completion(
            markers=current_progress.markers,
            grid=grid,
            progress=current_progress,
            rounds=detail.rounds,
            protection=store.read_summary(sid).protection,
            points=detail.points,
        )
        self.assertTrue(assessment.measurement_complete)
        transition = store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=sid,
                expected_current=TaskDeliveryStatus.MEASURING,
                target=TaskDeliveryStatus.PENDING_PUBLISH,
                facts=assessment.as_delivery_facts(),
            )
        )
        self.assertTrue(transition.allowed)
        self.assertEqual(
            store.read_summary(sid).delivery_status,
            TaskDeliveryStatus.PENDING_PUBLISH,
        )

    def test_one_raw_probe_cannot_support_two_nearby_target_hits(self):
        store = self._open_store()
        sid, grid = _make_task(
            store, frequencies=(1.0,), targets=(-20.0, -19.7)
        )
        service, _ = _build_service(store, sid, grid, _RecordingInstrument())
        service.commit_raw_probe(
            1.0, -20.0, -19.9, -29.0, scan_round=1, publish_realtime=False
        )
        service.commit_target_hit(
            1.0, -20.0, -20.0, -19.9, scan_round=1, publish_realtime=False
        )
        service.commit_target_hit(
            1.0, -19.7, -20.0, -19.9, scan_round=1, publish_realtime=False
        )

        self.assertFalse(service.is_formal_result_complete())
        with self.assertRaises(ResumeStoreError):
            store.read_formal_result_round(sid)
        progress = store.read_progress(sid)
        detail = store.load_task(sid)
        assessment = evaluate_measurement_completion(
            markers=progress.markers,
            grid=grid,
            progress=progress,
            rounds=detail.rounds,
            points=detail.points,
        )
        self.assertFalse(assessment.measurement_complete)
        transition = store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=sid,
                expected_current=TaskDeliveryStatus.MEASURING,
                target=TaskDeliveryStatus.PENDING_PUBLISH,
                facts=assessment.as_delivery_facts(),
            )
        )
        self.assertFalse(transition.allowed)

    def test_service_completed_frequency_rounds_requires_each_latest_completed_round(self):
        def write_points(
            directory: str,
            *,
            grid_frequencies: tuple[float, ...],
            commits: tuple[tuple[int, ScanRoundStatus, float, bool], ...],
        ):
            store = SqliteResumeStore.for_production(
                Path(directory) / "resume.sqlite3"
            )
            sid, grid = _make_task(
                store,
                frequencies=grid_frequencies,
                targets=(-20.0, -19.0),
            )
            for index, (scan_round, status, frequency, protected) in enumerate(commits):
                _commit_driver_round_frequency(
                    store,
                    sid,
                    grid,
                    scan_round=scan_round,
                    status=status,
                    frequency=frequency,
                    protected=protected,
                    close_round=(
                        status is not ScanRoundStatus.IN_PROGRESS
                        and (
                            index + 1 == len(commits)
                            or commits[index + 1][0] != scan_round
                        )
                    ),
                )
            service, _ = _build_service(
                store, sid, grid, _RecordingInstrument()
            )
            return store, sid, grid, service

        # 反例：频点 1 最新轮 1 为 IN_PROGRESS、频点 2 最新轮 2 为 COMPLETED。
        with tempfile.TemporaryDirectory() as directory:
            store, sid, grid, service = write_points(
                directory,
                grid_frequencies=(1.0, 2.0),
                commits=(
                    (1, ScanRoundStatus.IN_PROGRESS, 1.0, False),
                    (2, ScanRoundStatus.COMPLETED, 2.0, False),
                ),
            )
            detail = store.load_task(sid)
            self.assertEqual(
                service._completed_frequency_rounds(detail), {2.0: 2}
            )
            self.assertFalse(service.is_formal_result_complete())
            with self.assertRaises(MeasurementError):
                service._build_formal_payload_from_detail(detail)
            with self.assertRaises(ResumeStoreError):
                store.read_formal_result_round(sid)
            with store._transaction() as connection:
                self.assertFalse(
                    store._persisted_measurement_complete(connection, sid)
                )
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
            self.assertFalse(decision.allowed)
            self.assertEqual(
                decision.reason_code, "persisted_measurement_incomplete"
            )
            self.assertIs(
                store.read_summary(sid).delivery_status,
                TaskDeliveryStatus.MEASURING,
            )

        # 每频点最新轮未完成时即使旧轮完整也不得回退。
        with tempfile.TemporaryDirectory() as directory:
            store, sid, grid, service = write_points(
                directory,
                grid_frequencies=(1.0,),
                commits=(
                    (1, ScanRoundStatus.COMPLETED, 1.0, False),
                    (2, ScanRoundStatus.IN_PROGRESS, 1.0, False),
                ),
            )
            detail = store.load_task(sid)
            self.assertEqual(service._completed_frequency_rounds(detail), {})
            self.assertFalse(service.is_formal_result_complete())
            with self.assertRaises(ResumeStoreError):
                store.read_formal_result_round(sid)
            with store._transaction() as connection:
                self.assertFalse(
                    store._persisted_measurement_complete(connection, sid)
                )

        # 保护中止的更高轮带点时拒绝，不得回退旧完成轮。
        with tempfile.TemporaryDirectory() as directory:
            store, sid, grid, service = write_points(
                directory,
                grid_frequencies=(1.0, 2.0),
                commits=(
                    (1, ScanRoundStatus.COMPLETED, 1.0, False),
                    (2, ScanRoundStatus.COMPLETED, 2.0, False),
                    (3, ScanRoundStatus.PROTECTION_ABORTED, 1.0, True),
                ),
            )
            detail = store.load_task(sid)
            self.assertEqual(
                service._completed_frequency_rounds(detail), {2.0: 2}
            )
            self.assertFalse(service.is_formal_result_complete())
            with self.assertRaises(ResumeStoreError):
                store.read_formal_result_round(sid)
            with store._transaction() as connection:
                self.assertFalse(
                    store._persisted_measurement_complete(connection, sid)
                )

        # 全频点各自最新完整非保护轮编号不同时允许整体完成并进入 PENDING_PUBLISH。
        with tempfile.TemporaryDirectory() as directory:
            store, sid, grid, service = write_points(
                directory,
                grid_frequencies=(1.0, 2.0),
                commits=(
                    (1, ScanRoundStatus.COMPLETED, 1.0, False),
                    (2, ScanRoundStatus.COMPLETED, 2.0, False),
                ),
            )
            detail = store.load_task(sid)
            progress = store.read_progress(sid)
            self.assertEqual(
                service._completed_frequency_rounds(detail),
                {1.0: 1, 2.0: 2},
            )
            self.assertTrue(service.is_formal_result_complete())
            payload = service._build_formal_payload_from_detail(detail)
            self.assertEqual(set(payload["raw_points"]), {"1.0", "2.0"})
            self.assertEqual(set(payload["target_mapping"]), {"1.0", "2.0"})
            self.assertEqual(progress.scan_round, 2)
            self.assertEqual(progress.committed_valid_points, 2)
            self.assertEqual(progress.markers.completed_frequencies, (2.0,))
            self.assertFalse(progress.markers.is_grid_complete(grid))
            self.assertEqual(
                store.read_formal_result_round(sid).scan_round, 2
            )
            with store._transaction() as connection:
                self.assertTrue(
                    store._persisted_measurement_complete(connection, sid)
                )
            transition = store.transition_delivery_status(
                DeliveryTransitionRequest(
                    stage_task_id=sid,
                    expected_current=TaskDeliveryStatus.MEASURING,
                    target=TaskDeliveryStatus.PENDING_PUBLISH,
                    facts=evaluate_measurement_completion(
                        markers=progress.markers,
                        grid=grid,
                        progress=progress,
                        rounds=detail.rounds,
                        points=detail.points,
                    ).as_delivery_facts(),
                )
            )
            self.assertTrue(transition.allowed)
            self.assertIs(
                store.read_summary(sid).delivery_status,
                TaskDeliveryStatus.PENDING_PUBLISH,
            )

    def test_service_resume_skips_frequency_with_completed_round_and_finishes_in_new_round(self):
        with tempfile.TemporaryDirectory() as directory:
            store = SqliteResumeStore.for_production(
                Path(directory) / "resume.sqlite3"
            )
            sid, grid = _make_task(
                store,
                frequencies=(1.0, 2.0),
                targets=(-20.0, -19.0),
            )
            _commit_driver_round_frequency(
                store,
                sid,
                grid,
                scan_round=1,
                status=ScanRoundStatus.COMPLETED,
                frequency=1.0,
                close_round=True,
            )
            _commit_driver_round_frequency(
                store,
                sid,
                grid,
                scan_round=2,
                status=ScanRoundStatus.IN_PROGRESS,
                frequency=2.0,
                include_targets=False,
            )
            instrument = _RecordingInstrument(
                lambda _frequency, source: source + 1.0
            )
            service, _ = _build_service(store, sid, grid, instrument)
            self.assertEqual(
                service._completed_frequency_rounds(store.load_task(sid)),
                {1.0: 1},
            )
            payload = service.run()
            self.assertTrue(instrument.measured_frequencies)
            self.assertEqual(
                set(instrument.measured_frequencies), {2.0},
                "已有最新完整非保护轮的频点应在续测中跳过",
            )
            detail = store.load_task(sid)
            progress = store.read_progress(sid)
            self.assertEqual(
                service._completed_frequency_rounds(detail),
                {1.0: 1, 2.0: 3},
            )
            self.assertEqual(progress.scan_round, 3)

            self.assertEqual(progress.committed_valid_points, 2)
            self.assertEqual(progress.markers.completed_frequencies, (2.0,))
            self.assertFalse(progress.markers.is_grid_complete(grid))
            self.assertEqual(set(payload["target_mapping"]), {"1.0", "2.0"})
            self.assertEqual(set(payload["raw_points"]), {"1.0", "2.0"})
            self.assertEqual(
                store.read_formal_result_round(sid).scan_round, 3
            )
            self.assertEqual(
                store.read_summary(sid).delivery_status,
                TaskDeliveryStatus.PENDING_PUBLISH,
            )
            repeated = service.run()
            self.assertEqual(repeated, payload)
            self.assertEqual(
                len(store.load_task(sid).points), len(detail.points)
            )

    def test_resume_round_limit_rejects_before_hardware_actions(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=(1.0, 2.0))
        _commit_driver_round_frequency(
            store,
            sid,
            grid,
            scan_round=2**63 - 1,
            status=ScanRoundStatus.IN_PROGRESS,
            frequency=1.0,
            include_targets=False,
        )
        instrument = _RecordingInstrument()
        service, _ = _build_service(store, sid, grid, instrument)
        with self.assertRaises(MeasurementError):
            service.run()
        self.assertNotIn(("setup_driver",), instrument.operations)
        self.assertNotIn(("power_on_driver",), instrument.operations)

    def test_retry_same_target_and_source_does_not_double_count_or_formal_rows(self):
        store = self._open_store()
        sid, grid = _make_task(
            store, frequencies=(1.0,), targets=(-20.0, -19.0)
        )
        service, adapter = _build_service(store, sid, grid, _RecordingInstrument())
        self.assertIs(service.checkpoint, adapter)

        raw = service.commit_raw_probe(1.0, -31.0, -30.0, -40.0)
        self.assertTrue(raw.accepted)
        self.assertFalse(raw.idempotent_duplicate)
        duplicate_raw = service.commit_raw_probe(1.0, -31.0, -30.0, -40.0)
        self.assertIsNotNone(duplicate_raw)
        self.assertFalse(duplicate_raw.accepted)
        self.assertTrue(duplicate_raw.idempotent_duplicate)
        self.assertEqual(
            len(self._points(store, sid, kind=POINT_KIND_DRIVER_RAW)), 1
        )
        self.assertEqual(store.read_progress(sid).committed_valid_points, 0)

        # 源功率不在目标输入网格内仍是独立 driver_raw_point，不增加目标进度。
        service.commit_raw_probe(1.0, -21.0, -20.0, -30.0)
        service.commit_raw_probe(1.0, -20.0, -19.0, -29.0)
        self.assertEqual(
            len(self._points(store, sid, kind=POINT_KIND_DRIVER_RAW)), 3
        )
        self.assertEqual(store.read_progress(sid).committed_valid_points, 0)

        first = service.commit_target_hit(1.0, -20.0, -21.0, -20.0, publish_progress=False)
        self.assertTrue(first.accepted)
        second = service.commit_target_hit(1.0, -20.0, -21.0, -20.0, publish_progress=False)
        self.assertIsNotNone(second)
        self.assertTrue(second.idempotent_duplicate)
        progress = store.read_progress(sid)
        self.assertEqual(progress.committed_valid_points, 1)
        self.assertEqual(
            progress.markers.completed_target_points, ((1.0, -20.0),)
        )
        self.assertEqual(progress.markers.completed_frequencies, ())

        # 超出既有实测容差的“命中”不得提交为 driver_target_point。
        before = store.load_task(sid).points
        with self.assertRaises(Exception):
            service.commit_target_hit(1.0, -19.0, -20.0, -18.5)
        self.assertEqual(store.load_task(sid).points, before)
        self.assertEqual(store.read_progress(sid).committed_valid_points, 1)

        final = service.commit_target_hit(1.0, -19.0, -20.0, -19.0)
        self.assertTrue(final.accepted)
        progress_done = store.read_progress(sid)
        self.assertEqual(progress_done.committed_valid_points, 2)
        self.assertEqual(
            progress_done.markers.completed_frequencies, (1.0,)
        )
        self.assertEqual(
            progress_done.markers.completed_target_points,
            ((1.0, -20.0), (1.0, -19.0)),
        )

        # 完成后重试同一目标/源功率仍不重复计数，也不抛存储错误。
        after_complete = service.commit_target_hit(1.0, -19.0, -20.0, -19.0)
        self.assertIsNone(after_complete)
        after_raw = service.commit_raw_probe(1.0, -20.0, -19.0, -29.0)
        self.assertIsNone(after_raw)
        self.assertEqual(store.read_progress(sid).committed_valid_points, 2)
        self.assertEqual(
            len(self._points(store, sid, kind=POINT_KIND_TARGET)), 2
        )
        payload = service._build_formal_payload_from_detail(store.load_task(sid))
        self.assertEqual(
            [row["target_input_power_dbm"] for row in payload["target_mapping"]["1.0"]],
            [-20.0, -19.0],
        )
        self.assertEqual(len(payload["target_mapping"]["1.0"]), 2)
        self.assertEqual(len({row["source_power_dbm"] for row in payload["raw_points"]["1.0"]}), 3)

    def test_only_complete_target_grid_marks_frequency_complete_and_closes_round(self):
        store = self._open_store()
        sid, grid = _make_task(
            store, frequencies=(1.0,), targets=(-20.0, -19.0)
        )
        sink = _EventSink()
        service, _ = _build_service(
            store, sid, grid, _RecordingInstrument(), event_sink=sink
        )
        for source, output, raw in (
            (-31.0, -30.0, -40.0),
            (-21.0, -20.0, -30.0),
            (-20.0, -19.0, -29.0),
        ):
            service.commit_raw_probe(1.0, source, output, raw)

        service.commit_target_hit(1.0, -20.0, -21.0, -20.0)
        progress_one = store.read_progress(sid)
        self.assertEqual(progress_one.committed_valid_points, 1)
        self.assertEqual(progress_one.markers.completed_frequencies, ())
        self.assertFalse(
            progress_one.markers.is_frequency_group_complete(1.0, grid)
        )
        round_one = next(
            item for item in store.load_task(sid).rounds if item.scan_round == 1
        )
        self.assertEqual(round_one.status.value, "in_progress")
        self.assertIsNone(round_one.ended_at)
        with self.assertRaises(ResumeStoreError):
            store.read_formal_result_round(sid)
        self.assertFalse(service.is_formal_result_complete())
        self.assertEqual(
            store.read_summary(sid).delivery_status,
            TaskDeliveryStatus.MEASURING,
        )

        sink.clear()
        service.commit_target_hit(1.0, -19.0, -20.0, -19.0)
        progress_done = store.read_progress(sid)
        self.assertEqual(progress_done.committed_valid_points, 2)
        self.assertEqual(progress_done.markers.completed_frequencies, (1.0,))
        self.assertEqual(
            progress_done.markers.completed_target_points,
            ((1.0, -20.0), (1.0, -19.0)),
        )
        round_done = next(
            item for item in store.load_task(sid).rounds if item.scan_round == 1
        )
        self.assertEqual(round_done.status.value, "completed")
        self.assertIsNotNone(round_done.ended_at)
        self.assertEqual(
            store.read_formal_result_round(sid), round_done
        )
        self.assertEqual(
            store.read_summary(sid).delivery_status,
            TaskDeliveryStatus.PENDING_PUBLISH,
        )
        detail_done = store.load_task(sid)
        for delivery_status in (
            TaskDeliveryStatus.PENDING_PUBLISH,
            TaskDeliveryStatus.PENDING_DELIVERY,
            TaskDeliveryStatus.DELIVERY_FAILED,
            TaskDeliveryStatus.REPAIRING,
            TaskDeliveryStatus.DELIVERED,
        ):
            detail_at_status = replace(
                detail_done,
                summary=replace(
                    detail_done.summary, delivery_status=delivery_status
                ),
            )
            self.assertEqual(
                detail_at_status.formal_result_round,
                round_done,
                f"交付态 {delivery_status.value} 仍应保留正式轮次只读展示",
            )
        assessment = evaluate_measurement_completion(
            markers=progress_done.markers,
            grid=grid,
            progress=progress_done,
            rounds=detail_done.rounds,
            protection=store.read_summary(sid).protection,
            points=detail_done.points,
        )
        self.assertTrue(assessment.measurement_complete)
        self.assertTrue(service.is_formal_result_complete())
        self.assertEqual(len(sink.of_type(ProgressEvent)), 1)
        self.assertAlmostEqual(sink.of_type(ProgressEvent)[0].fraction, 1.0)

    def test_storage_failure_emits_alarm_shutdown_and_calls_safety_cleanup(self):
        for use_external_adapter in (True, False):
            with self.subTest(use_external_adapter=use_external_adapter):
                db = Path(self._tmp.name) / f"storage-{use_external_adapter}.sqlite3"
                store = SqliteResumeStore.for_production(db)
                sid, grid = _make_task(
                    store, frequencies=(1.0,), targets=(-20.0, -19.0)
                )
                seeder, _ = _build_service(
                    store, sid, grid, _RecordingInstrument()
                )
                seeder.commit_raw_probe(1.0, -31.0, -30.0, -40.0)
                seeder.commit_raw_probe(1.0, -30.0, -29.0, -39.0)
                before_progress = store.read_progress(sid)
                before_points = store.load_task(sid).points
                before_summary = store.read_summary(sid)

                sink = _EventSink()
                token = CancellationToken()
                instrument = _RecordingInstrument(
                    lambda _frequency, source: source + 1.0
                )
                cleanup = RecordingSafetyCleanup()
                if use_external_adapter:
                    adapter = PointCommitAdapter(
                        store, stage_task_id=sid, event_sink=sink
                    )
                    service, _ = _build_service(
                        store,
                        sid,
                        grid,
                        instrument,
                        event_sink=sink,
                        token=token,
                        checkpoint=adapter,
                        safety_cleanup=cleanup,
                    )
                else:
                    service, _ = _build_service(
                        store,
                        sid,
                        grid,
                        instrument,
                        event_sink=sink,
                        token=token,
                        safety_cleanup=cleanup,
                    )
                adapter = service.checkpoint
                sink.clear()

                with patch.object(
                    store,
                    "_write_progress",
                    side_effect=ResumeStoreError("injected disk write failure"),
                ):
                    with self.assertRaises(ResumeStoreError):
                        service.run()

                after_progress = store.read_progress(sid)
                self.assertEqual(store.load_task(sid).points, before_points)
                self.assertEqual(len(store.load_task(sid).points), 2)
                self.assertEqual(
                    after_progress.committed_valid_points,
                    before_progress.committed_valid_points,
                )
                self.assertEqual(after_progress.markers, before_progress.markers)
                self.assertEqual(after_progress.scan_round, before_progress.scan_round)
                self.assertEqual(
                    after_progress.last_committed, before_progress.last_committed
                )
                self.assertEqual(store.read_summary(sid).delivery_status, before_summary.delivery_status)
                self.assertIs(store.read_summary(sid).delivery_status, TaskDeliveryStatus.MEASURING)
                self.assertFalse(service.is_formal_result_complete())

                failure = adapter.last_storage_failure
                self.assertIsNotNone(failure)
                self.assertEqual(failure.last_committed, before_progress.last_committed)
                self.assertEqual(failure.progress, before_progress)
                self.assertIsNotNone(failure.point)
                self.assertEqual(failure.point.kind, POINT_KIND_DRIVER_RAW)
                self.assertTrue(token.is_cancelled)
                self.assertEqual(
                    token.reason.split(":")[0], "checkpoint_storage_failure"
                )
                error_messages = [
                    event
                    for event in sink.of_type(MessageEvent)
                    if event.level == "error"
                ]
                self.assertEqual(
                    len(error_messages), 1, "存储失败必须恰好产出一等 error 报警"
                )
                self.assertIn("last committed position", error_messages[0].message)
                self.assertEqual(sink.of_type(RealtimeDataEvent), [])
                self.assertEqual(sink.of_type(ProgressEvent), [])
                self.assertGreaterEqual(len(cleanup.calls), 1)
                self.assertGreaterEqual(instrument.rf_off_calls, 1)
                self.assertIsNotNone(service.last_cleanup_record)
                self.assertTrue(service.last_cleanup_record.succeeded)

    def test_delivery_transition_failure_emits_alarm_shutdown_and_cleans_up(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=(1.0,), targets=(-20.0,))
        sink = _EventSink()
        token = CancellationToken()
        instrument = _RecordingInstrument(lambda _frequency, source: source + 1.0)
        cleanup = RecordingSafetyCleanup()
        service, _ = _build_service(
            store,
            sid,
            grid,
            instrument,
            event_sink=sink,
            token=token,
            safety_cleanup=cleanup,
        )
        sink.clear()

        with patch.object(
            store,
            "transition_delivery_status",
            side_effect=ResumeStoreError("injected delivery transition failure"),
        ):
            with self.assertRaisesRegex(
                ResumeStoreError, "injected delivery transition failure"
            ):
                service.run()

        errors = [
            event
            for event in sink.of_type(MessageEvent)
            if event.level == "error"
        ]
        self.assertEqual(len(errors), 1)
        self.assertIn("last committed position", errors[0].message)
        self.assertTrue(token.is_cancelled)
        self.assertEqual(
            store.read_summary(sid).delivery_status,
            TaskDeliveryStatus.MEASURING,
        )
        self.assertGreaterEqual(len(cleanup.calls), 1)
        self.assertGreaterEqual(instrument.rf_off_calls, 1)
        self.assertIsNotNone(service.last_cleanup_record)
        self.assertTrue(service.last_cleanup_record.succeeded)

    def test_sqlite_transition_failure_is_reported_and_wrapped(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=(1.0,), targets=(-20.0,))
        sink = _EventSink()
        token = CancellationToken()
        instrument = _RecordingInstrument(lambda _frequency, source: source + 1.0)
        cleanup = RecordingSafetyCleanup()
        service, _ = _build_service(
            store,
            sid,
            grid,
            instrument,
            event_sink=sink,
            token=token,
            safety_cleanup=cleanup,
        )
        sink.clear()

        with patch.object(
            store,
            "transition_delivery_status",
            side_effect=ResumeStoreError("disk I/O error"),
        ):
            with self.assertRaisesRegex(ResumeStoreError, "disk I/O error"):
                service.run()

        errors = [event for event in sink.of_type(MessageEvent) if event.level == "error"]
        self.assertEqual(len(errors), 1)
        self.assertIn("last committed position", errors[0].message)
        self.assertTrue(token.is_cancelled)
        self.assertGreaterEqual(len(cleanup.calls), 1)
        self.assertIsNotNone(service.last_cleanup_record)

    def test_broken_alarm_sink_does_not_replace_store_error_or_skip_stop(self):
        class BrokenSink:
            def publish(self, _event):
                raise RuntimeError("alarm transport failed")

        store = self._open_store()
        sid, grid = _make_task(store, frequencies=(1.0,), targets=(-20.0,))
        sink = BrokenSink()
        token = CancellationToken()
        instrument = _RecordingInstrument(lambda _frequency, source: source + 1.0)
        cleanup = RecordingSafetyCleanup()
        adapter = PointCommitAdapter(store, stage_task_id=sid, event_sink=sink)
        service, _ = _build_service(
            store,
            sid,
            grid,
            instrument,
            event_sink=sink,
            token=token,
            checkpoint=adapter,
            safety_cleanup=cleanup,
        )

        with patch.object(
            store,
            "_write_progress",
            side_effect=ResumeStoreError("primary write failure"),
        ):
            with self.assertRaisesRegex(ResumeStoreError, "primary write failure"):
                service.run()

        self.assertTrue(token.is_cancelled)
        self.assertFalse(adapter.last_storage_failure_alarm_published)
        self.assertTrue(adapter.last_storage_failure.callback_errors)
        self.assertGreaterEqual(len(cleanup.calls), 1)
        self.assertIsNotNone(service.last_cleanup_record)

    def test_finalize_existing_failure_reports_and_cleans_up(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=(1.0,), targets=(-20.0,))
        _commit_driver_round_frequency(
            store,
            sid,
            grid,
            scan_round=1,
            status=ScanRoundStatus.COMPLETED,
            frequency=1.0,
        )
        sink = _EventSink()
        token = CancellationToken()
        instrument = _RecordingInstrument()
        cleanup = RecordingSafetyCleanup()
        service, _ = _build_service(
            store,
            sid,
            grid,
            instrument,
            event_sink=sink,
            token=token,
            safety_cleanup=cleanup,
        )
        sink.clear()

        with patch.object(
            store,
            "_require_current_schema_version",
            side_effect=sqlite3.OperationalError("injected finalize existing failure"),
        ):
            with self.assertRaisesRegex(
                ResumeStoreError, "injected finalize existing failure"
            ):
                service.run()

        errors = [event for event in sink.of_type(MessageEvent) if event.level == "error"]
        self.assertEqual(len(errors), 1)
        self.assertTrue(token.is_cancelled)
        self.assertEqual(instrument.measured_frequencies, [])
        self.assertGreaterEqual(len(cleanup.calls), 1)
        self.assertIsNotNone(service.last_cleanup_record)

    def test_resume_plan_read_failure_reports_stop_and_cleanup(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=(1.0,), targets=(-20.0,))
        sink = _EventSink()
        token = CancellationToken()
        instrument = _RecordingInstrument()
        cleanup = RecordingSafetyCleanup()
        service, _ = _build_service(
            store,
            sid,
            grid,
            instrument,
            event_sink=sink,
            token=token,
            safety_cleanup=cleanup,
        )
        sink.clear()

        with patch.object(
            store,
            "read_summary",
            side_effect=ResumeStoreError("injected summary read failure"),
        ):
            with self.assertRaisesRegex(ResumeStoreError, "summary read failure"):
                service.run()

        errors = [event for event in sink.of_type(MessageEvent) if event.level == "error"]
        self.assertEqual(len(errors), 1)
        self.assertTrue(token.is_cancelled)
        self.assertEqual(instrument.measured_frequencies, [])
        self.assertGreaterEqual(len(cleanup.calls), 1)
        self.assertIsNotNone(service.last_cleanup_record)

    def test_formal_completion_read_failure_is_not_reported_as_incomplete(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=(1.0,), targets=(-20.0,))
        sink = _EventSink()
        token = CancellationToken()
        service, _ = _build_service(
            store,
            sid,
            grid,
            _RecordingInstrument(),
            event_sink=sink,
            token=token,
        )
        sink.clear()

        with patch.object(
            store,
            "load_task",
            side_effect=ResumeStoreError("injected formal read failure"),
        ):
            with self.assertRaisesRegex(ResumeStoreError, "formal read failure"):
                service.is_formal_result_complete()

        errors = [event for event in sink.of_type(MessageEvent) if event.level == "error"]
        self.assertEqual(len(errors), 1)
        self.assertTrue(token.is_cancelled)

    def test_pre_cancelled_resume_records_cleanup_without_starting_instrument(self):
        store = self._open_store()
        sid, grid = _make_task(store, frequencies=(1.0,), targets=(-20.0,))
        token = CancellationToken()
        token.request_stop(reason="already cancelled")
        instrument = _RecordingInstrument()
        cleanup = RecordingSafetyCleanup()
        service, _ = _build_service(
            store,
            sid,
            grid,
            instrument,
            token=token,
            safety_cleanup=cleanup,
        )

        with self.assertRaises(MeasurementCancelled):
            service.run()

        self.assertEqual(instrument.measured_frequencies, [])
        self.assertEqual(instrument.rf_on_calls, 0)
        self.assertGreaterEqual(len(cleanup.calls), 1)
        self.assertIsNotNone(service.last_cleanup_record)
        self.assertTrue(service.last_cleanup_record.succeeded)

    def test_protection_read_only_and_stage_identity_reject_before_instrument(self):
        store = self._open_store()
        sid, grid = _make_task(
            store, frequencies=(1.0,), targets=(-20.0, -19.0)
        )
        seed, _ = _build_service(store, sid, grid, _RecordingInstrument())
        seed.commit_raw_probe(1.0, -31.0, -30.0, -40.0)

        readonly = self._open_store(read_only=True)
        instrument = _RecordingInstrument()
        service, _ = _build_service(readonly, sid, grid, instrument)
        with self.assertRaises(Exception):
            service.run()
        self.assertEqual(instrument.measured_frequencies, [])

        other_sid = build_stage_task_id(OTHER_RUN_ID, "driver_mapping")
        adapter = PointCommitAdapter(store, stage_task_id=other_sid)
        with self.assertRaises(ValueError):
            _build_service(
                store, sid, grid, _RecordingInstrument(), checkpoint=adapter
            )

    def test_use_case_resume_saves_one_formal_result_from_completed_rounds(self):
        store = self._open_store()
        sid, grid = _make_task(
            store, frequencies=(1.0,), targets=(-20.0,)
        )
        instrument = _RecordingInstrument(lambda _frequency, source: source + 0.5)
        counter = {"count": 0}
        original_measure = instrument.measure_power_with_average

        def fail_third_measurement():
            counter["count"] += 1
            if counter["count"] == 3:
                raise RuntimeError("通信中断")
            return original_measure()

        instrument.measure_power_with_average = fail_third_measurement
        first_uc, first_recorder, first_repo, _ = _build_use_case(
            store, sid, grid, instrument
        )
        with self.assertRaisesRegex(RuntimeError, "通信中断"):
            first_uc.measure_all_frequencies()
        self.assertEqual(first_repo.calls, [])

        reopened = self._open_store()
        instrument2 = _RecordingInstrument(lambda _frequency, source: source + 0.5)
        second_uc, second_recorder, second_repo, _ = _build_use_case(
            reopened, sid, grid, instrument2
        )
        result = second_uc.measure_all_frequencies()
        self.assertEqual(result.status.value, "completed")
        self.assertEqual(len(second_repo.calls), 1)
        self.assertEqual(second_repo.calls[0][0], MeasurementStage.DRIVER_MAPPING)
        saved = second_repo.calls[0][1]
        self.assertEqual(
            saved.target_points[0].target_input_power_dbm, -20.0
        )
        self.assertEqual(
            [stage for stage, _reference, _kwargs in second_recorder.completed],
            ["driver_mapping"],
        )
        self.assertEqual(first_recorder.completed, [])
        self.assertTrue(second_uc._service.is_formal_result_complete())
        progress = reopened.read_progress(sid)
        self.assertEqual(progress.scan_round, 2)
        self.assertEqual(progress.committed_valid_points, 1)
        self.assertEqual(progress.markers.completed_frequencies, (1.0,))
        self.assertEqual(
            reopened.read_formal_result_round(sid).scan_round, 2
        )


if __name__ == "__main__":
    unittest.main()
