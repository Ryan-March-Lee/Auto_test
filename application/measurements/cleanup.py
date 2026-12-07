"""Application-level cleanup finalization without terminal accounting.

阶段业务终态与硬件清理事实分开表达：已有主异常时保留其对象身份，把清理
失败附为可诊断事实；没有主异常时，清理失败仍按端口契约向外传播。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

from application.errors import FailureRecord
from application.ports.measurement_session import CleanupRecord, SafetyCleanupError
from application.ports.terminal_accounting import CleanupFacts, CleanupState


def attach_secondary_error(
    primary: BaseException,
    attribute: str,
    label: str,
    error: BaseException,
) -> BaseException:
    """保留主异常身份并附加结构化次级错误与可读 note。"""
    setattr(primary, attribute, error)
    primary.add_note(f"{label}: {error}")
    return primary


def _attach_cleanup_error(primary: BaseException, error: BaseException) -> None:
    attach_secondary_error(primary, "cleanup_error", "清理失败", error)
    if not isinstance(error, SafetyCleanupError):
        failures = tuple(getattr(primary, "cleanup_failures", ()))
        primary.cleanup_failures = failures + ((str(error), error),)  # type: ignore[attr-defined]


def finish_action(
    action: Callable[[], None],
    *,
    primary: BaseException | None = None,
    label: str = "局部安全清理",
) -> None:
    """Execute a local safety action without replacing an active exception."""
    try:
        action()
    except Exception as error:
        if primary is None:
            raise
        _attach_cleanup_error(primary, error)
        primary.add_note(f"{label}失败: {error}")


def cleanup_facts(
    primary: BaseException | None,
    record: CleanupRecord | None,
    *,
    fallback_error: BaseException | None = None,
) -> CleanupFacts:
    """Combine the latest record with local cleanup failures for persistence."""
    failures = tuple(getattr(primary, "cleanup_failures", ())) if primary is not None else ()
    unknown_error = (
        getattr(primary, "cleanup_error", None) if primary is not None else None
    ) or fallback_error
    if record is None and unknown_error is None and not failures:
        return CleanupFacts.unknown()
    if record is None:
        errors = tuple(str(item[1]) or type(item[1]).__name__ for item in failures)
        if unknown_error is not None:
            errors = errors + (str(unknown_error) or type(unknown_error).__name__,)
        return CleanupFacts(
            CleanupState.FAILED,
            {"error_type": type(unknown_error).__name__ if unknown_error is not None else "CleanupFailure"},
            errors,
        )
    if not failures and (record.succeeded or unknown_error is None):
        return CleanupFacts.from_record(record)
    combined = tuple(
        FailureRecord(action, error) for action, error in failures
    ) + record.failures
    combined_record = replace(
        record,
        failures=combined,
        errors=record.errors + tuple(item.message() for item in combined),
    )
    return CleanupFacts.from_record(combined_record)


def finish_cleanup(
    cleanup: Callable[[], CleanupRecord],
    *,
    primary: BaseException | None = None,
) -> CleanupRecord | None:
    """执行清理并返回记录；主异常存在时不覆盖它。

    端口返回失败记录或抛出 ``SafetyCleanupError`` 均视为清理失败。未知异常
    也不静默忽略：有主异常时作为 ``cleanup_error`` 附加，无主异常时原样抛出。
    """
    try:
        record = cleanup()
    except SafetyCleanupError as error:
        if primary is None:
            raise
        _attach_cleanup_error(primary, error)
        primary.cleanup_record = error.record  # type: ignore[attr-defined]
        return error.record
    except Exception as error:
        if primary is None:
            raise
        _attach_cleanup_error(primary, error)
        primary.cleanup_record = None  # type: ignore[attr-defined]
        return None
    if not isinstance(record, CleanupRecord):
        error = TypeError("安全清理端口必须返回 CleanupRecord")
        if primary is None:
            raise error
        _attach_cleanup_error(primary, error)
        primary.cleanup_record = None  # type: ignore[attr-defined]
        return None
    if not record.succeeded:
        error = SafetyCleanupError(record)
        if primary is None:
            raise error
        _attach_cleanup_error(primary, error)
        primary.cleanup_record = record  # type: ignore[attr-defined]
    return record


__all__ = [
    "attach_secondary_error",
    "cleanup_facts",
    "finish_action",
    "finish_cleanup",
]
