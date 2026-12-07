"""PG-01 已认领删除/撤销的只读发现与事件序列校验。

本模块只解释持久化事实，不创建锁、事件或隔离项。CLI 预检与恢复内核共用同一
规则，避免同一操作在发现和重放两个入口得到不同结论。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from infrastructure.filesystem.atomic_json import read_json
from infrastructure.persistence.operation_log import iter_operations
from infrastructure.persistence.run_coordinator import RunLockIdentity


RECOVERY_EVENT_FAMILIES = {
    "run_delete_intent": ("run_delete_result", "run_delete_recovery_result"),
    "file_discard_intent": ("file_discard_result", "file_discard_recovery_result"),
    "stage_files_intent": ("stage_files_result", "stage_files_recovery_result"),
}
RECOVERY_EVENTS = frozenset({
    event for family in RECOVERY_EVENT_FAMILIES.values() for event in family
} | set(RECOVERY_EVENT_FAMILIES))
_LEGACY_PROTOCOLS = {
    "pg01-run-deletion-v1": "runs",
    "pg01-file-discard-v1": "discards",
}


class RecoveryOperationError(ValueError):
    """恢复事实冲突，并携带必须人工核查的操作身份。"""

    def __init__(self, operation_id: str, message: str):
        self.operation_id = operation_id
        super().__init__(f"操作 {operation_id} {message}")


def grouped_recovery_operations(identity: RunLockIdentity) -> dict[str, dict[str, dict[str, Any]]]:
    """按 operation_id 归组，并拒绝跨类型、重复或乱序的恢复事件。"""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for _path, record in iter_operations(identity):
        if record["event"] in RECOVERY_EVENTS:
            grouped.setdefault(record["operation_id"], []).append(record)

    operations: dict[str, dict[str, dict[str, Any]]] = {}
    for operation_id, records in sorted(grouped.items()):
        intents = [item for item in records if item["event"].endswith("_intent")]
        if len(intents) != 1 or len({item["run_id"] for item in records}) != 1:
            raise RecoveryOperationError(operation_id, "事实冲突，需人工核查")
        event = intents[0]["event"]
        result_event, recovery_event = RECOVERY_EVENT_FAMILIES[event]
        allowed = {event, result_event, recovery_event}
        if any(item["event"] not in allowed for item in records):
            raise RecoveryOperationError(operation_id, "事件类型冲突，需人工核查")
        results = [item for item in records if item["event"] == result_event]
        recoveries = [item for item in records if item["event"] == recovery_event]
        if len(results) > 1 or len(recoveries) > 1:
            raise RecoveryOperationError(operation_id, "事实冲突，需人工核查")
        if records[0] is not intents[0]:
            raise RecoveryOperationError(operation_id, "事件顺序冲突，需人工核查")
        if recoveries and results and records.index(recoveries[0]) < records.index(results[0]):
            raise RecoveryOperationError(operation_id, "事件顺序冲突，需人工核查")
        if any(item["details"].get("state") == "unknown" for item in recoveries):
            raise RecoveryOperationError(operation_id, "已标记人工核查")
        operations[operation_id] = {
            "intent": intents[0],
            "result": results[0] if results else None,
            "recovery": recoveries[0] if recoveries else None,
        }
    return operations


def _quarantine_path(facts: dict[str, Any], operation_id: str) -> Path | None:
    if "quarantine" not in facts:
        return None
    value = facts.get("quarantine")
    if not isinstance(value, str) or not value:
        raise RecoveryOperationError(operation_id, "隔离路径无效，需人工核查")
    path = Path(value)
    if path.is_symlink() or (
        path.exists()
        and os.path.normcase(str(path.resolve())) != os.path.normcase(str(path))
    ):
        raise RecoveryOperationError(operation_id, "隔离路径无效，需人工核查")
    return path


def pending_recovery_operations(
    identity: RunLockIdentity,
    *,
    operations: dict[str, dict[str, dict[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    """只读列出真正待续清的操作；正常完成且无隔离遗留的历史操作不列出。"""
    pending: list[dict[str, Any]] = []
    if operations is None:
        operations = grouped_recovery_operations(identity)
    for operation_id, operation in operations.items():
        intent = operation["intent"]
        result = operation["result"]
        recovery = operation["recovery"]
        facts = intent["details"]
        event = intent["event"]
        quarantine = _quarantine_path(facts, operation_id)
        result_state = result["details"].get("state") if result else None
        recovery_state = recovery["details"].get("state") if recovery else None
        quarantine_exists = quarantine.exists() if quarantine is not None else False

        if recovery is not None:
            if recovery_state in {"restored", "aborted"} and quarantine_exists:
                raise RecoveryOperationError(operation_id, "恢复事实不完整，需人工核查")
            needs_recovery = quarantine_exists
        elif event == "stage_files_intent":
            needs_recovery = result_state != "committed"
        elif event == "run_delete_intent":
            if result_state == "aborted" and quarantine_exists:
                raise RecoveryOperationError(operation_id, "中止后仍有隔离项，需人工核查")
            needs_recovery = (
                result_state is None
                or result_state == "cleanup_failed"
                or (result_state == "committed" and quarantine_exists)
            )
        else:
            if result_state == "restored" and quarantine_exists:
                raise RecoveryOperationError(operation_id, "恢复事实不完整，需人工核查")
            needs_recovery = result_state != "restored" and (
                result_state != "committed" or quarantine_exists
            )
        if not needs_recovery:
            continue

        if event == "stage_files_intent":
            files = facts.get("files")
            if not isinstance(files, list):
                raise RecoveryOperationError(operation_id, "文件事实无效，需人工核查")
            locations = [facts.get("result_path", "")]
            locations.extend(
                item.get("path", "") for item in files if isinstance(item, dict)
            )
        else:
            locations = [facts.get("quarantine", "")]
        pending.append({
            "operation_id": operation_id,
            "event": event,
            "run_id": intent["run_id"],
            "state": recovery_state or result_state or "interrupted",
            "locations": [str(item) for item in locations if item],
        })
    return pending


def load_legacy_recovery_claim(
    identity: RunLockIdentity, claim_path: Path
) -> dict[str, Any]:
    """只读校验旧版认领；发现入口与恢复入口使用相同路径边界。"""
    try:
        claim = read_json(claim_path)
        run_id = claim["run_id"]
        quarantine = claim["quarantine"]
        protocol = claim["protocol"]
        root = claim["root"]
    except (OSError, ValueError, TypeError, KeyError) as error:
        raise ValueError(f"运行认领不可读取，需人工核查: {claim_path}: {error}") from error
    operation_id = claim_path.stem
    if not isinstance(run_id, str) or not run_id or not isinstance(quarantine, str) or not quarantine:
        raise RecoveryOperationError(operation_id, f"认领身份无效，需人工核查: {claim_path}")
    if not isinstance(root, str) or os.path.normcase(str(Path(root).expanduser().resolve(strict=False))) != (
        os.path.normcase(str(identity.root))
    ):
        raise RecoveryOperationError(operation_id, f"认领根目录不匹配，需人工核查: {claim_path}")
    category = _LEGACY_PROTOCOLS.get(protocol)
    expected_parent = identity.control_directory / category if category else None
    quarantine_path = Path(quarantine)
    if (
        category is None
        or quarantine_path.parent != expected_parent
        or expected_parent.is_symlink()
        or quarantine_path.is_symlink()
        or (
            quarantine_path.exists()
            and os.path.normcase(str(quarantine_path.resolve()))
            != os.path.normcase(str(quarantine_path))
        )
    ):
        raise RecoveryOperationError(operation_id, f"认领协议或隔离路径无效，需人工核查: {claim_path}")
    if protocol == "pg01-file-discard-v1" and not isinstance(claim.get("relative_path"), str):
        raise RecoveryOperationError(operation_id, f"认领文件身份无效，需人工核查: {claim_path}")
    return {
        "operation_id": operation_id,
        "event": protocol,
        "run_id": run_id,
        "state": "claimed",
        "locations": [quarantine],
        "claim_path": claim_path,
        "quarantine": quarantine_path,
        "relative_path": claim.get("relative_path"),
    }


def legacy_recovery_claims(identity: RunLockIdentity) -> list[dict[str, Any]]:
    """枚举仍存在的旧版认领；文件存在即代表恢复内核尚未移除该认领。"""
    claims: list[dict[str, Any]] = []
    for category in ("runs", "deletions", "discards"):
        directory = identity.control_directory / category
        if directory.is_symlink():
            raise ValueError(f"认领目录不得是符号链接，需人工核查: {directory}")
        for claim_path in sorted(directory.glob("*.json")):
            claims.append(load_legacy_recovery_claim(identity, claim_path))
    return claims


__all__ = [
    "RECOVERY_EVENT_FAMILIES",
    "RECOVERY_EVENTS",
    "RecoveryOperationError",
    "grouped_recovery_operations",
    "legacy_recovery_claims",
    "load_legacy_recovery_claim",
    "pending_recovery_operations",
]
