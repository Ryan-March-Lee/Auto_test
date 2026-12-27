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
    RunRepositoryError,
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
    if stage == "driver_mapping":
        return PlannedMeasurementGrid(
            stage_task_id=stage_task_id,
            stage=stage,
            frequencies=(1.0, 2.0),
            target_inputs_dbm=(-20.0, -10.0),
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
        self.points: dict[str, list[CommittedPoint]] = {}
        self.rounds: dict[str, list[ScanRound]] = {}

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
        self.points[identity.stage_task_id] = []
        self.rounds[identity.stage_task_id] = []
        self.frozen_documents.setdefault(
            (identity.stage_task_id, FrozenDocumentKind.CONFIG),
            _config_document(identity.stage_task_id),
        )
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
        docs = tuple(
            doc
            for key, doc in sorted(
                self.frozen_documents.items(), key=lambda item: item[0][1].value
            )
            if key[0] == stage_task_id
        )
        points = tuple(self.points.get(stage_task_id, ()))
        rounds = tuple(self.rounds.get(stage_task_id, ()))
        self.summaries[stage_task_id] = updated
        self.details[stage_task_id] = ResumeTaskDetail(
            summary=updated,
            frozen_documents=tuple(doc.reference for doc in docs),
            rounds=rounds,
            attempts=attempts,
            recoveries=tuple(self.recoveries.get(stage_task_id, ())),
            points=points,
        )

    def list_tasks(self):
        self.calls.append(("list_tasks", ""))
        return tuple(self.summaries.values())

    def read_summary(self, stage_task_id: str):
        self.calls.append(("read_summary", stage_task_id))
        summary = self.summaries.get(stage_task_id)
        if summary is None:
            raise ResumeStoreError(
                f"阶段任务不存在: {stage_task_id}",
                stage_task_id=stage_task_id,
                operation="read_summary",
                reason_code="stage_task_not_found",
            )
        return summary

    def load_task(self, stage_task_id: str):
        self.calls.append(("load_task", stage_task_id))
        detail = self.details.get(stage_task_id)
        if detail is None:
            raise ResumeStoreError(
                f"阶段任务不存在: {stage_task_id}",
                stage_task_id=stage_task_id,
                operation="load_task",
                reason_code="stage_task_not_found",
            )
        return detail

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
        for store_dict in (self.points, self.rounds):
            store_dict.pop(stage_task_id, None)
        for key in [k for k in self.frozen_documents if k[0] == stage_task_id]:
            self.frozen_documents.pop(key, None)
        return operation_id

    def commit_point(self, stage_task_id, point, *, markers, scan_round):
        self.calls.append(("commit_point", stage_task_id))
        points = self.points.setdefault(stage_task_id, [])
        item = CommittedPoint(
            point=point.point if hasattr(point, "point") else point,
            values=getattr(point, "values", {"reading_db": -2.5}),
            valid=True,
            complete=True,
        )
        if all(p.point != item.point for p in points):
            points.append(item)
        self.rounds[stage_task_id] = [scan_round] + [
            r for r in self.rounds.get(stage_task_id, ()) if r.scan_round != scan_round.scan_round
        ]
        summary = self.summaries[stage_task_id]
        from domain.resume.models import ProgressSnapshot, RecoveryPosition

        progress = ProgressSnapshot(
            stage_task_id=stage_task_id,
            scan_round=scan_round.scan_round,
            planned_points_total=max(summary.progress.planned_points_total, len(points)),
            committed_valid_points=len(points),
            markers=markers,
            last_committed=RecoveryPosition(
                stage_task_id=stage_task_id,
                scan_round=scan_round.scan_round,
                point=item.point,
                valid_points=len(points),
            ),
        )
        self.summaries[stage_task_id] = replace(summary, progress=progress)
        self._rebuild_detail(stage_task_id)
        from application.dto.resume import PointCommitResult

        return PointCommitResult(
            stage_task_id=stage_task_id,
            accepted=True,
            idempotent_duplicate=False,
            last_committed=progress.last_committed,
            progress=progress,
        )

    def create_task(self, request: CreateResumeTaskRequest):
        self.calls.append(("create_task", request.identity.stage_task_id))
        if request.identity.stage_task_id in self.tombstones:
            raise ResumeStoreError(
                "身份已墓碑化，拒绝复用",
                stage_task_id=request.identity.stage_task_id,
                reason_code="stage_task_id_retired",
            )
        if request.identity.stage_task_id in self.summaries:
            raise ResumeStoreError(
                "阶段任务已存在",
                stage_task_id=request.identity.stage_task_id,
                operation="create_task",
            )
        stage = request.identity.stage
        self.seed(request.identity.run_id, stage)
        self.summaries[request.identity.stage_task_id] = replace(
            self.summaries[request.identity.stage_task_id],
            created_at=request.created_at,
            delivery_status=TaskDeliveryStatus.MEASURING,
            resume_state=ResumeLifecycleState.MEASURING,
        )
        for doc in request.frozen_documents:
            self.frozen_documents[(doc.stage_task_id, doc.kind)] = doc
        self._rebuild_detail(request.identity.stage_task_id)
        return self.details[request.identity.stage_task_id]

    def read_progress(self, stage_task_id: str):
        self.calls.append(("read_progress", stage_task_id))
        return self.summaries[stage_task_id].progress

    def read_frozen_document(self, stage_task_id: str, kind: FrozenDocumentKind):
        self.calls.append(("read_frozen_document", stage_task_id))
        doc = self.frozen_documents.get((stage_task_id, kind))
        if doc is None:
            raise ResumeStoreError(
                "冻结正文不存在",
                stage_task_id=stage_task_id,
                operation="read_frozen_document",
                reason_code="stage_task_not_found",
            )
        return doc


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


class FakeManagementRunRepository:
    """S1.4d/S1.4e 内存 ``RunRepositoryPort`` 夹具：维护各容器快照/manifest 并落盘目录骨架。

    目录骨架建在注入的临时 ``root`` 下（默认 ``Path("memory-runs")`` 未传时不落盘），
    ``load_manifest``/``read_config``/``read_run_json`` 仍从内存字典返回，使
    ``discard_unstarted_run`` 与布局存在性预检可按真实路径语义执行。
    """

    def __init__(self, root: Path | None = None) -> None:
        self.root = Path(root) if root is not None else None
        self.layouts: dict[str, object] = {}
        self.manifests: dict[str, object] = {}
        self.configs: dict[str, dict] = {}
        self.hardware_configs: dict[str, dict] = {}
        self.layout_calls: list[str] = []
        self.manifest_calls: list[str] = []
        self.create_run_calls: list[str] = []
        self.discard_run_calls: list[str] = []
        self.write_json_calls: list[tuple[str, str]] = []
        self.faults: dict[str, list] = {}
        self.fault_tamper: dict[str, object] = {}

    def layout(self, run_id: str):
        self.layout_calls.append(run_id)
        if run_id in self.layouts:
            return self.layouts[run_id]
        base = self.root if self.root is not None else Path("memory-runs")
        run_dir = base / run_id
        return SimpleNamespace(
            run_id=run_id,
            run_directory=run_dir,
            config_path=run_dir / "config.json",
            manifest_path=run_dir / "manifest.json",
            resume_store_path=run_dir / "resume.sqlite3",
        )

    def _maybe_fault(self, stage_name: str, run_id: str) -> None:
        import copy

        queue = self.faults.get(stage_name)
        if not queue:
            return
        item = queue.pop(0)
        exc = item(run_id) if callable(item) and not isinstance(item, BaseException) else item
        if exc is not None:
            raise exc

    def _write_manifest_file(self, run_id: str) -> None:
        import json

        layout = self.layout(run_id)
        manifest = self.manifests[run_id]
        if Path(layout.run_directory).is_dir() and hasattr(manifest, "to_dict"):
            Path(layout.manifest_path).write_text(
                json.dumps(manifest.to_dict(), ensure_ascii=False), encoding="utf-8"
            )

    def seed_container(
        self,
        run_id: str,
        *,
        config_payload: dict | None = None,
        hardware_config: dict | None = None,
        created_at: str = CREATED_AT,
    ) -> None:
        """预置一个已存在容器（供原配置/硬件快照读取，不计入 create_run 调用）。"""
        import json

        from domain.run.models import FileReference, default_manifest

        layout = self.layout(run_id)
        self._ensure_real_container_dir(run_id)
        if config_payload is None:
            config_payload = _valid_snapshot_config_payload(run_id, created_at)
        self.configs[run_id] = copy_json(config_payload)
        self.hardware_configs[run_id] = copy_json(
            hardware_config if hardware_config is not None else _unit_hardware_config()
        )
        body = json.dumps(config_payload, ensure_ascii=False).encode("utf-8")
        config_ref = FileReference(
            path="config.json",
            sha256=hashlib.sha256(body).hexdigest(),
            size_bytes=len(body),
            created_at=created_at,
            description="运行配置快照",
        )
        self.manifests[run_id] = default_manifest(
            run_id, created_at=created_at, config=config_ref
        )
        self._write_manifest_file(run_id)

    def _ensure_real_container_dir(self, run_id: str) -> None:
        if self.root is None:
            return
        layout = self.layout(run_id)
        run_dir = Path(layout.run_directory)
        if run_dir.exists():
            return
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "inputs").mkdir(exist_ok=True)
        (run_dir / "results").mkdir(exist_ok=True)
        (run_dir / "artifacts").mkdir(exist_ok=True)

    def create_run(
        self,
        config,
        *,
        run_id=None,
        software_version=None,
        notes=None,
        product_name=None,
        now=None,
    ):
        from domain.run.models import FileReference, default_manifest, utc_now_iso

        import json

        run_id = run_id if run_id is not None else f"{CREATED_AT}_generated"
        self._maybe_fault("create_run", run_id)
        layout = self.layout(run_id)
        if run_id in self.manifests or Path(layout.run_directory).exists():
            raise FileExistsError(f"运行目录已存在: {run_id}")
        self.create_run_calls.append(run_id)
        self._ensure_real_container_dir(run_id)
        self.configs[run_id] = copy_json(config)
        created_at = utc_now_iso(now) if now is not None else CREATED_AT
        body = json.dumps(config, ensure_ascii=False).encode("utf-8")
        config_ref = FileReference(
            path="config.json",
            sha256=hashlib.sha256(body).hexdigest(),
            size_bytes=len(body),
            created_at=created_at,
            description="运行配置快照",
        )
        manifest = default_manifest(
            run_id, created_at=created_at, config=config_ref
        )
        if notes is not None or product_name is not None:
            manifest = replace(manifest, notes=notes, product_name=product_name)
        self.manifests[run_id] = manifest
        self._write_manifest_file(run_id)
        self._maybe_fault("after_create_run", run_id)
        return layout, manifest

    def read_config(self, run_id: str, *, verify: bool = True):
        self._maybe_fault("read_config", run_id)
        if run_id not in self.configs:
            raise FileNotFoundError(f"运行配置不存在: {run_id}")
        return copy_json(self.configs[run_id])

    def write_run_json(self, run_id: str, relative_path: str, payload, *, overwrite: bool = False):
        from domain.run.models import HARDWARE_CONFIG_INPUT_PATH

        self.write_json_calls.append((run_id, relative_path))
        self._maybe_fault("write_run_json", run_id)
        if run_id not in self.manifests:
            raise FileNotFoundError(f"运行不存在: {run_id}")
        if relative_path == HARDWARE_CONFIG_INPUT_PATH:
            self.hardware_configs[run_id] = copy_json(payload)
        layout = self.layout(run_id)
        target = Path(layout.run_directory) / relative_path
        if Path(layout.run_directory).is_dir():
            target.parent.mkdir(parents=True, exist_ok=True)
            import json

            target.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return relative_path

    def register_file(
        self, run_id: str, path: str, *, stage=None, description=None, now=None
    ):
        from domain.run.models import FileReference

        if run_id not in self.manifests:
            raise FileNotFoundError(f"运行不存在: {run_id}")
        ref = FileReference(
            path=str(path),
            sha256="b" * 64,
            size_bytes=2,
            created_at=utc_now_iso_for_test(now),
            stage=stage,
            description=description,
        )
        manifest = self.manifests[run_id]
        inputs = [r for r in manifest.inputs if r.path != ref.path] + [ref]
        self.manifests[run_id] = replace(manifest, inputs=tuple(inputs))
        self._write_manifest_file(run_id)
        self._maybe_fault("register_file", run_id)
        return ref

    def read_run_json(self, run_id: str, relative_path: str, *, verify: bool = True):
        from domain.run.models import HARDWARE_CONFIG_INPUT_PATH

        self._maybe_fault("read_run_json", run_id)
        if relative_path != HARDWARE_CONFIG_INPUT_PATH or run_id not in self.hardware_configs:
            raise FileNotFoundError(f"运行文件未登记: {run_id}/{relative_path}")
        return copy_json(self.hardware_configs[run_id])

    def run_exists(self, run_id: str) -> bool:
        return Path(self.layout(run_id).run_directory).is_dir() and run_id in self.manifests

    def load_manifest(self, run_id: str):
        self.manifest_calls.append(run_id)
        self._maybe_fault("load_manifest", run_id)
        if run_id in self.manifests:
            value = self.manifests[run_id]
            return value(run_id) if callable(value) else value
        from domain.run.models import default_manifest

        return default_manifest(run_id, created_at=CREATED_AT)

    def discard_run(self, run_id: str, *, expected_manifest=None) -> str:
        import shutil

        self.discard_run_calls.append(run_id)
        self._maybe_fault("discard_run", run_id)
        layout = self.layout(run_id)
        directory = Path(layout.run_directory)
        if not directory.is_dir():
            return layout.run_id
        latest = self.load_manifest(run_id)
        if latest.run_id != run_id:
            raise ValueError(f"运行目录 manifest 归属与 {run_id} 不一致")
        if expected_manifest is not None and expected_manifest != latest:
            raise ValueError(f"运行 {run_id} 删除基线已过期，拒绝撤销")
        from domain.run.models import RunStatus, StageStatus

        if latest.status is RunStatus.RUNNING:
            raise ValueError(f"运行 {run_id} 正在进行中，不能删除")
        shutil.rmtree(directory)
        self.manifests.pop(run_id, None)
        self.configs.pop(run_id, None)
        self.hardware_configs.pop(run_id, None)
        return layout.run_id


def utc_now_iso_for_test(now=None) -> str:
    from domain.run.models import utc_now_iso

    return utc_now_iso(now)


def copy_json(payload):
    import copy

    return copy.deepcopy(payload)


def _unit_run_configuration():
    from domain.configuration.document import RunConfiguration
    from domain.configuration.mapping import (
        InstrumentMapping,
        PowerSupplyMapping,
        RunResourceMapping,
    )
    from domain.configuration.plan import TestPlan

    plan = TestPlan(
        schema_version="1.2",
        frequencies=[2.2, 2.4],
        start_power=-10.0,
        stop_power=0.0,
        power_step=1.0,
        power_reference="dut_input",
        compression_point="5dB",
        attenuator_value=30.0,
        max_input_power=30.0,
        drain_channel={"supply_id": "PS", "channel": "CH1"},
        channel_settings=[
            {
                "supply_id": "PS",
                "channel": "CH1",
                "voltage": 2.0,
                "current": 1.0,
                "voltage_protection": None,
                "current_protection": None,
                "unit_voltage": "V",
                "unit_current": "A",
            }
        ],
        driver_enabled=False,
    )
    mapping = RunResourceMapping(
        schema_version="1.2",
        instruments={
            "signal_generator": InstrumentMapping("SG", "sim::sg"),
            "spectrum_analyzer": InstrumentMapping("SA", "sim::sa"),
        },
        power_supplies={
            "PS": PowerSupplyMapping(
                label="PS",
                model="PS",
                full_code="PS",
                device_key="sim:ps",
                visa_address="sim::ps",
            )
        },
        dut_power_plan={
            "power_sequence": [{"supply_id": "PS", "channel": "CH1"}],
            "inter_channel_delay_s": 0.0,
        },
        driver_power_plan={"power_sequence": [], "inter_channel_delay_s": 0.0},
    )
    return RunConfiguration(test_plan=plan, run_mapping=mapping)


def _unit_hardware_config() -> dict:
    return {
        "test_frequencies": [2.2, 2.4],
        "instruments": {"signal_generator": {"address": "sim::sg", "model": "SG"}},
    }


def _valid_snapshot_config_payload(run_id: str, created_at: str) -> dict:
    from application.run_service import configuration_snapshot

    return configuration_snapshot(
        _unit_run_configuration(), run_id=run_id, created_at=created_at
    )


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
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp_root = Path(temporary.name)
        self.run_repository = FakeManagementRunRepository(self.tmp_root / "runs")
        self.run_repository.seed_container(RUN_ID, created_at=CREATED_AT)
        self.restart_stores: dict[str, InMemoryResumeStore] = {}

        def _restart_factory(path: Path) -> InMemoryResumeStore:
            container_run_id = Path(path).parent.name
            store = InMemoryResumeStore()
            self.restart_stores[container_run_id] = store
            return store

        self.restart_store_factory = _restart_factory
        self.management = ResumeManagementService(
            self.store,
            ownership=self.ownership,
            storage_locks=self.storage_locks,
            run_repository=self.run_repository,
            resume_store_factory=lambda p: self.store,
            restart_store_factory=self.restart_store_factory,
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

    def test_restart_uses_new_container_store_not_self_store_and_create_run(self):
        from application.run_service import verify_stage_task_config_snapshot

        task_id = _create_task(self.store, RUN_ID, "cable_loss")
        _commit_point(self.store, task_id, 1.0)
        orig_summary_before = self.store.load_task(task_id)
        self.store.calls.clear()
        new_run = "20261224T091500Z_newcon1"
        self.run_repository.create_run_calls.clear()

        detail = self.management.restart_task(
            _restart_request(task_id, replacement_run_id=new_run)
        )

        new_sid = f"{new_run}:cable_loss"
        self.assertEqual(detail.summary.stage_task_id, new_sid)
        new_store = self.restart_stores[new_run]
        self.assertIsNot(new_store, self.store)
        self.assertEqual(set(new_store.summaries), {new_sid})
        self.assertEqual(detail.summary.progress.committed_valid_points, 0)
        self.assertEqual(detail.points, ())
        self.assertEqual(detail.attempts, ())
        self.assertEqual(detail.recoveries, ())
        self.assertIs(detail.summary.delivery_status, TaskDeliveryStatus.MEASURING)
        self.assertEqual(detail.summary.created_at, new_store.summaries[new_sid].created_at)
        self.assertNotEqual(new_store.summaries[new_sid].created_at, CREATED_AT)
        self.assertEqual(self.run_repository.create_run_calls, [new_run])
        self.assertEqual(self.store.load_task(task_id), orig_summary_before)
        self.assertNotIn(new_sid, self.store.summaries)
        self.assertNotIn(("create_task", new_sid), self.store.calls)
        verify_stage_task_config_snapshot(self.run_repository, new_store, new_sid)

        # 已持有其它容器非重入守卫时不额外嵌套冲突；新 run_id 守卫不嵌套存储锁自锁。
        with self.ownership.hold_session_guard(OTHER_RUN_ID, operation="outer_unit"):
            second_run = "20261224T091501Z_newcon2"
            second = self.management.restart_task(
                _restart_request(task_id, replacement_run_id=second_run)
            )
            self.assertEqual(second.summary.stage_task_id, f"{second_run}:cable_loss")
        self.assertEqual(self.ownership._guarded, set())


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
            run_repository=self.repo,
            resume_store_factory=lambda p: SqliteResumeStore(
                Path(p), journal_mode="WAL", synchronous="FULL", create_schema=False
            ),
            restart_store_factory=lambda p: SqliteResumeStore(
                Path(p), journal_mode="WAL", synchronous="FULL", create_schema=True
            ),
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
                                        storage_locks=sub_repo,
                                        run_repository=sub_repo,
                                        resume_store_factory=lambda p: SqliteResumeStore(
                                            Path(p),
                                            journal_mode="WAL",
                                            create_schema=False,
                                        ),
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


class ResumeManagementDeleteTaskS14dTests(unittest.TestCase):
    """S1.4d ①②④⑥ `ResumeManagementService.delete_task` 完整守卫矩阵、路由隔离与 AST/探针边界。"""

    def setUp(self):
        import ast  # noqa: F401
        import sqlite3  # noqa: F401

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.runs_root = self.base / "runs"
        self.repo = RunRepository(self.runs_root)
        self.ownership = ResumeSessionOwnership(self.runs_root)
        self.instrument = FakeInstrumentRecorder()

    def _create_named_container(self, run_id, stage="cable_loss", *, db_clock=CREATED_AT):
        layout, _manifest = self.repo.create_run(
            {"demo": True, "label": run_id}, run_id=run_id
        )
        store = SqliteResumeStore(
            layout.resume_store_path,
            journal_mode="WAL",
            synchronous="FULL",
            clock=lambda: db_clock,
        )
        sid = _create_task_with_clock(store, run_id, stage, db_clock)
        _commit_point(store, sid, 1.0)
        return run_id, layout, store, sid

    @staticmethod
    def _prod_factory(path):
        return SqliteResumeStore(
            Path(path),
            journal_mode="WAL",
            synchronous="FULL",
            create_schema=False,
        )

    def _management(self, default_store=None, *, run_repository=..., factory=..., ownership=None, storage_locks=...):
        if default_store is None:
            default_store = InMemoryResumeStore()
        return ResumeManagementService(
            default_store,
            ownership=ownership if ownership is not None else self.ownership,
            storage_locks=(self.repo if storage_locks is ... else storage_locks),
            run_repository=(self.repo if run_repository is ... else run_repository),
            resume_store_factory=(self._prod_factory if factory is ... else factory),
        )

    @staticmethod
    def _req(sid):
        return DeleteResumeTaskRequest(stage_task_id=sid)

    def _container_non_sqlite_files(self, layout):
        run_dir = Path(layout.run_directory)
        files = {}
        for path in sorted(run_dir.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(run_dir).as_posix()
            if rel in ("resume.sqlite3", "resume.sqlite3-wal", "resume.sqlite3-shm", "resume.sqlite3-journal"):
                continue
            files[rel] = path.read_bytes()
        # .run-control 下 sessions/*.lock 属于协调锁文件，单独排除时另行断言增量。
        return files

    def _control_events_and_claims(self, run_id):
        identity = run_lock_identity(self.runs_root, run_id)
        ctrl = identity.control_directory
        events = []
        if ctrl.exists():
            for p in sorted(ctrl.rglob("*.json")):
                events.append((p.relative_to(ctrl).as_posix(), p.read_bytes()))
        claim_dir = ctrl / "claims"
        claims = sorted(p.name for p in claim_dir.iterdir()) if claim_dir.exists() else []
        return events, claims

    def _assert_scene_unchanged(self, run_id, layout, before_manifest_sha, before_db_rows, before_files, before_ctrl):
        from domain.resume.models import TASK_SCOPED_TABLES

        manifest_path = Path(layout.manifest_path)
        after_manifest_sha = _sha256(manifest_path) if manifest_path.is_file() else None
        self.assertEqual(
            after_manifest_sha, before_manifest_sha, "manifest.json SHA-256 不得改变"
        )
        self.assertEqual(
            _s14d_db_logical_rows(layout.resume_store_path),
            before_db_rows,
            "SQLite 12 表/墓碑/resume_meta 逻辑快照不得改变",
        )
        self.assertEqual(
            self._container_non_sqlite_files(layout),
            before_files,
            "容器目录内非 SQLite 文件清单与字节 SHA-256 不得改变",
        )
        after_ctrl = self._control_events_and_claims(run_id)
        self.assertEqual(after_ctrl, before_ctrl, ".run-control 事件/认领不得新增或改写")
        self.assertEqual(self.instrument.calls, [])

    def _capture_scene(self, run_id, layout):
        manifest_path = Path(layout.manifest_path)
        return (
            _sha256(manifest_path) if manifest_path.is_file() else None,
            _s14d_db_logical_rows(layout.resume_store_path),
            self._container_non_sqlite_files(layout),
            self._control_events_and_claims(run_id),
        )

    def test_delivery_status_matrix_rejected_at_service_level_with_zero_change(self):
        # 每个交付态都覆盖 4 种未完成生命周期，PENDING_PUBLISH 额外覆盖 MEASUREMENT_COMPLETE 在 DB MEASURING 时被先拒。
        combos = []
        for delivery in (
            TaskDeliveryStatus.PENDING_PUBLISH,
            TaskDeliveryStatus.PENDING_DELIVERY,
            TaskDeliveryStatus.DELIVERY_FAILED,
            TaskDeliveryStatus.REPAIRING,
            TaskDeliveryStatus.DELIVERED,
        ):
            for lc in ("MEASURING", "STOPPED", "INTERRUPTED", "PROTECTION_BLOCKED"):
                combos.append((delivery, lc))

        mgmt = self._management(InMemoryResumeStore())
        for idx, (delivery, lc) in enumerate(combos):
            with self.subTest(delivery=delivery.value, lifecycle=lc):
                run_id, layout, store, sid = self._create_named_container(
                    f"20261224T092{idx:03d}Z_mat{idx}"
                )
                sibling = _create_task_with_clock(store, run_id, "amplifier", CREATED_AT)
                _commit_point(store, sibling, 1.0)
                if lc == "STOPPED":
                    _seed_stopped_or_interrupted(store, sid, stopped=True)
                elif lc == "INTERRUPTED":
                    _seed_stopped_or_interrupted(store, sid, stopped=False)
                elif lc == "PROTECTION_BLOCKED":
                    from domain.resume.models import ProtectionRecord

                    store.save_protection(
                        sid,
                        ProtectionRecord(
                            stage_task_id=sid,
                            triggered=True,
                            active=True,
                            operator_cleared=False,
                            trigger_reason="保护测试",
                            triggered_round=1,
                            triggered_point=_s14d_cable_point(sid, 1.0),
                        ),
                    )
                import sqlite3

                reason_field = (
                    "交付异常说明"
                    if delivery in (TaskDeliveryStatus.DELIVERY_FAILED, TaskDeliveryStatus.REPAIRING)
                    else None
                )
                conn = sqlite3.connect(str(layout.resume_store_path), isolation_level=None)
                try:
                    conn.execute("PRAGMA foreign_keys = ON")
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute(
                        "UPDATE stage_tasks SET delivery_status = ?, delivery_reason = ? WHERE stage_task_id = ?",
                        (delivery.value, reason_field, sid),
                    )
                    conn.execute("COMMIT")
                finally:
                    conn.close()

                summary = store.read_summary(sid)
                self.assertIs(summary.delivery_status, delivery)
                self.assertIs(summary.resume_state, ResumeLifecycleState[lc])
                scene = self._capture_scene(run_id, layout)
                with self.assertRaises(ResumeManagementError) as caught:
                    mgmt.delete_task(self._req(sid))
                self.assertEqual(caught.exception.reason_code, "delivery_state_not_measuring")
                self.assertTrue(caught.exception.reason_code)
                self._assert_scene_unchanged(run_id, layout, *scene)
                self.assertEqual(store.read_summary(sid).resume_state, ResumeLifecycleState[lc])

    def test_persisted_complete_and_completed_attempt_rejected_even_delivery_measuring(self):
        from application.dto.resume import CommittedPoint

        mgmt = self._management()
        # A. 无尝试但持久测量完成事实为真（完整提交 2 频点 × path1 且完成标记齐全）。
        run_id, layout, store, sid = self._create_named_container("20261224T093000Z_compA")
        import sqlite3 as _sq

        commit_round = ScanRound(
            stage_task_id=sid,
            scan_round=1,
            status=ScanRoundStatus.IN_PROGRESS,
            started_at=CREATED_AT,
        )
        for freq in (1.0, 2.0):
            store.commit_point(
                sid,
                CommittedPoint(
                    point=_s14d_cable_point(sid, freq),
                    values={"reading_db": -2.0},
                    valid=True,
                    complete=True,
                ),
                markers=CompletionMarkers(
                    stage_task_id=sid,
                    scan_round=1,
                    completed_paths=("path1",),
                    completed_path_frequencies=(("path1", 1.0), ("path1", 2.0)),
                ),
                scan_round=commit_round,
            )
        store.save_scan_round(
            sid,
            ScanRound(
                stage_task_id=sid,
                scan_round=1,
                status=ScanRoundStatus.COMPLETED,
                started_at=CREATED_AT,
                ended_at="2026-12-24T08:10:00Z",
            ),
        )
        raw_conn = _sq.connect(str(layout.resume_store_path))
        raw_conn.row_factory = _sq.Row
        try:
            self.assertTrue(store._persisted_measurement_complete(raw_conn, sid))
        finally:
            raw_conn.close()
        summary = store.read_summary(sid)
        self.assertIs(summary.delivery_status, TaskDeliveryStatus.MEASURING)
        self.assertIs(summary.resume_state, ResumeLifecycleState.MEASURING)
        scene = self._capture_scene(run_id, layout)
        with self.assertRaises(ResumeManagementError) as c1:
            mgmt.delete_task(self._req(sid))
        self.assertEqual(c1.exception.reason_code, "measurement_already_complete")
        self._assert_scene_unchanged(run_id, layout, *scene)

        # B. 最新尝试 outcome='completed'，delivery 仍 MEASURING。
        run2, layout2, store2, sid2 = self._create_named_container("20261224T093001Z_compB")
        store2.save_attempt(
            sid2,
            AttemptRecord(
                stage_task_id=sid2,
                attempt_id=1,
                started_at=CREATED_AT,
                ended_at="2026-12-24T09:35:00Z",
                outcome=AttemptOutcome.COMPLETED,
            ),
        )
        self.assertIs(store2.read_summary(sid2).delivery_status, TaskDeliveryStatus.MEASURING)
        self.assertIs(store2.read_summary(sid2).resume_state, ResumeLifecycleState.MEASUREMENT_COMPLETE)
        scene2 = self._capture_scene(run2, layout2)
        with self.assertRaises(ResumeManagementError) as c2:
            mgmt.delete_task(self._req(sid2))
        self.assertEqual(c2.exception.reason_code, "measurement_already_complete")
        self._assert_scene_unchanged(run2, layout2, *scene2)

        # C. 最新尝试为 STOPPED 但持久完成事实仍为真（生命周期 MEASURING/非测量完成亦不可绕）。
        # 构造持久点完成但无 completed 尝试且由保护触发令生命周期非 MEASUREMENT_COMPLETE 的独立冲突探针：
        # 使用 patch.object(store 工厂内实例, _persisted_measurement_complete) 验证独立检查。
        run3, layout3, store3, sid3 = self._create_named_container("20261224T093002Z_compC")

        def factory_with_persisted(path):
            target = self._prod_factory(path)
            orig_persist = target._persisted_measurement_complete
            target._persisted_measurement_complete = lambda conn, tid: True if tid == sid3 else orig_persist(conn, tid)
            return target

        mgmt_c = self._management(factory=factory_with_persisted)
        scene3 = self._capture_scene(run3, layout3)
        with self.assertRaises(ResumeManagementError) as c3:
            mgmt_c.delete_task(self._req(sid3))
        self.assertEqual(c3.exception.reason_code, "measurement_already_complete")
        self._assert_scene_unchanged(run3, layout3, *scene3)
        self.assertEqual(store3.read_summary(sid3).identity.stage_task_id, sid3)

    def test_publish_intents_pending_and_unresolved_rejected_at_service(self):
        import sqlite3

        columns = (
            "stage_task_id", "run_id", "measurement_type", "stage", "created_at",
            "schema_version", "formal_status", "operation_id", "status", "updated_at",
            "measurement_id", "result_path", "staging_path", "planned_sha256",
            "size_bytes", "source_rounds", "source_rounds_digest", "points_digest",
            "reason",
        )
        mgmt = self._management()
        for idx, (status, reason) in enumerate(
            [("pending", None), ("unresolved", "delivery_state_conflict")]
        ):
            with self.subTest(status=status):
                run_id, layout, store, sid = self._create_named_container(
                    f"20261224T093100Z_int{idx}"
                )
                operation_id = f"pi-op-{idx}"
                if status == "unresolved":
                    # 公开 store API 持久 unresolved intent（八列全 NULL + 非空 reason），
                    # 不携带 S4.1 定版 schema 已移除的旧 detection_entry/handling_step 列。
                    store.record_unresolved_publish_intent(
                        sid, reason=reason, operation_id=operation_id
                    )
                else:
                    # 目标刻意保持 MEASURING 未完成（无 intent 时本可删），公开 pending 准入
                    # 只收 PENDING_PUBLISH 完成任务，故此处按定版 19 列 schema 与公式直接落
                    # pending 行，隔离验证「任意状态 publish_intents 存在即拒删」。
                    row = _s41_pending_intent_row(
                        store.read_formal_publish_snapshot(sid)["task"],
                        operation_id,
                    )
                    col_sql = ", ".join(columns)
                    placeholders = ", ".join(f":{name}" for name in columns)
                    conn = sqlite3.connect(str(layout.resume_store_path), isolation_level=None)
                    try:
                        conn.execute("PRAGMA foreign_keys = ON")
                        conn.execute(
                            f"INSERT INTO publish_intents ({col_sql}) VALUES ({placeholders})",
                            row,
                        )
                    finally:
                        conn.close()
                intents = store.read_publish_intents(sid)
                self.assertEqual(len(intents), 1)
                self.assertEqual(intents[0]["stage_task_id"], sid)
                self.assertEqual(intents[0]["operation_id"], operation_id)
                self.assertEqual(intents[0]["status"], status)
                self.assertEqual(intents[0]["reason"], reason)
                if status == "unresolved":
                    self.assertIsNone(intents[0]["measurement_id"])
                else:
                    self.assertIsNotNone(intents[0]["measurement_id"])
                self.assertIs(
                    store.read_summary(sid).delivery_status,
                    TaskDeliveryStatus.MEASURING,
                )
                scene = self._capture_scene(run_id, layout)
                with self.assertRaises(ResumeManagementError) as caught:
                    mgmt.delete_task(self._req(sid))
                self.assertEqual(caught.exception.reason_code, "publish_intent_exists")
                self.assertTrue(caught.exception.reason_code)
                self._assert_scene_unchanged(run_id, layout, *scene)

    def test_active_attempt_not_rewritten_then_independent_lease_reconciles_then_delete_succeeds(self):
        run_id, layout, store, sid = self._create_named_container("20261224T093200Z_act01")
        _seed_active(store, sid)
        mgmt = self._management(InMemoryResumeStore())
        before_attempts = store.load_task(sid).attempts
        scene = self._capture_scene(run_id, layout)
        with self.assertRaises(ResumeManagementError) as caught:
            mgmt.delete_task(self._req(sid))
        self.assertEqual(caught.exception.reason_code, "active_attempt_unresolved")
        self.assertTrue(caught.exception.reason_code)
        self._assert_scene_unchanged(run_id, layout, *scene)
        after_attempts = store.load_task(sid).attempts
        self.assertEqual(after_attempts, before_attempts)
        self.assertIs(after_attempts[0].outcome, AttemptOutcome.ACTIVE)
        self.assertIsNone(after_attempts[0].ended_at)

        # 另起合法持有者租约由凭证独立重整 ACTIVE -> INTERRUPTED，退出释放会话锁后再删成功。
        with self.ownership.session(run_id, store) as lease:
            self.assertEqual(len(lease.reconciled_attempts), 1)
            self.assertIs(lease.reconciled_attempts[0].outcome, AttemptOutcome.INTERRUPTED)
        self.assertIs(
            store.load_task(sid).attempts[0].outcome, AttemptOutcome.INTERRUPTED
        )
        self.assertEqual(_row_count_for_sid(layout, "stage_tasks", sid), 1)
        self.assertIsNone(mgmt.delete_task(self._req(sid)))
        self.assertEqual(_row_count_for_sid(layout, "stage_tasks", sid), 0)
        self.assertEqual(_tombstone_count_for_sid(layout, sid), 1)
        self.assertFalse(_row_exists(store, sid))
        import sqlite3

        conn = sqlite3.connect(str(layout.resume_store_path))
        try:
            self.assertIsNone(
                conn.execute("SELECT 1 FROM stage_tasks WHERE stage_task_id = ?", (sid,)).fetchone()
            )
            tomb = conn.execute(
                "SELECT reason_code, original_created_at FROM retired_stage_task_ids WHERE stage_task_id = ?",
                (sid,),
            ).fetchone()
            self.assertIsNotNone(tomb)
            self.assertEqual(tomb[0], "stage_task_delete")
            self.assertEqual(tomb[1], CREATED_AT)
        finally:
            conn.close()

    def test_manifest_formal_result_and_artifact_registration_guards(self):
        import json

        from domain.run.models import (
            ArtifactKind,
            ArtifactStatus,
            ArtifactRecord,
            FileReference,
        )

        mgmt = self._management()

        # 1) register_file(..., stage=stage) 在 results/ 下登记输出引用（阶段未 COMPLETED）。
        run1, layout1, store1, sid1 = self._create_named_container("20261224T093300Z_reg1")
        result_rel = "results/cable_loss_partial_manual.json"
        self.repo.write_run_json(run1, result_rel, {"partial": True})
        ref = self.repo.register_file(run1, result_rel, stage="cable_loss")
        self.assertEqual(ref.stage, "cable_loss")
        self.assertEqual(self.repo.load_manifest(run1).stages["cable_loss"].status.value, "pending")
        scene1 = self._capture_scene(run1, layout1)
        with self.assertRaises(ResumeManagementError) as e1:
            mgmt.delete_task(self._req(sid1))
        self.assertEqual(e1.exception.reason_code, "formal_result_registered")
        self._assert_scene_unchanged(run1, layout1, *scene1)

        # 2) commit_stage_files 完成 amplifier 阶段 → stage_record COMPLETED + result 已登记。
        run2, layout2, store2, sid2_amp = self._create_named_container(
            "20261224T093301Z_reg2", stage="amplifier"
        )
        self.repo.commit_stage_files(
            run2,
            "amplifier",
            {"results/amplifier_measurement.json": {"ok": True}},
            result_path="results/amplifier_measurement.json",
        )
        manifest2 = self.repo.load_manifest(run2)
        self.assertEqual(manifest2.stages["amplifier"].status.value, "completed")
        scene2 = self._capture_scene(run2, layout2)
        with self.assertRaises(ResumeManagementError) as e2:
            mgmt.delete_task(self._req(sid2_amp))
        self.assertEqual(e2.exception.reason_code, "formal_result_registered")
        self._assert_scene_unchanged(run2, layout2, *scene2)

        # 3) ArtifactRecord.source_result 指向上述目标结果路径（DB 仍 MEASURING 冲突夹具）。
        # 若 DB 阶段已完成则由原语 measurement/delivery 守卫也会拒，这里要求命中 manifest 正式归属守卫：
        # 使用真实 load_manifest 读取后替换 artifacts 元组的端口包装器注入（不改 manifest.json 磁盘文件）。
        run3, layout3, store3, sid3 = self._create_named_container("20261224T093302Z_reg3")
        result_rel3 = "results/driver_mapping_manual.json"
        self.repo.write_run_json(run3, result_rel3, {"loss": -1.0})
        self.repo.register_file(run3, result_rel3, stage="cable_loss")
        art_rec = ArtifactRecord(
            kind=ArtifactKind.CSV,
            status=ArtifactStatus.COMPLETED,
            path="artifacts/cable_loss/data.csv",
            source_result=result_rel3,
            created_at=CREATED_AT,
            sha256="a" * 64,
            size_bytes=10,
        )
        real_load = self.repo.load_manifest

        class _ArtifactManifestRepo:
            def layout(self, rid):
                return real_repo.layout(rid)

            def load_manifest(self, rid):
                m = real_load(rid)
                from dataclasses import replace as _replace

                return _replace(m, artifacts=(*m.artifacts, art_rec))

        real_repo = self.repo
        mgmt_art = self._management(run_repository=_ArtifactManifestRepo())
        scene3 = self._capture_scene(run3, layout3)
        with self.assertRaises(ResumeManagementError) as e3:
            mgmt_art.delete_task(self._req(sid3))
        self.assertEqual(e3.exception.reason_code, "formal_result_registered")
        self._assert_scene_unchanged(run3, layout3, *scene3)

        # 3b) source_result 精确指向 manifest 中 ref.stage==stage 的 owned_result_paths（无 stage 引用时不命中普通文件）。
        # 3c) 独立命中 source_result in owned_result_paths 分支：构造端口返回的 stage_record.result
        # 非空但 status 非 COMPLETED 的归属不一致 manifest（不经 ref.stage / COMPLETED 前置分支），
        # 并用 store spy 证明 guard 在调用 retire_unfinished_task 前即拦截。
        run4, layout4, store4, sid4 = self._create_named_container("20261224T093303Z_reg4")
        target_result = "results/cable_loss_conflict.json"
        fake_manifest = SimpleNamespace(
            run_id=run4,
            stages={
                "cable_loss": SimpleNamespace(
                    status=__import__("domain.run.models", fromlist=["StageStatus"]).StageStatus.RUNNING,
                    result=target_result,
                )
            },
            outputs=(),
            artifacts=(
                SimpleNamespace(source_result=target_result),
            ),
        )
        real_layout = self.repo.layout

        class _ConflictManifestRepo:
            def layout(self, rid):
                return real_layout(rid)

            def load_manifest(self, rid):
                return fake_manifest

        target4 = self._prod_factory(layout4.resume_store_path)
        store4_spy_retire = patch.object(
            target4, "retire_unfinished_task", wraps=target4.retire_unfinished_task
        )
        mgmt_conf = self._management(
            run_repository=_ConflictManifestRepo(),
            factory=lambda p: target4,
        )
        scene4 = self._capture_scene(run4, layout4)
        with store4_spy_retire as retire_spy:
            with self.assertRaises(ResumeManagementError) as e4:
                mgmt_conf.delete_task(self._req(sid4))
            self.assertEqual(e4.exception.reason_code, "formal_result_registered")
            self.assertEqual(retire_spy.call_count, 0)
        self._assert_scene_unchanged(run4, layout4, *scene4)
        self.assertEqual(store4.read_summary(sid4).identity.stage_task_id, sid4)

    def test_ordinary_file_with_none_stage_does_not_block_positive_delete(self):
        run_id, layout, store, sid = self._create_named_container("20261224T093400Z_plain")
        self.repo.write_run_json(run_id, "results/notes.json", {"hello": "world"})
        self.repo.register_file(run_id, "results/notes.json", stage=None)
        # 同时放入 artifact/CSV/报告文件与校准源文件。
        csv_path = Path(layout.run_directory) / "artifacts" / "report.csv"
        csv_path.parent.mkdir(parents=True, exist_ok=True)
        csv_path.write_bytes(b"a,b\n1,2\n")
        report_path = Path(layout.run_directory) / "artifacts" / "report.html"
        report_path.write_bytes(b"<html>report</html>")
        calib_path = Path(layout.run_directory) / "inputs" / "cable_cal_source.json"
        calib_path.write_text('{"cal": 1}', encoding="utf-8")

        manifest_sha = _sha256(Path(layout.manifest_path))
        file_hashes_before = {
            str(p): _sha256(p) for p in (csv_path, report_path, calib_path)
        }
        sibling = _create_task_with_clock(store, run_id, "amplifier", CREATED_AT)
        _commit_point(store, sibling, 1.0)
        sibling_snapshot = store.load_task(sibling)
        sibling_cal_sha = _sha256_from_doc(store.read_frozen_document(sibling, FrozenDocumentKind.CONFIG))

        mgmt = self._management(InMemoryResumeStore())
        self.assertIsNone(mgmt.delete_task(self._req(sid)))
        self.assertEqual(_sha256(Path(layout.manifest_path)), manifest_sha)
        for name, digest in file_hashes_before.items():
            self.assertEqual(_sha256(Path(name)), digest)
        self.assertTrue(Path(layout.run_directory).is_dir())
        self.assertTrue(Path(layout.resume_store_path).is_file())
        self.assertEqual(store.load_task(sibling), sibling_snapshot)
        self.assertIs(
            store.read_summary(sibling).delivery_status, TaskDeliveryStatus.MEASURING
        )
        self.assertEqual(
            _sha256_from_doc(store.read_frozen_document(sibling, FrozenDocumentKind.CONFIG)),
            sibling_cal_sha,
        )

    def test_ownership_unknown_manifest_mismatch_missing_corrupt_layout_escape(self):
        mgmt = self._management()

        # manifest.run_id 不符
        run1, layout1, store1, sid1 = self._create_named_container("20261224T093500Z_mis1")
        bad_layout = SimpleNamespace(
            run_id=run1,
            run_directory=Path(layout1.run_directory),
            config_path=Path(layout1.config_path),
            resume_store_path=Path(layout1.resume_store_path),
        )

        class _MismatchRepo:
            def __init__(self, inner):
                self.inner = inner

            def layout(self, rid):
                return self.inner.layout(rid)

            def load_manifest(self, rid):
                from dataclasses import replace as _replace

                return _replace(self.inner.load_manifest(rid), run_id="20261224T099999Z_wrongid")

        scene1 = self._capture_scene(run1, layout1)
        with self.assertRaises(ResumeManagementError) as e1:
            self._management(run_repository=_MismatchRepo(self.repo)).delete_task(self._req(sid1))
        self.assertEqual(e1.exception.reason_code, "stage_ownership_unknown")
        self._assert_scene_unchanged(run1, layout1, *scene1)

        # manifest 缺失/不可解析 → stage_ownership_unknown 且现场不变（先移走 manifest 再恢复比较场景）
        manifest_path = Path(layout1.manifest_path)
        original_bytes = manifest_path.read_bytes()
        try:
            manifest_path.unlink()
            before_missing = self._capture_scene(run1, layout1)
            with self.assertRaises(ResumeManagementError) as e_missing:
                mgmt.delete_task(self._req(sid1))
            self.assertEqual(e_missing.exception.reason_code, "stage_ownership_unknown")
            self._assert_scene_unchanged(run1, layout1, *before_missing)

            manifest_path.write_bytes(b"{not-valid-json")
            before_corrupt = self._capture_scene(run1, layout1)
            with self.assertRaises(ResumeManagementError) as e_corrupt:
                mgmt.delete_task(self._req(sid1))
            self.assertEqual(e_corrupt.exception.reason_code, "stage_ownership_unknown")
            self._assert_scene_unchanged(run1, layout1, *before_corrupt)
        finally:
            manifest_path.write_bytes(original_bytes)
        self.assertIsNotNone(store1.read_summary(sid1))

        # layout.resume_store_path 越界 / 软链逃逸 / layout.run_id 不符 → stage_task_container_mismatch
        outside_db = self.base / "outside.sqlite3"
        outside_db.write_bytes(Path(layout1.resume_store_path).read_bytes())
        outside_before = outside_db.read_bytes()
        for label, override in (
            ("outside_dir", Path(layout1.run_directory).parent / "escape.sqlite3"),
            ("sub_directory", Path(layout1.run_directory) / "sub" / "resume.sqlite3"),
            ("external_abs", outside_db),
        ):
            with self.subTest(label=label):
                fake_layout = SimpleNamespace(
                    run_id=run1,
                    run_directory=Path(layout1.run_directory),
                    config_path=Path(layout1.config_path),
                    resume_store_path=override,
                )

                class _LayoutRepo:
                    def layout(self, rid):
                        return fake_layout

                    def load_manifest(self, rid):
                        return self_repo.load_manifest(rid)

                self_repo = self.repo
                scene = self._capture_scene(run1, layout1)
                with self.assertRaises(ResumeManagementError) as esc:
                    self._management(run_repository=_LayoutRepo()).delete_task(self._req(sid1))
                self.assertEqual(esc.exception.reason_code, "stage_task_container_mismatch")
                self._assert_scene_unchanged(run1, layout1, *scene)
                if override != outside_db:
                    self.assertFalse(override.exists(), f"越界路径不得被创建: {override}")

        self.assertEqual(outside_db.read_bytes(), outside_before)

        # 符号链接逃逸（平台支持时验证；不支持时用符号链接文件路径直接作为 resume_store_path 亦已覆盖解析后越界）。
        link_run, link_layout, _s4, sid_link = self._create_named_container("20261224T093501Z_link")
        ext_target = self.base / "external_link_target.sqlite3"
        ext_target.write_bytes(Path(link_layout.resume_store_path).read_bytes())
        ext_before = ext_target.read_bytes()
        link_path = Path(link_layout.resume_store_path)
        link_created = False
        try:
            link_path.unlink()
            link_path.symlink_to(ext_target)
            link_created = True
        except OSError:
            # 若无法建立符号链接则恢复目标文件，保持后续断言一致执行。
            link_path.write_bytes(ext_before)
        if link_created:
            manifest_sha_link = _sha256(Path(link_layout.manifest_path))
            files_before_link = self._container_non_sqlite_files(link_layout)
            ctrl_before_link = self._control_events_and_claims(link_run)
            with self.assertRaises(ResumeManagementError) as l_err:
                mgmt.delete_task(self._req(sid_link))
            self.assertEqual(l_err.exception.reason_code, "stage_task_container_mismatch")
            self.assertEqual(ext_target.read_bytes(), ext_before)
            self.assertEqual(_sha256(Path(link_layout.manifest_path)), manifest_sha_link)
            self.assertEqual(self._container_non_sqlite_files(link_layout), files_before_link)
            self.assertEqual(self._control_events_and_claims(link_run), ctrl_before_link)
        else:
            # 使用虚拟路径名通过 symlink 指向外部目录内文件的方式不可用时，再测一个目录符号链接形式：
            # 用 resume_path.parent != run_directory 拒绝 `sub/..` 规范化边界（解析后相等但未解析不等）。
            dotdot_layout = SimpleNamespace(
                run_id=link_run,
                run_directory=Path(link_layout.run_directory),
                config_path=Path(link_layout.config_path),
                resume_store_path=Path(link_layout.run_directory) / "sub" / ".." / "resume.sqlite3",
            )

            class _DotDotRepo:
                def layout(self, rid):
                    return dotdot_layout

                def load_manifest(self, rid):
                    return real_repo.load_manifest(rid)

            real_repo = self.repo
            with self.assertRaises(ResumeManagementError) as dd_err:
                self._management(run_repository=_DotDotRepo()).delete_task(self._req(sid_link))
            self.assertEqual(dd_err.exception.reason_code, "stage_task_container_mismatch")

        # layout.run_id 不符
        bad_id_layout = SimpleNamespace(
            run_id="20261224T099999Z_other",
            run_directory=Path(link_layout.run_directory),
            config_path=Path(link_layout.config_path),
            resume_store_path=Path(link_layout.run_directory) / "resume.sqlite3",
        )
        class _BadIdRepo:
            def layout(self, rid):
                return bad_id_layout

            def load_manifest(self, rid):
                return real_repo.load_manifest(rid)

        real_repo = self.repo
        with self.assertRaises(ResumeManagementError) as id_err:
            self._management(run_repository=_BadIdRepo()).delete_task(self._req(sid_link))
        self.assertEqual(id_err.exception.reason_code, "stage_task_container_mismatch")

    def test_missing_db_corrupt_header_truncated_and_integrity_failures_rejected(self):
        import sqlite3

        mgmt = self._management()

        # 1) 目标库不存在（create_schema=False 工厂）→ stage_task_not_found / 非空原因码且不建库文件
        run1, layout1, store1, sid1 = self._create_named_container("20261224T093600Z_nodb")
        db1 = Path(layout1.resume_store_path)
        conn1 = sqlite3.connect(str(db1))
        conn1.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn1.close()
        saved_bytes = db1.read_bytes()
        db1.unlink()
        for suffix in ("-wal", "-shm"):
            Path(f"{db1}{suffix}").unlink(missing_ok=True)
        scene1 = self._capture_scene(run1, layout1)
        with self.assertRaises(ResumeManagementError) as nf_err:
            mgmt.delete_task(self._req(sid1))
        self.assertIsInstance(nf_err.exception, ResumeManagementError)
        self.assertTrue(nf_err.exception.reason_code)
        self.assertEqual(nf_err.exception.reason_code, "store_not_found")
        self.assertFalse(db1.exists(), "目标库不存在时绝不允许创建空库")
        self._assert_scene_unchanged(run1, layout1, *scene1)
        db1.write_bytes(saved_bytes)

        # 2) 坏头（非 SQLite 字节）→ 非空 reason_code，文件字节不变
        run2, layout2, store2, sid2 = self._create_named_container("20261224T093601Z_bad1")
        db2 = Path(layout2.resume_store_path)
        c2 = sqlite3.connect(str(db2))
        c2.execute("PRAGMA journal_mode = DELETE")
        c2.close()
        db2.write_bytes(b"THIS IS NOT A SQLITE DATABASE HEADER AT ALL........" * 4)
        before_bad = self._capture_scene(run2, layout2)
        raw_db_before = db2.read_bytes()
        with self.assertRaises(ResumeManagementError) as bad_err:
            mgmt.delete_task(self._req(sid2))
        self.assertTrue(bad_err.exception.reason_code)
        self.assertEqual(db2.read_bytes(), raw_db_before)
        self._assert_scene_unchanged(run2, layout2, *before_bad)

        # 3) 截断库（保留前 512 字节 SQLite 头）→ ResumeManagementError 非空 reason_code，文件字节不变
        run3, layout3, store3, sid3 = self._create_named_container("20261224T093602Z_trunc")
        db3 = Path(layout3.resume_store_path)
        c3 = sqlite3.connect(str(db3))
        c3.execute("PRAGMA journal_mode = DELETE")
        c3.close()
        full = db3.read_bytes()
        db3.write_bytes(full[:512])
        before_trunc = self._capture_scene(run3, layout3)
        raw_trunc_before = db3.read_bytes()
        with self.assertRaises(ResumeManagementError) as t_err:
            mgmt.delete_task(self._req(sid3))
        self.assertTrue(t_err.exception.reason_code)
        self.assertEqual(db3.read_bytes(), raw_trunc_before)
        self._assert_scene_unchanged(run3, layout3, *before_trunc)

        # 4) 注入 _ensure_integrity 抛 ResumeStoreError / sqlite3.DatabaseError → ResumeManagementError 非空 reason_code
        run4, layout4, store4, sid4 = self._create_named_container("20261224T093603Z_intg")
        for exc in (
            ResumeStoreError("injected read failure", reason_code="injected_read"),
            sqlite3.DatabaseError("injected database error"),
            ResumeStoreError("injected corrupt", reason_code="store_corrupt"),
        ):
            with self.subTest(exc=type(exc).__name__):

                def factory_fail_integrity(path, exc=exc):
                    target = self._prod_factory(path)

                    def broken_integrity(*args, **kwargs):
                        raise exc

                    target._ensure_integrity = broken_integrity
                    return target

                scene4 = self._capture_scene(run4, layout4)
                with self.assertRaises(ResumeManagementError) as ie:
                    self._management(factory=factory_fail_integrity).delete_task(self._req(sid4))
                self.assertTrue(ie.exception.reason_code)
                self._assert_scene_unchanged(run4, layout4, *scene4)
                self.assertEqual(store4.read_summary(sid4).identity.stage_task_id, sid4)

    def test_close_sqlite_errors_and_custom_exceptions_never_override_result_or_main_error(self):
        """CE3/CE4：close() 抛 OperationalError/DatabaseError/普通 Exception 不覆盖主结果或主异常。"""
        import sqlite3

        class _CloseExcStore:
            def __init__(self, inner, close_exc):
                self._inner = inner
                self._close_exc = close_exc
                self.close_calls = 0

            def retire_unfinished_task(self, stage_task_id, *, reason_code="unfinished_stage_retired"):
                return self._inner.retire_unfinished_task(stage_task_id, reason_code=reason_code)

            def close(self):
                self.close_calls += 1
                if self._close_exc is not None:
                    raise self._close_exc

        # CE4：无业务异常传播，close 抛 sqlite3.Error / 普通 Exception → 仍返回 None，提交与墓碑保留。
        close_errors = [
            sqlite3.OperationalError("close sqlite operational failure"),
            sqlite3.DatabaseError("close sqlite database failure"),
            Exception("close generic ordinary failure"),
        ]
        for idx, close_exc in enumerate(close_errors):
            with self.subTest(path="success", exc=type(close_exc).__name__):
                run_id, layout, store, sid = self._create_named_container(
                    f"20261224T0941{idx:02d}Z_ce4ok"
                )
                wrapper = _CloseExcStore(self._prod_factory(layout.resume_store_path), close_exc)
                mgmt = self._management(InMemoryResumeStore(), factory=lambda p, w=wrapper: w)
                result = mgmt.delete_task(self._req(sid))
                self.assertIsNone(result)
                self.assertEqual(wrapper.close_calls, 1)
                self.assertFalse(_row_exists(store, sid))
                self.assertEqual(_row_count_for_sid(layout, "stage_tasks", sid), 0)
                self.assertEqual(_tombstone_count_for_sid(layout, sid), 1)

        # CE3：已有 active_attempt_unresolved 主异常传播，close 抛错只 add_note，不替换异常对象。
        for idx, close_exc in enumerate(close_errors):
            with self.subTest(path="failure", exc=type(close_exc).__name__):
                run_id, layout, store, sid = self._create_named_container(
                    f"20261224T0942{idx:02d}Z_ce3er"
                )
                _seed_active(store, sid)
                scene = self._capture_scene(run_id, layout)
                captured_primary = {}

                def factory(path, close_exc=close_exc):
                    inner = self._prod_factory(path)
                    wrapper = _CloseExcStore(inner, close_exc)
                    orig_retire = inner.retire_unfinished_task

                    def tracked_retire(stage_task_id, *, reason_code="unfinished_stage_retired"):
                        try:
                            return orig_retire(stage_task_id, reason_code=reason_code)
                        except Exception as primary:
                            captured_primary["exc"] = primary
                            raise

                    wrapper.retire_unfinished_task = tracked_retire
                    holder["wrapper"] = wrapper
                    return wrapper

                holder = {}
                mgmt = self._management(InMemoryResumeStore(), factory=factory)
                try:
                    mgmt.delete_task(self._req(sid))
                except ResumeManagementError as raised:
                    main_error = raised
                else:
                    self.fail("active_attempt_unresolved 主异常必须抛出")

                self.assertEqual(main_error.reason_code, "active_attempt_unresolved")
                # 主异常对象未被替换（__notes__ 附加在传播同一对象上，close 调用次数为 1）。
                self.assertEqual(holder["wrapper"].close_calls, 1)
                notes = getattr(main_error, "__notes__", [])
                self.assertTrue(
                    any("关闭目标 store" in note for note in notes),
                    f"传播中的主异常应通过 add_note 记录 close 异常诊断，实际 notes={notes!r}",
                )
                self.assertIn(str(close_exc), " ".join(notes))
                self.assertEqual(captured_primary.get("exc").reason_code, "active_attempt_unresolved")
                self._assert_scene_unchanged(run_id, layout, *scene)

    def test_close_base_exception_is_not_swallowed(self):
        """B3 边界：close() 抛 BaseException（如 KeyboardInterrupt 子类）绝不被吞。"""

        class _CustomBaseExit(BaseException):
            pass

        class _BaseExitCloseStore:
            def __init__(self, inner):
                self._inner = inner
                self.close_calls = 0

            def retire_unfinished_task(self, stage_task_id, *, reason_code="unfinished_stage_retired"):
                return self._inner.retire_unfinished_task(stage_task_id, reason_code=reason_code)

            def close(self):
                self.close_calls += 1
                raise _CustomBaseExit("base exception from close")

        run_id, layout, store, sid = self._create_named_container("20261224T094399Z_bexit")
        holder = {}

        def factory(path):
            w = _BaseExitCloseStore(self._prod_factory(path))
            holder["w"] = w
            return w

        mgmt = self._management(InMemoryResumeStore(), factory=factory)
        with self.assertRaises(_CustomBaseExit):
            mgmt.delete_task(self._req(sid))
        self.assertEqual(holder["w"].close_calls, 1)

    def test_ce1_factory_exceptions_map_to_resume_management_error_and_keep_scene(self):
        """CE1：factory 抛 OperationalError/DatabaseError/自定义 Exception 一律转 ResumeManagementError。"""
        import sqlite3

        class CustomFactoryBoom(Exception):
            pass

        class ReasonTaggedBoom(Exception):
            reason_code = "injected_factory_reason"

        def make_raising_factory(exc):
            def factory(path):
                raise exc

            return factory

        cases = [
            ("op", "operational", sqlite3.OperationalError("factory sqlite busy/open failure"), "stage_store_unavailable"),
            ("db", "database_error", sqlite3.DatabaseError("factory sqlite database error"), "stage_store_unavailable"),
            ("cx", "custom_exception", CustomFactoryBoom("factory custom failure"), "stage_store_unavailable"),
            ("fnf", "file_not_found", FileNotFoundError("target db missing"), "stage_task_not_found"),
            ("rc", "with_reason_code", ReasonTaggedBoom("tagged failure"), "injected_factory_reason"),
        ]
        for tag, label, exc, expected_reason in cases:
            with self.subTest(case=label):
                run_id, layout, store, sid = self._create_named_container(
                    f"20261224T0950{len(tag):02d}Z_ce1{tag}"
                )
                scene = self._capture_scene(run_id, layout)
                mgmt = self._management(InMemoryResumeStore(), factory=make_raising_factory(exc))
                with self.assertRaises(ResumeManagementError) as caught:
                    mgmt.delete_task(self._req(sid))
                self.assertEqual(caught.exception.reason_code, expected_reason)
                self.assertTrue(caught.exception.reason_code)
                self.assertIs(caught.exception.__cause__, exc)
                self._assert_scene_unchanged(run_id, layout, *scene)

        # ResumeManagementError 原样重抛：保留原对象与原因码。
        original_mgmt_err = ResumeManagementError("already mapped", reason_code="already_mapped_reason")
        run_id, layout, store, sid = self._create_named_container("20261224T094699Z_ce1pass")
        scene = self._capture_scene(run_id, layout)
        mgmt = self._management(InMemoryResumeStore(), factory=make_raising_factory(original_mgmt_err))
        try:
            mgmt.delete_task(self._req(sid))
        except ResumeManagementError as raised:
            self.assertIs(raised, original_mgmt_err)
        else:
            self.fail("ResumeManagementError 应原样重抛")
        self._assert_scene_unchanged(run_id, layout, *scene)

    def test_p2b_and_domain_corrupt_json_service_rejected_with_zero_scene_change(self):
        """P2b/Item4 服务层：域损坏 JSON 抛 ResumeManagementError(store_corrupt)，完整保留现场与墓碑零写。"""
        import json
        import sqlite3

        cases = [
            ("p2b_path9", "UPDATE completion_markers SET completed_paths_json = ? WHERE stage_task_id = ?", ('["path9"]',)),
            ("scalar_123", "UPDATE completion_markers SET completed_paths_json = ? WHERE stage_task_id = ?", ("123",)),
            ("key_error_protection", "CUSTOM", None),
        ]
        for idx, (label, sql_stmt, params) in enumerate(cases):
            with self.subTest(case=label):
                run_id, layout, store, sid = self._create_named_container(
                    f"20261224T0948{idx:02d}Z_p2b{idx}"
                )
                if sql_stmt == "CUSTOM":
                    conn = sqlite3.connect(str(layout.resume_store_path), isolation_level=None)
                    try:
                        conn.execute(
                            "INSERT INTO protection_states (stage_task_id, triggered, active, "
                            "operator_cleared, trigger_reason, triggered_round, "
                            "triggered_point_json, updated_at) VALUES (?, 1, 1, 0, 'corrupt', 1, ?, ?)",
                            (sid, json.dumps({"stage_task_id": sid}), CREATED_AT),
                        )
                    finally:
                        conn.close()
                else:
                    conn = sqlite3.connect(str(layout.resume_store_path), isolation_level=None)
                    try:
                        conn.execute(sql_stmt, (*params, sid))
                    finally:
                        conn.close()

                # 目标无 ACTIVE、交付态 MEASURING、未完成、无 intent；损坏恢复后应可删（用独立副本验证）。
                scene = self._capture_scene(run_id, layout)
                mgmt = self._management(InMemoryResumeStore())
                with self.assertRaises(ResumeManagementError) as caught:
                    mgmt.delete_task(self._req(sid))
                self.assertEqual(caught.exception.reason_code, "store_corrupt")
                self.assertTrue(caught.exception.reason_code)
                self.assertIsNotNone(caught.exception.__cause__)
                self.assertIsInstance(caught.exception.__cause__, ResumeStoreError)
                self._assert_scene_unchanged(run_id, layout, *scene)
                self.assertEqual(_tombstone_count_for_sid(layout, sid), 0)
                self.assertEqual(_row_count_for_sid(layout, "stage_tasks", sid), 1)

    def test_service_retire_transaction_injections_rollback_and_map_to_management_error(self):
        """B2 服务层：事务体内 OperationalError/RuntimeError 注入回滚，服务抛非空 reason_code 的 ResumeManagementError。"""
        import sqlite3

        for idx, exc_factory in enumerate(
            [
                lambda: sqlite3.OperationalError("injected service-level mid-delete OperationalError"),
                lambda: RuntimeError("injected service-level mid-delete RuntimeError"),
            ]
        ):
            with self.subTest(exc=type(exc_factory()).__name__):
                run_id, layout, store, sid = self._create_named_container(
                    f"20261224T0949{idx:02d}Z_svcinj"
                )
                sibling = _create_task_with_clock(store, run_id, "amplifier", CREATED_AT)
                _commit_point(store, sibling, 1.0)
                scene = self._capture_scene(run_id, layout)
                count = {"n": 0}

                def factory(path):
                    target = self._prod_factory(path)
                    orig_digest = target._compute_audit_digest

                    def failing_digest(*args, **kwargs):
                        count["n"] += 1
                        raise exc_factory()

                    target._compute_audit_digest = failing_digest
                    return target

                mgmt = self._management(InMemoryResumeStore(), factory=factory)
                with self.assertRaises(ResumeManagementError) as caught:
                    mgmt.delete_task(self._req(sid))
                self.assertEqual(count["n"], 1, "必须触达事务体内墓碑摘要计算注入点")
                self.assertTrue(caught.exception.reason_code)
                self.assertIsInstance(caught.exception.__cause__, ResumeStoreError)
                self._assert_scene_unchanged(run_id, layout, *scene)
                self.assertEqual(_row_count_for_sid(layout, "stage_tasks", sid), 1)
                self.assertEqual(_tombstone_count_for_sid(layout, sid), 0)

    def test_schema_version_v1_and_v99_rejected_via_factory_and_drift_bytes_unchanged(self):
        import sqlite3

        from infrastructure.persistence import resume_schema
        from infrastructure.persistence.resume_schema import ResumeSchemaError

        mgmt = self._management()
        for version in ("1", "99"):
            with self.subTest(version=version):
                run_id, layout, _st, sid = self._create_named_container(
                    f"20261224T093700Z_v{version}"
                )
                db_path = Path(layout.resume_store_path)
                # 将库改为真实 v1（12 基础表，无墓碑表）或 v99 版本标记，并 WAL 模式保留已提交 WAL 帧。
                conn = sqlite3.connect(str(db_path), isolation_level=None)
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                conn.close()
                db_path.unlink()
                for suffix in ("-wal", "-shm"):
                    Path(f"{db_path}{suffix}").unlink(missing_ok=True)
                raw = sqlite3.connect(str(db_path), isolation_level=None)
                raw.execute("PRAGMA journal_mode = WAL")
                for stmt in resume_schema.SCHEMA_STATEMENTS:
                    if "retired_stage_task_ids" in stmt:
                        continue
                    raw.execute(stmt)
                raw.execute(
                    "INSERT INTO resume_meta (key, value) VALUES ('schema_version', ?)",
                    (version,),
                )
                raw.execute(
                    """
                    INSERT INTO stage_tasks (
                        stage_task_id, run_id, stage, created_at, measurement_type,
                        formal_result_schema_version, formal_result_status, delivery_status,
                        planned_frequencies_json, planned_paths_json, planned_target_inputs_json,
                        planned_power_points_json, planned_points_total
                    ) VALUES (?, ?, 'cable_loss', ?, 'cable_loss', '1.0', 'completed', 'MEASURING',
                              '[1.0,2.0]', '["path1"]', '[]', '[]', 2)
                    """,
                    (sid, run_id, CREATED_AT),
                )
                body = b'{"schema_version":"1.0","run_config":{},"hardware_config":{}}'
                raw.execute(
                    "INSERT INTO frozen_documents (stage_task_id, kind, schema_version, sha256, byte_size, source_path, body, created_at) "
                    "VALUES (?, 'config', 'stage-config/1.0', ?, ?, NULL, ?, ?)",
                    (sid, hashlib.sha256(body).hexdigest(), len(body), body, CREATED_AT),
                )
                raw.close()
                # 通过常驻 keeper 保留未 checkpoint 的 WAL 帧，记录主库与 WAL 原始字节。
                keeper = sqlite3.connect(str(db_path), isolation_level=None)
                try:
                    keeper.execute("PRAGMA journal_mode = WAL")
                    keeper.execute("BEGIN IMMEDIATE")
                    keeper.execute(
                        "UPDATE stage_tasks SET delivery_reason = 'wal_frame' WHERE stage_task_id = ?",
                        (sid,),
                    )
                    keeper.execute("COMMIT")

                    db_main_before = db_path.read_bytes()
                    wal_path = Path(f"{db_path}-wal")
                    wal_before = wal_path.read_bytes() if wal_path.exists() else None
                    self.assertTrue(wal_before, "WAL 应含未 checkpoint 帧")
                    manifest_sha_before = _sha256(Path(layout.manifest_path))

                    with self.assertRaises(ResumeManagementError) as caught:
                        mgmt.delete_task(self._req(sid))
                    self.assertEqual(
                        caught.exception.reason_code, "schema_version_unsupported"
                    )
                    self.assertTrue(caught.exception.reason_code)

                    # 主库与 WAL 逐字节完全相等。
                    self.assertEqual(db_path.read_bytes(), db_main_before)
                    self.assertEqual(wal_path.read_bytes(), wal_before)
                    self.assertEqual(
                        _sha256(Path(layout.manifest_path)), manifest_sha_before
                    )
                finally:
                    keeper.close()

        # 构造器工厂直接抛 ResumeSchemaError 的映射分支
        def schema_err_factory(path):
            raise ResumeSchemaError("injected schema precheck failure", reason_code="version_unsupported")

        run_s, layout_s, store_s, sid_s = self._create_named_container("20261224T093799Z_scherr")
        scene_s = self._capture_scene(run_s, layout_s)
        with self.assertRaises(ResumeManagementError) as e_s:
            self._management(factory=schema_err_factory).delete_task(self._req(sid_s))
        self.assertEqual(e_s.exception.reason_code, "schema_version_unsupported")
        self._assert_scene_unchanged(run_s, layout_s, *scene_s)

    def test_idempotent_service_retry_and_tombstone_conflict_preserved(self):
        import sqlite3

        run_id, layout, store, sid = self._create_named_container("20261224T093800Z_idem")
        mgmt = self._management(InMemoryResumeStore())
        self.assertIsNone(mgmt.delete_task(self._req(sid)))

        db_path = Path(layout.resume_store_path)
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        try:
            tomb1 = dict(
                conn.execute(
                    "SELECT * FROM retired_stage_task_ids WHERE stage_task_id = ?", (sid,)
                ).fetchone()
            )
        finally:
            conn.close()
        self.assertEqual(tomb1["reason_code"], "stage_task_delete")
        self.assertEqual(tomb1["original_created_at"], CREATED_AT)

        # 服务层再次删除同一 stage_task_id → 幂等成功且不修改墓碑字段。
        self.assertIsNone(mgmt.delete_task(self._req(sid)))
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        try:
            tombs2 = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM retired_stage_task_ids WHERE stage_task_id = ?", (sid,)
                ).fetchall()
            ]
        finally:
            conn.close()
        self.assertEqual(tombs2, [tomb1])

        # 墓碑+活动行并存 → 服务转 ResumeManagementError(tombstone_active_conflict)，保留全部现场。
        with _raw_insert_active_row_for_coexist(db_path, run_id, "cable_loss", sid):
            scene = self._capture_scene(run_id, layout)
            with self.assertRaises(ResumeManagementError) as conflict:
                mgmt.delete_task(self._req(sid))
            self.assertEqual(conflict.exception.reason_code, "tombstone_active_conflict")
            self._assert_scene_unchanged(run_id, layout, *scene)

    def test_missing_dependencies_and_no_fallback_to_default_store_or_run_deletion(self):
        from unittest.mock import MagicMock

        run_id, layout, store, sid = self._create_named_container("20261224T093900Z_nodep")
        spy_store = MagicMock(wraps=InMemoryResumeStore())
        # 让 spy_store 满足构造器端口方法检查（wraps 已有真实方法）。
        m_no_repo = self._management(spy_store, run_repository=None)
        m_no_factory = self._management(spy_store, factory=None)
        for m in (m_no_repo, m_no_factory):
            with self.assertRaises(ResumeManagementError) as dep_err:
                m.delete_task(self._req(sid))
            self.assertEqual(dep_err.exception.reason_code, "delete_dependency_unavailable")
        # self.store 完全零调用（除 __init__ getattr 方法探测不调用方法本身）。
        for method_call in spy_store.method_calls:
            self.fail(f"缺依赖时不得调用 self.store 方法: {method_call}")

        # 即使 default store 与目标库指向不同容器，delete_task 也不调用 self.store，只调 target_store；
        # 已退役的 store_for_run 形参再传入直接抛 TypeError。
        class _CloseTrackingStore:
            def __init__(self, inner):
                self._inner = inner
                self.close_calls = 0
                self.retire_calls = []

            def __getattr__(self, name):
                return getattr(self._inner, name)

            def close(self):
                self.close_calls += 1

            def retire_unfinished_task(self, stage_task_id, *, reason_code="unfinished_stage_retired"):
                self.retire_calls.append((stage_task_id, reason_code))
                return self._inner.retire_unfinished_task(stage_task_id, reason_code=reason_code)

        raw_target = self._prod_factory(layout.resume_store_path)
        target_spy = _CloseTrackingStore(raw_target)
        spy_default = MagicMock(wraps=InMemoryResumeStore())
        spy_default.retire_unfinished_task.return_value = "should-not-be-called"
        with self.assertRaises(TypeError):
            ResumeManagementService(
                spy_default,
                ownership=self.ownership,
                storage_locks=self.repo,
                store_for_run=MagicMock(return_value=InMemoryResumeStore()),
                run_repository=self.repo,
                resume_store_factory=lambda p: target_spy,
            )
        m_isolated = ResumeManagementService(
            spy_default,
            ownership=self.ownership,
            storage_locks=self.repo,
            run_repository=self.repo,
            resume_store_factory=lambda p: target_spy,
        )
        deletion_spy = MagicMock(return_value=None)
        with patch.object(RunRepository, "discard_run", deletion_spy), patch.object(
            FileRunDeletion, "delete_run", deletion_spy
        ):
            self.assertIsNone(m_isolated.delete_task(self._req(sid)))
        self.assertEqual(target_spy.retire_calls, [(sid, "stage_task_delete")])
        for call in spy_default.method_calls:
            self.fail(f"delete_task 不得调用 self.store 方法: {call}")
        self.assertEqual(deletion_spy.call_count, 0, "不得调用 discard_run / FileRunDeletion.delete_run")
        self.assertEqual(target_spy.close_calls, 1)
        # 磁盘目标行已被 target_spy 删除
        self.assertFalse(_row_exists(store, sid))

    def test_target_store_close_called_and_close_failure_never_replaces_main_error(self):
        from unittest.mock import MagicMock

        class _CloseProbeStore:
            def __init__(self, inner, close_exc=None):
                self._inner = inner
                self.close_exc = close_exc
                self.close_calls = 0

            def __getattr__(self, name):
                return getattr(self._inner, name)

            def retire_unfinished_task(self, stage_task_id, *, reason_code="unfinished_stage_retired"):
                return self._inner.retire_unfinished_task(stage_task_id, reason_code=reason_code)

            def close(self):
                self.close_calls += 1
                if self.close_exc is not None:
                    raise self.close_exc

        run_id, layout, store, sid = self._create_named_container("20261224T094000Z_close")
        p1 = _CloseProbeStore(self._prod_factory(layout.resume_store_path), close_exc=RuntimeError("close boom"))
        mgmt_ok = self._management(InMemoryResumeStore(), factory=lambda p: p1)
        # 正常删除时 close 异常不使业务失败、不回滚已提交墓碑。
        self.assertIsNone(mgmt_ok.delete_task(self._req(sid)))
        self.assertEqual(p1.close_calls, 1)
        self.assertFalse(_row_exists(store, sid))

        # 已有业务异常传播时 close 抛错不替换主异常（reason_code 保持 active_attempt_unresolved）。
        run2, layout2, store2, sid2 = self._create_named_container("20261224T094001Z_close2")
        _seed_active(store2, sid2)
        p2 = _CloseProbeStore(self._prod_factory(layout2.resume_store_path), close_exc=OSError("close failed on error path"))
        mgmt_err = self._management(InMemoryResumeStore(), factory=lambda p: p2)
        with self.assertRaises(ResumeManagementError) as main_err:
            mgmt_err.delete_task(self._req(sid2))
        self.assertEqual(main_err.exception.reason_code, "active_attempt_unresolved")
        self.assertEqual(p2.close_calls, 1)

    def test_four_lifecycle_positive_controls_at_service_and_independent_audit_digest(self):
        import json
        import sqlite3

        from domain.resume.models import ProtectionRecord, TASK_SCOPED_TABLES

        mgmt = self._management(InMemoryResumeStore())
        lifecycles = ("MEASURING", "STOPPED", "INTERRUPTED", "PROTECTION_BLOCKED")
        for idx, lc in enumerate(lifecycles):
            with self.subTest(lifecycle=lc):
                run_id, layout, store, sid = self._create_named_container(
                    f"20261224T0941{idx:02d}Z_pos{idx}"[:27]
                )
                sibling = _create_task_with_clock(store, run_id, "amplifier", CREATED_AT)
                _commit_point(store, sibling, 1.0)
                if lc == "STOPPED":
                    _seed_stopped_or_interrupted(store, sid, stopped=True)
                elif lc == "INTERRUPTED":
                    _seed_stopped_or_interrupted(store, sid, stopped=False)
                elif lc == "PROTECTION_BLOCKED":
                    store.save_protection(
                        sid,
                        ProtectionRecord(
                            stage_task_id=sid,
                            triggered=True,
                            active=True,
                            operator_cleared=False,
                            trigger_reason="保护未清除",
                            triggered_round=1,
                            triggered_point=_s14d_cable_point(sid, 1.0),
                        ),
                    )
                summary_before = store.read_summary(sid)
                self.assertIs(summary_before.delivery_status, TaskDeliveryStatus.MEASURING)
                self.assertIs(summary_before.resume_state, ResumeLifecycleState[lc])
                if lc == "MEASURING":
                    self.assertEqual(store.load_task(sid).attempts, ())

                counts_before = {}
                conn = sqlite3.connect(str(layout.resume_store_path))
                conn.row_factory = sqlite3.Row
                try:
                    for table in TASK_SCOPED_TABLES:
                        counts_before[table] = int(
                            conn.execute(
                                f"SELECT COUNT(*) FROM {table} WHERE stage_task_id = ?",
                                (sid,),
                            ).fetchone()[0]
                        )
                finally:
                    conn.close()

                manifest_sha = _sha256(Path(layout.manifest_path))
                sibling_before = store.load_task(sibling)
                self.assertIsNone(mgmt.delete_task(self._req(sid)))

                conn = sqlite3.connect(str(layout.resume_store_path))
                conn.row_factory = sqlite3.Row
                try:
                    for table in TASK_SCOPED_TABLES:
                        left = int(
                            conn.execute(
                                f"SELECT COUNT(*) FROM {table} WHERE stage_task_id = ?",
                                (sid,),
                            ).fetchone()[0]
                        )
                        self.assertEqual(left, 0, f"{lc}: {table} 应清零")
                    cursor = conn.execute(
                        "SELECT * FROM retired_stage_task_ids WHERE stage_task_id = ?",
                        (sid,),
                    )
                    cols = tuple(d[0] for d in cursor.description)
                    tomb_rows = [dict(r) for r in cursor.fetchall()]
                    self.assertEqual(len(tomb_rows), 1)
                    tomb = tomb_rows[0]
                    for col in cols:
                        self.assertIsNotNone(tomb[col], f"{col} 不得为 NULL")
                        if col != "stage_task_id":
                            self.assertTrue(str(tomb[col]).strip())
                finally:
                    conn.close()
                self.assertEqual(
                    cols,
                    (
                        "stage_task_id", "run_id", "stage", "original_created_at",
                        "retired_at", "delete_operation_id", "reason_code", "audit_digest",
                    ),
                )
                self.assertEqual(tomb["stage_task_id"], sid)
                self.assertEqual(tomb["run_id"], run_id)
                self.assertEqual(tomb["stage"], "cable_loss")
                self.assertEqual(tomb["original_created_at"], CREATED_AT)
                self.assertEqual(tomb["reason_code"], "stage_task_delete")

                audit_obj = {
                    "stage_task_id": sid,
                    "run_id": run_id,
                    "stage": "cable_loss",
                    "measurement_type": "cable_loss",
                    "formal_result_schema_version": summary_before.identity.formal_result_schema_version,
                    "original_created_at": CREATED_AT,
                    "delivery_status": "MEASURING",
                    "retired_at": tomb["retired_at"],
                    "delete_operation_id": tomb["delete_operation_id"],
                    "reason_code": "stage_task_delete",
                    "deleted_row_counts": counts_before,
                }
                self.assertEqual(len(audit_obj), 11)
                expected_digest = hashlib.sha256(
                    json.dumps(
                        audit_obj,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                        allow_nan=False,
                    ).encode("utf-8")
                ).hexdigest()
                self.assertEqual(tomb["audit_digest"], expected_digest)
                self.assertEqual(_sha256(Path(layout.manifest_path)), manifest_sha)
                self.assertEqual(store.load_task(sibling), sibling_before)

    def test_missing_target_row_without_tombstone_reports_stage_task_not_found(self):
        import sqlite3

        run_id, layout, store, sid = self._create_named_container("20261224T095000Z_rowmiss")
        missing_sid = f"{run_id}:driver_mapping"
        mgmt = self._management(InMemoryResumeStore())
        before = self._capture_scene(run_id, layout)
        with self.assertRaises(ResumeManagementError) as caught:
            mgmt.delete_task(self._req(missing_sid))
        self.assertEqual(caught.exception.reason_code, "stage_task_not_found")
        self.assertTrue(caught.exception.reason_code)
        self._assert_scene_unchanged(run_id, layout, *before)
        conn = sqlite3.connect(str(layout.resume_store_path))
        try:
            tombs = conn.execute("SELECT COUNT(*) FROM retired_stage_task_ids").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(tombs, 0, "目标不存在拒绝不得写入墓碑")
        self.assertEqual(store.read_summary(sid).identity.stage_task_id, sid)

        # 非法请求类型 / 非法 stage_task_id 在锁前受控拒绝。
        with self.assertRaises(TypeError):
            mgmt.delete_task({"stage_task_id": sid})
        with self.assertRaises(ValueError):
            mgmt.delete_task(DeleteResumeTaskRequest(stage_task_id="not-a-valid-id"))

    def test_ast_and_signature_probes_unique_delete_path_no_database_path_or_bypass(self):
        import ast
        import inspect

        source = inspect.getsource(ms_module)
        tree = ast.parse(source)

        # 1) management_service.py 无 import sqlite3、无 infrastructure 导入、无 database_path 属性访问
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotEqual(alias.name.split(".")[0], "sqlite3")
                    self.assertNotEqual(alias.name.split(".")[0], "infrastructure")
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    root_mod = node.module.split(".")[0]
                    self.assertNotEqual(root_mod, "sqlite3")
                    self.assertNotEqual(root_mod, "infrastructure")
            elif isinstance(node, ast.Attribute):
                self.assertNotEqual(node.attr, "database_path")

        # 2) delete_task 调用链无 open( 调用、无 run_deletions/discard_run/FileRunDeletion/store_for_run 引用
        forbidden_names = {
            "open", "FileRunDeletion", "discard_run", "run_deletions",
            "store_for_run", "_store_for_run", "_store", "store",
            "read_summary", "load_task", "evaluate_resume_transition",
            "is_session_active", "save_attempt",
        }
        for fn in (
            ResumeManagementService.delete_task,
            ResumeManagementService._retire_target_store,
            ResumeManagementService._guard_delete_manifest,
            ResumeManagementService._close_retire_target_store,
        ):
            import textwrap

            fn_tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
            for node in ast.walk(fn_tree):
                if isinstance(node, ast.Name):
                    self.assertNotIn(node.id, forbidden_names, f"{fn.__name__} 引用了禁用名称 {node.id}")
                elif isinstance(node, ast.Attribute):
                    self.assertNotIn(
                        node.attr,
                        {"open", "database_path", "discard_run", "run_deletions", "FileRunDeletion", "read_summary", "load_task", "is_session_active"},
                        f"{fn.__name__} 访问了禁用属性 {node.attr}",
                    )
                elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                    for bad in ("discard_run", "FileRunDeletion", "run_deletions", "store_for_run", "_store_for_run", "self.store", "self._store"):
                        self.assertNotIn(bad, node.value, f"{fn.__name__} 字符串/注释含禁用引用 {bad}")

        # 3) __init__ 无 run_deletions 形参、实例无该属性，传 run_deletions= 抛 TypeError
        sig = inspect.signature(ResumeManagementService.__init__)
        self.assertNotIn("run_deletions", sig.parameters)
        self.assertIn("run_repository", sig.parameters)
        self.assertIn("resume_store_factory", sig.parameters)
        m = self._management()
        self.assertFalse(hasattr(m, "run_deletions"))
        with self.assertRaises(TypeError):
            ResumeManagementService(
                m.store,
                ownership=m.ownership,
                run_deletions=object(),
            )
        self.assertFalse(hasattr(ResumeStorePort, "delete_task"))

        from domain.resume.models import TASK_SCOPED_TABLES
        from infrastructure.persistence import resume_schema

        self.assertEqual(len(TASK_SCOPED_TABLES), 12)
        # S4.1 扩展 publish_intents 定版 schema 后唯一写入定版常量为 "3"。
        self.assertEqual(resume_schema.RESUME_SCHEMA_VERSION, "3")
        self.assertEqual(self.instrument.calls, [])


def _sha256_from_doc(doc) -> str:
    body = doc.body if hasattr(doc, "body") else doc
    return hashlib.sha256(body).hexdigest()


def _s14d_cable_point(sid: str, freq: float):
    return LogicalPointIdentity(
        stage_task_id=sid,
        measurement_type="cable_loss",
        scan_round=1,
        frequency_ghz=freq,
        path="path1",
    )


def _create_task_with_clock(store, run_id: str, stage: str, created_at: str) -> str:
    identity = StageTaskIdentity.create(run_id, stage)
    docs = [_config_document(identity.stage_task_id)]
    if stage == "cable_loss":
        docs.append(_calibration_document(identity.stage_task_id))
    store.create_task(
        CreateResumeTaskRequest(
            identity=identity,
            grid=_grid(identity.stage_task_id, stage),
            created_at=created_at,
            frozen_documents=tuple(docs),
        )
    )
    return identity.stage_task_id


def _s41_pending_intent_row(task_row, operation_id: str) -> dict:
    """按 S4.1 定版 schema v3 与共享公式构造合法 ``pending`` publish_intents 元数据行。

    固定元数据逐字段取自目标 stage_tasks 持久行；八列预计算值按共享公式真实计算
    （不伪造 measurement_id/路径/摘要），通过 DDL CHECK 与路径/摘要公式约束。
    """
    from application.resume.formal_result_builder import (
        canonical_json_bytes,
        compute_measurement_id,
        result_path_for,
        sha256_hex,
        staging_path_for,
    )

    stage = str(task_row["stage"])
    stage_task_id = str(task_row["stage_task_id"])
    rounds_mapping = (
        {"path1": {"1.0": 1}, "path2": {"1.0": 1}}
        if stage == "cable_loss"
        else {"1.0": 1}
    )
    rounds_text = canonical_json_bytes(rounds_mapping).decode("utf-8")
    rounds_digest = sha256_hex(rounds_text.encode("utf-8"))
    points_digest = sha256_hex(b"s41-ownership-points")
    measurement_id = compute_measurement_id(
        stage_task_id, stage, rounds_digest, points_digest
    )
    body = b"s41-ownership-formal-body"
    return {
        "stage_task_id": stage_task_id,
        "run_id": str(task_row["run_id"]),
        "measurement_type": str(task_row["measurement_type"]),
        "stage": stage,
        "created_at": str(task_row["created_at"]),
        "schema_version": str(task_row["formal_result_schema_version"]),
        "formal_status": str(task_row["formal_result_status"]),
        "operation_id": operation_id,
        "status": "pending",
        "updated_at": CREATED_AT,
        "measurement_id": measurement_id,
        "result_path": result_path_for(stage, measurement_id),
        "staging_path": staging_path_for(stage, measurement_id, operation_id),
        "planned_sha256": sha256_hex(body),
        "size_bytes": len(body),
        "source_rounds": rounds_text,
        "source_rounds_digest": rounds_digest,
        "points_digest": points_digest,
        "reason": None,
    }


def _s14d_db_logical_rows(db_path: Path):
    import sqlite3

    if not Path(db_path).is_file():
        return None
    from domain.resume.models import TASK_SCOPED_TABLES

    conn = sqlite3.connect(f"file:{Path(db_path).resolve().as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        try:
            existing = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            tables = [
                t
                for t in (*TASK_SCOPED_TABLES, "retired_stage_task_ids", "resume_meta")
                if t in existing
            ]
            out = {}
            for t in tables:
                rows = [dict(r) for r in conn.execute(f"SELECT * FROM {t}").fetchall()]
                out[t] = tuple(
                    tuple(sorted(r.items())) for r in sorted(rows, key=repr)
                )
            return out
        except sqlite3.DatabaseError:
            # 坏头/截断库不可读时以原始文件 SHA-256 代表该不可读快照。
            return {"__unreadable_db_sha256__": _sha256(Path(db_path))}
    finally:
        conn.close()


@contextmanager
def _raw_insert_active_row_for_coexist(db_path: Path, run_id: str, stage: str, sid: str):
    import sqlite3

    conn = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            INSERT INTO stage_tasks (
                stage_task_id, run_id, stage, created_at, measurement_type,
                formal_result_schema_version, formal_result_status, delivery_status,
                planned_frequencies_json, planned_paths_json, planned_target_inputs_json,
                planned_power_points_json, planned_points_total
            ) VALUES (?, ?, ?, ?, 'cable_loss', '1.0', 'completed', 'MEASURING',
                      '[1.0]', '["path1"]', '[]', '[]', 1)
            """,
            (sid, run_id, stage, CREATED_AT),
        )
        conn.execute("COMMIT")
    finally:
        conn.close()
    try:
        yield
    finally:
        conn = sqlite3.connect(str(db_path), isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM delivery_states WHERE stage_task_id = ?", (sid,))
            conn.execute("DELETE FROM stage_tasks WHERE stage_task_id = ?", (sid,))
            conn.execute("COMMIT")
        finally:
            conn.close()


def _row_exists(store, sid: str) -> bool:
    try:
        store.read_summary(sid)
        return True
    except ResumeStoreError:
        return False


def _row_count_for_sid(layout, table: str, sid: str) -> int:
    import sqlite3

    conn = sqlite3.connect(f"file:{Path(layout.resume_store_path).resolve().as_posix()}?mode=ro", uri=True)
    try:
        return int(
            conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE stage_task_id = ?", (sid,)
            ).fetchone()[0]
        )
    finally:
        conn.close()


def _tombstone_count_for_sid(layout, sid: str) -> int:
    return _row_count_for_sid(layout, "retired_stage_task_ids", sid)


class ResumeManagementRestartTaskS14eUnitTests(unittest.TestCase):
    """S1.4e `ResumeManagementService.restart_task` 服务层 fake DI 正反对照与补偿单元测试。"""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.runs_root = self.base / "runs"
        self.store = InMemoryResumeStore()
        self.ownership = FakeOwnership()
        self.storage_locks = FakeStorageLocks(self.ownership)
        self.repo = FakeManagementRunRepository(self.runs_root)
        self.repo.seed_container(RUN_ID, created_at=CREATED_AT)
        self.repo.seed_container(OTHER_RUN_ID, created_at=CREATED_AT)
        self.unrelated_dir = Path(self.repo.layout(OTHER_RUN_ID).run_directory)
        self.instrument = FakeInstrumentRecorder()
        self.restart_stores: dict[str, InMemoryResumeStore] = {}
        self.restart_factory_calls: list[Path] = []

        def _restart_factory(path: Path) -> InMemoryResumeStore:
            path = Path(path)
            self.restart_factory_calls.append(path)
            store = InMemoryResumeStore()
            self.restart_stores[path.parent.name] = store
            return store

        self._restart_factory = _restart_factory
        self.management = ResumeManagementService(
            self.store,
            ownership=self.ownership,
            storage_locks=self.storage_locks,
            clock=lambda: "2026-12-24T09:30:00Z",
            run_repository=self.repo,
            resume_store_factory=lambda p: self.store,
            restart_store_factory=_restart_factory,
        )
        self.orig_sid = _create_task(self.store, RUN_ID, "cable_loss")
        self.sibling_sid = _create_task(self.store, RUN_ID, "amplifier")
        _commit_point(self.store, self.orig_sid, 1.0)
        self.store.update_display_name(self.orig_sid, "原线损任务")

    def _assert_original_and_unrelated_unchanged(
        self, orig_sid: str, before_detail, before_tree: dict[str, bytes]
    ) -> None:
        self.assertEqual(self.store.load_task(orig_sid), before_detail)
        self.assertEqual(_tree_bytes(self.unrelated_dir), before_tree)
        self.assertEqual(self.instrument.calls, [])

    def _bypass_restart_request(
        self,
        original_stage_task_id: str,
        *,
        new_run_id: str,
        stage: str,
        identity_overrides: dict | None = None,
        grid_overrides: dict | None = None,
        replacement_override=None,
    ) -> RestartResumeTaskRequest:

        identity_values = {
            "stage_task_id": f"{new_run_id}:{stage}",
            "run_id": new_run_id,
            "stage": stage,
            "measurement_type": (
                "cable_loss" if stage == "cable_loss" else (
                    "driver_power_mapping" if stage == "driver_mapping" else "amplifier"
                )
            ),
            "formal_result_schema_version": "2.0" if stage == "driver_mapping" else "1.0",
        }
        if identity_overrides:
            identity_values.update(identity_overrides)
        identity = object.__new__(StageTaskIdentity)
        for key, value in identity_values.items():
            object.__setattr__(identity, key, value)

        grid_values = {
            "stage_task_id": identity_values["stage_task_id"],
            "stage": stage,
            "frequencies": (1.0, 2.0),
            "paths": ("path1",) if stage == "cable_loss" else (),
            "power_points_dbm": (-5.0, 0.0) if stage == "amplifier" else (),
            "target_inputs_dbm": (-20.0, -10.0) if stage == "driver_mapping" else (),
        }
        if grid_overrides:
            grid_values.update(grid_overrides)
        grid = object.__new__(PlannedMeasurementGrid)
        for key, value in grid_values.items():
            object.__setattr__(grid, key, value)

        create_req = object.__new__(CreateResumeTaskRequest)
        for key, value in {
            "identity": identity,
            "grid": grid,
            "created_at": "2026-12-24T09:00:00Z",
            "frozen_documents": (_config_document(f"{new_run_id}:{stage}"),),
        }.items():
            object.__setattr__(create_req, key, value)

        if replacement_override is not None:
            replacement = replacement_override
        else:
            replacement = create_req
        req = object.__new__(RestartResumeTaskRequest)
        object.__setattr__(req, "original_stage_task_id", original_stage_task_id)
        object.__setattr__(req, "replacement", replacement)
        return req

    def _assert_no_new_run_dirs(self, *extra_allowed: str) -> None:
        allowed = {RUN_ID, OTHER_RUN_ID, *extra_allowed}
        self.assertTrue(self.runs_root.is_dir())
        actual_dirs = {
            p.name for p in self.runs_root.iterdir() if p.is_dir()
        }
        self.assertTrue(
            actual_dirs <= allowed,
            f"出现了非预期新建目录: {sorted(actual_dirs - allowed)}",
        )
        self.assertEqual(self.repo.create_run_calls, [])

    def test_store_for_run_removed_and_store_routing_rules(self):
        sig = inspect.signature(ResumeManagementService.__init__)
        self.assertNotIn("store_for_run", sig.parameters)
        self.assertNotIn("run_deletions", sig.parameters)
        self.assertIn("restart_store_factory", sig.parameters)
        self.assertIn("run_repository", sig.parameters)
        self.assertIn("resume_store_factory", sig.parameters)
        self.assertNotIn("store_for_run", dir(self.management))
        self.assertFalse(hasattr(self.management, "store_for_run"))
        self.assertFalse(hasattr(self.management, "_store_for_run"))
        self.assertFalse(hasattr(self.management, "run_deletions"))
        with self.assertRaises(TypeError):
            ResumeManagementService(
                self.store,
                ownership=self.ownership,
                store_for_run=lambda rid: self.store,
            )
        with self.assertRaises(TypeError):
            ResumeManagementService(
                self.store,
                ownership=self.ownership,
                restart_store_factory="not-callable",
            )

        # 1) 同时注入 run_repository + resume_store_factory：按布局 resume_store_path 路由
        routed_calls: list[Path] = []
        routed_target = InMemoryResumeStore()
        routed_target.seed(RUN_ID, "driver_mapping")
        mgmt_routed = ResumeManagementService(
            self.store,
            ownership=self.ownership,
            run_repository=self.repo,
            resume_store_factory=lambda p: (routed_calls.append(Path(p)) or routed_target),
            restart_store_factory=self._restart_factory,
        )
        resolved = mgmt_routed._store(RUN_ID)
        self.assertIs(resolved, routed_target)
        self.assertIsNot(resolved, self.store)
        self.assertEqual(
            routed_calls,
            [Path(self.repo.layout(RUN_ID).resume_store_path)],
        )
        renamed = mgmt_routed.rename_task(
            RenameResumeTaskRequest(
                stage_task_id=f"{RUN_ID}:driver_mapping", new_name="路由命名"
            )
        )
        self.assertEqual(renamed.display_name, "路由命名")
        self.assertEqual(self.store.read_summary(self.orig_sid).display_name, "原线损任务")

        # 2) 无 run_repository 时：_store 回退 self.store（仅单库模式命名等既有路径）
        mgmt_single = ResumeManagementService(
            self.store, ownership=self.ownership
        )
        self.assertIs(mgmt_single._store("anything"), self.store)
        ok = mgmt_single.rename_task(
            RenameResumeTaskRequest(stage_task_id=self.sibling_sid, new_name="单库命名")
        )
        self.assertEqual(ok.display_name, "单库命名")
        # 无 run_repository 时 delete_task/restart_task 绝不回退 self.store 执行写删除/建任务
        with self.assertRaises(ResumeManagementError) as del_err:
            mgmt_single.delete_task(DeleteResumeTaskRequest(stage_task_id=self.sibling_sid))
        self.assertEqual(del_err.exception.reason_code, "delete_dependency_unavailable")

        # 3) 有 run_repository 但缺 resume_store_factory：_store 拒绝静默回退 self.store
        mgmt_half = ResumeManagementService(
            self.store,
            ownership=self.ownership,
            run_repository=self.repo,
            resume_store_factory=None,
            restart_store_factory=self._restart_factory,
        )
        with self.assertRaises(ResumeManagementError) as half_err:
            mgmt_half._store(RUN_ID)
        self.assertEqual(half_err.exception.reason_code, "resume_store_factory_unavailable")
        calls_before = list(self.store.calls)
        with self.assertRaises(ResumeManagementError):
            mgmt_half.rename_task(
                RenameResumeTaskRequest(stage_task_id=self.sibling_sid, new_name="禁止")
            )
        self.assertEqual(
            [c for c in self.store.calls[len(calls_before):] if c[0] == "update_display_name"],
            [],
        )

    def test_restart_missing_dependencies_never_falls_back_to_self_store(self):
        before_detail = self.store.load_task(self.orig_sid)
        before_tree = _tree_bytes(self.unrelated_dir)
        cases = (
            dict(run_repository=None, resume_store_factory=lambda p: self.store, restart_store_factory=self._restart_factory),
            dict(run_repository=self.repo, resume_store_factory=None, restart_store_factory=self._restart_factory),
            dict(run_repository=self.repo, resume_store_factory=lambda p: self.store, restart_store_factory=None),
            dict(run_repository=None, resume_store_factory=None, restart_store_factory=None),
        )
        for kwargs in cases:
            with self.subTest(missing=tuple(k for k, v in kwargs.items() if v is None)):
                calls_before = list(self.store.calls)
                self.repo.create_run_calls.clear()
                self.restart_factory_calls.clear()
                mgmt = ResumeManagementService(
                    self.store, ownership=self.ownership, **kwargs
                )
                with self.assertRaises(ResumeManagementError) as caught:
                    mgmt.restart_task(
                        _restart_request(self.orig_sid, replacement_run_id="20261224T093100Z_nodep")
                    )
                self.assertEqual(caught.exception.reason_code, "restart_dependency_unavailable")
                self.assertEqual(self.store.calls, calls_before)
                self.assertEqual(self.restart_factory_calls, [])
                self._assert_no_new_run_dirs()
        self._assert_original_and_unrelated_unchanged(self.orig_sid, before_detail, before_tree)

    def test_restart_service_identity_defense_before_any_directory(self):
        from domain.resume.models import ResumeContractError

        before_detail = self.store.load_task(self.orig_sid)
        before_tree = _tree_bytes(self.unrelated_dir)
        new_run = "20261224T093200Z_iddef"
        cases = {
            "same_run_same_stage": self._bypass_restart_request(
                self.orig_sid, new_run_id=RUN_ID, stage="cable_loss"
            ),
            "same_run_different_stage": self._bypass_restart_request(
                self.orig_sid, new_run_id=RUN_ID, stage="amplifier"
            ),
            "different_run_different_stage": self._bypass_restart_request(
                self.orig_sid, new_run_id=new_run, stage="amplifier"
            ),
            "task_id_mismatch": self._bypass_restart_request(
                self.orig_sid,
                new_run_id=new_run,
                stage="cable_loss",
                identity_overrides={"stage_task_id": f"{new_run}:amplifier"},
            ),
            "grid_task_id_mismatch": self._bypass_restart_request(
                self.orig_sid,
                new_run_id=new_run,
                stage="cable_loss",
                grid_overrides={"stage_task_id": f"{RUN_ID}:cable_loss"},
            ),
            "measurement_type_mismatch": self._bypass_restart_request(
                self.orig_sid,
                new_run_id=new_run,
                stage="cable_loss",
                identity_overrides={"measurement_type": "amplifier"},
            ),
            "schema_version_mismatch": self._bypass_restart_request(
                self.orig_sid,
                new_run_id=new_run,
                stage="cable_loss",
                identity_overrides={"formal_result_schema_version": "2.0"},
            ),
            "bad_replacement_type": self._bypass_restart_request(
                self.orig_sid,
                new_run_id=new_run,
                stage="cable_loss",
                replacement_override="not-a-request",
            ),
        }
        for label, req in cases.items():
            with self.subTest(case=label):
                self.repo.create_run_calls.clear()
                with self.assertRaises((ResumeManagementError, ResumeContractError)) as caught:
                    self.management.restart_task(req)
                err = caught.exception
                if isinstance(err, ResumeManagementError):
                    self.assertIn(
                        err.reason_code,
                        {"restart_identity_invalid", "stage_mismatch"},
                    )
                self._assert_no_new_run_dirs()

        with self.assertRaises(TypeError):
            self.management.restart_task("not-a-restart-request")
        with self.assertRaises(ValueError):
            self.management.restart_task(
                self._bypass_restart_request(
                    "bad-original-id", new_run_id=new_run, stage="cable_loss"
                )
            )
        self._assert_no_new_run_dirs()
        self._assert_original_and_unrelated_unchanged(self.orig_sid, before_detail, before_tree)

    def test_restart_target_already_exists_matrix_and_create_race(self):
        import json

        before_detail = self.store.load_task(self.orig_sid)
        before_tree = _tree_bytes(self.unrelated_dir)
        target_run = "20261224T093300Z_exists"
        target_dir = self.runs_root / target_run
        scenarios = ("empty_dir", "manifest_only", "resume_db_only", "full_run")
        for index, kind in enumerate(scenarios):
            with self.subTest(kind=kind):
                rid = f"20261224T0933{index:02d}Z_exists"
                tdir = self.runs_root / rid
                if kind == "full_run":
                    self.repo.seed_container(rid)
                    sentinel_before = (Path(self.repo.layout(rid).manifest_path)).read_bytes()
                else:
                    tdir.mkdir(parents=True)
                    if kind == "manifest_only":
                        (tdir / "manifest.json").write_text(
                            json.dumps({"run_id": rid, "sentinel": True}), encoding="utf-8"
                        )
                    elif kind == "resume_db_only":
                        (tdir / "resume.sqlite3").write_bytes(b"SENTINEL-DB-BYTES")
                    sentinel_before = _tree_bytes(tdir)
                self.repo.create_run_calls.clear()
                self.restart_factory_calls.clear()
                with self.assertRaises(ResumeManagementError) as caught:
                    self.management.restart_task(
                        _restart_request(self.orig_sid, replacement_run_id=rid)
                    )
                self.assertEqual(caught.exception.reason_code, "run_id_already_exists")
                self.assertEqual(self.repo.create_run_calls, [])
                self.assertEqual(self.restart_factory_calls, [])
                if kind == "full_run":
                    self.assertEqual(
                        Path(self.repo.layout(rid).manifest_path).read_bytes(),
                        sentinel_before,
                    )
                else:
                    self.assertEqual(_tree_bytes(tdir), sentinel_before)
        # create_run 竞争 FileExistsError 也映射 run_id_already_exists 且不盲删目录
        race_run = "20261224T093399Z_raceex"
        real_create = self.repo.create_run

        def race_create(config, *, run_id=None, **kw):
            Path(self.runs_root / run_id).mkdir(parents=True, exist_ok=False)
            raise FileExistsError("concurrent mkdir")

        self.repo.create_run = race_create
        try:
            with self.assertRaises(ResumeManagementError) as race_err:
                self.management.restart_task(
                    _restart_request(self.orig_sid, replacement_run_id=race_run)
                )
            self.assertEqual(race_err.exception.reason_code, "run_id_already_exists")
            self.assertTrue((self.runs_root / race_run).is_dir())
            self.assertEqual(self.repo.discard_run_calls, [])
        finally:
            self.repo.create_run = real_create
        self._assert_original_and_unrelated_unchanged(self.orig_sid, before_detail, before_tree)

    def test_restart_retired_missing_and_unavailable_original_no_directory(self):
        import copy

        before_tree = _tree_bytes(self.unrelated_dir)
        # 1) 已通过 S1.4d delete_task 墓碑化的原任务 -> original_stage_task_retired 且墓碑不变
        del_target = _create_task(self.store, OTHER_RUN_ID, "cable_loss")
        self.management.delete_task(DeleteResumeTaskRequest(stage_task_id=del_target))
        tomb_before = copy.deepcopy(self.store.tombstones)
        with self.assertRaises(ResumeManagementError) as retired_err:
            self.management.restart_task(
                _restart_request(
                    del_target, replacement_run_id="20261224T093400Z_retired"
                )
            )
        self.assertEqual(retired_err.exception.reason_code, "original_stage_task_retired")
        self.assertEqual(self.store.tombstones, tomb_before)

        # 2) reason_code=None 的 read_summary ResumeStoreError（如真库 _require_task 缺行） -> retired
        missing_dm_sid = self.store.seed(RUN_ID, "driver_mapping")
        for reason_code, expected in (
            (None, "original_stage_task_retired"),
            ("store_corrupt", "original_stage_task_unavailable"),
        ):
            with self.subTest(reason_code=reason_code):
                with patch.object(
                    self.store,
                    "read_summary",
                    side_effect=ResumeStoreError("injected", reason_code=reason_code),
                ):
                    self.repo.create_run_calls.clear()
                    with self.assertRaises(ResumeManagementError) as caught:
                        self.management.restart_task(
                            _restart_request(
                                missing_dm_sid,
                                stage="driver_mapping",
                                replacement_run_id="20261224T093412Z_missing",
                            )
                        )
                    self.assertEqual(caught.exception.reason_code, expected)
                    self.assertEqual(self.repo.create_run_calls, [])
        self.assertEqual(self.store.tombstones, tomb_before)
        self._assert_no_new_run_dirs()

    def test_restart_original_config_or_hardware_unavailable_before_directory(self):
        for index, kind in enumerate(("missing_hw", "invalid_config", "missing_config")):
            with self.subTest(kind=kind):
                orig_run = f"20261224T0935{index:02d}Z_cfgbad"
                self.repo.seed_container(orig_run)
                store = self.store
                orig_sid_local = _create_task(store, orig_run, "cable_loss")
                if kind == "missing_hw":
                    self.repo.hardware_configs.pop(orig_run, None)
                elif kind == "missing_config":
                    self.repo.configs.pop(orig_run, None)
                else:
                    bad_payload = _valid_snapshot_config_payload(orig_run, CREATED_AT)
                    bad_payload["test_plan"] = dict(bad_payload["test_plan"])
                    bad_payload["test_plan"]["frequencies"] = []
                    self.repo.configs[orig_run] = bad_payload
                self.repo.create_run_calls.clear()
                with self.assertRaises(ResumeManagementError) as caught:
                    self.management.restart_task(
                        _restart_request(
                            orig_sid_local,
                            replacement_run_id="20261224T093599Z_cfgout",
                        )
                    )
                self.assertEqual(caught.exception.reason_code, "original_config_unavailable")
                self.assertEqual(self.repo.create_run_calls, [])
                self.assertFalse(
                    (self.runs_root / "20261224T093599Z_cfgout").exists()
                )
                store.retire_unfinished_task(orig_sid_local)

        # 校准正文摘要与引用不一致：锁内只读阶段即拒绝，不建任何新目录
        from dataclasses import replace as dc_replace

        orig_doc = self.store.frozen_documents[
            (self.orig_sid, FrozenDocumentKind.CALIBRATION)
        ]
        bad_doc = dc_replace(orig_doc, body=b'{"tampered": true}')
        self.repo.create_run_calls.clear()
        with patch.object(
            self.store, "read_frozen_document", return_value=bad_doc
        ):
            with self.assertRaises(ResumeManagementError) as cal_err:
                self.management.restart_task(
                    _restart_request(
                        self.orig_sid, replacement_run_id="20261224T093598Z_calbad"
                    )
                )
        self.assertEqual(cal_err.exception.reason_code, "original_stage_task_unavailable")
        self.assertEqual(self.repo.create_run_calls, [])
        self.assertFalse((self.runs_root / "20261224T093598Z_calbad").exists())

    def test_restart_created_at_utc_strictly_differs_from_future_original(self):
        # 即使原 created_at 晚于当前 clock（如时钟回拨），新 created_at 也严格晚于原 created_at 且为 UTC
        future_created = "2026-12-24T09:30:05Z"
        future_run = "20261224T093600Z_futureo"
        self.repo.seed_container(future_run, created_at=future_created)
        future_sid = f"{future_run}:cable_loss"
        req = CreateResumeTaskRequest(
            identity=StageTaskIdentity.create(future_run, "cable_loss"),
            grid=_grid(future_sid, "cable_loss"),
            created_at=future_created,
            frozen_documents=(_config_document(future_sid),),
        )
        self.store.create_task(req)
        detail = self.management.restart_task(
            _restart_request(
                future_sid, replacement_run_id="20261224T093601Z_futuren"
            )
        )
        self.assertTrue(detail.summary.created_at.endswith("Z"))
        self.assertEqual(detail.summary.created_at, "2026-12-24T09:30:06Z")
        self.assertGreater(detail.summary.created_at, future_created)

    def test_restart_fault_compensation_matrix_outside_all_locks(self):
        from application.run_service import RunIntegrityError

        before_orig = self.store.load_task(self.orig_sid)
        before_sibling = self.store.load_task(self.sibling_sid)
        before_tree = _tree_bytes(self.unrelated_dir)

        # 记录每次 discard_run 时的守卫/存储锁状态，证明补偿发生在所有守卫与存储锁退出之后
        real_discard = self.repo.discard_run
        discard_lock_snapshots: list[tuple[set[str], list[str]]] = []

        def spy_discard(run_id, *, expected_manifest=None):
            discard_lock_snapshots.append(
                (set(self.ownership._guarded), list(self.ownership.events))
            )
            self.assertEqual(
                self.ownership._guarded,
                set(),
                "补偿 discard_run 时不得仍持有任何会话守卫",
            )
            last_enter_idx = max(
                (i for i, e in enumerate(self.ownership.events) if e.startswith("storage_enter:")),
                default=-1,
            )
            last_exit_idx = max(
                (i for i, e in enumerate(self.ownership.events) if e.startswith("storage_exit:")),
                default=-1,
            )
            self.assertGreaterEqual(
                last_exit_idx, last_enter_idx, "补偿时存储锁必须已退出"
            )
            return real_discard(run_id, expected_manifest=expected_manifest)

        self.repo.discard_run = spy_discard
        try:
            # a) create_run 内部在产出目录前失败：无目录、不触发二次盲删
            with self.subTest(point="create_run_before_dir"):
                self.repo.faults["create_run"] = [RuntimeError("injected create_run pre-dir failure")]
                with self.assertRaisesRegex(RuntimeError, "injected create_run pre-dir"):
                    self.management.restart_task(
                        _restart_request(self.orig_sid, replacement_run_id="20261224T094000Z_fa")
                    )
                self.assertFalse((self.runs_root / "20261224T094000Z_fa").exists())

            # b) 硬件快照冻结写入后失败（create_run_snapshot 内部 _discard_created_run 补偿）
            with self.subTest(point="hardware_freeze_failure"):
                self.repo.faults["write_run_json"] = [OSError("injected hardware snapshot write failure")]
                with self.assertRaises(OSError) as hw_err:
                    self.management.restart_task(
                        _restart_request(self.orig_sid, replacement_run_id="20261224T094001Z_fb")
                    )
                self.assertIn("injected hardware snapshot write failure", str(hw_err.exception))
                self.assertFalse(isinstance(hw_err.exception, RunRepositoryBusyError))
                self.assertFalse((self.runs_root / "20261224T094001Z_fb").exists())
                self.assertIn("20261224T094001Z_fb", self.repo.discard_run_calls)

            # c) 新库 create_task 写入中途失败（先落部分数据再抛 RuntimeError） -> restart_task 锁外补偿
            with self.subTest(point="create_task_partial_write_failure"):
                partial_run = "20261224T094002Z_fc"

                def partial_factory(path: Path):
                    inner = self._restart_factory(path)

                    class _PartialFailStore:
                        def __getattr__(self, name):
                            return getattr(inner, name)

                        def create_task(self, req):
                            inner.create_task(req)  # 模拟已部分落库后抛错
                            raise RuntimeError("injected create_task mid-write failure")

                    return _PartialFailStore()

                self.management.restart_store_factory = partial_factory
                try:
                    with self.assertRaisesRegex(RuntimeError, "injected create_task mid-write failure"):
                        self.management.restart_task(
                            _restart_request(self.orig_sid, replacement_run_id=partial_run)
                        )
                finally:
                    self.management.restart_store_factory = self._restart_factory
                self.assertFalse((self.runs_root / partial_run).exists())
                self.assertIn(partial_run, self.repo.discard_run_calls)

            # d) create_task 成功后 verify_stage_task_config_snapshot 前/中失败
            for verify_point in ("before_verify", "during_verify"):
                with self.subTest(point=verify_point):
                    v_run = f"20261224T09401{0 if verify_point == 'before_verify' else 1}Z_vfy"
                    expected_exc = RunIntegrityError(f"injected verify failure {verify_point}")
                    if verify_point == "before_verify":
                        # create_task 包装器在 create_task 返回后立即抛错（进入 verify 之前）
                        def failing_after_create_factory(path: Path, _inner_f=self._restart_factory):
                            inner = _inner_f(path)

                            class _AfterCreateFailStore:
                                def __getattr__(self, name):
                                    return getattr(inner, name)

                                def create_task(self, req):
                                    inner.create_task(req)
                                    raise RuntimeError(f"injected failure after create_task {v_run}")

                            return _AfterCreateFailStore()

                        self.management.restart_store_factory = failing_after_create_factory
                        patch_cm = None
                    else:
                        self.management.restart_store_factory = self._restart_factory
                        patch_cm = patch(
                            "application.resume.management_service.verify_stage_task_config_snapshot",
                            side_effect=expected_exc,
                        )
                    try:
                        if patch_cm is not None:
                            with patch_cm:
                                with self.assertRaises(RunIntegrityError):
                                    self.management.restart_task(
                                        _restart_request(self.orig_sid, replacement_run_id=v_run)
                                    )
                        else:
                            with self.assertRaisesRegex(RuntimeError, "injected failure after create_task"):
                                self.management.restart_task(
                                    _restart_request(self.orig_sid, replacement_run_id=v_run)
                                )
                    finally:
                        self.management.restart_store_factory = self._restart_factory
                    self.assertFalse(
                        (self.runs_root / v_run).exists(),
                        f"{verify_point} 失败补偿后新目录必须已删除",
                    )
        finally:
            self.repo.discard_run = real_discard

        self.assertEqual(len(discard_lock_snapshots) >= 4, True)
        self._assert_original_and_unrelated_unchanged(self.orig_sid, before_orig, before_tree)
        self.assertEqual(self.store.load_task(self.sibling_sid), before_sibling)

    def test_restart_compensation_refuses_started_or_wrong_owner_and_keeps_scene(self):
        before_orig = self.store.load_task(self.orig_sid)
        before_tree = _tree_bytes(self.unrelated_dir)

        # Case A: 补偿前 manifest 被篡改为 RUNNING
        run_a = "20261224T094100Z_tamprun"

        def factory_tamper_run(path: Path):
            inner = self._restart_factory(path)
            run_id = Path(path).parent.name
            real_manifest = self.repo.manifests[run_id]
            self.repo.manifests[run_id] = dc_replace_manifest(real_manifest, status=RunStatus.RUNNING)
            inner.create_task_called = True

            class _Store:
                def __getattr__(self, name):
                    return getattr(inner, name)

                def create_task(self, req):
                    raise RuntimeError("injected failure with RUNNING manifest")

            return _Store()

        with self.assertRaisesRegex(RuntimeError, "injected failure with RUNNING manifest") as caught_a:
            with patch.object(
                self.management,
                "restart_store_factory",
                factory_tamper_run,
            ):
                self.management.restart_task(
                    _restart_request(self.orig_sid, replacement_run_id=run_a)
                )
        self.assertTrue((self.runs_root / run_a / "manifest.json").is_file(), "RUNNING 现场必须保留")
        notes_a = "\n".join(getattr(caught_a.exception, "__notes__", []))
        self.assertIn("已保留现场", notes_a)
        self.assertIn(str(self.runs_root / run_a), notes_a)
        # 不残留内存 manifest 被覆盖影响后续子用例
        self.repo.manifests.pop(run_a, None)
        import shutil

        shutil.rmtree(self.runs_root / run_a)

        # Case B: 某阶段被改为非 PENDING（例如 RUNNING）
        run_b = "20261224T094101Z_tampstg"

        def factory_tamper_stage(path: Path):
            inner = self._restart_factory(path)
            from domain.run.models import StageRecord, StageStatus

            m = self.repo.manifests[run_b]
            stages = dict(m.stages)
            stages["amplifier"] = StageRecord(name="amplifier", status=StageStatus.RUNNING, started_at=CREATED_AT)
            self.repo.manifests[run_b] = dc_replace_manifest(m, stages=stages)

            class _Store:
                def __getattr__(self, name):
                    return getattr(inner, name)

                def create_task(self, req):
                    raise RuntimeError("injected failure with started stage")

            return _Store()

        with self.assertRaisesRegex(RuntimeError, "injected failure with started stage") as caught_b:
            with patch.object(self.management, "restart_store_factory", factory_tamper_stage):
                self.management.restart_task(
                    _restart_request(self.orig_sid, replacement_run_id=run_b)
                )
        self.assertTrue((self.runs_root / run_b / "manifest.json").is_file(), "非 PENDING 阶段现场必须保留")
        self.assertIn("已保留现场", "\n".join(getattr(caught_b.exception, "__notes__", [])))
        self.repo.manifests.pop(run_b, None)
        shutil.rmtree(self.runs_root / run_b)

        # Case C: 补偿时 load_manifest 返回 manifest.run_id 不符（归属不明）
        run_c = "20261224T094102Z_tampown"
        real_load_manifest = self.repo.load_manifest

        def fake_load_manifest(rid):
            m = real_load_manifest(rid)
            if rid == run_c and Path(self.repo.layout(rid).manifest_path).is_file():
                return dc_replace_manifest(m, run_id=OTHER_RUN_ID)
            return m

        with patch.object(self.repo, "load_manifest", side_effect=fake_load_manifest):
            with patch.object(
                self.management,
                "restart_store_factory",
                lambda p: (_ for _ in ()).throw(RuntimeError("injected factory failure after snapshot")),
            ):
                with self.assertRaises(ResumeManagementError) as caught_c:
                    self.management.restart_task(
                        _restart_request(self.orig_sid, replacement_run_id=run_c)
                    )
        self.assertEqual(
            caught_c.exception.reason_code, "restart_store_unavailable"
        )
        self.assertIsInstance(caught_c.exception.__cause__, RuntimeError)
        self.assertIn("injected factory failure after snapshot", str(caught_c.exception))
        self.assertTrue((self.runs_root / run_c / "manifest.json").is_file(), "归属不符现场必须保留")
        self.assertIn("已保留现场", "\n".join(getattr(caught_c.exception, "__notes__", [])))
        # run_c 目录未被删除，且 OTHER_RUN_ID 完全未被误删
        self.assertTrue((self.runs_root / run_c).is_dir())
        self._assert_original_and_unrelated_unchanged(self.orig_sid, before_orig, before_tree)

    def test_ast_probes_restart_no_self_store_write_no_forbidden_imports(self):
        import ast
        import textwrap

        tree = ast.parse(inspect.getsource(ms_module))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotIn(alias.name.split(".")[0], {"sqlite3", "infrastructure"})
            elif isinstance(node, ast.ImportFrom) and node.module:
                self.assertNotIn(node.module.split(".")[0], {"sqlite3", "infrastructure"})
            elif isinstance(node, ast.Attribute):
                self.assertNotEqual(node.attr, "database_path")

        restart_src = textwrap.dedent(inspect.getsource(ResumeManagementService.restart_task))
        restart_tree = ast.parse(restart_src)
        # restart_task 自身不引用 self.store，也不直接持有 runs.lock
        for node in ast.walk(restart_tree):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "self":
                self.assertNotEqual(node.attr, "store")

        # AST 断言真正 create_run_snapshot 与 discard_unstarted_run 调用发生在 with 守卫块之外
        with_nodes = [n for n in ast.walk(restart_tree) if isinstance(n, ast.With)]
        for w in with_nodes:
            for sub in ast.walk(w):
                if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name):
                    self.assertNotIn(sub.func.id, {"create_run_snapshot", "discard_unstarted_run"})
        called_names = {
            sub.func.id for sub in ast.walk(restart_tree)
            if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name)
        }
        self.assertIn("create_run_snapshot", called_names)
        comp_tree = ast.parse(textwrap.dedent(inspect.getsource(ResumeManagementService._compensate_failed_restart)))
        self.assertTrue(
            any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "discard_unstarted_run" for n in ast.walk(comp_tree))
        )
        self.assertEqual(self.instrument.calls, [])


def dc_replace_manifest(manifest, **changes):
    return replace(manifest, **changes)


class WholeRunDeletionS14fTests(unittest.TestCase):
    """S1.4f：整运行独立历史授权链与阶段删除严格分离、会话所有权预检与硬锁防线。"""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "runs"
        self.repo = RunRepository(self.root)
        self.ownership = ResumeSessionOwnership(self.root)
        self.instrument = FakeInstrumentRecorder()

    def _make_run(self, run_id: str, stages=("cable_loss", "amplifier")):
        layout, _ = self.repo.create_run({"demo": run_id}, run_id=run_id)
        store = SqliteResumeStore.for_production(layout.resume_store_path)
        sids = [_create_task(store, run_id, stage) for stage in stages]
        return layout, store, sids

    def test_signatures_and_ast_dual_entry_separation(self) -> None:
        from application.ports.gui_data_service import (
            RunDeletionPort,
            RunHistoryServicePort,
        )
        from application.ports.resume_management import ResumeManagementPort

        sig_delete_run = inspect.signature(RunDeletionPort.delete_run)
        self.assertEqual(list(sig_delete_run.parameters), ["self", "run_id"])
        sig_hist_delete = inspect.signature(RunHistoryService.delete_runs)
        self.assertEqual(list(sig_hist_delete.parameters), ["self", "run_ids"])
        sig_port_delete = inspect.signature(RunHistoryServicePort.delete_runs)
        self.assertEqual(list(sig_port_delete.parameters), ["self", "run_ids"])
        sig_mgmt_delete = inspect.signature(ResumeManagementService.delete_task)
        self.assertEqual(list(sig_mgmt_delete.parameters), ["self", "request"])
        self.assertEqual(
            list(inspect.signature(RunHistoryService.__init__).parameters),
            ["self", "statuses", "archival", "locations", "deletions", "results", "session_ownership"],
        )
        sig_repo_discard = inspect.signature(RunRepository.discard_run)
        self.assertEqual(
            list(sig_repo_discard.parameters), ["self", "run_id", "expected_manifest"]
        )

        for cls in (RunDeletionPort, RunHistoryService, RunHistoryServicePort, ResumeManagementService):
            for forbidden in ("delete_run_container", "run_deletions"):
                self.assertNotIn(forbidden, dir(cls))
        self.assertNotIn("delete_run", dir(ResumeManagementPort))
        self.assertNotIn("retire_unfinished_task", dir(RunDeletionPort))

        import ast as _ast
        from pathlib import Path as _Path

        repo_root = _Path(__file__).resolve().parents[1]
        # 1) run_history_service.py 不导入 ResumeManagementPort / retire_unfinished_task / sqlite3。
        history_tree = _ast.parse(
            (repo_root / "application" / "run_history_service.py").read_text(encoding="utf-8")
        )
        history_names = {
            node.attr if isinstance(node, _ast.Attribute) else node.id
            for node in _ast.walk(history_tree)
            if isinstance(node, (_ast.Attribute, _ast.Name))
        }
        history_imports = [
            node.module or ""
            for node in _ast.walk(history_tree)
            if isinstance(node, _ast.ImportFrom)
        ]
        self.assertFalse(any("resume_management" in mod for mod in history_imports), history_imports)
        self.assertNotIn("ResumeManagementPort", history_names)
        self.assertNotIn("retire_unfinished_task", history_names)
        self.assertNotIn("sqlite3", history_imports)

        # 2) RunDeletionPort 类节点不引用 ResumeManagementPort。
        gui_tree = _ast.parse(
            (repo_root / "application" / "ports" / "gui_data_service.py").read_text(encoding="utf-8")
        )
        run_del_class = next(
            node for node in gui_tree.body
            if isinstance(node, _ast.ClassDef) and node.name == "RunDeletionPort"
        )
        rd_names = {
            node.attr if isinstance(node, _ast.Attribute) else node.id
            for node in _ast.walk(run_del_class)
            if isinstance(node, (_ast.Attribute, _ast.Name))
        }
        self.assertNotIn("ResumeManagementPort", rd_names)

        # 3) management_service.py delete_task 函数不引用整运行删除链。
        mgmt_source = inspect.getsource(ResumeManagementService.delete_task)
        for forbidden in (
            "RunDeletionPort",
            "FileRunDeletion",
            "discard_run",
            "run_deletions",
            "RunHistoryService",
            "delete_run",
        ):
            self.assertNotIn(forbidden, mgmt_source)
        self.assertIn("retire_unfinished_task", mgmt_source)

    def test_independent_history_chain_and_stage_delete_do_not_borrow_each_other(self) -> None:
        from application.dto.run_deletion import RunDeletionFailure
        from infrastructure.persistence.run_deletion import FileRunDeletion

        layout_a, store_a, sids_a = self._make_run(RUN_ID)
        other_id = OTHER_RUN_ID
        layout_b, store_b, sids_b = self._make_run(other_id)

        # 在 RUN_A 登记正式结果文件引用（整运行删除确认覆盖全部阶段/结果/产物）。
        result_file = layout_a.results_dir / "cable_loss_result.json"
        result_file.write_text('{"formal": true}', encoding="utf-8")
        self.repo.register_file(RUN_ID, result_file)

        runs_lock = run_lock_identity(self.root, RUN_ID).control_directory / "runs.lock"
        runs_lock_bytes = runs_lock.read_bytes()
        calls: list[tuple[str, str]] = []

        real_frd = FileRunDeletion.delete_run
        real_discard = RunRepository.discard_run

        def trace_frd(self_arg, run_id):
            calls.append(("FileRunDeletion.delete_run", run_id))
            return real_frd(self_arg, run_id)

        def trace_discard(self_arg, run_id, *args, **kwargs):
            calls.append(("RunRepository.discard_run", run_id))
            return real_discard(self_arg, run_id, *args, **kwargs)

        # 整运行删除链绝不调用阶段删除原语与 ResumeManagementPort.delete_task。
        with patch.object(
            SqliteResumeStore,
            "retire_unfinished_task",
            side_effect=AssertionError("整运行删除不得借用 retire_unfinished_task"),
        ), patch.object(
            ResumeManagementService,
            "delete_task",
            side_effect=AssertionError("整运行删除不得借用管理 delete_task"),
        ), patch.object(FileRunDeletion, "delete_run", trace_frd), patch.object(
            RunRepository, "discard_run", trace_discard
        ):
            statuses = SimpleNamespace(
                list_run_summaries=lambda: [
                    SimpleNamespace(run_id=RUN_ID, run_status=RunStatus.CREATED),
                    SimpleNamespace(run_id=other_id, run_status=RunStatus.CREATED),
                ]
            )
            service = RunHistoryService(
                statuses=statuses,
                deletions=FileRunDeletion(runs=self.repo),
                session_ownership=self.ownership,
            )
            outcome = service.delete_runs([RUN_ID])

        self.assertEqual(outcome.deleted_run_ids, (RUN_ID,))
        self.assertEqual(outcome.failures, ())
        self.assertEqual(
            calls,
            [("FileRunDeletion.delete_run", RUN_ID), ("RunRepository.discard_run", RUN_ID)],
        )
        self.assertFalse(layout_a.run_directory.exists(), "整运行删除移除整个容器")
        self.assertTrue(layout_b.run_directory.is_dir())
        self.assertEqual(runs_lock.read_bytes(), runs_lock_bytes)

        # 独立授权且协议标识统一 pg01-run-deletion-v2，事件仅 run_delete_intent/run_delete_result。
        identity = run_lock_identity(self.root, RUN_ID)
        records = [
            r for _p, r in iter_operations(identity)
            if r.get("run_id") == RUN_ID and r["event"].startswith("run_delete")
        ]
        self.assertEqual(len(records), 2)
        self.assertEqual(len({r["operation_id"] for r in records}), 1)
        for record in records:
            self.assertEqual(
                record["details"].get("protocol", "pg01-run-deletion-v2"),
                "pg01-run-deletion-v2",
            )
            self.assertIn(record["event"], {"run_delete_intent", "run_delete_result"})

        # 反向：阶段删除只走 retire_unfinished_task，绝不调用 FileRunDeletion/discard_run/delete_runs。
        target_sid = sids_b[0]
        sibling_sid = sids_b[1]
        mgmt_layout = layout_b
        mgmt_store = SqliteResumeStore.for_production(mgmt_layout.resume_store_path)
        mgmt = ResumeManagementService(
            mgmt_store,
            ownership=self.ownership,
            storage_locks=self.repo,
            run_repository=self.repo,
            resume_store_factory=lambda p: SqliteResumeStore(
                Path(p), journal_mode="WAL", create_schema=False
            ),
            restart_store_factory=lambda p: SqliteResumeStore(
                Path(p), journal_mode="WAL", create_schema=True
            ),
        )
        manifest_before = mgmt_layout.manifest_path.read_bytes()
        with patch.object(
            FileRunDeletion,
            "delete_run",
            side_effect=AssertionError("阶段删除不得调用 FileRunDeletion"),
        ), patch.object(
            RunRepository,
            "discard_run",
            side_effect=AssertionError("阶段删除不得调用 discard_run"),
        ), patch.object(
            RunHistoryService,
            "delete_runs",
            side_effect=AssertionError("阶段删除不得调用 delete_runs"),
        ):
            mgmt.delete_task(DeleteResumeTaskRequest(stage_task_id=target_sid))
        self.assertTrue(mgmt_layout.run_directory.is_dir(), "阶段删除保留容器目录")
        self.assertEqual(mgmt_layout.manifest_path.read_bytes(), manifest_before)
        self.assertIsNotNone(mgmt_store.load_task(sibling_sid))
        from application.ports.resume_store import ResumeStoreError

        with self.assertRaises(ResumeStoreError):
            mgmt_store.load_task(target_sid)
        self.assertEqual(self.instrument.calls, [])

    def test_session_ownership_precheck_errors_and_hard_lock_defense_without_precheck(self) -> None:
        from application.dto.run_deletion import RunDeletionFailure, RunDeletionOutcome
        from infrastructure.persistence.run_deletion import FileRunDeletion

        layout_a, _store_a, _sids_a = self._make_run(RUN_ID)
        layout_b, _store_b, _sids_b = self._make_run(OTHER_RUN_ID)
        rid_c = "20261224T080002Z_thirdrun"
        layout_c, _store_c, _sids_c = self._make_run(rid_c)
        statuses = SimpleNamespace(
            list_run_summaries=lambda: [
                SimpleNamespace(run_id=RUN_ID, run_status=RunStatus.CREATED),
                SimpleNamespace(run_id=OTHER_RUN_ID, run_status=RunStatus.CREATED),
                SimpleNamespace(run_id=rid_c, run_status=RunStatus.CREATED),
            ]
        )

        class _PrecheckProbe:
            def is_session_active(self, run_id):
                if run_id == RUN_ID:
                    return True
                if run_id == OTHER_RUN_ID:
                    raise OSError("ownership probe I/O failure")
                return False

        before_a = _sha256(layout_a.manifest_path)
        before_b = _sha256(layout_b.manifest_path)
        service = RunHistoryService(
            statuses=statuses,
            deletions=FileRunDeletion(runs=self.repo),
            session_ownership=_PrecheckProbe(),
        )
        outcome = service.delete_runs([RUN_ID, OTHER_RUN_ID, rid_c])
        self.assertIsInstance(outcome, RunDeletionOutcome)
        self.assertEqual(outcome.deleted_run_ids, (rid_c,))
        self.assertEqual(tuple(f.run_id for f in outcome.failures), (RUN_ID, OTHER_RUN_ID))
        self.assertTrue(all(isinstance(f, RunDeletionFailure) for f in outcome.failures))
        self.assertIn("活动测量会话", outcome.failures[0].reason)
        self.assertIn("无法确认会话所有权", outcome.failures[1].reason)
        self.assertEqual(_sha256(layout_a.manifest_path), before_a)
        self.assertEqual(_sha256(layout_b.manifest_path), before_b)

        # session_ownership 预检报“未活动”（存在 TOCTOU 窗口），底层 discard_run 硬会话锁仍拒绝。
        class _InactiveLyingPrecheck:
            def is_session_active(self, run_id):
                return False

        for use_lease in (False, True):
            with self.subTest(use_lease=use_lease):
                guard = (
                    self.ownership.session(RUN_ID, _store_a)
                    if use_lease
                    else hold_session_lock(self.root, RUN_ID)
                )
                with guard:
                    service_hard = RunHistoryService(
                        statuses=statuses,
                        deletions=FileRunDeletion(runs=self.repo),
                        session_ownership=_InactiveLyingPrecheck(),
                    )
                    hard_outcome = service_hard.delete_runs([RUN_ID])
                    self.assertEqual(hard_outcome.deleted_run_ids, ())
                    self.assertEqual(len(hard_outcome.failures), 1)
                    self.assertEqual(hard_outcome.failures[0].run_id, RUN_ID)
                    # session_ownership=None 同样拒绝。
                    service_none = RunHistoryService(
                        statuses=statuses,
                        deletions=FileRunDeletion(runs=self.repo),
                        session_ownership=None,
                    )
                    none_outcome = service_none.delete_runs([RUN_ID])
                    self.assertEqual(none_outcome.deleted_run_ids, ())
                    self.assertEqual(len(none_outcome.failures), 1)
                self.assertTrue(layout_a.run_directory.is_dir())
                self.assertEqual(_sha256(layout_a.manifest_path), before_a)
        self.assertEqual(self.instrument.calls, [])


if __name__ == "__main__":
    unittest.main()
