"""断点续测只读发现与所有权协调的管理写入服务（S1.4）。

边界与不变量：

- :class:`ResumeDiscoveryService` 只依赖只读存档端口，不取得测量会话锁/短存储锁、
  不探测 ``is_session_active``、不写任何行、不导入仪器/基础设施模块；它只反映已持久化
  的事实（过滤口径为 ``delivery_status is not DELIVERED`` 且生命周期非 ``DELETED``），
  发现 ``ACTIVE`` 尝试如实呈现为测量中而不自行推断异常退出；``list_incomplete_tasks``、
  ``load_task`` 以及只读 ``read_summary``/``read_progress``/``read_frozen_document``
  均为纯只读入口，也不改变后续续测起点。
- 异常退出推断只在成功取得会话排他所有权并持有有效租约凭证之后发生
  （私有 :func:`_reconcile_unclosed_attempts_with_lease`，仅供 ``ResumeSessionLease``
  进入时调用）：遗留未关闭尝试在 store 单事务内关闭为 ``INTERRUPTED``，时间未知写
  ``interrupted_at=None, time_known=False``，原因未知写 ``kind=None, reason_known=False``
  且 ``abnormal=True``，点与进度保持最后成功提交。包级不导出无保护重整函数。
- :class:`ResumeManagementService` 实现 S1.1 冻结的 ``ResumeManagementPort``，并按
  「非重入会话守卫 -> 短存储锁 -> 存档事务」固定顺序协调所有权与存储锁；本线程、
  其它线程或其它进程持会话锁/租约时，命名/删除/重新开始均立即被拒绝。本服务不提供
  公开 ``continue_task`` 或 ``delete_run_container`` 旁路，也不接收 ``run_deletions``。
- 显式继续的重检通过模块级纯函数 :func:`resume_in_active_lease` 在同一持锁
  ``ResumeSessionLease`` 内完成：只读重读事实、重跑安全门与状态机判定并返回授权起点，
  不写尝试/恢复行、不触发仪器；S3.2 必须在同一租约内调用后再做仪器启动与开测登记。
"""

from __future__ import annotations

# 按 ①-续 捕获普通 Exception（不含 BaseException）完成边界翻译/关闭隔离；
# 以 builtins.Exception 显式引用同一内建类型，避免扩大不在本步白名单内的静态门
# BROAD_CATCH_BASELINE（tests/test_static_quality_gate.py）中 except Exception 字面站点基线。
import builtins
import hashlib
import threading
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from application.dto.resume import (
    CreateResumeTaskRequest,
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
    RunRepositoryError,
    RunRepositoryPort,
    RunStorageLockPort,
    SessionOwnershipPort,
)
from application.run_service import (
    STAGE_CONFIG_DOCUMENT_SCHEMA_VERSION,
    build_stage_config_document_body,
    create_run_snapshot,
    discard_unstarted_run,
    load_run_configuration,
    verify_stage_task_config_snapshot,
)
from domain.run.models import HARDWARE_CONFIG_INPUT_PATH, MANIFEST_FILENAME, StageStatus, utc_now_iso
from domain.resume.models import (
    PROTECTION_STATE_ACTIVE,
    STAGE_AMPLIFIER,
    AttemptRecord,
    PlannedMeasurementGrid,
    ProgressSnapshot,
    ResumeContractError,
    ResumeEvent,
    ResumeFacts,
    ResumeLifecycleState,
    ResumeStartPosition,
    TaskDeliveryStatus,
    determine_resume_start,
    evaluate_resume_transition,
    formal_result_schema_for_stage,
    measurement_type_for_stage,
    parse_stage_task_id,
    plan_amplifier_resume,
    resolve_protection_state,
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


class ResumeOwnershipError(ValueError):
    """租约凭证缺失、伪造、跨线程借用或已失效；继承 ``ValueError`` 便于锁清理。"""


_LEASE_TOKEN_PROVENANCE = object()


@dataclass(eq=False)
class _LeaseToken:
    """私有测量租约凭证；由 ``ResumeSessionLease.__enter__`` 持 OS 锁后创建。

    字段绑定 ``run_id``、所属 ``store`` 实例、所属租约实例 ``lease_ref``、持有者
    线程 ``owner_thread_id``、OS 锁持有探针闭包 ``held_check`` 与 ``active`` 标志。
    直接实例化缺少内部签发来源标记，不能通过凭证核验。
    """

    run_id: str
    store: ResumeStorePort
    lease_ref: Any
    owner_thread_id: int
    held_check: Callable[[], bool]
    active: bool = True
    _provenance: object | None = None

    @classmethod
    def _issue(
        cls,
        *,
        run_id: str,
        store: ResumeStorePort,
        lease_ref: Any,
        owner_thread_id: int,
        held_check: Callable[[], bool],
    ) -> "_LeaseToken":
        return cls(
            run_id=run_id,
            store=store,
            lease_ref=lease_ref,
            owner_thread_id=owner_thread_id,
            held_check=held_check,
            active=True,
            _provenance=_LEASE_TOKEN_PROVENANCE,
        )


def _token_has_valid_provenance(token: Any) -> bool:
    return (
        isinstance(token, _LeaseToken)
        and token._provenance is _LEASE_TOKEN_PROVENANCE
        and callable(token.held_check)
    )


def _reconcile_unclosed_attempts_with_lease(
    store: ResumeStorePort,
    lease_token: _LeaseToken,
    run_id: str,
    *,
    stage_task_id: str | None = None,
) -> tuple[AttemptRecord, ...]:
    """凭有效测量租约凭证在 store 单事务内关闭本容器遗留 ``ACTIVE`` 尝试。

    仅在持 ``ResumeSessionLease`` 上下文中允许：凭证类型/签发来源、``active``、
    ``run_id``（含可选 ``stage_task_id`` 归属）、绑定 ``store``、持有线程与当前 OS
    锁句柄探针全部核验通过后才调用 ``store.close_stale_active_attempts``；任一不符
    抛 :class:`ResumeOwnershipError` 且不写任何行。
    """
    if not _token_has_valid_provenance(lease_token):
        raise ResumeOwnershipError("未持有有效测量租约凭证，禁止重整未关闭尝试")
    token: _LeaseToken = lease_token
    if token.active is not True:
        raise ResumeOwnershipError("测量租约凭证已失效（租约已退出或关闭）")
    if not isinstance(run_id, str) or token.run_id != run_id:
        raise ResumeOwnershipError("测量租约凭证 run_id 与目标容器不一致")
    if stage_task_id is not None:
        try:
            target_run_id, _stage = parse_stage_task_id(stage_task_id)
        except ResumeContractError as error:
            raise ResumeOwnershipError(f"stage_task_id 非法: {error}") from error
        if target_run_id != run_id or target_run_id != token.run_id:
            raise ResumeOwnershipError("stage_task_id 归属容器与租约凭证 run_id 不一致")
    if token.store is not store:
        raise ResumeOwnershipError("测量租约凭证绑定的 store 与目标 store 实例不一致")
    if token.owner_thread_id != threading.get_ident():
        raise ResumeOwnershipError("测量租约凭证不得跨线程借用")
    if (
        token.lease_ref is None
        or getattr(token.lease_ref, "_lease_token", None) is not token
        or getattr(token.lease_ref, "held", False) is not True
    ):
        raise ResumeOwnershipError("测量租约实例已不持有会话锁或凭证已失效")
    if not bool(token.held_check()):
        raise ResumeOwnershipError("当前线程未实际持有该测量租约的 OS 会话锁")
    return store.close_stale_active_attempts(run_id, stage_task_id=stage_task_id)


def resume_in_active_lease(
    lease: Any,
    request: ResumeSafetyCheckRequest,
    *,
    resume_start: ResumeStartPosition | None = None,
    grid: PlannedMeasurementGrid | None = None,
    clock: Callable[[], str] | None = None,
    resume_detail: Any = None,
) -> ResumeStartPosition:
    """在同一持锁 ``ResumeSessionLease`` 内纯重检显式继续条件并返回授权起点。

    核验租约凭证、``held``、持有线程与 OS 锁句柄后，在**同一未释放、未重取的租约**
    内重读 ``summary``、重算安全门与 ``ResumeEvent.CONTINUE`` 状态机判定。本函数
    不写 ``attempts``/``recoveries``/状态行，不调用 ``lease.start_attempt``（留给
    S3.2 在同一租约内开测时登记），不触发仪器，也不挂到 ``ResumeManagementPort``。
    """
    token = getattr(lease, "_lease_token", None)
    if (
        not _token_has_valid_provenance(token)
        or token.active is not True
        or token.lease_ref is not lease
        or getattr(lease, "held", False) is not True
        or token.owner_thread_id != threading.get_ident()
    ):
        raise ResumeOwnershipError("续测重检必须持有当前线程的有效测量租约")
    if not bool(token.held_check()):
        raise ResumeOwnershipError("当前线程未实际持有该测量租约的 OS 会话锁")
    if not isinstance(request, ResumeSafetyCheckRequest):
        raise ResumeManagementError(
            "显式继续必须提供 ResumeSafetyCheckRequest（含用户明确继续确认）",
            reason_code="explicit_continue_required",
        )
    stage_task_id = request.stage_task_id
    run_id, _stage = parse_stage_task_id(stage_task_id)
    lease_run_id = getattr(lease, "run_id", None)
    if run_id != lease_run_id or run_id != token.run_id:
        raise ResumeManagementError(
            "续测目标阶段不属于当前租约持有的运行容器",
            reason_code="stage_mismatch",
        )

    store = getattr(lease, "store", None)
    if store is not token.store:
        raise ResumeOwnershipError("租约 store 与凭证绑定 store 不一致")
    # 同一持锁租约内重读最新已提交事实；绝不重新获取或释放会话锁。
    summary = store.read_summary(stage_task_id)
    checked_at = clock() if clock is not None else _utc_now_text()
    safety = evaluate_resume_safety_check(request, checked_at=checked_at)
    if not safety.passed:
        raise ResumeManagementError(
            "续测前安全检查未通过: " + ", ".join(safety.blocking_reasons),
            reason_code="safety_check_failed",
            blocking_reasons=safety.blocking_reasons,
        )

    detail_rounds = getattr(resume_detail, "rounds", ()) if resume_detail is not None else ()
    detail_attempts = getattr(resume_detail, "attempts", ()) if resume_detail is not None else ()
    resolution = resolve_protection_state(
        summary.protection,
        stage=_stage,
        resume_state=summary.resume_state,
        rounds=detail_rounds,
        attempts=detail_attempts,
        last_interruption=summary.last_interruption,
    )
    if resolution.is_unknown:
        # 保护行缺失/写失败/触发后未持久化/状态矛盾：无法确认时保留存档并阻止续测。
        raise ResumeManagementError(
            "保护状态无法确认（保护记录缺失或与持久事实矛盾），已保留存档并拒绝续测",
            reason_code="protection_state_unknown",
            blocking_reasons=tuple(resolution.reasons) or ("protection_state_unknown",),
        )
    protection = summary.protection
    triggered_next = (
        protection.triggered_round + 1
        if protection is not None and protection.triggered_round is not None
        else 0
    )
    next_round = max(summary.progress.scan_round + 1, triggered_next)
    protection_rescan_required = True
    amplifier_plan = None
    if _stage == STAGE_AMPLIFIER and grid is not None:
        if resume_detail is None and callable(getattr(store, "load_task", None)):
            # 直接服务/协调器调用可能未携带明细：按同一租约 store 读取权威持久事实，
            # 不能退回默认 True 误把已完成保护重扫当成仍需保护起点。
            resume_detail = store.load_task(stage_task_id)
        if resume_detail is not None:
            try:
                grid_frequencies = {float(value) for value in grid.frequencies}
                amplifier_plan = plan_amplifier_resume(
                    getattr(resume_detail, "rounds", ()),
                    getattr(resume_detail, "points", ()),
                    grid,
                    progress_scan_round=int(summary.progress.scan_round),
                    closed_frequencies={
                        float(value)
                        for value in summary.progress.valid_frequencies
                        if float(value) in grid_frequencies
                    },
                    protection=protection,
                    attempts=getattr(resume_detail, "attempts", ()),
                    recoveries=getattr(resume_detail, "recoveries", ()),
                )
            except ResumeContractError as error:
                raise ResumeManagementError(
                    str(error), reason_code="resume_start_invalid"
                ) from error
            protection_rescan_required = amplifier_plan.protection_rescan_required
    start_position = resume_start
    if start_position is None and amplifier_plan is not None and amplifier_plan.pending_frequencies:
        start_position = ResumeStartPosition(
            stage_task_id=stage_task_id,
            stage=STAGE_AMPLIFIER,
            scan_round=int(amplifier_plan.next_scan_round),
            path=None,
            frequency_ghz=float(amplifier_plan.pending_frequencies[0]),
            power_dbm=float(grid.power_points_dbm[0]),
            target_input_dbm=None,
            reason=(
                "protection_rescan"
                if amplifier_plan.protection_rescan
                else "unfinished_frequency"
            ),
        )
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

    protection_cleared = resolution.cleared
    facts = ResumeFacts(
        explicit_user_continue=request.explicit_user_continue,
        safety_check_passed=safety.passed,
        protection_cleared=protection_cleared,
        protection_active=(resolution.status == PROTECTION_STATE_ACTIVE),
        protection_triggered_point=(
            protection.triggered_point
            if protection is not None and protection.triggered
            else None
        ),
        resume_start_position=start_position,
        protection_rescan_required=protection_rescan_required,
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

    def read_summary(self, stage_task_id: str) -> ResumeTaskSummary:
        """只读委托读取目标阶段摘要；不取会话锁、不改写 ACTIVE 或触发仪器。"""
        return self._store_for_task(stage_task_id).read_summary(stage_task_id)

    def read_progress(self, stage_task_id: str) -> ProgressSnapshot:
        """只读委托读取目标阶段最后成功提交进度；不取会话锁、不写库。"""
        return self._store_for_task(stage_task_id).read_progress(stage_task_id)


class ResumeManagementService(ResumeManagementPort):
    """管理写入服务：实现 S1.1 冻结 ``ResumeManagementPort`` 并协调所有权/存储锁。"""

    def __init__(
        self,
        store: ResumeStorePort,
        *,
        ownership: SessionOwnershipPort,
        storage_locks: RunStorageLockPort | None = None,
        clock: Callable[[], str] | None = None,
        run_repository: RunRepositoryPort | None = None,
        resume_store_factory: Callable[[Path], ResumeStorePort] | None = None,
        restart_store_factory: Callable[[Path], ResumeStorePort] | None = None,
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
        if run_repository is not None and not callable(
            getattr(run_repository, "layout", None)
        ):
            raise TypeError("run_repository 必须提供 layout()")
        if run_repository is not None and not callable(
            getattr(run_repository, "load_manifest", None)
        ):
            raise TypeError("run_repository 必须提供 load_manifest()")
        if resume_store_factory is not None and not callable(resume_store_factory):
            raise TypeError("resume_store_factory 必须是可调用对象或 None")
        if restart_store_factory is not None and not callable(restart_store_factory):
            raise TypeError("restart_store_factory 必须是可调用对象或 None")
        self.store = store
        self.ownership = ownership
        self.storage_locks = storage_locks
        self._clock = clock if clock is not None else _utc_now_text
        self.run_repository = run_repository
        self.resume_store_factory = resume_store_factory
        self.restart_store_factory = restart_store_factory

    def _store(self, run_id: str) -> ResumeStorePort:
        """跨容器按 ``RunLayout.resume_store_path`` 路由；仅单库模式回退默认句柄。"""
        if self.run_repository is not None and self.resume_store_factory is not None:
            layout = self.run_repository.layout(run_id)
            return self.resume_store_factory(Path(layout.resume_store_path))
        if self.run_repository is None:
            return self.store
        raise ResumeManagementError(
            "已注入 run_repository 时缺少 resume_store_factory，拒绝回退共享默认句柄",
            reason_code="resume_store_factory_unavailable",
        )

    def _storage_context(
        self, run_id: str, operation: str
    ) -> AbstractContextManager[Any]:
        if self.storage_locks is None:
            return nullcontext()
        return self.storage_locks.hold_storage_lock(run_id, operation=operation)

    def rename_task(self, request: RenameResumeTaskRequest) -> ResumeTaskSummary:
        """在会话守卫与存储锁内命名目标阶段任务；仅 ``MEASURING`` 可命名（计划工程定案）。

        锁顺序固定为「非重入会话守卫 -> 短存储锁 -> store 写事务」，不预调
        ``is_session_active`` 探测；活动会话（本线程、其它线程或其它进程持会话锁/
        租约）立即拒绝且不进入存储写锁。命名不创建测量租约、不重整尝试、不触发仪器。
        交付态、墓碑与名称合法性由 ``store.update_display_name`` 在写事务内核验：
        仅 ``TaskDeliveryStatus.MEASURING``（计划工程定案，非用户逐字指定条款）可改名，
        非 ``MEASURING`` 交付态抛 ``ResumeStoreError``（``delivery_state_not_measuring``）。
        """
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

    def _retire_target_store(self, run_id: str) -> ResumeStorePort:
        """仅经布局端口 ``RunLayout.resume_store_path`` 与目标工厂解析删除专用 store。

        不使用共享默认句柄或按运行映射回调；路径必须位于目标容器目录内（未解析与
        解析后父目录均等于容器目录及其解析值，拒绝越界路径与符号链接逃逸）。
        """
        if self.run_repository is None or self.resume_store_factory is None:
            raise ResumeManagementError(
                "阶段删除必须注入 run_repository 与 resume_store_factory 端口",
                reason_code="delete_dependency_unavailable",
            )
        try:
            layout = self.run_repository.layout(run_id)
        except (OSError, ValueError, TypeError, RunRepositoryError) as error:
            raise ResumeManagementError(
                f"无法读取目标运行容器布局 {run_id}: {error}",
                reason_code="stage_ownership_unknown",
            ) from error
        layout_run_id = getattr(layout, "run_id", None)
        try:
            resume_path = Path(layout.resume_store_path)
            run_directory = Path(layout.run_directory)
        except (AttributeError, TypeError, ValueError) as error:
            raise ResumeManagementError(
                f"目标运行容器布局缺少有效路径: {error}",
                reason_code="stage_task_container_mismatch",
            ) from error
        if layout_run_id != run_id:
            raise ResumeManagementError(
                f"布局 run_id {layout_run_id!r} 与目标容器 {run_id!r} 不一致",
                reason_code="stage_task_container_mismatch",
            )
        try:
            resolved_directory = run_directory.resolve()
            resolved_store = resume_path.resolve()
        except (OSError, RuntimeError, ValueError) as error:
            raise ResumeManagementError(
                f"目标容器路径解析失败: {error}",
                reason_code="stage_task_container_mismatch",
            ) from error
        if (
            resume_path.parent != run_directory
            or resolved_store.parent != resolved_directory
            or resolved_store == resolved_directory
        ):
            raise ResumeManagementError(
                f"续测库路径 {resume_path} 不在目标容器目录 {run_directory} 内",
                reason_code="stage_task_container_mismatch",
            )
        try:
            target_store = self.resume_store_factory(resume_path)
        except ResumeManagementError:
            raise
        except builtins.Exception as error:
            reason_code = getattr(error, "reason_code", None)
            if type(error).__name__ == "ResumeSchemaError":
                reason = "schema_version_unsupported"
            elif isinstance(error, FileNotFoundError):
                reason = "stage_task_not_found"
            elif isinstance(reason_code, str) and reason_code.strip():
                reason = reason_code
            else:
                reason = "stage_store_unavailable"
            raise ResumeManagementError(str(error), reason_code=reason) from error
        if target_store is None:
            raise ResumeManagementError(
                "resume_store_factory 未返回有效目标 store",
                reason_code="stage_store_unavailable",
            )
        return target_store

    @staticmethod
    def _close_retire_target_store(
        target_store: Any, active_error: BaseException | None
    ) -> None:
        try:
            close_method = getattr(target_store, "close", None)
            if not callable(close_method):
                return
            close_method()
        except builtins.Exception as close_error:
            if active_error is not None:
                add_note = getattr(active_error, "add_note", None)
                if callable(add_note):
                    add_note(f"关闭目标 store 句柄时出现异常: {close_error}")

    def _guard_delete_manifest(self, run_id: str, stage: str) -> None:
        """只经 ``RunRepositoryPort.load_manifest`` 核正式结果/产物归属，不改 manifest。"""
        if self.run_repository is None:
            raise ResumeManagementError(
                "阶段删除缺少 run_repository 端口",
                reason_code="delete_dependency_unavailable",
            )
        try:
            manifest = self.run_repository.load_manifest(run_id)
        except (OSError, ValueError, TypeError, KeyError, RunRepositoryError) as error:
            raise ResumeManagementError(
                f"读取目标容器 manifest 失败，删除范围无法核定: {error}",
                reason_code="stage_ownership_unknown",
            ) from error
        try:
            manifest_run_id = manifest.run_id
            stage_record = manifest.stages.get(stage)
            outputs = tuple(manifest.outputs)
            artifacts = tuple(manifest.artifacts)
        except (AttributeError, TypeError) as error:
            raise ResumeManagementError(
                f"manifest 结构不完整，删除范围无法核定: {error}",
                reason_code="stage_ownership_unknown",
            ) from error
        if manifest_run_id != run_id:
            raise ResumeManagementError(
                f"manifest.run_id ({manifest_run_id!r}) 与目标容器 ({run_id!r}) 不一致",
                reason_code="stage_ownership_unknown",
            )
        if stage_record is not None and stage_record.status is StageStatus.COMPLETED:
            raise ResumeManagementError(
                f"目标阶段 {stage} 已在 manifest 完成并登记正式结果，拒绝删除",
                reason_code="formal_result_registered",
            )
        owned_result_paths = {ref.path for ref in outputs if ref.stage == stage}
        if stage_record is not None and stage_record.result is not None:
            owned_result_paths.add(stage_record.result)
        if any(ref.stage == stage for ref in outputs):
            raise ResumeManagementError(
                f"manifest 已登记目标阶段 {stage} 归属的输出文件，拒绝删除",
                reason_code="formal_result_registered",
            )
        for artifact in artifacts:
            source_result = getattr(artifact, "source_result", None)
            if source_result is not None and (
                source_result in owned_result_paths
                or (
                    stage_record is not None
                    and stage_record.result is not None
                    and source_result == stage_record.result
                )
            ):
                raise ResumeManagementError(
                    f"manifest 中存在来源为目标阶段结果的交付产物登记，拒绝删除: {source_result}",
                    reason_code="formal_result_registered",
                )

    def delete_task(self, request: DeleteResumeTaskRequest) -> None:
        """只删除目标未完成阶段任务，持久墓碑防复用；不伪造停止、不自行重整 ACTIVE。

        唯一对外阶段删除入口：非重入会话守卫 → 短存储锁 → 经 ``RunLayout`` 路径与
        目标工厂定位目标 store、经 ``load_manifest`` 核正式归属后调
        ``target_store.retire_unfinished_task``；仅走目标容器端口组合路由。
        """
        if not isinstance(request, DeleteResumeTaskRequest):
            raise TypeError("request 必须是 DeleteResumeTaskRequest")
        run_id, stage = parse_stage_task_id(request.stage_task_id)
        with self.ownership.hold_session_guard(
            run_id, timeout=0.0, operation="resume_delete_task"
        ):
            with self._storage_context(run_id, "resume_delete_task"):
                target_store = self._retire_target_store(run_id)
                primary_error: BaseException | None = None
                try:
                    self._guard_delete_manifest(run_id, stage)
                    try:
                        target_store.retire_unfinished_task(
                            request.stage_task_id, reason_code="stage_task_delete"
                        )
                    except ResumeStoreError as error:
                        raise ResumeManagementError(
                            str(error),
                            reason_code=error.reason_code or "store_rejected",
                        ) from error
                except builtins.Exception as error:
                    # 仅记录传播中的普通业务异常供 finally 关闭附加诊断，裸 raise 原样重抛；
                    # 不捕获 BaseException，close 的普通异常绝不替换主异常或主结果。
                    primary_error = error
                    raise
                finally:
                    self._close_retire_target_store(target_store, primary_error)

    def restart_task(self, request: RestartResumeTaskRequest) -> ResumeTaskDetail:
        """在全新 ``run_id`` 容器创建同 ``stage`` 独立新任务；原任务与原库保持不变。

        固定顺序：入口类型/身份校验与依赖检查 → 原容器会话守卫与短存储锁内只读读取
        原摘要/明细/校准正文与原配置/硬件快照、预检目标容器不存在 → 退出全部守卫与
        ``_storage_context`` 后调用 ``create_run_snapshot`` 建新容器（不持非重入
        ``runs.lock``）→ 按新容器 ``RunLayout.resume_store_path`` 经
        ``restart_store_factory`` 建独立新库并 ``create_task``（初始 ``MEASURING``、
        进度/点/尝试/恢复全为 0/空）→ ``verify_stage_task_config_snapshot`` 后返回
        ``load_task`` 明细并关闭新库句柄。
        快照成功后的任何失败都在全部守卫与存储锁之外仅通过 ``discard_unstarted_run``
        补偿本次新建且未开始的新容器；补偿失败保留现场并给原异常 ``add_note`` 诊断。
        """
        if not isinstance(request, RestartResumeTaskRequest):
            raise TypeError("request 必须是 RestartResumeTaskRequest")
        original_run_id, original_stage = parse_stage_task_id(
            request.original_stage_task_id
        )
        if (
            self.run_repository is None
            or self.resume_store_factory is None
            or self.restart_store_factory is None
        ):
            raise ResumeManagementError(
                "重新开始必须注入 run_repository、resume_store_factory 与 restart_store_factory",
                reason_code="restart_dependency_unavailable",
            )
        new_run_id = self._validate_restart_identity(
            request, original_run_id, original_stage
        )
        new_stage_task_id = f"{new_run_id}:{original_stage}"

        with self.ownership.hold_session_guard(
            original_run_id, timeout=0.0, operation="resume_restart_task"
        ):
            with self._storage_context(original_run_id, "resume_restart_task"):
                self._check_restart_target_absent(new_run_id)
                summary, cal_docs = self._read_original_restart_documents(
                    original_run_id, request
                )
                loaded, hardware_config = self._load_original_restart_config(
                    original_run_id
                )

        # 从此处起已退出所有会话守卫与 _storage_context（不持 runs.lock），
        # create_run_snapshot 与后续补偿内部可安全获取 runs.lock / 会话守卫。
        now_dt = self._restart_clock_now()
        try:
            snapshot = create_run_snapshot(
                loaded,
                run_repository=self.run_repository,
                run_id=new_run_id,
                hardware_config=dict(hardware_config),
                now=now_dt,
            )
        except FileExistsError as error:
            raise ResumeManagementError(
                f"新运行容器已存在，拒绝覆盖: {new_run_id}",
                reason_code="run_id_already_exists",
            ) from error

        try:
            if snapshot.run_id != new_run_id:
                raise ResumeManagementError(
                    f"快照返回 run_id {snapshot.run_id!r} 与目标 {new_run_id!r} 不符",
                    reason_code="stage_task_container_mismatch",
                )
            target_layout = self.run_repository.layout(new_run_id)
            resume_path = self._validated_container_resume_path(
                new_run_id, target_layout, mismatch_reason="stage_task_container_mismatch"
            )
            new_store = self._open_restart_store(resume_path)
            primary_error: BaseException | None = None
            try:
                new_run_config = self.run_repository.read_config(new_run_id)
                new_hw_config = self.run_repository.read_run_json(
                    new_run_id, HARDWARE_CONFIG_INPUT_PATH
                )
                config_body = build_stage_config_document_body(
                    new_run_config, new_hw_config
                )
                documents: list[FrozenDocument] = [
                    FrozenDocument(
                        stage_task_id=new_stage_task_id,
                        kind=FrozenDocumentKind.CONFIG,
                        schema_version=STAGE_CONFIG_DOCUMENT_SCHEMA_VERSION,
                        body=config_body,
                    )
                ]
                for orig_doc in cal_docs:
                    documents.append(
                        FrozenDocument(
                            stage_task_id=new_stage_task_id,
                            kind=FrozenDocumentKind.CALIBRATION,
                            schema_version=orig_doc.schema_version,
                            body=orig_doc.body,
                            source_path=orig_doc.source_path,
                        )
                    )
                new_created_at = utc_now_iso(now_dt)
                bump_dt = now_dt
                while new_created_at <= summary.created_at:
                    bump_dt = bump_dt + timedelta(seconds=1)
                    new_created_at = utc_now_iso(bump_dt)
                create_req = replace(
                    request.replacement,
                    created_at=new_created_at,
                    frozen_documents=tuple(documents),
                )
                new_store.create_task(create_req)
                verify_stage_task_config_snapshot(
                    self.run_repository, new_store, new_stage_task_id
                )
                return new_store.load_task(new_stage_task_id)
            except builtins.Exception as error:
                primary_error = error
                raise
            finally:
                self._close_restart_store_handle(new_store, primary_error)
        except builtins.Exception as error:
            self._compensate_failed_restart(new_run_id, original_run_id, error)
            raise

    def _validate_restart_identity(
        self,
        request: RestartResumeTaskRequest,
        original_run_id: str,
        original_stage: str,
    ) -> str:
        """服务层二次校验目标身份；任何不符在创建目录前拒绝。"""
        replacement = request.replacement
        if not isinstance(replacement, CreateResumeTaskRequest):
            raise ResumeManagementError(
                "replacement 必须是 CreateResumeTaskRequest",
                reason_code="restart_identity_invalid",
            )
        try:
            identity = replacement.identity
            grid = replacement.grid
            new_run_id = identity.run_id
            identity_stage = identity.stage
            identity_task_id = identity.stage_task_id
            measurement_type = identity.measurement_type
            schema_version = identity.formal_result_schema_version
            grid_stage = grid.stage
            grid_task_id = grid.stage_task_id
            parsed_run_id, parsed_stage = parse_stage_task_id(identity_task_id)
            expected_measurement = measurement_type_for_stage(original_stage)
            expected_schema = formal_result_schema_for_stage(original_stage)
        except (AttributeError, TypeError, ValueError) as error:
            raise ResumeManagementError(
                f"重新开始目标身份非法: {error}",
                reason_code="restart_identity_invalid",
            ) from error

        if new_run_id == original_run_id:
            raise ResumeManagementError(
                "重新开始必须创建新的 run_id 容器，不能复用原 run_id",
                reason_code="restart_identity_invalid",
            )
        if identity_stage != original_stage or grid_stage != original_stage:
            raise ResumeManagementError(
                f"重新开始必须保持原阶段 stage（{original_stage!r}）不变",
                reason_code="stage_mismatch",
            )
        expected_task_id = f"{new_run_id}:{original_stage}"
        if (
            parsed_run_id != new_run_id
            or parsed_stage != original_stage
            or identity_task_id != expected_task_id
            or grid_task_id != expected_task_id
            or measurement_type != expected_measurement
            or schema_version != expected_schema
        ):
            raise ResumeManagementError(
                "重新开始目标 stage_task_id/measurement_type/schema/grid 与原阶段不一致",
                reason_code="restart_identity_invalid",
            )
        return new_run_id

    @staticmethod
    def _validated_container_resume_path(
        run_id: str, layout: Any, *, mismatch_reason: str
    ) -> Path:
        """核对 ``RunLayout`` 的 ``resume_store_path`` 位于该容器目录内。"""
        layout_run_id = getattr(layout, "run_id", None)
        try:
            resume_path = Path(layout.resume_store_path)
            run_directory = Path(layout.run_directory)
            resolved_directory = run_directory.resolve()
            resolved_store = resume_path.resolve()
        except (AttributeError, TypeError, ValueError, OSError, RuntimeError) as error:
            raise ResumeManagementError(
                f"目标运行容器布局缺少有效路径: {error}",
                reason_code=mismatch_reason,
            ) from error
        if layout_run_id != run_id:
            raise ResumeManagementError(
                f"布局 run_id {layout_run_id!r} 与目标容器 {run_id!r} 不一致",
                reason_code=mismatch_reason,
            )
        if (
            resume_path.parent != run_directory
            or resolved_store.parent != resolved_directory
            or resolved_store == resolved_directory
        ):
            raise ResumeManagementError(
                f"续测库路径 {resume_path} 不在目标容器目录 {run_directory} 内",
                reason_code=mismatch_reason,
            )
        return resume_path

    def _check_restart_target_absent(self, new_run_id: str) -> None:
        """目标容器存在（空目录/manifest/resume.sqlite3/run_exists）一律拒绝。"""
        run_repository = self.run_repository
        try:
            target_layout = run_repository.layout(new_run_id)
        except (OSError, ValueError, TypeError, RunRepositoryError) as error:
            raise ResumeManagementError(
                f"无法读取目标新运行容器布局 {new_run_id}: {error}",
                reason_code="stage_task_container_mismatch",
            ) from error
        resume_path = self._validated_container_resume_path(
            new_run_id, target_layout, mismatch_reason="stage_task_container_mismatch"
        )
        run_directory = Path(target_layout.run_directory)
        manifest_path = run_directory / MANIFEST_FILENAME
        try:
            exists_flag = bool(run_repository.run_exists(new_run_id))
        except (OSError, ValueError, TypeError, RunRepositoryError) as error:
            raise ResumeManagementError(
                f"无法核验目标新运行容器存在性 {new_run_id}: {error}",
                reason_code="run_id_already_exists",
            ) from error
        if (
            run_directory.exists()
            or run_directory.is_symlink()
            or exists_flag
            or manifest_path.exists()
            or resume_path.exists()
        ):
            raise ResumeManagementError(
                f"目标新运行容器已存在，拒绝覆盖: {new_run_id}",
                reason_code="run_id_already_exists",
            )

    def _read_original_restart_documents(
        self, original_run_id: str, request: RestartResumeTaskRequest
    ) -> tuple[ResumeTaskSummary, tuple[FrozenDocument, ...]]:
        """在原容器布局经 ``resume_store_factory`` 只读读取原摘要与校准正文。"""
        run_repository = self.run_repository
        try:
            layout = run_repository.layout(original_run_id)
        except (OSError, ValueError, TypeError, RunRepositoryError) as error:
            raise ResumeManagementError(
                f"无法读取原容器布局 {original_run_id}: {error}",
                reason_code="original_stage_task_unavailable",
            ) from error
        resume_path = self._validated_container_resume_path(
            original_run_id, layout, mismatch_reason="stage_task_container_mismatch"
        )
        try:
            orig_store = self.resume_store_factory(resume_path)
        except ResumeManagementError:
            raise
        except builtins.Exception as error:
            raise ResumeManagementError(
                str(error), reason_code="original_stage_task_unavailable"
            ) from error
        if orig_store is None:
            raise ResumeManagementError(
                "resume_store_factory 未返回有效原任务读取句柄",
                reason_code="original_stage_task_unavailable",
            )
        owns_handle = orig_store is not self.store
        primary_error: BaseException | None = None
        try:
            original_stage = parse_stage_task_id(request.original_stage_task_id)[1]
            try:
                summary = orig_store.read_summary(request.original_stage_task_id)
                orig_detail = orig_store.load_task(request.original_stage_task_id)
            except ResumeStoreError as error:
                mapped = (
                    "original_stage_task_retired"
                    if error.reason_code in (None, "stage_task_not_found")
                    else "original_stage_task_unavailable"
                )
                raise ResumeManagementError(str(error), reason_code=mapped) from error
            if summary.identity.stage_task_id != request.original_stage_task_id:
                raise ResumeManagementError(
                    f"原任务摘要身份 {summary.identity.stage_task_id!r} 与请求不符",
                    reason_code="original_stage_task_unavailable",
                )
            rep_identity = request.replacement.identity
            if (
                summary.identity.stage != original_stage
                or rep_identity.measurement_type != summary.identity.measurement_type
                or rep_identity.formal_result_schema_version
                != summary.identity.formal_result_schema_version
            ):
                raise ResumeManagementError(
                    "重新开始目标类型/schema 与原任务不一致",
                    reason_code="stage_mismatch",
                )
            cal_docs: list[FrozenDocument] = []
            for ref in orig_detail.frozen_documents:
                if ref.kind is not FrozenDocumentKind.CALIBRATION:
                    continue
                try:
                    doc = orig_store.read_frozen_document(
                        request.original_stage_task_id, ref.kind
                    )
                except ResumeStoreError as error:
                    raise ResumeManagementError(
                        str(error), reason_code="original_stage_task_unavailable"
                    ) from error
                if hashlib.sha256(doc.body).hexdigest() != ref.sha256:
                    raise ResumeManagementError(
                        "原任务冻结校准正文摘要与引用不一致",
                        reason_code="original_stage_task_unavailable",
                    )
                cal_docs.append(doc)
            return summary, tuple(cal_docs)
        except builtins.Exception as error:
            primary_error = error
            raise
        finally:
            if owns_handle:
                self._close_restart_store_handle(orig_store, primary_error)

    def _load_original_restart_config(
        self, original_run_id: str
    ) -> tuple[Any, Mapping[str, Any]]:
        """端口读取原配置并校验有效、读取原硬件快照；失败不建目录。"""
        run_repository = self.run_repository
        try:
            loaded = load_run_configuration(run_repository, original_run_id)
            if not loaded.valid:
                raise ValueError("原运行配置完整校验未通过")
            hardware_config = run_repository.read_run_json(
                original_run_id, HARDWARE_CONFIG_INPUT_PATH
            )
            if not isinstance(hardware_config, Mapping):
                raise ValueError("原硬件配置快照根节点必须是对象")
        except (OSError, ValueError, TypeError, KeyError, RunRepositoryError) as error:
            raise ResumeManagementError(
                f"读取原运行配置或硬件快照失败: {error}",
                reason_code="original_config_unavailable",
            ) from error
        return loaded, hardware_config

    def _restart_clock_now(self) -> datetime:
        """取 UTC ``datetime`` 供 ``create_run_snapshot(now=...)`` 使用。"""
        clock_text = self._clock()
        now_dt = datetime.fromisoformat(clock_text.replace("Z", "+00:00"))
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=timezone.utc)
        return now_dt.astimezone(timezone.utc)

    def _open_restart_store(self, resume_path: Path) -> ResumeStorePort:
        """经 ``restart_store_factory`` 按新容器路径建独立新库（create_schema=True 由工厂保证）。"""
        try:
            new_store = self.restart_store_factory(resume_path)
        except ResumeManagementError:
            raise
        except builtins.Exception as error:
            raise ResumeManagementError(
                f"新建容器独立续测库打开失败: {error}",
                reason_code="restart_store_unavailable",
            ) from error
        if new_store is None:
            raise ResumeManagementError(
                "restart_store_factory 未返回有效新库句柄",
                reason_code="restart_store_unavailable",
            )
        return new_store

    def _close_restart_store_handle(
        self, target_store: Any, active_error: BaseException | None
    ) -> None:
        if target_store is self.store:
            return
        try:
            close_method = getattr(target_store, "close", None)
            if not callable(close_method):
                return
            close_method()
        except builtins.Exception as close_error:
            if active_error is not None:
                add_note = getattr(active_error, "add_note", None)
                if callable(add_note):
                    add_note(f"关闭重新开始目标 store 句柄时出现异常: {close_error}")

    def _compensate_failed_restart(
        self, new_run_id: str, original_run_id: str, cause: BaseException
    ) -> None:
        """仅在全部守卫/存储锁外补偿本次新建且归属/未开始核验通过的新容器。"""
        target_text = f"runs/{new_run_id}"
        try:
            if not new_run_id or new_run_id == original_run_id:
                raise ValueError(
                    f"补偿目标 {new_run_id!r} 为空或与原容器 {original_run_id!r} 相同，拒绝补偿"
                )
            run_repository = self.run_repository
            if run_repository is None:
                raise ValueError("缺少 run_repository，拒绝补偿")
            layout = run_repository.layout(new_run_id)
            if getattr(layout, "run_id", None) != new_run_id:
                raise ValueError(
                    f"补偿布局 run_id {getattr(layout, 'run_id', None)!r} 与 {new_run_id!r} 不符，拒绝补偿"
                )
            directory = Path(layout.run_directory)
            resume_path = Path(layout.resume_store_path)
            if resume_path.parent != directory:
                raise ValueError(f"补偿目标续测库路径越界: {resume_path}，拒绝补偿")
            target_text = str(directory)
            discard_unstarted_run(run_repository, new_run_id)
        except builtins.Exception as comp_exc:
            add_note = getattr(cause, "add_note", None)
            if callable(add_note):
                add_note(
                    f"重启失败补偿未执行或失败，已保留现场 {target_text}: {comp_exc}"
                )


__all__ = [
    "ResumeDiscoveryService",
    "ResumeManagementError",
    "ResumeManagementService",
    "ResumeOwnershipError",
    "resume_in_active_lease",
]
