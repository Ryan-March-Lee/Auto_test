"""S1.4 会话排他所有权、尝试异常推断与只读/管理写入协调单元测试。

覆盖范围（不触发真实硬件，全部在临时目录与进程内/线程间完成）：

- 会话锁固定落点、跨线程/跨进程排他、同线程非重入拒绝（不借 TLS 重入放行）、锁文件不清空不删除；
- 非阻塞会话状态探测不创建文件、持锁即真（含当前线程持锁/租约）；
- 锁顺序「会话守卫 -> 短存储锁」不反向阻塞；
- 只在取得有效测量租约与租约凭证后由 store 单事务原语关闭遗留 ``ACTIVE`` 尝试，时间/原因未知
  如实写未知，已结束尝试永不改写，点与进度保持最后提交；
- 只读发现/列举/加载不取得会话锁、不写库、不触碰仪器；
- 管理写入服务实现 S1.1 冻结 ``ResumeManagementPort``（无公开 ``continue_task``/
  ``delete_run_container`` 旁路与 ``run_deletions`` 形参），活动会话对同线程/跨线程一致拒绝，
  同一租约内纯重检 ``resume_in_active_lease`` 无副作用且防 TOCTOU，fake 仪器调用计数恒为 0。
"""

from __future__ import annotations

import hashlib
import inspect
import threading
import tempfile
import time
import unittest
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import application.resume as resume_pkg
from application.dto.resume import (
    CreateResumeTaskRequest,
    DeleteResumeTaskRequest,
    FrozenDocument,
    FrozenDocumentKind,
    RenameResumeTaskRequest,
    RestartResumeTaskRequest,
    ResumeSafetyCheckRequest,
)
from application.ports.resume_management import (
    ResumeDiscoveryPort,
    ResumeManagementPort,
)
from application.ports.run_repository import (
    RunRepositoryBusyError,
    RunRepositoryLockError,
    RunStorageLockPort,
    SessionOwnershipPort,
)
from application.ports.resume_store import ResumeStoreError, ResumeStorePort
from application.run_history_service import RunHistoryService
from application.resume import management_service as ms_module
from application.resume.management_service import (
    ResumeDiscoveryService,
    ResumeManagementError,
    ResumeManagementService,
    ResumeOwnershipError,
    resume_in_active_lease,
)
from domain.resume.models import (
    AttemptOutcome,
    AttemptRecord,
    CommittedPoint,
    CompletionMarkers,
    InterruptionKind,
    InterruptionRecord,
    LogicalPointIdentity,
    PlannedMeasurementGrid,
    RecoveryRecord,
    ResumeLifecycleState,
    ResumeStartPosition,
    ScanRound,
    ScanRoundStatus,
    StageTaskIdentity,
    TaskDeliveryStatus,
)
from domain.run.models import RunStatus
from infrastructure.persistence.operation_log import iter_operations
from infrastructure.persistence.resume_session_lock import (
    ResumeSessionBusyError,
    ResumeSessionOwnership,
    _tls_held,
    hold_session_guard,
    hold_session_lock,
    is_session_active,
    is_session_lock_active,
    session_lock_path,
)
from infrastructure.persistence.run_coordinator import RunCoordinator, run_lock_identity
from infrastructure.persistence.run_deletion import FileRunDeletion
from infrastructure.persistence.run_repository import RunRepository
from infrastructure.persistence.sqlite_resume_store import SqliteResumeStore


RUN_ID = "20261224T080000Z_s14unit"
OTHER_RUN_ID = "20261224T080001Z_other01"
CREATED_AT = "2026-12-24T08:00:00Z"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _tree_bytes(root: Path) -> dict[str, bytes]:
    if not root.exists():
        return {}
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _config_document(stage_task_id: str) -> FrozenDocument:
    return FrozenDocument(
        stage_task_id=stage_task_id,
        kind=FrozenDocumentKind.CONFIG,
        schema_version="stage-config/1.0",
        body=b'{"schema_version":"1.0","run_config":{},"hardware_config":{}}',
    )


def _calibration_document(stage_task_id: str) -> FrozenDocument:
    return FrozenDocument(
        stage_task_id=stage_task_id,
        kind=FrozenDocumentKind.CALIBRATION,
        schema_version="1.0",
        body=b'{"path1": 1.0}',
    )


def _grid(stage_task_id: str, stage: str = "cable_loss") -> PlannedMeasurementGrid:
    if stage == "cable_loss":
        return PlannedMeasurementGrid(
            stage_task_id=stage_task_id,
            stage=stage,
            frequencies=(1.0, 2.0),
            paths=("path1",),
        )
    return PlannedMeasurementGrid(
        stage_task_id=stage_task_id,
        stage=stage,
        frequencies=(1.0, 2.0),
        power_points_dbm=(-5.0, 0.0),
    )


def _create_task(store, run_id: str = RUN_ID, stage: str = "cable_loss") -> str:
    identity = StageTaskIdentity.create(run_id, stage)
    documents = [_config_document(identity.stage_task_id)]
    if stage == "cable_loss":
        documents.append(_calibration_document(identity.stage_task_id))
    store.create_task(
        CreateResumeTaskRequest(
            identity=identity,
            grid=_grid(identity.stage_task_id, stage),
            created_at=CREATED_AT,
            frozen_documents=tuple(documents),
        )
    )
    return identity.stage_task_id


def _commit_point(store, stage_task_id: str, frequency: float = 1.0) -> None:
    stage = stage_task_id.split(":", 1)[1]
    if stage == "cable_loss":
        logical = LogicalPointIdentity(
            stage_task_id=stage_task_id,
            measurement_type="cable_loss",
            scan_round=1,
            frequency_ghz=frequency,
            path="path1",
        )
        completed_path_frequencies = ((("path1"), frequency),)
        completed_paths = ()
    else:
        logical = LogicalPointIdentity(
            stage_task_id=stage_task_id,
            measurement_type="amplifier",
            scan_round=1,
            frequency_ghz=frequency,
            power_dbm=-5.0,
        )
        completed_path_frequencies = ()
        completed_paths = ()
    store.commit_point(
        stage_task_id,
        CommittedPoint(
            point=logical,
            values={"reading_db": -2.5},
            valid=True,
            complete=True,
        ),
        markers=CompletionMarkers(
            stage_task_id=stage_task_id,
            scan_round=1,
            completed_path_frequencies=completed_path_frequencies,
            completed_paths=completed_paths,
        ),
        scan_round=ScanRound(
            stage_task_id=stage_task_id,
            scan_round=1,
            status=ScanRoundStatus.IN_PROGRESS,
            started_at=CREATED_AT,
        ),
    )


def _safety_request(stage_task_id: str, **overrides) -> ResumeSafetyCheckRequest:
    values = {
        "stage_task_id": stage_task_id,
        "explicit_user_continue": True,
        "instrument_connection_verified": True,
        "wiring_confirmed": True,
        "power_confirmed": True,
        "configuration_confirmed": True,
        "calibration_confirmed": True,
        "communication_recovered": True,
        "protection_cause_cleared": True,
        "device_actual_safety_confirmed": True,
    }
    values.update(overrides)
    return ResumeSafetyCheckRequest(**values)


def _start_position(stage_task_id: str, *, frequency: float = 2.0) -> ResumeStartPosition:
    return ResumeStartPosition(
        stage_task_id=stage_task_id,
        stage="cable_loss",
        scan_round=2,
        path="path1",
        frequency_ghz=frequency,
        power_dbm=None,
        target_input_dbm=None,
        reason="next_incomplete_path_frequency",
    )


def _seed_active(store, stage_task_id: str, *, attempt_id: int = 1, started_at: str = CREATED_AT):
    record = AttemptRecord(
        stage_task_id=stage_task_id,
        attempt_id=attempt_id,
        started_at=started_at,
        ended_at=None,
        outcome=AttemptOutcome.ACTIVE,
    )
    store.save_attempt(stage_task_id, record)
    return record


def _seed_stopped_or_interrupted(
    store,
    stage_task_id: str,
    *,
    stopped: bool,
    attempt_id: int = 1,
) -> None:
    outcome = AttemptOutcome.STOPPED if stopped else AttemptOutcome.INTERRUPTED
    kind = InterruptionKind.MANUAL_STOP if stopped else InterruptionKind.COMMUNICATION_ERROR
    ended_at = "2026-12-24T08:30:00Z"
    interruption = InterruptionRecord(
        stage_task_id=stage_task_id,
        attempt_id=attempt_id,
        started_at=CREATED_AT,
        interrupted_at=ended_at,
        time_known=True,
        reason_known=True,
        kind=kind,
        abnormal=not stopped,
        recovery_position=store.read_progress(stage_task_id).last_committed,
    )
    store.save_attempt(
        stage_task_id,
        AttemptRecord(
            stage_task_id=stage_task_id,
            attempt_id=attempt_id,
            started_at=CREATED_AT,
            ended_at=ended_at,
            outcome=outcome,
            interruption=interruption,
        ),
    )


def _restart_request(original_stage_task_id: str, *, replacement_run_id: str = "20261224T090000Z_restart", stage: str = "cable_loss") -> RestartResumeTaskRequest:
    new_sid = StageTaskIdentity.create(replacement_run_id, stage).stage_task_id
    return RestartResumeTaskRequest(
        original_stage_task_id=original_stage_task_id,
        replacement=CreateResumeTaskRequest(
            identity=StageTaskIdentity.create(replacement_run_id, stage),
            grid=_grid(new_sid, stage),
            created_at="2026-12-24T09:00:00Z",
            frozen_documents=(_config_document(new_sid),),
        ),
    )


class FakeInstrumentRecorder:
    """模拟仪器端口：任何测量/上电/射频动作都计数并立即失败。"""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def _record(self, name: str) -> None:
        self.calls.append(name)
        raise AssertionError(f"只读/管理路径不得调用仪器: {name}")

    def power_on(self):
        self._record("power_on")

    def set_rf_output(self, enabled: bool):
        self._record("set_rf_output")

    def measure_point(self, point):
        self._record("measure_point")

    def connect(self):
        self._record("connect")


class InMemoryResumeStore:
    """最小只读/写入存档替身，用于验证应用服务只通过端口协调。"""

    def __init__(self) -> None:
        self.summaries: dict[str, object] = {}
        self.details: dict[str, object] = {}
        self.attempts: dict[str, list[AttemptRecord]] = {}
        self.interruptions: dict[str, list[InterruptionRecord]] = {}
        self.recoveries: dict[str, list[RecoveryRecord]] = {}
        self.display_names: dict[str, str] = {}
        self.calls: list[tuple[str, str]] = []
        self.tombstones: dict[str, dict[str, str]] = {}
        self._retire_counter = 0
        self.frozen_documents: dict[tuple[str, FrozenDocumentKind], FrozenDocument] = {}

    def seed(self, run_id: str, stage: str) -> str:
        identity = StageTaskIdentity.create(run_id, stage)
        from domain.resume.models import ProgressSnapshot
        from application.dto.resume import ResumeTaskSummary

        markers = CompletionMarkers(stage_task_id=identity.stage_task_id, scan_round=1)
        progress = ProgressSnapshot(
            stage_task_id=identity.stage_task_id,
            scan_round=1,
            planned_points_total=2,
            committed_valid_points=0,
            markers=markers,
        )
        summary = ResumeTaskSummary(
            identity=identity,
            created_at=CREATED_AT,
            display_name=None,
            delivery_status=TaskDeliveryStatus.MEASURING,
            resume_state=ResumeLifecycleState.MEASURING,
            progress=progress,
            last_interruption=None,
            protection=None,
            frozen_config_sha256="a" * 64,
        )
        self.summaries[identity.stage_task_id] = summary
        self.attempts[identity.stage_task_id] = []
        self.interruptions[identity.stage_task_id] = []
        self.recoveries[identity.stage_task_id] = []
        self._rebuild_detail(identity.stage_task_id)
        return identity.stage_task_id

    def _rebuild_detail(self, stage_task_id: str, *, interruption=None) -> None:
        from application.dto.resume import ResumeTaskDetail

        summary = self.summaries[stage_task_id]
        attempts = tuple(sorted(self.attempts[stage_task_id], key=lambda item: item.attempt_id))
        self.attempts[stage_task_id] = list(attempts)
        protection = summary.protection
        if protection is not None and protection.blocks_resume:
            state = ResumeLifecycleState.PROTECTION_BLOCKED
        elif not attempts:
            state = ResumeLifecycleState.MEASURING
        else:
            latest = attempts[-1].outcome
            if latest is AttemptOutcome.ACTIVE:
                state = ResumeLifecycleState.MEASURING
            elif latest is AttemptOutcome.STOPPED:
                state = ResumeLifecycleState.STOPPED
            elif latest is AttemptOutcome.INTERRUPTED:
                state = ResumeLifecycleState.INTERRUPTED
            elif latest is AttemptOutcome.PROTECTION_ABORTED:
                state = ResumeLifecycleState.PROTECTION_BLOCKED
            else:
                state = ResumeLifecycleState.MEASUREMENT_COMPLETE
        recorded = self.interruptions.get(stage_task_id, ())
        if recorded:
            last_interruption = max(recorded, key=lambda item: item.attempt_id)
        else:
            last_interruption = interruption
        name = self.display_names.get(stage_task_id, summary.display_name)
        updated = replace(
            summary,
            resume_state=state,
            last_interruption=last_interruption,
            display_name=name,
        )
        self.summaries[stage_task_id] = updated
        self.details[stage_task_id] = ResumeTaskDetail(
            summary=updated,
            frozen_documents=(),
            rounds=(),
            attempts=attempts,
            recoveries=tuple(self.recoveries.get(stage_task_id, ())),
            points=(),
        )

    def list_tasks(self):
        self.calls.append(("list_tasks", ""))
        return tuple(self.summaries.values())

    def read_summary(self, stage_task_id: str):
        self.calls.append(("read_summary", stage_task_id))
        return self.summaries[stage_task_id]

    def load_task(self, stage_task_id: str):
        self.calls.append(("load_task", stage_task_id))
        return self.details[stage_task_id]

    def save_attempt(self, stage_task_id: str, attempt: AttemptRecord) -> None:
        self.calls.append(("save_attempt", stage_task_id))
        rows = self.attempts.setdefault(stage_task_id, [])
        replaced = False
        for index, item in enumerate(rows):
            if item.attempt_id == attempt.attempt_id:
                if item.outcome is not AttemptOutcome.ACTIVE and item != attempt:
                    raise ResumeStoreError(
                        "已结束的尝试记录不允许原地改写",
                        stage_task_id=stage_task_id,
                        operation="save_attempt",
                    )
                if item.started_at != attempt.started_at:
                    raise ResumeStoreError(
                        "尝试开始时间不允许原地改写",
                        stage_task_id=stage_task_id,
                        operation="save_attempt",
                    )
                rows[index] = attempt
                replaced = True
                break
        if not replaced:
            rows.append(attempt)
        rows.sort(key=lambda item: item.attempt_id)
        if attempt.interruption is not None:
            interruptions = self.interruptions.setdefault(stage_task_id, [])
            for index, existing in enumerate(interruptions):
                if existing.attempt_id == attempt.interruption.attempt_id:
                    if existing != attempt.interruption:
                        raise ResumeStoreError(
                            "中断记录不允许原地改写",
                            stage_task_id=stage_task_id,
                            operation="save_interruption",
                        )
                    break
            else:
                interruptions.append(attempt.interruption)
        self._rebuild_detail(stage_task_id)

    def close_stale_active_attempts(
        self,
        run_id: str,
        *,
        stage_task_id: str | None = None,
    ) -> tuple[AttemptRecord, ...]:
        if stage_task_id is not None:
            if stage_task_id.split(":", 1)[0] != run_id:
                raise ResumeStoreError(
                    "stage_task_id 归属容器与 run_id 不一致",
                    stage_task_id=stage_task_id,
                    operation="close_stale_active_attempts",
                    reason_code="stage_task_container_mismatch",
                )
        targets = sorted(
            sid
            for sid, summary in self.summaries.items()
            if summary.identity.run_id == run_id
            and (stage_task_id is None or sid == stage_task_id)
        )
        closed: list[AttemptRecord] = []
        for target_id in targets:
            position = self.summaries[target_id].progress.last_committed
            changed = False
            rows = self.attempts.get(target_id, [])
            for index, attempt in enumerate(rows):
                if attempt.outcome is not AttemptOutcome.ACTIVE:
                    continue
                interruption = InterruptionRecord(
                    stage_task_id=target_id,
                    attempt_id=attempt.attempt_id,
                    started_at=attempt.started_at,
                    interrupted_at=None,
                    time_known=False,
                    reason_known=False,
                    kind=None,
                    abnormal=True,
                    recovery_position=position,
                )
                record = AttemptRecord(
                    stage_task_id=target_id,
                    attempt_id=attempt.attempt_id,
                    started_at=attempt.started_at,
                    ended_at=None,
                    outcome=AttemptOutcome.INTERRUPTED,
                    interruption=interruption,
                )
                rows[index] = record
                self.interruptions.setdefault(target_id, []).append(interruption)
                closed.append(record)
                changed = True
            if changed:
                self.calls.append(("close_stale_active_attempts", target_id))
                self._rebuild_detail(target_id)
        return tuple(closed)

    def save_recovery(self, stage_task_id: str, recovery: RecoveryRecord) -> None:
        if not isinstance(recovery, RecoveryRecord) or recovery.stage_task_id != stage_task_id:
            raise ResumeStoreError("恢复记录不属于目标阶段任务", stage_task_id=stage_task_id)
        self.calls.append(("save_recovery", stage_task_id))
        items = self.recoveries.setdefault(stage_task_id, [])
        for index, existing in enumerate(items):
            if existing.attempt_id == recovery.attempt_id:
                if existing != recovery:
                    raise ResumeStoreError(
                        "恢复记录不允许原地改写",
                        stage_task_id=stage_task_id,
                        operation="save_recovery",
                    )
                break
        else:
            items.append(recovery)
        self._rebuild_detail(stage_task_id)

    def update_display_name(self, stage_task_id: str, display_name: str):
        if stage_task_id in self.tombstones:
            raise ResumeStoreError(
                "内存墓碑身份拒绝命名",
                stage_task_id=stage_task_id,
                reason_code="stage_task_id_retired",
            )
        summary = self.summaries.get(stage_task_id)
        if summary is None:
            raise ResumeStoreError(
                f"阶段任务不存在: {stage_task_id}",
                stage_task_id=stage_task_id,
                reason_code="stage_task_not_found",
            )
        if summary.delivery_status is not TaskDeliveryStatus.MEASURING:
            raise ResumeStoreError(
                f"交付状态非 MEASURING，拒绝命名: {summary.delivery_status.value}",
                stage_task_id=stage_task_id,
                reason_code="delivery_state_not_measuring",
            )
        if (
            not isinstance(display_name, str)
            or not display_name.strip()
            or display_name != display_name.strip()
        ):
            raise ResumeStoreError(
                "display_name 必须是非空且无首尾空白的字符串",
                stage_task_id=stage_task_id,
                reason_code="invalid_display_name",
            )
        self.calls.append(("update_display_name", stage_task_id))
        self.display_names[stage_task_id] = display_name
        self._rebuild_detail(stage_task_id)
        return self.summaries[stage_task_id]

    def retire_unfinished_task(
        self,
        stage_task_id: str,
        *,
        reason_code: str = "unfinished_stage_retired",
    ) -> str:
        if not isinstance(reason_code, str) or not reason_code.strip():
            raise ResumeStoreError(
                "reason_code 必须是非空白字符串",
                stage_task_id=stage_task_id,
                reason_code="invalid_reason_code",
            )
        existing = self.tombstones.get(stage_task_id)
        if existing is not None:
            if stage_task_id in self.summaries:
                raise ResumeStoreError(
                    "内存墓碑与活动摘要并存冲突",
                    stage_task_id=stage_task_id,
                    reason_code="tombstone_active_conflict",
                )
            return str(existing["delete_operation_id"])
        summary = self.summaries.get(stage_task_id)
        if summary is None:
            raise ResumeStoreError(
                f"阶段任务不存在: {stage_task_id}",
                stage_task_id=stage_task_id,
                reason_code="stage_task_not_found",
            )
        if summary.delivery_status is not TaskDeliveryStatus.MEASURING:
            raise ResumeStoreError(
                f"交付状态非 MEASURING: {summary.delivery_status.value}",
                stage_task_id=stage_task_id,
                reason_code="delivery_state_not_measuring",
            )
        if any(
            item.outcome is AttemptOutcome.ACTIVE
            for item in self.attempts.get(stage_task_id, ())
        ):
            raise ResumeStoreError(
                "存在未核清 ACTIVE 尝试，不在删除中推断关闭",
                stage_task_id=stage_task_id,
                reason_code="active_attempt_unresolved",
            )
        self.calls.append(("retire_unfinished_task", stage_task_id))
        self._retire_counter += 1
        operation_id = f"mem-retire-{self._retire_counter:04d}"
        self.tombstones[stage_task_id] = {
            "delete_operation_id": operation_id,
            "reason_code": reason_code,
            "original_created_at": summary.created_at,
        }
        self.summaries.pop(stage_task_id, None)
        self.details.pop(stage_task_id, None)
        self.attempts.pop(stage_task_id, None)
        return operation_id

    def create_task(self, request: CreateResumeTaskRequest):
        self.calls.append(("create_task", request.identity.stage_task_id))
        stage = request.identity.stage
        self.seed(request.identity.run_id, stage)
        return self.details[request.identity.stage_task_id]

    def read_progress(self, stage_task_id: str):
        return self.summaries[stage_task_id].progress

    def read_frozen_document(self, stage_task_id: str, kind: FrozenDocumentKind):
        return self.frozen_documents[(stage_task_id, kind)]


class FakeOwnership:
    def __init__(self) -> None:
        self.held: set[str] = set()
        self._guarded: set[str] = set()
        self.events: list[str] = []
        self.reject_all = False

    def hold_session_guard(self, run_id: str, *, timeout: float = 0.0, operation: str = "management"):
        @contextmanager
        def _guard():
            if run_id in self._guarded or run_id in self.held or self.reject_all:
                raise RunRepositoryBusyError(
                    f"会话活动: {run_id}", run_id=run_id, operation=operation, timeout_seconds=timeout
                )
            self._guarded.add(run_id)
            self.events.append(f"session_enter:{operation}")
            try:
                yield
            finally:
                self.events.append(f"session_exit:{operation}")
                self._guarded.discard(run_id)

        return _guard()

    def is_session_active(self, run_id: str) -> bool:
        self.events.append(f"probe:{run_id}")
        return run_id in self.held or run_id in self._guarded


class FakeStorageLocks:
    def __init__(self, owner: FakeOwnership) -> None:
        self.owner = owner
        self.events = owner.events

    def hold_storage_lock(self, run_id: str, *, operation: str = "storage", timeout=None):
        @contextmanager
        def _lock():
            self.events.append(f"storage_enter:{operation}")
            try:
                yield
            finally:
                self.events.append(f"storage_exit:{operation}")

        return _lock()


class SessionLockUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "runs"

    def test_fixed_session_lock_path_under_run_control_sessions(self):
        identity = run_lock_identity(self.root, RUN_ID)
        expected = (
            identity.control_directory / "sessions" / f"{identity.digest}.lock"
        )
        self.assertEqual(session_lock_path(self.root, RUN_ID), expected)
        self.assertEqual(expected.parent.name, "sessions")
        self.assertEqual(expected.name, f"{identity.digest}.lock")
        self.assertEqual(expected.parent.parent, identity.control_directory)
        self.assertFalse(expected.exists(), "仅推导路径不得创建锁文件")

    def test_lock_file_never_truncated_or_deleted_across_acquire_cycles(self):
        identity = run_lock_identity(self.root, RUN_ID)
        path = session_lock_path(self.root, RUN_ID)
        with hold_session_lock(self.root, RUN_ID):
            self.assertTrue(path.is_file())
        # 手工写入哨兵字节后再多次获取/释放：已有字节不得被清空或改写，文件不得删除。
        path.write_bytes(b"SENTINEL-SESSION-LOCK\n")
        before = path.read_bytes()
        before_hash = _sha256(path)
        for _ in range(3):
            with hold_session_lock(self.root, RUN_ID):
                # Windows 区域锁锁定第 0 字节期间其它句柄读该字节会被系统拒绝；
                # 这里只断言文件存在且未被删除/清空，字节一致性在释放后核对。
                self.assertTrue(path.exists())
            self.assertEqual(path.read_bytes(), before)
        self.assertEqual(_sha256(path), before_hash)
        self.assertEqual(identity.digest, run_lock_identity(self.root, RUN_ID).digest)

    def test_cross_thread_mutual_exclusion_and_same_thread_non_reentrancy(self):
        errors: list[BaseException] = []
        outer_acquired = threading.Event()
        inner_rejected = threading.Event()
        release_first = threading.Event()

        def holder() -> None:
            try:
                with hold_session_lock(self.root, RUN_ID, timeout=0.0):
                    outer_acquired.set()
                    nested_entered = False
                    try:
                        with hold_session_lock(self.root, RUN_ID, timeout=0.0):
                            nested_entered = True
                    except ResumeSessionBusyError:
                        pass
                    self.assertFalse(nested_entered, "同线程嵌套会话锁不得进入临界区")
                    try:
                        with hold_session_guard(self.root, RUN_ID, timeout=0.0):
                            nested_entered = True
                    except ResumeSessionBusyError:
                        pass
                    self.assertFalse(nested_entered, "同线程嵌套管理守卫不得进入临界区")
                    inner_rejected.set()
                    release_first.wait(timeout=5.0)
            except BaseException as error:  # 测试线程捕获所有错误以便断言
                errors.append(error)

        worker = threading.Thread(target=holder)
        worker.start()
        try:
            self.assertTrue(outer_acquired.wait(timeout=5.0))
            self.assertTrue(inner_rejected.wait(timeout=5.0))
            self.assertTrue(is_session_lock_active(self.root, RUN_ID))
            with self.assertRaises(ResumeSessionBusyError):
                with hold_session_lock(self.root, RUN_ID, timeout=0.05):
                    pass
            with self.assertRaises(RunRepositoryBusyError):
                with hold_session_lock(self.root, RUN_ID, timeout=0.0):
                    pass
        finally:
            release_first.set()
            worker.join(timeout=5.0)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertFalse(is_session_lock_active(self.root, RUN_ID))
        with hold_session_lock(self.root, RUN_ID, timeout=0.2):
            self.assertTrue(is_session_lock_active(self.root, RUN_ID))
            self.assertTrue(is_session_active(self.root, RUN_ID))
        self.assertFalse(is_session_lock_active(self.root, RUN_ID))

    def test_non_reentrant_guard_variants_and_held_probe_same_thread(self):
        path = session_lock_path(self.root, RUN_ID)
        ownership = ResumeSessionOwnership(self.root)
        repository = RunRepository(self.root)

        guard_factories = (
            lambda: hold_session_guard(self.root, RUN_ID, timeout=0.0, operation="g_module"),
            lambda: ownership.hold_session_guard(RUN_ID, timeout=0.0, operation="g_own"),
            lambda: repository.hold_session_guard(RUN_ID, timeout=0.0, operation="g_repo"),
        )
        for index, factory in enumerate(guard_factories):
            with self.subTest(guard_index=index):
                self.assertFalse(is_session_lock_active(self.root, RUN_ID))
                entered_critical = False
                with factory():
                    self.assertTrue(is_session_lock_active(self.root, RUN_ID))
                    self.assertTrue(is_session_active(self.root, RUN_ID))
                    self.assertTrue(ownership.is_session_active(RUN_ID))
                    self.assertTrue(repository.is_session_active(RUN_ID))
                    for nested in guard_factories:
                        with self.assertRaises(RunRepositoryBusyError):
                            with nested():
                                pass
                    with self.assertRaises(ResumeSessionBusyError):
                        with hold_session_lock(self.root, RUN_ID, timeout=5.0):
                            pass
                    self.assertFalse(entered_critical)
                    self.assertTrue(path.is_file(), "守卫持有期间锁文件存在")
        self.assertFalse(is_session_lock_active(self.root, RUN_ID))
        self.assertTrue(path.is_file(), "退出守卫后锁文件不删除")
        self.assertGreater(path.stat().st_size, 0)

    def test_probe_does_not_create_lock_file_or_steal_ownership(self):
        path = session_lock_path(self.root, RUN_ID)
        self.assertFalse(path.exists())
        self.assertFalse(is_session_lock_active(self.root, RUN_ID))
        self.assertFalse(path.exists(), "只读探测锁状态不得创建会话锁文件")
        self.assertFalse(path.parent.exists())

        held = threading.Event()
        finish = threading.Event()

        def owner() -> None:
            with hold_session_lock(self.root, RUN_ID, timeout=0.0):
                held.set()
                finish.wait(timeout=5.0)

        thread = threading.Thread(target=owner)
        thread.start()
        try:
            self.assertTrue(held.wait(timeout=5.0))
            for _ in range(10):
                self.assertTrue(is_session_lock_active(self.root, RUN_ID))
        finally:
            finish.set()
            thread.join(timeout=5.0)
        self.assertFalse(is_session_lock_active(self.root, RUN_ID))

    def test_storage_lock_first_with_probe_does_not_deadlock(self):
        coordinator = RunCoordinator(timeout=1.0, poll_interval=0.01)
        identity = run_lock_identity(self.root, RUN_ID)
        with coordinator.hold(self.root, RUN_ID, operation="storage-test"):
            # 持有 runs.lock 时只做非阻塞会话探测，不阻塞等待会话锁。
            self.assertFalse(is_session_lock_active(self.root, RUN_ID))
            self.assertEqual(identity.lock_path, identity.control_directory / "runs.lock")

    def test_session_then_storage_lock_order_cooperates_with_repository(self):
        repository = RunRepository(self.root)
        layout, _ = repository.create_run({"demo": True}, run_id=RUN_ID)
        with repository.hold_session_guard(RUN_ID, timeout=0.0, operation="unit"):
            with repository.hold_storage_lock(RUN_ID, operation="unit-storage"):
                self.assertTrue(layout.manifest_path.is_file())
                self.assertTrue(is_session_lock_active(self.root, RUN_ID))
                with self.assertRaises(RunRepositoryBusyError):
                    with repository.hold_session_guard(RUN_ID, timeout=0.0):
                        pass
        self.assertFalse(repository.is_session_active(RUN_ID))

    def test_ownership_and_management_services_import_no_instrument_modules(self):
        import ast

        for relative in (
            "application/resume/management_service.py",
            "application/ports/resume_management.py",
            "application/ports/resume_store.py",
        ):
            source = Path(relative).read_text(encoding="utf-8")
            tree = ast.parse(source, relative)
            for node in ast.walk(tree):
                modules: list[str] = []
                if isinstance(node, ast.Import):
                    modules.extend(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    modules.append(node.module)
                for module in modules:
                    root_name = module.split(".", 1)[0]
                    self.assertNotIn(root_name, {"instrument", "pyvisa", "PySide6", "PyQt5"})
                    self.assertFalse(module.startswith("instrument."), f"禁止导入仪器模块: {module}")
                    if relative.endswith("management_service.py"):
                        self.assertNotIn(
                            root_name,
                            {"infrastructure", "sqlite3"},
                            f"management_service 禁止导入基础设施/sqlite3: {module}",
                        )

    def test_ownership_adapter_satisfies_port(self):
        ownership = ResumeSessionOwnership(self.root)
        self.assertIsInstance(ownership, SessionOwnershipPort)
        self.assertIsInstance(RunRepository(self.root), RunStorageLockPort)
        self.assertIsInstance(FakeOwnership(), SessionOwnershipPort)


class ReconcileAndSqliteOwnershipTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "runs"
        self.db = self.root / RUN_ID / "resume.sqlite3"
        self.db.parent.mkdir(parents=True)
        self.store = SqliteResumeStore(self.db, journal_mode="WAL")

    def test_abnormal_reconciliation_writes_unknown_time_and_reason_only(self):
        task_a = _create_task(self.store, RUN_ID, "cable_loss")
        task_b = _create_task(self.store, RUN_ID, "amplifier")
        # 其它 run 的任务绝不能被本 run 的会话所有权推断触碰。
        other_task = _create_task(self.store, OTHER_RUN_ID, "cable_loss")
        for task_id in (task_a, task_b, other_task):
            self.store.save_attempt(
                task_id,
                AttemptRecord(
                    stage_task_id=task_id,
                    attempt_id=1,
                    started_at=CREATED_AT,
                    ended_at=None,
                    outcome=AttemptOutcome.ACTIVE,
                ),
            )
        _commit_point(self.store, task_a, 1.0)
        before_progress = self.store.read_progress(task_a)
        self.assertEqual(before_progress.committed_valid_points, 1)

        ownership = ResumeSessionOwnership(self.root)
        saved_token = None
        with ownership.session(RUN_ID, self.store) as lease:
            self.assertTrue(lease.held)
            self.assertEqual(len(lease.reconciled_attempts), 2)
            saved_token = lease._lease_token
            self.assertIsNotNone(saved_token)
            # 持有效凭证的租约内重复调用幂等返回 ()。
            from application.resume.management_service import (
                _reconcile_unclosed_attempts_with_lease,
            )

            self.assertEqual(
                _reconcile_unclosed_attempts_with_lease(
                    self.store, lease._lease_token, RUN_ID
                ),
                (),
            )
            # 已关闭尝试绝不改写；同一会话可登记新尝试并按已知手动停止关闭。
            started = lease.start_attempt(task_a, started_at="2026-12-24T08:10:00Z")
            self.assertEqual(started.attempt_id, 2)
            self.assertIs(started.outcome, AttemptOutcome.ACTIVE)
            closed_a = lease.close_attempt(task_a, kind=InterruptionKind.MANUAL_STOP)
            self.assertIs(closed_a.outcome, AttemptOutcome.STOPPED)
            # 另一个阶段任务在本会话中开启后不手动关闭，由租约退出收尾关闭。
            lease.start_attempt(task_b, started_at="2026-12-24T08:11:00Z")

        self.assertFalse(saved_token.active)
        self.assertIsNone(lease._lease_token)
        detail_a = self.store.load_task(task_a)
        self.assertEqual(len(detail_a.attempts), 2)
        interrupted = detail_a.attempts[0]
        self.assertIs(interrupted.outcome, AttemptOutcome.INTERRUPTED)
        self.assertIsNone(interrupted.ended_at)
        interruption = interrupted.interruption
        self.assertIsNotNone(interruption)
        self.assertIsNone(interruption.interrupted_at)
        self.assertFalse(interruption.time_known)
        self.assertFalse(interruption.reason_known)
        self.assertIsNone(interruption.kind)
        self.assertTrue(interruption.abnormal)
        self.assertEqual(interruption.recovery_position, before_progress.last_committed)
        self.assertEqual(interruption.recovery_position.valid_points, 1)

        # 尝试 2 由会话正常收尾关闭（已知手动停止，不伪装成异常未知）。
        closed_second = detail_a.attempts[1]
        self.assertIs(closed_second.outcome, AttemptOutcome.STOPPED)
        self.assertIsNotNone(closed_second.ended_at)
        self.assertTrue(closed_second.interruption.time_known)
        self.assertTrue(closed_second.interruption.reason_known)
        self.assertFalse(closed_second.interruption.abnormal)
        detail_b = self.store.load_task(task_b)
        self.assertEqual(len(detail_b.attempts), 2)
        self.assertTrue(detail_b.attempts[0].interruption.abnormal)
        self.assertFalse(detail_b.attempts[1].interruption.abnormal)
        self.assertIs(detail_b.attempts[1].outcome, AttemptOutcome.STOPPED)

        # 点与进度保持最后成功提交，不回滚、不重复计数。
        self.assertEqual(len(detail_a.points), 1)
        self.assertEqual(detail_a.summary.progress.committed_valid_points, 1)
        self.assertEqual(detail_a.summary.progress.last_committed, before_progress.last_committed)
        self.assertIs(detail_a.summary.resume_state, ResumeLifecycleState.STOPPED)

        # 其它 run 的阶段任务未被本会话推断改写。
        other_detail = self.store.load_task(other_task)
        self.assertIs(other_detail.attempts[0].outcome, AttemptOutcome.ACTIVE)

        # 重复租约进入幂等；退出后旧凭证与无凭证私有调用一律拒绝且不写库。
        from application.resume.management_service import (
            _reconcile_unclosed_attempts_with_lease,
        )

        with ownership.session(RUN_ID, self.store) as lease:
            self.assertEqual(lease.reconciled_attempts, ())
        before_attempts = self.store.load_task(task_a).attempts
        for bad_token in (None, saved_token, RUN_ID, object()):
            with self.assertRaises(ResumeOwnershipError):
                _reconcile_unclosed_attempts_with_lease(
                    self.store, bad_token, RUN_ID
                )
        self.assertEqual(self.store.load_task(task_a).attempts, before_attempts)
        self.assertEqual(len(self.store.load_task(task_a).attempts), 2)

    def test_reconcile_cannot_be_done_without_ownership_through_lease(self):
        task_id = _create_task(self.store, RUN_ID, "cable_loss")
        self.store.save_attempt(
            task_id,
            AttemptRecord(
                stage_task_id=task_id,
                attempt_id=1,
                started_at=CREATED_AT,
                ended_at=None,
                outcome=AttemptOutcome.ACTIVE,
            ),
        )
        # 另一个线程持有会话锁时，当前线程的测量租约获取失败且绝不写尝试状态。
        held = threading.Event()
        finish = threading.Event()

        def holder() -> None:
            with hold_session_lock(self.root, RUN_ID):
                held.set()
                finish.wait(timeout=5.0)

        worker = threading.Thread(target=holder)
        worker.start()
        try:
            self.assertTrue(held.wait(timeout=5.0))
            with self.assertRaises(ResumeSessionBusyError):
                with ResumeSessionOwnership(self.root).session(
                    RUN_ID, self.store, timeout=0.02
                ):
                    self.fail("活动会话持锁期间不得取得租约")
            still_active = self.store.load_task(task_id).attempts[0]
            self.assertIs(still_active.outcome, AttemptOutcome.ACTIVE)
        finally:
            finish.set()
            worker.join(timeout=5.0)

    def test_same_lease_instance_cannot_be_entered_twice(self):
        sid = _create_task(self.store, RUN_ID, "cable_loss")
        ownership = ResumeSessionOwnership(self.root)
        lease = ownership.session(RUN_ID, self.store)
        with lease:
            with self.assertRaises(RuntimeError):
                lease.__enter__()
        with self.assertRaises(RuntimeError):
            with lease:
                pass


class ManagementServiceUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = InMemoryResumeStore()
        self.ownership = FakeOwnership()
        self.storage_locks = FakeStorageLocks(self.ownership)
        self.instrument = FakeInstrumentRecorder()
        self.management = ResumeManagementService(
            self.store,
            ownership=self.ownership,
            storage_locks=self.storage_locks,
        )
        self.discovery = ResumeDiscoveryService(self.store)

    def test_ports_implemented(self):
        self.assertIsInstance(self.management, ResumeManagementPort)
        self.assertIsInstance(self.discovery, ResumeDiscoveryPort)

    def test_read_only_discovery_takes_no_locks_and_zero_writes(self):
        task_a = self.store.seed(RUN_ID, "cable_loss")
        task_b = self.store.seed(RUN_ID, "amplifier")
        calls_before = list(self.store.calls)
        summaries = self.discovery.list_incomplete_tasks()
        self.assertEqual({item.stage_task_id for item in summaries}, {task_a, task_b})
        loaded = self.discovery.load_task(task_a)
        self.assertTrue(loaded.read_only_view)
        # 只读发现不触发会话守卫、存储锁或任何写方法。
        self.assertEqual(self.ownership.events, [])
        allowed_methods = {"list_tasks", "read_summary", "load_task"}
        new_calls = [item for item in self.store.calls[len(calls_before):] if item[0] not in allowed_methods]
        self.assertEqual(new_calls, [])
        self.assertEqual(self.instrument.calls, [])

    def test_rename_delete_restart_lock_order_and_zero_instrument_calls(self):
        task_a = self.store.seed(RUN_ID, "cable_loss")
        task_b = self.store.seed(RUN_ID, "amplifier")

        renamed = self.management.rename_task(
            RenameResumeTaskRequest(stage_task_id=task_a, new_name="线损任务甲")
        )
        self.assertEqual(renamed.display_name, "线损任务甲")
        self.assertEqual(
            self.ownership.events[:4],
            [
                "session_enter:resume_rename",
                "storage_enter:resume_rename",
                "storage_exit:resume_rename",
                "session_exit:resume_rename",
            ],
        )
        self.assertEqual(len(self.ownership.events), 4, "管理服务不得预调 is_session_active 探测")
        self.assertEqual(self.store.summaries[task_b].display_name, None)

        self.ownership.events.clear()
        task_order = self.store.seed("20261224T080099Z_lockord", "cable_loss")
        self.management.delete_task(DeleteResumeTaskRequest(stage_task_id=task_order))
        self.assertEqual(
            self.ownership.events,
            [
                "session_enter:resume_delete_task",
                "storage_enter:resume_delete_task",
                "storage_exit:resume_delete_task",
                "session_exit:resume_delete_task",
            ],
        )

        # 活动会话持有时：删除、重命名、重新开始均被拒绝且存储写入不发生；
        # 活动会话中裸调租约重检助手（无租约）抛 ResumeOwnershipError。
        self.ownership.events.clear()
        self.ownership.held.add(RUN_ID)
        calls_before = list(self.store.calls)
        for action in (
            lambda: self.management.rename_task(
                RenameResumeTaskRequest(stage_task_id=task_a, new_name="拒绝改名")
            ),
            lambda: self.management.delete_task(DeleteResumeTaskRequest(stage_task_id=task_a)),
            lambda: self.management.restart_task(_restart_request(task_a)),
        ):
            with self.assertRaises(RunRepositoryBusyError):
                action()
        with self.assertRaises(ResumeOwnershipError):
            resume_in_active_lease(self, _safety_request(task_a))
        self.assertIn(task_a, self.store.summaries)
        self.assertIn(task_b, self.store.summaries)
        self.assertEqual(self.store.summaries[task_a].display_name, "线损任务甲")
        self.assertFalse(
            any(event.startswith("storage_enter") for event in self.ownership.events),
            "活动会话拒绝不得进入存储锁",
        )
        self.assertFalse(
            any(event.startswith("probe:") for event in self.ownership.events),
            "管理服务不得预调 is_session_active",
        )
        self.assertEqual(
            [call for call in self.store.calls[len(calls_before):] if call[0] in ("update_display_name", "retire_unfinished_task", "create_task")],
            [],
        )
        self.ownership.held.discard(RUN_ID)

        # 删除只删除目标 stage_task_id，不影响同容器其它阶段任务。
        self.management.delete_task(DeleteResumeTaskRequest(stage_task_id=task_a))
        self.assertNotIn(task_a, self.store.summaries)
        self.assertIn(task_b, self.store.summaries)

        # 重新开始创建新阶段身份（新 run_id 同 stage），原任务存档保持不变。
        replacement_run = "20261224T090000Z_restart"
        replacement_identity = StageTaskIdentity.create(replacement_run, "amplifier")
        detail = self.management.restart_task(
            RestartResumeTaskRequest(
                original_stage_task_id=task_b,
                replacement=CreateResumeTaskRequest(
                    identity=replacement_identity,
                    grid=_grid(replacement_identity.stage_task_id, "amplifier"),
                    created_at="2026-12-24T09:00:00Z",
                    frozen_documents=(_config_document(replacement_identity.stage_task_id),),
                ),
            )
        )
        self.assertEqual(detail.summary.stage_task_id, replacement_identity.stage_task_id)
        self.assertIn(task_b, self.store.summaries)
        self.assertEqual(self.instrument.calls, [])

    def _safety_request(self, stage_task_id: str, **overrides) -> ResumeSafetyCheckRequest:
        return _safety_request(stage_task_id, **overrides)

    def test_fake_ownership_guard_is_non_reentrant_and_is_session_active_true(self):
        task_id = self.store.seed(RUN_ID, "cable_loss")
        self.assertFalse(self.ownership.is_session_active(RUN_ID))
        self.ownership.events.clear()
        with self.ownership.hold_session_guard(RUN_ID, operation="outer"):
            self.assertTrue(self.ownership.is_session_active(RUN_ID))
            with self.assertRaises(RunRepositoryBusyError):
                with self.ownership.hold_session_guard(RUN_ID, operation="inner"):
                    pass
            with self.assertRaises(RunRepositoryBusyError):
                self.management.rename_task(
                    RenameResumeTaskRequest(stage_task_id=task_id, new_name="x")
                )
            with self.assertRaises(RunRepositoryBusyError):
                self.management.delete_task(DeleteResumeTaskRequest(stage_task_id=task_id))
        self.assertFalse(self.ownership.is_session_active(RUN_ID))

    def test_resume_in_active_lease_authorizes_explicit_safe_interrupted_task_without_instrument(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name) / "runs"
        ownership = ResumeSessionOwnership(root)
        task_id = self.store.seed(RUN_ID, "cable_loss")
        # 预置一条已中断尝试，使领域恢复状态为 INTERRUPTED（MEASURING 本身不允许 CONTINUE）。
        self.store.save_attempt(
            task_id,
            AttemptRecord(
                stage_task_id=task_id,
                attempt_id=1,
                started_at=CREATED_AT,
                ended_at="2026-12-24T08:30:00Z",
                outcome=AttemptOutcome.INTERRUPTED,
                interruption=InterruptionRecord(
                    stage_task_id=task_id,
                    attempt_id=1,
                    started_at=CREATED_AT,
                    interrupted_at="2026-12-24T08:30:00Z",
                    time_known=True,
                    reason_known=True,
                    kind=InterruptionKind.ABNORMAL_EXIT,
                    abnormal=True,
                ),
            ),
        )
        self.assertIs(
            self.store.summaries[task_id].resume_state, ResumeLifecycleState.INTERRUPTED
        )
        start = _start_position(task_id)

        with ownership.session(RUN_ID, self.store) as lease:
            self.assertEqual(lease.reconciled_attempts, ())
            # 未显式确认用户继续：拒绝。
            with self.assertRaises(ResumeManagementError) as caught:
                resume_in_active_lease(
                    lease,
                    self._safety_request(task_id, explicit_user_continue=False),
                    resume_start=start,
                )
            self.assertEqual(caught.exception.reason_code, "safety_check_failed")

            # 携带显式确认、安全检查全通过：返回域层推导的续测起点（只返回授权坐标，不碰仪器）。
            authorized = resume_in_active_lease(
                lease, self._safety_request(task_id), resume_start=start
            )
            self.assertEqual(authorized, start)

            # 不带显式请求对象（自动继续形态）一律拒绝。
            with self.assertRaises(ResumeManagementError) as bare_caught:
                resume_in_active_lease(lease, task_id, resume_start=start)
            self.assertEqual(bare_caught.exception.reason_code, "explicit_continue_required")

        # 租约退出后旧 lease 引用不再可用于重检。
        with self.assertRaises(ResumeOwnershipError):
            resume_in_active_lease(lease, self._safety_request(task_id), resume_start=start)
        self.assertEqual(self.instrument.calls, [])

    def test_delete_task_on_unattempted_task_deletes_without_fake_stop(self):
        task_id = self.store.seed(RUN_ID, "cable_loss")
        # 交付态为 MEASURING 且无任何尝试记录：管理守卫取得会话锁后直接经
        # store.retire_unfinished_task 单事务删除目标并记墓碑，不伪造 STOP/尝试。
        self.assertFalse(hasattr(self.store, "delete_task"))
        result = self.management.delete_task(DeleteResumeTaskRequest(stage_task_id=task_id))
        self.assertIsNone(result)
        self.assertNotIn(task_id, self.store.summaries)
        self.assertNotIn(task_id, self.store.details)
        self.assertNotIn(task_id, self.store.attempts)
        self.assertIn(task_id, self.store.tombstones)
        self.assertIn(("retire_unfinished_task", task_id), self.store.calls)
        self.assertNotIn(
            "save_attempt",
            [name for name, _target in self.store.calls],
            "无尝试 MEASURING 删除不得伪造 STOP/尝试写入",
        )
        # 墓碑存在后管理服务幂等重试不先 read_summary 拦截，不重复删行或写墓碑。
        self.store.calls.clear()
        retry_result = self.management.delete_task(
            DeleteResumeTaskRequest(stage_task_id=task_id)
        )
        self.assertIsNone(retry_result)
        self.assertEqual(len(self.store.tombstones), 1)
        self.assertNotIn(
            "read_summary", [name for name, _target in self.store.calls]
        )


class RealOwnershipBoundaryTests(unittest.TestCase):
    """真实 ``RunRepository`` + ``SqliteResumeStore`` + OS 锁的 S1.4b 正式回归。"""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "runs"
        self.repo = RunRepository(self.root)
        layout, _ = self.repo.create_run({"demo": True}, run_id=RUN_ID)
        self.layout = layout
        self.store = SqliteResumeStore(
            layout.resume_store_path, journal_mode="WAL", synchronous="FULL"
        )
        self.sid = _create_task(self.store, RUN_ID, "cable_loss")
        self.other_sid = _create_task(self.store, RUN_ID, "amplifier")
        self.ownership = ResumeSessionOwnership(self.root)
        self.instrument = FakeInstrumentRecorder()
        self.management = ResumeManagementService(
            self.store,
            ownership=self.ownership,
            storage_locks=self.repo,
        )

    def _history_service(self, *, with_ownership: bool) -> RunHistoryService:
        statuses = SimpleNamespace(
            list_run_summaries=lambda: [
                SimpleNamespace(run_id=RUN_ID, run_status=RunStatus.CREATED),
            ]
        )
        return RunHistoryService(
            statuses=statuses,
            deletions=FileRunDeletion(runs=self.repo),
            session_ownership=self.ownership if with_ownership else None,
        )

    def _assert_active_preserved(self, stage_task_id: str, attempt_id: int = 1) -> None:
        attempts = self.store.load_task(stage_task_id).attempts
        matching = [item for item in attempts if item.attempt_id == attempt_id]
        self.assertTrue(matching)
        self.assertIs(matching[0].outcome, AttemptOutcome.ACTIVE)

    def _assert_surface_contract(self) -> None:
        self.assertNotIn("reconcile_unclosed_attempts", resume_pkg.__all__)
        self.assertFalse(hasattr(resume_pkg, "reconcile_unclosed_attempts"))
        self.assertNotIn("reconcile_unclosed_attempts", ms_module.__all__)
        self.assertFalse(hasattr(ms_module, "reconcile_unclosed_attempts"))
        self.assertFalse(hasattr(self.management, "continue_task"))
        self.assertFalse(hasattr(self.management, "delete_run_container"))
        self.assertFalse(hasattr(self.management, "run_deletions"))
        parameters = inspect.signature(ResumeManagementService.__init__).parameters
        self.assertNotIn("run_deletions", parameters)
        self.assertNotIn("continue_task", parameters)
        with self.assertRaises(TypeError):
            ResumeManagementService(
                self.store,
                ownership=self.ownership,
                run_deletions=FileRunDeletion(runs=self.repo),
            )
        for name in ("continue_task", "delete_run_container"):
            self.assertNotIn(name, dir(ResumeManagementPort))
            self.assertNotIn(name, dir(ResumeManagementService))
        self.assertFalse(hasattr(self.management, "resume_in_active_lease"))
        self.assertNotIn("resume_in_active_lease", dir(ResumeManagementPort))

    def test_package_surface_has_no_public_reconcile_or_management_bypasses(self):
        self._assert_surface_contract()

    def test_b1_same_thread_active_lease_blocks_continue_and_keeps_live_attempt(self):
        """固化独审 test_b1 及 C1 / P1b：同线程持租约拒绝重入继续/管理/删除且不改 ACTIVE。"""
        self._assert_surface_contract()
        lock_path = session_lock_path(self.root, RUN_ID)
        with self.ownership.session(RUN_ID, self.store) as lease:
            self.assertEqual(lease.reconciled_attempts, ())
            lease.start_attempt(self.sid)
            lease.start_attempt(self.other_sid)
            reconciled_snapshot = lease.reconciled_attempts
            before_attempts = self.store.load_task(self.sid).attempts
            before_other_attempts = self.store.load_task(self.other_sid).attempts

            self.assertTrue(is_session_lock_active(self.root, RUN_ID))
            self.assertTrue(is_session_active(self.root, RUN_ID))
            self.assertTrue(self.ownership.is_session_active(RUN_ID))
            self.assertTrue(self.repo.is_session_active(RUN_ID))

            rejected_entries = (
                lambda: hold_session_lock(self.root, RUN_ID, timeout=0.0),
                lambda: self.ownership.hold_session_guard(RUN_ID, timeout=0.0),
                lambda: self.repo.hold_session_guard(RUN_ID, timeout=0.0),
            )
            for factory in rejected_entries:
                with self.assertRaises(RunRepositoryBusyError):
                    with factory():
                        self.fail("同线程持租约时不得进入会话锁/守卫临界区")

            with self.assertRaises(RunRepositoryBusyError):
                with hold_session_lock(self.root, RUN_ID, timeout=0.0):
                    pass
            with self.assertRaises(RunRepositoryBusyError):
                with hold_session_guard(self.root, RUN_ID, timeout=0.0):
                    pass

            management_actions = (
                lambda: self.management.delete_task(
                    DeleteResumeTaskRequest(stage_task_id=self.sid)
                ),
                lambda: self.management.rename_task(
                    RenameResumeTaskRequest(stage_task_id=self.sid, new_name="x")
                ),
                lambda: self.management.restart_task(_restart_request(self.sid)),
            )
            for action in management_actions:
                with self.assertRaises(RunRepositoryBusyError):
                    action()

            # 继续/重检旁路：端口外公开 continue_task 已删除；对当前 MEASURING 状态的
            # 租约内重检也不授权（invalid_transition），不会改写本租约 ACTIVE 尝试。
            with self.assertRaises(ResumeManagementError):
                resume_in_active_lease(
                    lease,
                    _safety_request(self.sid),
                    resume_start=_start_position(self.sid),
                )
            with self.assertRaises(ResumeOwnershipError):
                from application.resume.management_service import (
                    _reconcile_unclosed_attempts_with_lease,
                )

                _reconcile_unclosed_attempts_with_lease(
                    self.store, None, RUN_ID
                )

            # 整运行删除链全部拒绝。
            with self.assertRaises(RunRepositoryBusyError):
                FileRunDeletion(runs=self.repo).delete_run(RUN_ID)
            with self.assertRaises(RunRepositoryBusyError):
                self.repo.discard_run(RUN_ID)
            for with_ownership in (True, False):
                outcome = self._history_service(with_ownership=with_ownership).delete_runs([RUN_ID])
                self.assertEqual(outcome.deleted_run_ids, ())
                self.assertTrue(outcome.failures)

            # 现场与尝试原样保持。
            self.assertEqual(lease.reconciled_attempts, reconciled_snapshot)
            self.assertEqual(self.store.load_task(self.sid).attempts, before_attempts)
            self.assertEqual(self.store.load_task(self.other_sid).attempts, before_other_attempts)
            self._assert_active_preserved(self.sid)
            self._assert_active_preserved(self.other_sid)
            self.assertTrue(self.sid in {s.stage_task_id for s in self.store.list_tasks()})
            self.assertTrue(self.layout.run_directory.is_dir())
            self.assertTrue(self.layout.manifest_path.is_file())
            self.assertTrue(lock_path.is_file())
            self.assertEqual(self.instrument.calls, [])

        # 正常退出租约按已知原因收尾 ACTIVE，不报“已结束的尝试记录不允许原地改写”。
        self.assertFalse(lease.held)
        self.assertIsNone(lease._lease_token)
        self.assertFalse(is_session_lock_active(self.root, RUN_ID))
        for task_id in (self.sid, self.other_sid):
            last = self.store.load_task(task_id).attempts[-1]
            self.assertIs(last.outcome, AttemptOutcome.STOPPED)
            self.assertIsNotNone(last.ended_at)
            self.assertFalse(last.interruption.abnormal)
        self.assertTrue(lock_path.is_file())

    def test_b1_other_thread_lease_blocks_management_and_keeps_attempt_active(self):
        held = threading.Event()
        release = threading.Event()
        worker_errors: list[BaseException] = []

        def worker():
            try:
                with self.ownership.session(RUN_ID, self.store) as lease:
                    lease.start_attempt(self.sid)
                    held.set()
                    release.wait(timeout=10.0)
            except BaseException as error:
                worker_errors.append(error)
                held.set()

        thread = threading.Thread(target=worker)
        thread.start()
        try:
            self.assertTrue(held.wait(timeout=5.0))
            self.assertEqual(worker_errors, [])
            for action in (
                lambda: self.management.rename_task(
                    RenameResumeTaskRequest(stage_task_id=self.sid, new_name="y")
                ),
                lambda: self.management.delete_task(
                    DeleteResumeTaskRequest(stage_task_id=self.sid)
                ),
                lambda: self.management.restart_task(_restart_request(self.sid)),
                lambda: FileRunDeletion(runs=self.repo).delete_run(RUN_ID),
                lambda: self.repo.discard_run(RUN_ID),
            ):
                with self.assertRaises(RunRepositoryBusyError):
                    action()
            for with_ownership in (True, False):
                outcome = self._history_service(with_ownership=with_ownership).delete_runs([RUN_ID])
                self.assertEqual(outcome.deleted_run_ids, ())
                self.assertTrue(outcome.failures)
            self._assert_active_preserved(self.sid)
            self.assertTrue(self.layout.run_directory.is_dir())
            self.assertTrue(self.layout.manifest_path.is_file())
            self.assertTrue(self.layout.resume_store_path.is_file())
        finally:
            release.set()
            thread.join(timeout=10.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(worker_errors, [])

    def test_b2_same_thread_active_session_blocks_container_delete(self):
        """固化独审 test_b2 及 P1c：本线程持锁/租约时容器删除各入口全拒且现场不变。"""
        self._assert_surface_contract()
        manifest_sha = _sha256(self.layout.manifest_path)
        for use_lease in (False, True):
            guard = (
                self.ownership.session(RUN_ID, self.store)
                if use_lease
                else hold_session_lock(self.root, RUN_ID)
            )
            with guard:
                with self.assertRaises(RunRepositoryBusyError):
                    self.repo.discard_run(RUN_ID)
                with self.assertRaises(RunRepositoryBusyError):
                    FileRunDeletion(runs=self.repo).delete_run(RUN_ID)
                with self.assertRaises(RunRepositoryBusyError):
                    with self.repo.hold_session_guard(RUN_ID, operation="history-like"):
                        pass
                for with_ownership in (True, False):
                    history = self._history_service(with_ownership=with_ownership)
                    outcome = history.delete_runs([RUN_ID])
                    self.assertEqual(outcome.deleted_run_ids, ())
                    self.assertEqual(len(outcome.failures), 1)
                # 重命名与阶段删除也拒绝，租约 ACTIVE 不改写。
                with self.assertRaises(RunRepositoryBusyError):
                    self.management.rename_task(
                        RenameResumeTaskRequest(stage_task_id=self.sid, new_name="no")
                    )
            self.assertTrue(self.layout.run_directory.is_dir())
            self.assertTrue(self.layout.manifest_path.is_file())
            self.assertTrue(self.layout.resume_store_path.is_file())
            self.assertEqual(_sha256(self.layout.manifest_path), manifest_sha)
        self.assertEqual(self.instrument.calls, [])

    def test_pc1_cross_thread_session_blocks_discard_and_recovery(self):
        """固化独审正对照 test_pc1：跨线程持会话锁时删除与恢复全拒且零事件增量，释放后按原 ID 续清。"""
        root = self.root / "pc1"
        repo = RunRepository(root)
        layout, _ = repo.create_run({"pc1": True}, run_id=RUN_ID)
        with patch(
            "infrastructure.persistence.run_repository.shutil.rmtree",
            side_effect=OSError("injected cleanup busy"),
        ):
            with self.assertRaises(RunRepositoryLockError):
                repo.discard_run(RUN_ID)
        ident = run_lock_identity(root, RUN_ID)
        quarantine = next(
            p
            for p in (ident.control_directory / "runs").glob(f"{ident.digest}-*")
            if p.is_dir()
        )
        self.assertTrue(quarantine.is_dir())
        ops_dir = ident.control_directory / "operations"
        before_ops = _tree_bytes(ops_dir)
        before_quarantine = _tree_bytes(quarantine)
        quarantine_hashes = {
            name: hashlib.sha256(data).hexdigest()
            for name, data in before_quarantine.items()
        }

        held = threading.Event()
        release = threading.Event()

        def holder():
            with hold_session_lock(root, RUN_ID, timeout=0.0):
                held.set()
                release.wait(timeout=10.0)

        worker = threading.Thread(target=holder)
        worker.start()
        try:
            self.assertTrue(held.wait(timeout=5.0))
            self.assertTrue(is_session_lock_active(root, RUN_ID))
            with self.assertRaises(RunRepositoryBusyError):
                repo.discard_run(RUN_ID)
            with self.assertRaises(RunRepositoryBusyError):
                FileRunDeletion(runs=repo).delete_run(RUN_ID)
            self.assertEqual(repo.recover_interrupted_deletions(), ())
            self.assertEqual(_tree_bytes(ops_dir), before_ops)
            self.assertEqual(_tree_bytes(quarantine), before_quarantine)
            self.assertEqual(
                {k: hashlib.sha256(v).hexdigest() for k, v in _tree_bytes(quarantine).items()},
                quarantine_hashes,
            )
        finally:
            release.set()
            worker.join(timeout=10.0)
        self.assertFalse(worker.is_alive())

        recovered = repo.recover_interrupted_deletions()
        self.assertEqual(len(recovered), 1)
        self.assertFalse(quarantine.exists())
        after_ops = _tree_bytes(ops_dir)
        added = sorted(set(after_ops) - set(before_ops))
        self.assertEqual(len(added), 1)
        self.assertEqual(Path(added[0]).parts[0], recovered[0])
        self.assertEqual(repo.recover_interrupted_deletions(), ())

    def _prepare_failed_quarantine(self) -> tuple[str, Path]:
        with patch(
            "infrastructure.persistence.run_repository.shutil.rmtree",
            side_effect=OSError("injected cleanup busy"),
        ):
            with self.assertRaises(RunRepositoryLockError):
                self.repo.discard_run(RUN_ID)
        identity = run_lock_identity(self.root, RUN_ID)
        intents = [
            record
            for _path, record in iter_operations(identity)
            if record["event"] == "run_delete_intent" and record["run_id"] == RUN_ID
        ]
        self.assertEqual(len(intents), 1)
        operation_id = intents[0]["operation_id"]
        quarantine = Path(intents[0]["details"]["quarantine"])
        self.assertTrue(quarantine.is_dir())
        self.assertFalse(self.layout.run_directory.exists())
        return operation_id, quarantine

    def test_b3_same_thread_active_session_blocks_recovery_replay(self):
        """固化独审 test_b3：同线程会话锁/租约下恢复返回 ()，零事件增量且现场不变。"""
        for use_lease in (False, True):
            with self.subTest(use_lease=use_lease):
                repo = RunRepository(self.root / f"case_{use_lease}")
                layout, _ = repo.create_run({"x": 1}, run_id=RUN_ID)
                with patch(
                    "infrastructure.persistence.run_repository.shutil.rmtree",
                    side_effect=OSError("busy"),
                ):
                    with self.assertRaises(RunRepositoryLockError):
                        repo.discard_run(RUN_ID)
                ident = run_lock_identity(self.root / f"case_{use_lease}", RUN_ID)
                quarantine = next(
                    p
                    for p in (ident.control_directory / "runs").glob(f"{ident.digest}-*")
                    if p.is_dir()
                )
                self.assertTrue(quarantine.is_dir())
                ops_dir = ident.control_directory / "operations"
                before_ops = _tree_bytes(ops_dir)
                before_quarantine = _tree_bytes(quarantine)
                before_hashes = {
                    name: hashlib.sha256(data).hexdigest()
                    for name, data in before_quarantine.items()
                }
                guard = (
                    hold_session_guard(self.root / f"case_{use_lease}", RUN_ID)
                    if not use_lease
                    else ResumeSessionOwnership(self.root / f"case_{use_lease}").session(RUN_ID, self.store)
                )
                with guard:
                    self.assertEqual(repo.recover_interrupted_deletions(), ())
                    after_ops_inside = _tree_bytes(ops_dir)
                    self.assertEqual(after_ops_inside, before_ops)
                    self.assertEqual(
                        sorted(set(after_ops_inside) - set(before_ops)), []
                    )
                    self.assertTrue(quarantine.is_dir())
                    self.assertEqual(_tree_bytes(quarantine), before_quarantine)
                    self.assertEqual(
                        {k: hashlib.sha256(v).hexdigest() for k, v in _tree_bytes(quarantine).items()},
                        before_hashes,
                    )
                # 释放全部锁后按原 operation_id 完成续清，再次调用幂等返回 ()。
                recovered = repo.recover_interrupted_deletions()
                self.assertEqual(len(recovered), 1)
                self.assertFalse(quarantine.exists())
                after_ops = _tree_bytes(ops_dir)
                added = sorted(set(after_ops) - set(before_ops))
                self.assertEqual(len(added), 1)
                self.assertEqual(Path(added[0]).parts[0], recovered[0])
                self.assertEqual(repo.recover_interrupted_deletions(), ())

    def test_recovery_legacy_claim_skips_only_held_run_id_and_resumes_after_release(self):
        import json as _json

        identity = run_lock_identity(self.root, RUN_ID)
        other_run = OTHER_RUN_ID
        other_identity = run_lock_identity(self.root, other_run)
        deletions_dir = identity.control_directory / "deletions"
        runs_dir = identity.control_directory / "runs"
        deletions_dir.mkdir(parents=True, exist_ok=True)
        runs_dir.mkdir(parents=True, exist_ok=True)

        claims = {}
        quarantines = {}
        for name, rid, digest, ident in (
            ("legacy-held", RUN_ID, identity.digest, identity),
            ("legacy-free", other_run, other_identity.digest, other_identity),
        ):
            quarantine = runs_dir / f"{digest}-{name}"
            quarantine.mkdir(parents=True, exist_ok=True)
            (quarantine / "stale.txt").write_text(f"{name}-stale", encoding="utf-8")
            claim_path = deletions_dir / f"{name}.json"
            claim_path.write_text(
                _json.dumps({
                    "root": str(ident.root),
                    "run_id": rid,
                    "quarantine": str(quarantine),
                    "protocol": "pg01-run-deletion-v1",
                }),
                encoding="utf-8",
            )
            claims[name] = claim_path
            quarantines[name] = quarantine

        held_ops_before = _tree_bytes(identity.control_directory / "operations")
        with hold_session_guard(self.root, RUN_ID):
            recovered = self.repo.recover_interrupted_deletions()
            self.assertIn("legacy-free", recovered)
            self.assertNotIn("legacy-held", recovered)
            self.assertFalse(claims["legacy-free"].exists())
            self.assertFalse(quarantines["legacy-free"].exists())
            self.assertTrue(claims["legacy-held"].is_file())
            self.assertTrue(quarantines["legacy-held"].is_dir())
            self.assertEqual(_tree_bytes(quarantines["legacy-held"]), {"stale.txt": b"legacy-held-stale"})
            self.assertEqual(self.layout.run_directory.is_dir(), True)

        self.assertEqual(self.repo.recover_interrupted_deletions(), ("legacy-held",))
        self.assertFalse(claims["legacy-held"].exists())
        self.assertFalse(quarantines["legacy-held"].exists())
        self.assertTrue(self.layout.run_directory.is_dir())
        # legacy claim 协议只向 deletions/claim 与隔离目录操作，不给目标追加操作事件。
        self.assertEqual(_tree_bytes(identity.control_directory / "operations"), held_ops_before)

    def test_b4_public_reconcile_requires_owned_session_lock(self):
        """固化独审 test_b4 及 P2：无凭证/伪凭证/跨线程/旧凭证/纯守卫全部拒绝且不写库。"""
        from application.resume.management_service import (
            _LeaseToken,
            _reconcile_unclosed_attempts_with_lease,
        )

        sid = self.sid
        _seed_active(self.store, sid, attempt_id=1)
        before_detail = self.store.load_task(sid)
        before_rows = tuple(
            (a.attempt_id, a.started_at, a.ended_at, a.outcome, a.interruption)
            for a in before_detail.attempts
        )

        # 包面不含公开 reconcile（含 hasattr 与 __all__ 双重核验）。
        self._assert_surface_contract()

        ownership = self.ownership

        def assert_rejected_without_write(token, run_id=RUN_ID, target_stage=None):
            with self.assertRaises(ResumeOwnershipError):
                _reconcile_unclosed_attempts_with_lease(
                    self.store, token, run_id, stage_task_id=target_stage
                )
            detail = self.store.load_task(sid)
            self.assertEqual(
                tuple(
                    (a.attempt_id, a.started_at, a.ended_at, a.outcome, a.interruption)
                    for a in detail.attempts
                ),
                before_rows,
            )
            self._assert_active_preserved(sid, 1)

        # 无锁调用 / 各种伪凭证。
        for token in (
            None,
            RUN_ID,
            object(),
            SimpleNamespace(
                run_id=RUN_ID,
                store=self.store,
                lease_ref=None,
                owner_thread_id=threading.get_ident(),
                held_check=lambda: True,
                active=True,
            ),
        ):
            assert_rejected_without_write(token)

        # 直接实例化私有类（无内部签发来源标记）也视为伪造。
        forged_instance = _LeaseToken(
            run_id=RUN_ID,
            store=self.store,
            lease_ref=SimpleNamespace(held=True),
            owner_thread_id=threading.get_ident(),
            held_check=lambda: True,
        )
        assert_rejected_without_write(forged_instance)

        # 仅持纯管理守卫（非租约 token）调用仍拒绝。
        with hold_session_guard(self.root, RUN_ID, operation="guard_only"):
            assert_rejected_without_write(None)

        # 另一线程持会话锁时，本线程无凭证调用拒绝且 ACTIVE 不变。
        held = threading.Event()
        release = threading.Event()

        def holder():
            with hold_session_lock(self.root, RUN_ID):
                held.set()
                release.wait(timeout=10.0)

        worker = threading.Thread(target=holder)
        worker.start()
        try:
            self.assertTrue(held.wait(timeout=5.0))
            assert_rejected_without_write(object())
        finally:
            release.set()
            worker.join(timeout=5.0)
        self.assertEqual(self.store.load_task(sid).attempts[0].started_at, CREATED_AT)

        # 有效租约内的真实凭证：跨线程借用、伪造 store/run/stage 均拒绝且不写库；退出后旧引用立即失效。
        stale_token = None
        cross_thread_outcomes: list[str] = []
        with ownership.session(RUN_ID, self.store) as lease:
            # 租约 __enter__ 已将遗留 ACTIVE 1 合法重整为 INTERRUPTED；再登记本租约 ACTIVE 2。
            lease.start_attempt(self.sid)
            live_before = self.store.load_task(self.sid).attempts
            self.assertIs(live_before[-1].outcome, AttemptOutcome.ACTIVE)

            stale_token = lease._lease_token
            self.assertIsNotNone(stale_token)
            other_store = SqliteResumeStore(
                self.layout.resume_store_path, journal_mode="WAL"
            )
            for call in (
                lambda: _reconcile_unclosed_attempts_with_lease(other_store, stale_token, RUN_ID),
                lambda: _reconcile_unclosed_attempts_with_lease(self.store, stale_token, OTHER_RUN_ID),
                lambda: _reconcile_unclosed_attempts_with_lease(
                    self.store, stale_token, RUN_ID, stage_task_id=f"{OTHER_RUN_ID}:cable_loss"
                ),
            ):
                with self.assertRaises(ResumeOwnershipError):
                    call()
            self.assertEqual(self.store.load_task(self.sid).attempts, live_before)

            def borrower():
                try:
                    _reconcile_unclosed_attempts_with_lease(self.store, stale_token, RUN_ID)
                    cross_thread_outcomes.append("accepted")
                except ResumeOwnershipError:
                    cross_thread_outcomes.append("rejected")

            borrower_thread = threading.Thread(target=borrower)
            borrower_thread.start()
            borrower_thread.join(timeout=5.0)
            self.assertFalse(borrower_thread.is_alive())
            self.assertEqual(cross_thread_outcomes, ["rejected"])
            self.assertEqual(self.store.load_task(self.sid).attempts, live_before)

        # 退出租约后 token.active=False 且句柄释放，旧凭证引用立即失效且不写库。
        self.assertFalse(stale_token.active)
        after_exit = self.store.load_task(self.sid).attempts
        for bad in (stale_token, None, object()):
            with self.assertRaises(ResumeOwnershipError):
                _reconcile_unclosed_attempts_with_lease(self.store, bad, RUN_ID)
        self.assertEqual(self.store.load_task(self.sid).attempts, after_exit)
        self.assertEqual(len(after_exit), 2)
        # 租约正常退出已按已知手动停止收尾本租约 start_attempt 打开的 ACTIVE（非 UNKNOWN 改写）。
        self.assertIs(after_exit[-1].outcome, AttemptOutcome.STOPPED)
        self.assertEqual(after_exit[-1].started_at, live_before[-1].started_at)

    def test_lease_entry_atomic_batch_close_rollback_on_midway_failure(self):
        from application.resume.management_service import (
            _reconcile_unclosed_attempts_with_lease,
        )

        # 预置同容器两阶段 ACTIVE + 另一 run_id 任务 ACTIVE（同库跨 run 隔离反例）。
        amp_sid = self.other_sid
        _seed_active(self.store, self.sid, attempt_id=1)
        _seed_active(self.store, amp_sid, attempt_id=1)
        _commit_point(self.store, self.sid, 1.0)
        foreign_run = OTHER_RUN_ID
        foreign_sid = _create_task(self.store, foreign_run, "cable_loss")
        _seed_active(self.store, foreign_sid, attempt_id=1)

        before_cable = self.store.load_task(self.sid).attempts
        before_amp = self.store.load_task(amp_sid).attempts
        real_save_row = self.store._save_attempt_row
        writes = {"count": 0}

        def fail_second_write(connection, stage_task_id, attempt):
            writes["count"] += 1
            if writes["count"] == 2:
                raise ResumeStoreError("injected midway write failure", stage_task_id=stage_task_id)
            return real_save_row(connection, stage_task_id, attempt)

        ownership = ResumeSessionOwnership(self.root)
        # 注入租约进入中途失败：整批回滚（不存在半批已关半批 ACTIVE），且 OS 会话锁释放。
        with patch.object(self.store, "_save_attempt_row", side_effect=fail_second_write):
            with self.assertRaises(ResumeStoreError):
                with ownership.session(RUN_ID, self.store):
                    self.fail("注入失败后不应进入租约体")
        self.assertEqual(writes["count"], 2)
        self.assertFalse(is_session_lock_active(self.root, RUN_ID))
        self.assertEqual(self.store.load_task(self.sid).attempts, before_cable)
        self.assertEqual(self.store.load_task(amp_sid).attempts, before_amp)

        # 恢复正常写入：新所有者取得租约后整批一次提交关闭本容器两个 ACTIVE，foreign ACTIVE 不动。
        with ownership.session(RUN_ID, self.store) as lease:
            self.assertEqual(len(lease.reconciled_attempts), 2)
            # 有效租约内显式带 stage_task_id 过滤调用（此时已无 ACTIVE）幂等返回 ()。
            self.assertEqual(
                _reconcile_unclosed_attempts_with_lease(
                    self.store, lease._lease_token, RUN_ID, stage_task_id=self.sid
                ),
                (),
            )
            for task_id in (self.sid, amp_sid):
                attempts = self.store.load_task(task_id).attempts
                active = [a for a in attempts if a.outcome is AttemptOutcome.ACTIVE]
                self.assertEqual(active, [])
                closed = [a for a in attempts if a.outcome is AttemptOutcome.INTERRUPTED]
                self.assertEqual(len(closed), 1)
                interruption = closed[0].interruption
                self.assertIsNone(closed[0].ended_at)
                self.assertIsNone(interruption.interrupted_at)
                self.assertFalse(interruption.time_known)
                self.assertFalse(interruption.reason_known)
                self.assertIsNone(interruption.kind)
                self.assertTrue(interruption.abnormal)
            cable_detail = self.store.load_task(self.sid)
            self.assertEqual(len(cable_detail.points), 1)
            self.assertEqual(cable_detail.summary.progress.committed_valid_points, 1)
            self.assertEqual(
                cable_detail.attempts[0].interruption.recovery_position,
                cable_detail.summary.progress.last_committed,
            )
        self.assertIs(
            self.store.load_task(foreign_sid).attempts[0].outcome,
            AttemptOutcome.ACTIVE,
        )


class ResumeInActiveLeaseTests(unittest.TestCase):
    """审查判据 ④：租约内纯重检助手的凭证、安全门、无副作用与 TOCTOU 矩阵。"""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "runs"
        self.repo = RunRepository(self.root)
        layout, _ = self.repo.create_run({"demo": True}, run_id=RUN_ID)
        self.layout = layout
        self.store = SqliteResumeStore(
            layout.resume_store_path, journal_mode="WAL", synchronous="FULL"
        )
        self.sid = _create_task(self.store, RUN_ID, "cable_loss")
        self.grid = _grid(self.sid, "cable_loss")
        self.ownership = ResumeSessionOwnership(self.root)
        self.instrument = FakeInstrumentRecorder()

    def _raw_attempt_and_recovery_rows(self):
        import sqlite3

        connection = sqlite3.connect(str(self.layout.resume_store_path))
        try:
            attempts = connection.execute(
                "SELECT stage_task_id, attempt_id, started_at, ended_at, outcome "
                "FROM attempts ORDER BY stage_task_id, attempt_id"
            ).fetchall()
            recoveries = connection.execute(
                "SELECT stage_task_id, attempt_id, resumed_at, start_position_json, "
                "explicit_continue, safety_check_id, protection_rescan "
                "FROM recoveries ORDER BY stage_task_id, attempt_id"
            ).fetchall()
        finally:
            connection.close()
        return attempts, recoveries

    def test_resume_in_active_lease_rejects_invalid_leases_requests_and_gates(self):
        _seed_stopped_or_interrupted(self.store, self.sid, stopped=False)
        start = _start_position(self.sid)
        request = _safety_request(self.sid)

        # 无活跃租约 / 伪造 held=True 普通对象 / None。
        for fake_lease in (
            None,
            object(),
            SimpleNamespace(held=True, run_id=RUN_ID, store=self.store),
        ):
            with self.assertRaises(ResumeOwnershipError):
                resume_in_active_lease(fake_lease, request, resume_start=start)

        # 跨线程借租约。
        lease_ready = threading.Event()
        release_lease = threading.Event()
        shared: dict[str, object] = {}

        def holder():
            with self.ownership.session(RUN_ID, self.store) as lease:
                shared["lease"] = lease
                lease_ready.set()
                release_lease.wait(timeout=10.0)

        worker = threading.Thread(target=holder)
        worker.start()
        try:
            self.assertTrue(lease_ready.wait(timeout=5.0))
            with self.assertRaises(ResumeOwnershipError):
                resume_in_active_lease(shared["lease"], request, resume_start=start)
        finally:
            release_lease.set()
            worker.join(timeout=5.0)
        self.assertFalse(worker.is_alive())

        # 已退出租约。
        with self.ownership.session(RUN_ID, self.store) as exited_lease:
            pass
        with self.assertRaises(ResumeOwnershipError):
            resume_in_active_lease(exited_lease, request, resume_start=start)

        with self.ownership.session(RUN_ID, self.store) as lease:
            # 非 ResumeSafetyCheckRequest（裸字符串/None/dict）。
            for bad_request in (self.sid, None, {"stage_task_id": self.sid}):
                with self.assertRaises(ResumeManagementError) as caught:
                    resume_in_active_lease(lease, bad_request, resume_start=start)
                self.assertEqual(caught.exception.reason_code, "explicit_continue_required")

            # 安全门全部字段逐项 False 均为 safety_check_failed。
            gate_fields = (
                "explicit_user_continue",
                "instrument_connection_verified",
                "wiring_confirmed",
                "power_confirmed",
                "configuration_confirmed",
                "calibration_confirmed",
                "communication_recovered",
                "protection_cause_cleared",
                "device_actual_safety_confirmed",
            )
            for field_name in gate_fields:
                with self.subTest(field=field_name):
                    with self.assertRaises(ResumeManagementError) as caught:
                        resume_in_active_lease(
                            lease,
                            _safety_request(self.sid, **{field_name: False}),
                            resume_start=start,
                        )
                    self.assertEqual(caught.exception.reason_code, "safety_check_failed")

            # 容器不匹配（其它 run_id 阶段）。
            other_sid = f"{OTHER_RUN_ID}:cable_loss"
            with self.assertRaises(ResumeManagementError) as mismatch:
                resume_in_active_lease(
                    lease, _safety_request(other_sid), resume_start=_start_position(other_sid)
                )
            self.assertEqual(mismatch.exception.reason_code, "stage_mismatch")

            # 起点缺失、起点 stage_task_id 与请求不一致分别拒绝。
            with self.assertRaises(ResumeManagementError) as required:
                resume_in_active_lease(lease, request)
            self.assertEqual(required.exception.reason_code, "resume_start_required")
            with self.assertRaises(ResumeManagementError) as start_mismatch:
                resume_in_active_lease(
                    lease, request, resume_start=_start_position(f"{OTHER_RUN_ID}:cable_loss")
                )
            self.assertEqual(start_mismatch.exception.reason_code, "stage_mismatch")
        self.assertEqual(self.instrument.calls, [])

    def test_pure_recheck_no_side_effects_same_lock_handle_and_toctou(self):
        for stopped in (True, False):
            with self.subTest(stopped=stopped):
                # 每个子测试独立干净库行状态（重建临时目录隔离）。
                sub_root = self.root / ("stopped" if stopped else "interrupted")
                sub_repo = RunRepository(sub_root)
                layout, _ = sub_repo.create_run({"s": stopped}, run_id=RUN_ID)
                store = SqliteResumeStore(
                    layout.resume_store_path, journal_mode="WAL", synchronous="FULL"
                )
                sid = _create_task(store, RUN_ID, "cable_loss")
                _commit_point(store, sid, 1.0)
                _seed_stopped_or_interrupted(store, sid, stopped=stopped)
                self.assertIs(
                    store.read_summary(sid).resume_state,
                    ResumeLifecycleState.STOPPED if stopped else ResumeLifecycleState.INTERRUPTED,
                )
                start = _start_position(sid)
                request = _safety_request(sid)
                ownership = ResumeSessionOwnership(sub_root)
                lock_key = os_normcase(str(session_lock_path(sub_root, RUN_ID)))

                def raw_rows():
                    import sqlite3

                    conn = sqlite3.connect(str(layout.resume_store_path))
                    try:
                        return (
                            conn.execute(
                                "SELECT * FROM attempts ORDER BY attempt_id"
                            ).fetchall(),
                            conn.execute(
                                "SELECT * FROM recoveries ORDER BY attempt_id"
                            ).fetchall(),
                            conn.execute(
                                "SELECT * FROM points ORDER BY scan_round, frequency_ghz"
                            ).fetchall(),
                            conn.execute(
                                "SELECT * FROM progress_snapshots"
                            ).fetchall(),
                        )
                    finally:
                        conn.close()

                with ownership.session(RUN_ID, store) as lease:
                    before_rows = raw_rows()
                    guard_before = lease._guard_cm
                    handle_before = _tls_held()[lock_key]["handle"]

                    # 并发线程在助手执行期间反复尝试四类入口均被非重入锁拒绝。
                    stop_racer = threading.Event()
                    racer_rejections = {
                        "guard": 0,
                        "discard": 0,
                        "mgmt": 0,
                        "file_delete": 0,
                    }
                    racer_completed_rounds = {"n": 0}
                    racer_unexpected: list[BaseException] = []

                    def racer():
                        try:
                            while not stop_racer.is_set():
                                try:
                                    with hold_session_guard(sub_root, RUN_ID):
                                        racer_unexpected.append(
                                            AssertionError("并发守卫在租约期间竟然成功")
                                        )
                                        return
                                except RunRepositoryBusyError:
                                    racer_rejections["guard"] += 1
                                try:
                                    RunRepository(sub_root).discard_run(RUN_ID)
                                    racer_unexpected.append(
                                        AssertionError("并发 discard_run 在租约期间竟然成功")
                                    )
                                    return
                                except RunRepositoryBusyError:
                                    racer_rejections["discard"] += 1
                                try:
                                    FileRunDeletion(
                                        runs=RunRepository(sub_root)
                                    ).delete_run(RUN_ID)
                                    racer_unexpected.append(
                                        AssertionError("并发 FileRunDeletion 在租约期间竟然成功")
                                    )
                                    return
                                except RunRepositoryBusyError:
                                    racer_rejections["file_delete"] += 1
                                try:
                                    ResumeManagementService(
                                        store,
                                        ownership=ResumeSessionOwnership(sub_root),
                                    ).delete_task(DeleteResumeTaskRequest(stage_task_id=sid))
                                    racer_unexpected.append(
                                        AssertionError("并发 delete_task 在租约期间竟然成功")
                                    )
                                    return
                                except RunRepositoryBusyError:
                                    racer_rejections["mgmt"] += 1
                                racer_completed_rounds["n"] += 1
                        except BaseException as error:
                            racer_unexpected.append(error)

                    racer_thread = threading.Thread(target=racer)
                    racer_thread.start()
                    try:
                        deadline = time.monotonic() + 10.0
                        while racer_completed_rounds["n"] < 1 and time.monotonic() < deadline:
                            self.assertEqual(racer_unexpected, [])
                            time.sleep(0.005)
                        self.assertGreaterEqual(racer_completed_rounds["n"], 1)
                        for _ in range(5):
                            returned = resume_in_active_lease(
                                lease, request, resume_start=start
                            )
                            self.assertEqual(returned, start)
                        # grid 推导起点路径同样只读无副作用。
                        from_grid = resume_in_active_lease(
                            lease, request, grid=_grid(sid, "cable_loss")
                        )
                        self.assertEqual(from_grid.stage_task_id, sid)
                    finally:
                        stop_racer.set()
                        racer_thread.join(timeout=10.0)
                    self.assertFalse(racer_thread.is_alive())
                    self.assertEqual(racer_unexpected, [])
                    for key, count in racer_rejections.items():
                        self.assertGreaterEqual(count, racer_completed_rounds["n"], key)
                        self.assertGreater(count, 0, key)

                    # 纯重检未写 attempts/recoveries/点/进度，租约未释放重取。
                    self.assertEqual(raw_rows(), before_rows)
                    self.assertIs(lease._guard_cm, guard_before)
                    self.assertIs(_tls_held()[lock_key]["handle"], handle_before)
                    self.assertTrue(lease.held)
                    self.assertEqual(lease._open_attempts, {})
                    self.assertEqual(len(store.load_task(sid).recoveries), 0)

                    # 模拟 S3.2 ④ 在同一租约内开测登记 ACTIVE + RecoveryRecord。
                    started = lease.start_attempt(sid)
                    self.assertIs(started.outcome, AttemptOutcome.ACTIVE)
                    store.save_recovery(
                        sid,
                        RecoveryRecord(
                            stage_task_id=sid,
                            attempt_id=started.attempt_id,
                            resumed_at="2026-12-24T08:40:00Z",
                            start_position=returned,
                            explicit_continue=True,
                            safety_check_id="s3-2-check-001",
                            protection_rescan=(
                                returned.reason == "protection_rescan"
                            ),
                        ),
                    )
                    self.assertIs(
                        store.read_summary(sid).resume_state,
                        ResumeLifecycleState.MEASURING,
                    )
                    self.assertEqual(len(store.load_task(sid).recoveries), 1)

                    # TOCTOU：开测后再次调用助手拒绝，不凭旧检查结论重放继续。
                    with self.assertRaises(ResumeManagementError) as replay:
                        resume_in_active_lease(lease, request, resume_start=returned)
                    self.assertIn("invalid_transition", replay.exception.reason_code)
                # 租约正常退出收尾无“已结束的尝试记录不允许原地改写”异常。
                self.assertFalse(lease.held)
                self.assertEqual(self.instrument.calls, [])


def os_normcase(value: str) -> str:
    import os

    return os.path.normcase(value)


class ResumeDiscoveryAndRenameS14cUnitTests(unittest.TestCase):
    """S1.4c ③④：发现服务只读不取锁/不改状态、命名锁顺序与同线程非重入拒绝。"""

    def setUp(self) -> None:
        self.store = InMemoryResumeStore()
        self.ownership = FakeOwnership()
        self.storage_locks = FakeStorageLocks(self.ownership)
        self.instrument = FakeInstrumentRecorder()
        self.management = ResumeManagementService(
            self.store,
            ownership=self.ownership,
            storage_locks=self.storage_locks,
        )
        self.discovery = ResumeDiscoveryService(self.store)

    def test_discovery_reads_without_any_ownership_or_storage_locks_across_states(self) -> None:
        cable = self.store.seed(RUN_ID, "cable_loss")
        amp = self.store.seed(RUN_ID, "amplifier")
        other_cable = self.store.seed(OTHER_RUN_ID, "cable_loss")
        # 覆盖过滤口径：DELIVERED 不出现，PENDING_PUBLISH/DELIVERY_FAILED 出现。
        self.store.summaries[amp] = replace(
            self.store.summaries[amp], delivery_status=TaskDeliveryStatus.PENDING_PUBLISH
        )
        self.store.summaries[other_cable] = replace(
            self.store.summaries[other_cable],
            delivery_status=TaskDeliveryStatus.DELIVERY_FAILED,
        )
        extra_run = "20261224T080099Z_delivered"
        delivered_id = self.store.seed(extra_run, "driver_mapping")
        self.store.summaries[delivered_id] = replace(
            self.store.summaries[delivered_id],
            delivery_status=TaskDeliveryStatus.DELIVERED,
        )

        ownership_spy_calls: list[str] = []

        def forbidden_ownership_call(*args, **kwargs):
            ownership_spy_calls.append("called")
            raise AssertionError("发现服务不得调用 ownership 或存储锁")

        before_summaries = dict(self.store.summaries)
        calls_before = len(self.store.calls)
        with patch.object(self.ownership, "hold_session_guard", side_effect=forbidden_ownership_call), \
             patch.object(self.ownership, "is_session_active", side_effect=forbidden_ownership_call), \
             patch.object(self.storage_locks, "hold_storage_lock", side_effect=forbidden_ownership_call):
            listed = self.discovery.list_incomplete_tasks()
            self.assertEqual(
                {s.stage_task_id for s in listed}, {cable, amp, other_cable}
            )
            self.assertEqual(self.discovery.read_summary(cable).stage_task_id, cable)
            self.assertEqual(
                self.discovery.read_progress(cable).committed_valid_points, 0
            )
            self.assertNotIn(delivered_id, {s.stage_task_id for s in listed})
            self.assertEqual(self.discovery.load_task(cable).summary.stage_task_id, cable)
            self.store.frozen_documents[(cable, FrozenDocumentKind.CONFIG)] = _config_document(cable)
            self.assertEqual(
                self.discovery.read_frozen_document(cable, FrozenDocumentKind.CONFIG).body,
                _config_document(cable).body,
            )

        self.assertEqual(ownership_spy_calls, [])
        self.assertEqual(self.ownership.events, [])
        new_calls = [c[0] for c in self.store.calls[calls_before:]]
        self.assertIn("read_summary", new_calls)
        self.assertTrue(
            set(new_calls) <= {
                "list_tasks", "read_summary", "load_task", "read_progress", "read_frozen_document"
            },
            f"发现链路出现非只读调用: {new_calls}",
        )
        self.assertEqual(self.store.summaries, before_summaries, "只读发现不得改写内存摘要/状态")
        self.assertEqual(self.instrument.calls, [])
        self.assertFalse(hasattr(self.discovery, "rename_task"))

    def test_rename_lock_order_non_reentrancy_and_delivery_matrix(self) -> None:
        from domain.resume.models import ResumeLifecycleState

        self.assertNotIn("run_deletions", inspect.signature(ResumeManagementService.__init__).parameters)
        self.assertFalse(hasattr(self.management, "run_deletions"))
        self.assertIn("MEASURING", ResumeManagementPort.rename_task.__doc__)
        self.assertIn("工程定案", ResumeManagementPort.rename_task.__doc__)
        self.assertIn("MEASURING", self.management.rename_task.__doc__)

        task = self.store.seed(RUN_ID, "cable_loss")
        sibling = self.store.seed(RUN_ID, "amplifier")
        self.ownership.events.clear()
        self.store.calls.clear()
        renamed = self.management.rename_task(
            RenameResumeTaskRequest(stage_task_id=task, new_name="测量中命名")
        )
        self.assertEqual(renamed.display_name, "测量中命名")
        self.assertEqual(
            self.ownership.events,
            [
                "session_enter:resume_rename",
                "storage_enter:resume_rename",
                "storage_exit:resume_rename",
                "session_exit:resume_rename",
            ],
        )
        self.assertEqual(
            [c for c in self.store.calls if c[0] == "update_display_name"],
            [("update_display_name", task)],
        )
        self.assertIsNone(self.store.summaries[sibling].display_name)
        # 命名不改尝试、不改状态为其它生命周期。
        self.assertEqual(self.store.attempts[task], [])
        self.assertIs(self.store.summaries[task].resume_state, ResumeLifecycleState.MEASURING)

        # 同线程已持管理守卫（FakeOwnership 非重入）拒绝且不进入存储锁。
        self.ownership.events.clear()
        with self.ownership.hold_session_guard(RUN_ID, operation="outer_guard"):
            self.ownership.events.clear()
            with self.assertRaises(RunRepositoryBusyError):
                self.management.rename_task(
                    RenameResumeTaskRequest(stage_task_id=task, new_name="嵌套拒绝")
                )
            self.assertEqual(self.ownership.events, [])
        self.assertEqual(self.store.summaries[task].display_name, "测量中命名")

        # 非 MEASURING 交付态矩阵经管理服务同样拒绝且 display_name 不变。
        for index, status in enumerate((
            TaskDeliveryStatus.PENDING_PUBLISH,
            TaskDeliveryStatus.PENDING_DELIVERY,
            TaskDeliveryStatus.DELIVERY_FAILED,
            TaskDeliveryStatus.REPAIRING,
            TaskDeliveryStatus.DELIVERED,
        )):
            with self.subTest(status=status.value):
                run_i = f"20261224T09{index:02d}00Z_delivery"
                sid = self.store.seed(run_i, "driver_mapping")
                self.store.summaries[sid] = replace(
                    self.store.summaries[sid], delivery_status=status
                )
                before_name = self.store.summaries[sid].display_name
                with self.assertRaises(ResumeStoreError):
                    self.management.rename_task(
                        RenameResumeTaskRequest(stage_task_id=sid, new_name="拒改")
                    )
                self.assertEqual(self.store.summaries[sid].display_name, before_name)

        self.assertEqual(self.instrument.calls, [])

    def test_p7_rename_pending_publish_rejected_through_management_service(self) -> None:
        """独审 P7_rename_pending_publish 固化：原样复现 P7 发布前步骤后改名必须拒绝。"""
        from application.dto.resume import DeliveryTransitionRequest

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name) / "runs"
        repo = RunRepository(root)
        layout, _ = repo.create_run({"c": 1}, run_id="20261224T110600Z_rename")
        store = SqliteResumeStore.for_production(layout.resume_store_path)
        sid = _create_task(store, "20261224T110600Z_rename", "cable_loss")
        # 完成整轮后推进到 PENDING_PUBLISH（与原独审 P7 步骤一致）。
        from tests.test_resume_store import _commit_full_grid, _full_facts

        grid = _grid(sid, "cable_loss")
        _commit_full_grid(store, sid, "cable_loss", grid)
        decision = store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=sid,
                expected_current=TaskDeliveryStatus.MEASURING,
                target=TaskDeliveryStatus.PENDING_PUBLISH,
                facts=_full_facts(),
            )
        )
        self.assertTrue(decision.allowed)
        mgmt = ResumeManagementService(
            store, ownership=ResumeSessionOwnership(root), storage_locks=repo
        )
        before_summary = store.read_summary(sid)
        with self.assertRaises(ResumeStoreError) as caught:
            mgmt.rename_task(
                RenameResumeTaskRequest(stage_task_id=sid, new_name="published-stage")
            )
        self.assertEqual(caught.exception.reason_code, "delivery_state_not_measuring")
        after_summary = store.read_summary(sid)
        self.assertIsNone(after_summary.display_name)
        self.assertEqual(after_summary.display_name, before_summary.display_name)
        self.assertIs(after_summary.delivery_status, TaskDeliveryStatus.PENDING_PUBLISH)
        self.assertEqual(after_summary.progress, before_summary.progress)
        self.assertIn("MEASURING", ResumeManagementService.rename_task.__doc__)
        self.assertIsNot(before_summary.resume_state, ResumeLifecycleState.DELETED)

    def test_real_lease_non_reentrant_and_other_thread_rename_rejected(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name) / "runs"
        repo = RunRepository(root)
        layout, _ = repo.create_run({"s14c": True}, run_id=RUN_ID)
        store = SqliteResumeStore(
            layout.resume_store_path, journal_mode="WAL", synchronous="FULL"
        )
        sid = _create_task(store, RUN_ID, "cable_loss")
        amp_sid = _create_task(store, RUN_ID, "amplifier")
        ownership = ResumeSessionOwnership(root)
        mgmt = ResumeManagementService(
            store, ownership=ownership, storage_locks=repo
        )
        inst = FakeInstrumentRecorder()

        # 当前线程持测量租约时 rename_task 拒绝且不进入存储锁、不改写 ACTIVE。
        with ownership.session(RUN_ID, store) as lease:
            active = lease.start_attempt(sid)
            with patch.object(
                store, "update_display_name", wraps=store.update_display_name
            ) as update_spy, patch.object(
                repo, "hold_storage_lock", wraps=repo.hold_storage_lock
            ) as lock_spy:
                with self.assertRaises(ResumeSessionBusyError):
                    mgmt.rename_task(
                        RenameResumeTaskRequest(stage_task_id=sid, new_name="租约内拒绝")
                    )
                update_spy.assert_not_called()
                lock_spy.assert_not_called()
            still_active = [a for a in store.load_task(sid).attempts if a.attempt_id == active.attempt_id]
            self.assertIs(still_active[0].outcome, AttemptOutcome.ACTIVE)
        self.assertIsNone(store.read_summary(sid).display_name)

        # 另一线程持会话锁时同样拒绝且不进入存储锁；释放后无活动会话时成功命名。
        held = threading.Event()
        release = threading.Event()

        def holder():
            with hold_session_lock(root, RUN_ID):
                held.set()
                release.wait(timeout=10.0)

        worker = threading.Thread(target=holder)
        worker.start()
        try:
            self.assertTrue(held.wait(timeout=5.0))
            with patch.object(
                repo, "hold_storage_lock", wraps=repo.hold_storage_lock
            ) as lock_spy:
                with self.assertRaises(RunRepositoryBusyError):
                    mgmt.rename_task(
                        RenameResumeTaskRequest(stage_task_id=sid, new_name="跨线程拒绝")
                    )
                lock_spy.assert_not_called()
        finally:
            release.set()
            worker.join(timeout=5.0)
        self.assertFalse(worker.is_alive())

        # 活动会话拒绝期间，只读发现照常可用且不推断 ACTIVE。
        listed = ResumeDiscoveryService(
            SqliteResumeStore(layout.resume_store_path, read_only=True, create_schema=False)
        ).list_incomplete_tasks()
        self.assertTrue(any(s.stage_task_id == sid for s in listed))

        ok = mgmt.rename_task(RenameResumeTaskRequest(stage_task_id=sid, new_name="释放后命名"))
        self.assertEqual(ok.display_name, "释放后命名")
        self.assertIsNone(store.read_summary(amp_sid).display_name)
        self.assertEqual(inst.calls, [])


if __name__ == "__main__":
    unittest.main()
