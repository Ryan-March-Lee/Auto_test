"""S3.2 显式继续安全门与安全启动顺序单元测试。

覆盖：
- S1.1 ``ResumeSafetyCheckPort`` 契约保持：``ResumeSafetyGate`` 自身实现该端口，契约文件零改动；
- 七类 Spec 矩阵逐行：缺必查项或操作者确认时拒绝继续、保留存档、仪器调用为 0；
- 显式继续触发边界：未显式点击 / 只读加载 / ``check`` 均不触发安全启动或仪器；
- 同一 ``ResumeSessionLease`` 贯穿：进入/退出恰好 1 次，全部阶段探针同一实例与同一锁句柄；
- 锁外预检旁路负例（无 lease / 已退出 lease / 另一 run_id 的 lease / 伪造 lease）一律拒绝且仪器为 0；
- 安全启动顺序：重连/重初始化 → 安全低功率（!= 中断前功率且早于 RF 开）→ 上电时序 → 等待稳定
  → ``start_attempt`` + ``RecoveryRecord`` → 测量循环；保护清除后从触发频点首功率点新轮重扫；
- 配置变化两分支：恢复原冻结配置（同 ``stage_task_id`` 同摘要）与 ``RestartResumeTaskRequest``
  另建新任务（旧任务存档与进度不变、新任务进度 0、新分支不在旧租约内执行）；
- 校准任务副本正文 sha256 核验与原字节返回：来源文件修改/移动/删除均不影响；
- 启动失败：不进入测量循环、执行 RF->电源->资源安全清理（清理失败作为次级附加而不掩盖主错误）、
  同一租约内关闭已开尝试、错误文本标明“未开测”；
- 组合根接缝：注入/默认 UseCase 驱动握手幂等（不重复 ``start_attempt``/``RecoveryRecord``）。

所有用例仅在临时目录操作 SQLite 与假仪器，不访问硬件，不读写仓库 ``runs/`` 或 ``test_results/``。
"""

from __future__ import annotations

import ast
import hashlib
import json
import sqlite3
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from application.dto.resume import (
    CreateResumeTaskRequest,
    FrozenDocument,
    FrozenDocumentKind,
    RestartResumeTaskRequest,
    ResumeSafetyCheckRequest,
)
from application.ports.resume_safety import ResumeSafetyCheckError, ResumeSafetyCheckPort
from application.ports.resume_store import ResumeStoreError
from application.ports.measurement_session import (
    CleanupRecord,
    CleanupStepStatus,
    MeasurementSessionBinding,
    MeasurementSessionPort,
    ReconnectableMeasurementSessionBinding,
    ReconnectableMeasurementSessionPort,
    SafetyCleanupError,
)
from application.resume.management_service import (
    ResumeManagementError,
    ResumeOwnershipError,
)
from application.resume.safety_gate import (
    CALIBRATION_CHANGE,
    CONFIG_ACTION_NEW_TASK,
    CONFIG_ACTION_NONE,
    CONFIG_ACTION_RESTORE_FROZEN,
    CONFIGURATION_CHANGE,
    CRASH_OR_POWER_LOSS,
    DUT_OR_WIRING_CHANGE,
    INSTRUMENT_COMMUNICATION,
    MANUAL_OR_NORMAL_EXIT,
    MATRIX_CATEGORIES,
    POWER_PROTECTION,
    ExplicitContinueRequest,
    ResumeSafetyGate,
    ResumeSafetyGateError,
    ResumeSafetyGateReport,
    ResumeStartupFailureError,
    to_explicit_continue_request,
)
from domain.resume.models import (
    AttemptOutcome,
    AttemptRecord,
    CommittedPoint,
    CompletionMarkers,
    InterruptionKind,
    InterruptionRecord,
    LogicalPointIdentity,
    POINT_KIND_DRIVER_RAW,
    POINT_KIND_TARGET,
    PlannedMeasurementGrid,
    ProtectionRecord,
    ResumeContractError,
    ResumeLifecycleState,
    RecoveryRecord,
    ScanRound,
    ScanRoundStatus,
    StageTaskIdentity,
)
from infrastructure.persistence.resume_session_lock import (
    ResumeSessionBusyError,
    ResumeSessionOwnership,
)
from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore


ROOT = Path(__file__).resolve().parents[1]
RUN_ID = "20261226T120000Z_s32unit"
OTHER_RUN_ID = "20261226T120001Z_s32oth"
CREATED_AT = "2026-12-26T12:00:00Z"


def _safety_check_request(sid: str, **overrides) -> ResumeSafetyCheckRequest:
    values = dict(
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
    values.update(overrides)
    return ResumeSafetyCheckRequest(**values)


def _options(sid: str, **overrides) -> ExplicitContinueRequest:
    values = dict(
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
        dut_confirmed=True,
        original_data_applicable=True,
    )
    values.update(overrides)
    return ExplicitContinueRequest(**values)


def _grid(sid: str, stage: str = "cable_loss") -> PlannedMeasurementGrid:
    if stage == "cable_loss":
        return PlannedMeasurementGrid(
            stage_task_id=sid,
            stage=stage,
            frequencies=(1.0, 2.0, 3.0, 4.0),
            paths=("path1", "path2"),
        )
    if stage == "driver_mapping":
        return PlannedMeasurementGrid(
            stage_task_id=sid,
            stage=stage,
            frequencies=(1.0, 2.0, 3.0),
            target_inputs_dbm=(-20.0, -10.0, 0.0),
        )
    return PlannedMeasurementGrid(
        stage_task_id=sid,
        stage=stage,
        frequencies=(1.0, 2.0, 3.0, 4.0),
        power_points_dbm=(-20.0, -18.0, -16.0, -14.0),
    )


class _FakeCleanup:
    """记录安全清理顺序并执行 RF -> 电源 -> 连接 顺序动作的安全清理端口。"""

    def __init__(self, instrument=None, *, events=None, fail: bool = False):
        self.instrument = instrument
        self.events = events if events is not None else []
        self.fail = fail
        self.calls: list[dict] = []

    def cleanup(self, *, power_cleanup=None, release_resources=True):
        self.calls.append({"power_cleanup": power_cleanup, "release_resources": release_resources})
        record = CleanupRecord(
            rf_output=CleanupStepStatus.PERFORMED,
            power_supplies=CleanupStepStatus.PERFORMED,
            resources=CleanupStepStatus.PERFORMED if release_resources else CleanupStepStatus.SKIPPED,
        )
        if self.fail:
            raise SafetyCleanupError(
                CleanupRecord(
                    rf_output=CleanupStepStatus.PERFORMED,
                    power_supplies=CleanupStepStatus.FAILED,
                    resources=CleanupStepStatus.FAILED,
                    errors=("secondary-power", "secondary-close"),
                )
            )
        if power_cleanup is not None:
            self.events.append("cleanup:power_off")
            power_cleanup()
        self.events.append("cleanup:release_resources" if release_resources else "cleanup:keep_resources")
        return record


class _FakeInstrument:
    """假测量仪器端口：记录所有控制与测量事件，绝不接触硬件。"""

    signal_gen = object()

    def __init__(self, *, events=None, label: str = "inst", read_value: float = -5.0):
        self.events = events if events is not None else []
        self.label = label
        self.read_value = read_value
        self._freq = 1.0
        self.power = -40.0
        self.calls: list[tuple] = []

    def _rec(self, name, *args):
        self.calls.append((name, *args))
        self.events.append(f"{self.label}:{name}" if not args else f"{self.label}:{name}:{args[0]}")

    def reconnect(self):
        self._rec("reconnect")

    def set_power(self, power):
        self.power = float(power)
        self._rec("set_power", float(power))

    def set_frequency(self, frequency):
        self._freq = float(frequency)
        self._rec("set_frequency", float(frequency))

    def set_center_frequency(self, frequency):
        self._rec("set_center_frequency", float(frequency))

    def set_span(self, span):
        self._rec("set_span", float(span))

    def rf_output_on(self):
        self._rec("rf_output_on")

    def rf_output_off(self):
        self._rec("rf_output_off")

    def measure_power_with_average(self):
        self._rec("measure_power_with_average")
        return self.read_value

    def setup_driver_amplifier_power(self):
        self._rec("setup_driver_amplifier_power")

    def power_on_driver(self):
        self._rec("power_on_driver")

    def power_off_driver(self):
        self._rec("power_off_driver")

    def setup_dut_power(self):
        self._rec("setup_dut_power")

    def power_on_sequence(self):
        self._rec("power_on_sequence")

    def power_off_sequence(self):
        self._rec("power_off_sequence")

    def main_amplifier_power_plan(self):
        return ("PS1/CH1", "PS1/CH2")

    def power_on_main_amplifier(self, *, check_cancelled=None):
        if check_cancelled is not None:
            check_cancelled()
        self._rec("power_on_main_amplifier")

    def verify_main_amplifier_power(self, *, check_cancelled=None):
        if check_cancelled is not None:
            check_cancelled()
        self._rec("verify_main_amplifier_power")

    def power_off_main_amplifier(self, *, timeout_s=10.0):
        self._rec("power_off_main_amplifier")

    def read_voltage(self, supply_name, channel):
        self._rec("read_voltage")
        return 28.0

    def read_current(self, supply_name, channel):
        self._rec("read_current")
        return 1.0

    def close_all(self, *, close_rf=False):
        self._rec("close_all", close_rf)
        self.events.append("close_all")
        return []


class _FakeSession:
    """同时满足 ``ReconnectableMeasurementSessionPort`` 的测试会话。"""

    def __init__(self, instrument, *, cleanup=None, reconnect_factory=None, label="session", events=None):
        self._instrument = instrument
        self._cleanup = cleanup or _FakeCleanup(instrument, events=events if events is not None else instrument.events)
        self._reconnect_factory = reconnect_factory
        self.label = label
        self.reconnect_count = 0

    @property
    def instrument(self):
        return self._instrument

    def reconnect(self):
        self.reconnect_count += 1
        self.instrument.events.append(f"{self.label}:reconnect")
        if self._reconnect_factory is not None:
            self._instrument = self._reconnect_factory()
        return self._instrument

    def power_off_for_stage(self, stage):
        self.instrument.events.append(f"{self.label}:power_off_for_stage:{stage}")

    def cleanup(self, *, power_cleanup=None, release_resources=True):
        return self._cleanup.cleanup(
            power_cleanup=power_cleanup, release_resources=release_resources
        )


class _RecordingOwnership(ResumeSessionOwnership):
    """包装真实 ``ResumeSessionOwnership``，记录 ``__enter__``/``__exit__`` 次数与锁句柄。"""

    def __init__(self, root, *, events=None, probe=None):
        super().__init__(root)
        self.events = events
        self.probe = probe
        self.enter_count = 0
        self.exit_count = 0
        self.lease_instances: list = []

    def session(self, run_id: str, store, *, timeout=None):
        outer = self
        inner_cm = super().session(run_id, store, timeout=timeout)

        class _TrackedCM:
            def __init__(self):
                self.lease = None

            def __enter__(self):
                outer.enter_count += 1
                if outer.events is not None:
                    outer.events.append("lease:__enter__")
                self.lease = inner_cm.__enter__()
                outer.lease_instances.append(self.lease)
                if outer.probe is not None:
                    outer.probe("lease_enter", self.lease)
                return self.lease

            def __exit__(self, exc_type, exc, tb):
                outer.exit_count += 1
                if outer.events is not None:
                    outer.events.append("lease:__exit__")
                if outer.probe is not None:
                    outer.probe("lease_exit", self.lease)
                return inner_cm.__exit__(exc_type, exc, tb)

        return _TrackedCM()


class ResumeSafetyGateUnitTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.shared_events: list[str] = []
        self.ownership = _RecordingOwnership(self.root, events=self.shared_events)
        self._stores: list[SqliteResumeStore] = []

    def _store(self, run_id: str = RUN_ID) -> SqliteResumeStore:
        store = SqliteResumeStore.for_production(
            self.root / f"{run_id}.sqlite3"
        )
        self._stores.append(store)
        return store

    def _seed_task(
        self,
        store: SqliteResumeStore,
        run_id: str = RUN_ID,
        stage: str = "cable_loss",
        *,
        kind: InterruptionKind = InterruptionKind.MANUAL_STOP,
        time_known: bool = True,
        reason_known: bool = True,
        run_config: dict | None = None,
        hardware_config: dict | None = None,
        cal_body: bytes | None = None,
        cal_source_path: str | None = None,
        seed_points: bool = True,
        protection: ProtectionRecord | None = None,
        commit_after_protection: bool = False,
        grid: PlannedMeasurementGrid | None = None,
    ) -> tuple[str, PlannedMeasurementGrid]:
        sid = f"{run_id}:{stage}"
        grid = grid if grid is not None else _grid(sid, stage)
        identity = StageTaskIdentity.create(run_id, stage)
        cfg_dict = run_config or {
            "test_frequencies": list(grid.frequencies),
            "attenuator": {"type": "10dB"},
            "signal_source": {"start_power": -20, "stop_power": -14, "step": 2},
            "driver_mode": {"enabled": False},
            "other_parameters": {"settle_delay_s": 0.0},
        }
        cfg_body = json.dumps(cfg_dict, ensure_ascii=False, sort_keys=True).encode("utf-8")
        cal_bytes = cal_body if cal_body is not None else json.dumps(
            {"cable_losses": {"1.0": 1.5}, "tag": "frozen-original-cal"}
        ).encode("utf-8")
        docs = [
            FrozenDocument(
                stage_task_id=sid,
                kind=FrozenDocumentKind.CONFIG,
                schema_version="stage-config/1.0",
                body=cfg_body,
            )
        ]
        if stage != "cable_loss" or cal_body is not None or cal_source_path is not None or True:
            docs.append(
                FrozenDocument(
                    stage_task_id=sid,
                    kind=FrozenDocumentKind.CALIBRATION,
                    schema_version="1.0",
                    body=cal_bytes,
                    source_path=cal_source_path,
                )
            )
        store.create_task(
            CreateResumeTaskRequest(
                identity=identity,
                grid=grid,
                created_at=CREATED_AT,
                frozen_documents=tuple(docs),
            )
        )
        if seed_points:
            self._commit_some_points(store, sid, stage, grid, count=2 if stage != "cable_loss" else 1)
        if protection is not None:
            store.save_protection(sid, protection)
        self._close_attempt_direct(store, sid, kind=kind, time_known=time_known, reason_known=reason_known)
        return sid, grid

    def _commit_some_points(
        self, store: SqliteResumeStore, sid: str, stage: str, grid: PlannedMeasurementGrid, *, count: int, scan_round: int = 1, start_index: int = 0, close_last: bool = False
    ) -> list[LogicalPointIdentity]:
        from domain.resume.models import CompletionMarkers

        identities: list[LogicalPointIdentity] = []
        base_completed = tuple(float(f) for f in store.read_progress(sid).markers.completed_frequencies)
        completed = set(base_completed)
        for index in range(start_index, start_index + count):
            freq = grid.frequencies[index]
            is_last = index == start_index + count - 1
            closes = close_last and is_last
            if closes:
                completed.add(float(freq))
            scan_status = ScanRoundStatus.COMPLETED if closes else ScanRoundStatus.IN_PROGRESS
            scan = ScanRound(
                stage_task_id=sid,
                scan_round=scan_round,
                status=scan_status,
                started_at="2026-12-26T12:00:10Z",
                ended_at="2026-12-26T12:00:30Z" if closes else None,
            )
            markers = CompletionMarkers(
                stage_task_id=sid,
                scan_round=scan_round,
                completed_frequencies=tuple(sorted(completed)) if stage != "cable_loss" else (),
            )
            if stage == "cable_loss":
                identity = LogicalPointIdentity(
                    stage_task_id=sid,
                    measurement_type="cable_loss",
                    scan_round=scan_round,
                    frequency_ghz=freq,
                    path=grid.paths[0],
                )
                values = {"loss_db": 1.2, "path": grid.paths[0]}
            elif stage == "driver_mapping":
                target = grid.target_inputs_dbm[index % len(grid.target_inputs_dbm)]
                identity = LogicalPointIdentity(
                    stage_task_id=sid,
                    measurement_type="driver_power_mapping",
                    scan_round=scan_round,
                    frequency_ghz=freq,
                    target_input_dbm=target,
                )
                values = {
                    "source_power_dbm": target - 15.0,
                    "target_input_power_dbm": target,
                    "driver_output_power_dbm": float(target),
                    "gain_db": 15.0,
                }
            else:
                power = grid.power_points_dbm[index % len(grid.power_points_dbm)]
                identity = LogicalPointIdentity(
                    stage_task_id=sid,
                    measurement_type="amplifier",
                    scan_round=scan_round,
                    frequency_ghz=freq,
                    power_dbm=power,
                )
                values = {
                    "target_input_power_dbm": float(power),
                    "input_power_dut_dbm": float(power),
                    "output_power_dut_dbm": float(power) + 20.0,
                    "gain_db": 20.0,
                }
            store.commit_point(
                sid,
                CommittedPoint(point=identity, values=values, valid=True, complete=True),
                markers=markers,
                scan_round=scan,
            )
            identities.append(identity)
        return identities

    def _close_attempt_direct(
        self,
        store: SqliteResumeStore,
        sid: str,
        *,
        kind: InterruptionKind,
        time_known: bool = True,
        reason_known: bool = True,
        started_at: str = "2026-12-26T12:00:01Z",
        ended_at: str = "2026-12-26T12:05:00Z",
        outcome: AttemptOutcome | None = None,
    ) -> AttemptRecord:
        existing = store.load_task(sid).attempts
        attempt_id = max((item.attempt_id for item in existing), default=0) + 1
        if outcome is None:
            if kind is InterruptionKind.PROTECTION_TRIGGERED:
                outcome = AttemptOutcome.PROTECTION_ABORTED
            elif kind in (InterruptionKind.MANUAL_STOP, InterruptionKind.NORMAL_EXIT):
                outcome = AttemptOutcome.STOPPED
            else:
                outcome = AttemptOutcome.INTERRUPTED
        position = store.read_progress(sid).last_committed
        interruption = InterruptionRecord(
            stage_task_id=sid,
            attempt_id=attempt_id,
            started_at=started_at,
            interrupted_at=ended_at if time_known else None,
            time_known=time_known,
            reason_known=reason_known,
            kind=kind if reason_known else None,
            abnormal=kind not in (InterruptionKind.MANUAL_STOP, InterruptionKind.NORMAL_EXIT) or not time_known,
            recovery_position=position,
        )
        record = AttemptRecord(
            stage_task_id=sid,
            attempt_id=attempt_id,
            started_at=started_at,
            ended_at=ended_at if time_known else None,
            outcome=outcome,
            interruption=interruption,
        )
        store.save_attempt(sid, record)
        return record

    def _make_gate(
        self,
        store: SqliteResumeStore,
        sid: str,
        grid: PlannedMeasurementGrid,
        *,
        instrument: _FakeInstrument | None = None,
        events=None,
        stage_probe=None,
        **kwargs,
    ) -> tuple[ResumeSafetyGate, list, _FakeInstrument]:
        events = events if events is not None else []
        instrument = instrument or _FakeInstrument(events=events)

        def session_factory(req):
            events.append("factory:connect")
            self.assertTrue(req.lease.held)
            return _FakeSession(instrument, events=events)

        gate = ResumeSafetyGate(
            store=store,
            ownership=self.ownership,
            session_factory=session_factory,
            grid=grid,
            sleep_fn=lambda s: events.append(f"sleep:{s}"),
            stage_probe=stage_probe,
            **kwargs,
        )
        return gate, events, instrument


class PortContractAndLoadingBoundaryTests(ResumeSafetyGateUnitTestCase):
    def test_resume_safety_contract_file_unchanged_and_gate_implements_port(self):
        contract_source = (ROOT / "application" / "ports" / "resume_safety.py").read_text(encoding="utf-8")
        tree = ast.parse(contract_source)
        names = {n.name for n in tree.body if isinstance(n, ast.ClassDef)}
        self.assertEqual(names, {"ResumeSafetyCheckError", "ResumeSafetyCheckPort"})

        gate = ResumeSafetyGate(store=self._store(), ownership=self.ownership)
        self.assertIsInstance(gate, ResumeSafetyCheckPort)
        self.assertIsInstance(ResumeSafetyGateError("x"), ResumeSafetyCheckError)
        self.assertIsInstance(ResumeSafetyGateError("x"), ResumeManagementError)
        self.assertFalse(hasattr(gate, "continue_task"))

        store = self._store()
        mgmt_source = (ROOT / "application" / "resume" / "management_service.py").read_text(encoding="utf-8")
        self.assertNotIn("def continue_task", mgmt_source)

    def test_check_port_method_and_read_only_discovery_never_touch_instruments(self):
        store = self._store()
        sid, grid = self._seed_task(store)
        calls = []
        gate, events, instrument = self._make_gate(store, sid, grid)
        before = store.load_task(sid)

        result = gate.check(_safety_check_request(sid))
        self.assertTrue(result.passed)
        partial = gate.check(_safety_check_request(sid, wiring_confirmed=False))
        self.assertFalse(partial.passed)
        self.assertIn("wiring_unconfirmed", partial.blocking_reasons)

        # 只读加载/发现不触发任何安全门、会话锁或仪器调用。
        from application.resume.management_service import ResumeDiscoveryService

        discovery = ResumeDiscoveryService(store)
        self.assertTrue(discovery.list_incomplete_tasks())
        loaded = discovery.load_task(sid)
        self.assertEqual(loaded.summary.progress.committed_valid_points, before.summary.progress.committed_valid_points)
        self.assertEqual(instrument.calls, [])
        self.assertEqual(events, [])
        self.assertFalse(self.ownership.is_session_active(RUN_ID))
        self.assertEqual(store.load_task(sid).attempts, before.attempts)

    def test_ownership_observer_explicitly_distinguishes_owned_and_borrowed_sessions(self):
        # 1) 门自身默认工厂创建端口：owned=True，且结果携带同一显式所有权事实。
        run_id = "20261226T120095Z_owned"
        store = self._store(run_id)
        sid, grid = self._seed_task(store, run_id=run_id)
        gate, _events, _instrument = self._make_gate(
            store, sid, grid, owns_created_session_port=True
        )
        seen: list[bool] = []
        outcome = gate.explicit_continue(
            _options(sid),
            measure=lambda _ctx: {"ok": True},
            ownership_observer=seen.append,
        )
        self.assertEqual(seen, [True])
        self.assertTrue(outcome.owns_measurement_port)

        # 2) 构造时注入外部 session_factory：默认按借入处理，绝不标记 owned。
        run_id = "20261226T120096Z_borrowed"
        store = self._store(run_id)
        sid, grid = self._seed_task(store, run_id=run_id)
        gate, _events, _instrument = self._make_gate(store, sid, grid)
        seen = []
        outcome = gate.explicit_continue(
            _options(sid),
            measure=lambda _ctx: {"ok": True},
            ownership_observer=seen.append,
        )
        self.assertEqual(seen, [False])
        self.assertFalse(outcome.owns_measurement_port)

        # 3) 单次调用显式传入 session：即使门自身标志为 owned，也必须是借入。
        run_id = "20261226T120097Z_passed"
        store = self._store(run_id)
        sid, grid = self._seed_task(store, run_id=run_id)
        instrument = _FakeInstrument()
        session = _FakeSession(instrument)
        gate, _events, _instrument = self._make_gate(
            store, sid, grid, instrument=instrument, owns_created_session_port=True
        )
        seen = []
        outcome = gate.explicit_continue(
            _options(sid),
            session=session,
            measure=lambda _ctx: {"ok": True},
            ownership_observer=seen.append,
        )
        self.assertEqual(seen, [False])
        self.assertFalse(outcome.owns_measurement_port)

        # 4) 单次调用显式传入 session_factory：同样按借入处理。
        run_id = "20261226T120098Z_factory"
        store = self._store(run_id)
        sid, grid = self._seed_task(store, run_id=run_id)
        gate, _events, _instrument = self._make_gate(
            store, sid, grid, owns_created_session_port=True
        )
        seen = []
        outcome = gate.explicit_continue(
            _options(sid),
            session_factory=lambda _req: _FakeSession(_FakeInstrument()),
            measure=lambda _ctx: {"ok": True},
            ownership_observer=seen.append,
        )
        self.assertEqual(seen, [False])
        self.assertFalse(outcome.owns_measurement_port)

    def test_explicit_user_continue_false_is_rejected_even_with_all_other_confirmations(self):
        store = self._store()
        sid, grid = self._seed_task(store)
        gate, events, instrument = self._make_gate(store, sid, grid)
        before = store.load_task(sid)
        with self.assertRaises(ResumeSafetyGateError) as ctx:
            gate.explicit_continue(_options(sid, explicit_user_continue=False), measure=lambda c: {})
        self.assertEqual(ctx.exception.reason_code, "safety_check_failed")
        self.assertIn("explicit_continue_required", ctx.exception.blocking_reasons)
        self.assertEqual(instrument.calls, [])
        self.assertEqual(store.load_task(sid).attempts, before.attempts)
        self.assertIs(store.read_summary(sid).resume_state, ResumeLifecycleState.STOPPED)


class SevenCategoryMatrixTests(ResumeSafetyGateUnitTestCase):
    """逐行验证七类矩阵：缺必查项/确认即拒绝且仪器调用为 0、存档保留。"""

    def _assert_rejections(self, store, sid, cases):
        before_detail = store.load_task(sid)
        for label, opts, expected_reason in cases:
            with self.subTest(case=label):
                factory_calls = []

                def factory(req):
                    factory_calls.append(req)
                    return _FakeSession(_FakeInstrument())

                gate = ResumeSafetyGate(store=store, ownership=self.ownership, session_factory=factory, sleep_fn=lambda s: None)
                with self.assertRaises(ResumeSafetyGateError) as caught:
                    gate.explicit_continue(opts, measure=lambda ctx: (_ for _ in ()).throw(AssertionError("must not measure")))
                error = caught.exception
                self.assertEqual(error.reason_code, "safety_check_failed")
                self.assertIn(expected_reason, error.blocking_reasons)
                self.assertIsNotNone(error.report)
                self.assertFalse(error.report.passed)
                self.assertEqual(factory_calls, [], "门未通过前不得连接/初始化任何仪器")
                # 租约内拒绝后已正常退出租约，不留伪造 ACTIVE 尝试。
                after = store.load_task(sid)
                self.assertEqual(len(after.attempts), len(before_detail.attempts))
                self.assertEqual(after.points, before_detail.points)
                self.assertEqual(after.summary.progress, before_detail.summary.progress)
                self.assertEqual(after.summary.resume_state, before_detail.summary.resume_state)

    def test_row1_manual_stop_and_normal_exit_require_instrument_wiring_power_config_cal(self):
        for run_id, kind in (
            ("20261226T120010Z_mstop", InterruptionKind.MANUAL_STOP),
            ("20261226T120011Z_nexit", InterruptionKind.NORMAL_EXIT),
        ):
            store = self._store(run_id)
            sid, grid = self._seed_task(store, run_id=run_id, kind=kind)
            # 对应矩阵行确实标记 applicable。
            doc = store.read_frozen_document(sid, FrozenDocumentKind.CONFIG)
            cal = store.read_frozen_document(sid, FrozenDocumentKind.CALIBRATION)
            report = ResumeSafetyGate(store=store, ownership=self.ownership).evaluate_matrix(
                _options(sid), summary=store.read_summary(sid), config_document=doc, calibration_document=cal, calibration_ref_sha256=cal.sha256, calibration_ref_size=len(cal.body)
            )
            row = report.conditions[0]
            self.assertEqual(row.category, MANUAL_OR_NORMAL_EXIT)
            self.assertTrue(row.applicable)

            cases = [
                ("missing_instrument_connection", _options(sid, instrument_connection_verified=False), "instrument_connection_unverified"),
                ("missing_wiring", _options(sid, wiring_confirmed=False), "wiring_unconfirmed"),
                ("missing_power", _options(sid, power_confirmed=False), "power_unconfirmed"),
                ("missing_config", _options(sid, configuration_confirmed=False), "configuration_unconfirmed"),
                ("missing_cal", _options(sid, calibration_confirmed=False), "calibration_unconfirmed"),
            ]
            self._assert_rejections(store, sid, cases)

            # 确认齐全时放行（手动停止后仍要求重连）。
            gate, events, inst = self._make_gate(store, sid, grid)
            seen = []
            outcome = gate.explicit_continue(_options(sid), measure=lambda c: seen.append(c) or {"ok": True})
            self.assertTrue(outcome.measurement_started)
            self.assertTrue(any("reconnect" in item for item in events))

    def test_row2_communication_exception_requires_comm_recovery(self):
        run_id = "20261226T120020Z_comm"
        store = self._store(run_id)
        sid, grid = self._seed_task(store, run_id=run_id, stage="driver_mapping", kind=InterruptionKind.COMMUNICATION_ERROR)
        self._assert_rejections(
            store,
            sid,
            [
                ("comm_not_recovered", _options(sid, communication_recovered=False), "communication_not_recovered"),
                ("instrument_not_verified", _options(sid, instrument_connection_verified=False), "instrument_connection_unverified"),
            ],
        )
        gate, events, inst = self._make_gate(store, sid, grid)
        outcome = gate.explicit_continue(_options(sid), measure=lambda c: {"start": c.start})
        self.assertIsNotNone(outcome.measurement_result)

    def test_row3_crash_or_power_loss_never_assumes_unknown_device_state_safe(self):
        for run_id, time_known, reason_known in (
            ("20261226T120030Z_crashk", True, True),
            ("20261226T120031Z_crasht", False, False),
        ):
            store = self._store(run_id)
            sid, grid = self._seed_task(
                store,
                run_id=run_id,
                stage="amplifier",
                kind=InterruptionKind.ABNORMAL_EXIT,
                time_known=time_known,
                reason_known=reason_known,
            )
            doc = store.read_frozen_document(sid, FrozenDocumentKind.CONFIG)
            cal = store.read_frozen_document(sid, FrozenDocumentKind.CALIBRATION)
            report = ResumeSafetyGate(store=store, ownership=self.ownership).evaluate_matrix(
                _options(sid), summary=store.read_summary(sid), config_document=doc, calibration_document=cal
            )
            self.assertTrue(report.conditions[2].applicable, "崩溃/断电（含未知时间原因）行必须适用")
            self.assertEqual(report.conditions[2].category, CRASH_OR_POWER_LOSS)
            # 其它全给 True，仅设备实际安全状态未确认：必须拒绝（不把未知设备状态默认为安全）。
            self._assert_rejections(
                store,
                sid,
                [
                    ("device_safety_unconfirmed", _options(sid, device_actual_safety_confirmed=False), "device_safety_unconfirmed"),
                    ("power_unconfirmed", _options(sid, power_confirmed=False), "power_unconfirmed"),
                    ("instrument_unverified", _options(sid, instrument_connection_verified=False), "instrument_connection_unverified"),
                ],
            )

    def test_row4_protection_blocks_until_cause_cleared_then_rescans_trigger_first_power_new_round(self):
        run_id = "20261226T120040Z_prot"
        store = self._store(run_id)
        sid, grid = _seed_grid_sid(run_id, "amplifier")
        # 触发保护：频点 2.0 GHz，第 3 个功率点，轮次 1。
        trig_point = LogicalPointIdentity(
            stage_task_id=sid, measurement_type="amplifier", scan_round=1, frequency_ghz=2.0, power_dbm=-16.0
        )
        active_prot = ProtectionRecord(
            stage_task_id=sid,
            triggered=True,
            active=True,
            operator_cleared=False,
            trigger_reason="DUT input power exceeded limit",
            triggered_round=1,
            triggered_point=trig_point,
        )
        # 自定义种子：先提交频点 1.0 闭合轮、频点 2.0 部分点。
        grid = _grid(sid, "amplifier")
        cfg = json.dumps({"driver_mode": {"enabled": False}, "other_parameters": {"settle_delay_s": 0.0}}).encode()
        store.create_task(
            CreateResumeTaskRequest(
                identity=StageTaskIdentity.create(run_id, "amplifier"),
                grid=grid,
                created_at=CREATED_AT,
                frozen_documents=(FrozenDocument(stage_task_id=sid, kind=FrozenDocumentKind.CONFIG, schema_version="stage-config/1.0", body=cfg),),
            )
        )
        # 提交频点 1 闭合轮 1、频点 2 的 3 个功率点（保护触发于第 3 点）。
        from domain.resume.models import CompletionMarkers

        for idx, power in enumerate(grid.power_points_dbm):
            pt = CommittedPoint(
                point=LogicalPointIdentity(stage_task_id=sid, measurement_type="amplifier", scan_round=1, frequency_ghz=1.0, power_dbm=power),
                values={
                    "target_input_power_dbm": float(power),
                    "input_power_dut_dbm": float(power),
                    "output_power_dut_dbm": float(power) + 20.0,
                    "gain_db": 20.0,
                },
                valid=True, complete=True,
            )
            is_last = idx == len(grid.power_points_dbm) - 1
            markers = CompletionMarkers(stage_task_id=sid, scan_round=1, completed_frequencies=(1.0,) if is_last else ())
            rnd = ScanRound(
                stage_task_id=sid,
                scan_round=1,
                status=ScanRoundStatus.COMPLETED if is_last else ScanRoundStatus.IN_PROGRESS,
                started_at="2026-12-26T12:00:10Z",
                ended_at="2026-12-26T12:00:40Z" if is_last else None,
            )
            store.commit_point(sid, pt, markers=markers, scan_round=rnd)

        for idx, power in enumerate(grid.power_points_dbm[:3]):
            pt = CommittedPoint(
                point=LogicalPointIdentity(stage_task_id=sid, measurement_type="amplifier", scan_round=2, frequency_ghz=2.0, power_dbm=power),
                values={
                    "target_input_power_dbm": float(power),
                    "input_power_dut_dbm": float(power),
                    "output_power_dut_dbm": float(power) + 20.0,
                    "gain_db": 20.0,
                },
                valid=True, complete=True,
            )
            markers = CompletionMarkers(stage_task_id=sid, scan_round=2, completed_frequencies=(1.0,))
            rnd = ScanRound(
                stage_task_id=sid,
                scan_round=2,
                status=ScanRoundStatus.IN_PROGRESS,
                started_at="2026-12-26T12:02:00Z",
            )
            store.commit_point(sid, pt, markers=markers, scan_round=rnd)
        active_prot = replace(active_prot, triggered_round=2, triggered_point=replace(trig_point, scan_round=2))
        store.save_protection(sid, active_prot)
        self._close_attempt_direct(store, sid, kind=InterruptionKind.PROTECTION_TRIGGERED)
        summary = store.read_summary(sid)
        self.assertIs(summary.resume_state, ResumeLifecycleState.PROTECTION_BLOCKED)

        # ① 保护未清除：所有确认给齐也拒绝，仪器调用 0，存档不变。
        self._assert_rejections(
            store,
            sid,
            [
                ("protection_active", _options(sid, protection_cause_cleared=True), "protection_active"),
                ("cause_not_cleared_after_manual_clear", _options(sid, protection_cause_cleared=False), "protection_cause_not_cleared"),
            ],
        )

        # ② 操作者清除保护记录，但现场触发原因未确认排除 -> 仍拒绝。
        cleared_prot = ProtectionRecord(
            stage_task_id=sid,
            triggered=True,
            active=False,
            operator_cleared=True,
            trigger_reason="DUT input power exceeded limit",
            triggered_round=1,
            triggered_point=trig_point,
            cleared_at="2026-12-26T12:10:00Z",
        )
        store.save_protection(sid, cleared_prot)
        self._assert_rejections(
            store,
            sid,
            [("cause_still_not_cleared", _options(sid, protection_cause_cleared=False), "protection_cause_not_cleared")],
        )

        # ③ 原因已排除且安全门通过：从触发频点 2.0 GHz 首计划功率点、新轮次 > 1 重扫。
        detail_before = store.load_task(sid)
        gate, events, inst = self._make_gate(store, sid, grid)
        measured: list = []

        def measure(ctx):
            self.assertTrue(ctx.lease.held)
            self.assertIs(ctx.start.reason, ctx.start.reason)
            measured.append(ctx.start)
            return {"complete": True, "frequency": ctx.start.frequency_ghz}

        outcome = gate.explicit_continue(_options(sid), measure=measure)
        start = outcome.start_position
        self.assertEqual(measured, [start])
        self.assertEqual(start.reason, "protection_rescan")
        self.assertEqual(start.frequency_ghz, 2.0)
        self.assertEqual(start.power_dbm, grid.power_points_dbm[0])
        self.assertGreater(start.scan_round, 1)
        self.assertTrue(outcome.recovery.protection_rescan)
        self.assertEqual(outcome.recovery.safety_check_id, outcome.safety_check_id)
        self.assertEqual(outcome.recovery.attempt_id, outcome.attempt_id)
        # 旧触发轮点保留，不删除历史；新轮次存在恢复记录与对应尝试。
        after = store.load_task(sid)
        self.assertEqual(len(after.points), len(detail_before.points))
        self.assertEqual(len(after.recoveries), 1)
        self.assertTrue(after.recoveries[0].protection_rescan)

    def test_row5_config_change_requires_branch_and_restore_frozen_or_new_task(self):
        run_id = "20261226T120050Z_cfg"
        store = self._store(run_id)
        sid, grid = self._seed_task(store, run_id=run_id, kind=InterruptionKind.MANUAL_STOP)
        # 外部配置变化信号为 True，未选分支：拒绝，0 仪器调用。
        self._assert_rejections(
            store,
            sid,
            [
                ("no_branch_chosen", _options(sid, config_mismatch_observed=True, config_action=None), "configuration_change_branch_required"),
                ("config_not_confirmed", _options(sid, config_mismatch_observed=True, config_action=CONFIG_ACTION_RESTORE_FROZEN, configuration_confirmed=False), "configuration_unconfirmed"),
            ],
        )

        # 分支 (a)：恢复原冻结配置继续同一 stage_task_id，摘要不变，不新建任务。
        frozen_sha_before = store.read_summary(sid).frozen_config_sha256
        frozen_body_before = store.read_frozen_document(sid, FrozenDocumentKind.CONFIG).body
        tasks_before = [s.stage_task_id for s in store.list_tasks()]
        gate, events, inst = self._make_gate(store, sid, grid)
        captured = []
        outcome = gate.explicit_continue(
            _options(sid, config_mismatch_observed=True, config_action=CONFIG_ACTION_RESTORE_FROZEN),
            measure=lambda ctx: captured.append(ctx) or {"ok": True},
        )
        self.assertEqual(outcome.action, "continue")
        self.assertEqual(outcome.stage_task_id, sid)
        self.assertEqual(outcome.config_sha256, frozen_sha_before)
        self.assertEqual(captured[0].config_document.body, frozen_body_before)
        self.assertEqual(captured[0].run_config["test_frequencies"], json.loads(frozen_body_before.decode())["test_frequencies"])
        self.assertEqual([s.stage_task_id for s in store.list_tasks()], tasks_before)

        # 分支 (b)：restart_request 通过注入的 restart_service 在租约外执行，不进入旧租约。
        restart_calls = []
        new_sid = f"{OTHER_RUN_ID}:cable_loss"
        fake_new_detail = type("D", (), {"summary": type("S", (), {"stage_task_id": new_sid, "run_id": OTHER_RUN_ID, "frozen_config_sha256": "0" * 64})()})()

        class _RestartSpy:
            def restart_task(self, req):
                restart_calls.append(req)
                # 验证调用时未持有原容器会话租约（非重入守卫不会冲突）。
                assert not ownership.is_session_active(run_id)
                return fake_new_detail

        ownership = ResumeSessionOwnership(self.root)
        restart_service = _RestartSpy()
        gate_b = ResumeSafetyGate(
            store=store,
            ownership=ownership,
            restart_service=restart_service,
            sleep_fn=lambda s: None,
        )
        orig_detail_before = store.load_task(sid)
        orig_progress_before = store.read_progress(sid)
        replacement_req = _restart_request_for(sid, OTHER_RUN_ID, grid)
        outcome_b = gate_b.explicit_continue(
            _options(sid, config_mismatch_observed=True, config_action=CONFIG_ACTION_NEW_TASK, restart_request=replacement_req),
            measure=lambda ctx: (_ for _ in ()).throw(AssertionError("new_task branch must not start measurement on old task")),
        )
        self.assertEqual(outcome_b.action, CONFIG_ACTION_NEW_TASK)
        self.assertFalse(outcome_b.measurement_started)
        self.assertIsNone(outcome_b.lease_used)
        self.assertEqual(len(restart_calls), 1)
        self.assertIs(restart_calls[0], replacement_req)
        self.assertEqual(outcome_b.new_run_id, OTHER_RUN_ID)
        self.assertEqual(outcome_b.new_stage_task_id, new_sid)
        # 旧任务进度与摘要前后一致。
        self.assertEqual(store.load_task(sid).points, orig_detail_before.points)
        self.assertEqual(store.read_progress(sid), orig_progress_before)

        # 若在已持有租约内直接传 new_task，显式拒绝嵌套非重入管理守卫。
        with ownership.session(run_id, store) as lease:
            with self.assertRaises(ResumeSafetyGateError) as inner_err:
                gate_b.continue_with_lease(
                    lease,
                    _options(sid, config_mismatch_observed=True, config_action=CONFIG_ACTION_NEW_TASK, restart_request=replacement_req),
                    measure=lambda ctx: {},
                )
            self.assertEqual(inner_err.exception.reason_code, "configuration_change_requires_new_task")
            self.assertTrue(lease.held)
        self.assertEqual(len(restart_calls), 1)

    def test_row6_calibration_change_uses_task_copy_original_bytes_even_if_source_modified_moved_or_deleted(self):
        run_id = "20261226T120060Z_cal"
        store = self._store(run_id)
        source_file = self.root / "source_cal.json"
        original_bytes = b'{"cable_losses": {"1.0": 2.25, "2.0": 3.5}, "serial": "ORIG-CAL-001"}'
        source_file.write_bytes(original_bytes)
        sid, grid = self._seed_task(
            store, run_id=run_id, cal_body=original_bytes, cal_source_path=str(source_file)
        )
        # 任务开始后原校准来源被修改；随后移动，再删除。
        source_file.write_bytes(b'{"cable_losses": {"1.0": 99.9}}')

        self._assert_rejections(
            store,
            sid,
            [("cal_not_confirmed", _options(sid, calibration_confirmed=False, calibration_source_changed=True), "calibration_unconfirmed")],
        )
        seen_bodies = []
        gate, _, _ = self._make_gate(store, sid, grid)

        def run_and_capture(**kw):
            outcome = gate.explicit_continue(
                _options(sid, calibration_source_changed=True, **kw),
                measure=lambda ctx: seen_bodies.append((ctx.calibration_body, ctx.calibration_sha256)) or {"ok": True},
            )
            return outcome

        run_and_capture()
        source_file.rename(self.root / "moved_cal.json")
        run_and_capture()
        (self.root / "moved_cal.json").unlink()
        run_and_capture()

        expected_sha = hashlib.sha256(original_bytes).hexdigest()
        self.assertEqual(len(seen_bodies), 3)
        for body, sha in seen_bodies:
            self.assertEqual(body, original_bytes)
            self.assertEqual(sha, expected_sha)

        # 负例：若库内任务副本正文本身与冻结引用摘要不一致（损坏/篡改），拒绝继续且 0 仪器。
        real_read = store.read_frozen_document

        def tampered_read(sid_arg, kind):
            doc = real_read(sid_arg, kind)
            if kind is FrozenDocumentKind.CALIBRATION:
                return FrozenDocument(
                    stage_task_id=doc.stage_task_id,
                    kind=doc.kind,
                    schema_version=doc.schema_version,
                    body=b'{"tampered": true}',
                    source_path=doc.source_path,
                )
            return doc

        store.read_frozen_document = tampered_read  # type: ignore[method-assign]
        before_attempts = len(store.load_task(sid).attempts)
        try:
            with self.assertRaises(ResumeSafetyGateError) as err:
                gate.explicit_continue(_options(sid), measure=lambda ctx: {})
            self.assertIn("frozen_calibration_digest_mismatch", err.exception.blocking_reasons)
            self.assertEqual(len(store.load_task(sid).attempts), before_attempts)
        finally:
            store.read_frozen_document = real_read  # type: ignore[method-assign]

    def test_row7_dut_or_wiring_change_requires_wiring_dut_and_original_data_applicability(self):
        run_id = "20261226T120070Z_wiring"
        store = self._store(run_id)
        sid, grid = self._seed_task(store, run_id=run_id)
        self._assert_rejections(
            store,
            sid,
            [
                ("wiring_unconfirmed", _options(sid, wiring_confirmed=False), "wiring_unconfirmed"),
                ("dut_unconfirmed", _options(sid, dut_confirmed=False), "dut_unconfirmed"),
                ("data_not_applicable", _options(sid, original_data_applicable=False), "original_data_applicability_unconfirmed"),
            ],
        )
        # 报告留存操作者确认记录，七类条件顺序固定。
        doc = store.read_frozen_document(sid, FrozenDocumentKind.CONFIG)
        cal = store.read_frozen_document(sid, FrozenDocumentKind.CALIBRATION)
        gate = ResumeSafetyGate(store=store, ownership=self.ownership)
        report = gate.evaluate_matrix(
            _options(sid, dut_confirmed=True, original_data_applicable=True, wiring_confirmed=True),
            summary=store.read_summary(sid),
            config_document=doc,
            calibration_document=cal,
            calibration_ref_sha256=cal.sha256,
            calibration_ref_size=len(cal.body),
        )
        self.assertEqual(tuple(c.category for c in report.conditions), MATRIX_CATEGORIES)
        self.assertTrue(report.passed)
        cd = report.confirmations_dict()
        self.assertTrue(cd["wiring_confirmed"] and cd["dut_confirmed"] and cd["original_data_applicable"])
        d = report.to_dict()
        self.assertTrue(d["passed"])
        self.assertEqual(d["operator_confirmations"]["dut_confirmed"], True)

    def test_matrix_categories_exact_seven_in_spec_order(self):
        self.assertEqual(len(MATRIX_CATEGORIES), 7)
        self.assertEqual(
            MATRIX_CATEGORIES,
            (
                MANUAL_OR_NORMAL_EXIT,
                INSTRUMENT_COMMUNICATION,
                CRASH_OR_POWER_LOSS,
                POWER_PROTECTION,
                CONFIGURATION_CHANGE,
                CALIBRATION_CHANGE,
                DUT_OR_WIRING_CHANGE,
            ),
        )


class StartupOrderAndLeaseContinuityTests(ResumeSafetyGateUnitTestCase):
    def test_safe_startup_order_and_never_resume_interrupted_rf_power(self):
        run_id = "20261226T120080Z_order"
        store = self._store(run_id)
        # 主功放，中断前最后提交功率 -14 dBm（高功率），验证安全起始功率为其以下的低值且不恢复中断前功率。
        sid, grid = self._seed_task(
            store,
            run_id=run_id,
            stage="amplifier",
            kind=InterruptionKind.MANUAL_STOP,
            run_config={"driver_mode": {"enabled": False}, "other_parameters": {"settle_delay_s": 0.0}},
            seed_points=False,
        )
        # 提交一个 -14 dBm 的最后点（在计划中最后一个功率点）。
        from domain.resume.models import CompletionMarkers

        last_power = grid.power_points_dbm[-1]
        pt = CommittedPoint(
            point=LogicalPointIdentity(stage_task_id=sid, measurement_type="amplifier", scan_round=1, frequency_ghz=1.0, power_dbm=last_power),
            values={"input_power_dut_dbm": last_power, "output_power_dut_dbm": last_power + 20.0, "gain_db": 20.0},
            valid=True, complete=True,
        )
        store.commit_point(sid, pt, markers=CompletionMarkers(stage_task_id=sid, scan_round=1), scan_round=ScanRound(stage_task_id=sid, scan_round=1, status=ScanRoundStatus.IN_PROGRESS, started_at=CREATED_AT))

        events: list[str] = self.shared_events
        probe_records: list[tuple[str, bool, int, object, object]] = []
        instrument = _FakeInstrument(events=events, label="inst")

        def probe(stage_name, info):
            lease = info["lease"]
            self.assertIs(lease, probe_records[0][3] if probe_records else lease)
            self.assertTrue(lease.held)
            self.assertTrue(info["held"])
            probe_records.append((stage_name, lease.held, id(lease), lease, info["guard"]))

        session = _FakeSession(instrument, events=events, label="sess")
        gate = ResumeSafetyGate(
            store=store,
            ownership=self.ownership,
            session_factory=lambda req: session,
            grid=grid,
            sleep_fn=lambda s: events.append(f"sleep:{s}"),
            stage_probe=probe,
        )

        def measure(ctx):
            events.append("measure:first_point")
            self.assertTrue(ctx.lease.held)
            # 进入测量循环前：start_attempt 和 RecoveryRecord 已持久化。
            detail = store.load_task(sid)
            self.assertIn(ctx.attempt.attempt_id, [a.attempt_id for a in detail.attempts])
            self.assertIn(ctx.recovery.attempt_id, [r.attempt_id for r in detail.recoveries])
            self.assertIn(ctx.attempt.attempt_id, {pair[0] for pair in ctx.lease._open_attempts.values()})
            # 返回部分进度（未闭合所有频点）：尝试在同一租约内先做安全清理再按 NORMAL_EXIT 收尾，不伪造手动停止/完成。
            return {"status": "partial", "complete": False}

        outcome = gate.explicit_continue(_options(sid), measure=measure)
        self.assertTrue(outcome.measurement_started)
        self.assertFalse(outcome.measurement_completed)
        self.assertIs(outcome.attempt_close_kind, InterruptionKind.NORMAL_EXIT)
        self.assertIs(store.load_task(sid).attempts[-1].interruption.kind, InterruptionKind.NORMAL_EXIT)

        # 显式继续从安全检查到测量开始 __enter__ 恰好 1 次、__exit__ 恰好 1 次，且退出在测量之后。
        self.assertEqual(self.ownership.enter_count, 1)
        self.assertEqual(self.ownership.exit_count, 1)
        self.assertEqual(len(self.ownership.lease_instances), 1)
        self.assertIs(outcome.lease_used, self.ownership.lease_instances[0])
        self.assertFalse(outcome.lease_used.held)
        self.assertEqual(probe_records[0][3], outcome.lease_used)
        guards = {item[4] for item in probe_records}
        self.assertEqual(len(guards), 1, "全程同一 OS 锁守卫对象，不释放重取")

        # 事件顺序：重连 -> set_power(安全低值) -> 统一主功放上电 -> sleep(等待稳定)
        # -> 登记尝试/恢复记录 -> 测量开始。__exit__ 最后。
        names = events
        i_reconnect = names.index("sess:reconnect")
        i_stage_power_off = names.index("sess:power_off_for_stage:amplifier")
        self.assertLess(i_reconnect, i_stage_power_off, "重连后、安全低功率前按阶段释放残留电源")
        set_power_indices = [idx for idx, item in enumerate(names) if item.startswith("inst:set_power:")]
        self.assertTrue(set_power_indices)
        i_set_safe = set_power_indices[0]
        i_power_on = names.index("inst:power_on_main_amplifier")
        i_sleep = next(idx for idx, item in enumerate(names) if item.startswith("sleep:"))
        i_measure = names.index("measure:first_point")
        i_exit = names.index("lease:__exit__")
        self.assertLess(i_stage_power_off, i_set_safe)
        self.assertLess(i_reconnect, i_set_safe)
        self.assertLess(i_set_safe, i_power_on)
        self.assertLess(i_power_on, i_sleep)
        self.assertLess(i_sleep, i_measure)
        self.assertLess(i_measure, i_exit)
        self.assertNotIn("inst:rf_output_on", names[:i_measure], "开测前不得先打开 RF")
        first_power_value = float(names[i_set_safe].split(":")[-1])
        self.assertEqual(first_power_value, -40.0)
        self.assertNotEqual(first_power_value, last_power)
        self.assertLess(first_power_value, last_power)

    def test_lock_free_precheck_bypass_negative_cases(self):
        run_id = "20261226T120090Z_bypass"
        store = self._store(run_id)
        sid, grid = self._seed_task(store, run_id=run_id)
        gate, events, instrument = self._make_gate(store, sid, grid)
        # 预先算好的“安全门通过报告”（只作预检缓存）不具备任何授权效力。
        doc = store.read_frozen_document(sid, FrozenDocumentKind.CONFIG)
        cal = store.read_frozen_document(sid, FrozenDocumentKind.CALIBRATION)
        cached_report = gate.evaluate_matrix(
            _options(sid), summary=store.read_summary(sid), config_document=doc, calibration_document=cal, calibration_ref_sha256=cal.sha256
        )
        self.assertTrue(cached_report.passed)
        attempts_before = len(store.load_task(sid).attempts)

        # 1) 把预先算好的通过报告/字典当 request 传入，拒绝。
        for bogus in (cached_report, cached_report.to_dict(), object()):
            with self.assertRaises(ResumeSafetyGateError):
                gate.continue_with_lease(None, bogus, measure=lambda ctx: {})  # type: ignore[arg-type]
        self.assertEqual(instrument.calls, [])

        # 2) 已退出的 lease（曾用于产生预检结果）。
        exited_lease = None
        with self.ownership.session(run_id, store) as lease:
            exited_lease = lease
        self.assertFalse(exited_lease.held)
        with self.assertRaises(ResumeOwnershipError):
            gate.continue_with_lease(exited_lease, _options(sid), measure=lambda ctx: {})
        self.assertEqual(instrument.calls, [])

        # 3) 传入 None 直接给 continue_with_lease：拒绝。
        with self.assertRaises(ResumeOwnershipError):
            gate.continue_with_lease(None, _options(sid), measure=lambda ctx: {})

        # 4) 另一 run_id 的活跃 lease。
        other_run = "20261226T120091Z_other"
        other_store = self._store(other_run)
        other_sid, other_grid = self._seed_task(other_store, run_id=other_run)
        gate_other, _, other_inst = self._make_gate(other_store, other_sid, other_grid)
        with self.ownership.session(other_run, other_store) as other_lease:
            with self.assertRaises(ResumeManagementError) as mismatch_err:
                gate_other.continue_with_lease(other_lease, _options(sid), measure=lambda ctx: {})
            self.assertEqual(mismatch_err.exception.reason_code, "stage_mismatch")
            self.assertTrue(other_lease.held)
        self.assertEqual(other_inst.calls, [])
        self.assertEqual(instrument.calls, [])
        self.assertEqual(len(store.load_task(sid).attempts), attempts_before)

    def test_stage_mismatch_target_from_other_container_lease_rejected_even_with_matching_request_id(self):
        # run_id A 的租约 + run_id B 的 stage_task_id：_require_live_lease 按 run_id 拒绝。
        run_a = "20261226T120092Z_runA"
        store_a = self._store(run_a)
        sid_a, grid_a = self._seed_task(store_a, run_id=run_a)
        gate_a, _, inst_a = self._make_gate(store_a, sid_a, grid_a)
        with self.ownership.session(run_a, store_a) as lease_a:
            with self.assertRaises(ResumeManagementError) as err:
                gate_a.continue_with_lease(lease_a, _options(f"{OTHER_RUN_ID}:cable_loss"), measure=lambda ctx: {})
            self.assertEqual(err.exception.reason_code, "stage_mismatch")
        self.assertEqual(inst_a.calls, [])


class StartupFailureCleanupTests(ResumeSafetyGateUnitTestCase):
    def test_power_on_failure_never_enters_scan_cleans_and_closes_attempt_with_not_started_text(self):
        run_id = "20261226T120100Z_failon"
        store = self._store(run_id)
        sid, grid = self._seed_task(store, run_id=run_id, stage="amplifier", kind=InterruptionKind.MANUAL_STOP)
        events: list[str] = self.shared_events

        class _FailingInstrument(_FakeInstrument):
            def power_on_main_amplifier(self, *, check_cancelled=None):
                self.events.append("inst:power_on_failed_attempt")
                raise RuntimeError("power rail overcurrent")

        inst = _FailingInstrument(events=events)
        cleanup = _FakeCleanup(inst, events=events)
        session = _FakeSession(inst, cleanup=cleanup)

        gate = ResumeSafetyGate(
            store=store,
            ownership=self.ownership,
            session_factory=lambda req: session,
            grid=grid,
            sleep_fn=lambda s: events.append(f"sleep:{s}"),
        )
        before_attempts = len(store.load_task(sid).attempts)
        measured: list = []
        with self.assertRaises(ResumeStartupFailureError) as ctx:
            gate.explicit_continue(
                _options(sid),
                measure=lambda c: measured.append(c),
            )
        error = ctx.exception
        self.assertIn("未开测", str(error))
        self.assertEqual(error.reason_code, "resume_startup_failed")
        self.assertEqual(measured, [], "上电失败不得进入测量循环")
        self.assertEqual(len(cleanup.calls), 1, "启动失败必须执行一次安全清理")
        self.assertTrue(cleanup.calls[0]["release_resources"])
        self.assertIn("cleanup:power_off", events)
        self.assertIn("cleanup:release_resources", events)
        # 清理先于租约退出。
        self.assertLess(events.index("cleanup:power_off"), events.index("lease:__exit__"))
        self.assertIsInstance(error.__cause__, RuntimeError)

        detail = store.load_task(sid)
        self.assertEqual(len(detail.attempts), before_attempts, "上电失败未开测，不应留下伪造 ACTIVE 尝试")
        self.assertFalse(any(a.outcome is AttemptOutcome.ACTIVE for a in detail.attempts))
        self.assertFalse(self.ownership.is_session_active(run_id))

    def test_startup_failure_after_attempt_registration_closes_attempt_and_cleanup_error_secondary(self):
        run_id = "20261226T120101Z_failrec"
        store = self._store(run_id)
        sid, grid = self._seed_task(store, run_id=run_id, stage="amplifier", kind=InterruptionKind.MANUAL_STOP)
        events: list[str] = self.shared_events
        inst = _FakeInstrument(events=events)
        failing_cleanup = _FakeCleanup(inst, events=events, fail=True)

        # 令 save_recovery 失败（发生在 start_attempt 之后、测量循环之前）。
        real_save_recovery = store.save_recovery

        def failing_save_recovery(sid_arg, rec):
            raise __import__("application.ports.resume_store", fromlist=["ResumeStoreError"]).ResumeStoreError(
                "disk full while saving recovery", stage_task_id=sid_arg, operation="save_recovery"
            )

        store.save_recovery = failing_save_recovery  # type: ignore[method-assign]
        session = _FakeSession(inst, cleanup=failing_cleanup)
        gate = ResumeSafetyGate(
            store=store, ownership=self.ownership, session_factory=lambda req: session, grid=grid, sleep_fn=lambda s: None
        )
        try:
            with self.assertRaises(ResumeStartupFailureError) as ctx:
                gate.explicit_continue(_options(sid), measure=lambda c: (_ for _ in ()).throw(AssertionError("must not measure")))
        finally:
            store.save_recovery = real_save_recovery  # type: ignore[method-assign]

        error = ctx.exception
        self.assertIn("未开测", str(error))
        # 清理错误附加为次级事实，不掩盖主异常。
        self.assertIsInstance(getattr(error, "cleanup_error", None), SafetyCleanupError)
        self.assertTrue(any("secondary-power" in n for n in getattr(error, "__notes__", ())))

        detail = store.load_task(sid)
        new_attempts = detail.attempts[-1]
        self.assertIsNot(new_attempts.outcome, AttemptOutcome.ACTIVE)
        self.assertIsNotNone(new_attempts.ended_at)

    def test_lease_exit_after_successful_measurement_leaves_no_forged_active_attempt(self):
        run_id = "20261226T120102Z_clean"
        store = self._store(run_id)
        sid, grid = self._seed_task(store, run_id=run_id, kind=InterruptionKind.MANUAL_STOP)
        gate, _, _ = self._make_gate(store, sid, grid)
        outcome = gate.explicit_continue(_options(sid), measure=lambda ctx: {"ok": True})
        self.assertTrue(outcome.measurement_started)
        detail = store.load_task(sid)
        self.assertFalse(any(a.outcome is AttemptOutcome.ACTIVE for a in detail.attempts))
        self.assertEqual(detail.attempts[-1].outcome, AttemptOutcome.STOPPED)
        # 普通回调正常返回但未自行关尝试：收尾为真实 NORMAL_EXIT，绝不伪造 MANUAL_STOP。
        self.assertIs(outcome.attempt_close_kind, InterruptionKind.NORMAL_EXIT)
        self.assertIsNotNone(detail.attempts[-1].interruption)
        self.assertIs(detail.attempts[-1].interruption.kind, InterruptionKind.NORMAL_EXIT)
        self.assertFalse(detail.attempts[-1].interruption.abnormal)
        self.assertIs(store.read_summary(sid).last_interruption.kind, InterruptionKind.NORMAL_EXIT)

    def test_measure_entry_failure_after_power_on_cleans_rf_power_connection_and_marks_not_started(self):
        from unittest.mock import patch

        run_id = "20261226T120103Z_entryfail"
        store = self._store(run_id)
        sid, grid = self._seed_task(
            store,
            run_id=run_id,
            stage="amplifier",
            kind=InterruptionKind.MANUAL_STOP,
            run_config={
                "test_frequencies": [1.0, 2.0, 3.0, 4.0],
                "driver_mode": {"enabled": True},
                "other_parameters": {"settle_delay_s": 0.0},
            },
        )
        from instrument.flow.cleanup import SafetyCleanupAdapter

        events = self.shared_events
        inst = _FakeInstrument(events=events)
        adapter = SafetyCleanupAdapter(inst)

        class _RecordingCleanup:
            def __init__(self):
                self.calls: list[dict] = []

            def cleanup(self, *, power_cleanup=None, release_resources=True):
                self.calls.append(
                    {"power_cleanup": power_cleanup, "release_resources": release_resources}
                )
                return adapter.cleanup(
                    power_cleanup=power_cleanup, release_resources=release_resources
                )

        cleanup = _RecordingCleanup()
        session = _FakeSession(inst, cleanup=cleanup, events=events)
        probes: list[str] = []

        def probe(name, info):
            probes.append(name)
            if name == "recovery_saved":
                # 在尝试已登记后把 close_attempt 包一层记录调用位置，验证关门发生在租约退出前。
                lease = info["lease"]
                orig_close = lease.close_attempt

                def tracked_close(sid_arg, **kw):
                    events.append(f"close_attempt:{kw.get('kind')}")
                    res = orig_close(sid_arg, **kw)
                    events.append("close_attempt:done")
                    return res

                lease.close_attempt = tracked_close
            if name == "measurement_begin":
                events.append("probe:measurement_begin")

        gate = ResumeSafetyGate(
            store=store,
            ownership=self.ownership,
            session_factory=lambda req: session,
            grid=grid,
            sleep_fn=lambda s: events.append(f"sleep:{s}"),
            stage_probe=probe,
        )
        measured_contexts = []

        def failing_entry(ctx):
            measured_contexts.append(ctx)
            events.append("measure:entry_called")
            self.assertFalse(ctx.measurement_started, "进入回调时尚未开测，门不得提前置 True")
            raise ValueError("entry validation boom before scan")

        with self.assertRaises(ResumeStartupFailureError) as caught:
            gate.explicit_continue(_options(sid), measure=failing_entry)
        error = caught.exception
        self.assertIn("未开测", str(error))
        self.assertEqual(error.reason_code, "resume_startup_failed")
        self.assertFalse(error.measurement_started)
        self.assertIsInstance(error.__cause__, ValueError)
        self.assertEqual(str(error.__cause__), "entry validation boom before scan")
        self.assertEqual(len(measured_contexts), 1)
        self.assertNotIn("measurement_begin", probes, "未进入扫描循环不得发出 measurement_begin 探针")

        # 扫描与 RF 动作从未发生；上电序列确实执行过（在 start_attempt 之前）。
        inst_names = [c[0] for c in inst.calls]
        self.assertIn("power_on_main_amplifier", inst_names)
        self.assertNotIn("rf_output_on", inst_names)
        self.assertNotIn("measure_power_with_average", inst_names)
        self.assertNotIn("set_frequency", inst_names)

        # 同一持有租约内 RF→电源→连接清理先于尝试关闭与租约退出。
        self.assertEqual(len(cleanup.calls), 1)
        self.assertTrue(cleanup.calls[0]["release_resources"])
        i_power_on = events.index("inst:power_on_main_amplifier")
        i_close_attempt_done = events.index("close_attempt:done")
        i_lease_exit = events.index("lease:__exit__")
        i_rf_off_ev = events.index("inst:rf_output_off", i_power_on)
        i_power_off_ev = events.index("inst:power_off_main_amplifier", i_rf_off_ev)
        i_close_all_ev = events.index("close_all", i_power_off_ev)
        self.assertTrue(
            i_power_on < i_rf_off_ev < i_power_off_ev < i_close_all_ev < i_close_attempt_done < i_lease_exit
        )
        self.assertEqual(inst_names.count("rf_output_off"), 1)

        # 尝试按原异常类型收尾（ValueError -> ABNORMAL_EXIT），无 ACTIVE 遗留。
        detail = store.load_task(sid)
        self.assertEqual(len(detail.attempts), 2)
        new_attempt = detail.attempts[-1]
        self.assertEqual(new_attempt.attempt_id, error.attempt_id)
        self.assertIs(new_attempt.outcome, AttemptOutcome.INTERRUPTED)
        self.assertIsNotNone(new_attempt.ended_at)
        self.assertIsNotNone(new_attempt.interruption)
        self.assertIs(new_attempt.interruption.kind, InterruptionKind.ABNORMAL_EXIT)
        self.assertFalse(self.ownership.is_session_active(run_id))

    def test_measure_entry_failure_cleanup_error_is_secondary_and_attempt_closed(self):
        from instrument.flow.cleanup import SafetyCleanupAdapter

        # 真实 SafetyCleanupAdapter，但端口 rf_output_off 抛错，产生 SafetyCleanupError 并跳过 close_all。
        # 线损启动本身会调用 rf_output_off（③），因此用主功放隔离“清理阶段 RF 关闭失败”。
        events = self.shared_events
        inst = _FakeInstrument(events=events)

        def failing_rf_off():
            inst._rec("rf_output_off")
            raise RuntimeError("rf contactor stuck")

        inst.rf_output_off = failing_rf_off  # type: ignore[method-assign]
        session = _FakeSession(inst, cleanup=SafetyCleanupAdapter(inst), events=events)
        run_id2 = "20261226T120104Z_entrycl2"
        store2 = self._store(run_id2)
        sid2, grid2 = self._seed_task(store2, run_id=run_id2, stage="amplifier", kind=InterruptionKind.MANUAL_STOP)
        gate2 = ResumeSafetyGate(
            store=store2,
            ownership=self.ownership,
            session_factory=lambda req: session,
            grid=grid2,
            sleep_fn=lambda s: None,
        )
        with self.assertRaises(ResumeStartupFailureError) as caught:
            gate2.explicit_continue(_options(sid2), measure=lambda ctx: (_ for _ in ()).throw(RuntimeError("ctor boom")))
        error = caught.exception
        self.assertIn("未开测", str(error))
        self.assertIsInstance(error.__cause__, RuntimeError)
        self.assertEqual(str(error.__cause__), "ctor boom")
        self.assertIsInstance(getattr(error, "cleanup_error", None), SafetyCleanupError)
        self.assertTrue(any("启动失败后安全清理" in note for note in getattr(error, "__notes__", ())))
        detail = store2.load_task(sid2)
        self.assertIsNot(detail.attempts[-1].outcome, AttemptOutcome.ACTIVE)
        self.assertIsNotNone(detail.attempts[-1].ended_at)
        self.assertFalse(self.ownership.is_session_active(run_id2))

    def test_use_case_entry_failure_before_scan_same_cleanup_and_not_started(self):
        from instrument.flow.cleanup import SafetyCleanupAdapter

        run_id = "20261226T120105Z_ucfail"
        store = self._store(run_id)
        sid, grid = self._seed_task(store, run_id=run_id, kind=InterruptionKind.MANUAL_STOP)
        events = self.shared_events
        inst = _FakeInstrument(events=events, read_value=-3.0)
        session = _FakeSession(inst, cleanup=SafetyCleanupAdapter(inst), events=events)
        probes: list[str] = []

        class _BrokenUseCase:
            inst_ctrl = inst

            def measure_all_frequencies(self, **kwargs):
                # 扫描循环开始前抛错（不触发端口任何 RF/采样方法）。
                events.append("uc:entry_called")
                raise RuntimeError("use case pre-scan init failure")

        gate = ResumeSafetyGate(
            store=store,
            ownership=self.ownership,
            session_factory=lambda req: session,
            grid=grid,
            sleep_fn=lambda s: None,
            stage_probe=lambda name, info: probes.append(name),
        )
        with self.assertRaises(ResumeStartupFailureError) as caught:
            gate.explicit_continue(_options(sid), use_case=_BrokenUseCase())
        error = caught.exception
        self.assertIn("未开测", str(error))
        self.assertEqual(error.reason_code, "resume_startup_failed")
        self.assertIn("uc:entry_called", events)
        self.assertIn("close_all", events)
        self.assertNotIn("inst:rf_output_on", events)
        self.assertNotIn("measurement_begin", probes)
        self.assertLess(events.index("close_all"), events.index("lease:__exit__"))
        detail = store.load_task(sid)
        self.assertFalse(any(a.outcome is AttemptOutcome.ACTIVE for a in detail.attempts))
        self.assertIsNotNone(detail.attempts[-1].ended_at)

    def test_post_scan_exception_keeps_original_error_and_classified_attempt(self):
        from application.errors import ProtocolError
        from instrument.flow.cleanup import SafetyCleanupAdapter

        run_id = "20261226T120106Z_postscan"
        store = self._store(run_id)
        sid, grid = self._seed_task(store, run_id=run_id, kind=InterruptionKind.MANUAL_STOP)
        events = self.shared_events
        inst = _FakeInstrument(events=events, read_value=-3.0)
        session = _FakeSession(inst, cleanup=SafetyCleanupAdapter(inst), events=events)
        probes: list[str] = []
        gate = ResumeSafetyGate(
            store=store,
            ownership=self.ownership,
            session_factory=lambda req: session,
            grid=grid,
            sleep_fn=lambda s: None,
            stage_probe=lambda name, info: probes.append(name),
        )

        def scan_then_fail(ctx):
            ctx.instrument.set_frequency(ctx.start.frequency_ghz)
            ctx.mark_measurement_started()
            ctx.instrument.rf_output_on()
            raise ProtocolError("mid-scan link drop")

        with self.assertRaises(ProtocolError) as caught:
            gate.explicit_continue(_options(sid), measure=scan_then_fail)
        self.assertIn("mid-scan link drop", str(caught.exception))
        self.assertNotIn("未开测", str(caught.exception))
        self.assertIn("measurement_begin", probes)
        detail = store.load_task(sid)
        self.assertIs(detail.attempts[-1].interruption.kind, InterruptionKind.COMMUNICATION_ERROR)
        self.assertFalse(any(a.outcome is AttemptOutcome.ACTIVE for a in detail.attempts))


class NonBlockingContractHardeningTests(ResumeSafetyGateUnitTestCase):
    """N1–N4：请求转换默认值、空转 reconnect 拒绝、租约凭证来源校验、起点不可外部伪造。"""

    def test_n1_to_explicit_continue_request_defaults_dut_and_data_unconfirmed(self):
        sid = f"{RUN_ID}:cable_loss"
        base = _safety_check_request(sid)
        converted = to_explicit_continue_request(base)
        self.assertIsInstance(converted, ExplicitContinueRequest)
        self.assertFalse(converted.dut_confirmed)
        self.assertFalse(converted.original_data_applicable)
        # 其余安全布尔项按原请求保留。
        for name in (
            "explicit_user_continue",
            "instrument_connection_verified",
            "wiring_confirmed",
            "power_confirmed",
            "configuration_confirmed",
            "calibration_confirmed",
            "communication_recovered",
            "protection_cause_cleared",
            "device_actual_safety_confirmed",
        ):
            self.assertTrue(getattr(converted, name), name)

    def test_n2_explicit_binding_without_reconnect_factory_rejected_before_attempt_and_scan(self):
        from instrument.flow.cleanup import SafetyCleanupAdapter

        run_id = "20261226T120120Z_nooprec"
        store = self._store(run_id)
        sid, grid = self._seed_task(store, run_id=run_id, kind=InterruptionKind.MANUAL_STOP)
        events = self.shared_events
        inst = _FakeInstrument(events=events, read_value=-3.0)
        binding = ReconnectableMeasurementSessionBinding(inst, SafetyCleanupAdapter(inst))
        gate = ResumeSafetyGate(
            store=store,
            ownership=self.ownership,
            grid=grid,
            sleep_fn=lambda s: None,
        )
        attempts_before = len(store.load_task(sid).attempts)
        with self.assertRaises(ResumeStartupFailureError) as caught:
            gate.explicit_continue(
                _options(sid),
                session=binding,
                measure=lambda ctx: (_ for _ in ()).throw(AssertionError("must not scan")),
            )
        self.assertIn("未开测", str(caught.exception))
        self.assertIsInstance(caught.exception.__cause__, ValueError)
        self.assertIn("reconnect", str(caught.exception.__cause__))
        self.assertNotIn("inst:rf_output_on", events)
        self.assertNotIn("inst:measure_power_with_average", events)
        self.assertNotIn("inst:power_on_main_amplifier", events)
        self.assertNotIn("inst:set_frequency", events)
        self.assertIn("close_all", events)
        self.assertEqual(len(store.load_task(sid).attempts), attempts_before)
        self.assertFalse(self.ownership.is_session_active(run_id))

    def test_n2_real_binding_with_reconnect_factory_reconnects_to_new_port(self):
        from instrument.flow.cleanup import SafetyCleanupAdapter

        run_id = "20261226T120123Z_realbindrec"
        store = self._store(run_id)
        sid, grid = self._seed_task(store, run_id=run_id, stage="amplifier", kind=InterruptionKind.MANUAL_STOP)
        events = self.shared_events
        old_port = _FakeInstrument(events=events, label="old", read_value=-3.0)
        new_port = _FakeInstrument(events=events, label="new", read_value=-3.0)
        binding = ReconnectableMeasurementSessionBinding(
            old_port,
            SafetyCleanupAdapter(old_port),
            reconnect_factory=lambda: new_port,
            cleanup_factory=SafetyCleanupAdapter,
        )
        gate = ResumeSafetyGate(
            store=store,
            ownership=self.ownership,
            grid=grid,
            sleep_fn=lambda s: None,
        )
        seen_ports: list = []

        def measure(ctx):
            seen_ports.append(ctx.instrument)
            ctx.instrument.rf_output_on()
            ctx.instrument.rf_output_off()
            return {"ok": True}

        outcome = gate.explicit_continue(_options(sid), session=binding, measure=measure)
        self.assertIs(seen_ports[0], new_port)
        self.assertIs(binding.instrument, new_port)
        old_names = [c[0] for c in old_port.calls]
        new_names = [c[0] for c in new_port.calls]
        self.assertNotIn("power_on_main_amplifier", old_names, "旧端口不得再被上电")
        self.assertIn("power_on_main_amplifier", new_names)
        self.assertIn("close_all", new_names)

    def test_n3_forged_lease_token_provenance_and_cached_report_rejected_with_zero_factory_calls(self):
        from types import SimpleNamespace

        run_id = "20261226T120121Z_forgedlease"
        store = self._store(run_id)
        sid, grid = self._seed_task(store, run_id=run_id, kind=InterruptionKind.MANUAL_STOP)
        factory_calls: list = []
        inst = _FakeInstrument(events=self.shared_events)

        def factory(req):
            factory_calls.append(req)
            return _FakeSession(inst, events=self.shared_events)

        gate = ResumeSafetyGate(
            store=store,
            ownership=self.ownership,
            session_factory=factory,
            grid=grid,
            sleep_fn=lambda s: None,
        )
        forged_token = SimpleNamespace(
            run_id=run_id,
            store=store,
            active=True,
            lease_ref=None,
            owner_thread_id=threading.get_ident(),
            held_check=lambda: True,
        )
        fake_lease = SimpleNamespace(
            held=True,
            run_id=run_id,
            store=store,
            _lease_token=forged_token,
            start_attempt=lambda *a, **kw: None,
        )
        forged_token.lease_ref = fake_lease
        for invoke in (
            lambda: gate.continue_with_lease(
                fake_lease, _options(sid), measure=lambda ctx: {"ok": True}
            ),
            lambda: gate.explicit_continue(
                _options(sid), lease=fake_lease, measure=lambda ctx: {"ok": True}
            ),
        ):
            with self.assertRaises(ResumeOwnershipError):
                invoke()

        # 真实持有租约中，把 evaluate_matrix 的通过报告或字典冒充请求传入同样拒绝。
        with self.ownership.session(run_id, store) as lease:
            doc = store.read_frozen_document(sid, FrozenDocumentKind.CONFIG)
            cal = store.read_frozen_document(sid, FrozenDocumentKind.CALIBRATION)
            cached = gate.evaluate_matrix(
                _options(sid),
                summary=store.read_summary(sid),
                config_document=doc,
                calibration_document=cal,
                calibration_ref_sha256=cal.sha256,
            )
            self.assertTrue(cached.passed)
            for bogus in (cached, cached.to_dict()):
                with self.assertRaises(ResumeSafetyGateError):
                    gate.continue_with_lease(
                        lease, bogus, measure=lambda ctx: {"ok": True}  # type: ignore[arg-type]
                    )
            with self.assertRaises(ResumeOwnershipError):
                gate.explicit_continue(
                    _options(sid),
                    lease=fake_lease,
                    measure=lambda ctx: {"ok": True},
                )
            self.assertTrue(lease.held)
        self.assertEqual(factory_calls, [])
        self.assertEqual(inst.calls, [])
        self.assertFalse(any(a.outcome is AttemptOutcome.ACTIVE for a in store.load_task(sid).attempts))

    def test_n4_external_resume_start_ignored_and_recovery_uses_lease_derived_position(self):
        from domain.resume.models import ResumeStartPosition

        run_id = "20261226T120122Z_startalign"
        store = self._store(run_id)
        sid, grid = self._seed_task(
            store, run_id=run_id, stage="driver_mapping", kind=InterruptionKind.COMMUNICATION_ERROR
        )
        forged = ResumeStartPosition(
            stage_task_id=sid,
            stage="driver_mapping",
            scan_round=99,
            path=None,
            frequency_ghz=99.0,
            power_dbm=None,
            target_input_dbm=grid.target_inputs_dbm[-1],
            reason="forged_external_position",
        )
        gate, events, instrument = self._make_gate(store, sid, grid)
        seen_starts: list = []

        def capture(ctx):
            seen_starts.append(ctx.start)
            return {"ok": True}

        outcome = gate.explicit_continue(_options(sid), resume_start=forged, measure=capture)
        self.assertNotEqual(outcome.start_position, forged)
        self.assertEqual(seen_starts, [outcome.start_position])
        self.assertNotEqual(outcome.start_position.scan_round, forged.scan_round)
        self.assertEqual(outcome.start_position.frequency_ghz, grid.frequencies[0])
        self.assertEqual(outcome.start_position.target_input_dbm, grid.target_inputs_dbm[0])
        self.assertEqual(outcome.start_position.reason, "unfinished_frequency_group")
        detail = store.load_task(sid)
        self.assertEqual(len(detail.recoveries), 1)
        self.assertEqual(detail.recoveries[0].start_position, outcome.start_position)


class SameLeaseUseCaseHandshakeTests(ResumeSafetyGateUnitTestCase):
    def test_default_use_case_path_does_not_duplicate_attempt_or_recovery(self):
        from tests.contract_doubles import RecordingStageRecorder
        from tests.fakes import safety_cleanup_for
        from application.dto import CableLossMeasurementRequest
        from application.measurements import CableLossUseCase

        run_id = "20261226T120110Z_uc"
        store = self._store(run_id)
        sid, grid = self._seed_task(store, run_id=run_id, kind=InterruptionKind.MANUAL_STOP, seed_points=False)
        # 路径 1 前 1 个频点已提交。
        self._commit_some_points(store, sid, "cable_loss", grid, count=1)

        from instrument.flow.cleanup import SafetyCleanupAdapter

        self.shared_events.clear()
        events: list[str] = self.shared_events
        inst = _FakeInstrument(events=events, label="inst", read_value=-3.5)
        session = _FakeSession(inst, cleanup=SafetyCleanupAdapter(inst), events=events)
        gate = ResumeSafetyGate(
            store=store,
            ownership=self.ownership,
            session_factory=lambda req: session,
            grid=grid,
            sleep_fn=lambda s: None,
        )

        def build_uc(ctx):
            req = CableLossMeasurementRequest(
                configuration={"test_frequencies": list(grid.frequencies), "driver_enabled": False, "attenuator": {"type": "10dB"}},
                context=type("Ctx", (), {"run_id": run_id})(),
                run_directory=self.root,
                measurement_port=ctx.instrument,
                stage_recorder=RecordingStageRecorder(run_id),
                safety_cleanup=safety_cleanup_for(ctx.instrument),
                result_repository=None,
                stage_result_repository=None,
                safety_options={"owns_measurement_port": False},
            )
            # 线损 UseCase 要求 result_repository 与 stage_result_repository 非 None（构造期校验）。
            from tests.fakes import safety_cleanup_for as _sc
            req = CableLossMeasurementRequest(
                configuration={"test_frequencies": list(grid.frequencies), "driver_enabled": False, "attenuator": {"type": "10dB"}},
                context=type("Ctx", (), {"run_id": run_id})(),
                run_directory=self.root,
                measurement_port=ctx.instrument,
                stage_recorder=RecordingStageRecorder(run_id),
                safety_cleanup=_sc(ctx.instrument),
                result_repository=_MemoryResultRepo(),
                stage_result_repository=_MemoryStageRepo(),
                safety_options={"owns_measurement_port": False},
            )
            uc = CableLossUseCase(
                req,
                sleep_fn=lambda s: None,
                resume_store=store,
                stage_task_id=sid,
                grid=grid,
                lease=ctx.lease,
            )
            return uc

        holder: dict = {}

        def measure(ctx):
            uc = build_uc(ctx)
            holder["uc"] = uc
            r1 = uc.measure_all_frequencies(confirmed_path=ctx.start.path)
            return r1

        outcome = gate.explicit_continue(_options(sid), measure=measure)
        detail = store.load_task(sid)
        # 本次恢复只产生 1 个新尝试（不含历史 1 个）与 1 条 RecoveryRecord。
        self.assertEqual(len(detail.attempts), 2)
        self.assertEqual(len(detail.recoveries), 1)
        self.assertEqual(detail.recoveries[0].attempt_id, outcome.attempt_id)
        self.assertEqual(detail.recoveries[0].start_position, outcome.start_position)
        self.assertFalse(any(a.outcome is AttemptOutcome.ACTIVE for a in detail.attempts))

        # 阻断 2 判据：路径 1 补齐后停在 waiting，门必须如实返回 waiting，
        # 不得伪造 MANUAL_STOP，必须在租约内先做安全清理（RF→连接资源）再按 NORMAL_EXIT 关尝试。
        self.assertEqual(outcome.measurement_result.status.value, "waiting_for_continue")
        self.assertFalse(outcome.measurement_completed)
        self.assertIs(outcome.attempt_close_kind, InterruptionKind.NORMAL_EXIT)
        self.assertIsNone(outcome.cleanup_error)
        self.assertIsNotNone(outcome.cleanup_record)
        self.assertTrue(outcome.cleanup_record.succeeded)

        last_attempt = detail.attempts[-1]
        self.assertEqual(last_attempt.attempt_id, outcome.attempt_id)
        self.assertIs(last_attempt.outcome, AttemptOutcome.STOPPED)
        self.assertIsNotNone(last_attempt.ended_at)
        self.assertIsNotNone(last_attempt.interruption)
        self.assertIsNot(last_attempt.interruption.kind, InterruptionKind.MANUAL_STOP)
        self.assertIs(last_attempt.interruption.kind, InterruptionKind.NORMAL_EXIT)
        self.assertFalse(last_attempt.interruption.abnormal)

        summary = store.read_summary(sid)
        self.assertIsNotNone(summary.last_interruption)
        self.assertIsNot(summary.last_interruption.kind, InterruptionKind.MANUAL_STOP)
        self.assertIs(summary.last_interruption.kind, InterruptionKind.NORMAL_EXIT)
        self.assertIs(summary.resume_state, ResumeLifecycleState.STOPPED)
        from domain.resume.models import TaskDeliveryStatus

        self.assertIs(summary.delivery_status, TaskDeliveryStatus.MEASURING)

        # 真实端口清理事件（rf_output_off -> close_all）发生在测量之后、租约退出之前。
        measure_indices = [i for i, item in enumerate(events) if item == "inst:measure_power_with_average"]
        self.assertEqual(len(measure_indices), 3, "路径 1 剩余 3 个频点各测 1 次，路径 2 未测")
        close_idx = events.index("close_all")
        rf_off_cleanup_idx = max(i for i, item in enumerate(events) if item == "inst:rf_output_off" and i < close_idx)
        lease_exit_idx = events.index("lease:__exit__")
        self.assertLess(max(measure_indices), rf_off_cleanup_idx)
        self.assertLess(rf_off_cleanup_idx, close_idx)
        self.assertLess(close_idx, lease_exit_idx)
        self.assertLess(
            events.index("inst:power_on_main_amplifier")
            if "inst:power_on_main_amplifier" in events else max(measure_indices),
            close_idx,
        )

        # 路径 2 未被测量或提交点。
        points = store.load_task(sid).points
        path2_points = [p for p in points if p.point.path == "path2"]
        self.assertEqual(path2_points, [])
        path1_points = [p for p in points if p.point.path == "path1" and p.is_valid_measured_point]
        self.assertEqual(len(path1_points), len(grid.frequencies))

    def test_cable_loss_explicit_path2_confirmation_bridges_in_same_lease_and_attempt(self):
        from instrument.flow.cleanup import SafetyCleanupAdapter
        from application.resume.safety_gate import run_cable_loss_resume
        from tests.contract_doubles import RecordingStageRecorder
        from tests.fakes import safety_cleanup_for
        from application.dto import CableLossMeasurementRequest
        from application.measurements import CableLossUseCase

        run_id = "20261226T120111Z_bridge"
        store = self._store(run_id)
        sid, grid = self._seed_task(store, run_id=run_id, kind=InterruptionKind.MANUAL_STOP, seed_points=False)
        self._commit_some_points(store, sid, "cable_loss", grid, count=1)

        events: list[str] = []
        inst = _FakeInstrument(events=events, label="inst", read_value=-3.5)
        session = _FakeSession(inst, cleanup=SafetyCleanupAdapter(inst), events=events)
        gate = ResumeSafetyGate(
            store=store,
            ownership=self.ownership,
            session_factory=lambda req: session,
            grid=grid,
            sleep_fn=lambda s: None,
        )
        class _RecordingStageRepo(_MemoryStageRepo):
            def __init__(self):
                self.saved = []

            def save(self, stage, formal):
                self.saved.append((stage, formal))
                return super().save(stage, formal)

        stage_repo = _RecordingStageRepo()
        result_repo = _MemoryResultRepo()
        recorder = RecordingStageRecorder(run_id)

        def measure(ctx):
            req = CableLossMeasurementRequest(
                configuration={"test_frequencies": list(grid.frequencies), "driver_enabled": False, "attenuator": {"type": "10dB"}},
                context=type("Ctx", (), {"run_id": run_id})(),
                run_directory=self.root,
                measurement_port=ctx.instrument,
                stage_recorder=recorder,
                safety_cleanup=safety_cleanup_for(ctx.instrument),
                result_repository=result_repo,
                stage_result_repository=stage_repo,
                safety_options={"owns_measurement_port": False},
            )
            uc = CableLossUseCase(
                req,
                sleep_fn=lambda s: None,
                resume_store=store,
                stage_task_id=sid,
                grid=grid,
                lease=ctx.lease,
            )
            return run_cable_loss_resume(uc, ctx)

        outcome = gate.explicit_continue(_options(sid, path2_confirmed=True), measure=measure)
        detail = store.load_task(sid)
        self.assertTrue(outcome.measurement_started)
        self.assertTrue(outcome.measurement_completed)
        self.assertEqual(outcome.measurement_result.status.value, "completed")
        self.assertIsNone(outcome.attempt_close_kind)
        self.assertEqual(len(detail.attempts), 2)
        self.assertEqual(len(detail.recoveries), 1)
        last_attempt = detail.attempts[-1]
        self.assertEqual(last_attempt.attempt_id, outcome.attempt_id)
        self.assertIs(last_attempt.outcome, AttemptOutcome.COMPLETED)
        self.assertIsNone(last_attempt.interruption)
        self.assertIs(store.read_summary(sid).resume_state, ResumeLifecycleState.MEASUREMENT_COMPLETE)
        self.assertEqual(len(stage_repo.saved), 1)
        self.assertEqual(len(recorder.completed), 1)

        # 同一租约内先补路径 1 剩余点，再测路径 2 全部点（顺序证明跨路径在同租约完成）。
        path2_committed_freqs = sorted(
            p.point.frequency_ghz for p in detail.points if p.point.path == "path2" and p.is_valid_measured_point
        )
        self.assertEqual(path2_committed_freqs, sorted(grid.frequencies))
        self.assertFalse(any(a.outcome is AttemptOutcome.ACTIVE for a in detail.attempts))


def _seed_grid_sid(run_id: str, stage: str) -> tuple[str, PlannedMeasurementGrid]:
    sid = f"{run_id}:{stage}"
    return sid, _grid(sid, stage)


class C2SafetyGateBoundaryRegressionTests(ResumeSafetyGateUnitTestCase):
    """C2：旧档缺失轮次状态起点对齐与服务共享公式，损坏/不一致断点 fail-closed。"""

    @staticmethod
    def _db_bytes(db_path: Path) -> dict[str, bytes]:
        result = {}
        for suffix in ("", "-wal"):
            candidate = Path(f"{db_path}{suffix}")
            if candidate.is_file() and candidate.stat().st_size > 0:
                result[candidate.name] = candidate.read_bytes()
        return result

    def _seed_driver_task(
        self, store: SqliteResumeStore, run_id: str
    ) -> tuple[str, PlannedMeasurementGrid]:
        return self._seed_task(
            store,
            run_id=run_id,
            stage="driver_mapping",
            kind=InterruptionKind.COMMUNICATION_ERROR,
            seed_points=False,
        )

    def _seed_driver_grid_task(
        self,
        store: SqliteResumeStore,
        run_id: str,
        *,
        kind: InterruptionKind = InterruptionKind.COMMUNICATION_ERROR,
        seed_points: bool = False,
        frequencies: tuple[float, ...] = (1.0, 2.0),
        targets: tuple[float, ...] = (-20.0, -10.0),
    ) -> tuple[str, PlannedMeasurementGrid]:
        sid = f"{run_id}:driver_mapping"
        grid = PlannedMeasurementGrid(
            stage_task_id=sid,
            stage="driver_mapping",
            frequencies=tuple(float(value) for value in frequencies),
            target_inputs_dbm=tuple(float(value) for value in targets),
        )
        self._seed_task(
            store,
            run_id=run_id,
            stage="driver_mapping",
            kind=kind,
            seed_points=seed_points,
            grid=grid,
        )
        return sid, grid

    def _commit_driver_round(
        self,
        store: SqliteResumeStore,
        sid: str,
        grid: PlannedMeasurementGrid,
        *,
        scan_round: int,
        frequencies: tuple[float, ...],
        close: bool = True,
    ) -> None:
        status = ScanRoundStatus.COMPLETED if close else ScanRoundStatus.IN_PROGRESS
        round_value = ScanRound(
            stage_task_id=sid,
            scan_round=scan_round,
            status=status,
            started_at="2026-12-26T12:00:10Z",
            ended_at="2026-12-26T12:00:30Z" if close else None,
        )
        commit_round = (
            ScanRound(
                stage_task_id=sid,
                scan_round=scan_round,
                status=ScanRoundStatus.IN_PROGRESS,
                started_at="2026-12-26T12:00:10Z",
                ended_at=None,
            )
            if close
            else round_value
        )
        markers = CompletionMarkers(
            stage_task_id=sid,
            scan_round=scan_round,
            completed_frequencies=tuple(float(f) for f in frequencies),
            completed_target_points=tuple(
                (float(frequency), float(target))
                for frequency in frequencies
                for target in grid.target_inputs_dbm
            ),
        )
        for frequency in frequencies:
            for target in grid.target_inputs_dbm:
                source = float(target) - 1.0
                store.commit_point(
                    sid,
                    CommittedPoint(
                        point=LogicalPointIdentity(
                            stage_task_id=sid,
                            measurement_type="driver_power_mapping",
                            scan_round=scan_round,
                            frequency_ghz=float(frequency),
                            kind=POINT_KIND_DRIVER_RAW,
                            source_power_dbm=source,
                        ),
                        values={
                            "source_power_dbm": source,
                            "driver_output_power_dbm": float(target),
                            "gain_db": float(target) - source,
                            "analyzer_raw_dbm": float(target) - 10.0,
                        },
                        valid=True,
                        complete=True,
                    ),
                    markers=markers,
                    scan_round=commit_round,
                )
                store.commit_point(
                    sid,
                    CommittedPoint(
                        point=LogicalPointIdentity(
                            stage_task_id=sid,
                            measurement_type="driver_power_mapping",
                            scan_round=scan_round,
                            frequency_ghz=float(frequency),
                            target_input_dbm=float(target),
                            kind=POINT_KIND_TARGET,
                        ),
                        values={
                            "target_input_power_dbm": float(target),
                            "source_power_dbm": source,
                            "driver_output_power_dbm": float(target),
                            "gain_db": float(target) - source,
                        },
                        valid=True,
                        complete=True,
                    ),
                    markers=markers,
                    scan_round=commit_round,
                )
        if close:
            store.save_scan_round(sid, round_value)

    def _save_cleared_driver_protection(
        self,
        store: SqliteResumeStore,
        sid: str,
        grid: PlannedMeasurementGrid,
        *,
        frequency: float,
        triggered_round: int,
        point_scan_round: int | None = None,
    ) -> None:
        point = LogicalPointIdentity(
            stage_task_id=sid,
            measurement_type="driver_power_mapping",
            scan_round=(
                triggered_round if point_scan_round is None else point_scan_round
            ),
            frequency_ghz=float(frequency),
            target_input_dbm=float(grid.target_inputs_dbm[0]),
            kind=POINT_KIND_TARGET,
        )
        store.save_protection(
            sid,
            ProtectionRecord(
                stage_task_id=sid,
                triggered=True,
                active=False,
                operator_cleared=True,
                trigger_reason="DUT input power exceeded limit",
                triggered_round=triggered_round,
                triggered_point=point,
                cleared_at="2026-12-26T12:10:00Z",
            ),
        )

    @staticmethod
    def _raw_attempt_count(db_path: Path, sid: str) -> int:
        connection = sqlite3.connect(str(db_path))
        try:
            return int(
                connection.execute(
                    "SELECT COUNT(*) FROM attempts WHERE stage_task_id = ?",
                    (sid,),
                ).fetchone()[0]
            )
        finally:
            connection.close()

    def test_c2_driver_mapping_protection_rescan_grid_1_2_service_mismatch_fails_closed(self):
        run_id = "20261226T120300Z_c2protmismatch"
        store = self._store(run_id)
        sid, grid = self._seed_driver_grid_task(
            store,
            run_id,
            kind=InterruptionKind.PROTECTION_TRIGGERED,
        )
        # 网格 (1,2) 中触发点位于非首个未闭合频点 2.0：服务实际先测 1.0，不能放行重扫 2.0。
        self._save_cleared_driver_protection(
            store,
            sid,
            grid,
            frequency=2.0,
            triggered_round=1,
            point_scan_round=1,
        )
        detail_before = store.load_task(sid)
        db_path = self.root / f"{run_id}.sqlite3"
        before_bytes = self._db_bytes(db_path)
        gate, events, inst = self._make_gate(store, sid, grid)
        called = []
        with self.assertRaises(ResumeSafetyGateError) as caught:
            gate.explicit_continue(
                _options(sid),
                measure=lambda ctx: called.append(ctx),
            )
        self.assertEqual(
            caught.exception.reason_code, "protection_rescan_wrong_start"
        )
        self.assertIn(
            "protection_rescan_wrong_start", caught.exception.blocking_reasons
        )
        self.assertEqual(called, [])
        self.assertEqual(events, [])
        self.assertEqual(inst.calls, [])
        self.assertEqual(self._db_bytes(db_path), before_bytes)
        self.assertEqual(
            self._raw_attempt_count(db_path, sid), len(detail_before.attempts)
        )

    def test_c2_driver_mapping_protection_rescan_matches_service_first_start_on_grid_1_2(self):
        run_id = "20261226T120301Z_c2protmatch"
        store = self._store(run_id)
        sid, grid = self._seed_driver_grid_task(
            store,
            run_id,
            kind=InterruptionKind.PROTECTION_TRIGGERED,
        )
        # 1.0 已闭合，2.0 未闭合且保护触发于 2.0 第 2 轮：服务/安全门均从 2.0 新轮 3 开始。
        self._commit_driver_round(
            store, sid, grid, scan_round=1, frequencies=(1.0,)
        )
        self._save_cleared_driver_protection(
            store,
            sid,
            grid,
            frequency=2.0,
            triggered_round=2,
            point_scan_round=2,
        )
        gate, _events, _inst = self._make_gate(store, sid, grid)
        seen = []
        outcome = gate.explicit_continue(
            _options(sid),
            measure=lambda ctx: (seen.append(ctx.start), {"ok": True})[1],
        )
        start = outcome.start_position
        self.assertEqual(seen, [start])
        self.assertEqual(start.reason, "protection_rescan")
        self.assertEqual(float(start.frequency_ghz), 2.0)
        self.assertEqual(start.scan_round, 3)
        self.assertEqual(float(start.target_input_dbm), -20.0)
        self.assertTrue(outcome.recovery.protection_rescan)
        self.assertEqual(outcome.recovery.start_position, start)

    def test_c2_driver_mapping_all_closed_with_cleared_protection_rejects_measure_path(self):
        run_id = "20261226T120302Z_c2protclosed"
        store = self._store(run_id)
        sid, grid = self._seed_driver_grid_task(
            store,
            run_id,
            kind=InterruptionKind.PROTECTION_TRIGGERED,
        )
        self._commit_driver_round(
            store, sid, grid, scan_round=1, frequencies=(1.0, 2.0)
        )
        self._save_cleared_driver_protection(
            store,
            sid,
            grid,
            frequency=1.0,
            triggered_round=2,
            point_scan_round=2,
        )
        detail_before = store.load_task(sid)
        db_path = self.root / f"{run_id}.sqlite3"
        before_bytes = self._db_bytes(db_path)
        gate, events, inst = self._make_gate(store, sid, grid)
        called = []
        with self.assertRaises(ResumeSafetyGateError) as caught:
            gate.explicit_continue(
                _options(sid),
                measure=lambda ctx: called.append(ctx),
            )
        self.assertEqual(caught.exception.reason_code, "resume_measurement_complete")
        self.assertIn(
            "resume_measurement_complete", caught.exception.blocking_reasons
        )
        self.assertEqual(called, [])
        self.assertEqual(events, [])
        self.assertEqual(inst.calls, [])
        self.assertEqual(self._db_bytes(db_path), before_bytes)
        self.assertEqual(
            self._raw_attempt_count(db_path, sid), len(detail_before.attempts)
        )

    def test_c2_driver_mapping_start_round_matches_service_formula_with_missing_round_status(self):
        # 1) 点事实所在轮次缺少 scan_rounds 状态行（C1 旧档形态）：新轮必须晚于点事实轮次。
        run_id = "20261226T120200Z_c2oldround"
        store = self._store(run_id)
        sid, grid = self._seed_driver_task(store, run_id)
        self._commit_some_points(
            store, sid, "driver_mapping", grid, count=1, scan_round=4
        )
        with store._transaction() as connection:
            connection.execute(
                "DELETE FROM scan_rounds WHERE stage_task_id = ? AND scan_round = 4",
                (sid,),
            )
        detail = store.load_task(sid)
        self.assertEqual(detail.rounds, ())
        self.assertEqual({item.point.scan_round for item in detail.points}, {4})
        self.assertEqual(store.read_progress(sid).scan_round, 4)

        gate, events, _inst = self._make_gate(store, sid, grid)
        seen: list = []
        outcome = gate.explicit_continue(
            _options(sid), measure=lambda ctx: (seen.append(ctx.start), {"ok": True})[1]
        )
        self.assertEqual(outcome.start_position.scan_round, 5)
        self.assertEqual(outcome.start_position.frequency_ghz, 1.0)
        self.assertEqual(outcome.start_position.target_input_dbm, -20.0)
        self.assertEqual(outcome.start_position.reason, "unfinished_frequency_group")
        self.assertEqual(seen, [outcome.start_position])
        self.assertEqual(events[0], "factory:connect")
        self.assertIn("inst:power_on_driver", events)

        # 2) 仅有大于 1 的进度轮（点与轮次行均被清理）：起点同样不得回退到旧进度标记。
        run_id2 = "20261226T120201Z_c2prog"
        store2 = self._store(run_id2)
        sid2, grid2 = self._seed_driver_task(store2, run_id2)
        self._commit_some_points(
            store2, sid2, "driver_mapping", grid2, count=1, scan_round=3
        )
        with store2._transaction() as connection:
            connection.execute(
                "DELETE FROM points WHERE stage_task_id = ? AND scan_round = 3",
                (sid2,),
            )
            connection.execute(
                "DELETE FROM scan_rounds WHERE stage_task_id = ? AND scan_round = 3",
                (sid2,),
            )
        self.assertEqual(store2.load_task(sid2).points, ())
        self.assertEqual(store2.read_progress(sid2).scan_round, 3)
        gate2, _events2, _inst2 = self._make_gate(store2, sid2, grid2)
        outcome2 = gate2.explicit_continue(
            _options(sid2), measure=lambda ctx: {"start": ctx.start}
        )
        self.assertEqual(outcome2.start_position.scan_round, 4)

    def test_c2_corrupted_or_inconsistent_driver_breakpoint_fails_closed_zero_port(self):
        # 1) 点正文 JSON 损坏：在创建端口/尝试前失败关闭，存档字节不变。
        run_id = "20261226T120202Z_c2corrupt"
        store = self._store(run_id)
        sid, grid = self._seed_task(
            store,
            run_id=run_id,
            stage="driver_mapping",
            kind=InterruptionKind.COMMUNICATION_ERROR,
            seed_points=True,
        )
        attempts_before = store.load_task(sid).attempts
        self.assertGreaterEqual(len(attempts_before), 1)
        with store._transaction() as connection:
            connection.execute(
                "UPDATE points SET values_json = '{broken' WHERE stage_task_id = ?",
                (sid,),
            )
        db_path = self.root / f"{run_id}.sqlite3"
        before_bytes = self._db_bytes(db_path)
        gate, events, inst = self._make_gate(store, sid, grid)
        with self.assertRaises(ResumeSafetyGateError) as caught:
            gate.explicit_continue(
                _options(sid),
                measure=lambda _ctx: (_ for _ in ()).throw(
                    AssertionError("损坏断点不得进入测量")
                ),
            )
        self.assertIn("resume_store_unreadable", caught.exception.blocking_reasons)
        self.assertFalse(any(item.startswith("factory:") for item in events))
        self.assertEqual(inst.calls, [])
        self.assertEqual(events, [])
        self.assertEqual(self._db_bytes(db_path), before_bytes)
        raw_conn = sqlite3.connect(str(db_path))
        try:
            attempts_after = raw_conn.execute(
                "SELECT COUNT(*) FROM attempts WHERE stage_task_id = ?", (sid,)
            ).fetchone()[0]
        finally:
            raw_conn.close()
        self.assertEqual(attempts_after, len(attempts_before))

        # 2) 点频点越出冻结网格：领域选轮/起点推导失败同样 fail-closed，端口/尝试/采点为零。
        run_id2 = "20261226T120203Z_c2badstate"
        store2 = self._store(run_id2)
        sid2, grid2 = self._seed_task(
            store2,
            run_id=run_id2,
            stage="driver_mapping",
            kind=InterruptionKind.COMMUNICATION_ERROR,
            seed_points=False,
        )
        self._commit_some_points(
            store2, sid2, "driver_mapping", grid2, count=1, scan_round=2
        )
        with store2._transaction() as connection:
            connection.execute(
                "UPDATE points SET frequency_ghz = 9.9 WHERE stage_task_id = ?",
                (sid2,),
            )
        attempts2 = store2.load_task(sid2).attempts
        db_path2 = self.root / f"{run_id2}.sqlite3"
        before2 = self._db_bytes(db_path2)
        gate2, events2, inst2 = self._make_gate(store2, sid2, grid2)
        with self.assertRaises(ResumeSafetyGateError) as caught2:
            gate2.explicit_continue(
                _options(sid2),
                measure=lambda _ctx: (_ for _ in ()).throw(
                    AssertionError("越界断点不得进入测量")
                ),
            )
        self.assertIn("resume_start_state_invalid", caught2.exception.blocking_reasons)
        self.assertFalse(any(item.startswith("factory:") for item in events2))
        self.assertEqual(inst2.calls, [])
        self.assertEqual(self._db_bytes(db_path2), before2)
        raw_conn2 = sqlite3.connect(str(db_path2))
        try:
            attempts2_after = raw_conn2.execute(
                "SELECT COUNT(*) FROM attempts WHERE stage_task_id = ?", (sid2,)
            ).fetchone()[0]
        finally:
            raw_conn2.close()
        self.assertEqual(attempts2_after, len(attempts2))

    def test_c2_top_level_store_read_contract_errors_wrap_or_preserve_ownership(self):
        cases = (
            ("read_summary", ResumeContractError("bad summary contract")),
            ("read_summary", ValueError("bad summary value")),
            ("read_summary", TypeError("bad summary type")),
            ("read_summary", KeyError("bad summary key")),
            ("load_task", ResumeContractError("bad detail contract")),
            ("load_task", ValueError("bad detail value")),
            ("load_task", TypeError("bad detail type")),
            ("load_task", KeyError("bad detail key")),
        )
        for index, (method, error) in enumerate(cases):
            run_id = f"20261226T120310Z_c2wrap{index}"
            store = self._store(run_id)
            sid, grid = self._seed_driver_task(store, run_id)
            db_path = self.root / f"{run_id}.sqlite3"
            before_bytes = self._db_bytes(db_path)
            attempts_before = self._raw_attempt_count(db_path, sid)
            gate, events, inst = self._make_gate(store, sid, grid)
            called: list = []
            with patch.object(store, method, side_effect=error):
                with self.assertRaises(ResumeSafetyGateError) as caught:
                    gate.explicit_continue(
                        _options(sid),
                        measure=lambda ctx: (
                            called.append(ctx),
                            (_ for _ in ()).throw(
                                AssertionError("读取异常不得进入测量")
                            ),
                        ),
                    )
            self.assertEqual(
                caught.exception.reason_code, "resume_store_unreadable"
            )
            self.assertIn(
                "resume_store_unreadable", caught.exception.blocking_reasons
            )
            self.assertIs(caught.exception.__cause__, error)
            self.assertEqual(called, [])
            self.assertFalse(any(item.startswith("factory:") for item in events))
            self.assertEqual(events, [])
            self.assertEqual(inst.calls, [])
            self.assertEqual(self._db_bytes(db_path), before_bytes)
            self.assertEqual(
                self._raw_attempt_count(db_path, sid), attempts_before
            )

        # 既有 ResumeStoreError 仍包装为门面错误并保留稳定 reason_code。
        run_id = "20261226T120311Z_c2wrapstore"
        store = self._store(run_id)
        sid, grid = self._seed_driver_task(store, run_id)
        db_path = self.root / f"{run_id}.sqlite3"
        before_bytes = self._db_bytes(db_path)
        attempts_before = self._raw_attempt_count(db_path, sid)
        gate, events, inst = self._make_gate(store, sid, grid)
        store_error = ResumeStoreError(
            "corrupted rows", reason_code="store_corrupt"
        )
        with patch.object(store, "read_summary", side_effect=store_error):
            with self.assertRaises(ResumeSafetyGateError) as caught:
                gate.explicit_continue(
                    _options(sid), measure=lambda _ctx: {"unexpected": True}
                )
        self.assertEqual(caught.exception.reason_code, "resume_store_unreadable")
        self.assertIs(caught.exception.__cause__, store_error)
        self.assertEqual(events, [])
        self.assertEqual(inst.calls, [])
        self.assertEqual(self._db_bytes(db_path), before_bytes)
        self.assertEqual(self._raw_attempt_count(db_path, sid), attempts_before)

        # 所有权异常必须原样抛出，不被安全门契约包装吞掉或改类。
        for index, (method, error) in enumerate(
            (
                ("read_summary", ResumeOwnershipError("ownership summary")),
                ("load_task", ResumeOwnershipError("ownership load")),
            )
        ):
            run_id = f"20261226T120312Z_c2own{index}"
            store = self._store(run_id)
            sid, grid = self._seed_driver_task(store, run_id)
            db_path = self.root / f"{run_id}.sqlite3"
            before_bytes = self._db_bytes(db_path)
            attempts_before = self._raw_attempt_count(db_path, sid)
            gate, events, inst = self._make_gate(store, sid, grid)
            with patch.object(store, method, side_effect=error):
                with self.assertRaises(ResumeOwnershipError) as caught:
                    gate.explicit_continue(
                        _options(sid), measure=lambda _ctx: {"unexpected": True}
                    )
            self.assertIs(caught.exception, error)
            self.assertIs(type(caught.exception), ResumeOwnershipError)
            self.assertEqual(events, [])
            self.assertEqual(inst.calls, [])
            self.assertEqual(self._db_bytes(db_path), before_bytes)
            self.assertEqual(
                self._raw_attempt_count(db_path, sid), attempts_before
            )

        # 起点推导内部读取失败与所有权异常亦保持同样门面边界。
        run_id = "20261226T120313Z_c2wrapalign"
        store = self._store(run_id)
        sid, grid = self._seed_driver_task(store, run_id)
        summary = store.read_summary(sid)
        contract_error = ValueError("bad aligned load")
        with patch.object(store, "load_task", side_effect=contract_error):
            with self.assertRaises(ResumeSafetyGateError) as caught:
                ResumeSafetyGate._compute_service_aligned_start(
                    sid, "driver_mapping", store, summary, grid
                )
        self.assertEqual(caught.exception.reason_code, "resume_start_state_invalid")
        self.assertIs(caught.exception.__cause__, contract_error)
        ownership_error = ResumeOwnershipError("ownership aligned load")
        with patch.object(store, "load_task", side_effect=ownership_error):
            with self.assertRaises(ResumeOwnershipError) as caught:
                ResumeSafetyGate._compute_service_aligned_start(
                    sid, "driver_mapping", store, summary, grid
                )
        self.assertIs(caught.exception, ownership_error)

    def test_c2_corrupted_store_fields_fail_closed_zero_port_and_unchanged_archive(self):
        first_point_row = (
            "(SELECT rowid FROM points WHERE stage_task_id = ? "
            "ORDER BY rowid LIMIT 1)"
        )
        cases = (
            (
                "frequency",
                "UPDATE points SET frequency_ghz = 0 "
                f"WHERE rowid = {first_point_row}",
            ),
            (
                "kind",
                "UPDATE points SET point_kind = 'bogus' "
                f"WHERE rowid = {first_point_row}",
            ),
            (
                "round",
                "UPDATE points SET scan_round = 0 "
                f"WHERE rowid = {first_point_row}",
            ),
            (
                "protection",
                "UPDATE protection_states SET triggered_round = 0 "
                "WHERE stage_task_id = ?",
            ),
        )
        for index, (label, sql) in enumerate(cases):
            with self.subTest(label=label):
                run_id = f"20261226T120320Z_c2field{index}"
                store = self._store(run_id)
                sid, grid = self._seed_driver_grid_task(
                    store,
                    run_id,
                    kind=(
                        InterruptionKind.PROTECTION_TRIGGERED
                        if label == "protection"
                        else InterruptionKind.COMMUNICATION_ERROR
                    ),
                    seed_points=True,
                )
                if label == "protection":
                    self._save_cleared_driver_protection(
                        store,
                        sid,
                        grid,
                        frequency=1.0,
                        triggered_round=1,
                        point_scan_round=1,
                    )
                db_path = self.root / f"{run_id}.sqlite3"
                raw_conn = sqlite3.connect(str(db_path))
                try:
                    raw_conn.execute("PRAGMA ignore_check_constraints = ON")
                    raw_conn.execute(sql, (sid,))
                    raw_conn.commit()
                finally:
                    raw_conn.close()
                attempts_before = self._raw_attempt_count(db_path, sid)
                before_bytes = self._db_bytes(db_path)
                gate, events, inst = self._make_gate(store, sid, grid)
                called: list = []
                with self.assertRaises(ResumeSafetyGateError) as caught:
                    gate.explicit_continue(
                        _options(sid),
                        measure=lambda ctx: (
                            called.append(ctx),
                            (_ for _ in ()).throw(
                                AssertionError("损坏字段不得进入测量")
                            ),
                        ),
                    )
                self.assertEqual(
                    caught.exception.reason_code, "resume_store_unreadable"
                )
                self.assertIn(
                    "resume_store_unreadable", caught.exception.blocking_reasons
                )
                self.assertEqual(called, [])
                self.assertFalse(any(item.startswith("factory:") for item in events))
                self.assertEqual(events, [])
                self.assertEqual(inst.calls, [])
                self.assertEqual(self._db_bytes(db_path), before_bytes)
                self.assertEqual(
                    self._raw_attempt_count(db_path, sid), attempts_before
                )

    def test_c2_driver_mapping_non_measuring_archive_rejects_measure_path_before_port(self):
        run_id = "20261226T120330Z_c2publishincomplete"
        store = self._store(run_id)
        sid, grid = self._seed_driver_grid_task(store, run_id, seed_points=True)
        db_path = self.root / f"{run_id}.sqlite3"
        raw_conn = sqlite3.connect(str(db_path))
        try:
            raw_conn.execute("PRAGMA ignore_check_constraints = ON")
            raw_conn.execute(
                "UPDATE stage_tasks SET delivery_status = 'PENDING_PUBLISH' "
                "WHERE stage_task_id = ?",
                (sid,),
            )
            raw_conn.commit()
        finally:
            raw_conn.close()
        attempts_before = self._raw_attempt_count(db_path, sid)
        before_bytes = self._db_bytes(db_path)
        gate, events, inst = self._make_gate(store, sid, grid)
        called: list = []
        with self.assertRaises(ResumeSafetyGateError) as caught:
            gate.explicit_continue(
                _options(sid),
                measure=lambda ctx: (
                    called.append(ctx),
                    (_ for _ in ()).throw(
                        AssertionError("非 MEASURING 存档不得进入测量")
                    ),
                ),
            )
        self.assertEqual(
            caught.exception.reason_code, "resume_start_state_invalid"
        )
        self.assertIn(
            "resume_start_state_invalid", caught.exception.blocking_reasons
        )
        self.assertEqual(called, [])
        self.assertFalse(any(item.startswith("factory:") for item in events))
        self.assertEqual(events, [])
        self.assertEqual(inst.calls, [])
        self.assertEqual(self._db_bytes(db_path), before_bytes)
        self.assertEqual(self._raw_attempt_count(db_path, sid), attempts_before)


class D2ProtectionUnknownFailClosedTests(ResumeSafetyGateUnitTestCase):
    """D2：保护记录缺失/矛盾/无法确认一律 fail-closed；不推定、不回填、不改写存档。"""

    @staticmethod
    def _db_bytes(db_path: Path) -> dict[str, bytes]:
        result = {}
        for suffix in ("", "-wal"):
            candidate = Path(f"{db_path}{suffix}")
            if candidate.is_file() and candidate.stat().st_size > 0:
                result[candidate.name] = candidate.read_bytes()
        return result

    @staticmethod
    def _raw_counts(db_path: Path, sid: str) -> dict[str, int]:
        connection = sqlite3.connect(str(db_path))
        try:
            return {
                table: int(
                    connection.execute(
                        f"SELECT COUNT(*) FROM {table} WHERE stage_task_id = ?",
                        (sid,),
                    ).fetchone()[0]
                )
                for table in ("attempts", "points", "scan_rounds", "protection_states")
            }
        finally:
            connection.close()

    @staticmethod
    def _erase_protection_row(db_path: Path, sid: str) -> None:
        """构造旧档/半持久化档：删除新建任务显式写入的保护基线行，使保护事实真实缺失。"""
        connection = sqlite3.connect(str(db_path))
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute(
                "DELETE FROM protection_states WHERE stage_task_id = ?", (sid,)
            )
            connection.commit()
        finally:
            connection.close()

    def _seed_amp_task_with_aborted_round_only(
        self, run_id: str
    ) -> tuple[SqliteResumeStore, str, PlannedMeasurementGrid]:
        """普通停止 + 无保护行，但存在一条 PROTECTION_ABORTED 轮（保护确曾触发的独立证据）。"""
        store = self._store(run_id)
        sid, grid = self._seed_task(
            store, run_id=run_id, stage="amplifier", kind=InterruptionKind.MANUAL_STOP
        )
        # 新建任务现在带“已知未触发”基线行；删除它以模拟没有任何保护事实的旧档。
        self._erase_protection_row(self.root / f"{run_id}.sqlite3", sid)
        store.save_scan_round(
            sid,
            ScanRound(
                stage_task_id=sid,
                scan_round=2,
                status=ScanRoundStatus.PROTECTION_ABORTED,
                started_at="2026-12-26T12:02:00Z",
                ended_at="2026-12-26T12:03:00Z",
                protection_triggered=True,
            ),
        )
        return store, sid, grid

    def test_d2_missing_protection_row_with_aborted_round_only_fails_closed_zero_actions(self):
        run_id = "20261226T120400Z_d2round"
        store, sid, grid = self._seed_amp_task_with_aborted_round_only(run_id)
        # 先确认这是旧代码曾放行的形态：普通停止、无保护行、非 PROTECTION_BLOCKED 生命周期。
        self.assertIsNone(store.read_summary(sid).protection)
        self.assertIs(store.read_summary(sid).resume_state, ResumeLifecycleState.STOPPED)
        db_path = self.root / f"{run_id}.sqlite3"
        before = self._db_bytes(db_path)
        counts_before = self._raw_counts(db_path, sid)
        gate, events, inst = self._make_gate(store, sid, grid)
        with self.assertRaises(ResumeSafetyGateError) as caught:
            gate.explicit_continue(
                _options(sid),
                measure=lambda ctx: (
                    (_ for _ in ()).throw(AssertionError("保护未知不得进入测量")),
                ),
            )
        error = caught.exception
        self.assertEqual(error.reason_code, "safety_check_failed")
        self.assertIn("protection_state_unknown", error.blocking_reasons)
        self.assertIn("protection_record_missing", error.blocking_reasons)
        self.assertIsNotNone(error.report)
        self.assertFalse(error.report.passed)
        self.assertFalse(error.report.protection_cleared)
        self.assertTrue(error.report.protection_triggered)
        # 拒绝时端口工厂/连接/尝试/采点为零，存档不被改写（无回填保护行）。
        self.assertEqual(events, [])
        self.assertEqual(inst.calls, [])
        self.assertEqual(self._db_bytes(db_path), before)
        self.assertEqual(self._raw_counts(db_path, sid), counts_before)

    def test_d2_missing_protection_row_with_aborted_attempt_fails_closed(self):
        run_id = "20261226T120401Z_d2attempt"
        store = self._store(run_id)
        sid, grid = self._seed_task(
            store,
            run_id=run_id,
            stage="amplifier",
            kind=InterruptionKind.PROTECTION_TRIGGERED,
        )
        # 删除新建任务的保护基线行，模拟保护事实缺失但生命周期已阻塞的旧档。
        self._erase_protection_row(self.root / f"{run_id}.sqlite3", sid)
        self.assertIsNone(store.read_summary(sid).protection)
        self.assertIs(
            store.read_summary(sid).resume_state,
            ResumeLifecycleState.PROTECTION_BLOCKED,
        )
        db_path = self.root / f"{run_id}.sqlite3"
        before = self._db_bytes(db_path)
        gate, events, inst = self._make_gate(store, sid, grid)
        with self.assertRaises(ResumeSafetyGateError) as caught:
            gate.explicit_continue(_options(sid), measure=lambda ctx: {})
        self.assertIn("protection_state_unknown", caught.exception.blocking_reasons)
        self.assertEqual(events, [])
        self.assertEqual(inst.calls, [])
        self.assertEqual(self._db_bytes(db_path), before)

    def test_d2_contradictory_not_triggered_row_with_trigger_evidence_fails_closed(self):
        run_id = "20261226T120402Z_d2contr"
        store, sid, grid = self._seed_amp_task_with_aborted_round_only(run_id)
        # 半提交/矛盾事实：写入“未触发”保护行，但库内仍有 PROTECTION_ABORTED 轮证据。
        store.save_protection(
            sid,
            ProtectionRecord(
                stage_task_id=sid, triggered=False, active=False, operator_cleared=False
            ),
        )
        db_path = self.root / f"{run_id}.sqlite3"
        before = self._db_bytes(db_path)
        gate, events, inst = self._make_gate(store, sid, grid)
        with self.assertRaises(ResumeSafetyGateError) as caught:
            gate.explicit_continue(_options(sid), measure=lambda ctx: {})
        self.assertIn("protection_state_unknown", caught.exception.blocking_reasons)
        self.assertIn("protection_state_contradiction", caught.exception.blocking_reasons)
        self.assertEqual(events, [])
        self.assertEqual(inst.calls, [])
        self.assertEqual(self._db_bytes(db_path), before)

    def test_d2_normal_stop_and_read_failure_not_conflated_with_protection_clear(self):
        run_id = "20261226T120403Z_d2normal"
        store = self._store(run_id)
        sid, grid = self._seed_task(
            store, run_id=run_id, stage="amplifier", kind=InterruptionKind.MANUAL_STOP
        )
        # 新建任务带显式“保护已知未触发”事实（triggered=0, armed=0），无任何触发证据：
        # 这是由持久事实支撑的可继续结论，报告必须明确 protection_cleared，而非把
        # “保护行缺失”隐式当成已清除。
        doc = store.read_frozen_document(sid, FrozenDocumentKind.CONFIG)
        cal = store.read_frozen_document(sid, FrozenDocumentKind.CALIBRATION)
        report = ResumeSafetyGate(store=store, ownership=self.ownership).evaluate_matrix(
            _options(sid),
            summary=store.read_summary(sid),
            config_document=doc,
            calibration_document=cal,
        )
        self.assertTrue(report.protection_cleared)
        self.assertFalse(report.protection_triggered)

        gate, events, inst = self._make_gate(store, sid, grid)
        measured: list = []
        outcome = gate.explicit_continue(
            _options(sid), measure=lambda ctx: measured.append(ctx.start) or {"ok": True}
        )
        self.assertEqual(len(measured), 1)
        self.assertTrue(outcome.measurement_started)

        # 读数故障（通信异常）同样由显式持久事实解释：新建任务的 known-not-triggered
        # 行存在时解析为未触发（不阻断），而不是把缺失/未知隐式当成清除。
        from domain.resume.models import (
            PROTECTION_STATE_NOT_TRIGGERED,
            PROTECTION_STATE_UNKNOWN,
            resolve_protection_state,
        )

        run_id2 = "20261226T120405Z_d2readfail"
        store2 = self._store(run_id2)
        sid2, _grid2 = self._seed_task(
            store2,
            run_id=run_id2,
            stage="amplifier",
            kind=InterruptionKind.COMMUNICATION_ERROR,
        )
        detail2 = store2.load_task(sid2)
        summary2 = store2.read_summary(sid2)
        resolution = resolve_protection_state(
            summary2.protection,
            stage="amplifier",
            resume_state=summary2.resume_state,
            rounds=detail2.rounds,
            attempts=detail2.attempts,
            last_interruption=summary2.last_interruption,
        )
        self.assertEqual(resolution.status, PROTECTION_STATE_NOT_TRIGGERED)
        self.assertFalse(resolution.blocks_resume)
        # 对照：删掉这条显式事实（旧档/半持久化形态）后同一读数故障存档必须 fail-closed。
        self._erase_protection_row(self.root / f"{run_id2}.sqlite3", sid2)
        detail2b = store2.load_task(sid2)
        summary2b = store2.read_summary(sid2)
        missing = resolve_protection_state(
            summary2b.protection,
            stage="amplifier",
            resume_state=summary2b.resume_state,
            rounds=detail2b.rounds,
            attempts=detail2b.attempts,
            last_interruption=summary2b.last_interruption,
        )
        self.assertEqual(missing.status, PROTECTION_STATE_UNKNOWN)
        self.assertTrue(missing.blocks_resume)

    def test_d2_operator_cleared_protection_resumes_but_active_is_rejected_repeatedly(self):
        run_id = "20261226T120404Z_d2clear"
        store, sid, grid = self._seed_amp_task_with_aborted_round_only(run_id)
        trig = LogicalPointIdentity(
            stage_task_id=sid,
            measurement_type="amplifier",
            scan_round=2,
            frequency_ghz=2.0,
            power_dbm=grid.power_points_dbm[0],
        )
        store.save_protection(
            sid,
            ProtectionRecord(
                stage_task_id=sid,
                triggered=True,
                active=True,
                operator_cleared=False,
                trigger_reason="DUT input power exceeded limit",
                triggered_round=2,
                triggered_point=trig,
            ),
        )
        # 活动保护：所有确认给齐也反复拒绝，零端口/零尝试，且绝不自动清除保护行。
        before = store.read_summary(sid).protection
        for attempt in range(2):
            gate, events, inst = self._make_gate(store, sid, grid)
            with self.subTest(attempt=attempt), self.assertRaises(ResumeSafetyGateError) as caught:
                gate.explicit_continue(_options(sid), measure=lambda ctx: {})
            self.assertIn("protection_active", caught.exception.blocking_reasons)
            self.assertEqual(events, [])
            self.assertEqual(inst.calls, [])
            self.assertEqual(store.read_summary(sid).protection, before)

        # 经既有受权路径明确确认保护已清除：解析为 cleared，可继续。
        store.save_protection(
            sid,
            ProtectionRecord(
                stage_task_id=sid,
                triggered=True,
                active=False,
                operator_cleared=True,
                trigger_reason="DUT input power exceeded limit",
                triggered_round=2,
                triggered_point=trig,
                cleared_at="2026-12-26T12:10:00Z",
            ),
        )
        gate, events, inst = self._make_gate(store, sid, grid)
        measured: list = []
        outcome = gate.explicit_continue(
            _options(sid), measure=lambda ctx: measured.append(ctx.start) or {"ok": True}
        )
        self.assertEqual(len(measured), 1)
        self.assertEqual(measured[0].frequency_ghz, 2.0)
        self.assertEqual(measured[0].reason, "protection_rescan")
        self.assertEqual(measured[0].power_dbm, grid.power_points_dbm[0])
        self.assertTrue(outcome.recovery.protection_rescan)

    def _build_old_schema_amplifier_store_without_armed(
        self, run_id: str
    ) -> tuple[SqliteResumeStore, Path]:
        """建版本仍为 "3"、但 ``protection_states`` 实际缺 ``armed`` 列的旧 schema 库。

        先用当前 schema 建库，再按当前 DDL 去掉 ``armed`` 相关行重建该表；不改版本、
        不新增表，也不回填任何行，精确模拟未迁移但版本仍判为当前的旧库。
        """
        from infrastructure.persistence import resume_schema

        db_path = self.root / f"{run_id}.sqlite3"
        connection = sqlite3.connect(str(db_path))
        try:
            resume_schema.create_resume_schema(connection)
            current = next(
                statement
                for statement in resume_schema.statements()
                if "CREATE TABLE IF NOT EXISTS protection_states" in statement
            )
            old_ddl = "\n".join(
                line for line in current.splitlines() if "armed" not in line
            )
            connection.execute("DROP TABLE protection_states")
            connection.execute(old_ddl)
            connection.commit()
        finally:
            connection.close()
        check = sqlite3.connect(str(db_path))
        try:
            columns = {
                row[1]
                for row in check.execute("PRAGMA table_info(protection_states)")
            }
        finally:
            check.close()
        self.assertNotIn("armed", columns, "fixture 必须是真正无 armed 列的旧 schema")
        store = SqliteResumeStore.for_production(db_path)
        self._stores.append(store)
        return store, db_path

    def test_d2_old_schema_without_armed_column_rejected_at_gate_before_port(self):
        """旧 schema 缺 armed 列：保护适用 AMP 事实从入口即不可确认并 fail-closed。"""
        run_id = "20261226T120406Z_d2noarmed"
        store, db_path = self._build_old_schema_amplifier_store_without_armed(run_id)
        # create/read 在旧 schema 上照常可用；create_task 不写无 armed 的误导性基线行。
        sid, grid = self._seed_task(
            store, run_id=run_id, stage="amplifier", kind=InterruptionKind.MANUAL_STOP
        )
        self.assertIsNone(store.read_summary(sid).protection)
        # 旧库若已有保护行（旧代码留下的未触发/清除形态），读出必须按 armed=True 不可确认。
        raw = sqlite3.connect(str(db_path))
        try:
            raw.execute(
                "INSERT INTO protection_states (stage_task_id, triggered, active, "
                "operator_cleared, trigger_reason, triggered_round, triggered_point_json, "
                "cleared_at, updated_at) VALUES (?, 0, 0, 0, NULL, NULL, NULL, NULL, ?)",
                (sid, "2026-12-26T12:00:00Z"),
            )
            raw.commit()
        finally:
            raw.close()
        protection = store.read_summary(sid).protection
        self.assertIsNotNone(protection)
        self.assertTrue(
            protection.armed, "旧 schema 缺 armed 列时保护事实必须按不可确认读取"
        )
        self.assertFalse(protection.triggered)
        counts_before = self._raw_counts(db_path, sid)
        before = self._db_bytes(db_path)
        gate, events, inst = self._make_gate(store, sid, grid)
        with self.assertRaises(ResumeSafetyGateError) as caught:
            gate.explicit_continue(
                _options(sid),
                measure=lambda ctx: (
                    (_ for _ in ()).throw(
                        AssertionError("旧 schema 保护不可确认不得进入测量")
                    ),
                ),
            )
        error = caught.exception
        self.assertEqual(error.reason_code, "safety_check_failed")
        self.assertIn("protection_state_unknown", error.blocking_reasons)
        self.assertIn("protection_state_armed", error.blocking_reasons)
        self.assertIsNotNone(error.report)
        self.assertFalse(error.report.passed)
        # 零端口工厂/连接/尝试/采点；存档字节/行不变（绝不 ALTER 或回填旧库）。
        self.assertEqual(events, [])
        self.assertEqual(inst.calls, [])
        self.assertEqual(self._db_bytes(db_path), before)
        self.assertEqual(self._raw_counts(db_path, sid), counts_before)

    def test_d2_armed_window_without_trigger_record_blocks_gate_before_port(self):
        """armed 风险窗口未清除（触发事实未落库）：安全门入口即 unknown，零端口/尝试/采点。"""
        run_id = "20261226T120407Z_d2armed"
        store = self._store(run_id)
        sid, grid = self._seed_task(
            store, run_id=run_id, stage="amplifier", kind=InterruptionKind.MANUAL_STOP
        )
        # 模拟“触发前已置 armed、触发事实未落库（如 MessageEvent 回调异常）”的持久状态；
        # 普通停止证据不得把它当作已清除。
        store.save_protection(
            sid,
            ProtectionRecord(
                stage_task_id=sid,
                triggered=False,
                active=False,
                operator_cleared=False,
                armed=True,
            ),
        )
        db_path = self.root / f"{run_id}.sqlite3"
        before = self._db_bytes(db_path)
        counts_before = self._raw_counts(db_path, sid)
        gate, events, inst = self._make_gate(store, sid, grid)
        with self.assertRaises(ResumeSafetyGateError) as caught:
            gate.explicit_continue(
                _options(sid),
                measure=lambda ctx: (
                    (_ for _ in ()).throw(AssertionError("armed 窗口不得进入测量")),
                ),
            )
        error = caught.exception
        self.assertEqual(error.reason_code, "safety_check_failed")
        self.assertIn("protection_state_unknown", error.blocking_reasons)
        self.assertIn("protection_state_armed", error.blocking_reasons)
        self.assertIsNotNone(error.report)
        self.assertFalse(error.report.passed)
        self.assertFalse(error.report.protection_cleared)
        self.assertEqual(events, [])
        self.assertEqual(inst.calls, [])
        self.assertEqual(self._db_bytes(db_path), before)
        self.assertEqual(self._raw_counts(db_path, sid), counts_before)


def report_id(outcome) -> str:
    return outcome.recovery.safety_check_id


class _MemoryResultRepo:
    def __init__(self):
        self.saved = []

    def save(self, result, **kwargs):
        self.saved.append(result)
        return type("Saved", (), {"run_directory": Path("unused"), "path": "unused.json"})()


class _MemoryStageRepo:
    def save(self, *args, **kwargs):
        return type("Ref", (), {"path": "inputs/fake.json", "sha256": "0" * 64, "size_bytes": 1})()


def other_run_id() -> str:
    return OTHER_RUN_ID





def _restart_request_for(sid: str, new_run_id: str, grid: PlannedMeasurementGrid) -> RestartResumeTaskRequest:
    new_sid = f"{new_run_id}:{grid.stage}"
    identity = StageTaskIdentity.create(new_run_id, grid.stage)
    new_grid = replace(grid, stage_task_id=new_sid)
    doc = FrozenDocument(stage_task_id=new_sid, kind=FrozenDocumentKind.CONFIG, schema_version="stage-config/1.0", body=b"{}")
    return RestartResumeTaskRequest(
        original_stage_task_id=sid,
        replacement=CreateResumeTaskRequest(
            identity=identity, grid=new_grid, created_at="2026-12-26T13:00:00Z", frozen_documents=(doc,)
        ),
    )


if __name__ == "__main__":
    unittest.main()
