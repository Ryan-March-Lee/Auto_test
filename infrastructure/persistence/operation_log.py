"""不可变操作事件日志。

事件是观察事实，不是跨文件事务。固定封套由本模块独占生成，业务事实只能放在
``details`` 中；损坏、身份冲突、越界或互斥事实保留现场并拒绝自动解释。
"""

from __future__ import annotations

import os
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping

from infrastructure.filesystem.atomic_json import read_json, write_json_atomic
from infrastructure.persistence.run_coordinator import RunLockIdentity


RECORD_VERSION = 1
_ENVELOPE_FIELDS = frozenset({
    "record_version", "operation_id", "event_id", "event", "created_at", "root", "run_id",
})
_EVENT_NAMES = frozenset({
    "run_delete_intent", "run_delete_result", "run_delete_recovery_result",
    "file_discard_intent", "file_discard_result", "file_discard_recovery_result",
    "stage_files_intent", "stage_files_result", "stage_files_recovery_result",
    "terminal_accounting_intent", "terminal_accounting_result",
    "cleanup_intent", "cleanup_result",
})
_RESULT_STATES = {
    "run_delete_result": frozenset({"committed", "cleanup_failed", "aborted"}),
    "run_delete_recovery_result": frozenset({"committed", "aborted", "unknown"}),
    "file_discard_result": frozenset({"committed", "restored"}),
    "file_discard_recovery_result": frozenset({"committed", "restored", "aborted", "unknown"}),
    "stage_files_result": frozenset({"committed"}),
    "stage_files_recovery_result": frozenset({"committed", "restored", "unknown"}),
    "terminal_accounting_result": frozenset({"committed"}),
}


def new_operation_id() -> str:
    return uuid.uuid4().hex


def _canonical_uuid(value: Any, *, field_name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} 必须是 UUID 身份")
    try:
        return uuid.UUID(value).hex
    except (ValueError, AttributeError) as error:
        raise ValueError(f"{field_name} 必须是 UUID 身份") from error


def operation_directory(identity: RunLockIdentity, operation_id: str) -> Path:
    canonical = _canonical_uuid(operation_id, field_name="operation_id")
    return identity.control_directory / "operations" / canonical


_VERIFIED_ANCESTORS: set[str] = set()
_VERIFIED_ANCESTORS_GUARD = threading.Lock()


def _path_key(path: Path) -> str:
    return os.path.normcase(str(path))


def _ensure_safe_directory(path: Path) -> None:
    """拒绝通过链接/联接借用控制目录；只创建本协议自己的普通目录。

    父目录的安全事实验证一次即可；每次仍复核目标目录本身的符号链接和最终解析
    位置，防止目录被替换后借用缓存。慢盘上不必为每条事件重复解析整棵父目录。
    """
    path.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError(f"控制目录不得是符号链接: {path}")
    if path.exists() and _path_key(path.resolve()) != _path_key(path):
        raise ValueError(f"控制目录不得解析到其它位置: {path}")
    with _VERIFIED_ANCESTORS_GUARD:
        missing = [candidate for candidate in path.parents if _path_key(candidate) not in _VERIFIED_ANCESTORS]
    for candidate in missing:
        if candidate.is_symlink():
            raise ValueError(f"控制目录不得是符号链接: {candidate}")
        if candidate.exists() and _path_key(candidate.resolve()) != _path_key(candidate):
            raise ValueError(f"控制目录不得解析到其它位置: {candidate}")
    if missing:
        with _VERIFIED_ANCESTORS_GUARD:
            _VERIFIED_ANCESTORS.update(_path_key(candidate) for candidate in missing)


def append_event(
    identity: RunLockIdentity,
    operation_id: str,
    event: str,
    *,
    run_id: str,
    details: Mapping[str, Any] | None = None,
) -> Path:
    """发布一条不可变事件；身份冲突或发布失败时不执行受保护动作。"""
    canonical = _canonical_uuid(operation_id, field_name="operation_id")
    if event not in _EVENT_NAMES:
        raise ValueError(f"未知操作事件: {event}")
    if not isinstance(run_id, str) or not run_id:
        raise ValueError("run_id 必须是非空字符串")
    facts = dict(details or {})
    overlap = _ENVELOPE_FIELDS.intersection(facts)
    if overlap:
        raise ValueError(f"操作事件 details 不得覆盖固定封套字段: {sorted(overlap)}")
    event_id = uuid.uuid4().hex
    record = {
        "record_version": RECORD_VERSION,
        "operation_id": canonical,
        "event_id": event_id,
        "event": event,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z"),
        "root": str(identity.root),
        "run_id": run_id,
        "details": facts,
    }
    directory = operation_directory(identity, canonical)
    _ensure_safe_directory(directory)
    staging = directory / f".{event_id}.{uuid.uuid4().hex}.tmp"
    final = directory / f"{event_id}.json"
    write_json_atomic(staging, record)
    try:
        # 目标由唯一 UUID 命名；不使用可能覆盖目标的 replace。
        os.rename(staging, final)
    finally:
        staging.unlink(missing_ok=True)
    return final


def _validate_record(identity: RunLockIdentity, path: Path, record: Any) -> dict[str, Any]:
    if not isinstance(record, dict):
        raise ValueError(f"操作记录格式无效，需人工核查: {path}")
    operation_id = _canonical_uuid(record.get("operation_id"), field_name="operation_id")
    _canonical_uuid(record.get("event_id"), field_name="event_id")
    if record.get("record_version") != RECORD_VERSION:
        raise ValueError(f"操作记录版本无效，需人工核查: {path}")
    if record.get("event") not in _EVENT_NAMES:
        raise ValueError(f"操作记录事件未知，需人工核查: {path}")
    if not isinstance(record.get("run_id"), str) or not record["run_id"]:
        raise ValueError(f"操作记录缺少运行身份，需人工核查: {path}")
    if record.get("root") != str(identity.root):
        raise ValueError(f"操作记录根目录不匹配，需人工核查: {path}")
    if path.parent.name != operation_id or path.stem != record["event_id"]:
        raise ValueError(f"操作记录身份不匹配，需人工核查: {path}")
    details = record.get("details")
    if not isinstance(details, dict) or _ENVELOPE_FIELDS.intersection(details):
        raise ValueError(f"操作记录 details 无效，需人工核查: {path}")
    states = _RESULT_STATES.get(record["event"])
    if states is not None and details.get("state") not in states:
        raise ValueError(f"操作记录状态无效，需人工核查: {path}")
    return record


def iter_operations(identity: RunLockIdentity) -> Iterator[tuple[Path, dict[str, Any]]]:
    """只接受最终 JSON 记录；未知/损坏事件交由恢复器转人工。"""
    directory = identity.control_directory / "operations"
    if not directory.exists():
        return
    _ensure_safe_directory(directory)
    records: list[tuple[str, str, Path, dict[str, Any]]] = []
    for path in sorted(directory.glob("*/*.json")):
        try:
            record = read_json(path)
            record = _validate_record(identity, path, record)
        except (OSError, ValueError, TypeError) as error:
            raise ValueError(f"操作记录不可读取，需人工核查: {path}: {error}") from error
        records.append((str(record["created_at"]), record["event_id"], path, record))
    for _created, _event_id, path, record in sorted(records):
        yield path, record


def load_operation(
    identity: RunLockIdentity, operation_id: str
) -> tuple[dict[str, Any], ...]:
    directory = operation_directory(identity, operation_id)
    records: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.json")):
        try:
            record = _validate_record(identity, path, read_json(path))
        except (OSError, ValueError, TypeError) as error:
            raise ValueError(f"操作记录不可读取，需人工核查: {path}: {error}") from error
        if record["operation_id"] != _canonical_uuid(operation_id, field_name="operation_id"):
            raise ValueError(f"操作身份不匹配，需人工核查: {path}")
        records.append(record)
    if not records:
        raise FileNotFoundError(f"未找到操作记录: {operation_id}")
    return tuple(sorted(records, key=lambda item: (item["created_at"], item["event_id"])))
