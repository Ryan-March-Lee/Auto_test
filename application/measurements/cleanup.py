"""Application-level cleanup finalization and persisted cleanup observations.

阶段业务终态与硬件清理事实分开表达：已有主异常时保留其对象身份，把清理
失败附为可诊断事实；没有主异常时，清理失败仍按端口契约向外传播。清理
事件只记录意图和结果，不决定阶段终态或执行仪器动作。
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timezone
from uuid import uuid4

from application.ports.cancellation import MeasurementCancelled
from application.errors import FailureRecord
from application.ports.cleanup_events import (
    CleanupEvent,
    CleanupEventKind,
    CleanupEventPort,
)
from application.ports.measurement_session import CleanupRecord, SafetyCleanupError
from application.ports.terminal_accounting import (
    CleanupFacts,
    CleanupState,
    TerminalAccountingError,
    TerminalTarget,
    as_terminal_accounting_error,
    attach_terminal_accounting_error,
)


logger = logging.getLogger(__name__)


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


CleanupFailure = tuple[str, BaseException | str]


def _same_failure(left: BaseException | str, right: BaseException | str) -> bool:
    """异常按对象身份去重；纯文本事实按值去重。"""
    if isinstance(left, BaseException) and isinstance(right, BaseException):
        return left is right
    return type(left) is type(right) and left == right


def _merge_failures(
    existing: tuple[CleanupFailure, ...], additions: tuple[CleanupFailure, ...]
) -> tuple[CleanupFailure, ...]:
    merged = list(existing)
    for action, error in additions:
        if not any(_same_failure(error, known) for _, known in merged):
            merged.append((action, error))
    return tuple(merged)


def _attach_cleanup_error(
    primary: BaseException, error: BaseException, *, action: str = "安全清理",
    include_structured: bool = True,
) -> None:
    setattr(primary, "cleanup_error", error)
    failures = tuple(getattr(primary, "cleanup_failures", ()))
    if isinstance(error, SafetyCleanupError):
        additions = (
            tuple(
                (failure.action, failure.error) for failure in error.record.failures
            ) or ((action, error),)
        ) if include_structured else ()
    else:
        additions = ((action, error),)
    additions = _merge_failures((), additions)
    primary.cleanup_failures = _merge_failures(failures, additions)  # type: ignore[attr-defined]
    for failure_action, failure in additions or ((action, error),):
        primary.add_note(f"{failure_action}失败: {failure}")


def finish_action(
    action: Callable[[], None],
    *,
    primary: BaseException | None = None,
    label: str = "局部安全清理",
    on_error: Callable[[BaseException], None] | None = None,
) -> None:
    """Execute a local action without replacing an active exception.

    ``on_error`` 让观察事实的调用方复用同一异常边界，同时自行决定错误归属；
    它不改变默认的“无主异常则上抛”语义。
    """
    try:
        action()
    except Exception as error:
        if on_error is not None:
            on_error(error)
        elif primary is None:
            raise
        else:
            _attach_cleanup_error(primary, error, action=label)


def finish_local_action(
    action: Callable[[], None],
    *,
    check_cancelled: Callable[[], None],
    label: str = "局部安全清理",
    defer_successful_cancellation: bool = False,
) -> None:
    """在局部安全边界保留主异常，并确保已观察的取消继续传播。

    ``defer_successful_cancellation`` 用于已完成频点：取消且清理成功时先交给
    调用方登记该完整频点，再由下一个提交边界传播停止；清理失败仍立即以取消
    为主异常，绝不丢失失败事实。默认不延迟，观察到取消就重新抛出。
    """
    primary = sys.exception()
    observed = None
    if primary is None:
        try:
            check_cancelled()
        except MeasurementCancelled as error:
            observed = error
    failure_count = len(getattr(primary or observed, "cleanup_failures", ()))
    try:
        finish_action(action, primary=primary or observed, label=label)
    finally:
        cleanup_error = sys.exception() if primary is None and observed is None else None
        if cleanup_error is not None:
            # 清理动作本身期间到达的取消同样优先于清理失败。
            try:
                check_cancelled()
            except MeasurementCancelled as cancellation:
                _attach_cleanup_error(cancellation, cleanup_error, action=label)
                raise cancellation from cleanup_error
    cleanup_failed = len(getattr(primary or observed, "cleanup_failures", ())) > failure_count
    if primary is None and defer_successful_cancellation and not cleanup_failed:
        # 已完成频点先返回给调用方登记，再由下一个提交边界传播取消。
        return
    if primary is None and observed is None:
        check_cancelled()
    elif observed is not None:
        raise observed


def extend_cleanup_failures(
    primary: BaseException, failures: tuple[CleanupFailure, ...]
) -> None:
    """把已被恢复流程消费的异常上的清理失败转移到最终主异常。"""
    if not failures:
        return
    existing = tuple(getattr(primary, "cleanup_failures", ()))
    additions = _merge_failures((), failures)
    new_failures = tuple(
        item for item in additions
        if not any(_same_failure(item[1], known) for _, known in existing)
    )
    primary.cleanup_failures = _merge_failures(existing, additions)  # type: ignore[attr-defined]
    for action, error in new_failures:
        primary.add_note(f"{action}失败: {error}")


def cleanup_facts(
    primary: BaseException | None,
    record: CleanupRecord | None,
    *,
    fallback_error: BaseException | None = None,
    additional_failures: tuple[CleanupFailure, ...] = (),
) -> CleanupFacts:
    """Combine the latest record with local cleanup failures for persistence."""
    failures = tuple(getattr(primary, "cleanup_failures", ())) if primary is not None else ()
    failures = _merge_failures(failures, additional_failures)
    unknown_error = (
        getattr(primary, "cleanup_error", None) if primary is not None else None
    ) or fallback_error
    if record is None and unknown_error is None and not failures:
        return CleanupFacts.unknown()
    if record is None:
        errors = tuple(str(item[1]) or type(item[1]).__name__ for item in failures)
        if unknown_error is not None and all(
            item[1] is not unknown_error for item in failures
        ):
            errors = errors + (str(unknown_error) or type(unknown_error).__name__,)
        return CleanupFacts(
            CleanupState.FAILED,
            {"error_type": type(unknown_error).__name__ if unknown_error is not None else "CleanupFailure"},
            errors,
        )
    if not failures and (record.succeeded or unknown_error is None):
        return CleanupFacts.from_record(record)
    local_failures = tuple(FailureRecord(action, error) for action, error in failures)
    additions = tuple(
        failure for failure in local_failures
        if not any(
            _same_failure(failure.error, recorded.error)
            for recorded in record.failures
        )
    )
    combined_record = replace(
        record,
        failures=additions + record.failures,
        errors=record.errors + tuple(item.message() for item in additions),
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
        _attach_cleanup_error(primary, error, include_structured=False)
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
        _attach_cleanup_error(primary, error, include_structured=False)
        primary.cleanup_record = record  # type: ignore[attr-defined]
    return record


def finish_cleanup_with_events(
    cleanup: Callable[[], CleanupRecord],
    *,
    events: CleanupEventPort | None,
    run_id: str,
    stage: str,
    reason: str = "cleanup",
    additional_failures: tuple[CleanupFailure, ...] = (),
    primary: BaseException | None = None,
    operation_id: str | None = None,
) -> None:
    """先持久化清理意图，再执行动作并记录实际结果。

    本函数位于 worker 收尾边界，直接观察当前主异常。事件故障不阻止硬件清理，
    也不替换取消/测量异常；无主异常时按终态记账错误契约显式上抛。意图写入失败
    后不补写结果，因为存储中不存在可与该结果关联的生命周期。``operation_id`` 由
    阶段执行边界提供，使取消/失败终态也能关联同一次清理尝试。
    """
    if primary is None:
        primary = sys.exception()
    if events is None:
        finish_cleanup(cleanup, primary=primary)
        return
    operation_id = operation_id or uuid4().hex
    created_at = datetime.now(timezone.utc)
    intent = CleanupEvent(
        operation_id=operation_id,
        run_id=run_id,
        stage=stage,
        kind=CleanupEventKind.INTENT,
        created_at=created_at.isoformat(timespec="microseconds").replace("+00:00", "Z"),
        reason=reason,
    )
    intent_error = None

    def capture_intent_error(error: BaseException) -> None:
        nonlocal intent_error
        intent_error = error
        logger.exception(
            "清理意图持久化失败 run_id=%s stage=%s", run_id, stage, exc_info=error
        )

    finish_action(
        lambda: events.record_cleanup_intent(intent),
        label="清理意图持久化",
        on_error=capture_intent_error,
    )
    record = None
    cleanup_error = None

    def capture_cleanup_error(error: BaseException) -> None:
        nonlocal record, cleanup_error
        cleanup_error = error
        record = getattr(error, "record", None)

    def execute_cleanup() -> None:
        nonlocal record
        record = finish_cleanup(cleanup, primary=primary)

    finish_action(execute_cleanup, label="安全清理", on_error=capture_cleanup_error)
    result_primary = primary if primary is not None else cleanup_error
    facts = cleanup_facts(
        result_primary,
        getattr(result_primary, "cleanup_record", record)
        if result_primary is not None
        else record,
        fallback_error=cleanup_error if result_primary is cleanup_error else None,
        additional_failures=additional_failures,
    )
    result = CleanupEvent(
        operation_id=operation_id,
        run_id=run_id,
        stage=stage,
        kind=CleanupEventKind.RESULT,
        created_at=datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z"),
        cleanup=facts,
        reason=reason,
    )
    result_error = None

    def capture_result_error(error: BaseException) -> None:
        nonlocal result_error
        result_error = error
        logger.exception(
            "清理结果持久化失败 run_id=%s stage=%s", run_id, stage, exc_info=error
        )

    if intent_error is None:
        finish_action(
            lambda: events.record_cleanup_result(result),
            label="清理结果持久化",
            on_error=capture_result_error,
        )
    else:
        logger.error(
            "清理意图未持久化，跳过无法关联的清理结果 run_id=%s stage=%s",
            run_id,
            stage,
        )
    # 无主异常时硬件清理错误仍是首要错误，但不能吞掉同时发生的记账故障。
    # 先保留原始异常对象，再附加可诊断字段，供上层继续登记 failed 终态。
    if cleanup_error is not None:
        if primary is not None:
            if intent_error is not None:
                _attach_cleanup_event_error(primary, intent_error, run_id, stage)
            if result_error is not None:
                _attach_cleanup_event_error(primary, result_error, run_id, stage)
        else:
            event_error = intent_error or result_error
            if event_error is not None:
                _attach_cleanup_event_error(cleanup_error, event_error, run_id, stage)
        raise cleanup_error.with_traceback(cleanup_error.__traceback__)
    if intent_error is not None:
        if primary is None:
            raise _cleanup_event_accounting_error(intent_error, run_id, stage)
        _attach_cleanup_event_error(primary, intent_error, run_id, stage)
    elif result_error is not None:
        if primary is None:
            raise _cleanup_event_accounting_error(result_error, run_id, stage) from result_error
        _attach_cleanup_event_error(primary, result_error, run_id, stage)


def _cleanup_event_accounting_error(
    error: BaseException, run_id: str, stage: str
) -> TerminalAccountingError:
    return as_terminal_accounting_error(
        error,
        run_id=run_id,
        stage=stage,
        target_status=TerminalTarget.FAILED,
        reason="清理事件持久化失败",
    )


def _attach_cleanup_event_error(
    primary: BaseException, error: BaseException, run_id: str, stage: str
) -> None:
    attach_secondary_error(primary, "cleanup_event_error", "清理事件记录失败", error)
    attach_terminal_accounting_error(
        primary, _cleanup_event_accounting_error(error, run_id, stage)
    )


__all__ = [
    "attach_secondary_error",
    "cleanup_facts",
    "extend_cleanup_failures",
    "finish_action",
    "finish_cleanup",
    "finish_cleanup_with_events",
    "finish_local_action",
]
