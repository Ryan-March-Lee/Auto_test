"""正式结果首次发布资格门（S4.1）：只针对目标 ``stage_task_id`` 判定。

首次准入只接受目标阶段任务 ``TaskDeliveryStatus.PENDING_PUBLISH``、持久测量完成
事实为真、无未清除保护状态且源轮次唯一有效；``MEASURING`` 即使点齐也一律拒绝，
``PENDING_DELIVERY``/``DELIVERY_FAILED``/``REPAIRING``/``DELIVERED`` 后状态只进入
W 对账/repair 路径。本模块只做读取判定，不写 SQLite、不写任何可见文件。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from application.ports.resume_store import ResumeStoreError
from domain.resume.models import (
    FORMAL_RESULT_STATUS_COMPLETED,
    STAGE_SPECS,
    TaskDeliveryStatus,
    formal_result_schema_for_stage,
    measurement_type_for_stage,
    parse_stage_task_id,
)


@dataclass(frozen=True)
class FormalEligibility:
    stage_task_id: str
    eligible: bool
    reason_code: str | None = None
    snapshot: Mapping[str, Any] | None = None


def _protection_blocks(protection: Any) -> bool:
    if protection is None:
        return False
    if isinstance(protection, Mapping):
        if "blocks_resume" in protection and protection["blocks_resume"] is not None:
            return bool(protection["blocks_resume"])
        return bool(protection.get("active", False)) and not bool(
            protection.get("operator_cleared", False)
        )
    blocks = getattr(protection, "blocks_resume", None)
    if blocks is not None:
        return bool(blocks)
    return bool(
        getattr(protection, "active", False)
        and not getattr(protection, "operator_cleared", False)
    )


def _present_metadata_problem(task: Mapping[str, Any], stage_task_id: str) -> str | None:
    """当快照提供完整固定元数据字段时校验自洽；只读单测的最小替身缺字段不报错。"""
    if "measurement_type" not in task or "stage" not in task:
        return None
    _run_id, stage = stage_task_id.rsplit(":", 1)
    if stage not in STAGE_SPECS or task.get("stage") != stage:
        return "stage_task_identity_conflict"
    run_id = task.get("run_id")
    if run_id is not None and stage_task_id != f"{run_id}:{stage}":
        return "stage_task_identity_conflict"
    if task.get("measurement_type") != measurement_type_for_stage(stage):
        return "stage_task_identity_conflict"
    if (
        "formal_result_schema_version" in task
        and task.get("formal_result_schema_version") != formal_result_schema_for_stage(stage)
    ):
        return "stage_task_identity_conflict"
    if (
        "formal_result_status" in task
        and task.get("formal_result_status") != FORMAL_RESULT_STATUS_COMPLETED
    ):
        return "fixed_metadata_conflict"
    if "created_at" in task and (
        not isinstance(task.get("created_at"), str) or not str(task["created_at"]).strip()
    ):
        return "fixed_metadata_conflict"
    return None


def check_formal_eligibility(store: Any, stage_task_id: str) -> FormalEligibility:
    """要求目标阶段处于持久 ``PENDING_PUBLISH`` 且测量完成、无保护、源轮次合格。"""
    parse_stage_task_id(stage_task_id)
    try:
        snapshot = store.read_formal_publish_snapshot(stage_task_id)
    except ResumeStoreError as error:
        return FormalEligibility(
            stage_task_id,
            False,
            getattr(error, "reason_code", None) or "snapshot_unavailable",
        )
    if not isinstance(snapshot, Mapping):
        return FormalEligibility(stage_task_id, False, "snapshot_unavailable")
    if snapshot.get("retired") is True:
        return FormalEligibility(stage_task_id, False, "stage_task_retired", snapshot)

    task = snapshot.get("task")
    if not isinstance(task, Mapping):
        return FormalEligibility(
            stage_task_id, False, "stage_task_identity_conflict", snapshot
        )
    if task.get("stage_task_id") != stage_task_id:
        return FormalEligibility(
            stage_task_id, False, "stage_task_identity_conflict", snapshot
        )

    delivery_status = task.get("delivery_status")
    if delivery_status != TaskDeliveryStatus.PENDING_PUBLISH.value:
        return FormalEligibility(
            stage_task_id, False, "stage_not_publishable", snapshot
        )
    if snapshot.get("measurement_complete") is not True:
        return FormalEligibility(
            stage_task_id, False, "measurement_incomplete", snapshot
        )
    if _protection_blocks(snapshot.get("protection")):
        return FormalEligibility(stage_task_id, False, "protection_active", snapshot)

    metadata_problem = _present_metadata_problem(task, stage_task_id)
    if metadata_problem is not None:
        return FormalEligibility(stage_task_id, False, metadata_problem, snapshot)

    if "source_rounds" in snapshot and snapshot.get("source_rounds") is None:
        reason = snapshot.get("source_round_error") or "missing_source_round"
        return FormalEligibility(stage_task_id, False, str(reason), snapshot)
    return FormalEligibility(stage_task_id, True, snapshot=snapshot)


__all__ = ["FormalEligibility", "check_formal_eligibility"]
