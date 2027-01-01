"""测量运行时的纯 Python 生命周期决策。

本模块包含两类纯 Python 组件（不依赖 Qt、硬件端口或基础设施实现）：

1. ``MeasurementRuntimeCoordinator`` / ``RuntimeDecision``：既有 worker 终态与停止意图决策。
2. ``MeasurementStopReport`` 与 ``MeasurementInterruptionCoordinator``：S3.1 统一的停止、取消、
   通信失败、写入失败与异常退出收尾协调。测量尝试的开始/停止关闭/正常完成绑定调用方传入的
   S1.4b ``ResumeSessionLease``（鸭子类型契约，不导入基础设施实现），停机报告直接对齐
   ``store.read_progress`` 的最后提交快照；阶段任务的生命周期与中断历史只由续测存档状态机
   拥有，不复制到运行 ``RunStatus`` 或 UI 控制状态。
"""

from __future__ import annotations

import builtins
import logging
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Mapping

from application.dto.measurement_events import MessageEvent
from application.dto.measurement_results import MeasurementStatus
from application.errors import DeviceConnectionError, ProtocolError
from application.ports.cancellation import MeasurementCancelled
from application.ports.resume_store import ResumeStoreError
from domain.resume.models import (
    InterruptionKind,
    ProgressSnapshot,
    RecoveryPosition,
    RecoveryRecord,
    TaskDeliveryStatus,
    parse_stage_task_id,
)

from .measurement_lifecycle import StopIntent


logger = logging.getLogger(__name__)

_COMMUNICATION_HINTS = ("通信", "协议", "visa", "scpi", "通讯")
_STORAGE_REASON_PREFIX = "checkpoint_storage_failure"


@dataclass(frozen=True)
class RuntimeDecision:
    status: MeasurementStatus
    reason: str | None = None
    error: str | None = None
    result: Any = None


class MeasurementRuntimeCoordinator:
    """集中处理 worker 终态和停止意图。"""

    def __init__(self) -> None:
        self.stop_intent: StopIntent | None = None

    def request(self, intent: StopIntent) -> None:
        self.stop_intent = intent

    def stopped(self, reason: str = "") -> RuntimeDecision:
        return RuntimeDecision(MeasurementStatus.CANCELLED, reason or "用户停止")

    def finished(self, result: Any) -> RuntimeDecision:
        if self.stop_intent is not None:
            return self.stopped()
        if result is None:
            return RuntimeDecision(MeasurementStatus.FAILED, error="worker 完成但未提供测量结果")
        return RuntimeDecision(MeasurementStatus.COMPLETED, result=result)

    @staticmethod
    def failed(error: str) -> RuntimeDecision:
        return RuntimeDecision(MeasurementStatus.FAILED, error=error or "测量失败")


def utc_now_timestamp() -> str:
    """返回与续测存档契约一致的 UTC 秒级时间戳（``YYYY-MM-DDTHH:MM:SSZ``）。"""

    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _exception_chain(error: BaseException | None) -> tuple[BaseException, ...]:
    chain: list[BaseException] = []
    seen: set[int] = set()
    current = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append(current)
        nxt = current.__cause__
        if nxt is None and not current.__suppress_context__:
            nxt = current.__context__
        current = nxt
    return tuple(chain)


def is_storage_failure(error: BaseException | None, *, checkpoint: Any | None = None) -> bool:
    """判断异常是否来自续测存档读写/交付态迁移失败。

    覆盖 ``ResumeStoreError``、原生 ``sqlite3`` 数据库异常、异常链中包装的存储异常、
    逐点提交适配器记录的 ``last_storage_failure``（含非 ``ResumeStoreError`` 的裸异常），
    以及交付态迁移/收尾提交栈帧中的存储失败。安全清理失败不在此列。
    """

    if error is None or isinstance(error, MeasurementCancelled):
        return False
    chain = _exception_chain(error)
    failure = getattr(checkpoint, "last_storage_failure", None) if checkpoint is not None else None
    failure_chain = _exception_chain(getattr(failure, "error", None))

    write_frames = {
        "transition_delivery_status",
        "_finalize_completed_storage",
        "commit_point",
        "_commit_checkpoint",
        "commit_path_point",
        "_commit_checkpoint_point",
        "commit_raw_probe",
        "commit_target_point",
        "save_attempt",
        "save_recovery",
        "_transaction",
        "_try_finalize_completed_storage",
    }

    for item in chain:
        if isinstance(item, ResumeStoreError):
            return True
        # 原生 sqlite3 异常不经 sqlite3 导入识别（保持应用层不依赖具体存储驱动模块）。
        if type(item).__module__.split(".")[0] == "sqlite3":
            return True
        if any(item is failed_item for failed_item in failure_chain):
            return True
        operation = getattr(item, "operation", None)
        if isinstance(operation, str) and (
            operation in write_frames
            or operation.startswith(("commit_point", "save_attempt", "save_recovery", "transition_delivery"))
        ):
            return True
        tb = item.__traceback__
        while tb is not None:
            name = tb.tb_frame.f_code.co_name
            filename = tb.tb_frame.f_code.co_filename.replace("\\", "/")
            if "sqlite_resume_store.py" in filename and name in (
                "_transaction",
                "commit_point",
                "transition_delivery_status",
                "save_attempt",
                "save_recovery",
            ):
                return True
            if name in write_frames and "application/measurements/" in filename:
                return True
            tb = tb.tb_next
    return False


def is_protection_abort(error: BaseException | None) -> bool:
    """判断异常是否为主功放 DUT 输入功率保护中止。"""

    from application.measurements.amplifier_service import AmplifierProtectionError

    for item in _exception_chain(error):
        if isinstance(item, AmplifierProtectionError):
            return True
    return False


def is_communication_failure(error: BaseException | None) -> bool:
    """判断异常是否为仪器通信/连接协议失败（不导入 ``instrument`` 层）。"""

    if error is None or isinstance(error, MeasurementCancelled):
        return False
    for item in _exception_chain(error):
        if isinstance(item, (ProtocolError, DeviceConnectionError)):
            return True
        if not isinstance(item, ResumeStoreError):
            text = str(item).lower()
            if any(hint in text for hint in _COMMUNICATION_HINTS):
                return True
    return False


def is_storage_stop_token(token: Any) -> bool:
    """令牌是否因存档写入失败而被请求停机。"""

    reason = getattr(token, "reason", None) if token is not None else None
    return isinstance(reason, str) and reason.startswith(_STORAGE_REASON_PREFIX)


@dataclass(frozen=True)
class InterruptionCause:
    """一次中断/停止的原因分类结果。"""

    kind: InterruptionKind | None
    reason: str
    reason_code: str | None
    reason_known: bool = True
    time_known: bool = True
    abnormal: bool = False


def classify_interruption(
    error: BaseException | None,
    *,
    token: Any = None,
    checkpoint: Any | None = None,
    explicit_reason: str | None = None,
) -> InterruptionCause:
    """把停止/取消/通信失败/写失败/保护中止归类为明确的 ``InterruptionKind``。"""

    token_cancelled = bool(getattr(token, "is_cancelled", False)) if token is not None else False

    def detail_of(exc: BaseException | None) -> str:
        if exc is None:
            return ""
        text = str(exc).strip()
        return text or type(exc).__name__

    # 保护事实优先于取消令牌：保护触发本身会使内部/外部令牌进入停止流程。
    if is_protection_abort(error):
        return InterruptionCause(
            kind=InterruptionKind.PROTECTION_TRIGGERED,
            reason=explicit_reason or f"保护中止：{detail_of(error)}",
            reason_code=str(getattr(error, "reason_code", None) or "protection_triggered"),
            reason_known=True,
            abnormal=True,
        )
    storage_hit = is_storage_failure(error, checkpoint=checkpoint)
    token_storage = token_cancelled and is_storage_stop_token(token) and (
        isinstance(error, MeasurementCancelled) or error is None
    )
    if storage_hit or token_storage:
        code = str(getattr(error, "reason_code", None) or "") or "storage_write_failed"
        base = explicit_reason or "存档写入失败，已停止测量并执行安全清理"
        detail = detail_of(error)
        text = f"{base}（{type(error).__name__}: {detail}）" if error is not None and detail else base
        return InterruptionCause(
            kind=InterruptionKind.WRITE_FAILURE,
            reason=text,
            reason_code=code,
            reason_known=True,
            abnormal=True,
        )
    if isinstance(error, MeasurementCancelled) or (error is None and token_cancelled):
        reason_text = (
            explicit_reason
            or getattr(error, "reason", None)
            or (getattr(token, "reason", None) if token is not None else None)
            or "用户停止"
        )
        return InterruptionCause(
            kind=InterruptionKind.MANUAL_STOP,
            reason=str(reason_text),
            reason_code="manual_stop",
            reason_known=True,
            abnormal=False,
        )
    if error is not None and is_communication_failure(error):
        detail = detail_of(error)
        loc = getattr(error, "channel", None) or getattr(error, "command_summary", None)
        loc_text = f"，位置 {loc}" if loc else ""
        return InterruptionCause(
            kind=InterruptionKind.COMMUNICATION_ERROR,
            reason=explicit_reason or f"仪器通信失败{loc_text}：{type(error).__name__}: {detail}",
            reason_code="communication_error",
            reason_known=True,
            abnormal=True,
        )
    if error is not None:
        detail = detail_of(error)
        return InterruptionCause(
            kind=InterruptionKind.ABNORMAL_EXIT,
            reason=explicit_reason or f"测量异常退出：{type(error).__name__}: {detail}",
            reason_code="unexpected_exception",
            reason_known=True,
            abnormal=True,
        )
    return InterruptionCause(
        kind=InterruptionKind.MANUAL_STOP,
        reason=explicit_reason or "用户停止",
        reason_code="manual_stop",
        reason_known=True,
        abnormal=False,
    )


@dataclass(frozen=True)
class MeasurementStopReport:
    """停止/中断后的统一停机报告。

    ``last_saved_position``、``committed_progress`` 与 ``can_resume`` 来自停机清理完成后
    对续测存档 ``read_progress``/``read_summary`` 的读取（读取失败时回退到最后一次已提交
    适配器快照并记录 ``close_notes``，绝不拿本地内存计数冒充已提交进度）。

    停止/写失败绝不表示已保存正式结果或已弹出保存确认框：
    ``save_confirmation_requested``、``partial_result_saved``、``formal_result_saved`` 在
    新阶段任务续测路径恒为 ``False``（``partial_result_saved`` 仅在旧非续测兼容路径为真）。
    """

    run_id: str
    stage: str
    stage_task_id: str | None
    interruption_kind: InterruptionKind | None
    reason: str
    started_at: str | None
    ended_at: str | None
    time_known: bool
    reason_known: bool
    abnormal: bool
    attempt_id: int | None
    last_saved_position: RecoveryPosition | None
    committed_progress: ProgressSnapshot | None
    can_resume: bool
    resume_block_reason: str | None
    cleanup_record: Any = None
    stop_signal_requested: bool = False
    save_confirmation_requested: bool = False
    partial_result_saved: bool = False
    formal_result_saved: bool = False
    error_type: str | None = None
    error_detail: str | None = None
    close_notes: tuple[str, ...] = ()

    @property
    def kind(self) -> InterruptionKind | None:
        return self.interruption_kind

    @property
    def progress_snapshot(self) -> ProgressSnapshot | None:
        return self.committed_progress

    @property
    def progress(self) -> ProgressSnapshot | None:
        return self.committed_progress

    @property
    def last_success_position(self) -> RecoveryPosition | None:
        return self.last_saved_position

    @property
    def last_committed(self) -> RecoveryPosition | None:
        return self.last_saved_position

    @property
    def committed_valid_points(self) -> int:
        if self.committed_progress is not None:
            return self.committed_progress.committed_valid_points
        if self.last_saved_position is not None:
            return self.last_saved_position.valid_points
        return 0

    @property
    def planned_points_total(self) -> int:
        if self.committed_progress is not None:
            return self.committed_progress.planned_points_total
        return 0

    @property
    def cleanup_succeeded(self) -> bool:
        return bool(
            self.cleanup_record is not None
            and getattr(self.cleanup_record, "succeeded", False)
        )

    def matches_progress_snapshot(self, snapshot: ProgressSnapshot | None) -> bool:
        """逐字段核对报告中的位置、已提交进度是否与库内最后提交快照一致。"""

        if snapshot is None:
            return self.committed_progress is None
        return (
            self.committed_progress == snapshot
            and self.last_saved_position == snapshot.last_committed
            and self.committed_valid_points == snapshot.committed_valid_points
            and self.planned_points_total == snapshot.planned_points_total
        )

    def position_text(self) -> str:
        pos = self.last_saved_position
        if pos is None:
            return "尚无已提交点（0 点）"
        point = pos.point
        if point is None:
            return f"轮次 {pos.scan_round}（累计有效点 {pos.valid_points}）"
        parts = [f"轮次 {pos.scan_round}"]
        if point.path is not None:
            parts.append(f"路径 {point.path}")
        parts.append(f"频率 {point.frequency_ghz:g} GHz")
        if point.power_dbm is not None:
            parts.append(f"功率 {point.power_dbm:g} dBm")
        if point.target_input_dbm is not None:
            parts.append(f"目标输入 {point.target_input_dbm:g} dBm")
        parts.append(f"累计有效点 {pos.valid_points}")
        return "，".join(parts)

    def user_message(self) -> str:
        """面向调用方/界面的可读停机说明（不含“部分结果已保存”等误导文案）。"""

        total = self.planned_points_total
        done = self.committed_valid_points
        progress_text = f"已提交有效点 {done}/{total}" if total else f"已提交有效点 {done}"
        resume_text = (
            "可以继续测量（从最后成功提交位置恢复）"
            if self.can_resume
            else f"当前不能直接续测（{self.resume_block_reason or '未满足续测条件'}）"
        )
        head = self.reason or (self.interruption_kind.value if self.interruption_kind else "测量已停止")
        return f"{head}。最后提交位置：{self.position_text()}；{progress_text}；{resume_text}。未提交的数据未写入存档。"

    def to_dict(self) -> dict[str, Any]:
        progress = self.committed_progress
        pos = self.last_saved_position
        return {
            "run_id": self.run_id,
            "stage": self.stage,
            "stage_task_id": self.stage_task_id,
            "interruption_kind": self.interruption_kind.value if self.interruption_kind else None,
            "reason": self.reason,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "time_known": self.time_known,
            "reason_known": self.reason_known,
            "abnormal": self.abnormal,
            "attempt_id": self.attempt_id,
            "last_saved_position": (
                None
                if pos is None
                else {
                    "stage_task_id": pos.stage_task_id,
                    "scan_round": pos.scan_round,
                    "valid_points": pos.valid_points,
                    "frequency_ghz": None if pos.point is None else pos.point.frequency_ghz,
                    "path": None if pos.point is None else pos.point.path,
                    "power_dbm": None if pos.point is None else pos.point.power_dbm,
                    "target_input_dbm": (
                        None if pos.point is None else pos.point.target_input_dbm
                    ),
                }
            ),
            "committed_progress": (
                None
                if progress is None
                else {
                    "stage_task_id": progress.stage_task_id,
                    "scan_round": progress.scan_round,
                    "planned_points_total": progress.planned_points_total,
                    "committed_valid_points": progress.committed_valid_points,
                    "valid_frequencies": list(progress.valid_frequencies),
                    "completed_frequencies": list(progress.markers.completed_frequencies),
                    "completed_paths": list(progress.markers.completed_paths),
                }
            ),
            "can_resume": self.can_resume,
            "resume_block_reason": self.resume_block_reason,
            "cleanup_record": (
                self.cleanup_record.to_dict()
                if hasattr(self.cleanup_record, "to_dict")
                else None
            ),
            "stop_signal_requested": self.stop_signal_requested,
            "save_confirmation_requested": self.save_confirmation_requested,
            "partial_result_saved": self.partial_result_saved,
            "formal_result_saved": self.formal_result_saved,
            "error_type": self.error_type,
            "error_detail": self.error_detail,
            "close_notes": list(self.close_notes),
        }


def _store_is_read_only(store: Any) -> bool:
    if store is None:
        return True
    flag = getattr(store, "read_only", False)
    value = flag() if callable(flag) else flag
    return bool(value)


class MeasurementInterruptionCoordinator:
    """统一绑定 ``ResumeSessionLease`` 尝试登记并产出停机报告。

    租约由调用方持有（``with ownership.session(run_id, store) as lease:`` 或等价上下文）。
    本协调器绝不 ``__enter__`` / ``__exit__`` / 释放调用方的租约：

    - ``begin_attempt``：仅当租约 ``held`` 且该阶段任务在租约内尚无未关闭尝试时调用
      ``lease.start_attempt``；已有未关闭尝试（例如 S3.2 握手已开尝试或线损路径 1 等待后
      继续路径 2）时复用同一 ``attempt_id``，绝不重复 start。
    - ``close_attempt`` / ``complete_attempt``：在安全清理之后调用；重复调用幂等，关闭失败
      只记入 ``notes`` 与日志，不覆盖主异常、不延误清理。
    - ``build_report``：从 ``store.read_progress`` 读取最后提交快照，保证报告与库内一致。
    """

    def __init__(
        self,
        *,
        run_id: str,
        stage: str,
        stage_task_id: str | None = None,
        store: Any | None = None,
        checkpoint: Any | None = None,
        lease: Any | None = None,
        token: Any | None = None,
        event_sink: Any | None = None,
        grid: Any | None = None,
        clock: Callable[[], str] | None = None,
        auto_begin_attempt: bool = True,
    ) -> None:
        self.run_id = run_id
        self.stage = stage
        self.stage_task_id = stage_task_id
        self.store = store
        self.checkpoint = checkpoint
        self.lease = lease
        self.auto_begin_attempt = bool(auto_begin_attempt)
        self.token = token
        self.event_sink = event_sink
        self.grid = grid
        self._clock = clock or utc_now_timestamp

        self.last_stop_report: MeasurementStopReport | None = None
        self._reports: list[MeasurementStopReport] = []
        self._active_attempt_id: int | None = None
        self._active_attempt_started_at: str | None = None
        self._attempt_open = False
        self._closed_attempt_ids: set[int] = set()
        self._last_closed_record: Any | None = None
        self._last_close_notes: tuple[str, ...] = ()
        self._reported_errors: list[BaseException] = []

    @property
    def reports(self) -> tuple[MeasurementStopReport, ...]:
        return tuple(self._reports)

    @property
    def active_attempt_id(self) -> int | None:
        return self._active_attempt_id if self._attempt_open else None

    def _lease_open_map(self) -> Mapping[str, Any] | None:
        lease = self.lease
        if lease is None:
            return None
        open_map = getattr(lease, "_open_attempts", None)
        return open_map if isinstance(open_map, Mapping) else None

    def _has_open_attempt_on_lease(self) -> bool:
        lease = self.lease
        if lease is None or self.stage_task_id is None:
            return False
        if not getattr(lease, "held", False):
            return False
        open_map = self._lease_open_map()
        if open_map is not None:
            return self.stage_task_id in open_map
        return self._attempt_open and self._active_attempt_id is not None

    def begin_attempt(
        self,
        *,
        store: Any | None = None,
        grid: Any | None = None,
        started_at: str | None = None,
        explicit_continue: bool = False,
        safety_check_request: Any | None = None,
        safety_check_id: str | None = None,
    ) -> int | None:
        """在持有的 ``ResumeSessionLease`` 下幂等开启本次尝试。

        若显式给出 ``safety_check_request``（显式继续安全门输入），在同一租约内先调用
        ``resume_in_active_lease`` 完成租约内重检与授权起点计算，再 ``start_attempt``，
        最后以该 ``attempt_id`` 持久化 ``RecoveryRecord``（顺序与 S3.2 ④ 交接一致）。
        """

        target_store = store if store is not None else self.store
        target_grid = grid if grid is not None else self.grid
        if store is not None:
            self.store = store
        if grid is not None:
            self.grid = grid

        lease = self.lease
        sid = self.stage_task_id
        if lease is None or sid is None:
            return None
        if not getattr(lease, "held", False):
            raise RuntimeError("测量尝试绑定要求调用方已持有有效 ResumeSessionLease")

        if self._has_open_attempt_on_lease():
            open_map = self._lease_open_map()
            if open_map is not None:
                attempt_id, open_started = open_map[sid]
                self._active_attempt_id = int(attempt_id)
                self._active_attempt_started_at = str(open_started)
            self._attempt_open = True
            return self._active_attempt_id

        if not self.auto_begin_attempt and safety_check_request is None and not explicit_continue:
            return self._active_attempt_id

        # 预检前不可写状态（已完成交付/保护未排除阻断）不新增测量尝试；该分支允许
        # 服务自身的预检先给出准确拒绝原因，零仪器副作用、零多余 ACTIVE 尝试行。
        if target_store is not None and safety_check_request is None:
            try:
                summary = target_store.read_summary(sid)
            except ResumeStoreError:
                summary = None
            if summary is not None:
                protection = getattr(summary, "protection", None)
                if getattr(summary, "delivery_status", None) is not TaskDeliveryStatus.MEASURING or (
                    protection is not None and getattr(protection, "blocks_resume", False)
                ):
                    return None

        authorized_start = None
        if safety_check_request is not None:
            if not safety_check_id or not str(safety_check_id).strip():
                raise ValueError("显式继续恢复必须提供非空 safety_check_id")
            from application.resume.management_service import resume_in_active_lease
            from domain.resume.models import ResumeLifecycleState

            summary_now = None
            if target_store is not None:
                summary_now = target_store.read_summary(sid)
            current_state = getattr(summary_now, "resume_state", None)
            if current_state in (
                ResumeLifecycleState.STOPPED,
                ResumeLifecycleState.INTERRUPTED,
                ResumeLifecycleState.PROTECTION_BLOCKED,
            ):
                authorized_start = resume_in_active_lease(
                    lease, safety_check_request, grid=target_grid
                )
        elif explicit_continue:
            raise ValueError("显式继续恢复必须提供 safety_check_request")

        record = (
            lease.start_attempt(sid, started_at=started_at)
            if started_at is not None
            else lease.start_attempt(sid)
        )
        self._active_attempt_id = int(record.attempt_id)
        self._active_attempt_started_at = record.started_at
        self._attempt_open = True
        self._last_closed_record = None

        if authorized_start is not None:
            if target_store is None or _store_is_read_only(target_store):
                raise ResumeStoreError(
                    "显式继续恢复记录需要可写续测存档",
                    stage_task_id=sid,
                    operation="save_recovery",
                    reason_code="read_only_store",
                )
            recovery = RecoveryRecord(
                stage_task_id=sid,
                attempt_id=record.attempt_id,
                resumed_at=self._clock(),
                start_position=authorized_start,
                explicit_continue=True,
                safety_check_id=str(safety_check_id).strip(),
                protection_rescan=authorized_start.reason == "protection_rescan",
            )
            target_store.save_recovery(sid, recovery)
        return self._active_attempt_id

    def close_attempt(
        self, kind: InterruptionKind
    ) -> tuple[Any | None, tuple[str, ...]]:
        """幂等关闭当前尝试（重复停止不会重复记中断；失败只记 note 不抛出）。"""

        if not isinstance(kind, InterruptionKind):
            kind = InterruptionKind(kind)
        if self.lease is None or self.stage_task_id is None:
            return None, ()

        if not self._has_open_attempt_on_lease():
            self._attempt_open = False
            closed = self._last_closed_record
            if closed is not None and getattr(closed, "interruption", None) is not None:
                return closed, ()
            return None, ()

        try:
            record = self.lease.close_attempt(self.stage_task_id, kind=kind)
        except builtins.Exception as close_error:
            note = (
                f"关闭测量尝试失败（不影响已完成的硬件安全清理）: "
                f"{type(close_error).__name__}: {close_error}"
            )
            logger.warning("%s stage_task_id=%s", note, self.stage_task_id)
            self._attempt_open = False
            self._last_close_notes = (note,)
            return None, (note,)
        self._attempt_open = False
        self._closed_attempt_ids.add(int(record.attempt_id))
        self._last_closed_record = record
        self._last_close_notes = ()
        return record, ()

    def close_attempt_for_error(
        self, error: BaseException
    ) -> tuple[Any | None, tuple[str, ...]]:
        """按异常自动分类并幂等关闭尝试（供非续测兼容路径仅收尾租约尝试使用）。"""

        cause = classify_interruption(error, token=self.token, checkpoint=self.checkpoint)
        kind = cause.kind if cause.kind is not None else InterruptionKind.ABNORMAL_EXIT
        return self.close_attempt(kind)

    def complete_attempt(self) -> tuple[Any | None, tuple[str, ...]]:
        """正常完成后幂等关闭尝试为 ``COMPLETED``；失败只记 note。"""

        if self.lease is None or self.stage_task_id is None:
            return None, ()
        if not self._has_open_attempt_on_lease():
            self._attempt_open = False
            closed = self._last_closed_record
            outcome = getattr(closed, "outcome", None) if closed is not None else None
            outcome_value = getattr(outcome, "value", outcome)
            if outcome_value == "completed":
                return closed, ()
            return None, ()
        try:
            record = self.lease.complete_attempt(self.stage_task_id)
        except builtins.Exception as complete_error:
            note = f"正常完成登记尝试失败: {type(complete_error).__name__}: {complete_error}"
            logger.warning("%s stage_task_id=%s", note, self.stage_task_id)
            self._attempt_open = False
            self._last_close_notes = (note,)
            return None, (note,)
        self._attempt_open = False
        self._closed_attempt_ids.add(int(record.attempt_id))
        self._last_closed_record = record
        self._last_close_notes = ()
        return record, ()

    def record_recovery(
        self,
        start_position: Any,
        *,
        safety_check_id: str,
        resumed_at: str | None = None,
        explicit_continue: bool = True,
        store: Any | None = None,
    ) -> RecoveryRecord:
        """在当前已开启尝试上显式持久化恢复记录（供显式继续握手调用）。"""

        if self._active_attempt_id is None:
            raise RuntimeError("当前没有已开启的测量尝试，不能登记恢复记录")
        target_store = store if store is not None else self.store
        if target_store is None or _store_is_read_only(target_store):
            raise ResumeStoreError(
                "恢复记录写入需要可写续测存档",
                stage_task_id=self.stage_task_id,
                operation="save_recovery",
            )
        recovery = RecoveryRecord(
            stage_task_id=str(self.stage_task_id),
            attempt_id=int(self._active_attempt_id),
            resumed_at=resumed_at or self._clock(),
            start_position=start_position,
            explicit_continue=bool(explicit_continue),
            safety_check_id=safety_check_id,
            protection_rescan=start_position.reason == "protection_rescan",
        )
        target_store.save_recovery(recovery.stage_task_id, recovery)
        return recovery

    def reconcile_unclosed_attempts(
        self,
        *,
        lease: Any | None = None,
        store: Any | None = None,
        stage_task_id: str | None = None,
    ) -> tuple[Any, ...]:
        """凭有效 ``ResumeSessionLease`` 凭证重整遗留未关闭 ``ACTIVE`` 尝试。

        只读库、未持有租约、已退出/失效租约均由 S1.4b 凭证校验拒绝并抛
        ``ResumeOwnershipError``，绝不改写任何行。
        """

        target_lease = lease if lease is not None else self.lease
        target_store = store if store is not None else (
            getattr(target_lease, "store", None) if target_lease is not None else self.store
        )
        sid = stage_task_id if stage_task_id is not None else self.stage_task_id
        run_id = (
            parse_stage_task_id(sid)[0]
            if sid is not None
            else str(getattr(target_lease, "run_id", self.run_id))
        )
        token = getattr(target_lease, "_lease_token", None) if target_lease is not None else None
        from application.resume.management_service import (
            _reconcile_unclosed_attempts_with_lease,
        )

        return _reconcile_unclosed_attempts_with_lease(
            target_store, token, run_id, stage_task_id=sid
        )

    def build_report(
        self,
        cause: InterruptionCause,
        *,
        cleanup_record: Any = None,
        closed_attempt: Any | None = None,
        store: Any | None = None,
        checkpoint: Any | None = None,
        started_at: str | None = None,
        ended_at: str | None = None,
        partial_result_saved: bool = False,
        extra_notes: Iterable[str] = (),
        error: BaseException | None = None,
    ) -> MeasurementStopReport:
        """清理完成后构建停机报告；数据库读取失败只记 note 并回退到最后提交快照。"""

        target_store = store if store is not None else self.store
        target_checkpoint = checkpoint if checkpoint is not None else self.checkpoint
        sid = self.stage_task_id
        notes: list[str] = list(extra_notes)
        if closed_attempt is None and self._last_close_notes:
            for note in self._last_close_notes:
                if note not in notes:
                    notes.append(note)

        progress: ProgressSnapshot | None = None
        summary = None
        detail = None
        if target_store is not None and sid is not None:
            try:
                progress = target_store.read_progress(sid)
            except builtins.Exception as read_error:
                notes.append(
                    f"读取最后提交进度失败: {type(read_error).__name__}: {read_error}"
                )
            try:
                summary = target_store.read_summary(sid)
            except builtins.Exception as read_error:
                notes.append(
                    f"读取存档摘要失败: {type(read_error).__name__}: {read_error}"
                )
            try:
                detail = target_store.load_task(sid)
            except builtins.Exception as read_error:
                notes.append(
                    f"读取存档尝试明细失败: {type(read_error).__name__}: {read_error}"
                )

        failure = (
            getattr(target_checkpoint, "last_storage_failure", None)
            if target_checkpoint is not None
            else None
        )
        if progress is None and target_checkpoint is not None:
            failure_progress = getattr(failure, "progress", None) if failure is not None else None
            cached = failure_progress or getattr(target_checkpoint, "progress", None)
            if cached is not None:
                progress = cached
                notes.append("进度快照回退到写失败前最后一次已提交进度快照")

        if progress is not None:
            position = progress.last_committed
        elif failure is not None and getattr(failure, "last_committed", None) is not None:
            position = failure.last_committed
        else:
            position = (
                getattr(target_checkpoint, "last_success_position", None)
                if target_checkpoint is not None
                else None
            )

        attempt = closed_attempt
        if attempt is None:
            candidate = self._last_closed_record
            if candidate is not None and (
                self._active_attempt_id is None
                or int(candidate.attempt_id) == self._active_attempt_id
            ):
                attempt = candidate
        attempt_id = self._active_attempt_id
        att_started: str | None = self._active_attempt_started_at
        att_ended: str | None = None
        if attempt is not None and getattr(attempt, "stage_task_id", None) in (None, sid):
            attempt_id = int(attempt.attempt_id)
            att_started = getattr(attempt, "started_at", None) or att_started
            att_ended = getattr(attempt, "ended_at", None)

        if attempt_id is None and detail is not None and getattr(detail, "attempts", ()):
            latest = detail.attempts[-1]
            attempt_id = int(latest.attempt_id)
            if att_started is None:
                att_started = latest.started_at
            att_ended = latest.ended_at

        started = started_at or att_started
        interruption = getattr(attempt, "interruption", None) if attempt is not None else None
        time_known = cause.time_known if hasattr(cause, "time_known") else True
        reason_known = cause.reason_known
        abnormal = cause.abnormal
        resolved_kind = cause.kind
        if cause.kind is not None and interruption is not None:
            # 若尝试已被并发收尾（例如重复停止）关闭，沿用库内已记的事实，避免报告与库不一致。
            resolved_kind = interruption.kind or cause.kind
            reason_known = bool(interruption.reason_known)
            time_known = bool(interruption.time_known)
            abnormal = bool(interruption.abnormal)
            if interruption.recovery_position is not None and progress is None:
                position = interruption.recovery_position

        resolved_ended = ended_at or att_ended
        if time_known and resolved_ended is None:
            resolved_ended = self._clock()
        if not time_known:
            resolved_ended = None

        can_resume, block_reason = self._evaluate_can_resume(
            summary=summary, progress=progress
        )
        stop_signal = bool(getattr(self.token, "is_cancelled", False)) if self.token is not None else False

        report = MeasurementStopReport(
            run_id=self.run_id,
            stage=self.stage,
            stage_task_id=sid,
            interruption_kind=resolved_kind,
            reason=cause.reason,
            started_at=started,
            ended_at=resolved_ended,
            time_known=bool(time_known),
            reason_known=bool(reason_known),
            abnormal=bool(abnormal),
            attempt_id=attempt_id,
            last_saved_position=position,
            committed_progress=progress,
            can_resume=can_resume,
            resume_block_reason=block_reason,
            cleanup_record=cleanup_record,
            stop_signal_requested=stop_signal,
            save_confirmation_requested=False,
            partial_result_saved=bool(partial_result_saved),
            formal_result_saved=False,
            error_type=type(error).__name__ if error is not None else None,
            error_detail=(str(error) or type(error).__name__) if error is not None else None,
            close_notes=tuple(notes),
        )
        self.last_stop_report = report
        self._reports.append(report)
        return report

    @staticmethod
    def _evaluate_can_resume(
        *, summary: Any | None, progress: ProgressSnapshot | None
    ) -> tuple[bool, str | None]:
        if summary is None:
            if progress is not None:
                return True, None
            return False, "无法读取存档快照确认续测条件"
        protection = getattr(summary, "protection", None)
        if protection is not None and getattr(protection, "blocks_resume", False):
            return False, "功率保护未由操作者排除，须排除原因并通过安全检查后续测"
        delivery = getattr(summary, "delivery_status", None)
        if delivery is TaskDeliveryStatus.MEASURING:
            return True, None
        if delivery is TaskDeliveryStatus.PENDING_PUBLISH:
            return True, None
        value = getattr(delivery, "value", str(delivery))
        return False, f"存档交付状态为 {value}，不可直接续测"

    def publish_write_failure_alarm(
        self,
        error: BaseException,
        report: MeasurementStopReport,
        *,
        already_published: bool = False,
    ) -> MeasurementStopReport:
        """发布一次明确的写入失败 ``error`` 报警（按异常对象去重，绝无成功保存措辞）。

        ``already_published=True`` 表示适配器或服务已在同一事件接收端发布过本次异常的
        error 级报警，此时只补充结构化报告字段、不重复刷屏。
        """

        for seen in self._reported_errors:
            if seen is error:
                return report
        self._reported_errors.append(error)

        enriched = replace(
            report,
            error_type=type(error).__name__,
            error_detail=str(error),
        )
        self.last_stop_report = enriched
        if self._reports and self._reports[-1] is report:
            self._reports[-1] = enriched

        if self.event_sink is not None and not already_published:
            message = (
                f"存档写入失败，测量已安全停止（未写入失败数据，未生成正式结果）："
                f"{type(error).__name__}: {error}；"
                f"最后提交位置：{enriched.position_text()}；"
                f"已提交有效点 {enriched.committed_valid_points}"
            )
            try:
                self.event_sink.publish(
                    MessageEvent(self.run_id, message=message, level="error")
                )
            except builtins.Exception as sink_error:
                note = f"写入失败报警事件发布异常: {type(sink_error).__name__}: {sink_error}"
                notes = enriched.close_notes + (note,)
                enriched = replace(enriched, close_notes=notes)
                self.last_stop_report = enriched
                if self._reports:
                    self._reports[-1] = enriched
                logger.warning("%s", note)
        return enriched

    def attach_report_to_error(
        self, error: BaseException, report: MeasurementStopReport
    ) -> None:
        """把停机报告挂到异常对象并附加一行可读诊断（不替换异常类型与异常链）。"""

        if error is None:
            return
        try:
            setattr(error, "stop_report", report)
        except builtins.Exception as attach_error:
            logger.debug("挂载 stop_report 失败: %s", attach_error)
        try:
            error.add_note(f"停机报告: {report.user_message()}")
            for note in report.close_notes:
                error.add_note(note)
        except builtins.Exception as note_error:
            logger.debug("附加停机诊断 note 失败: %s", note_error)

    def ensure_stop_signal(self, reason: str) -> None:
        """确保共享取消令牌已请求停机（写失败停机信号幂等且不覆盖更早原因）。"""

        token = self.token
        if token is None or bool(getattr(token, "is_cancelled", False)):
            return
        try:
            token.request_stop(reason=reason)
        except builtins.Exception as stop_error:
            logger.warning("请求停机令牌失败: %s", stop_error)

    def build_unknown_exit_report(
        self,
        *,
        stage_task_id: str | None = None,
        store: Any | None = None,
        cleanup_record: Any = None,
        attempt: Any | None = None,
    ) -> MeasurementStopReport:
        """为未关闭 ACTIVE 异常退出构建时间/原因如实标未知的报告（只读、不写库）。"""

        cause = InterruptionCause(
            kind=None,
            reason="异常退出：退出时间与中断原因未知（原会话未正常关闭）",
            reason_code="abnormal_exit_unknown",
            reason_known=False,
            time_known=False,
            abnormal=True,
        )
        previous_sid = self.stage_task_id
        if stage_task_id is not None:
            self.stage_task_id = stage_task_id
        try:
            report = self.build_report(
                cause,
                cleanup_record=cleanup_record,
                closed_attempt=attempt,
                store=store,
            )
        finally:
            self.stage_task_id = previous_sid
        report = replace(
            report,
            interruption_kind=None,
            started_at=(
                getattr(attempt, "started_at", None)
                if attempt is not None
                else report.started_at
            ),
            ended_at=None,
            time_known=False,
            reason_known=False,
            abnormal=True,
        )
        self.last_stop_report = report
        if self._reports and self._reports[-1] is not report:
            self._reports[-1] = report
        return report

def storage_alarm_already_published(
    error: BaseException,
    *,
    checkpoint: Any | None,
    service: Any | None,
    token: Any | None,
    event_sink: Any,
) -> bool:
    """判断适配器或服务是否已在同一 ``event_sink`` 发布过本次写失败的 error 报警。"""

    if event_sink is None:
        return False
    failure = getattr(checkpoint, "last_storage_failure", None) if checkpoint is not None else None
    failure_error = getattr(failure, "error", None) if failure is not None else None
    related = any(item is error for item in _exception_chain(failure_error)) or failure_error is error
    if failure_error is not None and any(
        item is failure_error for item in _exception_chain(error)
    ):
        related = True
    if related and bool(getattr(checkpoint, "last_storage_failure_alarm_published", False)):
        adapter_sink = getattr(checkpoint, "_event_sink", event_sink)
        if adapter_sink is event_sink:
            return True
    if token is not None and is_storage_stop_token(token) and failure is not None:
        adapter_sink = getattr(checkpoint, "_event_sink", None)
        if adapter_sink is event_sink and bool(
            getattr(checkpoint, "last_storage_failure_alarm_published", False)
        ):
            return True
    reported = getattr(service, "_reported_storage_errors", None) if service is not None else None
    if reported and getattr(service, "event_sink", event_sink) is event_sink:
        for item in reported:
            if item is error or (failure_error is not None and item is failure_error):
                return True
    return False


def finish_usecase_interruption(
    *,
    coordinator: MeasurementInterruptionCoordinator,
    error: BaseException,
    service: Any,
    token: Any,
    event_sink: Any,
    cleanup_events: Any,
    run_id: str,
    stage: str,
    cleanup_action: Callable[[], Any],
    stage_recorder: Any,
    stage_open: bool,
    use_resume_archive: bool,
    cleanup_facts_fn: Callable[[BaseException | None], Any] | None = None,
    operation_id: str | None = None,
    legacy_failure_recorder: Callable[[BaseException], Any] | None = None,
    partial_result_saved: bool = False,
) -> MeasurementStopReport:
    """在异常离开 ``service.run`` 后执行统一的停机收尾（清理在先，DB 收尾在后）。

    调用前提：异常已经抛出。本函数绝不吞掉或替换异常——调用方在调用后执行裸 ``raise``。
    顺序固定为：

    1. 写失败先确保共享停机令牌已置位（服务与调用方共享同一令牌，停机信号立即生效）。
    2. 确认安全清理已执行（正常 ``service.run`` 的 ``finally`` 已清理则直接复用记录；
       若异常发生在清理边界之前，则先补做 RF→电源→连接安全清理，清理失败只附到主异常）。
    3. 在同一租约下幂等 ``close_attempt``（慢/失败数据库只影响 ``close_notes``，不影响清理）。
    4. 在真实 ``RunStageRecorder`` 上写非终态备注（不改 ``StageStatus``/``RunStatus``、不写
       部分结果 JSON）；对无该能力的旧记录替身仅在非手动停止/非写失败时保留旧 ``fail`` 兼容。
    5. 从 ``store.read_progress`` 生成停机报告；写失败发布一次明确报警并把报告挂到异常上。
    """

    from application.measurements.cleanup import finish_cleanup_with_events

    checkpoint = getattr(service, "checkpoint", coordinator.checkpoint)
    coordinator.checkpoint = checkpoint
    if coordinator.token is None:
        coordinator.token = token

    cause = classify_interruption(error, token=token, checkpoint=checkpoint)
    notes: list[str] = []

    if cause.kind is InterruptionKind.WRITE_FAILURE or token_is_cancelled(token):
        # 写失败或已取消时先置停机信号（token 非阻塞）；不弹任何确认框。
        coordinator.ensure_stop_signal(
            f"{_STORAGE_REASON_PREFIX}: {cause.reason_code}"
            if cause.kind is InterruptionKind.WRITE_FAILURE
            else (getattr(token, "reason", None) or "用户停止")
        )

    cleanup_record = (
        getattr(error, "cleanup_record", None)
        or getattr(service, "last_cleanup_record", None)
    )
    cleanup_error_known = getattr(service, "last_cleanup_error", None) is not None
    need_cleanup = cleanup_action is not None and (
        cleanup_record is None and not cleanup_error_known
    )
    if need_cleanup:
        try:
            produced = finish_cleanup_with_events(
                cleanup_action,
                events=cleanup_events,
                run_id=run_id,
                stage=stage,
                reason="resumable_stop_cleanup",
                primary=error,
                operation_id=operation_id,
            )
            del produced
        except builtins.Exception as cleanup_exc:
            notes.append(f"停机收尾安全清理异常: {type(cleanup_exc).__name__}: {cleanup_exc}")
        cleanup_record = (
            getattr(error, "cleanup_record", None)
            or getattr(service, "last_cleanup_record", None)
        )

    closed: Any | None = None
    close_notes: tuple[str, ...] = ()
    if coordinator.lease is not None and cause.kind is not None:
        closed, close_notes = coordinator.close_attempt(cause.kind)
    notes.extend(close_notes)

    if stage_open and stage_recorder is not None and (use_resume_archive or coordinator.lease is not None):
        nonterminal = getattr(stage_recorder, "record_resumable_interruption", None)
        if callable(nonterminal):
            facts = None
            if cleanup_facts_fn is not None:
                try:
                    facts = cleanup_facts_fn(error)
                except builtins.Exception as facts_error:
                    notes.append(
                        f"清理事实整理失败: {type(facts_error).__name__}: {facts_error}"
                    )
            try:
                nonterminal(
                    stage,
                    cause.reason,
                    kind=cause.kind.value if cause.kind is not None else None,
                    cleanup=facts,
                )
            except builtins.Exception as note_error:
                notes.append(
                    f"非终态中断备注失败: {type(note_error).__name__}: {note_error}"
                )
        elif (
            legacy_failure_recorder is not None
            and cause.kind not in (InterruptionKind.MANUAL_STOP, InterruptionKind.WRITE_FAILURE)
        ):
            try:
                legacy_failure_recorder(error)
            except builtins.Exception as legacy_error:
                notes.append(
                    f"兼容失败记账异常: {type(legacy_error).__name__}: {legacy_error}"
                )

    effective_partial_saved = bool(partial_result_saved) and not use_resume_archive
    report = coordinator.build_report(
        cause,
        cleanup_record=cleanup_record,
        closed_attempt=closed,
        partial_result_saved=effective_partial_saved,
        extra_notes=notes,
        error=None if cause.kind is InterruptionKind.MANUAL_STOP else error,
    )

    if cause.kind is InterruptionKind.WRITE_FAILURE:
        failure = getattr(checkpoint, "last_storage_failure", None) if checkpoint is not None else None
        failure_error = getattr(failure, "error", None) if failure is not None else None
        alarm_error: BaseException = error if failure_error is None else failure_error
        if isinstance(alarm_error, MeasurementCancelled) or alarm_error is None:
            alarm_error = error
        already = storage_alarm_already_published(
            error,
            checkpoint=checkpoint,
            service=service,
            token=token,
            event_sink=event_sink,
        )
        report = coordinator.publish_write_failure_alarm(
            alarm_error,
            report,
            already_published=already,
        )

    coordinator.attach_report_to_error(error, report)
    return report


def token_is_cancelled(token: Any) -> bool:
    return bool(getattr(token, "is_cancelled", False)) if token is not None else False


@dataclass(frozen=True)
class MeasurementAttemptEndReport:
    """完成或正常收尾分支（没有手动停止报告）的尝试结束事实。

    成功交付与路径 2 等待均不是手动停止，绝不复用手动停机报告；该报告只记录
    真实收尾事实，身份字段与 ``MeasurementTerminalFact`` 逐项核对。
    """

    run_id: str | None
    stage: str | None
    stage_task_id: str | None
    attempt_id: int | None
    outcome: str
    delivery_status: str | None = None
    cleanup_record: Any = None
    attempt_end_confirmed: bool = False


@dataclass(frozen=True)
class MeasurementTerminalFact:
    """测量 worker 在仍持有用例时提取的终态事实包。

    该对象只携带启动时绑定的身份（模式/运行/阶段/任务/尝试）与停止/报错报告
    （或成功交付/正常收尾报告）、清理记录；是否足以刷新原任务由 :meth:`gaps`
    判定，任何缺口都必须阻断继续。
    """

    mode: str | None
    run_id: str | None
    stage: str | None
    stage_task_id: str | None
    attempt_id: int | None
    outcome: str
    reason: str
    stop_report: Any = None
    cleanup_record: Any = None
    attempt_end_confirmed: bool = False
    output_closed: bool = False
    cleanup_succeeded: bool = False
    completion_report: Any = None
    delivery_status: str | None = None

    def _identity_mismatches(self, report: Any) -> list[str]:
        missing: list[str] = []
        if getattr(report, "run_id", None) != self.run_id:
            missing.append("报告运行身份不匹配")
        if getattr(report, "stage", None) != self.stage:
            missing.append("报告阶段身份不匹配")
        if getattr(report, "stage_task_id", None) != self.stage_task_id:
            missing.append("报告任务身份不匹配")
        if getattr(report, "attempt_id", None) != self.attempt_id:
            missing.append("报告尝试身份不匹配")
        return missing

    def gaps(self) -> tuple[str, ...]:
        missing: list[str] = []
        if self.mode not in ("formal", "mock"):
            missing.append("启动模式")
        if not isinstance(self.run_id, str) or not self.run_id.strip():
            missing.append("运行标识")
        if not isinstance(self.stage, str) or not self.stage.strip():
            missing.append("阶段标识")
        if not isinstance(self.stage_task_id, str) or not self.stage_task_id.strip():
            missing.append("阶段任务标识")
        if self.attempt_id is None:
            missing.append("尝试标识")
        requires_completion_report = self.outcome in ("completed", "waiting")
        if requires_completion_report:
            end_report = self.completion_report
            if end_report is None:
                missing.append("完成/收尾报告")
            else:
                missing.extend(self._identity_mismatches(end_report))
            if self.stop_report is not None:
                missing.extend(self._identity_mismatches(self.stop_report))
            if (
                self.outcome == "completed"
                and self.delivery_status != "DELIVERED"
            ):
                missing.append("交付状态未确认")
        else:
            report = self.stop_report
            if report is None:
                missing.append("停止/报错报告")
            else:
                missing.extend(self._identity_mismatches(report))
        if not self.attempt_end_confirmed:
            missing.append("尝试结束未确认")
        if not self.output_closed:
            missing.append("输出关闭未确认")
        if not self.cleanup_succeeded:
            missing.append("所需清理未确认成功")
        return tuple(missing)

    def identity_matches(
        self,
        *,
        mode: str | None,
        run_id: str | None,
        stage: str | None,
        stage_task_id: str | None = None,
        attempt_id: int | None = None,
    ) -> bool:
        """按完整启动身份核对；任务与尝试必须显式相等，不能只比运行/阶段。"""

        if not (
            self.mode == mode
            and self.run_id == run_id
            and self.stage == stage
        ):
            return False
        if stage_task_id is not None and self.stage_task_id != stage_task_id:
            return False
        if attempt_id is not None and self.attempt_id != attempt_id:
            return False
        return True


@dataclass(frozen=True)
class MeasurementLaunchIdentity:
    """本次测量启动时冻结的身份快照，供 controller 与 workspace 核对迟到事实。"""

    mode: str | None
    run_id: str | None
    stage: str | None
    stage_task_id: str | None = None
    attempt_id: int | None = None

    def gaps(self) -> tuple[str, ...]:
        missing: list[str] = []
        if self.mode not in ("formal", "mock"):
            missing.append("启动模式")
        if not isinstance(self.run_id, str) or not self.run_id.strip():
            missing.append("运行标识")
        if not isinstance(self.stage, str) or not self.stage.strip():
            missing.append("阶段标识")
        if not isinstance(self.stage_task_id, str) or not self.stage_task_id.strip():
            missing.append("阶段任务标识")
        if self.attempt_id is None:
            missing.append("尝试标识")
        return tuple(missing)

    def identity_matches(self, fact: Any) -> bool:
        """完整身份必须逐项相等，包括任务与尝试标识（不能跳过 None）。"""

        if not isinstance(fact, MeasurementTerminalFact):
            return False
        return bool(
            self.mode == fact.mode
            and self.run_id == fact.run_id
            and self.stage == fact.stage
            and self.stage_task_id == fact.stage_task_id
            and self.attempt_id == fact.attempt_id
        )


@dataclass(frozen=True)
class MeasurementTerminalSettlement:
    """coordinator 汇合线程退出与端口释放结论后的最终事实包。"""

    stage: str | None
    fact: MeasurementTerminalFact | None
    thread_exited: bool = False
    port_released: bool | None = None
    launch: MeasurementLaunchIdentity | None = None

    def gaps(self) -> tuple[str, ...]:
        missing: list[str] = []
        if self.launch is None:
            missing.append("启动身份快照")
        else:
            missing.extend(self.launch.gaps())
        if not self.thread_exited:
            missing.append("线程退出未确认")
        if self.port_released is not True:
            missing.append("端口释放未确认")
        if self.fact is None:
            missing.append("停止/报错报告与清理事实")
        else:
            missing.extend(self.fact.gaps())
            if self.launch is not None and not self.launch.identity_matches(self.fact):
                missing.append("终态身份与启动快照不匹配")
        return tuple(missing)


def build_measurement_terminal_fact(
    *,
    mode: str | None,
    prepared_run: Any,
    stage: str | None,
    service: Any,
    outcome: str,
    reason: str,
    error: BaseException | None = None,
) -> MeasurementTerminalFact:
    """从仍存活的用例提取停机报告、清理记录与身份事实。"""

    report = None
    if error is not None:
        report = getattr(error, "stop_report", None)
    if report is None and service is not None:
        report = getattr(service, "last_stop_report", None)
    cleanup = getattr(report, "cleanup_record", None) if report is not None else None
    if cleanup is None and error is not None:
        cleanup = getattr(error, "cleanup_record", None)
    if cleanup is None and service is not None:
        cleanup = getattr(service, "last_cleanup_record", None)
    run_id = getattr(prepared_run, "run_id", None)
    if not isinstance(run_id, str) or not run_id.strip():
        run_id = getattr(report, "run_id", None) if report is not None else None
    stage_task_id = getattr(report, "stage_task_id", None) if report is not None else None
    if not stage_task_id and service is not None:
        stage_task_id = getattr(service, "stage_task_id", None)
    resolved_stage = stage or (getattr(report, "stage", None) if report is not None else None)
    attempt_id = getattr(report, "attempt_id", None) if report is not None else None
    close_notes = tuple(getattr(report, "close_notes", ()) or ()) if report is not None else ()
    attempt_end_confirmed = bool(
        report is not None
        and attempt_id is not None
        and bool(getattr(report, "time_known", False))
        and getattr(report, "ended_at", None) is not None
        and getattr(report, "interruption_kind", None) is not None
        and not any("关闭测量尝试失败" in note for note in close_notes)
    )
    statuses = {
        name: getattr(getattr(cleanup, name, None), "value", getattr(cleanup, name, None))
        for name in ("rf_output", "power_supplies", "resources")
    }
    output_closed = bool(
        cleanup is not None
        and statuses["rf_output"] in ("performed", "skipped")
        and statuses["power_supplies"] in ("performed", "skipped")
    )
    cleanup_succeeded = bool(cleanup is not None and getattr(cleanup, "succeeded", False))
    return MeasurementTerminalFact(
        mode=mode,
        run_id=run_id,
        stage=resolved_stage,
        stage_task_id=stage_task_id,
        attempt_id=attempt_id,
        outcome=outcome,
        reason=str(reason or ""),
        stop_report=report,
        cleanup_record=cleanup,
        attempt_end_confirmed=attempt_end_confirmed,
        output_closed=output_closed,
        cleanup_succeeded=cleanup_succeeded,
    )


def build_measurement_completion_fact(
    *,
    mode: str | None,
    run_id: str | None,
    stage: str | None,
    stage_task_id: str | None,
    attempt_id: int | None,
    outcome: str,
    reason: str,
    cleanup_record: Any,
    attempt_end_confirmed: bool,
    delivery_status: str | None = None,
    port_release_confirmed: bool = True,
) -> MeasurementTerminalFact:
    """构造成功交付或正常收尾（路径 2 等待）的终态事实，不伪造手动停止报告。

    ``cleanup_record`` 必须已确认资源释放（若本次端口所有权要求释放）；
    ``port_release_confirmed`` 为 ``False`` 时把清理结论降级为失败，触发原页阻断。
    """

    statuses = {
        name: getattr(getattr(cleanup_record, name, None), "value", getattr(cleanup_record, name, None))
        for name in ("rf_output", "power_supplies", "resources")
    }
    output_closed = bool(
        cleanup_record is not None
        and statuses["rf_output"] in ("performed", "skipped")
        and statuses["power_supplies"] in ("performed", "skipped")
    )
    cleanup_succeeded = bool(
        cleanup_record is not None
        and getattr(cleanup_record, "succeeded", False)
        and port_release_confirmed
    )
    end_report = MeasurementAttemptEndReport(
        run_id=run_id,
        stage=stage,
        stage_task_id=stage_task_id,
        attempt_id=attempt_id,
        outcome=outcome,
        delivery_status=delivery_status,
        cleanup_record=cleanup_record,
        attempt_end_confirmed=bool(attempt_end_confirmed),
    )
    return MeasurementTerminalFact(
        mode=mode,
        run_id=run_id,
        stage=stage,
        stage_task_id=stage_task_id,
        attempt_id=attempt_id,
        outcome=outcome,
        reason=str(reason or ""),
        stop_report=None,
        cleanup_record=cleanup_record,
        attempt_end_confirmed=bool(attempt_end_confirmed),
        output_closed=output_closed,
        cleanup_succeeded=cleanup_succeeded,
        completion_report=end_report,
        delivery_status=delivery_status,
    )


__all__ = [
    "RuntimeDecision",
    "MeasurementRuntimeCoordinator",
    "InterruptionCause",
    "MeasurementStopReport",
    "MeasurementAttemptEndReport",
    "MeasurementTerminalFact",
    "MeasurementLaunchIdentity",
    "MeasurementTerminalSettlement",
    "build_measurement_terminal_fact",
    "build_measurement_completion_fact",
    "MeasurementInterruptionCoordinator",
    "classify_interruption",
    "is_storage_failure",
    "is_protection_abort",
    "is_communication_failure",
    "is_storage_stop_token",
    "storage_alarm_already_published",
    "finish_usecase_interruption",
    "token_is_cancelled",
    "utc_now_timestamp",
]
