"""清理生命周期的不可变事件存储适配器。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping
from uuid import UUID

from application.ports.cleanup_events import (
    CleanupEvent,
    CleanupEventKind,
    CleanupLifecycle,
)


def _canonical_operation_id(value: Any) -> str:
    try:
        return UUID(value).hex
    except (AttributeError, TypeError, ValueError) as error:
        raise ValueError("operation_id 必须是 UUID 身份") from error


def _event_from_record(record: Mapping[str, Any]) -> CleanupEvent:
    details = record.get("details")
    if not isinstance(details, Mapping) or not isinstance(details.get("fact"), Mapping):
        raise ValueError("清理事件必须把事实保存在 details.fact 中，需人工核查")
    event = CleanupEvent.from_dict(details["fact"])
    if (
        _canonical_operation_id(event.operation_id)
        != _canonical_operation_id(record.get("operation_id"))
        or event.run_id != record.get("run_id")
    ):
        raise ValueError("清理事件与 envelope 身份不一致，需人工核查")
    return event


def _event_name(kind: CleanupEventKind) -> str:
    return f"cleanup_{kind.value}"


def _same_event(left: CleanupEvent, right: CleanupEvent) -> bool:
    return left.to_dict() == right.to_dict()


class FileCleanupEvents:
    """在运行锁内追加清理事实；只读取和投影事件，不触发硬件动作。"""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def _identity(self, run_id: str):
        from infrastructure.persistence.run_coordinator import run_lock_identity

        return run_lock_identity(self.root, run_id)

    def _events(
        self, identity, run_id: str, operation_id: str | None = None
    ) -> tuple[CleanupEvent, ...]:
        from infrastructure.persistence.operation_log import iter_operations

        names = {_event_name(kind) for kind in CleanupEventKind}
        events: list[CleanupEvent] = []
        for _path, record in iter_operations(identity):
            if record.get("run_id") != run_id or record.get("event") not in names:
                continue
            if operation_id is not None and _canonical_operation_id(
                record.get("operation_id")
            ) != _canonical_operation_id(operation_id):
                continue
            events.append(_event_from_record(record))
        return tuple(events)

    def _append(self, event: CleanupEvent, *, operation: str) -> CleanupEvent:
        from infrastructure.persistence.operation_log import append_event
        from infrastructure.persistence.run_coordinator import RunCoordinator

        _canonical_operation_id(event.operation_id)
        identity = self._identity(event.run_id)
        with RunCoordinator().hold(
            self.root,
            event.run_id,
            operation=operation,
            manifest_path=identity.root / event.run_id / "manifest.json",
        ):
            existing = self._events(identity, event.run_id, event.operation_id)
            if existing:
                CleanupLifecycle.from_events(existing)
            if any(_same_event(event, stored) for stored in existing):
                return event
            CleanupLifecycle.from_events(existing + (event,))
            append_event(
                identity,
                event.operation_id,
                _event_name(event.kind),
                run_id=event.run_id,
                details={"fact": event.to_dict()},
            )
        return event

    def record_cleanup_intent(self, event: CleanupEvent) -> CleanupEvent:
        if event.kind is not CleanupEventKind.INTENT:
            raise ValueError("清理意图方法只接受 intent 事件")
        return self._append(event, operation="record-cleanup-intent")

    def record_cleanup_result(self, event: CleanupEvent) -> CleanupEvent:
        if event.kind is not CleanupEventKind.RESULT:
            raise ValueError("清理结果方法只接受 result 事件")
        return self._append(event, operation="record-cleanup-result")

    def get_cleanup(self, run_id: str, operation_id: str) -> CleanupLifecycle:
        if not isinstance(operation_id, str) or not operation_id.strip():
            raise ValueError("operation_id 不能为空")
        identity = self._identity(run_id)
        events = self._events(identity, run_id, operation_id)
        if not events:
            raise FileNotFoundError(f"未找到清理操作: {operation_id}")
        return CleanupLifecycle.from_events(events)

    def list_cleanup(
        self, *, run_id: str, stage: str | None = None
    ) -> tuple[CleanupLifecycle, ...]:
        identity = self._identity(run_id)
        grouped: dict[str, list[CleanupEvent]] = {}
        for event in self._events(identity, run_id):
            grouped.setdefault(event.operation_id, []).append(event)
        lifecycles = tuple(
            CleanupLifecycle.from_events(tuple(events))
            for _operation_id, events in sorted(grouped.items())
        )
        if stage is None:
            return lifecycles
        return tuple(item for item in lifecycles if item.stage == stage)


__all__ = ["FileCleanupEvents"]
