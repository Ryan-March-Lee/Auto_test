"""终态待记账控制记录的文件存储适配器。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping
from uuid import UUID

from application.ports.terminal_accounting import (
    PendingTerminalRecord,
    TerminalRecoveryConflict,
)
from infrastructure.persistence.operation_log import append_event, iter_operations
from infrastructure.persistence.run_coordinator import RunCoordinator, RunLockIdentity, run_lock_identity


def _canonical_operation_id(value: Any) -> str:
    try:
        return UUID(value).hex
    except (AttributeError, TypeError, ValueError) as error:
        raise ValueError("operation_id 必须是 UUID 身份") from error


def _same_terminal_identity(
    left: PendingTerminalRecord, right: PendingTerminalRecord
) -> bool:
    """比较不可变意图身份；登记错误是后续附注，不参与身份比较。"""
    return (
        left.to_dict() | {"registration_error": None}
        == right.to_dict() | {"registration_error": None}
    )


def _intent_record(event: Mapping[str, Any]) -> PendingTerminalRecord:
    details = event.get("details")
    if not isinstance(details, Mapping) or not isinstance(details.get("fact"), Mapping):
        raise ValueError("终态意图事件必须把事实保存在 details.fact 中，需人工核查")
    record = PendingTerminalRecord.from_dict(details["fact"])
    if (
        _canonical_operation_id(record.operation_id)
        != _canonical_operation_id(event.get("operation_id"))
        or record.run_id != event.get("run_id")
    ):
        raise ValueError("终态意图事件与 envelope 身份不一致，需人工核查")
    return record


def _terminal_intents(
    identity: RunLockIdentity,
    run_id: str,
    operation_id: str | None = None,
) -> list[PendingTerminalRecord]:
    records: list[PendingTerminalRecord] = []
    for _path, event in iter_operations(identity):
        if operation_id is not None and _canonical_operation_id(
            event.get("operation_id")
        ) != _canonical_operation_id(operation_id):
            continue
        if event.get("run_id") != run_id:
            continue
        if event.get("event") == "terminal_accounting_intent":
            records.append(_intent_record(event))
    return records


class FileTerminalAccounting:
    """把待记账事实发布为不可变事件；不修改 manifest、不接触硬件。"""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def _identity(self, run_id: str):
        return run_lock_identity(self.root, run_id)

    def record_terminal_intent(
        self, record: PendingTerminalRecord
    ) -> PendingTerminalRecord:
        identity = self._identity(record.run_id)
        with RunCoordinator().hold(
            self.root, record.run_id, operation="record-terminal-intent",
            manifest_path=identity.root / record.run_id / "manifest.json",
        ):
            existing = _terminal_intents(identity, record.run_id, record.operation_id)
            if existing:
                first = existing[0]
                if any(not _same_terminal_identity(first, item) for item in existing):
                    raise ValueError("同一终态操作出现互斥事实，需人工核查")
                stored = existing[-1]
                if not _same_terminal_identity(stored, record):
                    raise ValueError("同一终态操作出现互斥事实，需人工核查")
                if record.registration_error is None or (
                    stored.registration_error == record.registration_error
                ):
                    return stored
            append_event(
                identity, record.operation_id, "terminal_accounting_intent",
                run_id=record.run_id, details={"fact": record.to_dict()},
            )
        return record

    def list_pending(
        self, *, run_id: str | None = None, stage: str | None = None
    ) -> tuple[PendingTerminalRecord, ...]:
        if run_id is None:
            raise ValueError("列出待记账记录必须指定 run_id")
        identity = self._identity(run_id)
        events = [
            event
            for _path, event in iter_operations(identity)
            if event.get("run_id") == run_id
            and event.get("event") in {
                "terminal_accounting_intent", "terminal_accounting_result"
            }
        ]
        grouped: dict[str, list[dict[str, Any]]] = {}
        for event in events:
            grouped.setdefault(str(event.get("operation_id")), []).append(event)
        pending: list[PendingTerminalRecord] = []
        for operation_id, operation_events in sorted(grouped.items()):
            intents = [
                _intent_record(event)
                for event in operation_events
                if event.get("event") == "terminal_accounting_intent"
            ]
            if not intents:
                raise ValueError(f"终态操作 {operation_id} 缺少意图，需人工核查")
            first = intents[0]
            if any(not _same_terminal_identity(first, item) for item in intents):
                raise ValueError(f"终态操作 {operation_id} 事实冲突，需人工核查")
            if any(
                isinstance(event.get("details"), Mapping)
                and event["details"].get("state") == "committed"
                for event in operation_events
            ):
                continue
            record = intents[-1]
            if stage is None or record.stage == stage:
                pending.append(record)
        return tuple(pending)

    def get_terminal(
        self, run_id: str, operation_id: str
    ) -> PendingTerminalRecord:
        if not isinstance(operation_id, str) or not operation_id.strip():
            raise ValueError("operation_id 不能为空")
        identity = self._identity(run_id)
        records = _terminal_intents(identity, run_id, operation_id)
        if not records:
            raise FileNotFoundError(f"未找到终态操作: {operation_id}")
        first = records[0]
        if any(not _same_terminal_identity(first, item) for item in records):
            raise ValueError("同一终态操作出现互斥事实，需人工核查")
        return records[-1]

    def retry_terminal(self, record: PendingTerminalRecord) -> PendingTerminalRecord:
        identity = self._identity(record.run_id)
        with RunCoordinator().hold(
            self.root, record.run_id, operation="record-terminal-result",
            manifest_path=identity.root / record.run_id / "manifest.json",
        ):
            stored = self.get_terminal(record.run_id, record.operation_id)
            if not _same_terminal_identity(stored, record):
                raise TerminalRecoveryConflict(
                    "待记账记录与持久化操作身份不一致，拒绝收敛",
                    pending_recovery=record,
                )
            for _path, event in iter_operations(identity):
                if (
                    _canonical_operation_id(event.get("operation_id"))
                    == _canonical_operation_id(record.operation_id)
                    and event.get("event") == "terminal_accounting_result"
                ):
                    if event.get("run_id") != record.run_id:
                        raise ValueError("终态结果事件与运行 envelope 不一致，需人工核查")
                    details = event.get("details")
                    if not isinstance(details, Mapping) or details.get("state") != "committed":
                        raise ValueError("终态结果事件格式无效，需人工核查")
                    return stored
            append_event(
                identity, record.operation_id, "terminal_accounting_result",
                run_id=record.run_id, details={"state": "committed"},
            )
        return stored


__all__ = ["FileTerminalAccounting"]
