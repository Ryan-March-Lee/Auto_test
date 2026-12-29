"""S3.1 集成测试：连续多次停止/中断-显式恢复生命周期与唯一正式结果。

使用真实 ``SqliteResumeStore``（生产 WAL/FULL 策略）、真实 ``ResumeSessionLease`` /
``ResumeSessionOwnership``、真实 ``RunRepository`` / ``RunStageRecorder`` /
``FileStageResultRepository`` 与离线仿真仪器（不访问硬件）。

验证：
- 连续 3 次停止-恢复（不同租约上下文顺序接管同一 ``stage_task_id``）逐次追加
  ``attempts`` / ``interruptions`` / ``recoveries`` 与起止时间、原因、恢复位置，并可完成且只出 1 份正式结果；
- 混合中断原因（手动停止 + 通信失败 + 写失败后显式恢复）各自如实记录原因与起止时间；
- 重复停止幂等，不重复记中断；
- 阶段任务生命周期只由续测存档状态机拥有：停止/中断不复制到 manifest ``RunStatus``/``StageStatus``
  终态，``RunStatus.INTERRUPTED`` 本身也不改变存档恢复状态。
"""

from __future__ import annotations

import sqlite3
import tempfile
import time
import unittest
from dataclasses import replace as dc_replace
from pathlib import Path
from types import SimpleNamespace

from application.dto import (
    AmplifierCalibrationInputs,
    AmplifierMeasurementRequest,
    CableLossMeasurementRequest,
    DriverPowerMappingRequest,
)
from application.dto.measurement_events import ProgressEvent
from application.dto.resume import (
    CreateResumeTaskRequest,
    FrozenDocument,
    FrozenDocumentKind,
    ResumeSafetyCheckRequest,
)
from application.errors import PowerCommunicationError, ProtocolError
from application.measurements.amplifier_scan_plan import planned_amplifier_grid
from application.measurements.amplifier_test import AmplifierMeasurementUseCase
from application.measurements.cable_loss import CableLossUseCase
from application.measurements.driver_mapping import DriverPowerMappingUseCase
from application.ports.cancellation import CancellationToken, MeasurementCancelled
from application.ports.stage_result_repository import MeasurementStage
from application.run_stages import RunStageRecorder
from domain.measurement.values import Frequency
from domain.resume.models import (
    AttemptOutcome,
    InterruptionKind,
    PlannedMeasurementGrid,
    ResumeLifecycleState,
    StageTaskIdentity,
    TaskDeliveryStatus,
)
from domain.run.models import RunStatus, StageStatus
from infrastructure.filesystem.paths import PathService
from infrastructure.persistence.resume_session_lock import ResumeSessionOwnership
from infrastructure.persistence.result_repository import FileMeasurementResultRepository
from infrastructure.persistence.run_repository import RunRepository
from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore
from infrastructure.persistence.stage_result_repository import FileStageResultRepository
from tests.contract_doubles import amplifier_inputs
from tests.fakes import MainAmplifierPowerTestDouble, safety_cleanup_for


CREATED_AT = "2026-12-26T15:00:00Z"
FREQS_CABLE = (1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0)


def _safety_request(sid: str) -> ResumeSafetyCheckRequest:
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


class _CabledInstrument:
    """线损仪器替身：每次调用返回固定读数并记录实测频率与电源/连接动作。"""

    signal_gen = object()

    def __init__(self, *, gain_offset: float = -5.0, fail_at_read=None):
        self.gain_offset = gain_offset
        self.fail_at_read = fail_at_read
        self.reads = 0
        self.measured_frequencies: list[float] = []
        self.actions: list[str] = []
        self._freq = 1.0

    def set_power(self, power):
        self.actions.append("set_power")

    def set_frequency(self, frequency):
        self._freq = float(frequency)
        self.actions.append(f"set_freq:{frequency}")

    def set_center_frequency(self, frequency):
        self.actions.append("set_center")

    def set_span(self, span):
        self.actions.append("set_span")

    def rf_output_on(self):
        self.actions.append("rf_on")

    def rf_output_off(self):
        self.actions.append("rf_off")

    def measure_power_with_average(self):
        self.reads += 1
        self.measured_frequencies.append(self._freq)
        if self.fail_at_read is not None and self.reads == self.fail_at_read:
            raise self.fail_at_read
        return self.gain_offset

    def close_all(self, close_rf=False):
        self.actions.append("close_all")
        return []


class _DriverInstrument:
    signal_gen = object()

    def __init__(self):
        self.actions: list[str] = []
        self.power = -20.0
        self._freq = 1.0

    def setup_driver_amplifier_power(self):
        self.actions.append("setup_driver")

    def power_on_driver(self):
        self.actions.append("power_on_driver")

    def power_off_driver(self):
        self.actions.append("power_off_driver")

    def set_power(self, power):
        self.power = float(power)

    def set_frequency(self, frequency):
        self._freq = float(frequency)

    def set_center_frequency(self, frequency):
        pass

    def set_span(self, span):
        pass

    def rf_output_on(self):
        self.actions.append("rf_on")

    def rf_output_off(self):
        self.actions.append("rf_off")

    def measure_power_with_average(self):
        # 输出 = 源功率 + 1 dB 增益；服务会加回 10 dB 衰减器补偿，因此减去 10 dB。
        return (self.power + 1.0) - 10.0

    def close_all(self, close_rf=False):
        self.actions.append("close_all")
        return []


class _AmplifierInstrument(MainAmplifierPowerTestDouble):
    signal_gen = object()

    def __init__(self):
        self.actions: list[str] = []
        self.power = -40.0
        self._freq = 1.0

    def setup_dut_power(self):
        self.actions.append("setup_dut")

    def power_on_sequence(self):
        self.actions.append("power_on")

    def power_off_sequence(self):
        self.actions.append("power_off")

    def set_power(self, power):
        self.power = float(power)

    def set_frequency(self, frequency):
        self._freq = float(frequency)

    def set_center_frequency(self, frequency):
        pass

    def set_span(self, span):
        pass

    def rf_output_on(self):
        self.actions.append("rf_on")

    def rf_output_off(self):
        self.actions.append("rf_off")

    def read_voltage(self, _supply, _channel):
        return 28.0

    def read_current(self, _supply, _channel):
        return 1.0

    def measure_power_with_average(self):
        return self.power + 20.0

    def close_all(self, close_rf=False):
        self.actions.append("close_all")
        return []


class _CallbackSink:
    def __init__(self, on_event=None):
        self.events: list = []
        self.on_event = on_event

    def publish(self, event):
        self.events.append(event)
        if self.on_event is not None:
            self.on_event(event)


def _interruption_row_count(db_path: Path, sid: str) -> int:
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM interruptions WHERE stage_task_id = ?", (sid,)
        ).fetchone()
        return int(row[0])
    finally:
        conn.close()


class _RepeatedStopHarness(unittest.TestCase):
    RUN_ID = "20261226T150000Z_c3d4e5f6"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.paths = PathService(self.base)
        self.stage_result_repo = FileStageResultRepository(paths=self.paths)
        self.result_repo = FileMeasurementResultRepository(
            results_directory=self.paths.test_results_dir
        )
        self.run_repo = RunRepository(self.base / "runs")
        self.layout, _ = self.run_repo.create_run({"run_id": self.RUN_ID}, run_id=self.RUN_ID)
        self.db_path = self.layout.resume_store_path
        self.ownership = ResumeSessionOwnership(self.base)
        self.store = SqliteResumeStore.for_production(self.db_path)

    def _create_task(self, stage: str, grid: PlannedMeasurementGrid) -> str:
        identity = StageTaskIdentity.create(self.RUN_ID, stage)
        self.assertEqual(identity.stage_task_id, grid.stage_task_id)
        self.store.create_task(
            CreateResumeTaskRequest(
                identity=identity,
                grid=grid,
                created_at=CREATED_AT,
                frozen_documents=(
                    FrozenDocument(
                        stage_task_id=grid.stage_task_id,
                        kind=FrozenDocumentKind.CONFIG,
                        schema_version="1.0",
                        body=b'{"frozen": true}',
                    ),
                ),
            )
        )
        return grid.stage_task_id

    def _cable_use_case(self, lease, token, sink, instrument=None):
        instrument = instrument or _CabledInstrument()
        recorder = RunStageRecorder(
            self.run_repo, self.RUN_ID, stage_results=self.stage_result_repo
        )
        req = CableLossMeasurementRequest(
            configuration={"test_frequencies": list(FREQS_CABLE), "driver_enabled": False},
            context=SimpleNamespace(run_id=self.RUN_ID),
            run_directory=self.layout.run_directory,
            measurement_port=instrument,
            stage_recorder=recorder,
            safety_cleanup=safety_cleanup_for(instrument),
            event_sink=sink,
            cancellation_token=token,
            result_repository=self.result_repo,
            stage_result_repository=self.stage_result_repo,
            safety_options={"owns_measurement_port": True},
        )
        sid = f"{self.RUN_ID}:cable_loss"
        grid = PlannedMeasurementGrid(
            stage_task_id=sid, stage="cable_loss", frequencies=FREQS_CABLE, paths=("path1", "path2")
        )
        uc = CableLossUseCase(
            req,
            sleep_fn=lambda _: None,
            resume_store=self.store,
            stage_task_id=sid,
            grid=grid,
            lease=lease,
        )
        return uc, instrument, recorder

    def _driver_use_case(self, lease, token, sink):
        instrument = _DriverInstrument()
        recorder = RunStageRecorder(
            self.run_repo, self.RUN_ID, stage_results=self.stage_result_repo
        )
        freqs = (1.0, 2.0, 3.0, 4.0)
        targets = (-20.0, -19.0)
        cfg = {
            "test_frequencies": list(freqs),
            "attenuator": {"type": "10dB"},
            "signal_source": {
                "power_scan_plans": [
                    {"start_power": targets[0], "step": 1.0, "stop_power": targets[-1]}
                ]
            },
            "max_dut_input_power": 100.0,
            "driver_gain_estimate_db": 1.0,
            "driver_max_input_power": 20.0,
        }
        loss_data = {"cable_losses": {f"{f:g}": {"cable2": 0.0} for f in freqs}}
        req = DriverPowerMappingRequest(
            configuration=cfg,
            context=SimpleNamespace(run_id=self.RUN_ID),
            run_directory=self.layout.run_directory,
            measurement_port=instrument,
            stage_recorder=recorder,
            safety_cleanup=safety_cleanup_for(instrument),
            event_sink=sink,
            cancellation_token=token,
            result_repository=self.result_repo,
            stage_result_repository=self.stage_result_repo,
            input_reader=SimpleNamespace(read_cable_loss_result=lambda _r: loss_data),
            loss_data=loss_data,
            safety_options={"owns_measurement_port": True},
        )
        sid = f"{self.RUN_ID}:driver_mapping"
        grid = PlannedMeasurementGrid(
            stage_task_id=sid,
            stage="driver_mapping",
            frequencies=freqs,
            target_inputs_dbm=targets,
        )
        uc = DriverPowerMappingUseCase(
            req,
            sleep_fn=lambda _: None,
            resume_store=self.store,
            stage_task_id=sid,
            grid=grid,
            lease=lease,
        )
        return uc, instrument, recorder, sid, grid

    def _amplifier_use_case(self, lease, token, sink):
        instrument = _AmplifierInstrument()
        recorder = RunStageRecorder(
            self.run_repo, self.RUN_ID, stage_results=self.stage_result_repo
        )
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
        sid = f"{self.RUN_ID}:amplifier"
        grid = planned_amplifier_grid(inputs, sid)
        loss_data = {
            "cable_losses": {
                f.key: {"cable1": 0.0, "cable2": 0.0, "cable3": 0.0, "cable4": 0.0}
                for f in inputs.frequencies
            }
        }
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
            context=SimpleNamespace(run_id=self.RUN_ID),
            run_directory=self.layout.run_directory,
            measurement_port=instrument,
            inputs=inputs,
            calibration_inputs=AmplifierCalibrationInputs(loss_data=loss_data),
            stage_recorder=recorder,
            safety_cleanup=safety_cleanup_for(instrument),
            cancellation_token=token,
            result_repository=SimpleNamespace(
                save=lambda result, **kw: SimpleNamespace(run_directory=Path("unused"))
            ),
            stage_result_repository=self.stage_result_repo,
            safety_options={"owns_measurement_port": True},
            event_sink=sink,
        )
        uc = AmplifierMeasurementUseCase(
            req,
            sleep_fn=lambda _: None,
            resume_store=self.store,
            stage_task_id=sid,
            grid=grid,
            lease=lease,
        )
        uc.archival_service = None
        return uc, instrument, recorder, sid, grid

    def _assert_manifest_nonterminal(self, stage: str) -> None:
        manifest = self.run_repo.load_manifest(self.RUN_ID)
        self.assertNotIn(
            manifest.status,
            (RunStatus.CANCELLED, RunStatus.FAILED, RunStatus.INTERRUPTED, RunStatus.COMPLETED),
        )
        self.assertEqual(manifest.status, RunStatus.RUNNING)
        record = manifest.stage(stage)
        self.assertEqual(record.status, StageStatus.RUNNING)
        self.assertIsNotNone(record.note)

    def _assert_no_partial_files(self) -> None:
        partials = list(self.layout.run_directory.rglob("*partial*.json"))
        self.assertEqual(partials, [])


class CableLossRepeatedStopIntegrationTests(_RepeatedStopHarness):
    def test_three_consecutive_stop_resume_cycles_then_complete_once(self):
        grid = PlannedMeasurementGrid(
            stage_task_id=f"{self.RUN_ID}:cable_loss",
            stage="cable_loss",
            frequencies=FREQS_CABLE,
            paths=("path1", "path2"),
        )
        sid = self._create_task("cable_loss", grid)

        measured_per_leg: list[list[float]] = []
        for leg in range(3):
            token = CancellationToken()
            holder = {}
            stop_frequencies = (2, 4, 6)[leg]

            def on_event(event):
                progress_events = [
                    item for item in sink.events if isinstance(item, ProgressEvent)
                ]
                if isinstance(event, ProgressEvent) and len(progress_events) == 2:
                    # 每轮再连续点击两次停止（幂等验证）。
                    holder["uc"].stop_measurement()
                    holder["uc"].stop_measurement()

            sink = _CallbackSink(on_event=on_event)
            with self.ownership.session(self.RUN_ID, self.store) as lease:
                uc, instrument, _ = self._cable_use_case(lease, token, sink)
                holder["uc"] = uc
                if leg > 0:
                    summary_before = self.store.read_summary(sid)
                    self.assertIs(
                        summary_before.resume_state, ResumeLifecycleState.STOPPED
                    )
                    attempt_count_before = len(self.store.load_task(sid).attempts)
                    self.assertEqual(attempt_count_before, leg)
                    uc.begin_authorized_resume(
                        _safety_request(sid), safety_check_id=f"cable-gate-{leg}"
                    )
                with self.assertRaises(MeasurementCancelled) as ctx:
                    uc.measure_all_frequencies(
                        path2_confirmed=False,
                        confirmed_path="path1",
                    )
                report = ctx.exception.stop_report
                self.assertIs(report, uc.last_stop_report)
                self.assertIs(report.interruption_kind, InterruptionKind.MANUAL_STOP)
                self.assertTrue(report.time_known)
                self.assertTrue(report.reason_known)
                self.assertFalse(report.save_confirmation_requested)
                self.assertFalse(report.partial_result_saved)
                self.assertFalse(report.formal_result_saved)
                self.assertTrue(report.can_resume)
                expected_committed = 2 * (leg + 1)
                self.assertEqual(report.committed_valid_points, expected_committed)
                self.assertEqual(report.matches_progress_snapshot(self.store.read_progress(sid)), True)
                self.assertIsNone(uc.last_partial_result)
                measured_per_leg.append(list(instrument.measured_frequencies))
                self._assert_manifest_nonterminal("cable_loss")
                self._assert_no_partial_files()

            # 已退出原会话租约；重复 close_attempt 不产生新行。
            self.assertEqual(_interruption_row_count(self.db_path, sid), leg + 1)

        # 逐次恢复不重测已提交点：三次停止对应实测频点恰为 [1,2]、[3,4]、[5,6]。
        self.assertEqual(measured_per_leg[0], [1.0, 2.0])
        self.assertEqual(measured_per_leg[1], [3.0, 4.0])
        self.assertEqual(measured_per_leg[2], [5.0, 6.0])

        # 最终第 4 次会话：显式继续握手后完成路径 1（7、8 GHz）并继续路径 2。
        with self.ownership.session(self.RUN_ID, self.store) as lease:
            token = CancellationToken()
            sink = _CallbackSink()
            uc, instrument, _ = self._cable_use_case(lease, token, sink)
            uc.begin_authorized_resume(_safety_request(sid), safety_check_id="cable-gate-final")
            r1 = uc.measure_all_frequencies(confirmed_path="path1")
            self.assertEqual(r1.status.value, "waiting_for_continue")
            self.assertEqual(instrument.measured_frequencies[:2], [7.0, 8.0])
            done = uc.continue_to_step2(confirmed_path="path2")
            self.assertEqual(done.status.value, "completed")
            self.assertEqual(len(done.points), 8)
            self.assertFalse(uc._uses_resume_archive() and uc.last_partial_result)

        # 尝试历史：3 次 STOPPED（各带 1 条手动停止中断）+ 1 次 COMPLETED，无多余尝试。
        detail = self.store.load_task(sid)
        self.assertEqual(len(detail.attempts), 4)
        outcomes = [item.outcome for item in detail.attempts]
        self.assertEqual(
            outcomes,
            [
                AttemptOutcome.STOPPED,
                AttemptOutcome.STOPPED,
                AttemptOutcome.STOPPED,
                AttemptOutcome.COMPLETED,
            ],
        )
        for index, item in enumerate(detail.attempts[:3]):
            interruption = item.interruption
            self.assertIsNotNone(interruption)
            self.assertIs(interruption.kind, InterruptionKind.MANUAL_STOP)
            self.assertTrue(interruption.time_known)
            self.assertTrue(interruption.reason_known)
            self.assertFalse(interruption.abnormal)
            self.assertIsNotNone(interruption.interrupted_at)
            self.assertGreaterEqual(interruption.interrupted_at, item.started_at)
            self.assertIsNotNone(interruption.recovery_position)
            # 各次中断的最后提交位置分别对应 2、4、6 个有效点与频点 2、4、6 GHz。
            self.assertEqual(interruption.recovery_position.valid_points, 2 * (index + 1))
            self.assertEqual(
                interruption.recovery_position.point.frequency_ghz,
                (2.0, 4.0, 6.0)[index],
            )
        self.assertIsNone(detail.attempts[3].interruption)
        self.assertIsNotNone(detail.attempts[3].ended_at)

        # 恢复位置历史：3 次显式继续分别指向路径 1 的第 3、5、7 GHz，且绑定对应新尝试。
        self.assertEqual(len(detail.recoveries), 3)
        for index, recovery in enumerate(detail.recoveries):
            self.assertEqual(recovery.attempt_id, index + 2)
            self.assertTrue(recovery.explicit_continue)
            self.assertTrue(recovery.safety_check_id.startswith("cable-gate-"))
            self.assertEqual(recovery.start_position.path, "path1")
            self.assertEqual(recovery.start_position.frequency_ghz, (3.0, 5.0, 7.0)[index])
        self.assertEqual(_interruption_row_count(self.db_path, sid), 3)

        # 存档已离开 MEASURING（进入 PENDING_PUBLISH），manifest 阶段完成，正式结果唯一。
        summary = self.store.read_summary(sid)
        self.assertIs(summary.delivery_status, TaskDeliveryStatus.PENDING_PUBLISH)
        self.assertIs(summary.resume_state, ResumeLifecycleState.MEASUREMENT_COMPLETE)
        manifest = self.run_repo.load_manifest(self.RUN_ID)
        self.assertEqual(manifest.stage("cable_loss").status, StageStatus.COMPLETED)
        formal_files = sorted(self.paths.cable_loss_results_dir.glob("*.json"))
        self.assertEqual(len(formal_files), 1)
        loaded = self.stage_result_repo.load(MeasurementStage.CABLE_LOSS, formal_files[0])
        self.assertEqual(loaded.result.status.value, "completed")
        self.assertEqual(len(loaded.result.points), 8)
        self._assert_no_partial_files()

    def test_mixed_manual_stop_communication_failure_and_storage_write_failure_resume(self):
        grid = PlannedMeasurementGrid(
            stage_task_id=f"{self.RUN_ID}:cable_loss",
            stage="cable_loss",
            frequencies=FREQS_CABLE,
            paths=("path1", "path2"),
        )
        sid = self._create_task("cable_loss", grid)

        # 第 1 段：手动停止（2 点）。
        token1 = CancellationToken()
        holder = {}
        sink1 = _CallbackSink(
            lambda e: holder["uc"].stop_measurement()
            if isinstance(e, ProgressEvent) and len(holder["sink"].of_progress()) == 2
            else None
        )
        sink1.of_progress = lambda: [x for x in sink1.events if isinstance(x, ProgressEvent)]
        with self.ownership.session(self.RUN_ID, self.store) as lease:
            uc, _, _ = self._cable_use_case(lease, token1, sink1)
            holder["uc"] = uc
            holder["sink"] = sink1
            with self.assertRaises(MeasurementCancelled):
                uc.measure_all_frequencies(path2_confirmed=False, confirmed_path="path1")

        # 第 2 段：仪器通信异常（在第 3 次读数抛 PowerCommunicationError，已提交的 2 点保留）。
        comm_error2 = PowerCommunicationError(
            "SA1/GPIB", ProtocolError("频谱仪读取失败 VI_ERROR_TMO")
        )
        base_inst = _CabledInstrument()
        original_measure = base_inst.measure_power_with_average
        counter = {"n": 0}

        def measure_with_comm():
            counter["n"] += 1
            if counter["n"] == 3:
                raise comm_error2
            return original_measure()

        base_inst.measure_power_with_average = measure_with_comm
        with self.ownership.session(self.RUN_ID, self.store) as lease:
            token2 = CancellationToken()
            uc2, _, _ = self._cable_use_case(lease, token2, _CallbackSink(), instrument=base_inst)
            uc2.begin_authorized_resume(_safety_request(sid), safety_check_id="comm-gate-1")
            with self.assertRaises(PowerCommunicationError) as ctx2:
                uc2.measure_all_frequencies(confirmed_path="path1")
            report2 = ctx2.exception.stop_report
            self.assertIs(report2.interruption_kind, InterruptionKind.COMMUNICATION_ERROR)
            self.assertIn("SA1/GPIB", report2.reason)
            self.assertTrue(report2.can_resume)
            # 第 1 段已提交 2 点未重测，本次再提交 2 点后在第 3 次读数失败：库内共 4 点。
            self.assertEqual(report2.committed_valid_points, 4, "已提交点必须完整保留")
            self.assertEqual(base_inst.measured_frequencies[:2], [3.0, 4.0])
            self._assert_manifest_nonterminal("cable_loss")

        # 第 3 段：逐点写失败（再提交 2 点后注入存储写失败，置停机信号并保留原错误）。
        from unittest.mock import patch as _patch

        from application.ports.resume_store import ResumeStoreError

        real_commit = self.store.commit_point
        commit_calls = {"n": 0}

        def flaky_commit(*args, **kwargs):
            commit_calls["n"] += 1
            if commit_calls["n"] == 3:
                raise ResumeStoreError(
                    "注入：存档第 3 次逐点提交写失败",
                    stage_task_id=sid,
                    operation="commit_point",
                )
            return real_commit(*args, **kwargs)

        with _patch.object(self.store, "commit_point", flaky_commit):
            with self.ownership.session(self.RUN_ID, self.store) as lease:
                token3 = CancellationToken()
                uc3, inst3, _ = self._cable_use_case(
                    lease, token3, _CallbackSink()
                )
                uc3.begin_authorized_resume(_safety_request(sid), safety_check_id="write-gate-1")
                with self.assertRaises(ResumeStoreError) as ctx3:
                    uc3.measure_all_frequencies(confirmed_path="path1")
                report3 = ctx3.exception.stop_report
                self.assertIs(report3.interruption_kind, InterruptionKind.WRITE_FAILURE)
                self.assertTrue(token3.is_cancelled)
                self.assertEqual(report3.committed_valid_points, 6)
                self.assertFalse(report3.partial_result_saved)
                self.assertIsNone(uc3.last_partial_result)
            self._assert_manifest_nonterminal("cable_loss")

        # 第 4 段：正常显式继续直至完成双路径（握手绑定新尝试）。
        with self.ownership.session(self.RUN_ID, self.store) as lease:
            uc4, _, _ = self._cable_use_case(lease, CancellationToken(), _CallbackSink())
            uc4.begin_authorized_resume(_safety_request(sid), safety_check_id="final-gate-3")
            r1 = uc4.measure_all_frequencies(confirmed_path="path1")
            self.assertEqual(r1.status.value, "waiting_for_continue")
            done = uc4.continue_to_step2(confirmed_path="path2")
            self.assertEqual(done.status.value, "completed")

        detail = self.store.load_task(sid)
        self.assertEqual(len(detail.attempts), 4)
        self.assertEqual(detail.attempts[0].interruption.kind, InterruptionKind.MANUAL_STOP)
        self.assertEqual(detail.attempts[1].interruption.kind, InterruptionKind.COMMUNICATION_ERROR)
        self.assertEqual(detail.attempts[2].interruption.kind, InterruptionKind.WRITE_FAILURE)
        self.assertEqual(detail.attempts[3].outcome, AttemptOutcome.COMPLETED)
        self.assertIsNone(detail.attempts[3].interruption)
        self.assertEqual(_interruption_row_count(self.db_path, sid), 3)
        self.assertEqual(len(detail.recoveries), 3)
        formal_files = list(self.paths.cable_loss_results_dir.glob("*.json"))
        self.assertEqual(len(formal_files), 1)
        self._assert_no_partial_files()


class DriverAndAmplifierRepeatedStopIntegrationTests(_RepeatedStopHarness):
    def test_driver_mapping_three_stop_resume_cycles_and_single_formal_result(self):
        freqs = (1.0, 2.0, 3.0, 4.0)
        grid = PlannedMeasurementGrid(
            stage_task_id=f"{self.RUN_ID}:driver_mapping",
            stage="driver_mapping",
            frequencies=freqs,
            target_inputs_dbm=(-20.0, -19.0),
        )
        sid = self._create_task("driver_mapping", grid)

        for leg in range(3):
            token = CancellationToken()
            holder = {}

            def on_event(event):
                progress = [x for x in sink.events if isinstance(x, ProgressEvent)]
                if isinstance(event, ProgressEvent) and len(progress) == 2:
                    holder["uc"].stop_measurement()

            sink = _CallbackSink(on_event=on_event)
            with self.ownership.session(self.RUN_ID, self.store) as lease:
                uc, _, _, _, _ = self._driver_use_case(lease, token, sink)
                holder["uc"] = uc
                if leg > 0:
                    uc.begin_authorized_resume(
                        _safety_request(sid), safety_check_id=f"driver-gate-{leg}"
                    )
                with self.assertRaises(MeasurementCancelled):
                    uc.measure_all_frequencies()
                report = uc.last_stop_report
                self.assertIsNotNone(report)
                self.assertIs(report.interruption_kind, InterruptionKind.MANUAL_STOP)
                self.assertTrue(report.matches_progress_snapshot(self.store.read_progress(sid)))
                self.assertTrue(report.can_resume)
                self._assert_manifest_nonterminal("driver_mapping")
            self.assertEqual(_interruption_row_count(self.db_path, sid), leg + 1)

        with self.ownership.session(self.RUN_ID, self.store) as lease:
            uc, _, _, _, _ = self._driver_use_case(
                lease, CancellationToken(), _CallbackSink()
            )
            uc.begin_authorized_resume(_safety_request(sid), safety_check_id="driver-gate-final")
            done = uc.measure_all_frequencies()
            self.assertEqual(done.status.value, "completed")

        detail = self.store.load_task(sid)
        self.assertEqual(len(detail.attempts), 4)
        self.assertEqual(
            [item.outcome for item in detail.attempts],
            [
                AttemptOutcome.STOPPED,
                AttemptOutcome.STOPPED,
                AttemptOutcome.STOPPED,
                AttemptOutcome.COMPLETED,
            ],
        )
        self.assertEqual(len(detail.recoveries), 3)
        self.assertEqual(
            [item.attempt_id for item in detail.recoveries], [2, 3, 4]
        )
        for recovery in detail.recoveries:
            self.assertIsNotNone(recovery.start_position)
            self.assertIn(recovery.start_position.frequency_ghz, freqs)
            self.assertTrue(recovery.explicit_continue)
            self.assertTrue(recovery.safety_check_id.startswith("driver-gate-"))
        for item in detail.attempts[:3]:
            self.assertIs(item.interruption.kind, InterruptionKind.MANUAL_STOP)
            self.assertIsNotNone(item.interruption.recovery_position)

        manifest = self.run_repo.load_manifest(self.RUN_ID)
        self.assertEqual(manifest.stage("driver_mapping").status, StageStatus.COMPLETED)
        formal_files = list(self.paths.driver_mapping_results_dir.glob("*.json"))
        self.assertEqual(len(formal_files), 1)
        loaded = self.stage_result_repo.load(MeasurementStage.DRIVER_MAPPING, formal_files[0])
        self.assertEqual(loaded.result.status.value, "completed")
        self._assert_no_partial_files()

    def test_amplifier_three_stop_resume_cycles_and_single_formal_result(self):
        sid = f"{self.RUN_ID}:amplifier"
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
        grid = planned_amplifier_grid(inputs, sid)
        sid = self._create_task("amplifier", grid)
        # 非驱动模式下 driver_mapping 阶段不属于本次运行；cable_loss 输入来自冻结
        # 校准输入对象，预先标记 skipped 使最终 complete_run 能合法收敛为 COMPLETED。
        rec = RunStageRecorder(
            self.run_repo, self.RUN_ID, stage_results=self.stage_result_repo
        )
        rec.skip("cable_loss", note="本测试只驱动主功放阶段")

        for leg in range(3):
            holder = {}

            def on_event(event):
                progress = [x for x in sink.events if isinstance(x, ProgressEvent)]
                if isinstance(event, ProgressEvent) and len(progress) == 3:
                    holder["uc"].stop_measurement()

            sink = _CallbackSink(on_event=on_event)
            with self.ownership.session(self.RUN_ID, self.store) as lease:
                uc, _, _, _, _ = self._amplifier_use_case(lease, CancellationToken(), sink)
                holder["uc"] = uc
                if leg > 0:
                    uc.begin_authorized_resume(
                        _safety_request(sid), safety_check_id=f"amp-gate-{leg}"
                    )
                with self.assertRaises(MeasurementCancelled):
                    uc.measure_all_frequencies()
                report = uc.last_stop_report
                self.assertIsNotNone(report)
                self.assertIs(report.interruption_kind, InterruptionKind.MANUAL_STOP)
                self.assertTrue(report.matches_progress_snapshot(self.store.read_progress(sid)))
                self.assertTrue(report.can_resume)
                self.assertFalse(report.partial_result_saved)
            self.assertEqual(_interruption_row_count(self.db_path, sid), leg + 1)

        with self.ownership.session(self.RUN_ID, self.store) as lease:
            uc, _, _, _, _ = self._amplifier_use_case(
                lease, CancellationToken(), _CallbackSink()
            )
            uc.begin_authorized_resume(_safety_request(sid), safety_check_id="amp-gate-final")
            done = uc.measure_all_frequencies()
            self.assertEqual(done.status.value, "completed")

        detail = self.store.load_task(sid)
        self.assertEqual(len(detail.attempts), 4)
        self.assertEqual(
            [item.outcome for item in detail.attempts],
            [
                AttemptOutcome.STOPPED,
                AttemptOutcome.STOPPED,
                AttemptOutcome.STOPPED,
                AttemptOutcome.COMPLETED,
            ],
        )
        self.assertEqual(len(detail.recoveries), 3)
        self.assertEqual([item.attempt_id for item in detail.recoveries], [2, 3, 4])
        self.assertEqual(_interruption_row_count(self.db_path, sid), 3)

        manifest = self.run_repo.load_manifest(self.RUN_ID)
        self.assertEqual(manifest.stage("amplifier").status, StageStatus.COMPLETED)
        self.assertEqual(manifest.status, RunStatus.COMPLETED)
        formal_files = list(self.paths.amplifier_results_dir.glob("*.json"))
        self.assertEqual(len(formal_files), 1)
        loaded = self.stage_result_repo.load(MeasurementStage.AMPLIFIER, formal_files[0])
        self.assertEqual(loaded.result.status.value, "completed")
        self._assert_no_partial_files()


class LifecycleOwnershipBoundaryIntegrationTests(_RepeatedStopHarness):
    def test_manifest_run_status_interrupted_does_not_drive_archive_lifecycle(self):
        grid = PlannedMeasurementGrid(
            stage_task_id=f"{self.RUN_ID}:cable_loss",
            stage="cable_loss",
            frequencies=FREQS_CABLE,
            paths=("path1", "path2"),
        )
        sid = self._create_task("cable_loss", grid)
        with self.ownership.session(self.RUN_ID, self.store) as lease:
            holder = {}
            sink = _CallbackSink(
                lambda e: holder["uc"].stop_measurement()
                if isinstance(e, ProgressEvent)
                else None
            )
            uc, _, _ = self._cable_use_case(lease, CancellationToken(), sink)
            holder["uc"] = uc
            with self.assertRaises(MeasurementCancelled):
                uc.measure_all_frequencies(path2_confirmed=False, confirmed_path="path1")

        # 直接把 manifest RunStatus 改成 INTERRUPTED（模拟外部或旧流程状态），
        # 阶段任务存档恢复状态仍必须保持状态机自身的 STOPPED，不被 RunStatus 覆盖。
        self.run_repo.mutate_manifest(
            self.RUN_ID,
            lambda m: m.with_status(RunStatus.INTERRUPTED),
            operation="test_force_run_status_interrupted",
        )
        self.assertIs(
            self.store.read_summary(sid).resume_state, ResumeLifecycleState.STOPPED
        )
        detail_before = self.store.load_task(sid)

        with self.ownership.session(self.RUN_ID, self.store) as lease:
            # 进入新租约也不会因 manifest 为 INTERRUPTED 而改写任何已正常关闭的尝试。
            self.assertEqual(lease.reconciled_attempts, ())
            uc, _, _ = self._cable_use_case(
                lease, CancellationToken(), _CallbackSink()
            )
            self.assertIs(uc.resume_state().resume_state, ResumeLifecycleState.STOPPED)
            del uc
        self.assertEqual(self.store.load_task(sid).attempts, detail_before.attempts)


if __name__ == "__main__":
    unittest.main()
