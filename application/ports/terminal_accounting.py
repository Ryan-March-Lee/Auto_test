"""失败/取消终态的待记账与恢复端口。

本模块只定义应用层契约和可序列化 DTO，不提供文件存储。基础设施适配器负责把
待记账事实发布到运行目录外的控制记录中；:class:`RunStageRecorder` 在未注入该端口时
必须明确失败并要求人工核查，不能退化为仅记日志。

一次失败/取消收尾固定包含以下独立事实：

- 测量结论：目标阶段/运行终态（``failed`` 或 ``cancelled``）及原因；
- 清理结论：``unknown`` / ``succeeded`` / ``failed`` 以及清理证据；
- 持久化结论：待记账记录是否已发布、终态提交错误以及是否需要人工核查。

当前接线通过独立的 ``CleanupEventPort`` 记录 services 内部的“清理前意图 →
执行清理 → 清理结果”事件链，并使用同一 ``operation_id`` 关联失败/取消终态。
本端口自身仍只承载终态与清理事实；恢复只重放目标终态，不调用测量服务，
也不重新执行硬件清理。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum
from typing import Any, Mapping, Protocol, runtime_checkable


TERMINAL_ACCOUNTING_RECORD_VERSION = 1


class TerminalTarget(str, Enum):
    """失败/取消收尾允许提交的目标终态。"""

    FAILED = "failed"
    CANCELLED = "cancelled"


class CleanupState(str, Enum):
    """清理结论；取消本身不代表硬件已经安全清理。"""

    UNKNOWN = "unknown"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


@dataclass(frozen=True)
class ErrorFact:
    """可持久化的错误类型与消息，不保存不可序列化的异常对象。"""

    error_type: str
    message: str

    @classmethod
    def from_exception(cls, error: BaseException) -> "ErrorFact":
        return cls(type(error).__name__, str(error) or type(error).__name__)

    def to_dict(self) -> dict[str, str]:
        return {"error_type": self.error_type, "message": self.message}

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ErrorFact":
        error_type = value.get("error_type")
        message = value.get("message")
        if not isinstance(error_type, str) or not error_type.strip():
            raise ValueError("恢复记录缺少 error_type")
        if not isinstance(message, str):
            raise ValueError("恢复记录的 error message 必须是字符串")
        return cls(error_type, message)


@dataclass(frozen=True)
class CleanupFacts:
    """一次收尾已经观察到的清理结果。

    这不是清理前意图：调用方只能在测量服务返回或抛出后取得这里的证据。
    """

    state: CleanupState = CleanupState.UNKNOWN
    evidence: Mapping[str, Any] | None = None
    errors: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.state, CleanupState):
            object.__setattr__(self, "state", CleanupState(self.state))
        if self.evidence is not None and not isinstance(self.evidence, Mapping):
            raise ValueError("清理证据必须是 JSON 对象")
        object.__setattr__(self, "errors", tuple(self.errors))

    @classmethod
    def unknown(cls) -> "CleanupFacts":
        return cls(CleanupState.UNKNOWN)

    @classmethod
    def from_record(cls, record: Any) -> "CleanupFacts":
        """把测量会话的结构化清理记录转换为持久化事实。"""
        if record is None:
            return cls.unknown()
        succeeded = bool(getattr(record, "succeeded", False))
        errors = tuple(str(item) for item in getattr(record, "errors", ()))
        to_dict = getattr(record, "to_dict", None)
        evidence = to_dict() if callable(to_dict) else None
        return cls(
            CleanupState.SUCCEEDED if succeeded else CleanupState.FAILED,
            evidence,
            errors,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state.value,
            "evidence": dict(self.evidence or {}),
            "errors": list(self.errors),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "CleanupFacts":
        state = CleanupState(value.get("state", CleanupState.UNKNOWN.value))
        evidence = value.get("evidence")
        if evidence is not None and not isinstance(evidence, Mapping):
            raise ValueError("清理证据必须是 JSON 对象")
        errors = value.get("errors", ())
        if not isinstance(errors, (list, tuple)) or not all(
            isinstance(item, str) for item in errors
        ):
            raise ValueError("清理错误必须是字符串列表")
        return cls(state, evidence, tuple(errors))


@dataclass(frozen=True)
class PendingTerminalRecord:
    """已经发布、等待重放目标终态的持久化事实。"""

    operation_id: str
    run_id: str
    stage: str
    target_status: TerminalTarget
    reason: str
    registration_error: ErrorFact | None
    cleanup: CleanupFacts
    created_at: str
    record_version: int = TERMINAL_ACCOUNTING_RECORD_VERSION

    def __post_init__(self) -> None:
        if self.record_version != TERMINAL_ACCOUNTING_RECORD_VERSION:
            raise ValueError(f"不支持的终态记账记录版本: {self.record_version!r}")
        for field_name in ("operation_id", "run_id", "stage", "created_at"):
            value = getattr(self, field_name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"终态记账记录的 {field_name} 不能为空")
        if not isinstance(self.target_status, TerminalTarget):
            object.__setattr__(self, "target_status", TerminalTarget(self.target_status))
        if not isinstance(self.reason, str):
            raise ValueError("终态记账原因必须是字符串")
        if self.registration_error is not None and not isinstance(
            self.registration_error, ErrorFact
        ):
            raise ValueError("登记错误必须是 ErrorFact")
        if not isinstance(self.cleanup, CleanupFacts):
            raise ValueError("清理事实必须是 CleanupFacts")

    def with_registration_error(self, error: BaseException) -> "PendingTerminalRecord":
        return replace(self, registration_error=ErrorFact.from_exception(error))

    def to_dict(self) -> dict[str, Any]:
        return {
            "record_version": self.record_version,
            "operation_id": self.operation_id,
            "run_id": self.run_id,
            "stage": self.stage,
            "target_status": self.target_status.value,
            "reason": self.reason,
            "registration_error": (
                None if self.registration_error is None else self.registration_error.to_dict()
            ),
            "cleanup": self.cleanup.to_dict(),
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "PendingTerminalRecord":
        if not isinstance(value, Mapping):
            raise ValueError("终态记账记录必须是 JSON 对象")
        raw_error = value.get("registration_error")
        if raw_error is not None and not isinstance(raw_error, Mapping):
            raise ValueError("终态记账记录的 registration_error 必须是 JSON 对象")
        raw_cleanup = value.get("cleanup", {})
        if not isinstance(raw_cleanup, Mapping):
            raise ValueError("终态记账记录的 cleanup 必须是 JSON 对象")
        return cls(
            record_version=value.get("record_version", TERMINAL_ACCOUNTING_RECORD_VERSION),
            operation_id=value.get("operation_id"),
            run_id=value.get("run_id"),
            stage=value.get("stage"),
            target_status=value.get("target_status"),
            reason=value.get("reason"),
            registration_error=(
                None if raw_error is None else ErrorFact.from_dict(raw_error)
            ),
            cleanup=CleanupFacts.from_dict(raw_cleanup),
            created_at=value.get("created_at"),
        )


@dataclass(frozen=True)
class TerminalAccountingOutcome:
    """一次终态登记的记账结果。

    ``manual_review=True`` 且 ``compatibility=True`` 表示旧调用方未注入端口：
    manifest 已按旧语义提交，但重启恢复事实不存在，必须显式提示人工核查。
    """

    operation_id: str
    manual_review: bool
    pending_recovery: PendingTerminalRecord | None = None
    error: BaseException | None = None
    commit_state: str = "not_recorded"
    compatibility: bool = False


@runtime_checkable
class TerminalAccountingPort(Protocol):
    """终态待记账控制记录的持久化边界。"""

    def record_terminal_intent(
        self, record: PendingTerminalRecord
    ) -> PendingTerminalRecord:
        """发布或更新同一 ``operation_id`` 的待记账事实。

        首次调用发布目标终态意图；manifest 提交失败后可用同一操作身份再次发布
        ``registration_error``。实现必须按操作身份幂等，不能覆盖互斥事实。
        """

    def get_terminal(
        self, run_id: str, operation_id: str
    ) -> PendingTerminalRecord:
        """读取指定操作的持久化终态意图。

        实现必须在运行锁域内重读事件并核验 envelope 与 ``details.fact``
        的身份字段。不存在意图时抛 ``FileNotFoundError``；身份冲突或损坏时显式失败，
        不得根据待重试 DTO 补造意图。所有终端记账适配器都必须实现本方法。
        """

    def list_pending(
        self, *, run_id: str | None = None, stage: str | None = None
    ) -> tuple[PendingTerminalRecord, ...]:
        """返回仍待处理的记录；损坏或身份冲突的记录必须显式标为人工核查。"""

    def retry_terminal(self, record: PendingTerminalRecord) -> PendingTerminalRecord:
        """记录一次已观察到的终态重放结果。

        实现必须在锁内重新读取并核验意图，确认 ``operation_id``、``run_id``、
        ``stage``、目标终态、原因、清理事实、``created_at`` 与 ``record_version``
        完全一致后才能幂等收敛。无意图或伪造 DTO 必须失败并保留 pending。
        本方法只追加结果事件；它不修改 manifest、不调用测量服务、不重新清理硬件。
        调用方必须先重新核验并提交目标终态，成功后才能调用本方法。
        """


class TerminalAccountingError(RuntimeError):
    """终态登记或恢复记录失败，保留原始登记错误与待记账事实。"""

    def __init__(
        self,
        *,
        run_id: str,
        stage: str,
        target_status: TerminalTarget | str,
        reason: str,
        operation_id: str | None,
        registration_error: BaseException,
        pending_recovery: PendingTerminalRecord | None = None,
        manual_review: bool = False,
        commit_state: str = "not_committed",
        compatibility: bool = False,
    ) -> None:
        self.run_id = run_id
        self.stage = stage
        self.target_status = TerminalTarget(target_status)
        self.reason = reason
        self.operation_id = operation_id
        self.registration_error = registration_error
        self.error = registration_error
        self.pending_recovery = pending_recovery
        self.manual_review = manual_review
        self.commit_state = commit_state
        self.compatibility = compatibility
        recovery = (
            "待记账记录已发布"
            if pending_recovery is not None
            else "待记账记录未发布，必须人工核查"
        )
        headline = (
            "终态已提交但记账未持久化"
            if compatibility
            else f"运行 {run_id} 阶段 {stage} 的 {self.target_status.value} 终态登记失败"
        )
        super().__init__(
            f"{headline}: {registration_error}; 原因={reason}; {recovery}; "
            f"manual_review={manual_review}; commit_state={commit_state}"
        )


class ManualTerminalAccountingRequired(TerminalAccountingError):
    """恢复控制记录不可用，必须人工核查，不能宣称终态已可靠记账。"""


class TerminalRecoveryConflict(RuntimeError):
    """待记账记录与当前 manifest 冲突，拒绝覆盖现有终态。"""

    def __init__(self, message: str, *, pending_recovery: PendingTerminalRecord) -> None:
        self.pending_recovery = pending_recovery
        self.manual_review = True
        self.operation_id = pending_recovery.operation_id
        self.run_id = pending_recovery.run_id
        self.stage = pending_recovery.stage
        self.target_status = pending_recovery.target_status
        super().__init__(message)


def as_terminal_accounting_error(
    error: BaseException,
    *,
    run_id: str,
    stage: str,
    target_status: TerminalTarget | str,
    reason: str,
    operation_id: str | None = None,
) -> TerminalAccountingError:
    """把非结构化登记失败包装成明确的人工核查事实。"""
    if isinstance(error, TerminalAccountingError):
        return error
    pending = error.pending_recovery if isinstance(error, TerminalRecoveryConflict) else None
    return TerminalAccountingError(
        run_id=run_id,
        stage=stage,
        target_status=target_status,
        reason=reason,
        operation_id=operation_id or getattr(error, "operation_id", None),
        registration_error=error,
        pending_recovery=pending,
        manual_review=True,
        commit_state="not_committed",
    )


def attach_terminal_accounting_error(
    primary: BaseException, accounting_error: TerminalAccountingError
) -> BaseException:
    """保留主异常身份，并把记账失败作为可诊断的次级事实附上。"""
    primary.terminal_accounting_error = accounting_error  # type: ignore[attr-defined]
    primary.pending_recovery = accounting_error.pending_recovery  # type: ignore[attr-defined]
    primary.manual_review = accounting_error.manual_review  # type: ignore[attr-defined]
    primary.add_note(f"终态记账失败: {accounting_error}")
    return primary


__all__ = [
    "CleanupFacts",
    "CleanupState",
    "ErrorFact",
    "ManualTerminalAccountingRequired",
    "PendingTerminalRecord",
    "TERMINAL_ACCOUNTING_RECORD_VERSION",
    "TerminalAccountingError",
    "TerminalAccountingOutcome",
    "TerminalAccountingPort",
    "TerminalRecoveryConflict",
    "TerminalTarget",
    "as_terminal_accounting_error",
    "attach_terminal_accounting_error",
]
