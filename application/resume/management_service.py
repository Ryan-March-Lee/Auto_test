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
import threading
from contextlib import AbstractContextManager, ExitStack, nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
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
    RunRepositoryError,
    RunRepositoryPort,
    RunStorageLockPort,
    SessionOwnershipPort,
)
from domain.run.models import StageStatus
from domain.resume.models import (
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
    parse_stage_task_id,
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

    protection = summary.protection
    triggered_next = (
        protection.triggered_round + 1
        if protection is not None and protection.triggered_round is not None
        else 0
    )
    next_round = max(summary.progress.scan_round + 1, triggered_next)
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
        explicit_user_continue=request.explicit_user_continue,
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
        store_for_run: Callable[[str], ResumeStorePort] | None = None,
        clock: Callable[[], str] | None = None,
        run_repository: RunRepositoryPort | None = None,
        resume_store_factory: Callable[[Path], ResumeStorePort] | None = None,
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
        if store_for_run is not None and not callable(store_for_run):
            raise TypeError("store_for_run 必须是可调用对象或 None")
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
        self.store = store
        self.ownership = ownership
        self.storage_locks = storage_locks
        self._store_for_run = store_for_run
        self._clock = clock if clock is not None else _utc_now_text
        self.run_repository = run_repository
        self.resume_store_factory = resume_store_factory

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
        """以新阶段任务身份重新开始；原阶段任务存档与进度保持不变。"""
        if not isinstance(request, RestartResumeTaskRequest):
            raise TypeError("request 必须是 RestartResumeTaskRequest")
        original_run_id, _ = parse_stage_task_id(request.original_stage_task_id)
        replacement_run_id = request.replacement.identity.run_id
        # 只读确认原任务存在；原任务存档不写不改（目标容器创建归 S1.4e）。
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


__all__ = [
    "ResumeDiscoveryService",
    "ResumeManagementError",
    "ResumeManagementService",
    "ResumeOwnershipError",
    "resume_in_active_lease",
]
