"""断点续测只读发现与所有权协调的管理写入服务（S1.4）。

边界与不变量：

- :class:`ResumeDiscoveryService` 只依赖只读存档端口，不取得测量会话锁、不写任何
  行、不导入仪器/基础设施模块；它只反映已持久化的事实，不自行推断异常退出。
- 异常退出推断只在成功取得会话排他所有权之后发生
  （:func:`reconcile_unclosed_attempts`）：未关闭尝试关闭为 ``INTERRUPTED``，
  时间未知写 ``interrupted_at=None, time_known=False``，原因未知写
  ``kind=None, reason_known=False`` 且 ``abnormal=True``，点与进度保持最后成功提交。
- :class:`ResumeManagementService` 实现 S1.1 冻结的 ``ResumeManagementPort``，并按
  「会话排他守卫 -> 短存储锁 -> 存档事务」固定顺序协调所有权与存储锁；活动会话持有时
  继续与删除立即被拒绝。所有入口均不依赖仪器端口，不触发上电、射频或自动续测。
"""

from __future__ import annotations

from contextlib import AbstractContextManager, ExitStack, nullcontext
from datetime import datetime, timezone
from typing import Any, Callable, Iterable

from application.dto.resume import (
    DeleteResumeTaskRequest,
    FrozenDocument,
    FrozenDocumentKind,
    RenameResumeTaskRequest,
    RestartResumeTaskRequest,
    ResumeSafetyCheckRequest,
    ResumeTaskDetail,
    ResumeTaskSummary,
    evaluate_resume_safety_check,
)
from application.errors import ConfigurationError
from application.ports.resume_management import (
    ResumeDiscoveryPort,
    ResumeManagementPort,
)
from application.ports.resume_store import (
    ResumeReadOnlyStorePort,
    ResumeStoreError,
    ResumeStorePort,
)
from application.ports.run_repository import (
    RunStorageLockPort,
    SessionOwnershipPort,
)
from domain.resume.models import (
    AttemptOutcome,
    AttemptRecord,
    InterruptionRecord,
    PlannedMeasurementGrid,
    ResumeContractError,
    ResumeEvent,
    ResumeFacts,
    ResumeLifecycleState,
    ResumeStartPosition,
    TaskDeliveryStatus,
    determine_resume_start,
    evaluate_resume_transition,
    parse_stage_task_id,
    validate_run_id_for_resume,
)


def _utc_now_text() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class ResumeManagementError(ConfigurationError):
    """管理写入请求被拒绝；保留机器可读 ``reason_code`` 与可选安全阻断项。"""

    def __init__(
        self,
        message: str,
        *,
        reason_code: str,
        blocking_reasons: tuple[str, ...] = (),
    ) -> None:
        super().__init__(message)
        self.reason_code = reason_code
        self.blocking_reasons = tuple(blocking_reasons)


def reconcile_unclosed_attempts(
    store: ResumeStorePort,
    run_id: str,
    *,
    stage_task_id: str | None = None,
) -> tuple[AttemptRecord, ...]:
    """在已持有 ``run_id`` 会话排他所有权的前提下，关闭遗留未结束尝试。

    只有调用方成功取得会话排他锁后才允许调用：此时其它进程不可能仍在该运行容器上
    持有测量会话，因此库内仍为 ``ACTIVE`` 的尝试属于异常退出遗留。每次关闭仅写目标
    阶段任务的尝试与中断行，不改变点、进度、完成标记或其它阶段任务的任何行。
    已结束的尝试永不改写，重复调用幂等。
    """
    checked_run_id = validate_run_id_for_resume(run_id)
    closed: list[AttemptRecord] = []
    if stage_task_id is not None:
        target_run_id, _stage = parse_stage_task_id(stage_task_id)
        if target_run_id != checked_run_id:
            raise ValueError("stage_task_id 的 run_id 与目标会话容器不一致")
        stage_task_ids = [stage_task_id]
    else:
        stage_task_ids = [
            item.stage_task_id
            for item in sorted(
                (item for item in store.list_tasks() if item.run_id == checked_run_id),
                key=lambda item: item.stage_task_id,
            )
        ]
    for target_id in stage_task_ids:
        detail = store.load_task(target_id)
        active_attempts = [
            item for item in detail.attempts if item.outcome is AttemptOutcome.ACTIVE
        ]
        if not active_attempts:
            continue
        position = detail.summary.progress.last_committed
        for attempt in active_attempts:
            interruption = InterruptionRecord(
                stage_task_id=attempt.stage_task_id,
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
                stage_task_id=attempt.stage_task_id,
                attempt_id=attempt.attempt_id,
                started_at=attempt.started_at,
                ended_at=None,
                outcome=AttemptOutcome.INTERRUPTED,
                interruption=interruption,
            )
            store.save_attempt(attempt.stage_task_id, record)
            closed.append(record)
    return tuple(closed)


class ResumeDiscoveryService(ResumeDiscoveryPort):
    """只读发现/列举/加载服务：不取得会话锁、不写库、不依赖仪器端口。"""

    def __init__(
        self,
        store: ResumeReadOnlyStorePort | None = None,
        *,
        stores: (
            Iterable[ResumeReadOnlyStorePort]
            | Callable[[], Iterable[ResumeReadOnlyStorePort]]
            | None
        ) = None,
    ) -> None:
        if (store is None) == (stores is None):
            raise ValueError("ResumeDiscoveryService 必须且只能提供 store 或 stores 之一")
        self._store = store
        self._stores = stores

    def _iter_stores(self) -> tuple[ResumeReadOnlyStorePort, ...]:
        if self._store is not None:
            return (self._store,)
        source = self._stores() if callable(self._stores) else self._stores
        return tuple(source)  # type: ignore[misc]

    @staticmethod
    def _is_incomplete(summary: ResumeTaskSummary) -> bool:
        return (
            summary.delivery_status is not TaskDeliveryStatus.DELIVERED
            and summary.resume_state is not ResumeLifecycleState.DELETED
        )

    def list_incomplete_tasks(self) -> tuple[ResumeTaskSummary, ...]:
        """列出未完成/待交付阶段任务摘要；纯只读，不触发锁或任何仪器动作。"""
        rows: list[ResumeTaskSummary] = []
        seen: set[str] = set()
        for store in self._iter_stores():
            for summary in store.list_tasks():
                if summary.stage_task_id in seen or not self._is_incomplete(summary):
                    continue
                seen.add(summary.stage_task_id)
                rows.append(summary)
        rows.sort(key=lambda item: (item.created_at, item.stage_task_id))
        return tuple(rows)

    def _store_for_task(self, stage_task_id: str) -> ResumeReadOnlyStorePort:
        parse_stage_task_id(stage_task_id)
        if self._store is not None:
            return self._store
        last_error: ResumeStoreError | None = None
        for store in self._iter_stores():
            try:
                store.read_summary(stage_task_id)
            except ResumeStoreError as error:
                last_error = error
                continue
            return store
        if last_error is not None:
            raise ResumeStoreError(
                str(last_error),
                stage_task_id=stage_task_id,
                operation="load_task",
            ) from last_error
        raise ResumeStoreError(
            f"阶段任务不存在: {stage_task_id}",
            stage_task_id=stage_task_id,
            operation="load_task",
        )

    def load_task(self, stage_task_id: str) -> ResumeTaskDetail:
        """加载目标阶段任务只读明细，不取得会话锁、不改写任何行。"""
        return self._store_for_task(stage_task_id).load_task(stage_task_id)

    def read_frozen_document(
        self, stage_task_id: str, kind: FrozenDocumentKind
    ) -> FrozenDocument:
        """按库内正文只读恢复冻结配置/校准正文；来源路径变化或删除不影响结果。"""
        return self._store_for_task(stage_task_id).read_frozen_document(stage_task_id, kind)


class ResumeManagementService(ResumeManagementPort):
    """管理写入服务：实现 S1.1 冻结 ``ResumeManagementPort`` 并协调所有权/存储锁。"""

    def __init__(
        self,
        store: ResumeStorePort,
        *,
        ownership: SessionOwnershipPort,
        storage_locks: RunStorageLockPort | None = None,
        run_deletions: Any = None,
        store_for_run: Callable[[str], ResumeStorePort] | None = None,
        clock: Callable[[], str] | None = None,
    ) -> None:
        for name, method in (
            ("store.save_attempt", getattr(store, "save_attempt", None)),
            ("store.retire_unfinished_task", getattr(store, "retire_unfinished_task", None)),
            ("store.create_task", getattr(store, "create_task", None)),
            ("store.update_display_name", getattr(store, "update_display_name", None)),
            ("ownership.hold_session_guard", getattr(ownership, "hold_session_guard", None)),
            ("ownership.is_session_active", getattr(ownership, "is_session_active", None)),
        ):
            if not callable(method):
                raise TypeError(f"{name} 不可用，管理服务端口未满足")
        if storage_locks is not None and not callable(
            getattr(storage_locks, "hold_storage_lock", None)
        ):
            raise TypeError("storage_locks 必须提供 hold_storage_lock()")
        if run_deletions is not None and not callable(
            getattr(run_deletions, "delete_run", None)
        ):
            raise TypeError("run_deletions 必须提供 delete_run(run_id)")
        if store_for_run is not None and not callable(store_for_run):
            raise TypeError("store_for_run 必须是可调用对象或 None")
        self.store = store
        self.ownership = ownership
        self.storage_locks = storage_locks
        self.run_deletions = run_deletions
        self._store_for_run = store_for_run
        self._clock = clock if clock is not None else _utc_now_text

    def _store(self, run_id: str) -> ResumeStorePort:
        if self._store_for_run is not None:
            return self._store_for_run(run_id)
        return self.store

    def _storage_context(
        self, run_id: str, operation: str
    ) -> AbstractContextManager[Any]:
        if self.storage_locks is None:
            return nullcontext()
        return self.storage_locks.hold_storage_lock(run_id, operation=operation)

    def rename_task(self, request: RenameResumeTaskRequest) -> ResumeTaskSummary:
        """在会话守卫与存储锁内命名目标阶段任务；不触碰仪器。"""
        if not isinstance(request, RenameResumeTaskRequest):
            raise TypeError("request 必须是 RenameResumeTaskRequest")
        run_id, _stage = parse_stage_task_id(request.stage_task_id)
        with self.ownership.hold_session_guard(
            run_id, timeout=0.0, operation="resume_rename"
        ):
            with self._storage_context(run_id, "resume_rename"):
                return self._store(run_id).update_display_name(
                    request.stage_task_id, request.new_name
                )

    def delete_task(self, request: DeleteResumeTaskRequest) -> None:
        """只删除目标未完成阶段任务，持久墓碑防复用；不伪造 STOP、不自行重整 ACTIVE。"""
        if not isinstance(request, DeleteResumeTaskRequest):
            raise TypeError("request 必须是 DeleteResumeTaskRequest")
        run_id, _stage = parse_stage_task_id(request.stage_task_id)
        with self.ownership.hold_session_guard(
            run_id, timeout=0.0, operation="resume_delete_task"
        ):
            with self._storage_context(run_id, "resume_delete_task"):
                target_store = self._store(run_id)
                try:
                    target_store.retire_unfinished_task(request.stage_task_id)
                except ResumeStoreError as error:
                    raise ResumeManagementError(
                        str(error),
                        reason_code=error.reason_code or "store_rejected",
                    ) from error

    def restart_task(self, request: RestartResumeTaskRequest) -> ResumeTaskDetail:
        """以新阶段任务身份重新开始；原阶段任务存档与进度保持不变。"""
        if not isinstance(request, RestartResumeTaskRequest):
            raise TypeError("request 必须是 RestartResumeTaskRequest")
        original_run_id, _ = parse_stage_task_id(request.original_stage_task_id)
        replacement_run_id = request.replacement.identity.run_id
        # 只读确认原任务存在；原任务存档不写不改。
        self._store(original_run_id).read_summary(request.original_stage_task_id)
        with ExitStack() as stack:
            for guarded_run_id in sorted({original_run_id, replacement_run_id}):
                stack.enter_context(
                    self.ownership.hold_session_guard(
                        guarded_run_id, timeout=0.0, operation="resume_restart_task"
                    )
                )
                stack.enter_context(
                    self._storage_context(guarded_run_id, "resume_restart_task")
                )
            return self._store(replacement_run_id).create_task(request.replacement)

    def continue_task(
        self,
        request: ResumeSafetyCheckRequest | str,
        *,
        resume_start: ResumeStartPosition | None = None,
        grid: PlannedMeasurementGrid | None = None,
    ) -> ResumeStartPosition:
        """显式继续的所有权/安全门/状态机授权入口；不执行任何仪器动作。

        先取得会话排他守卫（活动会话立即拒绝），再在守卫内识别异常退出并核对显式
        继续安全检查与冻结生命周期转换；全部通过后返回授权续测起点供后续安全门与
        会话启动步骤（S3.1/S3.2）在持有会话租约时消费。
        """
        if isinstance(request, ResumeSafetyCheckRequest):
            stage_task_id = request.stage_task_id
            safety_request = request
        elif isinstance(request, str):
            parse_stage_task_id(request)
            stage_task_id = request
            safety_request = None
        else:
            raise TypeError("request 必须是 ResumeSafetyCheckRequest 或 stage_task_id")

        run_id, _stage = parse_stage_task_id(stage_task_id)
        # 会话所有权守卫始终最先取得：活动会话持有期间直接拒绝，不评估网格或仪器。
        with self.ownership.hold_session_guard(
            run_id, timeout=0.0, operation="resume_continue"
        ):
            with self._storage_context(run_id, "resume_continue"):
                target_store = self._store(run_id)
                reconcile_unclosed_attempts(target_store, run_id)
                summary = target_store.read_summary(stage_task_id)
                checked_at = self._clock()
                if safety_request is None:
                    # 未携带显式用户继续确认的请求一律拒绝，绝不静默续测。
                    safety_request = ResumeSafetyCheckRequest(
                        stage_task_id=stage_task_id,
                        explicit_user_continue=False,
                        instrument_connection_verified=False,
                        wiring_confirmed=False,
                        power_confirmed=False,
                        configuration_confirmed=False,
                        calibration_confirmed=False,
                        communication_recovered=False,
                        protection_cause_cleared=False,
                        device_actual_safety_confirmed=False,
                    )
                safety = evaluate_resume_safety_check(
                    safety_request, checked_at=checked_at
                )
                if not safety.passed:
                    raise ResumeManagementError(
                        "续测前安全检查未通过: " + ", ".join(safety.blocking_reasons),
                        reason_code="safety_check_failed",
                        blocking_reasons=safety.blocking_reasons,
                    )

                protection = summary.protection
                next_round = summary.progress.scan_round + 1
                if protection is not None and protection.triggered_round is not None:
                    next_round = max(next_round, protection.triggered_round + 1)
                start_position = resume_start
                if start_position is None and grid is not None:
                    try:
                        start_position = determine_resume_start(
                            stage_task_id,
                            grid,
                            summary.progress.markers,
                            next_scan_round=next_round,
                            protection=protection,
                        )
                    except ResumeContractError as error:
                        raise ResumeManagementError(
                            str(error), reason_code="resume_start_invalid"
                        ) from error
                if start_position is None:
                    raise ResumeManagementError(
                        "续测起点不可确定，需要提供恢复起点或冻结计划网格",
                        reason_code="resume_start_required",
                    )
                if start_position.stage_task_id != stage_task_id:
                    raise ResumeManagementError(
                        "续测起点不属于目标阶段任务", reason_code="stage_mismatch"
                    )

                protection_cleared = protection is None or (
                    not protection.active
                    and (not protection.triggered or protection.operator_cleared)
                )
                facts = ResumeFacts(
                    explicit_user_continue=safety_request.explicit_user_continue,
                    safety_check_passed=safety.passed,
                    protection_cleared=protection_cleared,
                    protection_active=protection.active if protection is not None else False,
                    protection_triggered_point=(
                        protection.triggered_point
                        if protection is not None and protection.triggered
                        else None
                    ),
                    resume_start_position=start_position,
                )
                decision = evaluate_resume_transition(
                    summary.resume_state,
                    ResumeEvent.CONTINUE,
                    facts,
                    stage_task_id=stage_task_id,
                )
                if not decision.allowed:
                    raise ResumeManagementError(
                        f"当前恢复状态不允许继续测量: {decision.reason_code}",
                        reason_code=decision.reason_code or "continue_rejected",
                    )
                return decision.rescan_start or start_position

    def delete_run_container(self, run_id: str) -> None:
        """经既有删除端口删除整个运行容器（单协议委托），活动会话拒绝。"""
        checked_run_id = validate_run_id_for_resume(run_id)
        if self.run_deletions is None:
            raise ResumeManagementError(
                "未装配运行删除端口，无法删除运行容器",
                reason_code="deletion_not_configured",
            )
        with self.ownership.hold_session_guard(
            checked_run_id, timeout=0.0, operation="resume_delete_container"
        ):
            self.run_deletions.delete_run(checked_run_id)


__all__ = [
    "ResumeDiscoveryService",
    "ResumeManagementError",
    "ResumeManagementService",
    "reconcile_unclosed_attempts",
]
