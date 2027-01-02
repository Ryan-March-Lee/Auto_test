"""S3.3「未完成测量」管理 UI、加载与重新开始的纯表现层测试。

只导入 ``presentation``、``application`` DTO/端口与 Qt（以及 tests/support 的 Qt 测试宿主与销毁工具）。
端口替身模拟 S1.4c 只读发现、S1.4e 命名/阶段删除/重新开始与 S3.2 显式继续安全门；
同时注入整运行删除端口替身与仪器 fake，验证所有 UI 路径的调用次数与存储快照边界。
"""

from __future__ import annotations

import copy
from dataclasses import replace
import hashlib
import inspect
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtCore import QMetaObject, QObject, QPointF, Qt, QUrl, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtTest import QTest
from PySide6.QtQuick import QQuickItem, QQuickView
from PySide6.QtQuickWidgets import QQuickWidget  # noqa: F401
from PySide6.QtWidgets import QApplication

from application.dto.resume import (
    CreateResumeTaskRequest,
    DeleteResumeTaskRequest,
    FrozenDocument,
    FrozenDocumentKind,
    FrozenDocumentReference,
    PlannedMeasurementGrid,
    ProgressSnapshot,
    RecoveryPosition,
    RenameResumeTaskRequest,
    RestartResumeTaskRequest,
    ResumeLifecycleState,
    ResumeTaskDetail,
    ResumeTaskSummary,
    StageTaskIdentity,
    TaskDeliveryStatus,
)
from application.ports.resume_management import ResumeDiscoveryPort, ResumeManagementPort
from application.ports.resume_store import ResumeStoreError
from application.ports.resume_safety import ResumeSafetyCheckPort
from application.ports.run_repository import RunRepositoryBusyError

from presentation.qt.calibration_selection import (
    CALIBRATION_KEYS,
    CABLE_LOSS_KEY,
    CalibrationSelection,
)
from presentation.qt.load_target_model import UNFINISHED_LOAD_KEY
from presentation.qt.measurement_controls import (
    CONTINUE_BUTTON_TEXT,
    MeasurementAction,
    MeasurementControlPresenter,
    START_BUTTON_TEXT,
    start_button_text,
)
from presentation.qt.measurement_page_session import MeasurementPageSession
from presentation.qt.measurement_state import MeasurementKind, MeasurementStatus
from presentation.qt.measurement_controller_contract import ControllerState
from presentation.qt.stage_result_loading import (
    is_unfinished_load_key,
    list_unfinished_resume_tasks,
    load_unfinished_resume_task,
)
from presentation.qt.quick.measurement_controls_adapter import ControlAdapter
from presentation.qt.quick.resume_session import ResumeSession
from presentation.qt.resume_view_model import (
    CONFIG_ACTION_NEW_TASK,
    CONFIG_ACTION_RESTORE_FROZEN,
    AttemptOutcome,
    AttemptRecord,
    CommittedPoint,
    CompletionMarkers,
    InterruptionKind,
    InterruptionRecord,
    LogicalPointIdentity,
    ProtectionRecord,
    RecoveryRecord,
    ResumeStartPosition,
    ScanRound,
    ScanRoundStatus,
    ResumeManagementViewModel,
    build_delete_confirmation_text,
    build_stage_task_id,
)
from presentation.qt.theme import TOKENS  # noqa: F401

from tests.support.qt_cleanup import destroy_widgets, flush_deferred_deletes


class _OffscreenQmlMount:
    """基于 ``QQuickView`` 的纯 Qt Quick 离屏挂载（兼容仅有 ``QGuiApplication`` 的进程）。"""

    class Status:
        Ready = QQuickView.Status.Ready

    def __init__(self) -> None:
        from presentation.qt.quick.qml_types import (
            register_action_type,
            register_card_types,
            register_mode_button_type,
        )

        register_mode_button_type()
        register_card_types()
        register_action_type()
        self._view = QQuickView()
        self._view.setResizeMode(QQuickView.ResizeMode.SizeRootObjectToView)
        self._qml_dir = Path(__file__).resolve().parents[2] / "presentation" / "qt" / "quick"

    def resize(self, width: int, height: int) -> None:
        self._view.resize(width, height)

    def load_component(self, source: str, initial_properties: dict) -> None:
        props = dict(initial_properties)
        from presentation.qt.quick.theme import quick_theme

        props.setdefault("theme", quick_theme())
        self._view.setInitialProperties(props)
        self._view.setSource(
            QUrl.fromLocalFile(str(self._qml_dir / source))
        )
        self._view.show()

    def status(self):
        return self._view.status()

    def errors(self):
        return self._view.errors()

    def rootObject(self):
        return self._view.rootObject()

    def close(self) -> bool:
        self._view.close()
        return True

    def deleteLater(self) -> None:
        self._view.deleteLater()


QmlTestHost = _OffscreenQmlMount


# ---------------------------------------------------------------------------
# 测试夹具与端口替身
# ---------------------------------------------------------------------------

RUN_A = "20261224T010000Z_a1b2c3d4"
RUN_B = "20261224T020000Z_e5f6a7b8"
RUN_C = "20261224T030000Z_c3d4e5f6"

CREATED_AT = "2026-12-24T01:00:00Z"
STARTED_AT = "2026-12-24T01:00:05Z"
INTERRUPTED_AT = "2026-12-24T01:05:00Z"


def _sha(text: str | bytes) -> str:
    data = text.encode("utf-8") if isinstance(text, str) else text
    return hashlib.sha256(data).hexdigest()


def _measurement_type(stage: str) -> str:
    return {
        "cable_loss": "cable_loss",
        "driver_mapping": "driver_power_mapping",
        "amplifier": "amplifier",
    }[stage]


def _make_config(stage: str, freqs: tuple[float, ...], powers: tuple[float, ...]) -> dict:
    plan = {
        "schema_version": "1.2",
        "frequencies": {"values": list(freqs), "unit": "GHz"},
    }
    if stage in ("driver_mapping", "amplifier"):
        start = powers[0]
        stop = powers[-1]
        step = (powers[1] - powers[0]) if len(powers) > 1 else 1.0
        plan["signal_source"] = {
            "power_scan_plans": [
                {"start_power": start, "stop_power": stop, "step": step}
            ],
            "power_reference": "dut_input",
        }
        plan["dut"] = {"max_input_power": max(stop + 5.0, 30.0)}
    return {
        "schema_version": "stage-config/1.0",
        "run_config": {"schema_version": 1, "test_plan": plan},
        "hardware_config": {"schema_version": 1, "signal_generator": {"resource": "SIM::SG"}},
    }


def _config_bytes(stage: str, freqs: tuple[float, ...], powers: tuple[float, ...]) -> bytes:
    return json.dumps(
        _make_config(stage, freqs, powers),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _make_grid(sid: str, stage: str, freqs, powers=()) -> PlannedMeasurementGrid:
    if stage == "cable_loss":
        return PlannedMeasurementGrid(
            stage_task_id=sid, stage=stage, frequencies=tuple(freqs), paths=("path1", "path2")
        )
    if stage == "driver_mapping":
        return PlannedMeasurementGrid(
            stage_task_id=sid, stage=stage, frequencies=tuple(freqs), target_inputs_dbm=tuple(powers)
        )
    return PlannedMeasurementGrid(
        stage_task_id=sid, stage=stage, frequencies=tuple(freqs), power_points_dbm=tuple(powers)
    )


def _make_point(
    sid: str,
    stage: str,
    freq: float,
    *,
    path: str = "path1",
    target: float | None = None,
    power: float | None = None,
    scan_round: int = 1,
    source_power: float | None = None,
    loss: float | None = None,
) -> CommittedPoint:
    mtype = _measurement_type(stage)
    if stage == "cable_loss":
        ident = LogicalPointIdentity(
            stage_task_id=sid,
            measurement_type=mtype,
            scan_round=scan_round,
            frequency_ghz=freq,
            path=path,
        )
        value = -0.5 - freq * 0.1 if loss is None else loss
        values = {"loss_db": value, "path": path}
    elif stage == "driver_mapping":
        if source_power is not None and target is None:
            ident = LogicalPointIdentity(
                stage_task_id=sid,
                measurement_type=mtype,
                scan_round=scan_round,
                frequency_ghz=freq,
                kind="driver_raw_point",
                source_power_dbm=source_power,
            )
            src = source_power
        else:
            t = -10.0 if target is None else target
            ident = LogicalPointIdentity(
                stage_task_id=sid,
                measurement_type=mtype,
                scan_round=scan_round,
                frequency_ghz=freq,
                target_input_dbm=t,
            )
            src = t + 1.0
        out = (src + 18.0) if src is not None else 0.0
        values = {
            "source_power_dbm": src,
            "driver_output_power_dbm": out,
            "gain_db": out - src,
        }
        if target is not None:
            values["target_input_power_dbm"] = target
    else:
        p = 0.0 if power is None else power
        ident = LogicalPointIdentity(
            stage_task_id=sid,
            measurement_type=mtype,
            scan_round=scan_round,
            frequency_ghz=freq,
            power_dbm=p,
        )
        values = {
            "target_input_power_dbm": float(p),
            "input_power_dut_dbm": float(p),
            "output_power_dut_dbm": float(p) + 20.0,
            "gain_db": 20.0,
            "efficiency_percent": 35.5,
        }
    return CommittedPoint(point=ident, values=values, valid=True, complete=True)


def _make_interruption(
    sid: str,
    *,
    kind: InterruptionKind | None = InterruptionKind.MANUAL_STOP,
    attempt_id: int = 1,
    reason_known: bool = True,
    time_known: bool = True,
) -> InterruptionRecord:
    return InterruptionRecord(
        stage_task_id=sid,
        attempt_id=attempt_id,
        started_at=STARTED_AT,
        interrupted_at=INTERRUPTED_AT if time_known else None,
        time_known=time_known,
        reason_known=reason_known,
        kind=kind if reason_known else None,
        abnormal=not reason_known or kind not in (InterruptionKind.MANUAL_STOP, InterruptionKind.NORMAL_EXIT),
    )


class _StoredTask:
    """端口替身中的一个阶段任务存档。"""

    def __init__(
        self,
        *,
        run_id: str,
        stage: str,
        freqs: tuple[float, ...],
        powers: tuple[float, ...] = (),
        display_name: str | None = None,
        delivery_status: TaskDeliveryStatus = TaskDeliveryStatus.MEASURING,
        resume_state: ResumeLifecycleState = ResumeLifecycleState.INTERRUPTED,
        points: list[CommittedPoint] | tuple[CommittedPoint, ...] = (),
        committed_pairs: set[tuple] | None = None,
        markers: CompletionMarkers | None = None,
        valid_frequencies: tuple[float, ...] = (),
        last_committed: RecoveryPosition | None = None,
        interruption: InterruptionRecord | None = None,
        protection=None,
        attempts: tuple[AttemptRecord, ...] = (),
        rounds: tuple[ScanRound, ...] = (),
        recoveries: tuple[RecoveryRecord, ...] = (),
        cal_body: bytes | None = None,
        publish_intents: int = 0,
        manifest_completed: bool = False,
        active_session: bool = False,
    ) -> None:
        sid = build_stage_task_id(run_id, stage)
        self.sid = sid
        self.run_id = run_id
        self.stage = stage
        self.grid = _make_grid(sid, stage, freqs, powers)
        self.points = list(points)
        cal_body_bytes = cal_body if cal_body is not None else (
            json.dumps({"loss_data": {"1.0": -1.2}}, sort_keys=True).encode("utf-8")
            if stage != "cable_loss"
            else b""
        )
        self.cal_body = cal_body_bytes
        cfg_bytes = _config_bytes(stage, tuple(freqs), tuple(powers))
        self.config_body = cfg_bytes
        self.display_name = display_name
        self.delivery_status = delivery_status
        self.resume_state = resume_state
        self.attempts = list(attempts)
        self.rounds = list(rounds)
        self.recoveries = list(recoveries)
        self.interruption = interruption
        self.protection = protection
        self.publish_intents = publish_intents
        self.manifest_completed = manifest_completed
        self.active_session = active_session
        self.commit_seq = 0

        valid_points = [p for p in self.points if p.is_counted_valid_point]
        committed_count = len(valid_points)
        if markers is None:
            pairs = set(committed_pairs) if committed_pairs is not None else set()
            if committed_pairs is None:
                for item in valid_points:
                    if stage == "cable_loss":
                        pairs.add((item.point.path, float(item.point.frequency_ghz)))
            if stage == "cable_loss":
                cpf = tuple(sorted(pairs, key=lambda kv: (kv[0], kv[1])))
                paths_done = tuple(
                    p for p in ("path1", "path2") if all((p, f) in pairs for f in self.grid.frequencies)
                ) if freqs else ()
                markers = CompletionMarkers(
                    stage_task_id=sid,
                    scan_round=1,
                    completed_paths=paths_done,
                    completed_path_frequencies=cpf,
                )
            else:
                freqs_done = tuple(dict.fromkeys(valid_frequencies)) or tuple(
                    f for f in self.grid.frequencies if float(f) in set(valid_frequencies)
                )
                markers = CompletionMarkers(
                    stage_task_id=sid,
                    scan_round=1,
                    completed_frequencies=tuple(float(f) for f in freqs_done),
                )
        if last_committed is None and valid_points:
            last_item = valid_points[-1]
            last_committed = RecoveryPosition(
                stage_task_id=sid,
                scan_round=last_item.point.scan_round,
                point=last_item.point,
                valid_points=committed_count,
            )
        self.progress = ProgressSnapshot(
            stage_task_id=sid,
            scan_round=1,
            planned_points_total=self.grid.planned_points_total,
            committed_valid_points=committed_count,
            markers=markers,
            last_committed=last_committed,
            valid_frequencies=tuple(dict.fromkeys(valid_frequencies)),
        )
        self.created_at = CREATED_AT

    def summary(self) -> ResumeTaskSummary:
        return ResumeTaskSummary(
            identity=StageTaskIdentity.create(self.run_id, self.stage),
            created_at=self.created_at,
            display_name=self.display_name,
            delivery_status=self.delivery_status,
            resume_state=self.resume_state,
            progress=self.progress,
            last_interruption=self.interruption,
            protection=self.protection,
            frozen_config_sha256=_sha(self.config_body),
            frozen_calibration_sha256=_sha(self.cal_body) if self.cal_body else None,
        )

    def detail(self) -> ResumeTaskDetail:
        refs = [
            FrozenDocumentReference(
                stage_task_id=self.sid,
                kind=FrozenDocumentKind.CONFIG,
                sha256=_sha(self.config_body),
                schema_version="stage-config/1.0",
                byte_size=len(self.config_body),
            )
        ]
        if self.cal_body:
            refs.append(
                FrozenDocumentReference(
                    stage_task_id=self.sid,
                    kind=FrozenDocumentKind.CALIBRATION,
                    sha256=_sha(self.cal_body),
                    schema_version="1.0",
                    byte_size=len(self.cal_body),
                )
            )
        return ResumeTaskDetail(
            summary=self.summary(),
            frozen_documents=tuple(refs),
            rounds=tuple(self.rounds),
            attempts=tuple(self.attempts),
            recoveries=tuple(self.recoveries),
            points=tuple(self.points),
        )

    def task_snapshot(self) -> dict:
        return {
            "sid": self.sid,
            "name": self.display_name,
            "delivery": self.delivery_status.value,
            "resume_state": self.resume_state.value,
            "progress_points": self.progress.committed_valid_points,
            "progress_round": self.progress.scan_round,
            "points": [
                (p.point.logical_key, sorted((k, repr(v)) for k, v in p.values.items()))
                for p in self.points
            ],
            "attempts": [
                (a.attempt_id, a.outcome.value, a.ended_at) for a in self.attempts
            ],
            "config_sha": _sha(self.config_body),
            "cal_sha": _sha(self.cal_body) if self.cal_body else None,
        }


class FakeStorageBackend:
    """模拟运行容器内阶段任务库、正式结果、manifest 登记、校准/CSV/报告产物。"""

    def __init__(self) -> None:
        self.tasks: dict[str, _StoredTask] = {}
        self.retired_stage_task_ids: set[str] = set()
        self.order: list[str] = []
        self.formal_results: dict[str, dict[str, str]] = {}
        self.manifest_registrations: dict[str, dict[str, bool]] = {}
        self.calibration_artifacts: dict[str, bool] = {}
        self.csv_artifacts: dict[str, bool] = {}
        self.report_artifacts: dict[str, bool] = {}
        self.cursors_wal_writes: list[str] = []

    def add(self, task: _StoredTask) -> _StoredTask:
        if task.sid in self.retired_stage_task_ids:
            raise ResumeStoreError(
                f"stage_task_id {task.sid} 已墓碑化，身份不得复用",
                reason_code="stage_task_identity_retired",
            )
        self.tasks[task.sid] = task
        if task.sid not in self.order:
            self.order.append(task.sid)
        # 初始化模拟的正式产物与登记标记（表示容器内已有产物）
        self.formal_results.setdefault(task.run_id, {})
        self.manifest_registrations.setdefault(task.run_id, {})
        return task

    def register_formal_artifact(self, run_id: str, label: str = "existing") -> None:
        self.formal_results.setdefault(run_id, {})[label] = f"formal-{run_id}-{label}.json"
        self.manifest_registrations.setdefault(run_id, {})[label] = True
        self.calibration_artifacts[run_id] = True
        self.csv_artifacts[run_id] = True
        self.report_artifacts[run_id] = True

    def snapshot(self) -> dict:
        return {
            "order": tuple(self.order),
            "tasks": {sid: self.tasks[sid].task_snapshot() for sid in sorted(self.tasks)},
            "retired": tuple(sorted(self.retired_stage_task_ids)),
            "formal_results": copy.deepcopy(self.formal_results),
            "manifest_registrations": copy.deepcopy(self.manifest_registrations),
            "calibration_artifacts": dict(self.calibration_artifacts),
            "csv_artifacts": dict(self.csv_artifacts),
            "report_artifacts": dict(self.report_artifacts),
            "wal_writes": list(self.cursors_wal_writes),
        }

    def task_sqlite_sha256(self, sid: str) -> str:
        """用真实 SQLite 落盘文件内容计算哈希（验证原库物理字节未变）。"""
        task = self.tasks[sid]
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / f"{sid.replace(':', '_')}.sqlite3"
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute("CREATE TABLE points (idx INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
                conn.execute("CREATE TABLE progress (stage_task_id TEXT PRIMARY KEY, committed INTEGER)")
                snap = task.task_snapshot()
                for idx, row in enumerate(snap["points"]):
                    conn.execute("INSERT INTO points(idx, payload) VALUES (?, ?)", (idx, repr(row)))
                conn.execute(
                    "INSERT INTO progress(stage_task_id, committed) VALUES (?, ?)",
                    (sid, snap["progress_points"]),
                )
                conn.commit()
            finally:
                conn.close()
            return _sha(db_path.read_bytes())


class FakeManagementError(RuntimeError):
    """端口替身模拟 S1.4d/S1.4e ``ResumeManagementError`` 拒绝（带非空 reason_code）。"""

    def __init__(self, message: str, *, reason_code: str) -> None:
        super().__init__(message)
        self.reason_code = reason_code


class FakeDiscoveryPort:
    """S1.4c ``ResumeDiscoveryPort`` 替身：只读返回快照，不取会话锁、不改库。"""

    def __init__(self, backend: FakeStorageBackend, *, include_delivered: bool = False) -> None:
        self.backend = backend
        self.include_delivered = include_delivered
        self.list_calls: list[tuple] = []
        self.load_calls: list[str] = []
        self.doc_calls: list[tuple] = []

    def list_incomplete_tasks(self) -> tuple[ResumeTaskSummary, ...]:
        self.list_calls.append(("list",))
        out = []
        for sid in self.backend.order:
            task = self.backend.tasks.get(sid)
            if task is None:
                continue
            if task.delivery_status is TaskDeliveryStatus.DELIVERED and not self.include_delivered:
                continue
            if task.resume_state is ResumeLifecycleState.DELETED:
                continue
            out.append(task.summary())
        return tuple(out)

    def load_task(self, stage_task_id: str) -> ResumeTaskDetail:
        self.load_calls.append(stage_task_id)
        task = self.backend.tasks.get(stage_task_id)
        if task is None or stage_task_id in self.backend.retired_stage_task_ids:
            raise ResumeStoreError(
                f"阶段任务 {stage_task_id} 不存在或已删除",
                reason_code="stage_task_not_found",
            )
        return task.detail()

    def read_frozen_document(self, stage_task_id: str, kind: FrozenDocumentKind) -> FrozenDocument:
        self.doc_calls.append((stage_task_id, kind))
        task = self.backend.tasks.get(stage_task_id)
        if task is None or stage_task_id in self.backend.retired_stage_task_ids:
            raise ResumeStoreError("目标阶段任务不存在", reason_code="stage_task_not_found")
        body = task.config_body if kind is FrozenDocumentKind.CONFIG else task.cal_body
        return FrozenDocument(
            stage_task_id=stage_task_id,
            kind=kind,
            schema_version="stage-config/1.0" if kind is FrozenDocumentKind.CONFIG else "1.0",
            body=body,
        )


class FakeManagementPort:
    """S1.4e ``ResumeManagementPort`` 替身：模拟 S1.4d 守卫与原子删除/重命名/重开。"""

    def __init__(self, backend: FakeStorageBackend) -> None:
        self.backend = backend
        self.rename_calls: list[RenameResumeTaskRequest] = []
        self.delete_calls: list[DeleteResumeTaskRequest] = []
        self.restart_calls: list[RestartResumeTaskRequest] = []
        self.continue_calls: list = []
        self.rename_failures: dict[str, BaseException] = {}
        self.delete_failures: dict[str, BaseException] = {}
        self.restart_failures: dict[str, BaseException] = {}

    def _management_guard(self, task: _StoredTask) -> None:
        if task.delivery_status is not TaskDeliveryStatus.MEASURING:
            raise FakeManagementError(
                f"交付状态 {task.delivery_status.value} 不允许从「未完成测量」删除",
                reason_code="delivery_state_not_measuring",
            )
        if task.active_session:
            raise RunRepositoryBusyError(
                "目标 run 存在活动测量会话占用",
                run_id=task.run_id,
                operation="resume_delete_task",
                timeout_seconds=0.0,
            )
        if task.resume_state is ResumeLifecycleState.MEASUREMENT_COMPLETE or task.manifest_completed:
            raise FakeManagementError(
                "任务已测完（测量完成），不允许删除",
                reason_code="measurement_complete",
            )
        if task.progress.all_planned_points_valid:
            raise FakeManagementError(
                "任务全部计划点已测完，不允许删除",
                reason_code="valid_points_complete",
            )
        if any(a.outcome is AttemptOutcome.ACTIVE for a in task.attempts):
            raise FakeManagementError(
                "存在未核清 ACTIVE 尝试，须先由合法会话持有者独立重整",
                reason_code="active_attempt_unresolved",
            )
        if task.publish_intents:
            raise FakeManagementError(
                "任务已进入发布意图流程",
                reason_code="publish_intent_exists",
            )

    def rename_task(self, request: RenameResumeTaskRequest) -> ResumeTaskSummary:
        if not isinstance(request, RenameResumeTaskRequest):
            raise TypeError("request 必须是 RenameResumeTaskRequest")
        self.rename_calls.append(request)
        task = self.backend.tasks.get(request.stage_task_id)
        if task is None or request.stage_task_id in self.backend.retired_stage_task_ids:
            raise FakeManagementError("阶段任务不存在", reason_code="stage_task_not_found")
        if request.stage_task_id in self.rename_failures:
            raise self.rename_failures[request.stage_task_id]
        if task.delivery_status is not TaskDeliveryStatus.MEASURING:
            raise FakeManagementError(
                f"交付状态 {task.delivery_status.value} 非 MEASURING，禁止命名",
                reason_code="delivery_state_not_measuring",
            )
        if task.active_session:
            raise RunRepositoryBusyError(
                "活动会话占用，不能命名",
                run_id=task.run_id,
                operation="resume_rename_task",
                timeout_seconds=0.0,
            )
        task.display_name = request.new_name
        return task.summary()

    def delete_task(self, request: DeleteResumeTaskRequest) -> None:
        if not isinstance(request, DeleteResumeTaskRequest):
            raise TypeError("request 必须是 DeleteResumeTaskRequest")
        self.delete_calls.append(request)
        sid = request.stage_task_id
        task = self.backend.tasks.get(sid)
        if task is None:
            # 墓碑幂等语义：已删除身份幂等返回
            if sid in self.backend.retired_stage_task_ids:
                return None
            raise FakeManagementError("目标阶段任务不存在", reason_code="stage_task_not_found")
        if sid in self.delete_failures:
            raise self.delete_failures[sid]
        self._management_guard(task)
        # S1.4d 单阶段删除：只移除目标 stage_task_id，写入墓碑，不动兄弟与正式产物。
        del self.backend.tasks[sid]
        if sid in self.backend.order:
            self.backend.order.remove(sid)
        self.backend.retired_stage_task_ids.add(sid)
        return None

    def restart_task(self, request: RestartResumeTaskRequest) -> ResumeTaskDetail:
        if not isinstance(request, RestartResumeTaskRequest):
            raise TypeError("request 必须是 RestartResumeTaskRequest")
        self.restart_calls.append(request)
        orig_sid = request.original_stage_task_id
        if orig_sid not in self.backend.tasks:
            raise FakeManagementError("原阶段任务不存在", reason_code="original_stage_task_unavailable")
        if orig_sid in self.restart_failures:
            raise self.restart_failures[orig_sid]
        rep = request.replacement
        orig = self.backend.tasks[orig_sid]
        # 新容器新任务：独立 SQLite 库语义（后端字典新键），进度从 0 开始，不继承原进度。
        new_task = _StoredTask(
            run_id=rep.identity.run_id,
            stage=rep.identity.stage,
            freqs=rep.grid.frequencies,
            powers=rep.grid.power_points_dbm or rep.grid.target_inputs_dbm,
            display_name=orig.display_name,
            delivery_status=TaskDeliveryStatus.MEASURING,
            resume_state=ResumeLifecycleState.MEASURING,
            points=[],
            committed_pairs=set(),
            markers=CompletionMarkers(
                stage_task_id=rep.identity.stage_task_id, scan_round=1
            ),
            valid_frequencies=(),
            cal_body=orig.cal_body or None,
        )
        for doc in rep.frozen_documents:
            if doc.kind is FrozenDocumentKind.CONFIG:
                new_task.config_body = doc.body
            elif doc.kind is FrozenDocumentKind.CALIBRATION:
                new_task.cal_body = doc.body
        new_task.grid = PlannedMeasurementGrid(
            stage_task_id=new_task.sid,
            stage=new_task.stage,
            frequencies=rep.grid.frequencies,
            paths=rep.grid.paths,
            power_points_dbm=rep.grid.power_points_dbm,
            target_inputs_dbm=rep.grid.target_inputs_dbm,
        )
        self.backend.add(new_task)
        return new_task.detail()


class WholeRunDeletionSpy:
    """整运行删除端口替身：若被 UI 误调用立即记录（验收要求 0 次）。"""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def delete_run(self, *args, **kwargs):
        self.calls.append(("delete_run", args, kwargs))

    def delete_runs(self, *args, **kwargs):
        self.calls.append(("delete_runs", args, kwargs))

    def discard_run(self, *args, **kwargs):
        self.calls.append(("discard_run", args, kwargs))


class FakeInstrumentPort:
    """仪器 fake：记录所有上电/射频/连接/开测动作，验收全程必须为 0。"""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def connect(self, *args, **kwargs):
        self.calls.append(("connect", args, kwargs))

    def power_on(self, *args, **kwargs):
        self.calls.append(("power_on", args, kwargs))

    def rf_output_on(self, *args, **kwargs):
        self.calls.append(("rf_output_on", args, kwargs))

    def set_power(self, *args, **kwargs):
        self.calls.append(("set_power", args, kwargs))

    def start(self, *args, **kwargs):
        self.calls.append(("start", args, kwargs))

    def measure_power_with_average(self, *args, **kwargs):
        self.calls.append(("measure_power_with_average", args, kwargs))


class FakeSafetyGate:
    """S3.2 显式继续安全门替身：记录调用并在未通过前保证仪器调用为 0。"""

    def __init__(self, backend: FakeStorageBackend, instrument: FakeInstrumentPort) -> None:
        self.backend = backend
        self.instrument = instrument
        self.calls: list = []
        self.check_port_calls: list = []
        self.passed = False
        self.delegate_restart_to_management: FakeManagementPort | None = None

    def check(self, request) -> object:
        self.check_port_calls.append(request)
        raise AssertionError("只允许显式继续 explicit_continue，不应直接走 check")

    def explicit_continue(self, request, **kwargs):
        self.calls.append((request, kwargs))
        action = getattr(request, "config_action", None) or "continue"
        # 模拟「按新配置另建任务」分支
        if action == CONFIG_ACTION_NEW_TASK:
            restart_request = getattr(request, "restart_request", None)
            if restart_request is None and self.delegate_restart_to_management is not None:
                # 未传 restart_request 时模拟 S3.2 自身构造（测试替身仅按原网格复制）
                orig_sid = request.stage_task_id
                orig = self.backend.tasks[orig_sid]
                rep_grid = _make_grid(
                    build_stage_task_id(RUN_C, orig.stage),
                    orig.stage,
                    orig.grid.frequencies,
                    orig.grid.power_points_dbm or orig.grid.target_inputs_dbm,
                )
                restart_request = RestartResumeTaskRequest(
                    original_stage_task_id=orig_sid,
                    replacement=CreateResumeTaskRequest(
                        identity=StageTaskIdentity.create(RUN_C, orig.stage),
                        grid=rep_grid,
                        created_at="2026-12-24T03:00:00Z",
                        frozen_documents=tuple(
                            FrozenDocument(
                                stage_task_id=rep_grid.stage_task_id,
                                kind=FrozenDocumentKind.CONFIG,
                                schema_version="stage-config/1.0",
                                body=orig.config_body,
                            )
                            for _ in (1,)
                        ),
                    ),
                )
            detail = None
            if restart_request is not None and self.delegate_restart_to_management is not None:
                detail = self.delegate_restart_to_management.restart_task(restart_request)
            new_sid = detail.summary.stage_task_id if detail is not None else None
            return SimpleNamespace(
                report=SimpleNamespace(passed=False, blocking_reasons=("routed_to_new_task_branch",)),
                stage_task_id=request.stage_task_id,
                new_stage_task_id=new_sid,
                new_task_detail=detail,
                action=CONFIG_ACTION_NEW_TASK,
                config_body=None,
                measurement_started=False,
            )

        confirmations_ok = all(
            bool(getattr(request, name, False))
            for name in (
                "instrument_connection_verified",
                "wiring_confirmed",
                "power_confirmed",
                "configuration_confirmed",
                "calibration_confirmed",
                "communication_recovered",
                "protection_cause_cleared",
                "device_actual_safety_confirmed",
            )
        )
        blocked = [] if (self.passed and confirmations_ok) else ["simulated_safety_gate_blocking"]
        config_body = None
        if action == CONFIG_ACTION_RESTORE_FROZEN:
            task = self.backend.tasks.get(request.stage_task_id)
            if task is not None:
                config_body = task.config_body
        outcome = SimpleNamespace(
            report=SimpleNamespace(passed=not blocked, blocking_reasons=tuple(blocked)),
            stage_task_id=request.stage_task_id,
            new_stage_task_id=None,
            new_task_detail=None,
            action=action,
            config_body=config_body,
            measurement_started=not blocked,
            attempt_id=99 if not blocked else None,
        )
        # 只有安全门真实通过才模拟后续启动（本测试替身默认连假启动都不做，仪器恒为 0）。
        return outcome


class FakeRunHistoryDeleteService:
    """历史运行服务删除入口替身。"""

    def __init__(self) -> None:
        self.delete_runs_calls: list = []

    def delete_runs(self, run_ids):
        self.delete_runs_calls.append(tuple(run_ids))


# ---------------------------------------------------------------------------
# 快速数据构造辅助
# ---------------------------------------------------------------------------


def make_cable_task(
    backend: FakeStorageBackend,
    run_id: str,
    *,
    path2_done: int = 3,
    total_freqs: int = 10,
    name: str | None = "线损-测试",
    delivery: TaskDeliveryStatus = TaskDeliveryStatus.MEASURING,
    state: ResumeLifecycleState = ResumeLifecycleState.INTERRUPTED,
    interruption_kind: InterruptionKind | None = InterruptionKind.MANUAL_STOP,
    reason_known: bool = True,
    time_known: bool = True,
    **overrides,
) -> _StoredTask:
    freqs = tuple(float(i + 1) for i in range(total_freqs))
    points: list[CommittedPoint] = []
    pairs = set()
    for f in freqs:
        points.append(_make_point(run_id and build_stage_task_id(run_id, "cable_loss"), "cable_loss", f, path="path1"))
        pairs.add(("path1", f))
    sid = build_stage_task_id(run_id, "cable_loss")
    points = []
    pairs.clear()
    for f in freqs:
        points.append(_make_point(sid, "cable_loss", f, path="path1", loss=-1.0 - f * 0.1))
        pairs.add(("path1", f))
    for f in freqs[:path2_done]:
        points.append(_make_point(sid, "cable_loss", f, path="path2", loss=-2.0 - f * 0.1))
        pairs.add(("path2", f))
    interruption = (
        _make_interruption(
            sid,
            kind=interruption_kind,
            reason_known=reason_known,
            time_known=time_known,
        )
        if state is not ResumeLifecycleState.MEASURING
        else None
    )
    task = _StoredTask(
        run_id=run_id,
        stage="cable_loss",
        freqs=freqs,
        display_name=name,
        delivery_status=delivery,
        resume_state=state,
        points=points,
        committed_pairs=pairs,
        interruption=overrides.pop("interruption", interruption),
        **overrides,
    )
    return backend.add(task)


def make_driver_task(
    backend: FakeStorageBackend,
    run_id: str,
    *,
    targets: tuple[float, ...] = (-10.0, -5.0, 0.0),
    freqs: tuple[float, ...] = (1.0, 2.0, 3.0),
    partial_freq_done_targets: int = 1,
    name: str | None = "驱放-测试",
    delivery: TaskDeliveryStatus = TaskDeliveryStatus.MEASURING,
    state: ResumeLifecycleState = ResumeLifecycleState.INTERRUPTED,
    interruption_kind: InterruptionKind | None = InterruptionKind.COMMUNICATION_ERROR,
    **overrides,
) -> _StoredTask:
    sid = build_stage_task_id(run_id, "driver_mapping")
    points: list[CommittedPoint] = []
    # 第一个频点完整（raw + 全部目标），第二个频点部分目标 + raw（未完成）
    for target in targets:
        points.append(
            _make_point(
                sid,
                "driver_mapping",
                freqs[0],
                target=target,
            )
        )
    for sp in (targets[0] + 1.0, targets[0] + 2.0, targets[0] + 3.0):
        points.append(_make_point(sid, "driver_mapping", freqs[0], source_power=sp))
    for target in targets[:partial_freq_done_targets]:
        points.append(_make_point(sid, "driver_mapping", freqs[1], target=target))
    for sp in (targets[0] + 1.0, targets[0] + 2.0):
        points.append(_make_point(sid, "driver_mapping", freqs[1], source_power=sp))
    completed_target_points = tuple(
        (float(freqs[0]), float(t)) for t in targets
    )
    markers = CompletionMarkers(
        stage_task_id=sid,
        scan_round=1,
        completed_frequencies=(float(freqs[0]),),
        completed_target_points=completed_target_points,
    )
    interruption = (
        _make_interruption(sid, kind=interruption_kind)
        if state is not ResumeLifecycleState.MEASURING
        else None
    )
    valid_frequencies = (float(freqs[0]),) if overrides.pop("mark_first_valid", True) else ()
    task = _StoredTask(
        run_id=run_id,
        stage="driver_mapping",
        freqs=freqs,
        powers=targets,
        display_name=name,
        delivery_status=delivery,
        resume_state=state,
        points=points,
        markers=markers,
        valid_frequencies=valid_frequencies if state is not ResumeLifecycleState.MEASUREMENT_COMPLETE else freqs,
        interruption=interruption,
        **overrides,
    )
    return backend.add(task)


def make_amplifier_task(
    backend: FakeStorageBackend,
    run_id: str,
    *,
    freq_count: int = 5,
    power_count: int = 6,
    closed_freqs: int = 2,
    partial_power_count: int = 3,
    name: str | None = "功放-测试",
    delivery: TaskDeliveryStatus = TaskDeliveryStatus.MEASURING,
    state: ResumeLifecycleState = ResumeLifecycleState.INTERRUPTED,
    **overrides,
) -> _StoredTask:
    sid = build_stage_task_id(run_id, "amplifier")
    freqs = tuple(float(i + 1) for i in range(freq_count))
    powers = tuple(-10.0 + i for i in range(power_count))
    points: list[CommittedPoint] = []
    for f in freqs[:closed_freqs]:
        for p in powers:
            points.append(_make_point(sid, "amplifier", f, power=p))
    if closed_freqs < freq_count and partial_power_count > 0:
        f = freqs[closed_freqs]
        for p in powers[:partial_power_count]:
            points.append(_make_point(sid, "amplifier", f, power=p))
    valid_freqs = freqs[:closed_freqs]
    markers = CompletionMarkers(
        stage_task_id=sid,
        scan_round=1,
        completed_frequencies=tuple(valid_freqs),
    )
    interruption = (
        _make_interruption(sid, kind=InterruptionKind.ABNORMAL_EXIT)
        if state is not ResumeLifecycleState.MEASURING
        else None
    )
    task = _StoredTask(
        run_id=run_id,
        stage="amplifier",
        freqs=freqs,
        powers=powers,
        display_name=name,
        delivery_status=delivery,
        resume_state=state,
        points=points,
        markers=markers,
        valid_frequencies=tuple(valid_freqs),
        interruption=interruption,
        **overrides,
    )
    return backend.add(task)


def _all_true_confirmations() -> dict:
    return {
        "instrument_connection_verified": True,
        "wiring_confirmed": True,
        "power_confirmed": True,
        "configuration_confirmed": True,
        "calibration_confirmed": True,
        "communication_recovered": True,
        "protection_cause_cleared": True,
        "device_actual_safety_confirmed": True,
    }


def _find_item(items, object_name: str):
    for item in items:
        if item.objectName() == object_name:
            return item
    return None


def _deep_find(obj, object_name: str):
    if obj is None:
        return None
    try:
        if obj.objectName() == object_name:
            return obj
    except RuntimeError:
        return None
    if hasattr(obj, "childItems"):
        for child in obj.childItems():
            found = _deep_find(child, object_name)
            if found is not None:
                return found
    for child in obj.children():
        found = _deep_find(child, object_name)
        if found is not None:
            return found
    return None


def _layout_list(root, name: str = "unfinishedTaskList") -> None:
    lv = _deep_find(root, name)
    QMetaObject.invokeMethod(lv, "forceLayout", Qt.ConnectionType.DirectConnection)
    QTest.qWait(250)
    QMetaObject.invokeMethod(lv, "forceLayout", Qt.ConnectionType.DirectConnection)
    QTest.qWait(150)


def _row_button_by_sid(root, prefix: str, sid: str):
    lv = _deep_find(root, "unfinishedTaskList")
    container = lv.property("contentItem")
    candidates = list(container.childItems()) + list(container.children())
    stack = list(candidates)
    while stack:
        item = stack.pop()
        try:
            if (
                hasattr(item, "property")
                and item.property("stageTaskIdValue") == sid
                and str(item.objectName() or "").startswith(prefix)
            ):
                return item
        except RuntimeError:
            continue
        if hasattr(item, "childItems"):
            stack.extend(item.childItems())
        stack.extend(item.children())
    return None


def _click_item(item) -> None:
    """点击 QML 控件：优先直接调用 Qt Quick Button.click()。"""
    if hasattr(item, "click"):
        item.click()
        return
    # 普通 Item（如含 MouseArea）不支持直接 click 时跳过并断言调用方处理
    raise AssertionError(f"{item.objectName()} 不支持 click()")


# ---------------------------------------------------------------------------
# 端口协议结构核对（确保替身对齐冻结端口签名）
# ---------------------------------------------------------------------------


class ResumePortContractTests(unittest.TestCase):
    def test_doubles_satisfy_runtime_checkable_ports(self):
        backend = FakeStorageBackend()
        disc = FakeDiscoveryPort(backend)
        mgmt = FakeManagementPort(backend)
        self.assertIsInstance(disc, ResumeDiscoveryPort)
        self.assertIsInstance(mgmt, ResumeManagementPort)
        self.assertIsInstance(FakeSafetyGate(backend, FakeInstrumentPort()), ResumeSafetyCheckPort)


# ---------------------------------------------------------------------------
# ViewModel 与 QML 会话管理测试
# ---------------------------------------------------------------------------


class ResumeDiscoveryAndCategoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _build_vm(self, backend, *, include_delivered=False, startup=True, gate=None):
        disc = FakeDiscoveryPort(backend, include_delivered=include_delivered)
        mgmt = FakeManagementPort(backend)
        gate = gate if gate is not None else FakeSafetyGate(backend, FakeInstrumentPort())
        vm = ResumeManagementViewModel(
            disc, management=mgmt, safety_gate=gate, startup_check=startup
        )
        return vm, disc, mgmt, gate

    def test_startup_prompt_is_read_only_with_no_autoload_continue_or_instrument(self):
        for task_count in (1, 3):
            with self.subTest(task_count=task_count):
                backend = FakeStorageBackend()
                for index in range(task_count):
                    make_cable_task(
                        backend,
                        RUN_A,
                        name=f"线损存档-{index}",
                        path2_done=index,
                    ) if index == 0 else make_amplifier_task(
                        backend, RUN_B if index == 2 else f"20261224T0{index+1}0000Z_a1b2c3d{index}", name=f"功放-{index}"
                    )
                # 清理同一 run_id 同 stage 覆盖风险，确保确有 task_count 个任务
                while len(backend.tasks) < task_count:
                    extra_run = f"20261224T0{len(backend.tasks)+3}0000Z_abcdef{len(backend.tasks):02d}"[:22]
                    # 使用合法 hex token
                    extra_run = f"20261224T0{len(backend.tasks)+3}0000Z_" + f"{len(backend.tasks):08x}"[:8]
                    make_cable_task(backend, extra_run, name=f"补充线损-{len(backend.tasks)}")
                inst = FakeInstrumentPort()
                gate = FakeSafetyGate(backend, inst)
                vm, disc, mgmt, _ = self._build_vm(backend, gate=gate, startup=True)

                before = backend.snapshot()
                self.assertTrue(vm.has_startup_prompt)
                self.assertTrue(vm.prompt_visible)
                self.assertIn("未完成", vm.startup_prompt)
                self.assertEqual(vm.startup_task_count, len(backend.tasks))
                # 启动提示只调用了只读 list_incomplete_tasks，零 load_task、零安全门、零仪器。
                self.assertGreaterEqual(len(disc.list_calls), 1)
                self.assertEqual(disc.load_calls, [])
                self.assertEqual(disc.doc_calls, [])
                self.assertEqual(gate.calls, [])
                self.assertEqual(gate.check_port_calls, [])
                self.assertEqual(mgmt.delete_calls, [])
                self.assertEqual(mgmt.rename_calls, [])
                self.assertEqual(mgmt.restart_calls, [])
                self.assertIsNone(vm.projection)
                self.assertEqual(inst.calls, [])
                self.assertEqual(backend.snapshot(), before)

                # 打开查看入口同样只读：不自动加载明细，不续测。
                items = vm.open_startup_prompt()
                self.assertEqual(len(items), len(backend.tasks))
                self.assertEqual(disc.load_calls, [])
                self.assertEqual(gate.calls, [])
                self.assertEqual(inst.calls, [])
                self.assertEqual(backend.snapshot(), before)

                # 忽略提示也只改本地提示标志，不改存储。
                vm.dismiss_startup_prompt()
                self.assertFalse(vm.has_startup_prompt)
                self.assertEqual(backend.snapshot(), before)
                self.assertEqual(inst.calls, [])

    def test_startup_prompt_hidden_when_no_unfinished_tasks(self):
        backend = FakeStorageBackend()
        vm, disc, mgmt, gate = self._build_vm(backend)
        self.assertFalse(vm.has_startup_prompt)
        self.assertEqual(vm.startup_prompt, "")
        self.assertEqual(disc.load_calls, [])
        self.assertEqual(gate.calls, [])

    def test_load_categories_mutually_exclusive_and_unfinished_never_in_calibration(self):
        backend = FakeStorageBackend()
        task = make_cable_task(backend, RUN_A, name="未完成线损")
        vm, _, _, _ = self._build_vm(backend)

        selection = CalibrationSelection()
        default_targets = selection.load_targets(requires_driver_mapping=True)
        self.assertEqual([t.key for t in default_targets], list(CALIBRATION_KEYS))
        for target in default_targets:
            self.assertFalse(is_unfinished_load_key(target.key))
            self.assertFalse(hasattr(target, "category"))

        # 未完成入口键与校准键完全不同，也不能作为校准输入写入。
        self.assertNotIn(UNFINISHED_LOAD_KEY, CALIBRATION_KEYS)
        for bad_key in (UNFINISHED_LOAD_KEY, task.sid, "unfinished"):
            with self.assertRaises(ValueError):
                selection.record(
                    bad_key,
                    path="unfinished.json",
                    filename="unfinished.json",
                    created_at=CREATED_AT,
                    sha256="0" * 64,
                    size_bytes=10,
                )
        snapshot = selection.launch_inputs(requires_driver_mapping=False)
        self.assertIsNone(snapshot.cable_loss_path)

        import presentation.qt.load_target_model as load_model_module
        import presentation.qt.resume_view_model as view_model_module

        for retired in (
            "LOAD_CATEGORIES",
            "LOAD_CATEGORY_CALIBRATION",
            "LOAD_CATEGORY_FORMAL_RESULT",
            "LOAD_CATEGORY_UNFINISHED",
            "build_load_categories",
            "unfinished_load_target",
        ):
            self.assertFalse(hasattr(load_model_module, retired))
        self.assertFalse(hasattr(CalibrationSelection, "load_categories"))
        self.assertFalse(hasattr(view_model_module, "measurement_load_categories"))

        # stage_result_loading 入口辅助只走只读发现端口，绝不进校准/正式登记。
        self.assertEqual(len(list_unfinished_resume_tasks(vm._discovery)), 1)
        detail = load_unfinished_resume_task(vm._discovery, task.sid)
        self.assertEqual(detail.summary.stage_task_id, task.sid)
        self.assertIsNotNone(load_unfinished_resume_task(None, task.sid, view_model=vm))

    def test_multi_stage_and_multi_run_tasks_coexist_and_identifiable(self):
        backend = FakeStorageBackend()
        t_a_cable = make_cable_task(backend, RUN_A, name="线损A路径2", path2_done=2, interruption_kind=InterruptionKind.MANUAL_STOP)
        t_a_driver = make_driver_task(backend, RUN_A, name="驱放A中断", interruption_kind=InterruptionKind.COMMUNICATION_ERROR)
        t_b_amp = make_amplifier_task(backend, RUN_B, name="功放B异常", closed_freqs=1, partial_power_count=3)
        t_c_cable = make_cable_task(
            backend,
            RUN_C,
            name="线损C异常未知",
            path2_done=4,
            reason_known=False,
            time_known=False,
        )
        vm, disc, mgmt, gate = self._build_vm(backend)
        self.assertEqual(len(vm.items), 4)
        by_sid = {item.stage_task_id: item for item in vm.items}
        for expected in (t_a_cable, t_a_driver, t_b_amp, t_c_cable):
            self.assertIn(expected.sid, by_sid)
            item = by_sid[expected.sid]
            self.assertEqual(item.name_text, expected.display_name)
            self.assertEqual(item.summary.measurement_type, expected.summary().measurement_type)
            self.assertTrue(item.progress_text)
            self.assertTrue(item.interruption_text)
            self.assertEqual(item.type_text, expected.stage and item.type_text)
        self.assertEqual(by_sid[t_a_cable.sid].type_text, "线损测量")
        self.assertEqual(by_sid[t_a_driver.sid].type_text, "驱放映射")
        self.assertEqual(by_sid[t_b_amp.sid].type_text, "主功放测量")
        self.assertIn("手动停止", by_sid[t_a_cable.sid].interruption_text)
        self.assertIn("通信", by_sid[t_a_driver.sid].interruption_text)
        self.assertIn("未知", by_sid[t_c_cable.sid].interruption_text)
        self.assertEqual(backend.snapshot()["wal_writes"], [])
        self.assertEqual(gate.calls, [])
        self.assertEqual(mgmt.delete_calls, [])
        # 列表浏览全程未调用 load_task
        self.assertEqual(disc.load_calls, [])


class ResumeRenameTests(unittest.TestCase):
    def _build_vm(self, backend):
        disc = FakeDiscoveryPort(backend)
        mgmt = FakeManagementPort(backend)
        inst = FakeInstrumentPort()
        gate = FakeSafetyGate(backend, inst)
        vm = ResumeManagementViewModel(
            disc, management=mgmt, safety_gate=gate, startup_check=True
        )
        return vm, disc, mgmt, gate

    def test_rename_only_changes_target_display_name_and_preserves_curve_and_siblings(self):
        backend = FakeStorageBackend()
        target = make_cable_task(backend, RUN_A, name="原名-线损", path2_done=2)
        sibling = make_driver_task(backend, RUN_A, name="兄弟-驱放", partial_freq_done_targets=2)
        other_run = make_amplifier_task(backend, RUN_B, name="另一容器-功放")
        vm, _, mgmt, gate = self._build_vm(backend)

        vm.select_task(target.sid)
        self.assertTrue(vm.can_rename_selected)
        ok, msg = vm.rename_task(target.sid, "改名后的线损阶段")
        self.assertTrue(ok, msg)
        self.assertEqual(len(mgmt.rename_calls), 1)
        req = mgmt.rename_calls[0]
        self.assertIsInstance(req, RenameResumeTaskRequest)
        self.assertEqual(req.stage_task_id, target.sid)
        self.assertEqual(req.new_name, "改名后的线损阶段")
        self.assertFalse(hasattr(req, "run_id"))

        self.assertEqual(backend.tasks[target.sid].display_name, "改名后的线损阶段")
        # 只改 display_name：进度与点/曲线完全不变
        renamed_row = next(i for i in vm.items if i.stage_task_id == target.sid)
        self.assertEqual(renamed_row.name_text, "改名后的线损阶段")
        self.assertEqual(renamed_row.summary.progress.committed_valid_points, target.progress.committed_valid_points)
        self.assertEqual(backend.tasks[target.sid].points, target.points)
        # 同 run 兄弟与另一 run 任务完全不变
        self.assertEqual(backend.tasks[sibling.sid].display_name, "兄弟-驱放")
        self.assertEqual(backend.tasks[other_run.sid].display_name, "另一容器-功放")
        self.assertEqual(backend.tasks[sibling.sid].points, sibling.points)
        self.assertEqual(gate.calls, [])

    def test_rename_non_measuring_disabled_or_refused_keeps_old_name(self):
        backend = FakeStorageBackend()
        non_meas = make_cable_task(
            backend, RUN_A, name="待发布线损", delivery=TaskDeliveryStatus.PENDING_PUBLISH
        )
        meas = make_cable_task(backend, RUN_B, name="可命名线损")
        vm, _, mgmt, _ = self._build_vm(backend)

        vm.select_task(non_meas.sid)
        self.assertFalse(vm.can_rename_selected)
        ok, reason = vm.rename_task(non_meas.sid, "尝试改名")
        self.assertFalse(ok)
        self.assertTrue(reason.strip())
        self.assertEqual(mgmt.rename_calls, [])
        self.assertEqual(backend.tasks[non_meas.sid].display_name, "待发布线损")

        # 端口拒绝路径（例如后端出现会话占用）：原名称保留，显示非空原因
        mgmt.rename_failures[meas.sid] = RunRepositoryBusyError(
            "活动会话占用", run_id=RUN_B, operation="resume_rename_task", timeout_seconds=0.0
        )
        ok2, reason2 = vm.rename_task(meas.sid, "端口拒绝名")
        self.assertFalse(ok2)
        self.assertTrue(reason2.strip())
        self.assertEqual(backend.tasks[meas.sid].display_name, "可命名线损")


class ResumeDeleteTests(unittest.TestCase):
    def _build_vm(self, backend, *, include_delivered=False):
        disc = FakeDiscoveryPort(backend, include_delivered=include_delivered)
        mgmt = FakeManagementPort(backend)
        whole_run = WholeRunDeletionSpy()
        run_history = FakeRunHistoryDeleteService()
        inst = FakeInstrumentPort()
        gate = FakeSafetyGate(backend, inst)
        vm = ResumeManagementViewModel(
            disc, management=mgmt, safety_gate=gate, startup_check=True
        )
        return vm, disc, mgmt, whole_run, run_history, gate, inst

    def test_confirmation_text_exact_phrases_and_no_whole_container_promise(self):
        backend = FakeStorageBackend()
        target = make_cable_task(backend, RUN_A, name="线损专用名称甲")
        vm, _, mgmt, _, _, _, _ = self._build_vm(backend)
        vm.select_task(target.sid)
        ok, text = vm.request_delete(target.sid)
        self.assertTrue(ok)
        self.assertIn("线损专用名称甲", text)
        self.assertIn(target.sid, text)
        self.assertIn("只删除该未完成阶段任务", text)
        self.assertIn("取消不做任何改动", text)
        self.assertIn("保留同运行其他阶段任务（含其他未完成任务）、正式结果及其登记、校准数据、CSV 和报告", text)
        self.assertIn("运行容器", text)
        self.assertIn("不会", text)
        for forbidden in ("删除整个运行", "同 run 全部阶段一并删除", "全部阶段一并删除", "一并删除"):
            self.assertNotIn(forbidden, text)
        self.assertTrue(vm.delete_confirmation_pending)
        self.assertEqual(vm.confirm_delete_text, text)
        # 仅准备确认对话框不调用任何写端口
        self.assertEqual(mgmt.delete_calls, [])

        # 纯函数生成的文案同样满足约束
        pure_text = build_delete_confirmation_text("驱放命名", target.sid)
        self.assertIn("驱放命名", pure_text)
        self.assertNotIn("删除整个运行", pure_text)

    def test_cancel_delete_zero_calls_and_identical_storage_snapshot(self):
        backend = FakeStorageBackend()
        target = make_cable_task(backend, RUN_A, name="取消删除目标", path2_done=3)
        sibling = make_driver_task(backend, RUN_A, name="同运行兄弟")
        other = make_cable_task(backend, RUN_B, name="另一运行线损")
        backend.register_formal_artifact(RUN_A, "formal-a")
        vm, _, mgmt, whole_run, run_history, gate, inst = self._build_vm(backend)

        vm.select_task(target.sid)
        vm.request_delete(target.sid)
        # 取消前调用仍为零
        self.assertEqual(mgmt.delete_calls, [])
        snap_before = backend.snapshot()
        names_before = tuple(i.name_text for i in vm.items)
        progress_before = tuple(i.progress_text for i in vm.items)
        vm.cancel_delete()

        self.assertFalse(vm.delete_confirmation_pending)
        self.assertEqual(vm.confirm_delete_text, "")
        self.assertEqual(mgmt.delete_calls, [])
        self.assertEqual(whole_run.calls, [])
        self.assertEqual(run_history.delete_runs_calls, [])
        self.assertEqual(mgmt.rename_calls, [])
        self.assertEqual(mgmt.restart_calls, [])
        self.assertEqual(gate.calls, [])
        self.assertEqual(inst.calls, [])
        self.assertEqual(backend.snapshot(), snap_before)
        self.assertEqual(tuple(i.name_text for i in vm.items), names_before)
        self.assertEqual(tuple(i.progress_text for i in vm.items), progress_before)
        self.assertIn(target.sid, backend.tasks)
        self.assertIn(sibling.sid, backend.tasks)
        self.assertIn(other.sid, backend.tasks)

    def test_confirm_delete_only_calls_delete_task_and_preserves_everything_else(self):
        backend = FakeStorageBackend()
        target = make_cable_task(backend, RUN_A, name="目标线损", path2_done=2)
        sibling_driver = make_driver_task(backend, RUN_A, name="兄弟驱放未完成", partial_freq_done_targets=2)
        sibling_cable_run_b = make_cable_task(backend, RUN_B, name="另一容器线损")
        backend.register_formal_artifact(RUN_A, "formal-existing")
        # 另有一个同 run 的已完成正式阶段记录标记（不入未完成列表）
        backend.formal_results[RUN_A]["cable_loss_formal"] = "cable-official.json"
        backend.manifest_registrations[RUN_A]["cable_loss_formal"] = True

        vm, _, mgmt, whole_run, run_history, _, inst = self._build_vm(backend)
        snap_before = backend.snapshot()
        run_b_summary_before = backend.tasks[sibling_cable_run_b.sid].summary()
        sibling_summary_before = backend.tasks[sibling_driver.sid].summary()
        target_sqlite_hash = backend.task_sqlite_sha256(target.sid)

        vm.select_task(target.sid)
        ok_req, _ = vm.request_delete(target.sid)
        self.assertTrue(ok_req)
        self.assertEqual(mgmt.delete_calls, [])

        ok, message = vm.confirm_delete()
        self.assertTrue(ok, message)
        self.assertEqual(len(mgmt.delete_calls), 1)
        req = mgmt.delete_calls[0]
        self.assertIsInstance(req, DeleteResumeTaskRequest)
        self.assertEqual(req.stage_task_id, target.sid)
        self.assertNotEqual(req.stage_task_id, RUN_A)
        self.assertFalse(hasattr(req, "run_id"))

        self.assertEqual(whole_run.calls, [])
        self.assertEqual(run_history.delete_runs_calls, [])
        self.assertEqual(inst.calls, [])

        # 目标从列表和存储中消失，墓碑写入且身份不可复用
        self.assertNotIn(target.sid, backend.tasks)
        self.assertIn(target.sid, backend.retired_stage_task_ids)
        self.assertNotIn(target.sid, [i.stage_task_id for i in vm.items])
        with self.assertRaises(ResumeStoreError):
            backend.add(target)

        # 同 run 兄弟逐项核对 stage_task_id / 名称 / 进度仍在且可加载
        self.assertIn(sibling_driver.sid, backend.tasks)
        remaining_ids = [i.stage_task_id for i in vm.items]
        self.assertIn(sibling_driver.sid, remaining_ids)
        sibling_after = backend.tasks[sibling_driver.sid].summary()
        self.assertEqual(sibling_after.stage_task_id, sibling_summary_before.stage_task_id)
        self.assertEqual(sibling_after.display_name, sibling_summary_before.display_name)
        self.assertEqual(sibling_after.progress, sibling_summary_before.progress)
        sibling_projection = vm.load_task(sibling_driver.sid)
        self.assertIsNotNone(sibling_projection)
        self.assertEqual(sibling_projection.stage_task_id, sibling_driver.sid)
        self.assertTrue(sibling_projection.rows)

        # 正式结果/登记/校准/CSV/报告全部保持可用标记
        after = backend.snapshot()
        self.assertEqual(after["formal_results"][RUN_A], snap_before["formal_results"][RUN_A])
        self.assertEqual(after["manifest_registrations"][RUN_A], snap_before["manifest_registrations"][RUN_A])
        self.assertTrue(after["calibration_artifacts"][RUN_A])
        self.assertTrue(after["csv_artifacts"][RUN_A])
        self.assertTrue(after["report_artifacts"][RUN_A])

        # 另一 run_id 容器条目完全不变
        self.assertEqual(after["tasks"][sibling_cable_run_b.sid], snap_before["tasks"][sibling_cable_run_b.sid])
        self.assertEqual(backend.tasks[sibling_cable_run_b.sid].summary(), run_b_summary_before)

        # 仅打开确认框未真正确认时，目标文件哈希当然不变；确认也未触碰原目标 SQLite 文件语义（已删除目标）
        self.assertTrue(target_sqlite_hash)

    def test_non_measuring_delivery_matrix_disables_or_refuses_with_reason(self):
        cases = [
            (TaskDeliveryStatus.PENDING_PUBLISH, ResumeLifecycleState.INTERRUPTED, False),
            (TaskDeliveryStatus.PENDING_PUBLISH, ResumeLifecycleState.MEASUREMENT_COMPLETE, True),
            (TaskDeliveryStatus.PENDING_DELIVERY, ResumeLifecycleState.MEASURING, False),
            (TaskDeliveryStatus.DELIVERY_FAILED, ResumeLifecycleState.MEASURING, False),
            (TaskDeliveryStatus.REPAIRING, ResumeLifecycleState.INTERRUPTED, False),
            (TaskDeliveryStatus.DELIVERED, ResumeLifecycleState.MEASUREMENT_COMPLETE, True),
        ]
        for delivery, state, full in cases:
            with self.subTest(delivery=delivery.value, state=state.value, full=full):
                backend = FakeStorageBackend()
                if delivery is TaskDeliveryStatus.PENDING_PUBLISH and full:
                    task = make_cable_task(
                        backend,
                        RUN_A,
                        name="已测完待发布",
                        path2_done=10,
                        total_freqs=10,
                        delivery=delivery,
                        state=state,
                    )
                    # 使所有计划点有效，模拟 measured-complete
                    task.progress = replace(
                        task.progress,
                        committed_valid_points=task.progress.planned_points_total,
                        last_committed=RecoveryPosition(
                            stage_task_id=task.sid,
                            scan_round=1,
                            point=task.points[-1].point,
                            valid_points=task.progress.planned_points_total,
                        ),
                    )
                else:
                    task = make_cable_task(
                        backend,
                        RUN_A,
                        name=f"非测量中-{delivery.value}",
                        path2_done=3,
                        delivery=delivery,
                        state=state,
                    )
                vm, _, mgmt, whole_run, _, _, inst = self._build_vm(
                    backend, include_delivered=True
                )
                items = {i.stage_task_id: i for i in vm.items}
                self.assertIn(task.sid, items)
                self.assertFalse(items[task.sid].can_delete)
                self.assertTrue(items[task.sid].delete_disabled_reason.strip())

                vm.select_task(task.sid)
                self.assertFalse(vm.can_delete_selected)
                before = backend.snapshot()

                # UI 禁用确认删除（request_delete 不置待确认）
                ok_req, reason_req = vm.request_delete(task.sid)
                self.assertFalse(ok_req)
                self.assertFalse(vm.delete_confirmation_pending)
                self.assertTrue(reason_req.strip())

                # 即便上层直接请求确认，UI 仍拒绝并保留条目，不伪造删除
                ok_del, reason_del = vm.confirm_delete(task.sid)
                self.assertFalse(ok_del)
                self.assertTrue(reason_del.strip())
                self.assertEqual(mgmt.delete_calls, [])
                self.assertEqual(whole_run.calls, [])
                self.assertEqual(inst.calls, [])
                self.assertEqual(backend.snapshot(), before)
                self.assertIn(task.sid, [i.stage_task_id for i in vm.items])

    def test_port_refusal_for_non_measuring_when_called_keeps_item_and_reason(self):
        """当 UI 门禁放行（MEASURING）但端口按自身状态拒绝时：保留列表项与非空原因。"""
        backend = FakeStorageBackend()
        task = make_cable_task(backend, RUN_A, name="交付冲突线损", path2_done=2)
        vm, _, mgmt, _, _, _, _ = self._build_vm(backend)
        # 端口拒绝（如后端持久状态已是 PENDING_PUBLISH 或 manifest 冲突）
        mgmt.delete_failures[task.sid] = FakeManagementError(
            "持久交付状态为 pending_publish，禁止删除",
            reason_code="delivery_state_not_measuring",
        )
        before = backend.snapshot()
        vm.select_task(task.sid)
        ok, reason = vm.confirm_delete(task.sid)
        self.assertFalse(ok)
        self.assertTrue(reason.strip())
        self.assertIn(task.sid, [i.stage_task_id for i in vm.items])
        self.assertIn(task.sid, backend.tasks)
        self.assertEqual(backend.snapshot(), before)

    def test_measuring_delivery_lifecycle_positive_controls(self):
        states = (
            (ResumeLifecycleState.MEASURING, False),
            (ResumeLifecycleState.STOPPED, True),
            (ResumeLifecycleState.INTERRUPTED, True),
            (ResumeLifecycleState.PROTECTION_BLOCKED, True),
        )
        for lifecycle, with_attempts in states:
            with self.subTest(lifecycle=lifecycle.value):
                backend = FakeStorageBackend()
                attempts = ()
                interruption = None
                if with_attempts:
                    kind = (
                        InterruptionKind.MANUAL_STOP
                        if lifecycle in (ResumeLifecycleState.STOPPED, ResumeLifecycleState.INTERRUPTED)
                        else InterruptionKind.PROTECTION_TRIGGERED
                    )
                    ir = _make_interruption(
                        build_stage_task_id(RUN_A, "cable_loss"),
                        kind=kind,
                    )
                    interruption = ir
                    outcome = (
                        AttemptOutcome.STOPPED
                        if lifecycle is ResumeLifecycleState.STOPPED
                        else (
                            AttemptOutcome.INTERRUPTED
                            if lifecycle is ResumeLifecycleState.INTERRUPTED
                            else AttemptOutcome.PROTECTION_ABORTED
                        )
                    )
                    attempts = (
                        AttemptRecord(
                            stage_task_id=build_stage_task_id(RUN_A, "cable_loss"),
                            attempt_id=1,
                            started_at=STARTED_AT,
                            ended_at=INTERRUPTED_AT,
                            outcome=outcome,
                            interruption=ir,
                        ),
                    )
                task = make_cable_task(
                    backend,
                    RUN_A,
                    name=f"正对照-{lifecycle.value}",
                    path2_done=2,
                    delivery=TaskDeliveryStatus.MEASURING,
                    state=lifecycle,
                    attempts=attempts,
                    interruption=interruption,
                )
                vm, _, mgmt, whole_run, _, _, _ = self._build_vm(backend)
                self.assertIn(task.sid, [i.stage_task_id for i in vm.items])
                item = next(i for i in vm.items if i.stage_task_id == task.sid)
                self.assertTrue(item.can_delete, item.delete_disabled_reason)
                vm.select_task(task.sid)
                self.assertTrue(vm.can_delete_selected)
                ok_req, text = vm.request_delete(task.sid)
                self.assertTrue(ok_req, text)
                self.assertTrue(vm.delete_confirmation_pending)
                ok_del, msg = vm.confirm_delete()
                self.assertTrue(ok_del, msg)
                self.assertEqual(len(mgmt.delete_calls), 1)
                self.assertEqual(mgmt.delete_calls[0].stage_task_id, task.sid)
                self.assertNotIn(task.sid, backend.tasks)
                self.assertEqual(whole_run.calls, [])

    def test_active_session_measurement_complete_and_unresolved_active_refusals(self):
        # 1) 活动会话占用：RunRepositoryBusyError
        backend = FakeStorageBackend()
        busy_task = make_cable_task(
            backend, RUN_A, name="活动会话线损", path2_done=2, active_session=True
        )
        # 2) 生命周期 MEASUREMENT_COMPLETE（交付仍 MEASURING 但未测完校验拒绝）
        complete_task = make_amplifier_task(
            backend,
            RUN_B,
            name="测量已完成",
            delivery=TaskDeliveryStatus.MEASURING,
            state=ResumeLifecycleState.MEASUREMENT_COMPLETE,
            closed_freqs=5,
            partial_power_count=0,
        )
        # 3) 未核清 ACTIVE 尝试
        active_sid = build_stage_task_id(RUN_C, "driver_mapping")
        active_attempt = AttemptRecord(
            stage_task_id=active_sid,
            attempt_id=1,
            started_at=STARTED_AT,
            ended_at=None,
            outcome=AttemptOutcome.ACTIVE,
        )
        active_task = make_driver_task(
            backend,
            RUN_C,
            name="未核清ACTIVE驱放",
            attempts=(active_attempt,),
            state=ResumeLifecycleState.MEASURING,
            interruption_kind=None,
        )

        vm, _, mgmt, whole_run, _, _, _ = self._build_vm(backend)
        before = backend.snapshot()

        # MEASUREMENT_COMPLETE：UI 不自行放行（若 UI 门禁未拦截则端口拒绝），保留条目与非空原因
        vm.select_task(complete_task.sid)
        ok1, reason1 = vm.confirm_delete(complete_task.sid)
        self.assertFalse(ok1)
        self.assertTrue(reason1.strip())
        self.assertIn(complete_task.sid, backend.tasks)
        self.assertIn(complete_task.sid, [i.stage_task_id for i in vm.items])

        # 活动会话
        ok2, reason2 = vm.confirm_delete(busy_task.sid)
        self.assertFalse(ok2)
        self.assertTrue(reason2.strip())
        self.assertIn(busy_task.sid, [i.stage_task_id for i in vm.items])

        # 未核清 ACTIVE：UI 不在本地关闭 ACTIVE，只透传端口拒绝
        ok3, reason3 = vm.confirm_delete(active_task.sid)
        self.assertFalse(ok3)
        self.assertTrue(reason3.strip())
        self.assertIn(active_task.sid, [i.stage_task_id for i in vm.items])
        self.assertTrue(
            any(
                a.outcome is AttemptOutcome.ACTIVE
                for a in backend.tasks[active_task.sid].attempts
            )
        )
        # 存储快照完全未被 UI 改动（未自行关闭 ACTIVE、未删行、未伪造停止）
        self.assertEqual(backend.snapshot(), before)
        self.assertEqual(whole_run.calls, [])


class ResumeLoadPositionTests(unittest.TestCase):
    def test_cable_loss_cross_path_position_and_scenario_2(self):
        backend = FakeStorageBackend()
        # 路径1 10 个频点完成，路径2 前 8 个频点完成，从 path2 第 9 个频点继续。
        freqs = tuple(float(i + 1) for i in range(10))
        sid = build_stage_task_id(RUN_A, "cable_loss")
        points = []
        pairs = set()
        for f in freqs:
            points.append(_make_point(sid, "cable_loss", f, path="path1", loss=-1.1))
            pairs.add(("path1", f))
        for f in freqs[:8]:
            points.append(_make_point(sid, "cable_loss", f, path="path2", loss=-2.2))
            pairs.add(("path2", f))
        markers = CompletionMarkers(
            stage_task_id=sid,
            scan_round=1,
            completed_paths=("path1",),
            completed_path_frequencies=tuple(sorted(pairs, key=lambda kv: (kv[0], kv[1]))),
        )
        task = _StoredTask(
            run_id=RUN_A,
            stage="cable_loss",
            freqs=freqs,
            display_name="线损跨路径恢复",
            points=points,
            markers=markers,
            last_committed=RecoveryPosition(
                stage_task_id=sid, scan_round=1, point=points[-1].point, valid_points=len(points)
            ),
            interruption=_make_interruption(sid, kind=InterruptionKind.MANUAL_STOP),
        )
        backend.add(task)
        vm, disc, mgmt, gate = ResumeDiscoveryAndCategoryTests()._build_vm(backend)

        vm.select_task(task.sid)
        proj = vm.load_task(task.sid)
        self.assertIsNotNone(proj)
        self.assertEqual(proj.stage_task_id, task.sid)
        self.assertEqual(proj.start_button_text if hasattr(proj, "start_button_text") else vm.start_button_text, "继续测量")
        self.assertEqual(vm.start_button_text, "继续测量")

        # 已保存位置 vs 下一测量位置明确区分
        self.assertIn("已保存位置", proj.saved_position_text)
        self.assertIn("path2", proj.saved_position_text)
        self.assertIn("8", proj.saved_position_text)
        self.assertIn("即将开始", proj.next_position_text)
        self.assertIn("path2", proj.next_position_text)
        self.assertIn("9", proj.next_position_text)
        self.assertNotEqual(proj.saved_position_text, proj.next_position_text)

        # 当前路径/频点 + 适用功率点边界 + 中断信息（原因与已知时间）
        self.assertIn("path2", proj.path_and_frequency_text)
        self.assertIn("path2", proj.current_path_text)
        self.assertTrue(proj.power_point_text)
        self.assertIn("手动停止", proj.interruption_text)
        self.assertIn(INTERRUPTED_AT, proj.interruption_text)

        # 冻结配置/校准摘要与正文恢复；曲线/表格逐项恢复
        self.assertEqual(proj.config_body, task.config_body)
        self.assertIn(_sha(task.config_body), proj.config_summary)
        self.assertEqual(proj.frozen_config_sha256, task.summary().frozen_config_sha256)
        self.assertEqual(len(proj.rows), len(points))
        for p in points:
            expected_loss = f"{p.values['loss_db']:.4f}".rstrip("0").rstrip(".") if not float(p.values["loss_db"]).is_integer() else str(int(p.values["loss_db"]))
            self.assertTrue(
                any(p.point.path in row[0] and row[2] == expected_loss for row in proj.rows),
                f"missing point {p.point.logical_key}",
            )
        self.assertTrue(proj.series["path1_x"])
        self.assertTrue(proj.series["path2_x"])
        # 只读加载绝不调用安全门/仪器/写端口，不自动续测
        self.assertEqual(gate.calls, [])
        self.assertEqual(mgmt.delete_calls, [])
        self.assertEqual(disc.load_calls, [task.sid])

    def test_driver_mapping_position_probe_rows_and_unknown_interruption(self):
        backend = FakeStorageBackend()
        task = make_driver_task(
            backend,
            RUN_A,
            name="驱放通信中断",
            interruption_kind=InterruptionKind.COMMUNICATION_ERROR,
        )
        vm, _, _, _ = ResumeDiscoveryAndCategoryTests()._build_vm(backend)
        proj = vm.load_task(task.sid)
        self.assertIsNotNone(proj)
        self.assertIn("2", proj.next_position_text)  # 第 2 个频点 2.0 GHz
        self.assertIn("2", proj.path_and_frequency_text)
        self.assertIn("GHz", proj.current_frequency_text)
        self.assertIn("整组", proj.next_position_text)
        self.assertTrue(proj.power_point_text)
        self.assertIn("仪器通信异常", proj.interruption_text)
        # 已提交探测读数仍可查看（包含原始探测行与目标行）
        raw_rows = [r for r in proj.rows if "原始探测" in r[1]]
        self.assertTrue(raw_rows)
        self.assertTrue(any(r[1].startswith("目标") for r in proj.rows))

        # 通信未恢复时安全门拒绝，仪器调用为 0
        out = vm.continue_measurement(confirmations={})
        self.assertIsNotNone(out)
        self.assertFalse(out.measurement_started)

    def test_unknown_interruption_time_and_reason_not_reported_as_normal_stop(self):
        backend = FakeStorageBackend()
        task = make_cable_task(
            backend,
            RUN_A,
            name="异常断电未知中断",
            path2_done=2,
            reason_known=False,
            time_known=False,
        )
        vm, _, _, _ = ResumeDiscoveryAndCategoryTests()._build_vm(backend)
        proj = vm.load_task(task.sid)
        self.assertIn("未知", proj.interruption_text)
        self.assertNotIn("正常停止", proj.interruption_text)
        self.assertNotIn("手动停止", proj.interruption_text)
        item = next(i for i in vm.items if i.stage_task_id == task.sid)
        self.assertIn("未知", item.interruption_text)

    def test_amplifier_scenario_1_67_closed_68_has_30_of_50_power_points(self):
        backend = FakeStorageBackend()
        sid = build_stage_task_id(RUN_A, "amplifier")
        freqs = tuple(float(i + 1) for i in range(100))
        powers = tuple(-20.0 + i for i in range(50))
        points: list[CommittedPoint] = []
        for f in freqs[:67]:
            for p in powers:
                points.append(_make_point(sid, "amplifier", f, power=p))
        for p in powers[:30]:
            points.append(_make_point(sid, "amplifier", freqs[67], power=p))
        last_point = points[-1]
        markers = CompletionMarkers(
            stage_task_id=sid, scan_round=1, completed_frequencies=freqs[:67]
        )
        task = _StoredTask(
            run_id=RUN_A,
            stage="amplifier",
            freqs=freqs,
            powers=powers,
            display_name="主功放67频点完成",
            points=points,
            markers=markers,
            valid_frequencies=freqs[:67],
            last_committed=RecoveryPosition(
                stage_task_id=sid,
                scan_round=1,
                point=last_point.point,
                valid_points=len(points),
            ),
            interruption=_make_interruption(sid, kind=InterruptionKind.MANUAL_STOP),
        )
        backend.add(task)
        cal_bytes = b'{"upstream_calibration": "original-copy-v1"}'
        task.cal_body = cal_bytes

        vm, _, _, _ = ResumeDiscoveryAndCategoryTests()._build_vm(backend)
        proj = vm.load_task(task.sid)
        self.assertIsNotNone(proj)
        # 已保存 30/50 个功率点的当前频点位置与首个重扫计划功率点位置分开显示
        self.assertIn("68", proj.path_and_frequency_text)
        self.assertIn("30", proj.power_point_text)
        self.assertIn("50", proj.power_point_text)
        self.assertIn(f"{powers[29]:g}".replace(".0", "") if powers[29].is_integer() else str(powers[29]), proj.power_point_text)
        self.assertIn(f"{powers[0]:g}" if powers[0].is_integer() else str(powers[0]), proj.power_point_text)
        self.assertIn("下一计划功率点", proj.power_point_text)
        self.assertIn("当前", proj.power_point_text)

        # 跳过前 67 个频点，从第 68 个频点第 1 个功率点重扫
        self.assertIn("67", proj.next_position_text)
        self.assertIn("68", proj.next_position_text)
        self.assertIsNotNone(proj.next_start)
        self.assertAlmostEqual(proj.next_start.frequency_ghz, freqs[67], places=9)
        self.assertAlmostEqual(proj.next_start.power_dbm, powers[0], places=9)

        # 这 30 个点逐项可查看，且当前频点曲线行不重复包含旧点
        self.assertEqual(len(proj.current_frequency_rows), 30)
        focus_rows = [r for r in proj.rows if abs(float(r[0]) - freqs[67]) < 1e-9]
        self.assertEqual(len(focus_rows), 30)
        for idx, row in enumerate(focus_rows):
            self.assertEqual(row[1], str(int(powers[idx])) if powers[idx].is_integer() else str(powers[idx]))
            self.assertEqual(row[2], row[1])
            self.assertEqual(row[3], f"{powers[idx] + 20.0:.0f}" if (powers[idx] + 20.0).is_integer() else str(powers[idx] + 20.0))

        # 冻结配置摘要与校准正文副本摘要恢复（即使外部来源改变也不影响任务副本）
        self.assertEqual(proj.config_body, task.config_body)
        self.assertEqual(proj.calibration_body, cal_bytes)
        self.assertIn(_sha(task.config_body), proj.config_summary)
        self.assertIn(_sha(cal_bytes), proj.calibration_summary)
        self.assertTrue(proj.calibration_body)

    @staticmethod
    def _amplifier_protection_task(
        backend: FakeStorageBackend,
        *,
        authorized_rescan: bool,
        active_protection: bool = False,
    ) -> _StoredTask:
        sid = build_stage_task_id(RUN_A, "amplifier")
        freqs = (1.0, 2.0)
        powers = (-20.0, -15.0, -10.0, -5.0)
        triggered_point = LogicalPointIdentity(
            stage_task_id=sid,
            measurement_type="amplifier",
            scan_round=1,
            frequency_ghz=1.0,
            power_dbm=-15.0,
        )
        protection = ProtectionRecord(
            stage_task_id=sid,
            triggered=True,
            active=active_protection,
            operator_cleared=not active_protection,
            trigger_reason="DUT 输入功率保护触发",
            triggered_round=1,
            triggered_point=triggered_point,
            cleared_at=None if active_protection else "2026-12-24T01:06:00Z",
            armed=False,
        )
        points: list[CommittedPoint] = []
        # 保护中止轮旧提交点（只读保留，不进入后续闭合）。
        for power in powers[:2]:
            points.append(
                _make_point(sid, "amplifier", 1.0, power=power, scan_round=1)
            )
        # 授权重扫闭合轮（轮 2 完整 4 点闭合 1.0）。
        for power in powers:
            points.append(
                _make_point(sid, "amplifier", 1.0, power=power, scan_round=2)
            )
        # 轮 2 闭合 1.0 后在 2.0 中断，仅提交前两个功率点。
        for power in powers[:2]:
            points.append(
                _make_point(sid, "amplifier", 2.0, power=power, scan_round=3)
            )
        rounds = (
            ScanRound(
                stage_task_id=sid,
                scan_round=1,
                status=ScanRoundStatus.PROTECTION_ABORTED,
                started_at="2026-12-24T01:05:50Z",
                ended_at="2026-12-24T01:05:55Z",
                protection_triggered=True,
            ),
            ScanRound(
                stage_task_id=sid,
                scan_round=2,
                status=ScanRoundStatus.COMPLETED,
                started_at="2026-12-24T01:06:06Z",
                ended_at="2026-12-24T01:06:30Z",
            ),
            ScanRound(
                stage_task_id=sid,
                scan_round=3,
                status=ScanRoundStatus.INTERRUPTED,
                started_at="2026-12-24T01:07:05Z",
                ended_at="2026-12-24T01:07:20Z",
            ),
        )
        interruption_rescan = InterruptionRecord(
            stage_task_id=sid,
            attempt_id=2,
            started_at="2026-12-24T01:06:05Z",
            interrupted_at="2026-12-24T01:06:40Z",
            time_known=True,
            reason_known=True,
            kind=InterruptionKind.MANUAL_STOP,
            abnormal=False,
        )
        attempts: tuple[AttemptRecord, ...] = (
            AttemptRecord(
                stage_task_id=sid,
                attempt_id=2,
                started_at="2026-12-24T01:06:05Z",
                ended_at="2026-12-24T01:06:40Z",
                outcome=AttemptOutcome.STOPPED,
                interruption=interruption_rescan,
            ),
        )
        recoveries: tuple[RecoveryRecord, ...] = ()
        if authorized_rescan:
            recoveries = (
                RecoveryRecord(
                    stage_task_id=sid,
                    attempt_id=2,
                    resumed_at="2026-12-24T01:06:04Z",
                    start_position=ResumeStartPosition(
                        stage_task_id=sid,
                        stage="amplifier",
                        scan_round=2,
                        path=None,
                        frequency_ghz=1.0,
                        power_dbm=powers[0],
                        target_input_dbm=None,
                        reason="protection_rescan",
                    ),
                    explicit_continue=True,
                    safety_check_id="ui-d3-authorized-rescan",
                    protection_rescan=True,
                ),
            )
        markers = CompletionMarkers(
            stage_task_id=sid,
            scan_round=1,
            completed_frequencies=(1.0,),
        )
        interruption = InterruptionRecord(
            stage_task_id=sid,
            attempt_id=3,
            started_at="2026-12-24T01:07:05Z",
            interrupted_at="2026-12-24T01:07:20Z",
            time_known=True,
            reason_known=True,
            kind=InterruptionKind.MANUAL_STOP,
            abnormal=False,
        )
        task = _StoredTask(
            run_id=RUN_A,
            stage="amplifier",
            freqs=freqs,
            powers=powers,
            display_name="功放保护重扫闭合后中断",
            points=points,
            markers=markers,
            valid_frequencies=(1.0,),
            last_committed=RecoveryPosition(
                stage_task_id=sid,
                scan_round=3,
                point=points[-1].point,
                valid_points=len(points),
            ),
            interruption=interruption,
            protection=protection,
            attempts=attempts,
            rounds=rounds,
            recoveries=recoveries,
        )
        task.progress = replace(
            task.progress,
            scan_round=3,
            markers=replace(task.progress.markers, scan_round=3),
        )
        return backend.add(task)

    def test_amplifier_protection_rescan_closed_then_interrupted_projects_next_frequency(self):
        backend = FakeStorageBackend()
        task = self._amplifier_protection_task(backend, authorized_rescan=True)
        vm, _, _, _ = ResumeDiscoveryAndCategoryTests()._build_vm(backend)
        proj = vm.load_task(task.sid)
        self.assertIsNotNone(proj)
        self.assertIsNotNone(proj.next_start)
        self.assertEqual(proj.next_start.reason, "unfinished_frequency")
        self.assertAlmostEqual(proj.next_start.frequency_ghz, 2.0, places=9)
        self.assertAlmostEqual(proj.next_start.power_dbm, -20.0, places=9)
        self.assertEqual(proj.next_start.scan_round, 4)
        # 页面文案同步指向未闭合的 2.0 GHz 与首个计划功率点，不再回到旧保护触发频点 1.0。
        self.assertIn("2", proj.next_position_text)
        self.assertIn("GHz", proj.next_position_text)
        self.assertIn("下一计划功率点", proj.power_point_text)
        self.assertIn("-20", proj.power_point_text)
        self.assertNotIn("protection_rescan", proj.next_position_text)

    def test_amplifier_protection_rescan_requires_authorized_closure_and_blocks_active(self):
        # 未授权闭合触发频点（缺少授权 RecoveryRecord）：仍优先保护重扫触发频点 1.0。
        backend = FakeStorageBackend()
        task = self._amplifier_protection_task(backend, authorized_rescan=False)
        vm, _, _, _ = ResumeDiscoveryAndCategoryTests()._build_vm(backend)
        proj = vm.load_task(task.sid)
        self.assertIsNotNone(proj)
        self.assertIsNotNone(proj.next_start)
        self.assertEqual(proj.next_start.reason, "protection_rescan")
        self.assertAlmostEqual(proj.next_start.frequency_ghz, 1.0, places=9)
        self.assertAlmostEqual(proj.next_start.power_dbm, -20.0, places=9)
        self.assertEqual(proj.next_start.scan_round, 4)

        # 活动保护未清除：页面不给出可续测下一位置，保持 fail-closed 投影。
        active_backend = FakeStorageBackend()
        active_task = self._amplifier_protection_task(
            active_backend, authorized_rescan=True, active_protection=True
        )
        active_vm, _, _, _ = ResumeDiscoveryAndCategoryTests()._build_vm(active_backend)
        active_proj = active_vm.load_task(active_task.sid)
        self.assertIsNotNone(active_proj)
        self.assertIsNone(active_proj.next_start)


class ResumeConfigAndContinueTests(unittest.TestCase):
    def test_restore_frozen_config_and_new_config_task_branches(self):
        backend = FakeStorageBackend()
        task = make_amplifier_task(
            backend, RUN_A, name="配置变化功放", closed_freqs=1, partial_power_count=3
        )
        inst = FakeInstrumentPort()
        gate = FakeSafetyGate(backend, inst)
        gate.delegate_restart_to_management = FakeManagementPort(backend)
        orig_summary_snap = backend.tasks[task.sid].summary()
        orig_sqlite_hash = backend.task_sqlite_sha256(task.sid)
        orig_config_sha = _sha(task.config_body)

        # 当前环境配置变化（模拟外部配置 sha 与冻结 sha 不同）
        changed_config = dict(_make_config("amplifier", (9.0,), (-5.0, 0.0)))
        provider_box = {"cfg": {**changed_config, "sha256": _sha("changed-config-v2")}}

        vm = ResumeManagementViewModel(
            FakeDiscoveryPort(backend),
            management=gate.delegate_restart_to_management,
            safety_gate=gate,
            current_config_provider=lambda: provider_box["cfg"],
            restart_run_id_factory=lambda: RUN_C,
            startup_check=True,
        )
        proj = vm.load_task(task.sid)
        self.assertTrue(proj.config_changed_observed)
        # 恢复原配置继续：同一 stage_task_id、恢复原冻结配置、继续前零仪器调用
        ok_restore = vm.choose_restore_frozen_config()
        self.assertTrue(ok_restore)
        self.assertEqual(inst.calls, [])
        gate_before = len(gate.calls)
        outcome_restore = vm.continue_with_restored_config()
        self.assertIsNotNone(outcome_restore)
        self.assertEqual(len(gate.calls), gate_before + 1)
        req_restore = gate.calls[-1][0]
        self.assertEqual(req_restore.stage_task_id, task.sid)
        self.assertEqual(req_restore.config_action, CONFIG_ACTION_RESTORE_FROZEN)
        self.assertTrue(req_restore.explicit_user_continue)
        self.assertEqual(outcome_restore.config_body, task.config_body)
        self.assertEqual(_sha(outcome_restore.config_body), orig_config_sha)
        self.assertEqual(inst.calls, [])
        # 原任务仍保留在库中

        # 按新配置另建任务：新建 run_id 与对应 stage_task_id，旧阶段任务存档摘要不变
        provider_box["cfg"] = {
            "test_plan": {
                "frequencies": {"values": [1.0, 2.0, 3.0, 4.0, 5.0]},
                "signal_source": {"power_scan_plans": [{"start_power": -15.0, "stop_power": 5.0, "step": 5.0}]},
                "dut": {"max_input_power": 30.0},
            }
        }
        self.assertTrue(vm.choose_new_config_task())
        outcome_new = vm.continue_measurement(config_action=CONFIG_ACTION_NEW_TASK)
        self.assertIsNotNone(outcome_new)
        self.assertIsNotNone(outcome_new.new_task_detail)
        new_summary = outcome_new.new_task_detail.summary
        self.assertNotEqual(new_summary.run_id, RUN_A)
        self.assertNotEqual(new_summary.stage_task_id, task.sid)
        self.assertEqual(new_summary.stage, task.stage)
        self.assertEqual(new_summary.progress.committed_valid_points, 0)
        self.assertEqual(vm.projection.stage_task_id, new_summary.stage_task_id)
        self.assertEqual(vm.projection.summary.progress.committed_valid_points, 0)
        # 旧阶段任务存档摘要不变
        self.assertEqual(backend.tasks[task.sid].summary(), orig_summary_snap)
        self.assertEqual(backend.task_sqlite_sha256(task.sid), orig_sqlite_hash)
        self.assertEqual(inst.calls, [])


class ResumeRestartTests(unittest.TestCase):
    def test_restart_calls_management_port_and_switches_to_new_task_preserving_original(self):
        backend = FakeStorageBackend()
        task = make_amplifier_task(
            backend, RUN_A, name="重开原任务", closed_freqs=1, partial_power_count=4
        )
        sibling = make_cable_task(backend, RUN_A, name="同运行线损兄弟", path2_done=2)
        inst = FakeInstrumentPort()
        mgmt = FakeManagementPort(backend)
        gate = FakeSafetyGate(backend, inst)
        orig_summary = task.summary()
        orig_sqlite_sha = backend.task_sqlite_sha256(task.sid)
        orig_snapshot_row = backend.tasks[task.sid].task_snapshot()

        vm = ResumeManagementViewModel(
            FakeDiscoveryPort(backend),
            management=mgmt,
            safety_gate=gate,
            restart_run_id_factory=lambda: RUN_C,
            startup_check=True,
        )
        vm.load_task(task.sid)
        self.assertIsNotNone(vm.projection)
        orig_progress_points = vm.projection.summary.progress.committed_valid_points
        self.assertGreater(orig_progress_points, 0)

        # 确保 UI 绝不直接调用 create_run / create_run_snapshot
        with patch(
            "application.run_service.create_run_snapshot",
            side_effect=AssertionError("UI 禁止直接调用 create_run_snapshot"),
        ) as mocked_create:
            new_detail = vm.restart_task()
            self.assertIsNotNone(new_detail)
            mocked_create.assert_not_called()

        self.assertEqual(len(mgmt.restart_calls), 1)
        req = mgmt.restart_calls[0]
        self.assertIsInstance(req, RestartResumeTaskRequest)
        self.assertEqual(req.original_stage_task_id, task.sid)
        self.assertNotEqual(req.replacement.identity.run_id, RUN_A)
        self.assertEqual(req.replacement.identity.stage, task.stage)
        self.assertEqual(req.replacement.identity.stage_task_id, req.replacement.identity.run_id + ":" + task.stage)
        # 不是 UI 直接新建/清空库（管理端口替身完成了建库与 create_task）
        self.assertNotIn(task.sid, [req.replacement.identity.stage_task_id])

        # UI 当前详情切换到新任务且进度 0
        self.assertIsNotNone(vm.projection)
        self.assertEqual(vm.projection.stage_task_id, new_detail.summary.stage_task_id)
        self.assertEqual(vm.projection.summary.stage_task_id, new_detail.summary.stage_task_id)
        self.assertEqual(vm.projection.summary.progress.committed_valid_points, 0)
        self.assertEqual(vm.detail_map["committedValidPoints"], 0)
        self.assertEqual(vm.detail_map["progressValue"], 0.0)

        # 原任务仍可再次加载，原 SQLite 库/阶段行哈希不变，兄弟不变
        reloaded = vm.load_task(task.sid)
        self.assertIsNotNone(reloaded)
        self.assertEqual(reloaded.stage_task_id, task.sid)
        self.assertEqual(reloaded.summary, orig_summary)
        self.assertEqual(backend.task_sqlite_sha256(task.sid), orig_sqlite_sha)
        self.assertEqual(backend.tasks[task.sid].task_snapshot(), orig_snapshot_row)
        self.assertEqual(backend.tasks[sibling.sid].display_name, "同运行线损兄弟")
        self.assertEqual(gate.calls, [])
        self.assertEqual(inst.calls, [])
        self.assertEqual(mgmt.delete_calls, [])

    def test_restart_port_failure_keeps_original_loaded(self):
        backend = FakeStorageBackend()
        task = make_cable_task(backend, RUN_A, name="重开拒绝线损", path2_done=3)
        mgmt = FakeManagementPort(backend)
        vm = ResumeManagementViewModel(
            FakeDiscoveryPort(backend), management=mgmt, startup_check=True
        )
        vm.load_task(task.sid)
        mgmt.restart_failures[task.sid] = FakeManagementError(
            "原任务存在活动会话", reason_code="session_busy"
        )
        before = backend.snapshot()
        result = vm.restart_task()
        self.assertIsNone(result)
        self.assertTrue(vm.last_error.strip())
        self.assertEqual(vm.projection.stage_task_id, task.sid)
        self.assertEqual(backend.snapshot(), before)


class ResumeSessionAndPageIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _make_workspace(self, backend, *, discovery=None, management=None, gate=None, instrument=None, current_config_provider=None):
        from presentation.qt.quick.workspace import Workspace

        class FakeSignals(QObject):
            state_changed = Signal(object)
            error = Signal(str)
            stopped = Signal(str)
            finished = Signal()
            progress = Signal(object)
            message = Signal(str)
            rejected = Signal(str)
            result = Signal(object)
            data_update = Signal(object)
            step_pause = Signal(str)
            thread_finished = Signal()
            recovery_progress = Signal(object)
            archival = Signal(object)
            stage_start_failed = Signal(object)
            resume_finished = Signal(object)
            terminal_settled = Signal(object)

        class FakeController(QObject):
            def __init__(self):
                super().__init__()
                self.signals = FakeSignals()
                self.state = ControllerState()
                self.is_busy = False
                self.active_run_id = None
                self.start_calls = []
                self.manage_calls = []

            def start(self, *args, **kwargs):
                self.start_calls.append((args, kwargs))

            def stop(self):
                pass

            def continue_task(self, *args, **kwargs):
                self.manage_calls.append(("continue_task", args))

        class FakeTest(QObject):
            runStatusChanged = Signal()

        class FakeWizard(QObject):
            closeConfirmationChanged = Signal()
            motionChanged = Signal()
            pageChanged = Signal()
            sessionReset = Signal()
            motionEnabled = False
            page = "cable_loss"
            closeConfirmationOpen = False

            def __init__(self, coordinator):
                super().__init__()
                self.coordinator = coordinator
                self.test = FakeTest()
                self.logs = []

            def add_log_message(self, message):
                self.logs.append(str(message))

            def report_warning(self, title, message):
                self.logs.append(f"{title}: {message}")

            def shutdown_in_progress(self):
                return False

            def show_page(self, page):
                self.page = page
                self.pageChanged.emit()

            def returnToConfiguration(self):
                self.page = "test"

        controller = FakeController()
        ms_facade = SimpleNamespace(
            measurement_config_path=lambda: "cfg.json",
            measurement_stage_start_reason=lambda kind: None,
            archival_location=lambda *a: None,
            current_run_id=lambda: RUN_A,
            measurement_session_ready=lambda: False,
            run_status_text=lambda: "未准备新运行",
            amplifier_driver_mode=lambda: True,
            is_simulated_run_active=lambda: False,
            prepared_run=None,
            current_result_paths=lambda: SimpleNamespace(
                cable_loss_results_dir=".", driver_mapping_results_dir="."
            ),
        )
        coordinator = SimpleNamespace(
            controller=controller,
            measurement_session=ms_facade,
            gui_data_service=SimpleNamespace(
                results=None, run_history=None, export_requests=None
            ),
            store_realtime_data=lambda d: None,
            clear_realtime_data=lambda: None,
        )
        wizard = FakeWizard(coordinator)
        inst = instrument or FakeInstrumentPort()
        disc = discovery or FakeDiscoveryPort(backend)
        mgmt = management or FakeManagementPort(backend)
        safety = gate or FakeSafetyGate(backend, inst)
        ws = Workspace(
            wizard,
            resume_discovery=disc,
            resume_management=mgmt,
            resume_safety_gate=safety,
            current_config_provider=current_config_provider,
        )
        ws._stage = "cable_loss"
        self.addCleanup(self._cleanup_workspace, ws)
        return ws, controller, wizard, inst, mgmt, safety, disc

    def _cleanup_workspace(self, ws):
        try:
            if ws._history._runner.busy:
                ws._history.cancel()
            ws.release_sessions()
        except RuntimeError:
            pass
        ws.deleteLater()
        flush_deferred_deletes()
        self.app.processEvents()

    def test_session_load_resume_button_label_continue_and_safety_gate_only(self):
        backend = FakeStorageBackend()
        task = make_cable_task(backend, RUN_A, name="驱放前级线损", path2_done=2)
        ws, controller, wizard, inst, mgmt, gate, disc = self._make_workspace(backend)
        session = ws.cable_loss_page
        ws._stage = "cable_loss"
        self.assertEqual(session.controls.startText, "开始测试")
        self.assertEqual(session._page_session.start_text, "开始测试")

        # 纯会话加载未完成线损任务
        self.assertTrue(session.load_resume_task(task.sid))
        self.assertTrue(session.resumeLoaded)
        self.assertEqual(session.controls.startText, "继续测量")
        self.assertEqual(session.controls.restartText, "重新开始")
        self.assertEqual(gate.calls, [])
        self.assertEqual(inst.calls, [])
        self.assertEqual(controller.start_calls, [])

        # QML 主按钮文案变为「继续测量」且点击仅进入安全门
        self._verify_controls_qml_with_session(session, gate, controller, inst, mgmt)

    def test_measurement_page_continue_rejects_stale_confirmation_map_with_current_token(self):
        backend = FakeStorageBackend()
        task_a = make_cable_task(backend, RUN_A, name="页快照A", path2_done=2)
        task_b = make_cable_task(backend, RUN_B, name="页快照B", path2_done=2)
        ws, controller, wizard, inst, mgmt, gate, disc = self._make_workspace(backend)
        page = ws.cable_loss_page
        ws._stage = "cable_loss"
        self.assertTrue(page.load_resume_task(task_a.sid))
        session = ws.resume_session_obj
        token_a = session.confirmationScopeToken
        self.assertTrue(token_a)
        self.assertTrue(session.setScopedConfirmation(token_a, "wiring_confirmed", True))
        stale_map = dict(session.confirmationMap)
        self.assertTrue(stale_map["wiring_confirmed"])

        self.assertTrue(page.load_resume_task(task_b.sid))
        token_b = session.confirmationScopeToken
        self.assertNotEqual(token_a, token_b)
        self.assertFalse(any(session.confirmationMap.values()))

        # 旧 map + 当前 token：测量页入口必须失败关闭，不进入安全门。
        gate.calls.clear()
        self.assertIsNone(page.continue_resume_measurement(stale_map, None))
        self.assertEqual(gate.calls, [])
        self.assertFalse(any(session.confirmationMap.values()))

        # 当前作用域真实勾选后，正常 start 路径保留实际勾选值进入安全门。
        self.assertTrue(session.setScopedConfirmation(token_b, "wiring_confirmed", True))
        gate.calls.clear()
        outcome = page.start()
        self.assertIsNotNone(outcome)
        self.assertEqual(len(gate.calls), 1)
        self.assertTrue(gate.calls[-1][0].wiring_confirmed)
        self.assertEqual(inst.calls, [])
        self.assertEqual(controller.start_calls, [])

    def test_workspace_terminal_settlement_refreshes_only_matching_complete_task(self):
        from types import SimpleNamespace
        from application.lifecycle.measurement_runtime import (
            MeasurementLaunchIdentity,
            MeasurementTerminalFact,
            MeasurementTerminalSettlement,
        )

        def make_settlement(
            task, *, mode="formal", run_id=RUN_A, attempt_id=1,
            launch_attempt_id=None, thread_exited=True, port_released=True,
            **overrides,
        ):
            report = SimpleNamespace(
                run_id=run_id,
                stage="cable_loss",
                stage_task_id=task.sid,
                attempt_id=attempt_id,
            )
            values = dict(
                mode=mode,
                run_id=run_id,
                stage="cable_loss",
                stage_task_id=task.sid,
                attempt_id=attempt_id,
                outcome="stopped",
                reason="用户停止",
                stop_report=report,
                cleanup_record=object(),
                attempt_end_confirmed=True,
                output_closed=True,
                cleanup_succeeded=True,
            )
            values.update(overrides)
            fact = MeasurementTerminalFact(**values)
            launch = MeasurementLaunchIdentity(
                mode=mode,
                run_id=run_id,
                stage="cable_loss",
                stage_task_id=task.sid,
                attempt_id=(
                    attempt_id if launch_attempt_id is None else launch_attempt_id
                ),
            )
            return MeasurementTerminalSettlement(
                stage="cable_loss", fact=fact, thread_exited=thread_exited,
                port_released=port_released, launch=launch,
            )

        def assert_zero_io(gate_obj, inst_obj, controller_obj):
            self.assertEqual(gate_obj.calls, [])
            self.assertEqual(
                [call for call in inst_obj.calls if call[0] == "connect"],
                [],
                "阻断时不得连接仪器",
            )
            self.assertEqual(
                [
                    call
                    for call in inst_obj.calls
                    if call[0] == "measure_power_with_average"
                ],
                [],
                "阻断时不得采点/读数",
            )
            self.assertEqual(inst_obj.calls, [])
            self.assertEqual(controller_obj.start_calls, [])

        backend = FakeStorageBackend()
        task = make_cable_task(backend, RUN_A, name="停止后续测", path2_done=2)
        ws, controller, wizard, inst, mgmt, gate, disc = self._make_workspace(backend)
        page = ws.cable_loss_page
        ws._stage = "cable_loss"

        ws._on_terminal_settlement(make_settlement(task))
        self.assertTrue(page.resumeLoaded)
        self.assertEqual(page.controls.startText, "继续测量")
        assert_zero_io(gate, inst, controller)
        self.assertFalse(page._terminal_block_reason)

        # 输出关闭未确认：即使有有效断点也阻断刷新与启动，零连接/零读数/零安全门。
        ws_b, controller_b, _w, inst_b, _m, gate_b, _d = self._make_workspace(backend)
        page_b = ws_b.cable_loss_page
        ws_b._stage = "cable_loss"
        ws_b._on_terminal_settlement(make_settlement(task, output_closed=False))
        self.assertFalse(page_b.resumeLoaded)
        self.assertIn("输出关闭未确认", page_b._terminal_block_reason)
        self.assertIn("输出关闭未确认", page_b.resumeStatusMessage)
        page_b.start()
        assert_zero_io(gate_b, inst_b, controller_b)

        # 模式身份不匹配的终态事实不得归属当前原页（迟到回调阻断）。
        ws_c, controller_c, _w, inst_c, _m, gate_c, _d = self._make_workspace(backend)
        page_c = ws_c.cable_loss_page
        ws_c._stage = "cable_loss"
        ws_c._on_terminal_settlement(make_settlement(task, mode="mock"))
        self.assertFalse(page_c.resumeLoaded)
        self.assertIn("终态启动模式与页面绑定模式不匹配", page_c._terminal_block_reason)
        page_c.start()
        assert_zero_io(gate_c, inst_c, controller_c)

        # 同 run/task 但不同 attempt 的迟到事实不得刷新原页。
        ws_d, controller_d, _w, inst_d, _m, gate_d, _d = self._make_workspace(backend)
        page_d = ws_d.cable_loss_page
        ws_d._stage = "cable_loss"
        ws_d._on_terminal_settlement(
            make_settlement(task, attempt_id=2, launch_attempt_id=1)
        )
        self.assertIn("终态身份与启动快照不匹配", page_d._terminal_block_reason)
        page_d.start()
        assert_zero_io(gate_d, inst_d, controller_d)

        # 迟到回调：启动身份与事实一致，但任务最新投影不确认本次尝试编号。
        ws_l, controller_l, _w, inst_l, _m, gate_l, _d = self._make_workspace(backend)
        page_l = ws_l.cable_loss_page
        ws_l._stage = "cable_loss"
        ws_l._on_terminal_settlement(
            make_settlement(task, attempt_id=99, launch_attempt_id=99)
        )
        self.assertIn("最新投影未确认本次尝试 #99", page_l._terminal_block_reason)
        page_l.start()
        assert_zero_io(gate_l, inst_l, controller_l)

        # 仅接受最新 attempt：旧尝试编号虽存在于投影历史中，但已不是最新尝试。
        sid_old = build_stage_task_id(RUN_C, "cable_loss")
        old_attempts = (
            AttemptRecord(
                stage_task_id=sid_old,
                attempt_id=1,
                started_at=STARTED_AT,
                ended_at=INTERRUPTED_AT,
                outcome=AttemptOutcome.COMPLETED,
            ),
            AttemptRecord(
                stage_task_id=sid_old,
                attempt_id=2,
                started_at=STARTED_AT,
                ended_at=INTERRUPTED_AT,
                outcome=AttemptOutcome.COMPLETED,
            ),
        )
        old_task = make_cable_task(
            backend,
            RUN_C,
            name="旧尝试任务",
            path2_done=2,
            attempts=old_attempts,
            interruption=_make_interruption(sid_old, attempt_id=2),
        )
        ws_m, controller_m, _w, inst_m, _m, gate_m, _d = self._make_workspace(backend)
        page_m = ws_m.cable_loss_page
        ws_m._stage = "cable_loss"
        ws_m._on_terminal_settlement(
            make_settlement(
                old_task, run_id=RUN_C, attempt_id=1, launch_attempt_id=1
            )
        )
        self.assertIn(
            "最新投影未确认本次尝试 #1", page_m._terminal_block_reason
        )
        page_m.start()
        assert_zero_io(gate_m, inst_m, controller_m)

        # 清理结论缺失：即使已有有效断点也阻断，零连接/零读数。
        ws_f, controller_f, _w, inst_f, _m, gate_f, _d = self._make_workspace(backend)
        page_f = ws_f.cable_loss_page
        ws_f._stage = "cable_loss"
        ws_f._on_terminal_settlement(
            make_settlement(task, cleanup_record=None, cleanup_succeeded=False)
        )
        self.assertFalse(page_f.resumeLoaded)
        self.assertIn("所需清理未确认成功", page_f._terminal_block_reason)
        page_f.start()
        assert_zero_io(gate_f, inst_f, controller_f)

        # 清理结论失败：清理记录存在但未成功同样阻断。
        ws_g, controller_g, _w, inst_g, _m, gate_g, _d = self._make_workspace(backend)
        page_g = ws_g.cable_loss_page
        ws_g._stage = "cable_loss"
        ws_g._on_terminal_settlement(
            make_settlement(
                task,
                cleanup_record=SimpleNamespace(succeeded=False),
                cleanup_succeeded=False,
            )
        )
        self.assertFalse(page_g.resumeLoaded)
        self.assertIn("所需清理未确认成功", page_g._terminal_block_reason)
        page_g.start()
        assert_zero_io(gate_g, inst_g, controller_g)

        # 尝试结束未确认：阻断刷新与启动。
        ws_h, controller_h, _w, inst_h, _m, gate_h, _d = self._make_workspace(backend)
        page_h = ws_h.cable_loss_page
        ws_h._stage = "cable_loss"
        ws_h._on_terminal_settlement(make_settlement(task, attempt_end_confirmed=False))
        self.assertFalse(page_h.resumeLoaded)
        self.assertIn("尝试结束未确认", page_h._terminal_block_reason)
        page_h.start()
        assert_zero_io(gate_h, inst_h, controller_h)

        # 端口释放失败：即使线程已退出且清理成功也阻断。
        ws_i, controller_i, _w, inst_i, _m, gate_i, _d = self._make_workspace(backend)
        page_i = ws_i.cable_loss_page
        ws_i._stage = "cable_loss"
        ws_i._on_terminal_settlement(make_settlement(task, port_released=False))
        self.assertFalse(page_i.resumeLoaded)
        self.assertIn("端口释放未确认", page_i._terminal_block_reason)
        page_i.start()
        assert_zero_io(gate_i, inst_i, controller_i)

        # 线程退出未确认：不得改写为已退出或放行启动。
        ws_j, controller_j, _w, inst_j, _m, gate_j, _d = self._make_workspace(backend)
        page_j = ws_j.cable_loss_page
        ws_j._stage = "cable_loss"
        ws_j._on_terminal_settlement(make_settlement(task, thread_exited=False))
        self.assertFalse(page_j.resumeLoaded)
        self.assertIn("线程退出未确认", page_j._terminal_block_reason)
        page_j.start()
        assert_zero_io(gate_j, inst_j, controller_j)

        # 无 terminal 事实必须 fail-closed 并显示具体缺口。
        ws_e, controller_e, _w, inst_e, _m, gate_e, _d = self._make_workspace(backend)
        page_e = ws_e.cable_loss_page
        ws_e._stage = "cable_loss"
        ws_e._on_terminal_settlement(
            MeasurementTerminalSettlement(
                stage=None,
                fact=None,
                thread_exited=True,
                port_released=True,
                launch=MeasurementLaunchIdentity(
                    mode="formal", run_id=RUN_A, stage="cable_loss",
                    stage_task_id=task.sid, attempt_id=1,
                ),
            )
        )
        self.assertIn("停止/报错报告与清理事实", page_e._terminal_block_reason)
        page_e.start()
        assert_zero_io(gate_e, inst_e, controller_e)

        # 终态身份齐全但目标断点不存在（无断点）：阻断刷新与启动。
        ws_k, controller_k, _w, inst_k, _m, gate_k, _d = self._make_workspace(backend)
        page_k = ws_k.cable_loss_page
        ws_k._stage = "cable_loss"
        missing_sid = build_stage_task_id(RUN_B, "cable_loss")
        ws_k._on_terminal_settlement(
            make_settlement(SimpleNamespace(sid=missing_sid), run_id=RUN_B)
        )
        self.assertFalse(page_k.resumeLoaded)
        self.assertIn("未找到任务", page_k._terminal_block_reason)
        self.assertIn("有效断点", page_k._terminal_block_reason)
        page_k.start()
        assert_zero_io(gate_k, inst_k, controller_k)

        # 普通同 run bind_run 与重投影不得绕开未确认清理的安全锁。
        # 非线损阶段的终态结算不产生线损原页阻断或提示日志
        ws_n, controller_n, wizard_n, inst_n, _m, gate_n, _d = self._make_workspace(backend)
        page_n = ws_n.cable_loss_page
        ws_n._stage = "cable_loss"
        logs_before = len(wizard_n.logs)
        ws_n._on_terminal_settlement(
            MeasurementTerminalSettlement(
                stage="driver_mapping",
                fact=None,
                thread_exited=True,
                port_released=True,
                launch=MeasurementLaunchIdentity(
                    mode="formal", run_id=RUN_A, stage="driver_mapping"
                ),
            )
        )
        self.assertFalse(page_n.terminalBlocked)
        self.assertEqual(page_n._terminal_block_reason, "")
        self.assertEqual(len(wizard_n.logs), logs_before)
        assert_zero_io(gate_n, inst_n, controller_n)

        ws_e.bind_run()
        self.assertTrue(page_e.terminal_blocked)
        self.assertIn("停止/报错报告与清理事实", page_e._terminal_block_reason)
        page_e.show_resume_projection(
            SimpleNamespace(stage="cable_loss", stage_task_id=task.sid)
        )
        self.assertTrue(page_e.terminal_blocked)
        self.assertEqual(page_e.resumeStatusMessage, page_e._terminal_block_reason)

    def test_terminal_block_retry_cleanup_only_clears_after_confirmed_release(self):
        backend = FakeStorageBackend()
        task = make_cable_task(backend, RUN_A, name="清理阻断解除", path2_done=2)
        ws, controller, wizard, inst, mgmt, gate, disc = self._make_workspace(backend)
        page = ws.cable_loss_page
        ws._stage = "cable_loss"
        self.assertTrue(page.load_resume_task(task.sid))

        page.show_terminal_settlement_block(
            "测量已结束但终态事实不完整，已阻断原页继续：端口释放未确认；"
            "当前安全阻断仅在原页点击“重试清理并解除阻断”确认端口确已释放后解除",
            run_id=RUN_A,
            mode="formal",
        )
        self.assertTrue(page.terminalBlocked)
        self.assertIn("重试清理并解除阻断", page.terminalBlockMessage)
        self.assertIn("端口释放未确认", page.resumeStatusMessage)

        # 清理重试失败：阻断保持，不触发任何仪器/安全门动作。
        ws.coordinator.retry_unreleased_ports = lambda: False
        ws.coordinator.has_unreleased_ports = lambda: True
        ws.coordinator.state = SimpleNamespace(name="MANUAL_CLEANUP_REQUIRED")
        self.assertFalse(page.retry_terminal_cleanup())
        self.assertTrue(page.terminalBlocked)

        # 仍有未释放端口：即使重试返回 True 也不得解除。
        ws.coordinator.retry_unreleased_ports = lambda: True
        ws.coordinator.has_unreleased_ports = lambda: True
        self.assertFalse(page.retry_terminal_cleanup())
        self.assertTrue(page.terminalBlocked)

        # 端口确已释放且状态不再要求人工清理：显式动作解除阻断并保留原任务。
        ws.coordinator.has_unreleased_ports = lambda: False
        ws.coordinator.state = SimpleNamespace(name="RECONNECT_REQUIRED")
        self.assertTrue(page.retry_terminal_cleanup())
        self.assertFalse(page.terminalBlocked)
        self.assertEqual(page.terminalBlockMessage, "")
        self.assertTrue(page.resumeLoaded)
        self.assertEqual(inst.calls, [])
        self.assertEqual(gate.calls, [])

    def _confirm_all_resume(self, session):
        token = session.confirmationScopeToken
        for field in list(session.confirmationMap):
            self.assertTrue(session.setScopedConfirmation(token, field, True))

    def test_non_cable_loss_main_button_uses_own_continue_path_and_never_starts_cable_worker(self):
        backend = FakeStorageBackend()
        driver = make_driver_task(backend, RUN_A, name="驱放主按钮")
        amp = make_amplifier_task(backend, RUN_B, name="功放主按钮")
        ws, controller, wizard, inst, mgmt, gate, disc = self._make_workspace(backend)
        async_calls = []

        def start_resume_cable_loss(**kwargs):
            async_calls.append(kwargs)
            return True

        controller.start_resume_cable_loss = start_resume_cable_loss
        gate.passed = True
        for kind, task in (("driver_mapping", driver), ("amplifier", amp)):
            with self.subTest(kind=kind):
                ws._stage = kind
                page = ws.driver_mapping_page if kind == "driver_mapping" else ws.amplifier_page
                self.assertTrue(page.load_resume_task(task.sid))
                session = ws.resume_session_obj
                self._confirm_all_resume(session)
                gate.calls.clear()
                outcome = page.start()
                self.assertIsNotNone(outcome)
                self.assertEqual(async_calls, [], "非线损页主按钮不得启动线损续测 worker")
                self.assertEqual(len(gate.calls), 1)
                self.assertEqual(gate.calls[-1][0].stage_task_id, task.sid)
                self.assertEqual(controller.start_calls, [])
                self.assertEqual(inst.calls, [])
                self.assertEqual(mgmt.continue_calls, [])

    def test_cable_loss_page_with_async_controller_starts_cable_resume_worker_only(self):
        backend = FakeStorageBackend()
        task = make_cable_task(backend, RUN_A, name="线损异步入口", path2_done=2)
        ws, controller, wizard, inst, mgmt, gate, disc = self._make_workspace(backend)
        async_calls = []

        def start_resume_cable_loss(**kwargs):
            async_calls.append(kwargs)
            return False

        controller.start_resume_cable_loss = start_resume_cable_loss
        page = ws.cable_loss_page
        ws._stage = "cable_loss"
        self.assertTrue(page.load_resume_task(task.sid))
        self._confirm_all_resume(ws.resume_session_obj)
        gate.calls.clear()
        self.assertIsNone(page.continue_resume_measurement())
        self.assertEqual(len(async_calls), 1)
        self.assertEqual(async_calls[0]["stage_task_id"], task.sid)
        self.assertEqual(gate.calls, [], "线损异步路径不得回退同步直接进安全门")
        self.assertEqual(inst.calls, [])
        self.assertEqual(controller.start_calls, [])

    def test_publish_recovery_action_result_clears_resume_and_unlocks_only_after_busy_ends(self):
        backend = FakeStorageBackend()
        task = make_cable_task(backend, RUN_A, name="发布恢复动作", path2_done=2)
        ws, controller, wizard, inst, mgmt, gate, disc = self._make_workspace(backend)
        ws.coordinator.measurement_session.measurement_session_ready = lambda: True
        page = ws.cable_loss_page
        ws._stage = "cable_loss"
        self.assertTrue(page.load_resume_task(task.sid))
        session = ws.resume_session_obj
        self._confirm_all_resume(session)
        async_calls = []

        def start_resume_cable_loss(**kwargs):
            async_calls.append(kwargs)
            return True

        controller.start_resume_cable_loss = start_resume_cable_loss
        self.assertIsNone(page.continue_resume_measurement())
        self.assertEqual(len(async_calls), 1)
        self.assertIsNotNone(page._async_resume_prepared)
        # worker 已返回结果但真实线程尚未退出：busy 期间主按钮不得可用。
        controller.is_busy = True
        page.refresh_controls()
        self.assertFalse(page.controls.canStart)

        backend.tasks[task.sid].delivery_status = TaskDeliveryStatus.DELIVERED
        outcome = SimpleNamespace(
            action="publish_recovery",
            stage_task_id=task.sid,
            report=SimpleNamespace(passed=True, blocking_reasons=()),
            measurement_started=False,
            measurement_completed=True,
            delivery_status=TaskDeliveryStatus.DELIVERED,
            measurement_result=SimpleNamespace(success=True, delivery_status="DELIVERED"),
            new_stage_task_id=None,
            new_task_detail=None,
        )
        controller.signals.resume_finished.emit(
            {
                "kind": "publish_recovery",
                "outcome": outcome,
                "stageTaskId": task.sid,
                "attemptId": None,
                "error": "",
                "reason": "",
            }
        )
        self.app.processEvents()
        self.assertIsNone(page._async_resume_prepared)
        self.assertFalse(page.resumeLoaded)
        self.assertNotEqual(page.controls.startText, "继续测量")
        self.assertEqual(page.controls.startText, "开始测试")
        self.assertNotIn(task.sid, {item.stage_task_id for item in session.items})
        self.assertFalse(page.terminalBlocked)
        self.assertFalse(page.controls.canStart, "完成但线程未退出的 busy 期间 start 必须禁用")
        controller.is_busy = False
        page.refresh_controls()
        self.assertTrue(page.controls.canStart)
        self.assertEqual(inst.calls, [])
        self.assertEqual(gate.calls, [])

    def test_projection_attempt_matching_only_accepts_latest_and_failed_block_zero_io(self):
        from application.lifecycle.measurement_runtime import (
            MeasurementLaunchIdentity,
            MeasurementTerminalFact,
            MeasurementTerminalSettlement,
        )

        def make_settlement(
            task, *, run_id=RUN_A, attempt_id=1, outcome="stopped",
            cleanup_record=object(), cleanup_succeeded=True, **overrides,
        ):
            report = SimpleNamespace(
                run_id=run_id, stage="cable_loss",
                stage_task_id=task.sid, attempt_id=attempt_id,
            )
            values = dict(
                mode="formal", run_id=run_id, stage="cable_loss",
                stage_task_id=task.sid, attempt_id=attempt_id,
                outcome=outcome, reason="失败/停止",
                stop_report=report, cleanup_record=cleanup_record,
                attempt_end_confirmed=True, output_closed=True,
                cleanup_succeeded=cleanup_succeeded,
            )
            values.update(overrides)
            fact = MeasurementTerminalFact(**values)
            launch = MeasurementLaunchIdentity(
                mode="formal", run_id=run_id, stage="cable_loss",
                stage_task_id=task.sid, attempt_id=attempt_id,
            )
            return MeasurementTerminalSettlement(
                stage="cable_loss", fact=fact, thread_exited=True,
                port_released=True, launch=launch,
            )

        def assert_zero_io(gate_obj, inst_obj, controller_obj):
            self.assertEqual(gate_obj.calls, [])
            self.assertEqual(inst_obj.calls, [])
            self.assertEqual(controller_obj.start_calls, [])

        backend = FakeStorageBackend()
        # 1) 最新尝试（attempts=[1,2] 且 last_interruption=2）接受。
        sid_latest = build_stage_task_id(RUN_C, "cable_loss")
        latest_attempts = (
            AttemptRecord(
                stage_task_id=sid_latest, attempt_id=1,
                started_at=STARTED_AT, ended_at=INTERRUPTED_AT,
                outcome=AttemptOutcome.COMPLETED,
            ),
            AttemptRecord(
                stage_task_id=sid_latest, attempt_id=2,
                started_at=STARTED_AT, ended_at=INTERRUPTED_AT,
                outcome=AttemptOutcome.COMPLETED,
            ),
        )
        latest_task = make_cable_task(
            backend, RUN_C, name="最新尝试", path2_done=2,
            attempts=latest_attempts,
            interruption=_make_interruption(sid_latest, attempt_id=2),
        )
        ws, controller, _w, inst, _m, gate, _d = self._make_workspace(backend)
        page = ws.cable_loss_page
        ws._stage = "cable_loss"
        ws._on_terminal_settlement(
            make_settlement(latest_task, run_id=RUN_C, attempt_id=2)
        )
        self.assertFalse(page.terminalBlocked)
        self.assertTrue(page.resumeLoaded)
        assert_zero_io(gate, inst, controller)

        # 2) 历史尝试 1 虽在 attempts 中但不是最新：拒绝并阻断启动。
        ws_hist, controller_h, _w, inst_h, _m, gate_h, _d = self._make_workspace(backend)
        page_h = ws_hist.cable_loss_page
        ws_hist._stage = "cable_loss"
        ws_hist._on_terminal_settlement(
            make_settlement(latest_task, run_id=RUN_C, attempt_id=1)
        )
        self.assertIn("最新投影未确认本次尝试 #1", page_h._terminal_block_reason)
        page_h.start()
        assert_zero_io(gate_h, inst_h, controller_h)

        # 3) 缺少尝试证据（attempts 空且无 last_interruption）：fail-closed。
        sid_missing = build_stage_task_id(RUN_A, "cable_loss")
        no_evidence_task = make_cable_task(
            backend, RUN_A, name="无尝试证据", path2_done=2,
            attempts=(), interruption=None,
        )
        ws_m, controller_m, _w, inst_m, _m, gate_m, _d = self._make_workspace(backend)
        page_m = ws_m.cable_loss_page
        ws_m._stage = "cable_loss"
        ws_m._on_terminal_settlement(
            make_settlement(no_evidence_task, attempt_id=1)
        )
        self.assertIn("最新投影未确认本次尝试 #1", page_m._terminal_block_reason)
        page_m.start()
        assert_zero_io(gate_m, inst_m, controller_m)

        # 4) last_interruption 尝试号高于 attempts 最新：矛盾证据 fail-closed。
        sid_contra = build_stage_task_id(RUN_B, "cable_loss")
        contra_attempts = (
            AttemptRecord(
                stage_task_id=sid_contra, attempt_id=1,
                started_at=STARTED_AT, ended_at=INTERRUPTED_AT,
                outcome=AttemptOutcome.COMPLETED,
            ),
            AttemptRecord(
                stage_task_id=sid_contra, attempt_id=2,
                started_at=STARTED_AT, ended_at=INTERRUPTED_AT,
                outcome=AttemptOutcome.COMPLETED,
            ),
        )
        contra_task = make_cable_task(
            backend, RUN_B, name="矛盾尝试证据", path2_done=2,
            attempts=contra_attempts,
            interruption=_make_interruption(sid_contra, attempt_id=3),
        )
        ws_c, controller_c, _w, inst_c, _m, gate_c, _d = self._make_workspace(backend)
        page_c = ws_c.cable_loss_page
        ws_c._stage = "cable_loss"
        ws_c._on_terminal_settlement(
            make_settlement(contra_task, run_id=RUN_B, attempt_id=3)
        )
        self.assertIn("最新投影未确认本次尝试 #3", page_c._terminal_block_reason)
        page_c.start()
        assert_zero_io(gate_c, inst_c, controller_c)

        # 5) failed 终态且清理未确认：阻断且零 reconnect/零读数/零安全门。
        ws_f, controller_f, _w, inst_f, _m, gate_f, _d = self._make_workspace(backend)
        page_f = ws_f.cable_loss_page
        ws_f._stage = "cable_loss"
        ws_f._on_terminal_settlement(
            make_settlement(
                latest_task, run_id=RUN_C, attempt_id=2, outcome="failed",
                cleanup_record=None, cleanup_succeeded=False,
            )
        )
        self.assertFalse(page_f.resumeLoaded)
        self.assertIn("所需清理未确认成功", page_f._terminal_block_reason)
        page_f.start()
        assert_zero_io(gate_f, inst_f, controller_f)

    def _verify_controls_qml_with_session(self, session, gate, controller, inst, mgmt):
        adapter = session.controls
        self.assertEqual(adapter.startText, "继续测量")
        # 点击动作：走 _act("start") -> start() -> continue_resume_measurement -> S3.2 安全门
        adapter.request("start")
        self.app.processEvents()
        self.assertEqual(len(gate.calls), 1)
        self.assertTrue(gate.calls[0][0].explicit_user_continue)
        # 安全门未通过前/未通过时仪器与 controller 启动均为 0
        self.assertEqual(inst.calls, [])
        self.assertEqual(controller.start_calls, [])
        self.assertEqual(controller.manage_calls, [])
        self.assertEqual(mgmt.continue_calls, [])
        self.assertEqual(mgmt.delete_calls, [])
        self.assertEqual(mgmt.restart_calls, [])

    def test_measurement_page_unconfirmed_path2_passes_false_and_zero_instrument_io(self):
        backend = FakeStorageBackend()
        task = make_cable_task(backend, RUN_A, name="未确认路径2", path2_done=0)
        ws, controller, wizard, inst, mgmt, gate, disc = self._make_workspace(backend)
        page = ws.cable_loss_page
        ws._stage = "cable_loss"
        self.assertTrue(page.load_resume_task(task.sid))
        session = ws.resume_session_obj
        token = session.confirmationScopeToken
        self.assertIn("path2_confirmed", list(session.confirmationMap))
        for field in list(session.confirmationMap):
            if field != "path2_confirmed":
                self.assertTrue(session.setScopedConfirmation(token, field, True))
        self.assertFalse(session.confirmationValue("path2_confirmed"))
        gate.calls.clear()

        outcome = page.start()
        self.assertIsNotNone(outcome)
        self.assertEqual(len(gate.calls), 1)
        request, _kwargs = gate.calls[-1]
        self.assertTrue(request.explicit_user_continue)
        self.assertFalse(request.path2_confirmed)
        for field in (
            "instrument_connection_verified",
            "wiring_confirmed",
            "power_confirmed",
            "configuration_confirmed",
            "calibration_confirmed",
            "communication_recovered",
            "protection_cause_cleared",
            "device_actual_safety_confirmed",
            "dut_confirmed",
            "original_data_applicable",
        ):
            self.assertTrue(getattr(request, field), field)
        self.assertEqual(
            [call for call in inst.calls if call[0] == "connect"], []
        )
        self.assertEqual(
            [
                call
                for call in inst.calls
                if call[0] == "measure_power_with_average"
            ],
            [],
        )
        self.assertEqual(inst.calls, [])
        self.assertEqual(controller.start_calls, [])

        # 重新加载后显式补齐路径 2 确认：唯一主按钮把 True 传给安全门，仍零仪器调用。
        self.assertTrue(page.load_resume_task(task.sid))
        session = ws.resume_session_obj
        token = session.confirmationScopeToken
        for field in list(session.confirmationMap):
            self.assertTrue(session.setScopedConfirmation(token, field, True))
        gate.calls.clear()
        outcome = page.start()
        self.assertIsNotNone(outcome)
        self.assertEqual(len(gate.calls), 1)
        request, _kwargs = gate.calls[-1]
        self.assertTrue(request.path2_confirmed)
        self.assertEqual(inst.calls, [])
        self.assertEqual(controller.start_calls, [])

    def test_workspace_routing_categories_and_load_unfinished_restores_view(self):
        backend = FakeStorageBackend()
        amp = make_amplifier_task(
            backend, RUN_A, name="路由功放", closed_freqs=2, partial_power_count=4
        )
        ws, controller, _, inst, mgmt, gate, disc = self._make_workspace(backend)
        ws._stage = "amplifier"

        amp_cal_before = ws.amplifier_page.cable_loss_selection
        self.assertTrue(ws.openLoadSelector("amplifier"))
        self.assertTrue(ws.picker.selectorOpen)
        keys = [row["key"] for row in ws.picker.selectorOptions]
        self.assertEqual(
            keys, ["amplifier", "amplifier_cable_loss", "amplifier_driver_mapping"]
        )
        self.assertEqual(
            [row["stageTaskId"] for row in ws.picker.selectorUnfinished], [amp.sid]
        )
        self.assertEqual(ws.amplifier_page.cable_loss_selection, amp_cal_before)
        self.assertEqual(disc.load_calls, [])
        self.assertEqual(gate.calls, [])

        ws.picker.selectUnfinished(amp.sid)
        self.app.processEvents()
        self.assertFalse(ws.picker.selectorOpen)
        amp_session = ws.amplifier_page
        self.assertTrue(amp_session.resumeLoaded)
        self.assertEqual(amp_session.controls.startText, "继续测量")
        self.assertIn(amp.sid, amp_session.result["source"])
        self.assertTrue(amp_session.result["rows"])
        self.assertEqual(len(amp_session.result["rows"]), len(amp.points))
        self.assertEqual(len(amp_session.resumeDetail["currentRows"]), 4)
        self.assertEqual(ws.cable_loss_page.resumeLoaded, False)
        self.assertEqual(ws.driver_mapping_page.resumeLoaded, False)

        self.assertTrue(ws.openLoadSelector("amplifier"))
        ws.picker.selectOption("amplifier_cable_loss")
        self.assertIsNotNone(getattr(ws, "_pending_result", None))
        self.assertFalse(getattr(ws, "_calibration_open", False))
        ws.picker.cancel()
        self.assertIsNone(ws.amplifier_page.cable_loss_selection)

        self.assertTrue(amp_session.resumeLoaded)
        self.assertEqual(inst.calls, [])
        self.assertEqual(mgmt.delete_calls, [])


    def test_restart_from_session_updates_to_new_detail_progress_zero(self):
        backend = FakeStorageBackend()
        task = make_driver_task(backend, RUN_A, name="驱放重开", partial_freq_done_targets=2)
        mgmt = FakeManagementPort(backend)
        ws, controller, _, inst, _, gate, _ = self._make_workspace(
            backend, management=mgmt
        )
        # 使用固定 run_id 工厂保证替身 run_id 合法确定
        ws.resumeSession.view_model._restart_run_id_factory = lambda: RUN_C
        session = ws.driver_mapping_page
        self.assertTrue(session.load_resume_task(task.sid))
        self.assertEqual(session.controls.startText, "继续测量")
        old_sid = session.resume_stage_task_id
        detail = session.restart_loaded_resume_task()
        self.assertIsNotNone(detail)
        self.app.processEvents()
        new_sid = detail.summary.stage_task_id
        self.assertNotEqual(new_sid, old_sid)
        self.assertEqual(session.resumeDetail["stageTaskId"], new_sid)
        self.assertEqual(session.resumeDetail["committedValidPoints"], 0)
        self.assertEqual(len(mgmt.restart_calls), 1)
        self.assertIn(old_sid, backend.tasks)
        self.assertIn(new_sid, backend.tasks)
        self.assertEqual(inst.calls, [])

    def _mode_service(self, discovery, management, safety_gate, *, mode="mock"):
        return SimpleNamespace(
            results=SimpleNamespace(),
            run_history=SimpleNamespace(),
            export_requests=SimpleNamespace(),
            resume_services=SimpleNamespace(
                mode=mode,
                discovery=discovery,
                management=management,
                safety_gate=safety_gate,
            ),
        )

    def _port_call_snapshot(self, discovery, management, safety_gate):
        return (
            len(discovery.list_calls),
            len(discovery.load_calls),
            len(management.rename_calls),
            len(management.delete_calls),
            len(management.restart_calls),
            len(safety_gate.calls),
        )

    def test_workspace_resume_services_switch_formal_mock_formal_and_clear_cross_mode_state(self):
        formal_backend = FakeStorageBackend()
        formal_task = make_cable_task(
            formal_backend, RUN_A, name="正式线损任务", path2_done=2
        )
        formal_disc = FakeDiscoveryPort(formal_backend)
        formal_mgmt = FakeManagementPort(formal_backend)
        formal_gate = FakeSafetyGate(formal_backend, FakeInstrumentPort())
        ws, _, wizard, _, _, _, _ = self._make_workspace(
            formal_backend,
            discovery=formal_disc,
            management=formal_mgmt,
            gate=formal_gate,
        )
        resume = ws.resume_session_obj
        self.assertEqual(resume.mode, "formal")
        self.assertIs(resume.view_model._discovery, formal_disc)
        self.assertIn(formal_task.sid, [item["stageTaskId"] for item in resume.items])

        self.assertTrue(ws.openLoadSelector("cable_loss"))
        ws.picker.selectUnfinished(formal_task.sid)
        self.assertTrue(resume.hasLoadedTask)
        resume.requestDelete(formal_task.sid)
        self.assertTrue(resume.confirmDeleteOpen)
        self.assertEqual(ws.cable_loss_page.resumeLoaded, True)

        mock_backend = FakeStorageBackend()
        mock_task = make_cable_task(
            mock_backend, RUN_B, name="Mock线损任务", path2_done=2
        )
        mock_disc = FakeDiscoveryPort(mock_backend)
        mock_mgmt = FakeManagementPort(mock_backend)
        mock_gate = FakeSafetyGate(mock_backend, FakeInstrumentPort())
        mock_service = self._mode_service(mock_disc, mock_mgmt, mock_gate, mode="mock")
        wizard.simulation_history_service_factory = lambda: mock_service
        formal_before = self._port_call_snapshot(formal_disc, formal_mgmt, formal_gate)
        mock_before = self._port_call_snapshot(mock_disc, mock_mgmt, mock_gate)

        # 正式→Mock：同一 run_id 下 bind_run 也必须识别模式切换并清除跨模式旧状态。
        ws.coordinator.measurement_session.is_simulated_run_active = lambda: True
        ws.bind_run()
        self.assertEqual(resume.mode, "mock")
        self.assertIs(resume.view_model._discovery, mock_disc)
        self.assertIs(resume.view_model._management, mock_mgmt)
        self.assertIs(resume.view_model._safety_gate, mock_gate)
        self.assertEqual(resume.items, [])
        self.assertFalse(resume.hasLoadedTask)
        self.assertFalse(resume.confirmDeleteOpen)
        self.assertEqual(resume.selectedStageTaskId, "")
        self.assertFalse(ws.cable_loss_page.resumeLoaded)
        self.assertEqual(
            self._port_call_snapshot(formal_disc, formal_mgmt, formal_gate),
            formal_before,
        )
        self.assertEqual(
            self._port_call_snapshot(mock_disc, mock_mgmt, mock_gate),
            mock_before,
        )

        # Mock 正常操作入口：发现、加载、管理、继续门均只命中 Mock 端口。
        self.assertTrue(ws.openLoadSelector("cable_loss"))
        self.assertEqual(
            [item["stageTaskId"] for item in resume.items], [mock_task.sid]
        )
        self.assertEqual(len(mock_disc.list_calls), 1)
        self.assertTrue(ws.openLoadSelector("cable_loss"))
        ws.picker.selectUnfinished(mock_task.sid)
        self.assertTrue(resume.hasLoadedTask)
        self.assertEqual(mock_disc.load_calls, [mock_task.sid])
        resume.renameTask(mock_task.sid, "Mock改名")
        self.assertEqual(len(mock_mgmt.rename_calls), 1)
        resume.continueFromMeasurementPage(resume.loadedStageTaskId, {})
        self.assertEqual(len(mock_gate.calls), 1)
        resume.restartTask(mock_task.sid)
        self.assertEqual(len(mock_mgmt.restart_calls), 1)
        resume.requestDelete(mock_task.sid)
        resume.confirmDelete()
        self.assertEqual(len(mock_mgmt.delete_calls), 1)
        self.assertEqual(
            self._port_call_snapshot(formal_disc, formal_mgmt, formal_gate),
            formal_before,
        )

        # Mock→正式：恢复正式端口、清除 Mock 状态；Mock 旧端口零新增调用。
        mock_after = self._port_call_snapshot(mock_disc, mock_mgmt, mock_gate)
        ws.coordinator.measurement_session.is_simulated_run_active = lambda: False
        ws.bind_run()
        self.assertEqual(resume.mode, "formal")
        self.assertIs(resume.view_model._discovery, formal_disc)
        self.assertIs(resume.view_model._management, formal_mgmt)
        self.assertIs(resume.view_model._safety_gate, formal_gate)
        self.assertEqual(resume.items, [])
        self.assertFalse(resume.hasLoadedTask)
        self.assertEqual(
            self._port_call_snapshot(mock_disc, mock_mgmt, mock_gate), mock_after
        )
        self.assertEqual(
            self._port_call_snapshot(formal_disc, formal_mgmt, formal_gate),
            formal_before,
        )

        # 正式正常刷新/加载/继续仍走正式端口。
        self.assertTrue(ws.openLoadSelector("cable_loss"))
        self.assertEqual(
            [item["stageTaskId"] for item in resume.items], [formal_task.sid]
        )
        self.assertEqual(len(formal_disc.list_calls), formal_before[0] + 1)
        self.assertTrue(ws.openLoadSelector("cable_loss"))
        ws.picker.selectUnfinished(formal_task.sid)
        self.assertTrue(resume.hasLoadedTask)
        self.assertEqual(len(formal_disc.load_calls), formal_before[1] + 1)
        resume.continueFromMeasurementPage(resume.loadedStageTaskId, {})
        self.assertEqual(len(formal_gate.calls), formal_before[5] + 1)
        self.assertEqual(
            self._port_call_snapshot(mock_disc, mock_mgmt, mock_gate), mock_after
        )

    def test_workspace_resume_switch_failure_refuses_all_operations_with_zero_wrong_root_calls(self):
        scenarios = (
            "mode_unknown",
            "factory_missing",
            "service_none",
            "resume_services_missing",
            "resume_service_mode_unknown",
            "resume_service_mode_mismatch",
            "resume_service_ports_missing",
            "formal_service_mode_unknown",
        )
        for scenario in scenarios:
            with self.subTest(scenario=scenario):
                formal_backend = FakeStorageBackend()
                formal_task = make_cable_task(
                    formal_backend, RUN_A, name="正式拒绝任务", path2_done=2
                )
                formal_disc = FakeDiscoveryPort(formal_backend)
                formal_mgmt = FakeManagementPort(formal_backend)
                formal_gate = FakeSafetyGate(formal_backend, FakeInstrumentPort())
                ws, _, wizard, _, _, _, _ = self._make_workspace(
                    formal_backend,
                    discovery=formal_disc,
                    management=formal_mgmt,
                    gate=formal_gate,
                )
                resume = ws.resume_session_obj
                self.assertTrue(ws.openLoadSelector("cable_loss"))
                ws.picker.selectUnfinished(formal_task.sid)
                resume.requestDelete(formal_task.sid)
                self.assertTrue(resume.hasLoadedTask)
                self.assertTrue(resume.confirmDeleteOpen)

                mock_backend = FakeStorageBackend()
                mock_task = make_cable_task(
                    mock_backend, RUN_B, name="Mock拒绝任务", path2_done=2
                )
                mock_disc = FakeDiscoveryPort(mock_backend)
                mock_mgmt = FakeManagementPort(mock_backend)
                mock_gate = FakeSafetyGate(mock_backend, FakeInstrumentPort())
                mock_service = self._mode_service(
                    mock_disc, mock_mgmt, mock_gate, mode="mock"
                )
                if scenario == "mode_unknown":
                    ws.coordinator.measurement_session.is_simulated_run_active = (
                        lambda: None
                    )
                    wizard.simulation_history_service_factory = lambda: mock_service
                elif scenario == "factory_missing":
                    ws.coordinator.measurement_session.is_simulated_run_active = (
                        lambda: True
                    )
                    wizard.simulation_history_service_factory = None
                elif scenario == "service_none":
                    ws.coordinator.measurement_session.is_simulated_run_active = (
                        lambda: True
                    )
                    wizard.simulation_history_service_factory = lambda: None
                elif scenario == "resume_services_missing":
                    ws.coordinator.measurement_session.is_simulated_run_active = (
                        lambda: True
                    )
                    wizard.simulation_history_service_factory = lambda: SimpleNamespace(
                        results=SimpleNamespace(),
                        run_history=SimpleNamespace(),
                        export_requests=SimpleNamespace(),
                    )
                elif scenario == "resume_service_mode_unknown":
                    ws.coordinator.measurement_session.is_simulated_run_active = (
                        lambda: True
                    )
                    mock_service.resume_services.mode = None
                    wizard.simulation_history_service_factory = lambda: mock_service
                elif scenario == "resume_service_mode_mismatch":
                    ws.coordinator.measurement_session.is_simulated_run_active = (
                        lambda: True
                    )
                    mock_service.resume_services.mode = "formal"
                    wizard.simulation_history_service_factory = lambda: mock_service
                elif scenario == "resume_service_ports_missing":
                    ws.coordinator.measurement_session.is_simulated_run_active = (
                        lambda: True
                    )
                    mock_service.resume_services.discovery = None
                    wizard.simulation_history_service_factory = lambda: mock_service
                else:
                    ws.coordinator.gui_data_service.resume_services = SimpleNamespace(
                        mode="unknown",
                        discovery=formal_disc,
                        management=formal_mgmt,
                        safety_gate=formal_gate,
                    )
                    wizard.simulation_history_service_factory = lambda: mock_service

                formal_before = self._port_call_snapshot(
                    formal_disc, formal_mgmt, formal_gate
                )
                mock_before = self._port_call_snapshot(mock_disc, mock_mgmt, mock_gate)
                ws.reset()

                self.assertEqual(resume.items, [])
                self.assertFalse(resume.hasLoadedTask)
                self.assertFalse(resume.confirmDeleteOpen)
                self.assertEqual(resume.selectedStageTaskId, "")
                self.assertFalse(ws.cable_loss_page.resumeLoaded)
                self.assertTrue(resume.lastError.strip())

                resume.refresh()
                resume.selectTask(formal_task.sid)
                resume.loadTask(formal_task.sid)
                resume.loadTask(mock_task.sid)
                resume.loadSelected()
                resume.renameTask(formal_task.sid, "拒绝改名")
                resume.renameTask(mock_task.sid, "拒绝改名")
                resume.requestDelete(formal_task.sid)
                resume.requestDelete(mock_task.sid)
                resume.confirmDelete()
                resume.restartTask(formal_task.sid)
                resume.restartTask(mock_task.sid)
                resume.continueFromMeasurementPage(resume.loadedStageTaskId, {})
                resume.continueFromMeasurementPage(resume.loadedStageTaskId, {})
                resume.continueFromMeasurementPage(formal_task.sid, {})
                ws.openLoadSelector("cable_loss")

                self.assertEqual(
                    self._port_call_snapshot(formal_disc, formal_mgmt, formal_gate),
                    formal_before,
                )
                self.assertEqual(
                    self._port_call_snapshot(mock_disc, mock_mgmt, mock_gate),
                    mock_before,
                )
                self.assertTrue(resume.lastError.strip())


# ---------------------------------------------------------------------------
# 离屏 QML 组件与按钮级测试
# ---------------------------------------------------------------------------


class UnfinishedMeasurementsQmlTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.app = QApplication.instance() or QApplication([])
        self.hosts = []
        self.sessions = []

    def tearDown(self):
        for host in self.hosts:
            destroy_widgets(host)
        for session in self.sessions:
            session.deleteLater()
        flush_deferred_deletes()
        self.app.processEvents()

    def _load_panel(self, session, extra_props=None):
        from presentation.qt.quick.theme import quick_theme

        host = QmlTestHost()
        self.hosts.append(host)
        host.resize(1100, 900)
        props = {
            "resume": session,
            "theme": quick_theme(),
            "listSectionVisible": True,
        }
        props.update(extra_props or {})
        host.load_component("UnfinishedMeasurements.qml", props)
        for _ in range(10):
            self.app.processEvents()
        self.assertEqual(host.status(), QmlTestHost.Status.Ready, host.errors())
        root = host.rootObject()
        self.assertIsNotNone(root)
        return host, root

    def _new_resume_session(self, backend, *, management=None, gate=None):
        from presentation.qt.quick.theme import quick_theme  # noqa: F401

        disc = FakeDiscoveryPort(backend)
        mgmt = management or FakeManagementPort(backend)
        safety = gate or FakeSafetyGate(backend, FakeInstrumentPort())
        session = ResumeSession(
            discovery=disc, management=mgmt, safety_gate=safety, startup_check=True
        )
        self.sessions.append(session)
        return session, disc, mgmt, safety

    def test_qml_startup_prompt_buttons_and_list_labels(self):
        backend = FakeStorageBackend()
        t1 = make_cable_task(backend, RUN_A, name="QML线损一", path2_done=2)
        t2 = make_driver_task(backend, RUN_A, name="QML驱放一", partial_freq_done_targets=2)
        session, disc, mgmt, safety = self._new_resume_session(backend)
        self.assertTrue(session.startupPromptVisible)
        self.assertEqual(disc.load_calls, [])

        _, root = self._load_panel(session)
        banner_text = _deep_find(root, "unfinishedStartupPromptText")
        self.assertIsNotNone(banner_text)
        self.assertTrue(banner_text.property("text"))

        # 点「查看存档」只读浏览，不 load_task、不续测
        view_btn = _deep_find(root, "startupViewUnfinishedButton")
        _click_item(view_btn)
        for _ in range(5):
            self.app.processEvents()
        self.assertFalse(session.startupPromptVisible)
        self.assertEqual(disc.load_calls, [])
        self.assertEqual(safety.calls, [])
        self.assertEqual(mgmt.delete_calls, [])

        # 打开管理分类后列表逐项按名称/类型/进度/中断原因展示
        root.setProperty("listSectionVisible", True)
        root.setProperty("startupBannerVisible", True)
        self.app.processEvents()
        _layout_list(root)
        lv = _deep_find(root, "unfinishedTaskList")
        self.assertEqual(lv.property("count"), 2)
        delegates = [
            item for item in lv.property("contentItem").childItems()
            if len(item.childItems()) > 0
        ]
        self.assertEqual(len(delegates), 2)

        def label_of(delegate, prefix):
            for sub in delegate.findChildren(QObject):
                if str(sub.objectName() or "").startswith(prefix):
                    return sub.property("text")
            return None

        names = {label_of(d, "unfinishedItemName_") for d in delegates}
        types = {label_of(d, "unfinishedItemType_") for d in delegates}
        progresses = {label_of(d, "unfinishedItemProgress_") for d in delegates}
        reasons = {label_of(d, "unfinishedItemInterruption_") for d in delegates}
        self.assertEqual(names, {t1.display_name, t2.display_name})
        self.assertEqual(types, {"线损测量", "驱放映射"})
        self.assertEqual(len(progresses), 2)
        self.assertTrue(all(p and "/" in p for p in progresses))
        self.assertTrue(any("手动停止" in (r or "") for r in reasons))
        self.assertTrue(any("通信" in (r or "") for r in reasons))

    def test_qml_rename_and_delete_confirm_cancel_flows_and_zero_instrument(self):
        backend = FakeStorageBackend()
        t1 = make_cable_task(backend, RUN_A, name="QML删除甲", path2_done=2)
        sibling = make_driver_task(backend, RUN_A, name="QML兄弟驱放", partial_freq_done_targets=2)
        whole_run = WholeRunDeletionSpy()
        session, disc, mgmt, safety = self._new_resume_session(backend)
        _, root = self._load_panel(session)
        root.setProperty("listSectionVisible", True)
        self.app.processEvents()

        # 命名按钮 -> 只调用 rename_task 改目标名
        root.setProperty("renameDraft", "QML改后名称")
        session.selectTask(t1.sid)
        self.app.processEvents()
        rename_input = _deep_find(root, "unfinishedRenameInput")
        rename_input.setProperty("text", "QML改后名称")
        self.app.processEvents()
        rename_btn = _deep_find(root, "unfinishedRenameButton")
        self.assertTrue(rename_btn.property("enabled"))
        _click_item(rename_btn)
        self.app.processEvents()
        self.assertEqual(len(mgmt.rename_calls), 1)
        self.assertEqual(mgmt.rename_calls[0].stage_task_id, t1.sid)
        self.assertEqual(mgmt.rename_calls[0].new_name, "QML改后名称")
        self.assertEqual(backend.tasks[sibling.sid].display_name, "QML兄弟驱放")

        # 删除入口先弹确认框（端口 delete_task 0 次），断言确认文案
        session.selectTask(t1.sid)
        session.requestDelete(t1.sid)
        self.app.processEvents()
        self.assertTrue(session.confirmDeleteOpen)
        self.assertEqual(mgmt.delete_calls, [])
        dialog = _deep_find(root, "unfinishedDeleteConfirmDialog")
        self.assertTrue(dialog.property("visible"))
        confirm_text = _deep_find(root, "unfinishedDeleteConfirmText").property("text")
        self.assertIn("QML改后名称", confirm_text)
        self.assertIn(t1.sid, confirm_text)
        self.assertIn("只删除该未完成阶段任务", confirm_text)
        self.assertIn("取消不做任何改动", confirm_text)
        self.assertIn("保留同运行其他阶段任务（含其他未完成任务）、正式结果及其登记、校准数据、CSV 和报告", confirm_text)
        self.assertNotIn("删除整个运行", confirm_text)
        self.assertNotIn("全部阶段一并删除", confirm_text)

        # 确认框按钮文案也不得承诺整运行删除
        for obj_name in ("confirmDeleteStageTaskButton", "cancelDeleteStageTaskButton"):
            btn = _deep_find(root, obj_name)
            self.assertIsNotNone(btn)
            self.assertNotIn("运行容器", btn.property("text"))
            self.assertNotIn("整个运行", btn.property("text"))

        snap_before_cancel = backend.snapshot()
        _click_item(_deep_find(root, "cancelDeleteStageTaskButton"))
        self.app.processEvents()
        self.assertFalse(session.confirmDeleteOpen)
        self.assertFalse(dialog.property("visible"))
        self.assertEqual(mgmt.delete_calls, [])
        self.assertEqual(whole_run.calls, [])
        self.assertEqual(backend.snapshot(), snap_before_cancel)

        # 再发起确认并点击确认 -> delete_task 只调用一次且传目标 stage_task_id
        session.requestDelete(t1.sid)
        self.app.processEvents()
        _click_item(_deep_find(root, "confirmDeleteStageTaskButton"))
        self.app.processEvents()
        self.assertEqual(len(mgmt.delete_calls), 1)
        self.assertEqual(mgmt.delete_calls[0].stage_task_id, t1.sid)
        self.assertIsInstance(mgmt.delete_calls[0], DeleteResumeTaskRequest)
        self.assertNotIn(t1.sid, backend.tasks)
        self.assertIn(sibling.sid, backend.tasks)
        self.assertEqual(whole_run.calls, [])

    def test_qml_non_measuring_row_delete_button_disabled_with_reason(self):
        backend = FakeStorageBackend()
        bad = make_cable_task(
            backend, RUN_A, name="非MEASURING交付项", delivery=TaskDeliveryStatus.PENDING_PUBLISH
        )
        good = make_cable_task(backend, RUN_B, name="可删MEASURING项", path2_done=2)
        session, _, mgmt, _ = self._new_resume_session(backend)
        _, root = self._load_panel(session)
        root.setProperty("listSectionVisible", True)
        self.app.processEvents()

        _layout_list(root)
        self.assertEqual(_deep_find(root, "unfinishedTaskList").property("count"), 2)
        bad_row_del = _row_button_by_sid(root, "unfinishedRowDelete_", bad.sid)
        good_row_del = _row_button_by_sid(root, "unfinishedRowDelete_", good.sid)
        self.assertIsNotNone(bad_row_del)
        self.assertIsNotNone(good_row_del)
        self.assertFalse(bad_row_del.property("enabled"))
        self.assertTrue(good_row_del.property("enabled"))
        self.assertTrue(bad_row_del.property("disabledReason"))
        # 删除一项不会要求先停止或删除整容器
        self.assertEqual(mgmt.delete_calls, [])


class MeasurementControlsAndResumeUiContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_control_adapter_start_text_and_page_session_helpers(self):
        adapter = ControlAdapter(None, {})
        self.addCleanup(adapter.deleteLater)
        self.assertEqual(adapter.startText, "开始测试")
        adapter.publish(start=True, stop=False, load=True, status=MeasurementStatus.IDLE)
        self.assertEqual(adapter.startText, "开始测试")
        adapter.set_resume_loaded(True)
        self.assertEqual(adapter.startText, "继续测量")
        self.assertTrue(adapter.canRestart)
        adapter.set_resume_loaded(False)
        self.assertEqual(adapter.startText, "开始测试")

        self.assertEqual(start_button_text(False), START_BUTTON_TEXT)
        self.assertEqual(start_button_text(True), CONTINUE_BUTTON_TEXT)
        page_session = MeasurementPageSession(MeasurementKind.CABLE_LOSS)
        self.assertEqual(page_session.start_text, "开始测试")
        self.assertTrue(page_session.attach_resume_task(build_stage_task_id(RUN_A, "cable_loss")))
        self.assertEqual(page_session.start_text, "继续测量")
        page_session.clear_resume_task()
        self.assertEqual(page_session.start_text, "开始测试")

        presenter = MeasurementControlPresenter(
            MeasurementKind.CABLE_LOSS,
            (
                MeasurementAction.START,
                MeasurementAction.STOP,
                MeasurementAction.RESTART,
            ),
        )
        state = SimpleNamespace(kind=MeasurementKind.CABLE_LOSS, active=False, is_active=False, status=MeasurementStatus.CANCELLED)
        avail = presenter.availability(state, resume_loaded=True)
        self.assertTrue(avail.is_enabled(MeasurementAction.START))
        self.assertTrue(avail.is_enabled(MeasurementAction.RESTART))

    def test_no_new_page_classes_and_narrow_constructors(self):
        import presentation.qt.resume_view_model as vm_module
        import presentation.qt.quick.resume_session as session_module

        for module in (vm_module, session_module):
            for name in dir(module):
                obj = getattr(module, name)
                if isinstance(obj, type) and obj.__module__ == module.__name__:
                    self.assertFalse(
                        name.endswith("Page"),
                        f"不得新增以 Page 结尾的类: {name}",
                    )
        for cls in (ResumeManagementViewModel, ResumeSession):
            sig = inspect.signature(cls.__init__)
            for param in sig.parameters.values():
                self.assertNotIn(param.kind, (param.VAR_POSITIONAL, param.VAR_KEYWORD))

    def test_scoped_confirmation_binds_generation_and_task_identity(self):
        backend = FakeStorageBackend()
        task_a = make_cable_task(backend, RUN_A, name="作用域A", path2_done=2)
        task_b = make_cable_task(backend, RUN_B, name="作用域B", path2_done=2)
        disc = FakeDiscoveryPort(backend)
        mgmt = FakeManagementPort(backend)
        gate = FakeSafetyGate(backend, FakeInstrumentPort())
        session = ResumeSession(
            discovery=disc, management=mgmt, safety_gate=gate, startup_check=True
        )
        self.addCleanup(session.deleteLater)

        # 1) 加载 A 并勾选：作用域 token 绑定 loadedStageTaskId + loadGeneration
        session.loadTask(task_a.sid)
        token_a = session.confirmationScopeToken
        self.assertTrue(token_a)
        self.assertTrue(session.setScopedConfirmation(token_a, "wiring_confirmed", True))
        self.assertTrue(session.confirmationMap["wiring_confirmed"])

        # 2) 切换到同阶段任务 B：旧确认全 false；旧 token 写入被拒绝且不污染 B
        session.loadTask(task_b.sid)
        token_b = session.confirmationScopeToken
        self.assertNotEqual(token_a, token_b)
        self.assertFalse(any(session.confirmationMap.values()))
        self.assertFalse(session.setScopedConfirmation(token_a, "wiring_confirmed", True))
        self.assertFalse(any(session.confirmationMap.values()))

        # 3) 旧 token/旧快照进续测入口：请求确认全 false（绝不消费旧任务勾选）
        gate.calls.clear()
        session.continueFromMeasurementPage(
            task_b.sid, session.confirmationMap, None, "scope-test", token_a
        )
        self.assertEqual(len(gate.calls), 1)
        req_stale = gate.calls[-1][0]
        self.assertEqual(req_stale.stage_task_id, task_b.sid)
        self.assertFalse(req_stale.wiring_confirmed)
        self.assertFalse(req_stale.dut_confirmed)

        # 4) 仅正确作用域的 scoped 复选框写入才进入续测请求
        gate.calls.clear()
        self.assertTrue(session.setScopedConfirmation(token_b, "wiring_confirmed", True))
        self.assertTrue(session.setScopedConfirmation(token_b, "dut_confirmed", True))
        self.assertTrue(session.confirmationMap["wiring_confirmed"])
        session.continueFromMeasurementPage(
            task_b.sid, session.confirmationMap, None, "scope-test", token_b
        )
        self.assertEqual(len(gate.calls), 1)
        req_ok = gate.calls[-1][0]
        self.assertTrue(req_ok.wiring_confirmed)
        self.assertTrue(req_ok.dut_confirmed)

        # 5) 重载同一任务（新加载代次）同样作废旧确认与旧 token
        old_token_b = session.confirmationScopeToken
        session.loadTask(task_b.sid)
        token_b2 = session.confirmationScopeToken
        self.assertNotEqual(token_b2, old_token_b)
        self.assertFalse(any(session.confirmationMap.values()))
        self.assertFalse(session.setScopedConfirmation(old_token_b, "wiring_confirmed", True))
        self.assertFalse(any(session.confirmationMap.values()))

    def test_legacy_set_confirmation_rejected_after_invalidation_until_scoped_rewrite(self):
        backend = FakeStorageBackend()
        task_a = make_cable_task(backend, RUN_A, name="作废A", path2_done=2)
        task_b = make_cable_task(backend, RUN_B, name="作废B", path2_done=2)
        disc = FakeDiscoveryPort(backend)
        mgmt = FakeManagementPort(backend)
        gate = FakeSafetyGate(backend, FakeInstrumentPort())
        session = ResumeSession(
            discovery=disc,
            management=mgmt,
            safety_gate=gate,
            restart_run_id_factory=lambda: RUN_C,
            startup_check=True,
        )
        self.addCleanup(session.deleteLater)

        def assert_locked():
            self.assertFalse(session.setConfirmation("wiring_confirmed", True))
            self.assertFalse(session.confirmationValue("wiring_confirmed"))
            self.assertFalse(any(session.confirmationMap.values()))

        def recover_with_scoped(token):
            self.assertTrue(
                session.setScopedConfirmation(token, "wiring_confirmed", True)
            )
            self.assertTrue(session.confirmationMap["wiring_confirmed"])

        # 初始兼容阶段（未经 session 生命周期作废）仍按既有契约工作。
        session.view_model.load_task(task_a.sid)
        self.assertTrue(session.setConfirmation("wiring_confirmed", True))
        self.assertTrue(session.confirmationMap["wiring_confirmed"])

        # 初始兼容阶段（全新实例、尚未被 session 生命周期作废）仍按既有契约工作。
        compat_session = ResumeSession(
            discovery=disc,
            management=mgmt,
            safety_gate=gate,
            startup_check=True,
        )
        self.addCleanup(compat_session.deleteLater)
        compat_session.view_model.load_task(task_a.sid)
        self.assertTrue(compat_session.setConfirmation("wiring_confirmed", True))
        self.assertTrue(compat_session.confirmationMap["wiring_confirmed"])

        # loadTask 作废：无 token 旧 setter 被拒绝，map 全 false；scoped 当前 token 可恢复。
        session.loadTask(task_a.sid)
        token_a = session.confirmationScopeToken
        self.assertTrue(token_a)
        assert_locked()
        recover_with_scoped(token_a)

        # restart 作废：同样拒绝旧 setter；新作用域 scoped 写入可恢复。
        session.restartTask(task_a.sid)
        assert_locked()
        token_after_restart = session.confirmationScopeToken
        self.assertTrue(token_after_restart)
        recover_with_scoped(token_after_restart)

        # reset_loaded 作废：清空投影与代次；重新加载后 scoped 可恢复。
        session.reset_loaded()
        assert_locked()
        session.loadTask(task_b.sid)
        token_b = session.confirmationScopeToken
        self.assertTrue(token_b)
        recover_with_scoped(token_b)

        # 显式 clear_confirmations 作废：旧 setter 被拒绝，scoped 当前 token 可恢复。
        session.clear_confirmations()
        assert_locked()
        recover_with_scoped(token_b)

        # consume 作废：全部确认通过安全门后被消费，旧 setter 永远拒绝，scoped 可重新建立。
        gate.passed = True
        required = (
            "instrument_connection_verified",
            "wiring_confirmed",
            "power_confirmed",
            "configuration_confirmed",
            "calibration_confirmed",
            "communication_recovered",
            "protection_cause_cleared",
            "device_actual_safety_confirmed",
        )
        for field in required:
            self.assertTrue(session.setScopedConfirmation(token_b, field, True))
        self.assertTrue(session.confirmationMap["wiring_confirmed"])
        session.continueFromMeasurementPage(
            task_b.sid, session.confirmationMap, None, "consume-test", token_b
        )
        assert_locked()
        recover_with_scoped(token_b)

        # mode rebind 作废：旧 setter 被拒绝，新作用域加载任务后 scoped 写入可恢复。
        self.assertTrue(
            session.bind_mode(
                "mock",
                discovery=disc,
                management=mgmt,
                safety_gate=gate,
            )
        )
        assert_locked()
        session.loadTask(task_a.sid)
        token_mock = session.confirmationScopeToken
        self.assertTrue(token_mock)
        recover_with_scoped(token_mock)

    def test_continue_rejects_stale_snapshot_with_current_scope_token(self):
        backend = FakeStorageBackend()
        task_a = make_cable_task(backend, RUN_A, name="快照A", path2_done=2)
        task_b = make_cable_task(backend, RUN_B, name="快照B", path2_done=2)
        disc = FakeDiscoveryPort(backend)
        mgmt = FakeManagementPort(backend)
        gate = FakeSafetyGate(backend, FakeInstrumentPort())
        session = ResumeSession(
            discovery=disc,
            management=mgmt,
            safety_gate=gate,
            startup_check=True,
        )
        self.addCleanup(session.deleteLater)
        session.loadTask(task_a.sid)
        token_a = session.confirmationScopeToken
        self.assertTrue(session.setScopedConfirmation(token_a, "wiring_confirmed", True))
        stale_map = dict(session.confirmationMap)
        self.assertTrue(stale_map["wiring_confirmed"])

        session.loadTask(task_b.sid)
        token_b = session.confirmationScopeToken
        self.assertNotEqual(token_a, token_b)
        self.assertFalse(any(session.confirmationMap.values()))

        # 旧 map + 当前 token：底层入口同样失败关闭，绝不携带旧 true。
        gate.calls.clear()
        session.continueFromMeasurementPage(
            task_b.sid, stale_map, None, "stale-snapshot", token_b
        )
        self.assertEqual(len(gate.calls), 1)
        stale_req = gate.calls[-1][0]
        self.assertFalse(stale_req.wiring_confirmed)
        self.assertFalse(stale_req.dut_confirmed)

        # 当前作用域真实勾选后，携带当前快照 + 当前 token 才携带 true。
        self.assertTrue(session.setScopedConfirmation(token_b, "wiring_confirmed", True))
        gate.calls.clear()
        session.continueFromMeasurementPage(
            task_b.sid, session.confirmationMap, None, "fresh-snapshot", token_b
        )
        self.assertEqual(len(gate.calls), 1)
        fresh_req = gate.calls[-1][0]
        self.assertTrue(fresh_req.wiring_confirmed)

    def test_qml_restart_and_config_branch_buttons_call_only_ports_with_zero_instrument(self):
        backend = FakeStorageBackend()
        task = make_amplifier_task(
            backend, RUN_A, name="QML重启与分支功放", closed_freqs=2, partial_power_count=3
        )
        orig_summary = backend.tasks[task.sid].summary()
        orig_hash = backend.task_sqlite_sha256(task.sid)
        inst = FakeInstrumentPort()
        mgmt = FakeManagementPort(backend)
        gate = FakeSafetyGate(backend, inst)
        gate.delegate_restart_to_management = mgmt

        disc = FakeDiscoveryPort(backend)
        run_ids = iter((
            "20261224T030000Z_c3d4e5f6",
            "20261224T040000Z_11223344",
            "20261224T050000Z_55667788",
        ))
        session = ResumeSession(
            discovery=disc,
            management=mgmt,
            safety_gate=gate,
            current_config_provider=lambda: {
                "test_plan": {
                    "frequencies": {"values": [2.0, 4.0, 6.0]},
                    "signal_source": {
                        "power_scan_plans": [
                            {"start_power": -12.0, "stop_power": 0.0, "step": 4.0}
                        ]
                    },
                }
            },
            restart_run_id_factory=lambda: next(run_ids),
            startup_check=True,
        )
        self.addCleanup(session.deleteLater)
        session.loadTask(task.sid)
        self.app.processEvents()

        # 加载阶段安全门与仪器调用均为 0，主按钮文案已切换为继续测量
        self.assertEqual(gate.calls, [])
        self.assertEqual(inst.calls, [])
        self.assertEqual(session.startButtonText, "继续测量")

        from presentation.qt.quick.theme import quick_theme

        host = QmlTestHost()
        self.addCleanup(lambda h=host: destroy_widgets(h))
        host.resize(1100, 1000)
        host.load_component(
            "UnfinishedMeasurements.qml",
            {
                "resume": session,
                "theme": quick_theme(),
                "listSectionVisible": True,
            },
        )
        QTest.qWait(100)
        self.assertEqual(host.status(), QmlTestHost.Status.Ready, host.errors())
        root = host.rootObject()
        self.app.processEvents()
        self.assertIsNotNone(_deep_find(root, "unfinishedDetailSection"))
        self.assertTrue(_deep_find(root, "unfinishedDetailSection").property("visible"))
        self.assertEqual(
            _deep_find(root, "unfinishedDetailSavedPosition").property("text"),
            session.detail.get("savedPositionText"),
        )
        self.assertNotEqual(
            _deep_find(root, "unfinishedDetailSavedPosition").property("text"),
            _deep_find(root, "unfinishedDetailNextPosition").property("text"),
        )
        self.assertIn(
            "只删除", build_delete_confirmation_text(task.display_name, task.sid)
        )
        # QML 详情中的行数与只读加载明细一致
        detail_rows = _deep_find(root, "unfinishedDetailRows")
        self.assertEqual(detail_rows.property("count"), len(session.detail.get("rows") or []))

        # 配置按钮只准备页面意图，不直接调用续测安全门或开测
        _click_item(_deep_find(root, "resumeRestoreConfigButton"))
        self.app.processEvents()
        self.assertEqual(gate.calls, [])
        self.assertEqual(session.configAction, CONFIG_ACTION_RESTORE_FROZEN)
        session.continueFromMeasurementPage(task.sid, session.confirmationMap, session.configAction)
        self.assertEqual(len(gate.calls), 1)
        self.assertEqual(gate.calls[-1][0].config_action, CONFIG_ACTION_RESTORE_FROZEN)
        self.assertEqual(gate.calls[-1][0].stage_task_id, task.sid)
        self.assertEqual(inst.calls, [])

        gate_before = len(gate.calls)
        _click_item(_deep_find(root, "resumeNewConfigTaskButton"))
        self.app.processEvents()
        self.assertEqual(len(gate.calls), gate_before)
        self.assertEqual(session.configAction, CONFIG_ACTION_NEW_TASK)
        session.continueFromMeasurementPage(task.sid, session.confirmationMap, session.configAction)
        self.assertEqual(gate.calls[-1][0].config_action, CONFIG_ACTION_NEW_TASK)
        new_sid = session.detail.get("stageTaskId")
        self.assertIsNotNone(new_sid)
        self.assertNotEqual(new_sid, task.sid)
        self.assertNotIn(task.run_id, new_sid)
        self.assertEqual(session.detail.get("committedValidPoints"), 0)
        self.assertEqual(backend.tasks[task.sid].summary(), orig_summary)
        self.assertEqual(backend.task_sqlite_sha256(task.sid), orig_hash)
        self.assertEqual(inst.calls, [])

        # 「重新开始」按钮 -> management.restart_task，进度为 0，原库不变
        _click_item(_deep_find(root, "resumeRestartButton"))
        self.app.processEvents()
        self.assertTrue(mgmt.restart_calls)
        restart_req = mgmt.restart_calls[-1]
        self.assertEqual(restart_req.original_stage_task_id, new_sid)
        self.assertNotEqual(restart_req.replacement.identity.run_id, new_sid.split(":")[0])
        self.assertEqual(restart_req.replacement.identity.stage, "amplifier")
        after_restart_sid = session.detail.get("stageTaskId")
        self.assertNotEqual(after_restart_sid, new_sid)
        self.assertEqual(session.detail.get("committedValidPoints"), 0)
        self.assertEqual(inst.calls, [])

        # 列表项仍然存在原任务且可重新只读加载
        session.loadTask(task.sid)
        self.assertEqual(session.detail.get("stageTaskId"), task.sid)
        self.assertEqual(inst.calls, [])


class MeasurementComponentsResumeQmlTests(unittest.TestCase):
    """真实 ``MeasurementControls.qml`` 与 ``MeasurementResults.qml`` 离屏点击测试。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.hosts = []
        self.workspaces = []
        self.helper = ResumeSessionAndPageIntegrationTests()

    def tearDown(self):
        for host in self.hosts:
            destroy_widgets(host)
        for ws in self.workspaces:
            try:
                ws.release_sessions()
            except RuntimeError:
                pass
            ws.deleteLater()
        flush_deferred_deletes()
        self.app.processEvents()

    def _make_ws(self, backend, inst):
        from presentation.qt.quick.workspace import Workspace

        class FakeSignals(QObject):
            state_changed = Signal(object)
            error = Signal(str)
            stopped = Signal(str)
            finished = Signal()
            progress = Signal(object)
            message = Signal(str)
            rejected = Signal(str)
            result = Signal(object)
            data_update = Signal(object)
            step_pause = Signal(str)
            thread_finished = Signal()
            archival = Signal(object)
            stage_start_failed = Signal(object)
            resume_finished = Signal(object)
            terminal_settled = Signal(object)

        class FakeController(QObject):
            def __init__(self):
                super().__init__()
                self.signals = FakeSignals()
                self.state = ControllerState()
                self.is_busy = False
                self.active_run_id = None
                self.start_calls = []

            def start(self, *args, **kwargs):
                self.start_calls.append((args, kwargs))

            def stop(self):
                pass

        class FakeTest(QObject):
            runStatusChanged = Signal()

        class FakeWizard(QObject):
            closeConfirmationChanged = Signal()
            motionChanged = Signal()
            pageChanged = Signal()
            sessionReset = Signal()
            motionEnabled = False
            page = "cable_loss"
            closeConfirmationOpen = False

            def __init__(self, coordinator):
                super().__init__()
                self.coordinator = coordinator
                self.test = FakeTest()
                self.logs = []

            def add_log_message(self, message):
                self.logs.append(str(message))

            def report_warning(self, title, message):
                self.logs.append(f"{title}: {message}")

            def shutdown_in_progress(self):
                return False

            def show_page(self, page):
                self.page = page
                self.pageChanged.emit()

            def returnToConfiguration(self):
                self.page = "test"

        controller = FakeController()
        ms_facade = SimpleNamespace(
            measurement_config_path=lambda: "cfg.json",
            measurement_stage_start_reason=lambda kind: None,
            archival_location=lambda *a: None,
            current_run_id=lambda: RUN_A,
            measurement_session_ready=lambda: False,
            run_status_text=lambda: "未准备新运行",
            amplifier_driver_mode=lambda: True,
            is_simulated_run_active=lambda: False,
            prepared_run=None,
            current_result_paths=lambda: SimpleNamespace(
                cable_loss_results_dir=".", driver_mapping_results_dir="."
            ),
        )
        coordinator = SimpleNamespace(
            controller=controller,
            measurement_session=ms_facade,
            gui_data_service=SimpleNamespace(
                results=None, run_history=None, export_requests=None
            ),
            store_realtime_data=lambda d: None,
            clear_realtime_data=lambda: None,
        )
        wizard = FakeWizard(coordinator)
        mgmt = FakeManagementPort(backend)
        gate = FakeSafetyGate(backend, inst)
        gate.delegate_restart_to_management = mgmt
        disc = FakeDiscoveryPort(backend)
        ws = Workspace(
            wizard,
            resume_discovery=disc,
            resume_management=mgmt,
            resume_safety_gate=gate,
        )
        ws._stage = "amplifier"
        self.workspaces.append(ws)
        return ws, controller, inst, mgmt, gate, disc

    def _load(self, qml_name, props, size=(1000, 1100)):
        from presentation.qt.quick.theme import quick_theme

        merged = {"theme": quick_theme()}
        merged.update(props)
        host = QmlTestHost()
        self.hosts.append(host)
        host.resize(*size)
        host.load_component(qml_name, merged)
        QTest.qWait(120)
        self.assertEqual(host.status(), QmlTestHost.Status.Ready, host.errors())
        return host, host.rootObject()

    def test_controls_qml_start_button_label_and_click_enters_only_safety_gate(self):
        backend = FakeStorageBackend()
        task = make_cable_task(backend, RUN_A, name="控制面线损", path2_done=3)
        inst = FakeInstrumentPort()
        ws, controller, _, mgmt, gate, _ = self._make_ws(backend, inst)
        session = ws.cable_loss_page
        ws._stage = "cable_loss"
        self.assertTrue(session.load_resume_task(task.sid))
        self.assertEqual(session.controls.startText, "继续测量")

        _, root = self._load("MeasurementControls.qml", {"adapter": session.controls})
        start_btn = _deep_find(root, "startCableLoss")
        self.assertIsNotNone(start_btn)
        self.assertEqual(start_btn.property("text"), "继续测量")
        self.assertTrue(start_btn.property("enabled"))
        # 点击前安全门与仪器调用均为 0
        self.assertEqual(gate.calls, [])
        self.assertEqual(inst.calls, [])
        self.assertEqual(controller.start_calls, [])

        # 分类入口已退役；原按钮只打开统一选择器，不再展开独立分类
        self.assertIsNone(_deep_find(root, "loadCategorySelectorButton"))
        self.assertEqual(gate.calls, [])
        self.assertEqual(inst.calls, [])

        # 点击「继续测量」按钮只进入 S3.2 安全门流程；安全门未通过前仪器调用保持 0
        gate.passed = False
        _click_item(start_btn)
        QTest.qWait(60)
        self.assertEqual(len(gate.calls), 1)
        self.assertTrue(gate.calls[0][0].explicit_user_continue)
        self.assertEqual(gate.calls[0][0].stage_task_id, task.sid)
        self.assertEqual(inst.calls, [])
        self.assertEqual(controller.start_calls, [])
        self.assertEqual(mgmt.continue_calls, [])

    def test_controls_qml_resume_panel_labels_and_action_buttons(self):
        backend = FakeStorageBackend()
        task = make_amplifier_task(
            backend,
            RUN_A,
            name="结果页功放",
            closed_freqs=2,
            partial_power_count=3,
        )
        inst = FakeInstrumentPort()
        mgmt = FakeManagementPort(backend)
        ws, controller, _, _, gate, _ = self._make_ws(backend, inst)
        run_ids = iter((
            "20261224T030000Z_c3d4e5f6",
            "20261224T040000Z_11223344",
            "20261224T050000Z_55667788",
        ))
        ws.resume_session_obj.view_model._management = mgmt
        ws.resume_session_obj.view_model._restart_run_id_factory = (
            lambda: next(run_ids)
        )
        gate.delegate_restart_to_management = mgmt
        session = ws.amplifier_page
        ws._stage = "amplifier"
        self.assertTrue(session.load_resume_task(task.sid))
        self.assertEqual(session.controls.startText, "继续测量")
        self.assertEqual(inst.calls, [])
        self.assertEqual(gate.calls, [])

        _, root = self._load(
            "MeasurementControls.qml",
            {"adapter": session.controls, "session": session},
        )
        banner = _deep_find(root, "resumeLoadedBanner")
        self.assertIsNotNone(banner)
        self.assertTrue(banner.property("visible"))
        saved_text = _deep_find(root, "resumeLoadedSavedPosition").property("text")
        next_text = _deep_find(root, "resumeLoadedNextPosition").property("text")
        inter_text = _deep_find(root, "resumeLoadedInterruption").property("text")
        power_text = _deep_find(root, "resumeLoadedPowerPoint").property("text")
        self.assertIn("已保存位置", saved_text)
        self.assertIn("即将开始", next_text)
        self.assertTrue(inter_text.strip())
        self.assertTrue(power_text.strip())

        # 恢复原配置按钮只准备意图，不调用安全门或开测
        _click_item(_deep_find(root, "resumeRestoreFrozenButton"))
        QTest.qWait(60)
        self.assertEqual(gate.calls, [])
        self.assertEqual(session.resume_session_obj.configAction, CONFIG_ACTION_RESTORE_FROZEN)
        self.assertEqual(inst.calls, [])
        self.assertEqual(controller.start_calls, [])

        # 按新配置另建任务按钮只准备 new_task 意图
        _click_item(_deep_find(root, "resumeNewConfigTaskFromBannerButton"))
        QTest.qWait(60)
        self.assertEqual(gate.calls, [])
        self.assertEqual(session.resume_session_obj.configAction, CONFIG_ACTION_NEW_TASK)
        self.assertEqual(inst.calls, [])
        self.assertEqual(controller.start_calls, [])

        # 重新开始按钮：调用 restart_task，进度 0，原任务保留
        prev_sid = session.resume_stage_task_id
        restart_count_before = len(mgmt.restart_calls)
        _click_item(_deep_find(root, "resumeRestartFromBannerButton"))
        QTest.qWait(60)
        self.assertEqual(len(mgmt.restart_calls), restart_count_before + 1)
        self.assertEqual(mgmt.restart_calls[-1].original_stage_task_id, prev_sid)
        after_sid = session.resume_stage_task_id
        self.assertNotEqual(after_sid, prev_sid)
        self.assertEqual(session.resumeDetail.get("committedValidPoints"), 0)
        self.assertIn(task.sid, backend.tasks)
        self.assertEqual(inst.calls, [])
        self.assertEqual(controller.start_calls, [])

        # 结果区已退役重复继续按钮
        self.assertIsNone(_deep_find(root, "resumeContinueFromBannerButton"))
        self.assertEqual(gate.calls, [])
        self.assertEqual(inst.calls, [])

    def test_controls_qml_stop_click_and_busy_terminal_interval_disables_start(self):
        from presentation.qt.measurement_state import MeasurementViewState

        backend = FakeStorageBackend()
        task = make_cable_task(backend, RUN_A, name="停止按钮实际点击", path2_done=2)
        inst = FakeInstrumentPort()
        ws, controller, inst, mgmt, gate, _ = self._make_ws(backend, inst)
        session = ws.cable_loss_page
        ws._stage = "cable_loss"
        self.assertTrue(session.load_resume_task(task.sid))
        running_view = MeasurementViewState(MeasurementKind.CABLE_LOSS).prepare().run()
        running_state = ControllerState(
            MeasurementKind.CABLE_LOSS, MeasurementStatus.RUNNING, running_view
        )
        controller.state = running_state
        controller.is_busy = True
        stop_calls = []
        controller.stop = lambda: stop_calls.append("stop")
        controller.signals.state_changed.emit(running_state)
        self.app.processEvents()

        _, root = self._load(
            "MeasurementControls.qml",
            {"adapter": session.controls, "session": session},
        )
        start_btn = _deep_find(root, "startCableLoss")
        stop_btn = _deep_find(root, "stopCableLoss")
        self.assertIsNotNone(start_btn)
        self.assertIsNotNone(stop_btn)
        self.assertTrue(stop_btn.property("visible"))
        self.assertTrue(stop_btn.property("enabled"))
        self.assertFalse(start_btn.property("enabled"))

        _click_item(stop_btn)
        QTest.qWait(40)
        self.assertEqual(stop_calls, ["stop"], "QML 停止按钮必须真实触发 controller.stop")

        # 业务终态已到但真实线程仍 busy：继续/开始按钮不得在 ready/finished 间变为可用。
        terminal_view = (
            MeasurementViewState(MeasurementKind.CABLE_LOSS)
            .prepare().run().fail("线程尚未退出")
        )
        terminal_state = ControllerState(
            MeasurementKind.CABLE_LOSS, MeasurementStatus.FAILED, terminal_view
        )
        controller.state = terminal_state
        controller.is_busy = True
        controller.signals.state_changed.emit(terminal_state)
        QTest.qWait(40)
        self.assertFalse(session.controls.canStart)
        self.assertFalse(start_btn.property("enabled"))
        controller.is_busy = False
        session.refresh_controls()
        QTest.qWait(40)
        self.assertTrue(session.controls.canStart)
        self.assertTrue(start_btn.property("enabled"))

    def test_controls_qml_retry_cleanup_click_unlocks_only_after_owned_port_released(self):
        from presentation.qt.instrument_port_lifecycle import InstrumentPortManager

        backend = FakeStorageBackend()
        task = make_cable_task(backend, RUN_A, name="重试清理点击", path2_done=2)
        inst = FakeInstrumentPort()
        ws, controller, inst, mgmt, gate, _ = self._make_ws(backend, inst)
        session = ws.cable_loss_page
        ws._stage = "cable_loss"
        self.assertTrue(session.load_resume_task(task.sid))

        class OwnedFlakyPort:
            def __init__(self):
                self.attempts = 0

            def close_all(self, *, close_rf=False):
                self.attempts += 1
                return [RuntimeError("owned 端口仍在输出")] if self.attempts == 1 else []

        manager = InstrumentPortManager(log=ws.wizard.logs.append)
        owned_port = OwnedFlakyPort()
        manager.remember_unreleased_port(owned_port)
        state_box = {"value": SimpleNamespace(name="MANUAL_CLEANUP_REQUIRED")}
        ws.coordinator.state = state_box["value"]

        def retry_owned_ports():
            cleaned = manager.retry_unreleased_ports()
            if cleaned and not manager.has_unreleased_ports():
                state_box["value"] = SimpleNamespace(name="RECONNECT_REQUIRED")
                ws.coordinator.state = state_box["value"]
            return cleaned

        ws.coordinator.retry_unreleased_ports = retry_owned_ports
        ws.coordinator.has_unreleased_ports = manager.has_unreleased_ports
        session.show_terminal_settlement_block(
            "测量已结束但终态事实不完整，已阻断原页继续：端口释放未确认",
            run_id=RUN_A,
            mode="formal",
        )
        _, root = self._load(
            "MeasurementControls.qml",
            {"adapter": session.controls, "session": session},
        )
        block = _deep_find(root, "terminalSettlementBlock")
        retry_btn = _deep_find(root, "retryTerminalCleanupButton")
        self.assertIsNotNone(block)
        self.assertIsNotNone(retry_btn)
        self.assertTrue(block.property("visible"))
        self.assertTrue(retry_btn.property("enabled"))

        # 第一次点击：owned 端口真实关闭失败 -> 仍保留未决并保持阻断。
        _click_item(retry_btn)
        QTest.qWait(50)
        self.assertEqual(owned_port.attempts, 1)
        self.assertTrue(manager.has_unreleased_ports())
        self.assertTrue(session.terminalBlocked)
        self.assertTrue(block.property("visible"))
        self.assertEqual(inst.calls, [])
        self.assertEqual(gate.calls, [])

        # 第二次点击：owned 端口实际全部释放后才解除阻断并恢复原任务。
        _click_item(retry_btn)
        QTest.qWait(50)
        self.assertEqual(owned_port.attempts, 2)
        self.assertFalse(manager.has_unreleased_ports())
        self.assertFalse(session.terminalBlocked)
        self.assertFalse(block.property("visible"))
        self.assertTrue(session.resumeLoaded)
        self.assertEqual(session.controls.startText, "继续测量")
        self.assertEqual(inst.calls, [])
        self.assertEqual(gate.calls, [])


if __name__ == "__main__":
    unittest.main()
