"""S2.4 主功放逐功率点提交、压缩早停闭合与保护隔离、跨轮选择与进度语义测试。"""

from __future__ import annotations

import inspect
import tempfile
import unittest
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from application.dto.measurement_events import (
    MessageEvent,
    ProgressEvent,
    RealtimeDataEvent,
    StoppedEvent,
)
from application.dto.resume import CreateResumeTaskRequest, DeliveryTransitionRequest, FrozenDocument, FrozenDocumentKind, ResumeSafetyCheckRequest
from application.errors import MeasurementError
from application.measurements.amplifier_service import (
    AmplifierMeasurementService,
    AmplifierProtectionError,
)
from application.measurements.amplifier_test import AmplifierMeasurementUseCase
from application.ports.cancellation import CancellationToken, MeasurementCancelled
from application.ports.resume_store import ResumeStoreError
from application.ports.stage_result_repository import MeasurementStage
from domain.measurement.values import Frequency, PowerDbm
from domain.run.models import ArtifactKind
from domain.resume.models import (
    AttemptOutcome,
    AttemptRecord,
    CommittedPoint,
    CompletionMarkers,
    InterruptionKind,
    InterruptionRecord,
    LogicalPointIdentity,
    PlannedMeasurementGrid,
    ProtectionRecord,
    RecoveryRecord,
    ResumeEvent,
    ResumeFacts,
    ResumeLifecycleState,
    ScanRound,
    ScanRoundStatus,
    StageTaskIdentity,
    TaskDeliveryStatus,
    build_stage_task_id,
    determine_resume_start,
    evaluate_measurement_completion,
    evaluate_resume_transition,
    select_formal_result_round,
)
from infrastructure.persistence.resume_files import build_stage_config_document_body
from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore
from tests.contract_doubles import RecordingStageRecorder, amplifier_inputs
from tests.fakes import MainAmplifierPowerTestDouble, safety_cleanup_for


RUN_ID = "20261223T010203Z_abcd1234"
CREATED_AT = "2026-12-23T01:02:03Z"
ROUND_STARTED = "2026-12-23T01:02:04Z"
CONFIG_BODY = build_stage_config_document_body(
    {
        "schema_version": 1,
        "run_id": RUN_ID,
        "test_plan": {"schema_version": "1.1"},
        "run_mapping": {"schema_version": "1.1"},
    },
    {"schema_version": 1, "signal_generator": {"resource": "SIM::SG"}},
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _accepted_kwargs(callable_obj: Any, values: dict[str, Any]) -> dict[str, Any]:
    """按目标类显式声明形参过滤关键字（使同一用例可在基线代码上跑出行为反例）。"""
    parameters = inspect.signature(callable_obj).parameters
    return {key: value for key, value in values.items() if key in parameters}


def _make_inputs(
    *,
    frequencies: tuple[float, ...] = (1.0,),
    powers: tuple[float, ...] = (-20.0, -15.0, -10.0, -5.0, 0.0, 5.0),
    compression_db: float = 3.0,
    max_input_power_dbm: float = 50.0,
):
    base = amplifier_inputs(
        frequency_ghz=frequencies[0],
        start_power_dbm=powers[0],
        stop_power_dbm=powers[-1],
        step_db=1.0,
        compression_db=compression_db,
        attenuator_db=0.0,
        max_input_power_dbm=max_input_power_dbm,
        supplies=(("PS1", "CH1"), ("PS2", "CH2")),
        drain=("PS2", "CH2"),
    )
    # 显式功率表通过 power_scan_plans 单段或等步长保证数量精确；用等步长构造 powers。
    if len(powers) >= 2:
        step = round(powers[1] - powers[0], 6)
        assert all(abs((powers[i + 1] - powers[i]) - step) < 1e-6 for i in range(len(powers) - 1)), (
            "测试 powers 需为等差序列"
        )
        base = replace(
            base,
            power_scan_schedule=replace(
                base.power_scan_schedule,
                plans=(
                    replace(
                        base.power_scan_schedule.plans[0],
                        start=PowerDbm(powers[0]),
                        stop=PowerDbm(powers[-1]),
                        step=type(base.power_scan_schedule.plans[0].step)(step),
                    ),
                ),
            ),
        )
    else:
        base = replace(
            base,
            power_scan_schedule=replace(
                base.power_scan_schedule,
                plans=(
                    replace(
                        base.power_scan_schedule.plans[0],
                        start=PowerDbm(powers[0]),
                        stop=PowerDbm(powers[0]),
                        step=type(base.power_scan_schedule.plans[0].step)(1.0),
                    ),
                ),
            ),
        )
    return replace(base, frequencies=tuple(Frequency.from_ghz(f) for f in frequencies))


def _loss_for(inputs) -> dict[str, Any]:
    return {
        "cable_losses": {
            frequency.key: {"cable1": 0.0, "cable2": 0.0, "cable3": 0.0, "cable4": 0.0}
            for frequency in inputs.frequencies
        }
    }


class _Sink:
    def __init__(self):
        self.events: list[Any] = []
        self.on_publish = None

    def publish(self, event: Any) -> None:
        self.events.append(event)
        if self.on_publish is not None:
            self.on_publish(event)

    def of_type(self, event_type: type) -> list[Any]:
        return [item for item in self.events if isinstance(item, event_type)]


class _PowerRecoveryPort:
    def __init__(self):
        self.confirm_rf_calls = 0
        self.recover_calls: list[str] = []

    def confirm_rf_off(self) -> None:
        self.confirm_rf_calls += 1

    def recover_power_supply(self, supply_id, *, report=None, check_cancelled=None, verify_bias=True):
        self.recover_calls.append(supply_id)
        if report is not None:
            report("reconnecting", "重连电源", 1, 1)


class _Instrument(MainAmplifierPowerTestDouble):
    """可控离线仪器：按频点/下发源功率或调用序号返回设定增益曲线，记录全部动作。"""

    def __init__(
        self,
        *,
        gain_for=None,
        on_sample=None,
        fail_measure_at: int | None = None,
        fail_error: BaseException | None = None,
    ):
        self.signal_gen = object()
        self.gain_for = gain_for or (lambda freq, index, sg_power: 20.0)
        self.on_sample = on_sample
        self.fail_measure_at = fail_measure_at
        self.fail_error = fail_error or RuntimeError("模拟频谱仪通信异常")
        self.power_history: list[float] = []
        self.frequencies_set: list[float] = []
        self.measured_points: list[tuple[float, float]] = []
        self._last_sg_power = -40.0
        self._current_frequency = 1.0
        self._sweep_index = 0
        self.rf_on_calls = 0
        self.rf_off_calls = 0
        self.power_on_calls = 0
        self.power_off_calls = 0
        self.close_calls = 0
        self.actions: list[str] = []
        self.cleanup = safety_cleanup_for(self)

    def reset_sweep_index(self) -> None:
        self._sweep_index = 0

    def setup_driver_amplifier_power(self):
        self.actions.append("setup_driver")

    def setup_dut_power(self):
        self.actions.append("setup_dut")

    def power_on_sequence(self):
        self.power_on_calls += 1
        self.actions.append("power_on")

    def set_power(self, power: float):
        self._last_sg_power = float(power)
        self.power_history.append(float(power))

    def set_frequency(self, frequency: float):
        self._current_frequency = float(frequency)
        self.frequencies_set.append(float(frequency))
        self._sweep_index = 0

    def set_center_frequency(self, frequency: float):
        pass

    def set_span(self, span: float):
        pass

    def rf_output_on(self):
        self.rf_on_calls += 1
        self.actions.append("rf_on")

    def rf_output_off(self):
        self.rf_off_calls += 1
        self.actions.append("rf_off")

    def measure_power_with_average(self) -> float:
        index = self._sweep_index
        if self.fail_measure_at is not None and self.rf_on_calls and (
            len(self.measured_points) + 1 == self.fail_measure_at
        ):
            raise self.fail_error
        gain = float(self.gain_for(self._current_frequency, index, self._last_sg_power))
        output = self._last_sg_power + gain
        self.measured_points.append((self._current_frequency, self._last_sg_power))
        self._sweep_index += 1
        if self.on_sample is not None:
            self.on_sample(self._current_frequency, index)
        return output

    def read_voltage(self, _supply_id, _channel) -> float:
        return 10.0

    def read_current(self, _supply_id, _channel) -> float:
        return 0.2

    def power_off_sequence(self):
        self.power_off_calls += 1
        self.actions.append("power_off")

    def power_on_driver(self):
        self.actions.append("power_on_driver")

    def power_off_driver(self):
        self.actions.append("power_off_driver")

    def close_all(self, close_rf=False):
        self.close_calls += 1
        self.actions.append("close_all")
        return []


class _StageResultRepository:
    def __init__(self, cable_losses: dict[str, Any] | None = None):
        self.saved: list[Any] = []
        self._cable_losses = cable_losses or {
            "1.0": {"cable1": 0.0, "cable2": 0.0, "cable3": 0.0, "cable4": 0.0}
        }

    def load(self, stage, path):
        from tests.contract_doubles import loaded_stage_result

        return loaded_stage_result(stage, cable_losses=self._cable_losses)

    def save(self, stage, result):
        from application.ports.stage_result_repository import MeasurementStage, StageResultReference

        target = MeasurementStage(stage)
        reference = StageResultReference(
            stage=target,
            measurement_id=result.measurement_id or "20261223T010203Z_test01",
            path=Path("test_results") / target.value / f"{result.measurement_id or 'x'}.json",
            sha256="a" * 64,
            size_bytes=1,
        )
        self.saved.append(reference)
        return reference


class _ArtifactStore:
    def __init__(self):
        self.calls: list[Any] = []

    def save(self, stage, measurement_id, kind, result):
        from application.ports.stage_artifacts import StageArtifactReference

        self.calls.append((stage, measurement_id, kind))
        return StageArtifactReference(
            stage=MeasurementStage(stage),
            measurement_id=measurement_id,
            kind=ArtifactKind(kind),
            path=Path("test_results") / "amplifier" / f"{measurement_id}_{kind}.bin",
            sha256="b" * 64,
            size_bytes=1,
        )


class _Archival:
    def __init__(self):
        self.calls = 0

    def archive(self, *args, **kwargs):
        self.calls += 1
        raise AssertionError("保护/未完成场景绝不应归档")


def _make_store(directory: Path, grid: PlannedMeasurementGrid) -> tuple[SqliteResumeStore, str]:
    store = SqliteResumeStore(Path(directory) / "resume.sqlite3")
    sid = grid.stage_task_id
    store.create_task(
        CreateResumeTaskRequest(
            identity=StageTaskIdentity.create(RUN_ID, "amplifier"),
            grid=grid,
            created_at=CREATED_AT,
            frozen_documents=(
                FrozenDocument(
                    stage_task_id=sid,
                    kind=FrozenDocumentKind.CONFIG,
                    schema_version="stage-config/1.0",
                    body=CONFIG_BODY,
                ),
            ),
        )
    )
    return store, sid


def _planned_grid(sid: str, inputs) -> PlannedMeasurementGrid:
    try:
        from application.measurements.amplifier_scan_plan import planned_amplifier_grid
    except ImportError:
        return PlannedMeasurementGrid(
            stage_task_id=sid,
            stage="amplifier",
            frequencies=tuple(float(f.ghz) for f in inputs.frequencies),
            power_points_dbm=tuple(float(p.dbm) for p in inputs.target_input_powers),
        )

    return planned_amplifier_grid(inputs, sid)


def _service(
    inputs,
    instrument: _Instrument,
    store: SqliteResumeStore | None,
    sid: str | None,
    grid: PlannedMeasurementGrid | None,
    *,
    token: CancellationToken | None = None,
    sink: _Sink | None = None,
    result_repository=None,
    explicit_continue: bool = True,
    safety_passed: bool = True,
    extra_service_kwargs: dict[str, Any] | None = None,
) -> AmplifierMeasurementService:
    values: dict[str, Any] = {
        "run_id": RUN_ID,
        "safety_cleanup": instrument.cleanup,
        "event_sink": sink,
        "cancellation_token": token,
        "sleep_fn": lambda _s: None,
        "settle_delay_s": 0.0,
        "owns_measurement_port": True,
        "result_repository": result_repository,
        "resume_store": store,
        "stage_task_id": sid,
        "grid": grid,
        "resume_safety_check_passed": safety_passed,
        "resume_explicit_continue": explicit_continue,
    }
    values.update(extra_service_kwargs or {})
    base_keys = {
        "run_id", "safety_cleanup", "event_sink", "cancellation_token", "sleep_fn",
        "settle_delay_s", "owns_measurement_port", "result_repository", "cleanup_events",
    }
    parameters = inspect.signature(AmplifierMeasurementService.__init__).parameters
    kwargs = {
        key: value for key, value in values.items()
        if key in base_keys or key in parameters
    }
    return AmplifierMeasurementService(inputs, instrument, _loss_for(inputs), None, **kwargs)


def _use_case(
    inputs,
    instrument: _Instrument,
    store: SqliteResumeStore | None,
    sid: str | None,
    grid: PlannedMeasurementGrid | None,
    *,
    token: CancellationToken | None = None,
    sink: _Sink | None = None,
    explicit_continue: bool = True,
    safety_passed: bool = True,
):
    recorder = RecordingStageRecorder(RUN_ID)
    stage_repo = _StageResultRepository(cable_losses=_loss_for(inputs)["cable_losses"])
    artifacts = _ArtifactStore()
    from application.dto import AmplifierMeasurementRequest
    from tests.contract_doubles import MappingInputReader

    configuration = {
        "test_frequencies": [f.ghz for f in inputs.frequencies],
        "attenuator": {"type": "0dB"},
        "signal_source": {"start_power": -20, "stop_power": -20, "step": 1},
        "compression_point": {"type": "3dB"},
        "driver_mode": {"enabled": False},
        "power_supply_assignment": {"dut_amplifier": {"supplies": {}}},
        "dut_config": {"max_input_power": 50},
    }
    request = AmplifierMeasurementRequest(
        configuration=configuration,
        context=SimpleNamespace(run_id=RUN_ID),
        run_directory=Path(tempfile.gettempdir()) / "s24_unused_run_dir",
        measurement_port=instrument,
        inputs=inputs,
        stage_recorder=recorder,
        safety_cleanup=instrument.cleanup,
        cancellation_token=token,
        result_repository=SimpleNamespace(save=lambda result, **kw: SimpleNamespace(run_directory=Path("unused"))),
        input_reader=MappingInputReader(cable_loss=_loss_for(inputs)),
        stage_result_repository=stage_repo,
        stage_artifact_repository=artifacts,
        cable_loss_path=Path("test_results/cable_loss/20260101T000000Z_abcd.json"),
        safety_options={"owns_measurement_port": True},
        event_sink=sink,
        configuration_snapshot={"frequencies": [f.ghz for f in inputs.frequencies]},
    )
    uc_kwargs = _accepted_kwargs(
        AmplifierMeasurementUseCase.__init__,
        {
            "sleep_fn": lambda _s: None,
            "resume_store": store,
            "stage_task_id": sid,
            "grid": grid,
            "resume_safety_check_passed": safety_passed,
            "resume_explicit_continue": explicit_continue,
        },
    )
    use_case = AmplifierMeasurementUseCase(request, **uc_kwargs)
    # 禁用真实磁盘归档入口；保护/未完成时也不应触达。
    use_case.archival_service = None
    return use_case, recorder, stage_repo, artifacts


def _amp_point(
    sid: str,
    *,
    scan_round: int,
    frequency: float,
    power: float,
    gain: float = 20.0,
    compression_db: float | None = None,
) -> CommittedPoint:
    values: dict[str, Any] = {
        "target_input_power_dbm": float(power),
        "input_power_dut_dbm": float(power),
        "output_power_dut_dbm": float(power) + float(gain),
        "gain_db": float(gain),
    }
    if compression_db is not None:
        values["compression_db"] = float(compression_db)
    return CommittedPoint(
        point=LogicalPointIdentity(
            stage_task_id=sid,
            measurement_type="amplifier",
            scan_round=scan_round,
            frequency_ghz=float(frequency),
            power_dbm=float(power),
        ),
        values=values,
        valid=True,
        complete=True,
    )


def _closed_round(sid: str, scan_round: int, frequency: float) -> ScanRound:
    return ScanRound(
        stage_task_id=sid,
        scan_round=scan_round,
        status=ScanRoundStatus.COMPLETED,
        started_at=ROUND_STARTED,
        ended_at=_utc_now(),
        protection_triggered=False,
    )


def _commit_freq(
    store: SqliteResumeStore,
    sid: str,
    *,
    scan_round: int,
    frequency: float,
    powers: tuple[float, ...],
    closed: bool,
    gain: float = 20.0,
    compression_db: float | None = None,
) -> None:
    total = len(powers)
    for index, power in enumerate(powers):
        is_last = index == total - 1
        closes = closed and is_last
        rnd = ScanRound(
            stage_task_id=sid,
            scan_round=scan_round,
            status=ScanRoundStatus.COMPLETED if closes else ScanRoundStatus.IN_PROGRESS,
            started_at=ROUND_STARTED,
            ended_at=_utc_now() if closes else None,
            protection_triggered=False,
        )
        markers = CompletionMarkers(
            stage_task_id=sid,
            scan_round=scan_round,
            completed_frequencies=(float(frequency),) if closes else (),
        )
        store.commit_point(
            sid,
            _amp_point(
                sid,
                scan_round=scan_round,
                frequency=frequency,
                power=power,
                gain=gain,
                compression_db=compression_db,
            ),
            markers=markers,
            scan_round=rnd,
        )


def _custom_scan_plans(inputs, overrides: dict[float, list[Any]]):
    from application.measurements.amplifier_scan_plan import plan_amplifier_run_points

    plans = dict(
        plan_amplifier_run_points(
            inputs,
            loss_table=_loss_table_for(inputs),
            driver_targets={},
        )
    )
    for key, value in overrides.items():
        matched = next(f for f in inputs.frequencies if abs(f.ghz - key) <= 1e-9)
        plans[matched] = tuple(value)
    return plans


def _loss_table_for(inputs):
    from domain.measurement.values import CableLossTable

    return CableLossTable.from_mapping(
        _loss_for(inputs)["cable_losses"], source="cable_losses"
    )


def _clear_protection(store: SqliteResumeStore, sid: str) -> ProtectionRecord:
    summary = store.read_summary(sid)
    old = summary.protection
    assert old is not None
    cleared = ProtectionRecord(
        stage_task_id=sid,
        triggered=True,
        active=False,
        operator_cleared=True,
        trigger_reason=old.trigger_reason,
        triggered_round=old.triggered_round,
        triggered_point=old.triggered_point,
        cleared_at=_utc_now(),
    )
    store.save_protection(sid, cleared)
    return cleared


class AmplifierS24PointCommitTests(unittest.TestCase):
    def test_each_sampled_power_point_is_committed_immediately_with_round_facts(self):
        inputs = _make_inputs(frequencies=(1.0, 2.0), powers=(-20.0, -15.0, -10.0, -5.0))
        sid = build_stage_task_id(RUN_ID, "amplifier")
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            store, sid = _make_store(tmp, grid)
            instrument = _Instrument()
            observed_counts: list[int] = []
            real_commit = store.commit_point

            def spy_commit(*args, **kwargs):
                result = real_commit(*args, **kwargs)
                observed_counts.append(len(store.load_task(sid).points))
                return result

            sink = _Sink()
            service = _service(inputs, instrument, store, sid, grid, sink=sink)
            with patch.object(store, "commit_point", side_effect=spy_commit):
                payload = service.run()

            # 逐点提交：第 k 次写库时库内恰好已有 k 个点。
            self.assertEqual(observed_counts, [1, 2, 3, 4, 5, 6, 7, 8])
            detail = store.load_task(sid)
            rounds = sorted(detail.rounds, key=lambda item: item.scan_round)
            self.assertEqual(len(rounds), 2, "两个频点各自使用独立扫描轮次")
            self.assertTrue(all(rnd.status is ScanRoundStatus.COMPLETED for rnd in rounds))
            self.assertEqual(len(payload["results"]), 2)
            summary = store.read_summary(sid)
            self.assertIs(
                summary.delivery_status,
                TaskDeliveryStatus.PENDING_PUBLISH,
                "全部频点闭合后服务端应完成 MEASURING -> PENDING_PUBLISH",
            )
            # 提交模式实时数据事件由提交适配器在落库成功后发出：8 次、不重复。
            self.assertEqual(len(sink.of_type(RealtimeDataEvent)), 8)
    def test_uncommitted_points_are_not_saved_and_incomplete_round_is_visible_after_reopen(self):
        inputs = _make_inputs(frequencies=(1.0, 2.0), powers=(-20.0, -15.0, -10.0, -5.0))
        sid = build_stage_task_id(RUN_ID, "amplifier")
        db_path = None
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            store, sid = _make_store(tmp, grid)
            db_path = store.database_path if hasattr(store, "database_path") else None
            instrument = _Instrument()
            token = CancellationToken()
            sink = _Sink()
            committed_seen = {"n": 0}

            def stop_after_second(event):
                if isinstance(event, RealtimeDataEvent):
                    committed_seen["n"] += 1
                    if committed_seen["n"] == 2:
                        token.request_stop(reason="模拟中断")

            sink.on_publish = stop_after_second
            service = _service(inputs, instrument, store, sid, grid, token=token, sink=sink)
            with self.assertRaises(MeasurementCancelled):
                service.run()
            self.assertGreaterEqual(instrument.rf_off_calls, 1)
            self.assertGreaterEqual(instrument.power_off_calls, 1)
            reopened = SqliteResumeStore(Path(tmp) / "resume.sqlite3")
            detail = reopened.load_task(sid)
            self.assertEqual(len(detail.points), 2, "中断前已提交的 2 个功率点重开必须可见")
            self.assertEqual(
                {p.point.frequency_ghz for p in detail.points}, {1.0}
            )
            # 频点 1 未完成：没有任何轮次闭合 1.0 GHz，正式结果守卫拒绝放行。
            with self.assertRaises(ResumeStoreError):
                reopened.read_formal_result_rounds(sid)
            assessment = evaluate_measurement_completion(
                markers=reopened.read_progress(sid).markers,
                grid=grid,
                progress=reopened.read_progress(sid),
                rounds=detail.rounds,
                points=detail.points,
            )
            self.assertFalse(assessment.measurement_complete)


class AmplifierS24CompressionAndClosureTests(unittest.TestCase):
    def test_early_stop_closes_frequency_without_tail_and_next_frequency_starts_cleanly(self):
        powers = (-20.0, -15.0, -10.0, -5.0, 0.0, 5.0)
        inputs = _make_inputs(frequencies=(1.0, 2.0, 3.0), powers=powers, compression_db=3.0)
        sid = build_stage_task_id(RUN_ID, "amplifier")
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            store, sid = _make_store(tmp, grid)
            def gain_curve(freq, index, sg_power):
                # 2 GHz 在 index=3（第 4 个采样点）压缩 4.5 dB >= 3 dB 触发早停；其余不压缩。
                if abs(freq - 2.0) < 1e-9 and index >= 3:
                    return 20.0 - 4.5
                return 20.0

            instrument = _Instrument(gain_for=gain_curve)
            use_case_sink = _Sink()
            use_case, recorder, stage_repo, artifacts = _use_case(
                inputs, _Instrument(gain_for=gain_curve), store, sid, grid, sink=use_case_sink
            )
            use_case._service.event_sink = use_case_sink
            # 用同一 store 通过用例端到端发布一次正式结果。
            result = use_case.measure_all_frequencies()

            detail = store.load_task(sid)
            self.assertEqual(len(detail.rounds), 3)
            closed_by_freq = {}
            for rnd in detail.rounds:
                pts = [
                    p for p in detail.points
                    if p.point.scan_round == rnd.scan_round and p.point.kind == "target"
                ]
                if rnd.is_valid_completed:
                    closed_by_freq[round(pts[0].point.frequency_ghz, 6)] = (rnd, pts)
            self.assertEqual(set(closed_by_freq), {1.0, 2.0, 3.0})
            f1_pts = sorted(p.point.power_dbm for p in closed_by_freq[1.0][1])
            f2_pts = sorted(p.point.power_dbm for p in closed_by_freq[2.0][1])
            f3_pts = sorted(p.point.power_dbm for p in closed_by_freq[3.0][1])
            self.assertEqual(f1_pts, list(powers))
            self.assertEqual(f2_pts, list(powers[:4]), "压缩早停频点只含前 4 个实测点，绝不补写尾部点")
            self.assertEqual(f3_pts, list(powers))
            # 显式持久完成标记：频点 2 早停轮的 CompletionMarkers.completed_frequencies 含 2.0。
            stored_markers = store.read_completion_markers(sid)
            self.assertIn(2.0, stored_markers[closed_by_freq[2.0][0].scan_round].completed_frequencies)
            # 提交模式下进度事件序列无回退（单调不减或相等）。
            # 提交模式下进度事件序列不回退（单调不减）。
            committed_progress_values = [e.fraction for e in use_case_sink.of_type(ProgressEvent)]
            self.assertTrue(committed_progress_values, "提交模式下应发布持久进度事件")
            self.assertEqual(
                committed_progress_values,
                sorted(committed_progress_values),
                "提交模式下持久进度事件序列不得回退",
            )
            # 正式结果曲线同样只有 4 个点，不混入未采样功率点。
            self.assertEqual(len(result.frequencies), 3)
            f2_result = next(item for item in result.frequencies if item.frequency_ghz == "2.0")
            self.assertEqual(len(f2_result.sweep_data["gain"]), 4)
            self.assertEqual(len(stage_repo.saved), 1)
            self.assertEqual(recorder.completed_runs, 1)

            # 单独验证补发频点边界进度（legacy 无 checkpoint 路径下的频点 2 结尾进度 2/3）。
            inst2 = _Instrument(gain_for=gain_curve)
            sink2 = _Sink()
            svc2 = _service(inputs, inst2, None, None, None, sink=sink2)
            svc2.run()
            fractions = [round(e.fraction, 6) for e in sink2.of_type(ProgressEvent)]
            self.assertIn(round(2.0 / 3.0, 6), fractions)
    def test_short_grid_and_partial_early_stop_closure_rules(self):
        try:
            from domain.resume.models import (
                amplifier_frequency_round_closure_valid,
                select_amplifier_formal_rounds,
            )
        except ImportError as error:
            self.fail(f"缺少 S2.4 主功放闭合/选轮领域函数: {error}")

        for powers in ((-20.0,), (-20.0, -15.0)):
            inputs = _make_inputs(frequencies=(1.0, 2.0), powers=powers)
            sid = build_stage_task_id(RUN_ID, "amplifier")
            grid = _planned_grid(sid, inputs)
            r1 = _closed_round(sid, 1, 1.0)
            full_pts = tuple(
                _amp_point(sid, scan_round=1, frequency=f, power=p)
                for f in grid.frequencies for p in powers
            )
            self.assertTrue(
                amplifier_frequency_round_closure_valid(
                    full_pts, frequency_ghz=1.0, scan_round=1, grid=grid, closed=True, protected=False
                )
            )
            # 少 1 点未扫满：短网格绝不闭合。
            partial = (
                tuple(
                    _amp_point(sid, scan_round=1, frequency=f, power=powers[0])
                    for f in grid.frequencies
                )
                if len(powers) >= 2
                else ()
            )
            self.assertFalse(
                amplifier_frequency_round_closure_valid(
                    partial, frequency_ghz=1.0, scan_round=1, grid=grid, closed=True, protected=False
                )
            )
            markers = {1: CompletionMarkers(stage_task_id=sid, scan_round=1, completed_frequencies=(1.0, 2.0))}
            from domain.resume.models import ResumeContractError

            with self.assertRaises(ResumeContractError):
                select_amplifier_formal_rounds(
                    (r1,), partial, grid, markers_by_round=markers, require_markers=True
                )

    def test_three_points_or_wrong_formula_or_non_prefix_never_close_with_forged_markers(self):
        powers = (-20.0, -15.0, -10.0, -5.0, 0.0)
        inputs = _make_inputs(frequencies=(1.0,), powers=powers, compression_db=3.0)
        sid = build_stage_task_id(RUN_ID, "amplifier")
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            store, sid = _make_store(tmp, grid)
            # 反例 1：只 3 点却伪造 COMPLETED + marker，不允许闭合发布。
            _commit_freq(store, sid, scan_round=1, frequency=1.0, powers=powers[:3], closed=True, gain=15.0, compression_db=3.0)
            self.assertTrue(self._check_not_publishable(store, sid, grid))
            self.assertIs(store.read_summary(sid).delivery_status, TaskDeliveryStatus.MEASURING)
            with self.assertRaises(ResumeStoreError):
                store.read_formal_result_rounds(sid)

            # 反例 2：4 点非连续前缀（跳过 -15.0），伪造 COMPLETED + marker。
            non_prefix_dir = Path(tmp) / "non_prefix_case"
            non_prefix_dir.mkdir()
            store2, _ = _make_store(non_prefix_dir, grid)
            np_powers = (powers[0], powers[2], powers[3], powers[4])
            for index, power in enumerate(np_powers):
                is_last = index == len(np_powers) - 1
                rnd = ScanRound(
                    stage_task_id=sid,
                    scan_round=1,
                    status=ScanRoundStatus.COMPLETED if is_last else ScanRoundStatus.IN_PROGRESS,
                    started_at=ROUND_STARTED,
                    ended_at=_utc_now() if is_last else None,
                    protection_triggered=False,
                )
                store2.commit_point(
                    sid,
                    _amp_point(sid, scan_round=1, frequency=1.0, power=power, gain=10.0, compression_db=3.0),
                    markers=CompletionMarkers(
                        stage_task_id=sid,
                        scan_round=1,
                        completed_frequencies=(1.0,) if is_last else (),
                    ),
                    scan_round=rnd,
                )
            self.assertTrue(self._check_not_publishable(store2, sid, grid))

            # 反例 3：第 4 点增益压缩差不足 compression_db（差 1 dB < 3 dB）不闭合。
            weak_dir = Path(tmp) / "weak_compression_case"
            weak_dir.mkdir()
            store3, _ = _make_store(weak_dir, grid)
            _commit_freq(
                store3, sid, scan_round=1, frequency=1.0,
                powers=powers[:4], closed=True, gain=19.0, compression_db=3.0,
            )
            # 覆盖最后一点 gain=18（基线 20 - 18 = 2 dB < 3 dB）通过新轮写入验证。
            store4, _ = _make_store((Path(tmp) / "weak2").mkdir() or (Path(tmp) / "weak2"), grid)
            w_powers = tuple(zip(powers[:4], (20.0, 20.0, 20.0, 18.0)))
            for index, (power, gain) in enumerate(w_powers):
                is_last = index == len(w_powers) - 1
                rnd = ScanRound(
                    stage_task_id=sid,
                    scan_round=1,
                    status=ScanRoundStatus.COMPLETED if is_last else ScanRoundStatus.IN_PROGRESS,
                    started_at=ROUND_STARTED,
                    ended_at=_utc_now() if is_last else None,
                    protection_triggered=False,
                )
                store4.commit_point(
                    sid,
                    _amp_point(sid, scan_round=1, frequency=1.0, power=power, gain=gain, compression_db=3.0),
                    markers=CompletionMarkers(
                        stage_task_id=sid,
                        scan_round=1,
                        completed_frequencies=(1.0,) if is_last else (),
                    ),
                    scan_round=rnd,
                )
            self.assertTrue(self._check_not_publishable(store4, sid, grid))

    @staticmethod
    def _check_not_publishable(store, sid, grid) -> bool:
        # 返回 True 表示“确实被拒绝发布”；若被允许则返回 False 触发断言失败。
        from domain.resume.models import ResumeContractError

        try:
            decision = store.transition_delivery_status(
                DeliveryTransitionRequest(
                    stage_task_id=sid,
                    expected_current=TaskDeliveryStatus.MEASURING,
                    target=TaskDeliveryStatus.PENDING_PUBLISH,
                    facts=evaluate_measurement_completion(
                        markers=store.read_progress(sid).markers,
                        grid=grid,
                        progress=store.read_progress(sid),
                        rounds=store.load_task(sid).rounds,
                        points=store.load_task(sid).points,
                    ).as_delivery_facts(),
                )
            )
        except (ResumeStoreError, ResumeContractError):
            return True
        return not decision.allowed


class AmplifierS24InterruptionResumeTests(unittest.TestCase):
    def test_100x50_interrupt_at_68th_frequency_after_30_points_resume_skips_first_67(self):
        frequencies = tuple(float(i + 1) for i in range(100))
        powers = tuple(float(-45 + i) for i in range(50))  # -45..4 dBm，均在信号源范围内
        inputs = _make_inputs(frequencies=frequencies, powers=powers, compression_db=3.0)
        sid = build_stage_task_id(RUN_ID, "amplifier")
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            self.assertEqual(grid.planned_points_total, 5000)
            store, sid = _make_store(tmp, grid)
            # 预置前 67 个已完成闭合轮（使用 store 同一套行写入原语，单事务减少文件锁开销）；
            # 第 68 频点的 30 个点则由真实服务逐点扫描并逐点 commit_point 提交。
            with store._transaction() as connection:
                for idx in range(67):
                    freq = frequencies[idx]
                    rnd = _closed_round(sid, idx + 1, freq)
                    store._upsert_scan_round(connection, rnd)
                    store._upsert_markers(
                        connection,
                        CompletionMarkers(
                            stage_task_id=sid,
                            scan_round=idx + 1,
                            completed_frequencies=(freq,),
                        ),
                    )
                    for power in powers:
                        store._write_point_row(
                            connection,
                            _amp_point(sid, scan_round=idx + 1, frequency=freq, power=power),
                        )
            pre_progress = store.read_progress(sid)
            self.assertEqual(pre_progress.committed_valid_points, 3350)

            token = CancellationToken()
            sink = _Sink()
            instrument = _Instrument()  # 增益平坦 20 dB，不早停

            def stop_at_31st_point(event):
                if isinstance(event, RealtimeDataEvent):
                    freq = event.data.get("frequency")
                    if abs(float(freq) - 68.0) < 1e-9:
                        count_68 = len([
                            item for item in sink.events
                            if isinstance(item, RealtimeDataEvent)
                            and abs(float(item.data.get("frequency")) - 68.0) < 1e-9
                        ])
                        if count_68 == 30:
                            token.request_stop(reason="模拟第 68 频点 30 点后中断")

            sink.on_publish = stop_at_31st_point
            service1 = _service(inputs, instrument, store, sid, grid, token=token, sink=sink)
            with self.assertRaises(MeasurementCancelled):
                service1.run()
            self.assertGreaterEqual(instrument.rf_off_calls, 1)
            self.assertGreaterEqual(instrument.power_off_calls, 1)
            # 确认仪器只下发了第 68 频点的前 30 个扫描功率点（无驱动时源功率=目标功率）。
            freq68_powers = instrument.power_history[-30:]
            self.assertEqual(freq68_powers, list(powers[:30]))
            # 重开库（新 SQLite 连接实例），验证 30 点可见且频点未完成。
            reopened = SqliteResumeStore(Path(tmp) / "resume.sqlite3")
            detail = reopened.load_task(sid)
            freq68_pts = sorted(
                p.point.power_dbm for p in detail.points
                if abs(p.point.frequency_ghz - 68.0) <= 1e-9
            )
            self.assertEqual(freq68_pts, list(powers[:30]))
            freq68_rounds = [r for r in detail.rounds if r.scan_round not in range(1, 68)]
            self.assertEqual(len(freq68_rounds), 1)
            old_round = freq68_rounds[0]
            self.assertEqual(old_round.status, ScanRoundStatus.IN_PROGRESS)
            progress = reopened.read_progress(sid)
            self.assertEqual(progress.committed_valid_points, 3350 + 30)
            self.assertLessEqual(progress.committed_valid_points, progress.planned_points_total)
            self.assertNotIn(68.0, progress.valid_frequencies)
            with self.assertRaises(ResumeStoreError):
                reopened.read_formal_result_rounds(sid)

            # 续测：恢复后频点 68..100 均在第 4 点满足压缩早停（前 3 点 20 dB，第 4 点 15.5 dB）。
            resume_instrument = _Instrument(
                gain_for=lambda freq, index, sg: 20.0 if index < 3 else 15.5
            )
            resume_sink = _Sink()
            service2 = _service(
                inputs, resume_instrument, reopened, sid, grid, sink=resume_sink
            )
            # 规划本身不做任何仪器动作：先验证规划结果与仪器零调用。
            plan_fn = getattr(service2, "_plan_resume", None)
            self.assertIsNotNone(plan_fn, "缺少纯规划 _plan_resume 接口")
            plan = plan_fn()
            rf_on_before = resume_instrument.rf_on_calls
            self.assertEqual(resume_instrument.rf_on_calls, 0)
            plan_freqs = [
                item.ghz if hasattr(item, "ghz") else item[0].ghz
                for item in getattr(plan, "pending_frequencies", ()) or getattr(plan, "frequency_rounds", ())
            ]
            self.assertEqual(plan_freqs, list(frequencies[67:]), "续测必须跳过前 67 个已闭合频点，从第 68 频点开始")
            self.assertEqual(resume_instrument.rf_on_calls, rf_on_before)

            final_payload = service2.run()
            after = reopened.load_task(sid)
            # 旧 30 点仍在库内只读可查看。
            old_30 = [p for p in after.points if p.point.scan_round == old_round.scan_round]
            self.assertEqual(len(old_30), 30)
            old_round_after = next(r for r in after.rounds if r.scan_round == old_round.scan_round)
            self.assertEqual(old_round_after.status, ScanRoundStatus.IN_PROGRESS)
            # 正式曲线覆盖全部 100 频点，且第 68 频点选中新闭合轮而非旧 30 点轮。
            formal_rounds = reopened.read_formal_result_rounds(sid)
            self.assertEqual(set(formal_rounds), set(frequencies))
            self.assertGreater(formal_rounds[68.0].scan_round, old_round.scan_round)
            formal_68_points = [
                p for p in after.points
                if p.point.scan_round == formal_rounds[68.0].scan_round
                and abs(p.point.frequency_ghz - 68.0) <= 1e-9
            ]
            self.assertEqual(sorted(p.point.power_dbm for p in formal_68_points), list(powers[:4]))
            # 正式 payload 中第 68 频点只有新轮的 4 个点，不重复包含旧轮 30 点。
            self.assertEqual(len(final_payload["results"]["68.0"]["sweep_data"]["gain"]), 4)
            # 重扫的第 1 个下发功率点为该频点第 1 个计划功率点。
            self.assertEqual(resume_instrument.power_history[1], powers[0])
            # 累计进度按选中轮并集：67*50 + 33*4 = 3482 <= 5000，不重复累计旧轮。
            final_progress = reopened.read_progress(sid)
            self.assertEqual(final_progress.committed_valid_points, 67 * 50 + 33 * 4)
            self.assertLessEqual(final_progress.committed_valid_points, final_progress.planned_points_total)
            self.assertIs(
                reopened.read_summary(sid).delivery_status,
                TaskDeliveryStatus.PENDING_PUBLISH,
            )
class AmplifierS24ProtectionTests(unittest.TestCase):
    def _run_protection_case(self, trigger_index: int, frequency_to_fail: float = 1.0):
        from application.measurements.amplifier_scan_plan import AmplifierScanPoint

        inputs = _make_inputs(
            frequencies=(1.0, 2.0),
            powers=(-20.0, -15.0, -10.0, -5.0, 0.0, 5.0),
            max_input_power_dbm=10.0,
        )
        sid = build_stage_task_id(RUN_ID, "amplifier")
        tmp_obj = tempfile.TemporaryDirectory()
        grid = _planned_grid(sid, inputs)
        store, sid = _make_store(tmp_obj.name, grid)
        instrument = _Instrument(
            gain_for=lambda freq, index, sg: 30.0 if abs(freq - 2.0) < 1e-9 else 20.0
        )
        sink = _Sink()
        use_case, recorder, stage_repo, artifacts = _use_case(
            inputs, instrument, store, sid, grid, sink=sink
        )

        # 在指定频点的第 trigger_index 个点让 dut_input 超过 maximum（无驱动时通过 driver_output 注入超限 DUT 输入）；
        # 使用自定义 scan_points 保持目标功率仍在冻结网格内。
        base_points = list(_custom_scan_plans(inputs, {})[inputs.frequencies[0]])
        custom_by_freq = {}
        for f in inputs.frequencies:
            items = []
            for idx, (target, source, _drv) in enumerate(base_points):
                drv = None
                if abs(f.ghz - frequency_to_fail) < 1e-9 and idx >= trigger_index:
                    drv = PowerDbm(50.0 + idx)  # > maximum 10 dBm
                items.append(AmplifierScanPoint(target, source, drv))
            custom_by_freq[f] = tuple(items)

        return tmp_obj, store, sid, inputs, instrument, sink, use_case, recorder, stage_repo, artifacts, custom_by_freq

    def test_protection_at_first_point_and_at_nth_point_isolate_frequency(self):
        for trigger_index, label in ((0, "first"), (3, "nth")):
            with self.subTest(label=label):
                (
                    tmp_obj, store, sid, inputs, instrument, sink, use_case,
                    recorder, stage_repo, artifacts, custom_by_freq,
                ) = self._run_protection_case(trigger_index, frequency_to_fail=2.0)
                try:
                    # 先让频点 1 闭合（作为先前已完成频点），频点 2 触发保护。
                    try:
                        from application.measurements.amplifier_service import AmplifierProtectionError as _ProtectionErr
                    except ImportError:
                        _ProtectionErr = MeasurementError

                    with patch(
                        "application.measurements.amplifier_service.plan_amplifier_run_points",
                        return_value=custom_by_freq,
                    ), patch(
                        "application.measurements.amplifier_service.calculate_compression_result",
                        wraps=__import__("domain.measurement.calculations", fromlist=["calculate_compression_result"]).calculate_compression_result,
                    ) as calc_spy:
                        with self.assertRaises(_ProtectionErr):
                            use_case.measure_all_frequencies()

                    # 保护频点不调用压缩结果计算：所有 calculate_compression_result 调用都只针对完整闭合频点 1。
                    for call in calc_spy.call_args_list:
                        input_values = [float(v.dbm) for v in call.args[1]]
                        self.assertEqual(len(input_values), 6, "只允许对已完整闭合的频点 1（6 点）做压缩计算")
                        self.assertEqual(input_values, [-20.0, -15.0, -10.0, -5.0, 0.0, 5.0])
                    # 触发点本身未执行 set_power(sg_power) 与采样：
                    # 频点 2 采样次数恰为 trigger_index；频点 2 下发的功率序列 = 初始 -40 + 前 trigger_index 个源功率，
                    # 触发保护的源功率从未下发。
                    measured_f2 = [item for item in instrument.measured_points if abs(item[0] - 2.0) < 1e-9]
                    self.assertEqual(len(measured_f2), trigger_index)
                    self.assertEqual(
                        instrument.power_history[-(trigger_index + 1):],
                        [-40.0] + list((-20.0, -15.0, -10.0, -5.0, 0.0, 5.0)[:trigger_index]),
                    )
                    self.assertTrue(sink.of_type(StoppedEvent), "保护触发应发布 StoppedEvent")

                    # 用例绝不发布正式结果、完成记账、完成运行、生成 CSV/报告或归档。
                    self.assertEqual(stage_repo.saved, [])
                    self.assertEqual(recorder.completed, [])
                    self.assertEqual(recorder.stage_references, [])
                    self.assertEqual(recorder.completed_runs, 0)
                    self.assertEqual(artifacts.calls, [])
                    self.assertEqual(recorder.partials, [])
                    self.assertEqual(recorder.failed and len(recorder.failed) >= 1, True)

                    # 存储保护事实与轮次状态。
                    summary = store.read_summary(sid)
                    protection = summary.protection
                    self.assertIsNotNone(protection)
                    self.assertTrue(protection.triggered)
                    self.assertTrue(protection.active)
                    self.assertFalse(protection.operator_cleared)
                    self.assertTrue(protection.blocks_resume)
                    self.assertTrue(protection.trigger_reason)
                    self.assertIsNotNone(protection.triggered_point)
                    self.assertAlmostEqual(protection.triggered_point.frequency_ghz, 2.0)
                    self.assertEqual(summary.resume_state.value, "protection_blocked")

                    detail = store.load_task(sid)
                    aborted = [r for r in detail.rounds if r.status is ScanRoundStatus.PROTECTION_ABORTED]
                    self.assertTrue(aborted, "保护触发轮次必须落库为 PROTECTION_ABORTED")
                    aborted_round = max(aborted, key=lambda r: r.scan_round)
                    self.assertTrue(aborted_round.protection_triggered)
                    aborted_points = [p for p in detail.points if p.point.scan_round == aborted_round.scan_round]
                    self.assertEqual(len(aborted_points), trigger_index, "触发保护的那个功率点本身不得入库")
                    # 保护频点未完成、不进入正式曲线。
                    with self.assertRaises(ResumeStoreError):
                        store.read_formal_result_rounds(sid)
                    # RF 关闭与既有安全清理已执行。
                    self.assertGreaterEqual(instrument.rf_off_calls, 1)
                    self.assertGreaterEqual(instrument.power_off_calls, 1)
                    self.assertGreaterEqual(instrument.close_calls, 1)
                    self.assertIsNotNone(use_case.last_cleanup_record)
                finally:
                        tmp_obj.cleanup()

    def test_protection_service_returns_non_complete_payload_without_saving(self):
        from application.measurements.amplifier_scan_plan import AmplifierScanPoint

        inputs = _make_inputs(frequencies=(1.0,), powers=(-20.0, -15.0), max_input_power_dbm=10.0)
        sid = build_stage_task_id(RUN_ID, "amplifier")
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            store, sid = _make_store(tmp, grid)
            saved_via_callback: list[Any] = []
            instrument = _Instrument()
            service = _service(
                inputs, instrument, store, sid, grid,
                result_repository=lambda result: saved_via_callback.append(result),
            )
            custom = (
                AmplifierScanPoint(PowerDbm(-20.0), PowerDbm(-20.0), PowerDbm(30.0)),
            )
            from application.measurements.amplifier_scan_plan import plan_amplifier_run_points

            base_plans = plan_amplifier_run_points(
                inputs, loss_table=_loss_table_for(inputs), driver_targets={}
            )
            patched = {freq: (custom if abs(freq.ghz - 1.0) < 1e-9 else pts) for freq, pts in base_plans.items()}
            with patch(
                "application.measurements.amplifier_service.plan_amplifier_run_points",
                return_value=patched,
            ):
                payload = service.run()
            self.assertTrue(payload.get("protection_triggered"), f"保护必须显式返回 protection_triggered，收到 {payload}")
            self.assertEqual(payload.get("status"), "protection_aborted")
            self.assertFalse(payload.get("complete", True))
            self.assertNotIn("1.0", payload.get("results", {}))
            self.assertEqual(saved_via_callback, [], "保护结果不得通过结果保存回调落盘")
            self.assertEqual(instrument.measured_points, [])
    def test_protection_state_machine_and_store_block_direct_continue_until_cleared(self):
        from application.measurements.amplifier_scan_plan import AmplifierScanPoint

        inputs = _make_inputs(frequencies=(1.0, 2.0), powers=(-20.0, -15.0, -10.0), max_input_power_dbm=10.0)
        sid = build_stage_task_id(RUN_ID, "amplifier")
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            store, sid = _make_store(tmp, grid)
            instrument = _Instrument()
            service = _service(inputs, instrument, store, sid, grid)
            base_plans = _custom_scan_plans(inputs, {})
            patched = {}
            for f, pts in base_plans.items():
                rows = list(pts)
                if abs(f.ghz - 2.0) < 1e-9:
                    rows = [
                        AmplifierScanPoint(t, s, PowerDbm(99.0) if i == 1 else d)
                        for i, (t, s, d) in enumerate(rows)
                    ]
                patched[f] = tuple(rows)
            with patch(
                "application.measurements.amplifier_service.plan_amplifier_run_points",
                return_value=patched,
            ):
                blocked_payload = service.run()
            self.assertTrue(blocked_payload.get("protection_triggered"))
            after_protect = store.read_summary(sid)
            self.assertEqual(after_protect.resume_state.value, "protection_blocked")
            before_rounds = len(store.load_task(sid).rounds)
            before_points = len(store.load_task(sid).points)

            # 1) 纯状态机 CONTINUE / RESCAN 在未清除保护时被拒。
            continue_decision = evaluate_resume_transition(
                after_protect.resume_state,
                ResumeEvent.CONTINUE,
                ResumeFacts(
                    explicit_user_continue=True,
                    safety_check_passed=True,
                    protection_active=True,
                    protection_cleared=False,
                ),
                stage_task_id=sid,
            )
            self.assertFalse(continue_decision.allowed)
            rescan_decision = evaluate_resume_transition(
                after_protect.resume_state,
                ResumeEvent.RESCAN,
                ResumeFacts(
                    explicit_user_continue=True,
                    safety_check_passed=True,
                    protection_active=True,
                    protection_cleared=False,
                    rescan_requested=True,
                ),
                stage_task_id=sid,
            )
            self.assertFalse(rescan_decision.allowed)

            # 2) 存储在活动保护期间拒绝逐点写入。
            with self.assertRaises(ResumeStoreError):
                store.commit_point(
                    sid,
                    _amp_point(sid, scan_round=99, frequency=2.0, power=-20.0),
                    markers=CompletionMarkers(stage_task_id=sid, scan_round=99),
                    scan_round=ScanRound(
                        stage_task_id=sid, scan_round=99, status=ScanRoundStatus.IN_PROGRESS, started_at=ROUND_STARTED
                    ),
                )

            # 3) 未清除保护直接调用服务续测：抛保护错误、仪器零动作、库内零新增。
            retry_instrument = _Instrument()
            svc_retry = _service(inputs, retry_instrument, store, sid, grid)
            with self.assertRaises(MeasurementError):
                svc_retry.run()
            self.assertEqual(retry_instrument.measured_points, [])
            self.assertEqual(retry_instrument.rf_on_calls, 0)
            self.assertEqual(retry_instrument.power_on_calls, 0)
            self.assertEqual(len(store.load_task(sid).rounds), before_rounds)
            self.assertEqual(len(store.load_task(sid).points), before_points)
    def test_cleared_protection_requires_continue_gate_and_rescans_first_power_point(self):
        from application.measurements.amplifier_scan_plan import AmplifierScanPoint

        inputs = _make_inputs(frequencies=(1.0, 2.0), powers=(-20.0, -15.0, -10.0, -5.0), max_input_power_dbm=10.0)
        sid = build_stage_task_id(RUN_ID, "amplifier")
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            store, sid = _make_store(tmp, grid)
            base_plans = _custom_scan_plans(inputs, {})
            patched = {}
            for f, pts in base_plans.items():
                rows = list(pts)
                if abs(f.ghz - 2.0) < 1e-9:
                    rows = [
                        AmplifierScanPoint(t, s, PowerDbm(88.0) if i == 2 else d)
                        for i, (t, s, d) in enumerate(rows)
                    ]
                patched[f] = tuple(rows)
            with patch(
                "application.measurements.amplifier_service.plan_amplifier_run_points",
                return_value=patched,
            ):
                payload = _run_protection_in_lease_attempt(
                    tmp, store, sid, grid, inputs, _Instrument()
                )
            self.assertTrue(payload.get("protection_triggered"))
            old_summary = store.read_summary(sid)
            old_protection = old_summary.protection
            assert old_protection is not None

            _clear_protection(store, sid)
            # 主控裁决：保护清除后的端到端续测、同一 ResumeSessionLease 授权起点与 lifecycle
            # 推进归 S3.2；S2.4 服务在无租约握手下（无论 flags True/False）均拒绝直接开测。
            for kwargs in (
                {"explicit_continue": False},
                {"safety_passed": False},
                {"explicit_continue": True, "safety_passed": True},
            ):
                inst = _Instrument()
                svc = _service(inputs, inst, store, sid, grid, **kwargs)
                with self.assertRaises(MeasurementError):
                    svc.run()
                self.assertEqual(inst.rf_on_calls, 0)
                self.assertEqual(inst.power_on_calls, 0)
                self.assertEqual(inst.measured_points, [])

            # 纯领域状态机与 START 起点函数契约不变（由 S3.2 在租约内消费）。
            start = determine_resume_start(
                sid, grid, store.read_summary(sid).progress.markers,
                next_scan_round=int(old_protection.triggered_round or 1) + 1,
                protection=store.read_summary(sid).protection,
            )
            self.assertIsNotNone(start)
            assert start is not None
            self.assertEqual(start.reason, "protection_rescan")
            self.assertEqual(start.frequency_ghz, 2.0)
            self.assertEqual(start.power_dbm, grid.power_points_dbm[0])
            decision = evaluate_resume_transition(
                old_summary.resume_state,
                ResumeEvent.CONTINUE,
                ResumeFacts(
                    explicit_user_continue=True,
                    safety_check_passed=True,
                    protection_cleared=True,
                    protection_active=False,
                    protection_triggered_point=old_protection.triggered_point,
                    resume_start_position=start,
                ),
                stage_task_id=sid,
            )
            self.assertTrue(decision.allowed, f"清除保护并满足条件后状态机 CONTINUE 判定应放行: {decision.reason_code}")

            # 保护清除后的实际重扫由租约握手授权：从触发频点首计划功率点新建轮次闭合。
            good_instrument = _Instrument()
            _run_lease_authorized_rescan(tmp, store, sid, grid, inputs, good_instrument)
            detail = store.load_task(sid)
            # 旧 PROTECTION_ABORTED 轮原样只读可查看。
            old_protected = [r for r in detail.rounds if r.status is ScanRoundStatus.PROTECTION_ABORTED]
            self.assertEqual(len(old_protected), 1)
            new_f2_rounds = [
                r for r in detail.rounds
                if r.scan_round > int(old_protection.triggered_round or 0)
                and r.status is ScanRoundStatus.COMPLETED
            ]
            self.assertTrue(new_f2_rounds)
            new_rnd = max(new_f2_rounds, key=lambda r: r.scan_round)
            new_pts = sorted(
                p.point.power_dbm for p in detail.points if p.point.scan_round == new_rnd.scan_round
            )
            self.assertEqual(new_pts, list(grid.power_points_dbm))
            formal = store.read_formal_result_rounds(sid)
            self.assertEqual(formal[2.0].scan_round, new_rnd.scan_round)
            summary_after = store.read_summary(sid)
            self.assertIs(summary_after.delivery_status, TaskDeliveryStatus.PENDING_PUBLISH)
            self.assertNotEqual(summary_after.resume_state.value, "protection_blocked")
    def test_resume_in_active_lease_guards_protection_transition(self):
        from application.resume.management_service import (
            ResumeManagementError,
            resume_in_active_lease,
        )
        from infrastructure.persistence.resume_session_lock import ResumeSessionLease

        inputs = _make_inputs(frequencies=(1.0,), powers=(-20.0, -15.0, -10.0), max_input_power_dbm=10.0)
        sid = build_stage_task_id(RUN_ID, "amplifier")
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            store, sid = _make_store(tmp, grid)
            service = _service(inputs, _Instrument(), store, sid, grid)
            from application.measurements.amplifier_scan_plan import AmplifierScanPoint

            pts = tuple(
                AmplifierScanPoint(PowerDbm(p), PowerDbm(p), PowerDbm(80.0) if i == 0 else None)
                for i, p in enumerate(grid.power_points_dbm)
            )
            base_plans = _custom_scan_plans(inputs, {})
            patched = {f: (pts if abs(f.ghz - 1.0) < 1e-9 else v) for f, v in base_plans.items()}
            with patch(
                "application.measurements.amplifier_service.plan_amplifier_run_points",
                return_value=patched,
            ):
                _run_protection_in_lease_attempt(
                    tmp, store, sid, grid, inputs, _Instrument()
                )

            # 在租约内：保护未清除时显式继续被拒。
            with ResumeSessionLease(tmp, RUN_ID, store) as lease:
                with self.assertRaises(ResumeManagementError):
                    resume_in_active_lease(
                        lease,
                        ResumeSafetyCheckRequest(
                            stage_task_id=sid,
                            explicit_user_continue=True,
                            instrument_connection_verified=True,
                            wiring_confirmed=True,
                            power_confirmed=True,
                            configuration_confirmed=True,
                            calibration_confirmed=True,
                            communication_recovered=True,
                            protection_cause_cleared=True,
                            device_actual_safety_confirmed=True,
                        ),
                        grid=grid,
                    )
            # 注意：若租约退出把未关 ACTIVE 尝试改写成 STOPPED 而覆盖了最新 PROTECTION_ABORTED，
            # 也要保证状态机 CONTINUE 在 protection.blocks_resume 时拒绝；再次进入租约验证已清除后授权。
            _clear_protection(store, sid)
            with ResumeSessionLease(tmp, RUN_ID, store) as lease:
                authorized = resume_in_active_lease(
                    lease,
                    ResumeSafetyCheckRequest(
                        stage_task_id=sid,
                        explicit_user_continue=True,
                        instrument_connection_verified=True,
                        wiring_confirmed=True,
                        power_confirmed=True,
                        configuration_confirmed=True,
                        calibration_confirmed=True,
                        communication_recovered=True,
                        protection_cause_cleared=True,
                        device_actual_safety_confirmed=True,
                    ),
                    grid=grid,
                )
            self.assertEqual(authorized.frequency_ghz, 1.0)
            self.assertEqual(authorized.power_dbm, grid.power_points_dbm[0])
            self.assertEqual(authorized.reason, "protection_rescan")
            self.assertGreater(authorized.scan_round, 1)
class AmplifierS24RecoveryAndWriteFailureTests(unittest.TestCase):
    def test_power_communication_recovery_creates_new_round_without_double_count(self):
        from application.errors import PowerCommunicationError

        inputs = _make_inputs(frequencies=(1.0, 2.0), powers=(-20.0, -15.0, -10.0, -5.0))
        sid = build_stage_task_id(RUN_ID, "amplifier")
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            store, sid = _make_store(tmp, grid)
            state = {"failed_once": False}

            def gain_or_fault(freq, index, sg_power):
                return 20.0

            instrument = _Instrument(gain_for=gain_or_fault)
            port = _PowerRecoveryPort()
            real_measure = instrument.measure_power_with_average

            def flaky_measure():
                # 频点 1 的第 3 个采样点第一次抛电源通信故障（本轮已提交 2 个点）。
                freq68_like = [m for m in instrument.measured_points if abs(m[0] - 1.0) < 1e-9]
                if abs(instrument._current_frequency - 1.0) < 1e-9 and len(freq68_like) == 2 and not state["failed_once"]:
                    state["failed_once"] = True
                    raise PowerCommunicationError("PS1", TimeoutError("模拟电源断线"))
                return real_measure()

            instrument.measure_power_with_average = flaky_measure
            sink = _Sink()
            service = _service(inputs, instrument, store, sid, grid, sink=sink)
            service.recovery.power_recovery = port
            payload = service.run()

            self.assertTrue(state["failed_once"])
            self.assertEqual(port.recover_calls, ["PS1"])
            self.assertEqual(len(payload["results"]), 2)
            detail = store.load_task(sid)
            # 频点 1 至少有两轮：首轮只有 2 个已提交点且未闭合（被中断替代），第二轮为完整 4 点闭合轮。
            f1_rounds = {}
            for p in detail.points:
                if abs(p.point.frequency_ghz - 1.0) < 1e-9:
                    f1_rounds.setdefault(p.point.scan_round, []).append(p.point.power_dbm)
            self.assertGreaterEqual(len(f1_rounds), 2, "通信恢复整频点重扫必须新建 ScanRound")
            old_r = min(f1_rounds)
            new_r = max(f1_rounds)
            self.assertGreater(new_r, old_r)
            self.assertEqual(sorted(f1_rounds[old_r]), [-20.0, -15.0])
            self.assertEqual(sorted(f1_rounds[new_r]), [-20.0, -15.0, -10.0, -5.0])
            old_round_obj = next(r for r in detail.rounds if r.scan_round == old_r)
            self.assertNotEqual(old_round_obj.status, ScanRoundStatus.COMPLETED)
            # 正式曲线对频点 1 只选新闭合轮，不混入旧轮。
            formal = store.read_formal_result_rounds(sid)
            self.assertEqual(formal[1.0].scan_round, new_r)
            # 进度并集：频点 1 计最新闭合轮 4 点 + 频点 2 闭合轮 4 点 = 8 点（而非 2+4+4=10 点）。
            progress = store.read_progress(sid)
            self.assertEqual(progress.committed_valid_points, 8)
    def test_duplicate_same_logical_point_in_round_is_idempotent(self):
        inputs = _make_inputs(frequencies=(1.0,), powers=(-20.0, -15.0))
        sid = build_stage_task_id(RUN_ID, "amplifier")
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            store, sid = _make_store(tmp, grid)
            rnd = ScanRound(
                stage_task_id=sid, scan_round=1, status=ScanRoundStatus.IN_PROGRESS, started_at=ROUND_STARTED
            )
            markers = CompletionMarkers(stage_task_id=sid, scan_round=1)
            p1 = _amp_point(sid, scan_round=1, frequency=1.0, power=-20.0)
            first = store.commit_point(sid, p1, markers=markers, scan_round=rnd)
            second = store.commit_point(sid, p1, markers=markers, scan_round=rnd)
            self.assertTrue(first.accepted)
            self.assertTrue(second.idempotent_duplicate)
            self.assertEqual(store.read_progress(sid).committed_valid_points, 1)
    def test_write_failure_raises_alarm_shutdown_and_cleanup_and_blocks_publish(self):
        inputs = _make_inputs(frequencies=(1.0,), powers=(-20.0, -15.0, -10.0, -5.0))
        sid = build_stage_task_id(RUN_ID, "amplifier")
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            store, sid = _make_store(tmp, grid)
            token = CancellationToken()
            sink = _Sink()
            instrument = _Instrument()
            use_case, recorder, stage_repo, artifacts = _use_case(
                inputs, instrument, store, sid, grid, token=token, sink=sink
            )
            real_commit = store.commit_point
            calls = {"n": 0}

            def fail_third(*args, **kwargs):
                calls["n"] += 1
                if calls["n"] == 3:
                    raise ResumeStoreError(
                        "模拟 SQLite 写入失败",
                        stage_task_id=sid,
                        operation="commit_point",
                    )
                return real_commit(*args, **kwargs)

            with patch.object(store, "commit_point", side_effect=fail_third):
                with self.assertRaises(ResumeStoreError):
                    use_case.measure_all_frequencies()

            # 报警事件（error 级 MessageEvent）与停机信号（token 取消）。
            error_messages = [
                e for e in sink.of_type(MessageEvent) if getattr(e, "level", None) == "error"
            ]
            self.assertTrue(error_messages, "写失败必须触发 error 级报警事件")
            self.assertTrue(token.is_cancelled, "写失败必须请求安全停止（取消令牌触发）")
            # 既有安全清理执行：RF 关闭、电源下电、连接释放。
            self.assertGreaterEqual(instrument.rf_off_calls, 1)
            self.assertGreaterEqual(instrument.power_off_calls, 1)
            self.assertGreaterEqual(instrument.close_calls, 1)
            self.assertIsNotNone(use_case.last_cleanup_record)
            # 无正式结果保存/完成记账/CSV 报告/部分结果冒充。
            self.assertEqual(stage_repo.saved, [])
            self.assertEqual(recorder.completed, [])
            self.assertEqual(recorder.completed_runs, 0)
            self.assertEqual(artifacts.calls, [])
            self.assertEqual(recorder.partials, [])
            # 库内保留最后成功提交位置：前 2 点已持久，失败点未落库。
            detail = store.load_task(sid)
            self.assertEqual(len(detail.points), 2)
            progress = store.read_progress(sid)
            self.assertEqual(progress.committed_valid_points, 2)
            self.assertIsNotNone(progress.last_committed)
class AmplifierS24CrossRoundSelectionTests(unittest.TestCase):
    def test_formal_and_progress_selection_across_rounds_and_dto_gating(self):
        try:
            from domain.resume.models import (
                amplifier_progress_summary,
                select_amplifier_formal_rounds,
            )
        except ImportError as error:
            self.fail(f"缺少 S2.4 主功放跨轮选轮/进度函数: {error}")

        powers = (-20.0, -15.0, -10.0, -5.0)
        inputs = _make_inputs(frequencies=(1.0, 2.0, 3.0), powers=powers)
        sid = build_stage_task_id(RUN_ID, "amplifier")
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            store, sid = _make_store(tmp, grid)
            # 频点 1：轮 1 闭合 + 轮 2 闭合（正式曲线应取最新轮 2）。
            _commit_freq(store, sid, scan_round=1, frequency=1.0, powers=powers, closed=True)
            _commit_freq(store, sid, scan_round=2, frequency=1.0, powers=powers, closed=True, gain=19.0)
            # 频点 2：旧闭合轮 3 + 当前 IN_PROGRESS 轮 4 只 1 点（IN_PROGRESS 替代旧轮计进度）。
            _commit_freq(store, sid, scan_round=3, frequency=2.0, powers=powers, closed=True)
            _commit_freq(store, sid, scan_round=4, frequency=2.0, powers=powers[:1], closed=False)
            # 频点 3：轮 5 保护中止（不带保护标记地提交点后再转 PROTECTION_ABORTED）。
            _commit_freq(store, sid, scan_round=5, frequency=3.0, powers=powers[:2], closed=False)
            store.save_scan_round(
                sid,
                ScanRound(
                    stage_task_id=sid,
                    scan_round=5,
                    status=ScanRoundStatus.PROTECTION_ABORTED,
                    started_at=ROUND_STARTED,
                    ended_at=_utc_now(),
                    protection_triggered=True,
                ),
            )
            detail = store.load_task(sid)
            markers_by_round = {}
            reader = getattr(store, "read_completion_markers", None)
            if callable(reader):
                markers_by_round = reader(sid)
            formal_partial = select_amplifier_formal_rounds(
                detail.rounds, detail.points, grid,
                markers_by_round=markers_by_round, require_all_frequencies=False, require_markers=True,
            )
            self.assertEqual(formal_partial[1.0].scan_round, 2)
            self.assertEqual(formal_partial[2.0].scan_round, 3)
            self.assertNotIn(3.0, formal_partial, "保护中止轮绝不能进入正式曲线")
            # 正式完成守卫要求选中轮覆盖全部冻结频点：频点 3 未闭合故 MEASURING 未完成。
            self.assertIsNone(detail.formal_result_round)
            self.assertFalse(
                self._is_complete_eval(store, sid, grid, detail)
            )

            progress = store.read_progress(sid)
            # 进度并集：频点 1 最新闭合轮 2（4 点）+ 频点 2 选中 IN_PROGRESS 轮 4（1 点）+ 保护轮 0 = 5 点。
            self.assertEqual(progress.committed_valid_points, 5)
            self.assertEqual(progress.valid_frequencies, (1.0,))
    @staticmethod
    def _is_complete_eval(store, sid, grid, detail) -> bool:
        progress = store.read_progress(sid)
        return evaluate_measurement_completion(
            markers=progress.markers,
            grid=grid,
            progress=progress,
            rounds=detail.rounds,
            points=detail.points,
        ).measurement_complete

    def test_tampered_canonical_body_or_missing_marker_blocks_completion(self):
        powers = (-20.0, -15.0, -10.0, -5.0)
        inputs = _make_inputs(frequencies=(1.0, 2.0), powers=powers)
        sid = build_stage_task_id(RUN_ID, "amplifier")
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            store, sid = _make_store(tmp, grid)
            _commit_freq(store, sid, scan_round=1, frequency=1.0, powers=powers, closed=True)
            _commit_freq(store, sid, scan_round=2, frequency=2.0, powers=powers, closed=True)
            self.assertIsInstance(store.read_formal_result_rounds(sid), dict)

            # SQL 篡改一点 gain_db 与 output-input 不一致：独立守卫必须拒绝选轮。
            with store._transaction() as connection:
                import json as _json
                row = connection.execute(
                    "SELECT values_json FROM points WHERE stage_task_id = ? AND scan_round = 1 AND power_dbm = ? LIMIT 1",
                    (sid, powers[1]),
                ).fetchone()
                body = _json.loads(row[0])
                body["gain_db"] = 1.23
                connection.execute(
                    "UPDATE points SET values_json = ? WHERE stage_task_id = ? AND scan_round = 1 AND power_dbm = ?",
                    (_json.dumps(body), sid, powers[1]),
                )
            with self.assertRaises(ResumeStoreError):
                store.read_formal_result_rounds(sid)

            # 恢复正文后删除第 2 轮完成标记：同样拒绝。
            store2 = store
            with store._transaction() as connection:
                import json as _json
                row = connection.execute(
                    "SELECT values_json FROM points WHERE stage_task_id = ? AND scan_round = 1 AND power_dbm = ? LIMIT 1",
                    (sid, powers[1]),
                ).fetchone()
                body = _json.loads(row[0])
                body["gain_db"] = float(body["output_power_dut_dbm"]) - float(body["input_power_dut_dbm"])
                connection.execute(
                    "UPDATE points SET values_json = ? WHERE stage_task_id = ? AND scan_round = 1 AND power_dbm = ?",
                    (_json.dumps(body), sid, powers[1]),
                )
            self.assertIsInstance(store2.read_formal_result_rounds(sid), dict)
            with store._transaction() as connection:
                connection.execute(
                    "UPDATE completion_markers SET completed_frequencies_json = '[]' WHERE stage_task_id = ? AND scan_round = 2",
                    (sid,),
                )
            with self.assertRaises(ResumeStoreError):
                store2.read_formal_result_rounds(sid)


def _safety_check_request(sid: str) -> ResumeSafetyCheckRequest:
    return ResumeSafetyCheckRequest(
        stage_task_id=sid,
        explicit_user_continue=True,
        instrument_connection_verified=True,
        wiring_confirmed=True,
        power_confirmed=True,
        configuration_confirmed=True,
        calibration_confirmed=True,
        communication_recovered=True,
        protection_cause_cleared=True,
        device_actual_safety_confirmed=True,
    )


def _run_protection_in_lease_attempt(
    tmp: str,
    store: SqliteResumeStore,
    sid: str,
    grid: PlannedMeasurementGrid,
    inputs,
    instrument: _Instrument,
) -> dict[str, Any]:
    """模拟 S3.1 租约持有方开测发生保护并以 PROTECTION_TRIGGERED 关闭该尝试。"""
    from domain.resume.models import InterruptionKind
    from infrastructure.persistence.resume_session_lock import ResumeSessionLease

    with ResumeSessionLease(Path(tmp), RUN_ID, store) as lease:
        lease.start_attempt(sid)
        result = _service(inputs, instrument, store, sid, grid).run()
        if result.get("protection_triggered") or (
            store.read_summary(sid).protection is not None
            and store.read_summary(sid).protection.blocks_resume
        ):
            lease.close_attempt(sid, kind=InterruptionKind.PROTECTION_TRIGGERED)
        else:
            lease.close_attempt(sid)
        return result


def _run_lease_authorized_rescan(
    tmp: str,
    store: SqliteResumeStore,
    sid: str,
    grid: PlannedMeasurementGrid,
    inputs,
    instrument: _Instrument,
    *,
    token: CancellationToken | None = None,
    explicit_continue: bool = True,
    safety_passed: bool = True,
) -> dict[str, Any]:
    """按主控裁决的 S3.2 交接顺序在同一租约内授权开测（租约持有方写 attempt/recovery）。"""
    from application.resume.management_service import resume_in_active_lease
    from domain.resume.models import RecoveryRecord
    from infrastructure.persistence.resume_session_lock import ResumeSessionLease

    with ResumeSessionLease(Path(tmp), RUN_ID, store) as lease:
        summary_now = store.read_summary(sid)
        if summary_now.resume_state.value in ("stopped", "interrupted", "protection_blocked"):
            authorized = resume_in_active_lease(
                lease, _safety_check_request(sid), grid=grid
            )
        else:
            # 生命周期已在 MEASURING（如无 attempt 记录的保护清除后）：
            # 同一租约内用领域起点函数确定 protection_rescan 首功率点，不再发 CONTINUE。
            next_rn = max(summary_now.progress.scan_round + 1, int(summary_now.protection.triggered_round or 1) + 1)
            authorized = determine_resume_start(
                sid, grid, summary_now.progress.markers,
                next_scan_round=next_rn, protection=summary_now.protection,
            )
        assert authorized is not None
        attempt = lease.start_attempt(sid)
        store.save_recovery(
            sid,
            RecoveryRecord(
                stage_task_id=sid,
                attempt_id=attempt.attempt_id,
                resumed_at=_utc_now(),
                start_position=authorized,
                explicit_continue=True,
                safety_check_id="s32-safety-gate-approved",
                protection_rescan=(authorized.reason == "protection_rescan"),
            )
        )
        service = _service(
            inputs,
            instrument,
            store,
            sid,
            grid,
            token=token,
            explicit_continue=explicit_continue,
            safety_passed=safety_passed,
        )
        try:
            result = service.run()
        except BaseException:
            # 异常离开 with lease 由租约按异常类型收尾其 ACTIVE 尝试
            raise
        else:
            # 正常返回（含保护中止非完整返回）时，仅当本次尝试仍开启且未触发新保护才由租约方收尾
            summary = store.read_summary(sid)
            if summary.protection is None or not summary.protection.blocks_resume:
                if authorized is not None and attempt.attempt_id in lease._open_attempts:
                    if result.get("complete"):
                        lease.complete_attempt(sid)
                    else:
                        lease.close_attempt(sid)
            return result


def _protection_plans_for(inputs, freq_ghz: float, trigger_index: int):
    from application.measurements.amplifier_scan_plan import AmplifierScanPoint

    base = _custom_scan_plans(inputs, {})
    patched = {}
    for f, pts in base.items():
        rows = list(pts)
        if abs(f.ghz - freq_ghz) <= 1e-9:
            rows = [
                AmplifierScanPoint(t, s, PowerDbm(88.0) if i >= trigger_index else d)
                for i, (t, s, d) in enumerate(rows)
            ]
        patched[f] = tuple(rows)
    return patched


class _PurePortStore:
    """只实现冻结 ``ResumeStorePort`` 方法、不暴露具体类扩展读取器的端口实现。"""

    def __init__(self, inner: SqliteResumeStore):
        self._inner = inner
        self.called_methods: list[str] = []

    def _record(self, name: str) -> None:
        self.called_methods.append(name)

    def list_tasks(self):
        self._record("list_tasks")
        return self._inner.list_tasks()

    def load_task(self, stage_task_id: str):
        self._record("load_task")
        return self._inner.load_task(stage_task_id)

    def read_summary(self, stage_task_id: str):
        self._record("read_summary")
        return self._inner.read_summary(stage_task_id)

    def read_progress(self, stage_task_id: str):
        self._record("read_progress")
        return self._inner.read_progress(stage_task_id)

    def read_formal_result_round(self, stage_task_id: str):
        self._record("read_formal_result_round")
        return self._inner.read_formal_result_round(stage_task_id)

    def read_frozen_document(self, stage_task_id: str, kind):
        self._record("read_frozen_document")
        return self._inner.read_frozen_document(stage_task_id, kind)

    def create_task(self, request):
        self._record("create_task")
        return self._inner.create_task(request)

    def commit_point(self, stage_task_id, point, *, markers, scan_round):
        self._record("commit_point")
        return self._inner.commit_point(
            stage_task_id, point, markers=markers, scan_round=scan_round
        )

    def transition_delivery_status(self, request):
        self._record("transition_delivery_status")
        return self._inner.transition_delivery_status(request)

    def save_scan_round(self, stage_task_id, scan_round):
        self._record("save_scan_round")
        return self._inner.save_scan_round(stage_task_id, scan_round)

    def save_attempt(self, stage_task_id, attempt):
        self._record("save_attempt")
        return self._inner.save_attempt(stage_task_id, attempt)

    def save_interruption(self, stage_task_id, interruption):
        self._record("save_interruption")
        return self._inner.save_interruption(stage_task_id, interruption)

    def save_recovery(self, stage_task_id, recovery):
        self._record("save_recovery")
        return self._inner.save_recovery(stage_task_id, recovery)

    def save_protection(self, stage_task_id, protection):
        self._record("save_protection")
        return self._inner.save_protection(stage_task_id, protection)

    def update_display_name(self, stage_task_id, display_name):
        self._record("update_display_name")
        return self._inner.update_display_name(stage_task_id, display_name)

    def close_stale_active_attempts(self, run_id, *, stage_task_id=None):
        self._record("close_stale_active_attempts")
        return self._inner.close_stale_active_attempts(
            run_id, stage_task_id=stage_task_id
        )

    def retire_unfinished_task(self, stage_task_id, *, reason_code="unfinished_stage_retired"):
        self._record("retire_unfinished_task")
        return self._inner.retire_unfinished_task(
            stage_task_id, reason_code=reason_code
        )


class AmplifierS24ReviewFindingsRegressionTests(unittest.TestCase):
    """独审 B1–B4 / M1 / L1 的公开接口持久回归（对齐主控 S3.2 边界裁决）。"""

    def test_b1_old_closed_round_does_not_skip_newer_unclosed_progress_round(self):
        from domain.resume.models import ResumeLifecycleState

        powers = (-20.0, -15.0, -10.0, -5.0)
        inputs = _make_inputs(frequencies=(1.0,), powers=powers)
        sid = build_stage_task_id(RUN_ID, "amplifier")
        for newer_status in (ScanRoundStatus.IN_PROGRESS, ScanRoundStatus.INTERRUPTED):
            with self.subTest(newer_status=newer_status.value), tempfile.TemporaryDirectory() as tmp:
                grid = _planned_grid(sid, inputs)
                store, sid = _make_store(tmp, grid)
                _commit_freq(store, sid, scan_round=1, frequency=1.0, powers=powers, closed=True)
                _commit_freq(store, sid, scan_round=2, frequency=1.0, powers=powers[:1], closed=False)
                if newer_status is ScanRoundStatus.INTERRUPTED:
                    store.save_scan_round(
                        sid,
                        ScanRound(
                            stage_task_id=sid,
                            scan_round=2,
                            status=ScanRoundStatus.INTERRUPTED,
                            started_at=ROUND_STARTED,
                            ended_at=_utc_now(),
                            protection_triggered=False,
                        ),
                    )
                progress = store.read_progress(sid)
                self.assertEqual(progress.committed_valid_points, 1)
                self.assertEqual(progress.valid_frequencies, ())

                inst = _Instrument()
                svc = _service(inputs, inst, store, sid, grid)
                self.assertFalse(svc.is_formal_result_complete())
                plan = svc._plan_resume()
                self.assertEqual([f.ghz for f in plan.pending_frequencies], [1.0])

                forged = store.transition_delivery_status(
                    DeliveryTransitionRequest(
                        stage_task_id=sid,
                        expected_current=TaskDeliveryStatus.MEASURING,
                        target=TaskDeliveryStatus.PENDING_PUBLISH,
                        facts=evaluate_measurement_completion(
                            markers=progress.markers,
                            grid=grid,
                            progress=progress,
                            rounds=store.load_task(sid).rounds,
                            points=store.load_task(sid).points,
                        ).as_delivery_facts(),
                    )
                )
                self.assertFalse(forged.allowed)
                self.assertIs(store.read_summary(sid).delivery_status, TaskDeliveryStatus.MEASURING)

                payload = svc.run()
                self.assertTrue(payload.get("complete"), f"未闭合最新轮必须重扫完成而非死锁: {payload}")
                self.assertTrue(inst.measured_points, "旧闭合轮不得导致跳过最新未闭合频点")
                self.assertTrue(svc.is_formal_result_complete())
                self.assertIs(store.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH)
                self.assertIsNot(store.read_summary(sid).resume_state, ResumeLifecycleState.PROTECTION_BLOCKED)

        # C3 纯公开 perform_power_sweep + run 路径：已闭合 f1 再部分重扫留 IN_PROGRESS，后续 run 不死锁。
        inputs2 = _make_inputs(frequencies=(1.0, 2.0), powers=powers)
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs2)
            store, sid = _make_store(tmp, grid)
            r1 = _service(inputs2, _Instrument(), store, sid, grid).perform_power_sweep(1.0)
            self.assertEqual(r1.get("status"), "completed")
            token = CancellationToken()
            inst_b = _Instrument()
            inst_b.on_sample = lambda f, i: token.request_stop(reason="stop partial f1") if i == 1 else None
            with self.assertRaises(MeasurementCancelled):
                _service(inputs2, inst_b, store, sid, grid, token=token).perform_power_sweep(1.0)
            svc_first = _service(inputs2, _Instrument(), store, sid, grid)
            self.assertFalse(svc_first.is_formal_result_complete())
            self.assertEqual([f.ghz for f in svc_first._plan_resume().pending_frequencies], [1.0, 2.0])
            for attempt_no in (1, 2):
                inst_r = _service(inputs2, _Instrument(), store, sid, grid)
                payload = inst_r.run()
                self.assertTrue(payload.get("complete"), f"第 {attempt_no} 次 run 必须完成而非卡死: {payload}")
                self.assertTrue(inst_r.is_formal_result_complete())
                self.assertIs(store.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH)

    def test_b2_protection_blocked_cannot_be_bypassed_by_flags_or_round_rows(self):
        inputs = _make_inputs(frequencies=(1.0, 2.0, 3.0), powers=(-20.0, -15.0, -10.0, -5.0), max_input_power_dbm=10.0)
        sid = build_stage_task_id(RUN_ID, "amplifier")
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            store, sid = _make_store(tmp, grid)
            patched = _protection_plans_for(inputs, 3.0, 1)
            with patch("application.measurements.amplifier_service.plan_amplifier_run_points", return_value=patched):
                p1 = _service(inputs, _Instrument(), store, sid, grid).run()
            self.assertTrue(p1.get("protection_triggered"))
            protection = store.read_summary(sid).protection
            assert protection is not None and protection.triggered_round is not None
            trig_round = int(protection.triggered_round)

            _clear_protection(store, sid)

            def assert_direct_run_rejected(label: str, explicit_continue: bool, safety_passed: bool) -> None:
                inst = _Instrument()
                svc = _service(
                    inputs, inst, store, sid, grid,
                    explicit_continue=explicit_continue, safety_passed=safety_passed,
                )
                with self.subTest(case=label), self.assertRaises(MeasurementError):
                    svc.run()
                self.assertEqual(inst.rf_on_calls, 0, f"{label}: 不得开启 RF")
                self.assertEqual(inst.power_on_calls, 0, f"{label}: 不得上电")
                self.assertEqual(inst.measured_points, [], f"{label}: 不得采样")
                self.assertEqual(inst.setup_driver_amplifier_power.__self__.power_on_calls, 0)
                self.assertIs(store.read_summary(sid).delivery_status, TaskDeliveryStatus.MEASURING)

            assert_direct_run_rejected("cleared_no_lease_flags_false", False, False)
            assert_direct_run_rejected("cleared_no_lease_flags_true", True, True)

            # 空无关 IN_PROGRESS 轮行（0 点）不能绕过门禁。
            empty_round = trig_round + 10
            store.save_scan_round(
                sid,
                ScanRound(
                    stage_task_id=sid, scan_round=empty_round,
                    status=ScanRoundStatus.IN_PROGRESS, started_at=_utc_now(),
                ),
            )
            assert_direct_run_rejected("after_empty_unrelated_round_flags_false", False, False)
            assert_direct_run_rejected("after_empty_unrelated_round_flags_true", True, True)

            # 已有其它频点的新建/闭合轮也不能绕过；触发频点必须重扫。
            _commit_freq(store, sid, scan_round=empty_round + 1, frequency=1.0, powers=(-20.0, -15.0, -10.0, -5.0), closed=True)
            assert_direct_run_rejected("after_other_freq_closed_round_flags_false", False, False)
            assert_direct_run_rejected("after_other_freq_closed_round_flags_true", True, True)

            # 触发频点仅有未闭合的新建部分轮也不能让服务绕过门禁。
            _commit_freq(store, sid, scan_round=empty_round + 2, frequency=3.0, powers=(-20.0, -15.0), closed=False)
            assert_direct_run_rejected("after_trigger_freq_partial_round_flags_false", False, False)
            assert_direct_run_rejected("after_trigger_freq_partial_round_flags_true", True, True)

    def test_b2_partial_protection_rescan_interruption_recovers_via_lease_without_deadlock(self):
        from domain.resume.models import ResumeLifecycleState

        inputs = _make_inputs(frequencies=(1.0, 2.0, 3.0), powers=(-20.0, -15.0, -10.0, -5.0), max_input_power_dbm=10.0)
        sid = build_stage_task_id(RUN_ID, "amplifier")
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            store, sid = _make_store(tmp, grid)
            # run1：f1/f2 闭合，f3 保护中止。
            with patch("application.measurements.amplifier_service.plan_amplifier_run_points", return_value=_protection_plans_for(inputs, 3.0, 2)):
                p1 = _service(inputs, _Instrument(), store, sid, grid).run()
            self.assertTrue(p1.get("protection_triggered"))
            old_prot = store.read_summary(sid).protection
            assert old_prot is not None
            detail0 = store.load_task(sid)
            max_round0 = max(r.scan_round for r in detail0.rounds)

            # 先清除 run1 的 f3 保护；再在租约尝试内登记已闭合 f1 上的新保护并由租约关闭为
            # PROTECTION_ABORTED（S3.1 租约事实），随后操作者清除，覆盖“已闭合频点保护重扫中断”。
            from domain.resume.models import InterruptionKind
            from infrastructure.persistence.resume_session_lock import ResumeSessionLease

            _clear_protection(store, sid)
            old_prot = store.read_summary(sid).protection
            with ResumeSessionLease(Path(tmp), RUN_ID, store) as lease:
                lease.start_attempt(sid)
                store.save_protection(
                    sid,
                    ProtectionRecord(
                        stage_task_id=sid, triggered=True, active=True, operator_cleared=False,
                        trigger_reason="second protection on closed f1", triggered_round=max_round0,
                        triggered_point=old_prot.triggered_point.__class__(
                            stage_task_id=sid, measurement_type="amplifier", scan_round=max_round0,
                            frequency_ghz=1.0, power_dbm=grid.power_points_dbm[0],
                        ),
                    ),
                )
                lease.close_attempt(sid, kind=InterruptionKind.PROTECTION_TRIGGERED)
            self.assertIs(
                store.read_summary(sid).resume_state,
                ResumeLifecycleState.PROTECTION_BLOCKED,
            )
            _clear_protection(store, sid)

            # 第一次租约授权重扫：在 f1 第 2 个采样点后取消，留下部分 IN_PROGRESS 轮（f1 同时有旧闭合轮）。
            token = CancellationToken()
            inst_partial = _Instrument()
            inst_partial.on_sample = (
                lambda f, i: token.request_stop(reason="cancel partial protection rescan")
                if abs(f - 1.0) <= 1e-9 and i == 1 else None
            )
            with self.assertRaises(MeasurementCancelled):
                _run_lease_authorized_rescan(tmp, store, sid, grid, inputs, inst_partial, token=token)
            self.assertIn(
                store.read_summary(sid).resume_state,
                (ResumeLifecycleState.STOPPED, ResumeLifecycleState.INTERRUPTED),
            )
            partial_rounds = [
                r for r in store.load_task(sid).rounds
                if r.scan_round > max_round0 and r.status is ScanRoundStatus.IN_PROGRESS
            ]
            self.assertTrue(partial_rounds, "取消后应保留部分 IN_PROGRESS 重扫轮")

            # 无新租约握手的直接 run 拒绝开测（不因存在更新轮行而绕过）。
            inst_direct = _Instrument()
            with self.assertRaises(MeasurementError):
                _service(inputs, inst_direct, store, sid, grid, explicit_continue=False, safety_passed=False).run()
            with self.assertRaises(MeasurementError):
                _service(inputs, inst_direct, store, sid, grid, explicit_continue=True, safety_passed=True).run()
            self.assertEqual(inst_direct.rf_on_calls, 0)
            self.assertEqual(inst_direct.measured_points, [])
            self.assertIs(store.read_summary(sid).delivery_status, TaskDeliveryStatus.MEASURING)

            # 重新经租约授权后可解除中断并完成全阶段（从 f1 首计划功率新轮重扫）。
            inst_retry = _Instrument()
            final = _run_lease_authorized_rescan(tmp, store, sid, grid, inputs, inst_retry)
            self.assertTrue(final.get("complete"), f"租约重授权后必须完成而非死锁: {final}")
            after = store.load_task(sid)
            f1_new_closed = [
                r for r in after.rounds
                if r.scan_round > max_round0 and r.is_valid_completed
                and any(
                    p.point.scan_round == r.scan_round and abs(p.point.frequency_ghz - 1.0) <= 1e-9
                    for p in after.points
                )
            ]
            self.assertTrue(f1_new_closed, "触发频点 f1 必须在更新轮次闭合")
            summary = store.read_summary(sid)
            self.assertIs(summary.delivery_status, TaskDeliveryStatus.PENDING_PUBLISH)
            self.assertIsNot(summary.resume_state, ResumeLifecycleState.PROTECTION_BLOCKED)

    def test_b3_protection_persistence_never_writes_attempts(self):
        from domain.resume.models import AttemptOutcome, ResumeLifecycleState
        from infrastructure.persistence.resume_session_lock import ResumeSessionLease

        # 1) 无外部租约保护：服务只写 ProtectionRecord 与 PROTECTION_ABORTED 轮，不写 attempts。
        inputs = _make_inputs(frequencies=(1.0, 2.0), powers=(-20.0, -15.0, -10.0, -5.0), max_input_power_dbm=10.0)
        sid = build_stage_task_id(RUN_ID, "amplifier")
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            store, sid = _make_store(tmp, grid)
            with patch.object(store, "save_attempt", wraps=store.save_attempt) as attempt_spy, patch(
                "application.measurements.amplifier_service.plan_amplifier_run_points",
                return_value=_protection_plans_for(inputs, 2.0, 2),
            ):
                payload = _service(inputs, _Instrument(), store, sid, grid).run()
            self.assertTrue(payload.get("protection_triggered"))
            self.assertEqual(attempt_spy.call_count, 0, "S2.4 服务不得自行写测量尝试记录")
            self.assertEqual(store.load_task(sid).attempts, (), "保护持久化不得追加合成 attempt")
            summary = store.read_summary(sid)
            self.assertTrue(summary.protection.active)
            self.assertIs(summary.resume_state, ResumeLifecycleState.PROTECTION_BLOCKED)

            # 清除保护后也不产生未经租约授权的恢复状态/attempt/开测。
            _clear_protection(store, sid)
            inst_retry = _Instrument()
            with patch.object(store, "save_attempt", wraps=store.save_attempt) as attempt_spy2:
                with self.assertRaises(MeasurementError):
                    _service(inputs, inst_retry, store, sid, grid).run()
            self.assertEqual(attempt_spy2.call_count, 0)
            self.assertEqual(store.load_task(sid).attempts, ())
            self.assertEqual(inst_retry.rf_on_calls, 0)
            self.assertIs(store.read_summary(sid).delivery_status, TaskDeliveryStatus.MEASURING)

        # 2) 外部租约 ACTIVE 尝试内发生保护：服务不关闭原 ACTIVE 行、不追加合成 PROTECTION_ABORTED attempt。
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            store, sid = _make_store(tmp, grid)
            with ResumeSessionLease(Path(tmp), RUN_ID, store) as lease:
                lease.start_attempt(sid)
                with patch.object(store, "save_attempt", wraps=store.save_attempt) as attempt_spy, patch(
                    "application.measurements.amplifier_service.plan_amplifier_run_points",
                    return_value=_protection_plans_for(inputs, 2.0, 1),
                ):
                    p = _service(inputs, _Instrument(), store, sid, grid).run()
                self.assertTrue(p.get("protection_triggered"))
                self.assertEqual(attempt_spy.call_count, 0, "租约内保护也不得由服务调用 save_attempt")
                attempts_now = store.load_task(sid).attempts
                self.assertEqual(len(attempts_now), 1)
                self.assertIs(attempts_now[0].outcome, AttemptOutcome.ACTIVE)
                self.assertIs(store.read_summary(sid).resume_state, ResumeLifecycleState.PROTECTION_BLOCKED)
            # 租约退出收尾其 ACTIVE 行后，保护记录仍有效阻断任何无租约直接开测。
            self.assertTrue(store.read_summary(sid).protection.blocks_resume)
            inst_after_lease = _Instrument()
            with self.assertRaises(MeasurementError):
                _service(inputs, inst_after_lease, store, sid, grid).run()
            self.assertEqual(inst_after_lease.rf_on_calls, 0)
            self.assertEqual(inst_after_lease.measured_points, [])
            self.assertIs(store.read_summary(sid).resume_state, ResumeLifecycleState.PROTECTION_BLOCKED)

    def test_b3_lease_handshake_resume_completes_without_protection_blocked_residue(self):
        from domain.resume.models import RecoveryRecord, ResumeLifecycleState
        from application.resume.management_service import resume_in_active_lease
        from infrastructure.persistence.resume_session_lock import ResumeSessionLease

        inputs = _make_inputs(frequencies=(1.0, 2.0), powers=(-20.0, -15.0, -10.0, -5.0), max_input_power_dbm=10.0)
        sid = build_stage_task_id(RUN_ID, "amplifier")
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            store, sid = _make_store(tmp, grid)
            with patch("application.measurements.amplifier_service.plan_amplifier_run_points", return_value=_protection_plans_for(inputs, 2.0, 2)):
                p1 = _service(inputs, _Instrument(), store, sid, grid).run()
            self.assertTrue(p1.get("protection_triggered"))
            self.assertEqual(store.load_task(sid).attempts, ())
            _clear_protection(store, sid)

            # 仅有 ACTIVE attempt（start_attempt）但缺安全门/RecoveryRecord 握手事实也不能开测。
            from infrastructure.persistence.resume_session_lock import ResumeSessionLease as _Lease
            with _Lease(Path(tmp), RUN_ID, store) as lease_only:
                lease_only.start_attempt(sid)
                inst_partial_handshake = _Instrument()
                with self.assertRaises(MeasurementError):
                    _service(inputs, inst_partial_handshake, store, sid, grid).run()
                self.assertEqual(inst_partial_handshake.rf_on_calls, 0)
                lease_only.close_attempt(sid)

            # 完整 S3.2 握手顺序（同一 lease：resume_in_active_lease -> start_attempt -> RecoveryRecord）。
            with ResumeSessionLease(Path(tmp), RUN_ID, store) as lease:
                authorized = resume_in_active_lease(lease, _safety_check_request(sid), grid=grid)
                self.assertEqual(authorized.reason, "protection_rescan")
                self.assertAlmostEqual(authorized.frequency_ghz, 2.0)
                self.assertAlmostEqual(authorized.power_dbm, grid.power_points_dbm[0])
                attempt = lease.start_attempt(sid)
                store.save_recovery(
                    sid,
                    RecoveryRecord(
                        stage_task_id=sid,
                        attempt_id=attempt.attempt_id,
                        resumed_at=_utc_now(),
                        start_position=authorized,
                        explicit_continue=True,
                        safety_check_id="s32-full-gate-check",
                        protection_rescan=True,
                    )
                )
                inst_ok = _Instrument()
                with patch.object(store, "save_attempt", wraps=store.save_attempt) as attempt_spy:
                    result = _service(inputs, inst_ok, store, sid, grid).run()
                self.assertEqual(attempt_spy.call_count, 0, "握手后测量过程服务也不写 attempt")
                self.assertTrue(result.get("complete"))
                self.assertIs(store.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH)
                # 首个测量功率点是触发频点首个计划功率点（每次 sweep 前会 set_power(-40) 初始源功率）。
                self.assertIn(grid.power_points_dbm[0], inst_ok.power_history[:3])
                lease.complete_attempt(sid)

            summary = store.read_summary(sid)
            self.assertIs(summary.delivery_status, TaskDeliveryStatus.PENDING_PUBLISH)
            self.assertIsNot(summary.resume_state, ResumeLifecycleState.PROTECTION_BLOCKED)
            self.assertIs(summary.resume_state, ResumeLifecycleState.MEASUREMENT_COMPLETE)

    def test_b4_service_uses_only_frozen_resume_store_port_methods(self):
        from application.ports.resume_store import ResumeStorePort

        inputs = _make_inputs(frequencies=(1.0, 2.0), powers=(-20.0, -15.0, -10.0, -5.0))
        sid = build_stage_task_id(RUN_ID, "amplifier")
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            real_store, sid = _make_store(tmp, grid)
            pstore = _PurePortStore(real_store)
            self.assertIsInstance(pstore, ResumeStorePort)
            self.assertFalse(hasattr(pstore, "read_completion_markers"))
            self.assertFalse(hasattr(pstore, "read_formal_result_rounds"))

            inst = _Instrument()
            svc = _service(inputs, inst, pstore, sid, grid)
            self.assertTrue(svc.resume_enabled)
            payload = svc.run()
            self.assertTrue(payload.get("complete"), f"纯 ResumeStorePort 实现必须能正常完成: {payload}")
            self.assertTrue(svc.is_formal_result_complete())
            self.assertIs(real_store.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH)
            self.assertNotIn("read_completion_markers", pstore.called_methods)
            self.assertNotIn("read_formal_result_rounds", pstore.called_methods)

        # 纯端口下 B1 口径也一致：旧闭合轮 + 新 IN_PROGRESS 轮不可判完成或跳过。
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            real_store, sid = _make_store(tmp, grid)
            _commit_freq(real_store, sid, scan_round=1, frequency=1.0, powers=(-20.0, -15.0, -10.0, -5.0), closed=True)
            _commit_freq(real_store, sid, scan_round=2, frequency=1.0, powers=(-20.0,), closed=False)
            pstore = _PurePortStore(real_store)
            svc = _service(inputs, _Instrument(), pstore, sid, grid)
            self.assertFalse(svc.is_formal_result_complete())
            self.assertIn(1.0, [f.ghz for f in svc._plan_resume().pending_frequencies])
            self.assertNotIn("read_completion_markers", pstore.called_methods)
            self.assertNotIn("read_formal_result_rounds", pstore.called_methods)

    def test_m1_early_stop_progress_counts_only_real_sampled_points(self):
        powers = (-20.0, -15.0, -10.0, -5.0, 0.0, 5.0)
        inputs = _make_inputs(frequencies=(1.0, 2.0, 3.0), powers=powers, compression_db=3.0)
        sid = build_stage_task_id(RUN_ID, "amplifier")
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            store, sid = _make_store(tmp, grid)
            sink = _Sink()
            gain_curve = lambda freq, index, sg: 15.5 if index >= 3 else 20.0
            svc = _service(inputs, _Instrument(gain_for=gain_curve), store, sid, grid, sink=sink)
            payload = svc.run()
            self.assertTrue(payload.get("complete"))

            fractions = [e.fraction for e in sink.of_type(ProgressEvent)]
            self.assertTrue(fractions)
            self.assertEqual(fractions, sorted(fractions), "进度事件单调不减")
            planned = grid.planned_points_total
            for fraction in fractions:
                scaled = fraction * planned
                self.assertAlmostEqual(
                    scaled, round(scaled), places=6,
                    msg="每个进度 fraction 必须对应真实整数已提交点数，不伪造边界进度",
                )
                self.assertLessEqual(round(scaled), 12, "早停进度不得计入未采样尾部点")
            self.assertAlmostEqual(fractions[-1], 12 / planned, places=9)
            progress = store.read_progress(sid)
            self.assertEqual(progress.committed_valid_points, 12)
            self.assertEqual(progress.planned_points_total, 18)
            self.assertEqual(set(progress.valid_frequencies), {1.0, 2.0, 3.0})
            self.assertEqual(len(store.load_task(sid).points), 12)

    def test_l1_checkpoint_only_second_instance_allocates_new_rounds(self):
        from application.resume.checkpoint import PointCommitAdapter

        inputs = _make_inputs(frequencies=(1.0, 2.0), powers=(-20.0, -15.0, -10.0, -5.0))
        sid = build_stage_task_id(RUN_ID, "amplifier")
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            store, sid = _make_store(tmp, grid)
            adapter1 = PointCommitAdapter(store, stage_task_id=sid)
            svc1 = _service(
                inputs, _Instrument(), None, sid, grid,
                extra_service_kwargs={"resume_store": None, "checkpoint": adapter1},
            )
            p1 = svc1.run()
            self.assertEqual(p1.get("status"), "completed")
            rounds_after_1 = {r.scan_round for r in store.load_task(sid).rounds}
            self.assertEqual(len(rounds_after_1), 2)

            adapter2 = PointCommitAdapter(
                store,
                stage_task_id=sid,
                initial_progress=store.read_progress(sid),
            )
            svc2 = _service(
                inputs, _Instrument(), None, sid, grid,
                extra_service_kwargs={"resume_store": None, "checkpoint": adapter2},
            )
            p2 = svc2.run()
            self.assertEqual(p2.get("status"), "completed")
            detail = store.load_task(sid)
            new_points = [p for p in detail.points if p.point.scan_round not in rounds_after_1]
            self.assertEqual(len(new_points), 8, "第二实例 checkpoint-only 提交必须使用全新轮次")


class AmplifierD2ProtectionPersistenceFailureTests(unittest.TestCase):
    """D2：保护记录写失败与触发后落库前中断一律 fail-closed，且不留可续测后门。"""

    @staticmethod
    def _fail_save_protection(error_text: str, real_save):
        """只让“保护触发事实”写入失败：风险窗口开始前的 armed 写入照常真实落库。

        这正模拟“落库前中断/触发写失败”边界：armed 事实已显式持久化，恢复侧据此
        fail-closed；若把 armed 写入也当成可选 best-effort，才会留下 fail-open 后门。
        """

        def _raiser(stage_task_id, protection):
            if not protection.triggered:
                return real_save(stage_task_id, protection)
            raise ResumeStoreError(
                error_text, stage_task_id=stage_task_id, operation="save_protection"
            )

        return _raiser

    def _amp_inputs(self):
        return _make_inputs(
            frequencies=(1.0, 2.0),
            powers=(-20.0, -15.0, -10.0, -5.0),
            max_input_power_dbm=10.0,
        )

    def test_d2_protection_record_write_failure_leaves_trace_and_blocks_resume(self):
        inputs = self._amp_inputs()
        sid = build_stage_task_id(RUN_ID, "amplifier")
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            store, sid = _make_store(tmp, grid)
            sink = _Sink()
            inst = _Instrument()
            with patch.object(
                store, "save_protection", side_effect=self._fail_save_protection("模拟保护事实写入失败", store.save_protection)
            ), patch(
                "application.measurements.amplifier_service.plan_amplifier_run_points",
                return_value=_protection_plans_for(inputs, 2.0, 1),
            ):
                with self.assertRaises(AmplifierProtectionError) as caught:
                    _service(inputs, inst, store, sid, grid, sink=sink).run()
            self.assertEqual(caught.exception.reason_code, "protection_persist_failed")
            # 写失败路径照常报警 + 安全清理；保护轮绝不进入正式曲线。
            self.assertTrue(
                [e for e in sink.of_type(MessageEvent) if getattr(e, "level", None) == "error"]
            )
            self.assertGreaterEqual(inst.rf_off_calls, 1)
            self.assertGreaterEqual(inst.power_off_calls, 1)
            self.assertGreaterEqual(inst.close_calls, 1)
            # 触发保护行确实未落库（触发写失败），但 armed 风险窗口事实已显式持久化，
            # 且回退落了一条 PROTECTION_ABORTED 轮作为独立触发证据。
            protection_after = store.read_summary(sid).protection
            self.assertIsNotNone(protection_after)
            self.assertFalse(protection_after.triggered)
            self.assertTrue(protection_after.armed)
            self.assertEqual(store.load_task(sid).attempts, ())
            self.assertTrue(
                [
                    r for r in store.load_task(sid).rounds
                    if r.status is ScanRoundStatus.PROTECTION_ABORTED
                ]
            )

            # 续测必须 fail-closed：保护状态无法确认；零仪器动作、零采点、存档不改写。
            points_before = store.load_task(sid).points
            rounds_before = store.load_task(sid).rounds
            inst_resume = _Instrument()
            with self.assertRaises(AmplifierProtectionError) as resumed:
                _service(inputs, inst_resume, store, sid, grid)._plan_resume()
            self.assertEqual(resumed.exception.reason_code, "protection_state_unknown")
            self.assertEqual(inst_resume.rf_on_calls, 0)
            self.assertEqual(inst_resume.power_on_calls, 0)
            self.assertEqual(inst_resume.measured_points, [])
            # 拒绝不改写存档（无回填、点数/轮次不变），armed 风险窗口事实仍在。
            protection_now = store.read_summary(sid).protection
            self.assertIsNotNone(protection_now)
            self.assertTrue(protection_now.armed)
            self.assertEqual(store.load_task(sid).points, points_before)
            self.assertEqual(store.load_task(sid).rounds, rounds_before)

    def test_d2_protection_trigger_in_lease_with_write_failure_blocks_after_attempt_close(self):
        from infrastructure.persistence.resume_session_lock import ResumeSessionLease

        inputs = self._amp_inputs()
        sid = build_stage_task_id(RUN_ID, "amplifier")
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            store, sid = _make_store(tmp, grid)
            with ResumeSessionLease(Path(tmp), RUN_ID, store) as lease:
                lease.start_attempt(sid)
                with patch.object(
                    store, "save_protection",
                    side_effect=self._fail_save_protection("模拟触发后落库前中断", store.save_protection),
                ), patch(
                    "application.measurements.amplifier_service.plan_amplifier_run_points",
                    return_value=_protection_plans_for(inputs, 2.0, 1),
                ):
                    with self.assertRaises(AmplifierProtectionError) as caught:
                        _service(inputs, _Instrument(), store, sid, grid).run()
                self.assertEqual(caught.exception.reason_code, "protection_persist_failed")
                # 租约持有方按保护触发收尾本次尝试（触发事实落到 attempts）。
                lease.close_attempt(sid, kind=InterruptionKind.PROTECTION_TRIGGERED)
            detail = store.load_task(sid)
            self.assertTrue(
                any(a.outcome is AttemptOutcome.PROTECTION_ABORTED for a in detail.attempts)
            )
            protection_after = store.read_summary(sid).protection
            self.assertIsNotNone(protection_after)
            self.assertFalse(protection_after.triggered)
            self.assertTrue(protection_after.armed)
            self.assertIs(
                store.read_summary(sid).resume_state,
                ResumeLifecycleState.PROTECTION_BLOCKED,
            )
            inst_resume = _Instrument()
            with self.assertRaises(AmplifierProtectionError) as resumed:
                _service(inputs, inst_resume, store, sid, grid)._plan_resume()
            self.assertEqual(resumed.exception.reason_code, "protection_state_unknown")
            self.assertEqual(inst_resume.rf_on_calls, 0)
            self.assertEqual(inst_resume.measured_points, [])

    def test_d2_contradictory_protection_row_with_round_evidence_blocks_service_resume(self):
        inputs = self._amp_inputs()
        sid = build_stage_task_id(RUN_ID, "amplifier")
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            store, sid = _make_store(tmp, grid)
            store.save_protection(
                sid,
                ProtectionRecord(
                    stage_task_id=sid, triggered=False, active=False, operator_cleared=False
                ),
            )
            store.save_scan_round(
                sid,
                ScanRound(
                    stage_task_id=sid,
                    scan_round=1,
                    status=ScanRoundStatus.PROTECTION_ABORTED,
                    started_at=ROUND_STARTED,
                    ended_at=_utc_now(),
                    protection_triggered=True,
                ),
            )
            inst_resume = _Instrument()
            with self.assertRaises(AmplifierProtectionError) as resumed:
                _service(inputs, inst_resume, store, sid, grid)._plan_resume()
            self.assertEqual(resumed.exception.reason_code, "protection_state_unknown")
            self.assertEqual(inst_resume.rf_on_calls, 0)
            self.assertEqual(inst_resume.measured_points, [])

    def test_d2_protection_message_sink_raises_keeps_armed_true_and_blocks_resume(self):
        """触发越限后 MessageEvent 回调抛异常：armed 不得被 finally 清掉，恢复仍 fail-closed。"""
        from domain.resume.models import (
            PROTECTION_STATE_UNKNOWN,
            resolve_protection_state,
        )

        inputs = _make_inputs(
            frequencies=(2.0,),
            powers=(-20.0, -15.0, -10.0, -5.0),
            max_input_power_dbm=10.0,
        )
        sid = build_stage_task_id(RUN_ID, "amplifier")
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            store, sid = _make_store(tmp, grid)
            sink = _Sink()
            inst = _Instrument()

            def raise_on_protection_message(event):
                if isinstance(event, MessageEvent) and "DUT 输入保护触发" in str(
                    getattr(event, "message", "")
                ):
                    raise RuntimeError("模拟保护触发消息回调异常")

            sink.on_publish = raise_on_protection_message
            with patch(
                "application.measurements.amplifier_service.plan_amplifier_run_points",
                return_value=_protection_plans_for(inputs, 2.0, 0),
            ):
                with self.assertRaises(RuntimeError) as caught:
                    _service(inputs, inst, store, sid, grid, sink=sink).run()
            self.assertIn("消息回调异常", str(caught.exception))
            # 状态不变量：越限必须先置不可清除状态，回调异常时 finally 不再 disarm。
            protection = store.read_summary(sid).protection
            self.assertIsNotNone(protection)
            self.assertTrue(protection.armed, "回调异常不得把 armed 清成 False（否则恢复 fail-open）")
            self.assertFalse(protection.triggered)
            # 无触发记录时解析为 unknown；后续续测入口即拒绝且零仪器动作/采点。
            summary = store.read_summary(sid)
            detail = store.load_task(sid)
            resolution = resolve_protection_state(
                protection,
                stage="amplifier",
                resume_state=summary.resume_state,
                rounds=detail.rounds,
                attempts=detail.attempts,
                last_interruption=summary.last_interruption,
            )
            self.assertEqual(resolution.status, PROTECTION_STATE_UNKNOWN)
            self.assertTrue(resolution.blocks_resume)
            inst_resume = _Instrument()
            with self.assertRaises(AmplifierProtectionError) as resumed:
                _service(inputs, inst_resume, store, sid, grid)._plan_resume()
            self.assertEqual(resumed.exception.reason_code, "protection_state_unknown")
            self.assertEqual(inst_resume.rf_on_calls, 0)
            self.assertEqual(inst_resume.power_on_calls, 0)
            self.assertEqual(inst_resume.measured_points, [])


class AmplifierS24ReviewFinalRegressionTests(unittest.TestCase):
    """review-final 独审 B2（公开扫描旁路）与 B1 同族（缺 marker 闭合分裂）持久回归。"""

    @staticmethod
    def _recovery_record(**kwargs):
        return RecoveryRecord(**kwargs)

    def _assert_zero_hardware(self, inst: _Instrument, label: str) -> None:
        self.assertEqual(inst.rf_on_calls, 0, f"{label}: 不得开启 RF")
        self.assertEqual(inst.power_on_calls, 0, f"{label}: 不得执行上电序列")
        self.assertEqual(inst.power_history, [], f"{label}: 不得下发任何 set_power")
        self.assertEqual(inst.frequencies_set, [], f"{label}: 不得下发频率设置")
        self.assertEqual(inst.measured_points, [], f"{label}: 不得采样")
        self.assertNotIn("setup_dut", inst.actions, f"{label}: 不得配置 DUT 电源")
        self.assertNotIn("setup_driver", inst.actions, f"{label}: 不得配置驱动电源")

    @staticmethod
    def _commit_completed_without_marker(
        store: SqliteResumeStore, sid: str, *, scan_round: int, frequency: float, powers: tuple[float, ...]
    ) -> None:
        """仅用公开端口 ``commit_point`` 写 COMPLETED 点齐但 completed_frequencies 为空的轮次。"""
        for index, power in enumerate(powers):
            last = index == len(powers) - 1
            rnd = ScanRound(
                stage_task_id=sid,
                scan_round=scan_round,
                status=ScanRoundStatus.COMPLETED if last else ScanRoundStatus.IN_PROGRESS,
                started_at=ROUND_STARTED,
                ended_at=_utc_now() if last else None,
                protection_triggered=False,
            )
            store.commit_point(
                sid,
                _amp_point(sid, scan_round=scan_round, frequency=frequency, power=power),
                markers=CompletionMarkers(
                    stage_task_id=sid, scan_round=scan_round, completed_frequencies=()
                ),
                scan_round=rnd,
            )

    def _trigger_protection(
        self, tmp: str, store, sid: str, grid, inputs, *, in_lease: bool, trigger_freq: float = 1.0, trigger_index: int = 0
    ) -> dict[str, Any]:
        with patch(
            "application.measurements.amplifier_service.plan_amplifier_run_points",
            return_value=_protection_plans_for(inputs, trigger_freq, trigger_index),
        ):
            if in_lease:
                from infrastructure.persistence.resume_session_lock import ResumeSessionLease

                with ResumeSessionLease(Path(tmp), RUN_ID, store) as lease:
                    lease.start_attempt(sid)
                    payload = _service(inputs, _Instrument(), store, sid, grid).run()
                    lease.close_attempt(sid, kind=InterruptionKind.PROTECTION_TRIGGERED)
                    return payload
            return _service(inputs, _Instrument(), store, sid, grid).run()

    def test_b2_active_protection_public_sweep_and_usecase_rejected_before_hardware(self):
        powers = (-20.0, -15.0, -10.0, -5.0)
        inputs = _make_inputs(
            frequencies=(1.0, 2.0), powers=powers, max_input_power_dbm=10.0
        )
        sid = build_stage_task_id(RUN_ID, "amplifier")
        for in_lease in (False, True):
            with self.subTest(in_lease=in_lease), tempfile.TemporaryDirectory() as tmp:
                grid = _planned_grid(sid, inputs)
                store, sid = _make_store(tmp, grid)
                self._trigger_protection(
                    tmp, store, sid, grid, inputs,
                    in_lease=in_lease, trigger_freq=1.0, trigger_index=0,
                )
                summary = store.read_summary(sid)
                self.assertIs(summary.resume_state, ResumeLifecycleState.PROTECTION_BLOCKED)
                self.assertTrue(summary.protection.blocks_resume)

                for sweep_freq in (2.0, 1.0):
                    inst = _Instrument()
                    svc = _service(
                        inputs, inst, store, sid, grid,
                        explicit_continue=True, safety_passed=True,
                    )
                    with self.assertRaises(AmplifierProtectionError):
                        svc.perform_power_sweep(sweep_freq)
                    self._assert_zero_hardware(inst, f"active service sweep {sweep_freq}")

                # UseCase 公开 perform_power_sweep 入口同样受门禁保护
                inst_uc = _Instrument()
                uc, *_ = _use_case(inputs, inst_uc, store, sid, grid)
                with self.assertRaises(AmplifierProtectionError):
                    uc.perform_power_sweep(2.0)
                self._assert_zero_hardware(inst_uc, "active use_case sweep")

    def test_b2_public_sweep_params_cannot_forge_authorization_during_protection(self):
        powers = (-20.0, -15.0, -10.0, -5.0)
        inputs = _make_inputs(
            frequencies=(1.0, 2.0), powers=powers, max_input_power_dbm=10.0
        )
        sid = build_stage_task_id(RUN_ID, "amplifier")
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            store, sid = _make_store(tmp, grid)
            self._trigger_protection(
                tmp, store, sid, grid, inputs, in_lease=False, trigger_freq=1.0, trigger_index=0
            )
            max_round = max(r.scan_round for r in store.load_task(sid).rounds)
            normal_points = _custom_scan_plans(inputs, {})[inputs.frequencies[0]]
            inst = _Instrument()
            svc = _service(inputs, inst, store, sid, grid)
            with self.assertRaises(AmplifierProtectionError):
                svc.perform_power_sweep(
                    1.0,
                    frequency_index=0,
                    frequency_count=1,
                    scan_points=normal_points,
                    scan_round_number=max_round + 1,
                )
            self._assert_zero_hardware(inst, "forged scan_round_number/scan_points")

    def test_b2_cleared_protection_public_sweep_and_run_without_lease_never_publish(self):
        powers = (-20.0, -15.0, -10.0, -5.0)
        inputs = _make_inputs(
            frequencies=(1.0, 2.0), powers=powers, max_input_power_dbm=10.0
        )
        sid = build_stage_task_id(RUN_ID, "amplifier")
        for in_lease in (False, True):
            with self.subTest(in_lease=in_lease), tempfile.TemporaryDirectory() as tmp:
                grid = _planned_grid(sid, inputs)
                store, sid = _make_store(tmp, grid)
                self._trigger_protection(
                    tmp, store, sid, grid, inputs,
                    in_lease=in_lease, trigger_freq=1.0, trigger_index=1,
                )
                _clear_protection(store, sid)
                state_after_clear = store.read_summary(sid).resume_state
                if in_lease:
                    self.assertIs(state_after_clear, ResumeLifecycleState.PROTECTION_BLOCKED)
                else:
                    self.assertIs(state_after_clear, ResumeLifecycleState.MEASURING)

                rounds_before = len(store.load_task(sid).rounds)
                # 保护清除后无租约握手：无论 flags True/False，公开 sweep 必须在硬件动作前拒绝
                for ec, sp in ((False, False), (True, True)):
                    inst_sweep = _Instrument()
                    svc_sweep = _service(
                        inputs, inst_sweep, store, sid, grid,
                        explicit_continue=ec, safety_passed=sp,
                    )
                    with self.assertRaises(AmplifierProtectionError):
                        svc_sweep.perform_power_sweep(1.0)
                    self._assert_zero_hardware(inst_sweep, f"cleared sweep flags=({ec},{sp})")
                    self.assertEqual(len(store.load_task(sid).rounds), rounds_before)

                inst_uc = _Instrument()
                uc, *_ = _use_case(
                    inputs, inst_uc, store, sid, grid,
                    explicit_continue=False, safety_passed=False,
                )
                with self.assertRaises(AmplifierProtectionError):
                    uc.perform_power_sweep(1.0)
                self._assert_zero_hardware(inst_uc, "cleared use_case sweep")

                # 直接 run 同样拒绝，不得进入 PENDING_PUBLISH
                for ec, sp in ((False, False), (True, True)):
                    inst_run = _Instrument()
                    with self.assertRaises(AmplifierProtectionError):
                        _service(
                            inputs, inst_run, store, sid, grid,
                            explicit_continue=ec, safety_passed=sp,
                        ).run()
                    self._assert_zero_hardware(inst_run, f"cleared run flags=({ec},{sp})")
                self.assertIs(
                    store.read_summary(sid).delivery_status, TaskDeliveryStatus.MEASURING
                )

    def test_b2_forged_closed_round_after_clear_cannot_unlock_run_without_lease(self):
        powers = (-20.0, -15.0, -10.0, -5.0)
        inputs = _make_inputs(
            frequencies=(1.0, 2.0), powers=powers, max_input_power_dbm=10.0
        )
        sid = build_stage_task_id(RUN_ID, "amplifier")
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            store, sid = _make_store(tmp, grid)
            self._trigger_protection(
                tmp, store, sid, grid, inputs, in_lease=False, trigger_freq=1.0, trigger_index=1
            )
            trig_round = int(store.read_summary(sid).protection.triggered_round)
            _clear_protection(store, sid)
            self.assertIs(
                store.read_summary(sid).resume_state, ResumeLifecycleState.MEASURING
            )
            # 外部用公开端口直接写一个触发轮之后的 f1 非授权闭合轮（有 marker 有点）
            forged_rn = trig_round + 1
            _commit_freq(
                store, sid, scan_round=forged_rn, frequency=1.0, powers=powers, closed=True
            )
            self.assertIn(1.0, store.read_progress(sid).valid_frequencies)

            for ec, sp in ((False, False), (True, True)):
                inst = _Instrument()
                with self.assertRaises(AmplifierProtectionError):
                    _service(
                        inputs, inst, store, sid, grid,
                        explicit_continue=ec, safety_passed=sp,
                    ).run()
                self._assert_zero_hardware(inst, f"forged closed round run flags=({ec},{sp})")
            self.assertIs(
                store.read_summary(sid).delivery_status, TaskDeliveryStatus.MEASURING
            )

            # 合法租约握手后从触发频点首计划功率点授权重扫并完成（不死锁）
            inst_ok = _Instrument()
            result = _run_lease_authorized_rescan(
                tmp, store, sid, grid, inputs, inst_ok
            )
            self.assertTrue(result.get("complete"))
            self.assertIs(
                store.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH
            )
            formal = store.read_formal_result_rounds(sid)
            self.assertGreater(formal[1.0].scan_round, forged_rn)

    def test_b2_unprotected_general_sweep_remains_compatible_and_lease_handshake_works(self):
        powers = (-20.0, -15.0, -10.0, -5.0)
        inputs = _make_inputs(
            frequencies=(1.0, 2.0), powers=powers, max_input_power_dbm=10.0
        )
        sid = build_stage_task_id(RUN_ID, "amplifier")
        # 1) 从未触发保护的一般扫描：公开 perform_power_sweep 与 UseCase.perform_power_sweep 保持兼容
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            store, sid = _make_store(tmp, grid)
            r1 = _service(inputs, _Instrument(), store, sid, grid).perform_power_sweep(1.0)
            self.assertEqual(r1.get("status"), "completed")
            inst_uc = _Instrument()
            uc, *_ = _use_case(inputs, inst_uc, store, sid, grid)
            r2 = uc.perform_power_sweep(2.0)
            self.assertEqual(r2.get("status"), "completed")
            self.assertEqual(len(inst_uc.measured_points), 4)

        # 2) 有租约握手时，公开 perform_power_sweep 在授权起点频点可正常执行
        with tempfile.TemporaryDirectory() as tmp:
            from infrastructure.persistence.resume_session_lock import ResumeSessionLease

            grid = _planned_grid(sid, inputs)
            store, sid = _make_store(tmp, grid)
            self._trigger_protection(
                tmp, store, sid, grid, inputs, in_lease=False, trigger_freq=1.0, trigger_index=0
            )
            _clear_protection(store, sid)
            with ResumeSessionLease(Path(tmp), RUN_ID, store) as lease:
                summary_now = store.read_summary(sid)
                next_rn = max(
                    summary_now.progress.scan_round + 1,
                    int(summary_now.protection.triggered_round or 1) + 1,
                    max((r.scan_round for r in store.load_task(sid).rounds), default=0) + 1,
                )
                authorized = determine_resume_start(
                    sid, grid, summary_now.progress.markers,
                    next_scan_round=next_rn, protection=summary_now.protection,
                )
                att = lease.start_attempt(sid)
                store.save_recovery(
                    sid,
                    self._recovery_record(
                        stage_task_id=sid,
                        attempt_id=att.attempt_id,
                        resumed_at=_utc_now(),
                        start_position=authorized,
                        explicit_continue=True,
                        safety_check_id="sc-public-sweep",
                        protection_rescan=True,
                    ),
                )
                inst_auth = _Instrument()
                sweep_res = _service(
                    inputs, inst_auth, store, sid, grid
                ).perform_power_sweep(1.0)
                self.assertEqual(sweep_res.get("status"), "completed")
                self.assertEqual(len(inst_auth.measured_points), 4)
                # 完成剩余频点后收尾租约尝试
                result = _service(inputs, _Instrument(), store, sid, grid).run()
                self.assertTrue(result.get("complete"))
                lease.complete_attempt(sid)
            self.assertIs(
                store.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH
            )

    def test_b1_completed_round_missing_marker_rescans_not_deadlocks_to_publish(self):
        powers = (-20.0, -15.0, -10.0, -5.0)
        inputs = _make_inputs(frequencies=(1.0, 2.0), powers=powers)
        sid = build_stage_task_id(RUN_ID, "amplifier")
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            store, sid = _make_store(tmp, grid)
            self._commit_completed_without_marker(
                store, sid, scan_round=1, frequency=1.0, powers=powers
            )
            self.assertEqual(store.read_progress(sid).valid_frequencies, ())

            svc = _service(inputs, _Instrument(), store, sid, grid)
            self.assertEqual(svc._progress_closed_frequencies(store.load_task(sid)), ())
            self.assertFalse(svc.is_formal_result_complete())
            detail_before = store.load_task(sid)
            old_points_count = len(detail_before.points)
            self.assertEqual(old_points_count, 4)

            inst = _Instrument()
            pr = _service(inputs, inst, store, sid, grid).run()
            self.assertTrue(pr.get("complete"))
            self.assertTrue(_service(inputs, _Instrument(), store, sid, grid).is_formal_result_complete())
            self.assertIs(
                store.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH
            )
            measured_freqs = [round(f, 6) for f, _ in inst.measured_points]
            self.assertIn(1.0, measured_freqs, "缺 marker 的 f1 必须真实重扫而非跳过")
            self.assertIn(2.0, measured_freqs, "未扫的 f2 必须测量")

            formal = store.read_formal_result_rounds(sid)
            self.assertGreater(formal[1.0].scan_round, 1, "f1 正式曲线必须来自新闭合轮")
            self.assertGreater(formal[2.0].scan_round, 1)
            # 旧缺 marker 轮保持只读可查看
            detail_after = store.load_task(sid)
            old_round = next(r for r in detail_after.rounds if r.scan_round == 1)
            self.assertIs(old_round.status, ScanRoundStatus.COMPLETED)

    def test_b1_missing_marker_mixed_with_valid_marker_rescans_only_missing_frequency(self):
        powers = (-20.0, -15.0, -10.0, -5.0)
        inputs = _make_inputs(frequencies=(1.0, 2.0), powers=powers)
        sid = build_stage_task_id(RUN_ID, "amplifier")
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            store, sid = _make_store(tmp, grid)
            # f2 在轮 1 正常带 marker 闭合；f1 在轮 2 COMPLETED 点齐但缺 marker
            _commit_freq(store, sid, scan_round=1, frequency=2.0, powers=powers, closed=True)
            self._commit_completed_without_marker(
                store, sid, scan_round=2, frequency=1.0, powers=powers
            )
            progress = store.read_progress(sid)
            self.assertEqual(set(progress.valid_frequencies), {2.0})

            svc = _service(inputs, _Instrument(), store, sid, grid)
            self.assertFalse(svc.is_formal_result_complete())
            plan = svc._plan_resume()
            self.assertEqual([f.ghz for f in plan.pending_frequencies], [1.0])

            inst = _Instrument()
            pr = _service(inputs, inst, store, sid, grid).run()
            self.assertTrue(pr.get("complete"))
            measured_freqs = {round(f, 6) for f, _ in inst.measured_points}
            self.assertEqual(measured_freqs, {1.0}, "已有合法 marker 闭合的 f2 不应被重测，缺 marker 的 f1 必须重扫")
            self.assertIs(
                store.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH
            )
            formal = store.read_formal_result_rounds(sid)
            self.assertGreater(formal[1.0].scan_round, 2)
            self.assertEqual(formal[2.0].scan_round, 1)

    def test_b1_noncanonical_body_completed_round_rescans_and_reaches_publish(self):
        powers = (-20.0, -15.0, -10.0, -5.0)
        inputs = _make_inputs(frequencies=(1.0, 2.0), powers=powers)
        sid = build_stage_task_id(RUN_ID, "amplifier")
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            store, sid = _make_store(tmp, grid)
            for index, power in enumerate(powers):
                last = index == len(powers) - 1
                rnd = ScanRound(
                    stage_task_id=sid,
                    scan_round=1,
                    status=ScanRoundStatus.COMPLETED if last else ScanRoundStatus.IN_PROGRESS,
                    started_at=ROUND_STARTED,
                    ended_at=_utc_now() if last else None,
                )
                bad_point = CommittedPoint(
                    point=LogicalPointIdentity(
                        stage_task_id=sid,
                        measurement_type="amplifier",
                        scan_round=1,
                        frequency_ghz=1.0,
                        power_dbm=float(power),
                    ),
                    values={"custom_field": 1.0},
                    valid=True,
                    complete=True,
                )
                store.commit_point(
                    sid,
                    bad_point,
                    markers=CompletionMarkers(
                        stage_task_id=sid,
                        scan_round=1,
                        completed_frequencies=(1.0,) if last else (),
                    ),
                    scan_round=rnd,
                )
            inst = _Instrument()
            pr = _service(inputs, inst, store, sid, grid).run()
            self.assertTrue(pr.get("complete"))
            self.assertIs(
                store.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH
            )
            self.assertIn(1.0, {round(f, 6) for f, _ in inst.measured_points})
            formal = store.read_formal_result_rounds(sid)
            self.assertGreater(formal[1.0].scan_round, 1)


class AmplifierS24NonCanonicalBodyPoisonTests(unittest.TestCase):
    """F-1：核心字段自洽但附带重建字段非 canonical 时不得进 valid_frequencies/PENDING_PUBLISH。"""

    @staticmethod
    def _seed_closed_body(
        store: SqliteResumeStore,
        sid: str,
        *,
        scan_round: int,
        frequency: float,
        powers: tuple[float, ...],
        extra: dict[str, Any],
    ) -> None:
        """纯公开端口 ``commit_point`` 写入 COMPLETED + 正确 marker + 指定正文。"""
        for index, power in enumerate(powers):
            last = index == len(powers) - 1
            values = {
                "target_input_power_dbm": float(power),
                "input_power_dut_dbm": float(power),
                "output_power_dut_dbm": float(power) + 20.0,
                "gain_db": 20.0,
            }
            values.update(extra)
            rnd = ScanRound(
                stage_task_id=sid,
                scan_round=scan_round,
                status=ScanRoundStatus.COMPLETED if last else ScanRoundStatus.IN_PROGRESS,
                started_at=ROUND_STARTED,
                ended_at=_utc_now() if last else None,
                protection_triggered=False,
            )
            base_point = _amp_point(
                sid, scan_round=scan_round, frequency=frequency, power=power
            )
            pt = CommittedPoint(
                point=base_point.point, values=values, valid=True, complete=True
            )
            store.commit_point(
                sid,
                pt,
                markers=CompletionMarkers(
                    stage_task_id=sid,
                    scan_round=scan_round,
                    completed_frequencies=(float(frequency),) if last else (),
                ),
                scan_round=rnd,
            )

    def test_f1_poison_variants_in_full_grid_never_poison_pending_publish(self):
        from domain.resume.models import DeliveryFacts

        powers = (-20.0, -15.0, -10.0, -5.0)
        variants = {
            "sg_power_nonnumeric_str": {"sg_power_dbm": "non-numeric-sg-power"},
            "sg_power_numeric_str": {"sg_power_dbm": "-20.0"},
            "sg_power_bool": {"sg_power_dbm": True},
            "sg_power_nan_str": {"sg_power_dbm": "NaN"},
            "sg_power_list": {"sg_power_dbm": [-20.0]},
            "efficiency_str": {"efficiency_percent": "not-a-number"},
            "efficiency_bool": {"efficiency_percent": True},
            "efficiency_false": {"efficiency_percent": False},
            "efficiency_numeric_str": {"efficiency_percent": "15.5"},
            "dc_power_str": {"dc_power_w": "not-a-number"},
            "dc_power_bool": {"dc_power_w": False},
            "dc_power_numeric_str": {"dc_power_w": "2.0"},
            "voltages_list_of_floats": {"voltages": [10.0, 0.2]},
            "voltages_scalar": {"voltages": 10.0},
            "voltages_str": {"voltages": "PS1_CH1"},
            "voltages_bool": {"voltages": True},
            "voltages_value_str": {"voltages": {"PS1_CH1": "10.0"}},
            "voltages_value_bool": {"voltages": {"PS1_CH1": True}},
            "currents_scalar": {"currents": 123},
            "currents_list": {"currents": [0.2]},
            "currents_str": {"currents": "0.2"},
            "currents_value_str": {"currents": {"PS1_CH1": "0.2"}},
        }
        inputs = _make_inputs(frequencies=(1.0, 2.0), powers=powers)
        sid = build_stage_task_id(RUN_ID, "amplifier")
        for label, extra in variants.items():
            with self.subTest(variant=label), tempfile.TemporaryDirectory() as tmp:
                grid = _planned_grid(sid, inputs)
                store, sid = _make_store(tmp, grid)
                self._seed_closed_body(
                    store, sid, scan_round=1, frequency=1.0, powers=powers, extra=extra
                )
                self._seed_closed_body(
                    store, sid, scan_round=2, frequency=2.0, powers=powers, extra=extra
                )

                # 1) 不可作为有效闭合事实
                progress = store.read_progress(sid)
                self.assertEqual(
                    progress.valid_frequencies, (),
                    f"{label}: 非 canonical 附带字段不得进入 valid_frequencies",
                )
                svc0 = _service(inputs, _Instrument(), store, sid, grid)
                self.assertFalse(svc0.is_formal_result_complete(), label)
                plan0 = svc0._plan_resume()
                self.assertEqual(
                    {f.ghz for f in plan0.pending_frequencies}, {1.0, 2.0}, label
                )
                # 存储内部守卫同样拒绝直接伪造 facts 迁移
                forged = store.transition_delivery_status(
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
                self.assertFalse(forged.allowed, label)

                # 2) run() 重扫坏频点进入 PENDING_PUBLISH（绝不先迁坏 PENDING_PUBLISH）
                inst1 = _Instrument()
                pr1 = _service(inputs, inst1, store, sid, grid).run()
                self.assertTrue(pr1.get("complete"), label)
                self.assertEqual(
                    {round(f, 6) for f, _ in inst1.measured_points}, {1.0, 2.0}, label
                )
                self.assertIs(
                    store.read_summary(sid).delivery_status,
                    TaskDeliveryStatus.PENDING_PUBLISH,
                    label,
                )

                # 3) 重开 SQLite 连接后再次 run 与 UseCase 均可正常保存/记账
                reopened = SqliteResumeStore(store.database_path)
                inst2 = _Instrument()
                pr2 = _service(inputs, inst2, reopened, sid, grid).run()
                self.assertTrue(pr2.get("complete"), label)
                self.assertEqual(inst2.measured_points, [], label)

                inst_uc = _Instrument()
                uc, rec, stage_repo, _art = _use_case(
                    inputs, inst_uc, reopened, sid, grid
                )
                uc_res = uc.measure_all_frequencies()
                self.assertEqual(uc_res.status.value, "completed", label)
                self.assertEqual(len(stage_repo.saved), 1, label)
                self.assertEqual(rec.completed_runs, 1, label)

    def test_f1_poison_mixed_with_valid_closed_and_unmeasured_rescans_only_bad_freq(self):
        powers = (-20.0, -15.0, -10.0, -5.0)
        variants = {
            "sg_power_str": {"sg_power_dbm": "non-numeric-sg-power"},
            "efficiency_bool": {"efficiency_percent": True},
            "dc_power_str": {"dc_power_w": "bad-dc"},
            "voltages_list": {"voltages": [10.0, 0.2]},
            "currents_scalar": {"currents": 123},
            "currents_value_str": {"currents": {"PS1_CH1": "0.2"}},
        }
        inputs = _make_inputs(frequencies=(1.0, 2.0, 3.0), powers=powers)
        sid = build_stage_task_id(RUN_ID, "amplifier")
        for label, extra in variants.items():
            with self.subTest(variant=label), tempfile.TemporaryDirectory() as tmp:
                grid = _planned_grid(sid, inputs)
                store, sid = _make_store(tmp, grid)
                self._seed_closed_body(
                    store, sid, scan_round=1, frequency=1.0, powers=powers, extra={}
                )
                self._seed_closed_body(
                    store, sid, scan_round=2, frequency=2.0, powers=powers, extra=extra
                )
                # f3 (3.0) 未测

                self.assertEqual(store.read_progress(sid).valid_frequencies, (1.0,))
                plan = _service(inputs, _Instrument(), store, sid, grid)._plan_resume()
                self.assertEqual(
                    [f.ghz for f in plan.pending_frequencies], [2.0, 3.0], label
                )

                inst = _Instrument()
                pr = _service(inputs, inst, store, sid, grid).run()
                self.assertTrue(pr.get("complete"), label)
                self.assertEqual(
                    {round(f, 6) for f, _ in inst.measured_points},
                    {2.0, 3.0},
                    f"{label}: 只重扫坏频点与未测频点，不重测已合法闭合的 f1",
                )
                self.assertIs(
                    store.read_summary(sid).delivery_status,
                    TaskDeliveryStatus.PENDING_PUBLISH,
                    label,
                )
                formal = store.read_formal_result_rounds(sid)
                self.assertEqual(formal[1.0].scan_round, 1, label)
                self.assertGreater(formal[2.0].scan_round, 2, label)
                self.assertGreater(formal[3.0].scan_round, 2, label)

                reopened = SqliteResumeStore(store.database_path)
                uc, rec, stage_repo, _art = _use_case(
                    inputs, _Instrument(), reopened, sid, grid
                )
                uc.measure_all_frequencies()
                self.assertEqual(len(stage_repo.saved), 1, label)
                self.assertEqual(rec.completed_runs, 1, label)

    def test_f1_finalize_builds_formal_payload_before_delivery_transition(self):
        powers = (-20.0, -15.0, -10.0, -5.0)
        inputs = _make_inputs(frequencies=(1.0, 2.0), powers=powers)
        sid = build_stage_task_id(RUN_ID, "amplifier")
        for mode in ("finalize_existing", "normal_run_tail"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                grid = _planned_grid(sid, inputs)
                store, sid = _make_store(tmp, grid)
                if mode == "finalize_existing":
                    for rn, freq in ((1, 1.0), (2, 2.0)):
                        self._seed_closed_body(
                            store, sid, scan_round=rn, frequency=freq,
                            powers=powers, extra={},
                        )
                    svc = _service(inputs, _Instrument(), store, sid, grid)
                    self.assertIs(
                        svc._plan_resume().mode, "finalize_existing"
                    )
                else:
                    svc = _service(inputs, _Instrument(), store, sid, grid)

                with patch.object(
                    svc,
                    "_build_formal_payload_from_detail",
                    side_effect=MeasurementError("注入正式 payload 构建失败"),
                ):
                    with self.assertRaises(MeasurementError):
                        svc.run()
                self.assertIs(
                    store.read_summary(sid).delivery_status,
                    TaskDeliveryStatus.MEASURING,
                    f"{mode}: 正式 payload 构建失败时绝不允许先迁 PENDING_PUBLISH",
                )

                # 未进入不可逆状态，恢复后可直接完成
                pr_after = _service(inputs, _Instrument(), store, sid, grid).run()
                self.assertTrue(pr_after.get("complete"), mode)
                self.assertIs(
                    store.read_summary(sid).delivery_status,
                    TaskDeliveryStatus.PENDING_PUBLISH,
                    mode,
                )

    def test_f1_pure_core_and_valid_optional_fields_still_close(self):
        powers = (-20.0, -15.0, -10.0, -5.0)
        positives = {
            "pure_core_only": {},
            "valid_optional": {
                "sg_power_dbm": -21.5,
                "efficiency_percent": 38.5,
                "dc_power_w": 2.5,
                "voltages": {"PS1_CH1": 10.0, "PS2_CH1": 12.0},
                "currents": {"PS1_CH1": 0.2, "PS2_CH1": 0.25},
            },
            "optional_none_defaults": {
                "sg_power_dbm": None,
                "efficiency_percent": None,
                "dc_power_w": None,
                "voltages": None,
                "currents": None,
            },
        }
        inputs = _make_inputs(frequencies=(1.0, 2.0), powers=powers)
        sid = build_stage_task_id(RUN_ID, "amplifier")
        for label, extra in positives.items():
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                grid = _planned_grid(sid, inputs)
                store, sid = _make_store(tmp, grid)
                self._seed_closed_body(
                    store, sid, scan_round=1, frequency=1.0, powers=powers, extra=extra
                )
                self._seed_closed_body(
                    store, sid, scan_round=2, frequency=2.0, powers=powers, extra=extra
                )
                self.assertEqual(
                    set(store.read_progress(sid).valid_frequencies), {1.0, 2.0}, label
                )
                svc = _service(inputs, _Instrument(), store, sid, grid)
                self.assertTrue(svc.is_formal_result_complete(), label)
                inst = _Instrument()
                pr = _service(inputs, inst, store, sid, grid).run()
                self.assertTrue(pr.get("complete"), label)
                self.assertEqual(inst.measured_points, [], f"{label}: 合法闭合不应重扫")
                self.assertIs(
                    store.read_summary(sid).delivery_status,
                    TaskDeliveryStatus.PENDING_PUBLISH,
                    label,
                )


class AmplifierD1RescanSemanticsTests(unittest.TestCase):
    """D1：未闭合频点续测从首个计划功率点新轮重扫、压缩闭合只按同轮前缀、旧档只读。"""

    def _run_until_interrupt(
        self,
        inputs,
        store,
        sid: str,
        grid: PlannedMeasurementGrid,
        *,
        stop_after: int,
        freq: float = 1.0,
    ) -> _Instrument:
        """跑一次续测式服务，在指定频点第 ``stop_after`` 个有效采样提交后请求停止。"""
        token = CancellationToken()
        sink = _Sink()
        seen = {"n": 0}

        def on_event(event: Any) -> None:
            if isinstance(event, RealtimeDataEvent) and abs(
                float(event.data.get("frequency", 0.0)) - freq
            ) <= 1e-9:
                seen["n"] += 1
                if seen["n"] == stop_after:
                    token.request_stop(reason="D1 模拟中断")

        sink.on_publish = on_event
        instrument = _Instrument()
        service = _service(inputs, instrument, store, sid, grid, token=token, sink=sink)
        with self.assertRaises(MeasurementCancelled):
            service.run()
        return instrument

    def test_repeated_interrupts_use_latest_progress_and_new_round_from_first_power(self):
        powers = (-20.0, -15.0, -10.0, -5.0, 0.0, 5.0)
        inputs = _make_inputs(frequencies=(1.0,), powers=powers)
        sid = build_stage_task_id(RUN_ID, "amplifier")
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            store, sid = _make_store(tmp, grid)
            inst1 = self._run_until_interrupt(inputs, store, sid, grid, stop_after=2)
            self.assertEqual(inst1.power_history[1], powers[0])
            detail1 = store.load_task(sid)
            self.assertEqual(len(detail1.points), 2, "中断前只保留已提交的 2 个有效点")
            self.assertEqual(
                sorted(p.point.power_dbm for p in detail1.points), list(powers[:2])
            )
            round1 = detail1.rounds[0]
            self.assertIs(round1.status, ScanRoundStatus.IN_PROGRESS)
            self.assertNotIn(1.0, store.read_progress(sid).valid_frequencies)

            # 第二次中断：以重开的 SQLite 连接恢复，仍从首个计划功率点新开轮。
            reopened = SqliteResumeStore(Path(tmp) / "resume.sqlite3")
            inst2 = self._run_until_interrupt(inputs, reopened, sid, grid, stop_after=2)
            self.assertEqual(inst2.power_history[1], powers[0], "重复中断恢复首点仍为首个计划功率点")
            detail2 = reopened.load_task(sid)
            rounds2 = sorted(r.scan_round for r in detail2.rounds)
            self.assertEqual(len(rounds2), 2)
            self.assertGreater(rounds2[1], round1.scan_round, "第二次恢复必须新建更大轮次")
            self.assertNotIn(1.0, reopened.read_progress(sid).valid_frequencies)

            # 第三次完成：只按最新持久进度从首个计划功率点建新轮。
            inst3 = _Instrument()
            final = _service(inputs, inst3, reopened, sid, grid).run()
            self.assertTrue(final.get("complete"))
            self.assertEqual(inst3.power_history[1], powers[0])
            after = reopened.load_task(sid)
            formal = reopened.read_formal_result_rounds(sid)
            newest_round = max(after.rounds, key=lambda r: r.scan_round).scan_round
            self.assertEqual(formal[1.0].scan_round, newest_round)
            formal_pts = sorted(
                p.point.power_dbm
                for p in after.points
                if p.point.scan_round == newest_round
            )
            self.assertEqual(formal_pts, list(powers))
            # 两次中断的历史点全部保留在存档，但不进入正式轮。
            self.assertEqual(len(after.points), 2 + 2 + len(powers))
            self.assertEqual(
                sorted({p.point.scan_round for p in after.points}),
                sorted({round1.scan_round, rounds2[1], newest_round}),
            )
            self.assertEqual(
                reopened.read_progress(sid).committed_valid_points,
                len(powers),
                "进度只计最新选中轮，不跨轮累加历史点",
            )
            self.assertIs(
                reopened.read_summary(sid).delivery_status,
                TaskDeliveryStatus.PENDING_PUBLISH,
            )

    def test_closed_frequency_skipped_while_other_frequency_interrupted_rescans_new_round(self):
        powers = (-20.0, -15.0, -10.0, -5.0)
        inputs = _make_inputs(frequencies=(1.0, 2.0), powers=powers)
        sid = build_stage_task_id(RUN_ID, "amplifier")
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            store, sid = _make_store(tmp, grid)
            # f1 完整闭合（轮 1），f2 采 2 点后中断（轮 2）。
            inst1 = self._run_until_interrupt(inputs, store, sid, grid, stop_after=2, freq=2.0)
            self.assertEqual(
                sorted(
                    p.point.power_dbm for p in store.load_task(sid).points
                    if abs(p.point.frequency_ghz - 1.0) <= 1e-9
                ),
                list(powers),
            )
            self.assertEqual(
                sorted(
                    p.point.power_dbm for p in store.load_task(sid).points
                    if abs(p.point.frequency_ghz - 2.0) <= 1e-9
                ),
                list(powers[:2]),
            )
            progress_before = store.read_progress(sid)
            self.assertIn(1.0, progress_before.valid_frequencies)
            self.assertNotIn(2.0, progress_before.valid_frequencies)
            detail_before = store.load_task(sid)
            f1_round = next(
                r.scan_round for r in detail_before.rounds
                if any(
                    p.point.scan_round == r.scan_round
                    and abs(p.point.frequency_ghz - 1.0) <= 1e-9
                    for p in detail_before.points
                )
            )
            f2_round = next(
                r.scan_round for r in detail_before.rounds
                if any(
                    p.point.scan_round == r.scan_round
                    and abs(p.point.frequency_ghz - 2.0) <= 1e-9
                    for p in detail_before.points
                )
            )
            self.assertLess(f1_round, f2_round)

            # 恢复规划：已闭合 f1 跳过，只重扫未闭合 f2。
            reopened = SqliteResumeStore(Path(tmp) / "resume.sqlite3")
            plan = _service(inputs, _Instrument(), reopened, sid, grid)._plan_resume()
            self.assertEqual([f.ghz for f in plan.pending_frequencies], [2.0])

            resumed_inst = _Instrument()
            result = _service(inputs, resumed_inst, reopened, sid, grid).run()
            self.assertTrue(result.get("complete"))
            self.assertEqual(resumed_inst.power_history[1], powers[0])
            self.assertNotIn(
                1.0,
                {round(f, 6) for f, _ in resumed_inst.measured_points},
                "已闭合频点恢复时不得重复采点",
            )
            formal = reopened.read_formal_result_rounds(sid)
            self.assertEqual(formal[1.0].scan_round, f1_round, "已闭合频点保留原正式轮")
            self.assertGreater(formal[2.0].scan_round, f2_round, "未闭合频点必须来自新轮")
            self.assertIs(
                reopened.read_summary(sid).delivery_status,
                TaskDeliveryStatus.PENDING_PUBLISH,
            )

    def test_cross_round_compression_prefix_never_splices_and_blocks_publish(self):
        from domain.resume.models import amplifier_frequency_round_closure_valid

        powers = (-20.0, -15.0, -10.0, -5.0, 0.0, 5.0)
        inputs = _make_inputs(frequencies=(1.0,), powers=powers, compression_db=3.0)
        sid = build_stage_task_id(RUN_ID, "amplifier")
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            store, sid = _make_store(tmp, grid)
            # 轮 1：前 4 点早停闭合（第 4 点增益差 4.5 dB >= 3 dB）。
            for index, power in enumerate(powers[:4]):
                last = index == 3
                store.commit_point(
                    sid,
                    _amp_point(
                        sid, scan_round=1, frequency=1.0, power=power,
                        gain=20.0 if index < 3 else 15.5, compression_db=3.0,
                    ),
                    markers=CompletionMarkers(
                        stage_task_id=sid, scan_round=1,
                        completed_frequencies=(1.0,) if last else (),
                    ),
                    scan_round=ScanRound(
                        stage_task_id=sid, scan_round=1,
                        status=ScanRoundStatus.COMPLETED if last else ScanRoundStatus.IN_PROGRESS,
                        started_at=ROUND_STARTED,
                        ended_at=_utc_now() if last else None,
                        protection_triggered=False,
                    ),
                )
            self.assertEqual(set(store.read_progress(sid).valid_frequencies), {1.0})

            # 轮 2：只写尾部 2 点（非连续前缀），无闭合。最新进度轮未闭合必须重扫。
            for power in powers[4:6]:
                store.commit_point(
                    sid,
                    _amp_point(
                        sid, scan_round=2, frequency=1.0, power=power,
                        gain=15.5, compression_db=3.0,
                    ),
                    markers=CompletionMarkers(stage_task_id=sid, scan_round=2),
                    scan_round=ScanRound(
                        stage_task_id=sid, scan_round=2,
                        status=ScanRoundStatus.IN_PROGRESS,
                        started_at=ROUND_STARTED,
                    ),
                )
            progress = store.read_progress(sid)
            self.assertEqual(
                progress.valid_frequencies, (),
                "存在更新的未闭合轮时旧闭合轮不得使该频点计为闭合",
            )
            svc = _service(inputs, _Instrument(), store, sid, grid)
            self.assertFalse(svc.is_formal_result_complete())
            self.assertEqual(
                [f.ghz for f in svc._plan_resume().pending_frequencies], [1.0]
            )
            # 存在更新的未闭合轮时：完成守卫与迁移门禁必须拒绝，旧闭合轮不得直接发布。
            decision = store.transition_delivery_status(
                DeliveryTransitionRequest(
                    stage_task_id=sid,
                    expected_current=TaskDeliveryStatus.MEASURING,
                    target=TaskDeliveryStatus.PENDING_PUBLISH,
                    facts=evaluate_measurement_completion(
                        markers=progress.markers,
                        grid=grid,
                        progress=progress,
                        rounds=store.load_task(sid).rounds,
                        points=store.load_task(sid).points,
                    ).as_delivery_facts(),
                )
            )
            self.assertFalse(decision.allowed)
            self.assertIs(
                store.read_summary(sid).delivery_status, TaskDeliveryStatus.MEASURING
            )

            # 同轮判据绝不借用旧轮点：把两轮点合并作为轮 2 输入仍不闭合。
            spliced = tuple(store.load_task(sid).points)
            self.assertFalse(
                amplifier_frequency_round_closure_valid(
                    spliced, frequency_ghz=1.0, scan_round=2, grid=grid,
                    closed=True, protected=False,
                ),
                "跨轮拼接的连续前缀不得使轮 2 闭合",
            )
            self.assertTrue(
                amplifier_frequency_round_closure_valid(
                    spliced, frequency_ghz=1.0, scan_round=1, grid=grid,
                    closed=True, protected=False,
                ),
                "轮 1 自身的前 4 点早停闭合事实保持成立",
            )

            # 续测从首个计划功率点新轮重扫并唯一发布。
            inst = _Instrument()
            result = _service(inputs, inst, store, sid, grid).run()
            self.assertTrue(result.get("complete"))
            self.assertEqual(inst.power_history[1], powers[0])
            after = store.load_task(sid)
            formal = store.read_formal_result_rounds(sid)
            self.assertGreater(formal[1.0].scan_round, 2)
            formal_pts = sorted(
                p.point.power_dbm for p in after.points
                if p.point.scan_round == formal[1.0].scan_round
            )
            self.assertEqual(formal_pts, list(powers))
            self.assertIs(
                store.read_summary(sid).delivery_status,
                TaskDeliveryStatus.PENDING_PUBLISH,
            )

    def test_legacy_truncated_power_state_not_inferred_and_rescans_from_first_power(self):
        powers = (-20.0, -15.0, -10.0, -5.0, 0.0)
        inputs = _make_inputs(frequencies=(1.0,), powers=powers, compression_db=3.0)
        sid = build_stage_task_id(RUN_ID, "amplifier")
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            store, sid = _make_store(tmp, grid)
            # 旧档：轮 1 标 COMPLETED 且带 marker，但只写了前 3 个功率点，
            # 缺功率游标/压缩历史，绝不能被推断为已闭合。
            _commit_freq(
                store, sid, scan_round=1, frequency=1.0,
                powers=powers[:3], closed=True, gain=20.0, compression_db=3.0,
            )
            progress = store.read_progress(sid)
            self.assertEqual(
                progress.valid_frequencies, (),
                "截断功率状态的旧档不得推断为已闭合",
            )
            svc = _service(inputs, _Instrument(), store, sid, grid)
            self.assertFalse(svc.is_formal_result_complete())
            self.assertEqual(
                [f.ghz for f in svc._plan_resume().pending_frequencies], [1.0]
            )
            with self.assertRaises(ResumeStoreError):
                store.read_formal_result_rounds(sid)

            inst = _Instrument()
            result = _service(inputs, inst, store, sid, grid).run()
            self.assertTrue(result.get("complete"))
            self.assertEqual(inst.power_history[1], powers[0])
            after = store.load_task(sid)
            formal = store.read_formal_result_rounds(sid)
            self.assertGreater(formal[1.0].scan_round, 1, "旧截断轮不得作为正式轮")
            self.assertEqual(
                sorted(
                    p.point.power_dbm for p in after.points
                    if p.point.scan_round == formal[1.0].scan_round
                ),
                list(powers),
            )
            # 旧截断轮保持只读可查看。
            old_round = next(r for r in after.rounds if r.scan_round == 1)
            self.assertIs(old_round.status, ScanRoundStatus.COMPLETED)
            self.assertEqual(
                sorted(
                    p.point.power_dbm for p in after.points
                    if p.point.scan_round == 1
                ),
                list(powers[:3]),
            )
            self.assertIs(
                store.read_summary(sid).delivery_status,
                TaskDeliveryStatus.PENDING_PUBLISH,
            )

    def test_publish_only_completed_task_does_zero_sampling(self):
        powers = (-20.0, -15.0, -10.0, -5.0)
        inputs = _make_inputs(frequencies=(1.0, 2.0), powers=powers)
        sid = build_stage_task_id(RUN_ID, "amplifier")
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            store, sid = _make_store(tmp, grid)
            _commit_freq(store, sid, scan_round=1, frequency=1.0, powers=powers, closed=True)
            _commit_freq(store, sid, scan_round=2, frequency=2.0, powers=powers, closed=True)

            # 全频点已闭合且仍 MEASURING：仅完成迁移，零采点。
            inst1 = _Instrument()
            svc1 = _service(inputs, inst1, store, sid, grid)
            self.assertIs(svc1._plan_resume().mode, "finalize_existing")
            result1 = svc1.run()
            self.assertTrue(result1.get("complete"))
            self.assertEqual(inst1.rf_on_calls, 0, "仅发布路径不得开启 RF")
            self.assertEqual(inst1.power_on_calls, 0, "仅发布路径不得上电")
            self.assertEqual(inst1.power_history, [], "仅发布路径不得下发任何 set_power")
            self.assertEqual(inst1.measured_points, [], "仅发布路径必须零采点")
            self.assertEqual(set(result1["results"]), {"1.0", "2.0"})
            self.assertIs(
                store.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH
            )

            # 已 PENDING_PUBLISH 的重复恢复同样零采点且不重复发布。
            inst2 = _Instrument()
            svc2 = _service(inputs, inst2, store, sid, grid)
            self.assertIs(svc2._plan_resume().mode, "complete_existing")
            result2 = svc2.run()
            self.assertEqual(inst2.rf_on_calls, 0)
            self.assertEqual(inst2.measured_points, [])
            self.assertEqual(set(result2["results"]), {"1.0", "2.0"})
            self.assertEqual(
                set(store.read_formal_result_rounds(sid)),
                {1.0, 2.0},
                "仅发布保留原正式轮次选择",
            )
            self.assertEqual(len(store.load_task(sid).rounds), 2, "仅发布不新增扫描轮次")
            self.assertIs(
                store.read_summary(sid).delivery_status, TaskDeliveryStatus.PENDING_PUBLISH
            )


class AmplifierD3SharedResumePlanTests(unittest.TestCase):
    """D3：保护重扫闭合后再中断其他频点时，安全门/服务/计划共用权威起点。"""

    def test_protection_rescan_closed_then_other_frequency_interrupted_shares_ordinary_start(self):
        from application.resume.management_service import resume_in_active_lease
        from application.resume.safety_gate import ResumeSafetyGate
        from domain.resume.models import RecoveryRecord, plan_amplifier_resume
        from infrastructure.persistence.resume_session_lock import ResumeSessionLease

        inputs = _make_inputs(
            frequencies=(1.0, 2.0, 3.0),
            powers=(-20.0, -15.0, -10.0, -5.0),
            max_input_power_dbm=10.0,
        )
        sid = build_stage_task_id(RUN_ID, "amplifier")
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            store, sid = _make_store(tmp, grid)
            with patch(
                "application.measurements.amplifier_service.plan_amplifier_run_points",
                return_value=_protection_plans_for(inputs, 1.0, 2),
            ):
                p1 = _service(inputs, _Instrument(), store, sid, grid).run()
            self.assertTrue(p1.get("protection_triggered"))
            _clear_protection(store, sid)

            token = CancellationToken()
            inst_partial = _Instrument(
                on_sample=lambda f, i: (
                    token.request_stop(reason="D3 在 2.0 中断")
                    if abs(f - 2.0) <= 1e-9 and i == 1
                    else None
                )
            )
            with self.assertRaises(MeasurementCancelled):
                _run_lease_authorized_rescan(
                    tmp,
                    store,
                    sid,
                    grid,
                    inputs,
                    inst_partial,
                    token=token,
                )

            summary = store.read_summary(sid)
            detail = store.load_task(sid)
            self.assertIn(1.0, {float(value) for value in summary.progress.valid_frequencies})
            self.assertTrue(
                summary.protection is not None
                and summary.protection.triggered
                and summary.protection.operator_cleared
            )
            plan = plan_amplifier_resume(
                detail.rounds,
                detail.points,
                grid,
                progress_scan_round=summary.progress.scan_round,
                closed_frequencies=summary.progress.valid_frequencies,
                protection=summary.protection,
                attempts=detail.attempts,
                recoveries=detail.recoveries,
            )
            self.assertFalse(plan.protection_rescan_required)
            self.assertFalse(plan.protection_rescan)
            self.assertEqual(plan.pending_frequencies, (2.0, 3.0))

            aligned = ResumeSafetyGate._compute_service_aligned_start(
                sid, "amplifier", store, summary, grid
            )
            self.assertIsNotNone(aligned)
            self.assertEqual(aligned.reason, "unfinished_frequency")
            self.assertEqual(aligned.frequency_ghz, 2.0)
            self.assertEqual(aligned.power_dbm, grid.power_points_dbm[0])
            self.assertEqual(aligned.scan_round, plan.next_scan_round)

            with ResumeSessionLease(Path(tmp), RUN_ID, store) as lease:
                authorized = resume_in_active_lease(
                    lease, _safety_check_request(sid), grid=grid
                )
                self.assertEqual(authorized.reason, "unfinished_frequency")
                self.assertEqual(authorized.frequency_ghz, 2.0)
                self.assertEqual(authorized.scan_round, plan.next_scan_round)
                attempt = lease.start_attempt(sid)
                store.save_recovery(
                    sid,
                    RecoveryRecord(
                        stage_task_id=sid,
                        attempt_id=attempt.attempt_id,
                        resumed_at=_utc_now(),
                        start_position=authorized,
                        explicit_continue=True,
                        safety_check_id="d3-shared-plan",
                        protection_rescan=False,
                    ),
                )
                svc_plan = _service(
                    inputs, _Instrument(), store, sid, grid
                )._plan_resume()
                self.assertEqual(
                    [float(item.ghz) for item in svc_plan.pending_frequencies],
                    [2.0, 3.0],
                )
                self.assertFalse(svc_plan.protection_rescan)
                lease.close_attempt(sid, kind=InterruptionKind.MANUAL_STOP)

            # 伪造/旧版安全门起点（保护重扫 1.0）与服务实际首测 2.0 不一致：服务拒绝开测。
            with ResumeSessionLease(Path(tmp), RUN_ID, store) as wrong_lease:
                wrong_attempt = wrong_lease.start_attempt(sid)
                store.save_recovery(
                    sid,
                    RecoveryRecord(
                        stage_task_id=sid,
                        attempt_id=wrong_attempt.attempt_id,
                        resumed_at=_utc_now(),
                        start_position=type(aligned)(
                            stage_task_id=sid,
                            stage="amplifier",
                            scan_round=plan.next_scan_round,
                            path=None,
                            frequency_ghz=1.0,
                            power_dbm=grid.power_points_dbm[0],
                            target_input_dbm=None,
                            reason="protection_rescan",
                        ),
                        explicit_continue=True,
                        safety_check_id="d3-mismatched-start",
                        protection_rescan=True,
                    ),
                )
                with self.assertRaises(AmplifierProtectionError) as mismatch:
                    _service(inputs, _Instrument(), store, sid, grid)._plan_resume()
                self.assertEqual(mismatch.exception.reason_code, "resume_start_mismatch")
                wrong_lease.close_attempt(sid, kind=InterruptionKind.MANUAL_STOP)

            facts = ResumeFacts(
                explicit_user_continue=True,
                safety_check_passed=True,
                protection_cleared=True,
                protection_active=False,
                protection_triggered_point=summary.protection.triggered_point,
                resume_start_position=aligned,
                protection_rescan_required=False,
            )
            allowed = evaluate_resume_transition(
                ResumeLifecycleState.INTERRUPTED,
                ResumeEvent.CONTINUE,
                facts,
                stage_task_id=sid,
            )
            self.assertTrue(allowed.allowed)
            self.assertFalse(allowed.requires_protection_rescan)
            rejected = evaluate_resume_transition(
                ResumeLifecycleState.INTERRUPTED,
                ResumeEvent.CONTINUE,
                replace(facts, protection_rescan_required=True),
                stage_task_id=sid,
            )
            self.assertFalse(rejected.allowed)
            self.assertEqual(rejected.reason_code, "protection_rescan_wrong_start")

    def test_unauthorized_closure_of_trigger_frequency_does_not_exempt_protection_rescan(self):
        from application.resume.safety_gate import ResumeSafetyGate
        from domain.resume.models import plan_amplifier_resume

        inputs = _make_inputs(
            frequencies=(1.0, 2.0),
            powers=(-20.0, -15.0, -10.0, -5.0),
            max_input_power_dbm=10.0,
        )
        sid = build_stage_task_id(RUN_ID, "amplifier")
        with tempfile.TemporaryDirectory() as tmp:
            grid = _planned_grid(sid, inputs)
            store, sid = _make_store(tmp, grid)
            with patch(
                "application.measurements.amplifier_service.plan_amplifier_run_points",
                return_value=_protection_plans_for(inputs, 1.0, 2),
            ):
                p1 = _service(inputs, _Instrument(), store, sid, grid).run()
            self.assertTrue(p1.get("protection_triggered"))
            protection = store.read_summary(sid).protection
            assert protection is not None and protection.triggered_round is not None
            _clear_protection(store, sid)
            # 非授权直接 commit 闭合触发频点：轮号更大且同轮点完整，也不能豁免重扫。
            _commit_freq(
                store,
                sid,
                scan_round=int(protection.triggered_round) + 1,
                frequency=1.0,
                powers=(-20.0, -15.0, -10.0, -5.0),
                closed=True,
            )
            summary = store.read_summary(sid)
            detail = store.load_task(sid)
            plan = plan_amplifier_resume(
                detail.rounds,
                detail.points,
                grid,
                progress_scan_round=summary.progress.scan_round,
                closed_frequencies=summary.progress.valid_frequencies,
                protection=summary.protection,
                attempts=detail.attempts,
                recoveries=detail.recoveries,
            )
            self.assertTrue(plan.protection_rescan_required)
            self.assertTrue(plan.protection_rescan)
            self.assertEqual(plan.pending_frequencies[0], 1.0)
            aligned = ResumeSafetyGate._compute_service_aligned_start(
                sid, "amplifier", store, summary, grid
            )
            self.assertIsNotNone(aligned)
            self.assertEqual(aligned.reason, "protection_rescan")
            self.assertEqual(aligned.frequency_ghz, 1.0)
            self.assertEqual(aligned.power_dbm, grid.power_points_dbm[0])


if __name__ == "__main__":
    unittest.main()
