"""断点续测阶段任务存档领域契约与恢复状态机（S1.1 首次定型并冻结）。

本模块是阶段任务存档的唯一语义来源，只包含纯数据契约、校验和状态转换规则：

- 不读写文件/数据库/环境，不导入 Qt、基础设施、应用层或仪器层。
- 阶段任务身份固定为 ``stage_task_id = f"{run_id}:{stage}"``；``run_id`` 只是运行
  容器，不复用既有 ``RunStatus``/``StageStatus``/``MeasurementLifecycle``/``InstrumentState``。
- ``TaskDeliveryStatus`` 是阶段任务 SQLite 交付状态，与 manifest 的
  ``ArtifactStatus``（pending/completed/failed/not_applicable）命名和语义完全分离。
- ``ResumeLifecycleState`` 是测量/恢复生命周期状态，与交付状态分离。
- 持久化 schema 由 S1.2 在 ``infrastructure/persistence/resume_schema.py`` 首次创建
  基础表；本模块的 ``PERSISTED_STAGE_TASK_COLUMNS``、``STAGE_TASK_UNIQUE_CONSTRAINTS``、
  ``STAGE_TASK_ID_SQL_CHECK``、``DELIVERY_STATUS_COLUMN_RULE`` 与
  ``TASK_SCOPED_TABLE_RULES`` 冻结列名/唯一约束/CHECK 规则，S4.1 只在其中修改状态/
  意图表，不重新定型这些契约。
"""

from __future__ import annotations

import re
import math
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from types import MappingProxyType
from typing import Any, Iterable, Mapping

from domain.run.models import (
    STAGE_AMPLIFIER,
    STAGE_CABLE_LOSS,
    STAGE_DRIVER_MAPPING,
    validate_run_id,
)


# ---------------------------------------------------------------------------
# 固定阶段/测量类型/schema 映射
# ---------------------------------------------------------------------------

MEASUREMENT_TYPE_CABLE_LOSS = "cable_loss"
MEASUREMENT_TYPE_DRIVER_POWER_MAPPING = "driver_power_mapping"
MEASUREMENT_TYPE_AMPLIFIER = "amplifier"

FORMAL_RESULT_SCHEMA_CABLE_LOSS = "1.0"
FORMAL_RESULT_SCHEMA_DRIVER_MAPPING = "2.0"
FORMAL_RESULT_SCHEMA_AMPLIFIER = "1.0"
FORMAL_RESULT_STATUS_COMPLETED = "completed"

STAGE_TASK_ID_SEPARATOR = ":"

# 逻辑点种类：目标网格点计入目标进度；驱放原始探测使用独立身份且不计入进度。
POINT_KIND_TARGET = "target"
POINT_KIND_DRIVER_RAW = "driver_raw_point"
_POINT_KINDS = (POINT_KIND_TARGET, POINT_KIND_DRIVER_RAW)
DRIVER_MAPPING_HIT_TOLERANCE_DB = 0.2
DRIVER_MAPPING_SOURCE_EPSILON_DB = 1e-9
MAX_SCAN_ROUND = 2**63 - 1

_UTC_TIMESTAMP_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_CABLE_PATHS = ("path1", "path2")


class ResumeContractError(ValueError):
    """阶段任务存档领域契约校验失败（纯领域错误，不进入跨层异常分类）。"""


@dataclass(frozen=True)
class StageSpec:
    """一个固定阶段的测量类型与正式结果 schema 映射。"""

    stage: str
    measurement_type: str
    formal_result_schema_version: str


STAGE_SPECS: Mapping[str, StageSpec] = MappingProxyType(
    {
        STAGE_CABLE_LOSS: StageSpec(
            STAGE_CABLE_LOSS,
            MEASUREMENT_TYPE_CABLE_LOSS,
            FORMAL_RESULT_SCHEMA_CABLE_LOSS,
        ),
        STAGE_DRIVER_MAPPING: StageSpec(
            STAGE_DRIVER_MAPPING,
            MEASUREMENT_TYPE_DRIVER_POWER_MAPPING,
            FORMAL_RESULT_SCHEMA_DRIVER_MAPPING,
        ),
        STAGE_AMPLIFIER: StageSpec(
            STAGE_AMPLIFIER,
            MEASUREMENT_TYPE_AMPLIFIER,
            FORMAL_RESULT_SCHEMA_AMPLIFIER,
        ),
    }
)


def _require_text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ResumeContractError(f"{label} 必须是非空且无首尾空白的字符串")
    return value


def _require_bool(value: Any, label: str) -> bool:
    if not isinstance(value, bool):
        raise ResumeContractError(f"{label} 必须是布尔值")
    return value


def _finite_number(value: Any, label: str, *, positive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ResumeContractError(f"{label} 必须是数值，收到 {type(value).__name__}")
    try:
        number = float(value)
    except OverflowError as error:
        raise ResumeContractError(f"{label} 必须是有限数值") from error
    if not (number == number and number not in (float("inf"), float("-inf"))):
        raise ResumeContractError(f"{label} 必须是有限数值")
    if positive and number <= 0:
        raise ResumeContractError(f"{label} 必须大于 0")
    return number


def _positive_int(value: Any, label: str) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value < 1
        or value > MAX_SCAN_ROUND
    ):
        raise ResumeContractError(f"{label} 必须是正整数")
    return value


def _nonnegative_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ResumeContractError(f"{label} 必须是非负整数")
    return value


def _coerce_enum(value: Any, enum_type: type[Enum], label: str) -> Any:
    if isinstance(value, enum_type):
        return value
    if isinstance(value, str):
        try:
            return enum_type(value)
        except ValueError:
            raise ResumeContractError(f"{label} 不是合法枚举值: {value!r}") from None
    raise ResumeContractError(f"{label} 必须是 {enum_type.__name__}，收到 {type(value).__name__}")


def validate_utc_timestamp(value: Any, label: str = "时间戳") -> str:
    """校验 UTC RFC3339 固定字符串 ``YYYY-MM-DDTHH:MM:SSZ``。"""
    if not isinstance(value, str) or not _UTC_TIMESTAMP_PATTERN.fullmatch(value):
        raise ResumeContractError(f"{label} 必须是 UTC RFC3339 字符串 YYYY-MM-DDTHH:MM:SSZ")
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        raise ResumeContractError(f"{label} 不是合法 UTC 时间: {value!r}") from None
    if parsed.strftime("%Y-%m-%dT%H:%M:%SZ") != value:
        raise ResumeContractError(f"{label} 不是规范 UTC 时间: {value!r}")
    return value


def validate_stage(stage: Any) -> str:
    """校验阶段名必须严格等于固定枚举之一（无大小写折叠）。"""
    if not isinstance(stage, str) or stage not in STAGE_SPECS:
        raise ResumeContractError(
            "阶段必须是固定枚举之一: " + ", ".join(STAGE_SPECS)
        )
    return stage


def validate_run_id_for_resume(run_id: Any) -> str:
    """复用既有 ``validate_run_id``，并显式拒绝冒号与空白。"""
    if not isinstance(run_id, str):
        raise ResumeContractError("run_id 必须是字符串")
    if ":" in run_id or any(character.isspace() for character in run_id):
        raise ResumeContractError("run_id 不能包含冒号或空白")
    try:
        return validate_run_id(run_id)
    except ValueError as error:
        raise ResumeContractError(str(error)) from None


def build_stage_task_id(run_id: str, stage: str) -> str:
    """按唯一规范 ``f"{run_id}:{stage}"`` 构造阶段任务身份。"""
    checked_run_id = validate_run_id_for_resume(run_id)
    checked_stage = validate_stage(stage)
    return f"{checked_run_id}{STAGE_TASK_ID_SEPARATOR}{checked_stage}"


def parse_stage_task_id(stage_task_id: Any) -> tuple[str, str]:
    """只接受单个 ASCII 冒号且两侧严格匹配的规范 ``stage_task_id``。"""
    if not isinstance(stage_task_id, str) or not stage_task_id:
        raise ResumeContractError("stage_task_id 必须是非空规范字符串")
    if stage_task_id.count(STAGE_TASK_ID_SEPARATOR) != 1:
        raise ResumeContractError("stage_task_id 必须恰好包含一个 ASCII 冒号")
    run_id, stage = stage_task_id.split(STAGE_TASK_ID_SEPARATOR)
    checked_run_id = validate_run_id_for_resume(run_id)
    checked_stage = validate_stage(stage)
    if stage_task_id != f"{checked_run_id}:{checked_stage}":
        raise ResumeContractError("stage_task_id 不是规范编码")
    return checked_run_id, checked_stage


def measurement_type_for_stage(stage: str) -> str:
    return STAGE_SPECS[validate_stage(stage)].measurement_type


def formal_result_schema_for_stage(stage: str) -> str:
    return STAGE_SPECS[validate_stage(stage)].formal_result_schema_version


@dataclass(frozen=True)
class StageTaskIdentity:
    """阶段任务两层标识的完整冻结身份；各持久化列必须与固定映射一致。"""

    stage_task_id: str
    run_id: str
    stage: str
    measurement_type: str
    formal_result_schema_version: str

    def __post_init__(self) -> None:
        parsed_run_id, parsed_stage = parse_stage_task_id(self.stage_task_id)
        checked_run_id = validate_run_id_for_resume(self.run_id)
        checked_stage = validate_stage(self.stage)
        spec = STAGE_SPECS[checked_stage]
        if checked_run_id != parsed_run_id or checked_stage != parsed_stage:
            raise ResumeContractError("stage_task_id 与 run_id/stage 列不一致")
        if self.stage_task_id != build_stage_task_id(checked_run_id, checked_stage):
            raise ResumeContractError("stage_task_id 必须是规范 run_id:stage")
        if self.measurement_type != spec.measurement_type:
            raise ResumeContractError(
                f"阶段 {checked_stage} 的 measurement_type 固定为 {spec.measurement_type}"
            )
        if self.formal_result_schema_version != spec.formal_result_schema_version:
            raise ResumeContractError(
                f"阶段 {checked_stage} 的 formal_result_schema_version 固定为 "
                f"{spec.formal_result_schema_version}"
            )

    @classmethod
    def create(cls, run_id: str, stage: str) -> "StageTaskIdentity":
        checked_run_id = validate_run_id_for_resume(run_id)
        checked_stage = validate_stage(stage)
        spec = STAGE_SPECS[checked_stage]
        return cls(
            stage_task_id=build_stage_task_id(checked_run_id, checked_stage),
            run_id=checked_run_id,
            stage=checked_stage,
            measurement_type=spec.measurement_type,
            formal_result_schema_version=spec.formal_result_schema_version,
        )

    @classmethod
    def from_stage_task_id(cls, stage_task_id: str) -> "StageTaskIdentity":
        run_id, stage = parse_stage_task_id(stage_task_id)
        return cls.create(run_id, stage)

    @property
    def measurement_id_basis(self) -> str:
        """正式 DTO 的 measurement_id 与 publish intent key 使用 stage_task_id。"""
        return self.stage_task_id


# ---------------------------------------------------------------------------
# TaskDeliveryStatus：最终交付与修复转换表
# ---------------------------------------------------------------------------

class TaskDeliveryStatus(str, Enum):
    """阶段任务 SQLite 交付状态（NOT NULL，无默认空值）。

    独立于 manifest ``ArtifactStatus`` 与既有 ``RunStatus``/``StageStatus``；
    ``REPAIRING`` 只存在于本枚举，不写入 manifest ``ArtifactStatus``。
    """

    MEASURING = "MEASURING"
    PENDING_PUBLISH = "PENDING_PUBLISH"
    PENDING_DELIVERY = "PENDING_DELIVERY"
    DELIVERY_FAILED = "DELIVERY_FAILED"
    REPAIRING = "REPAIRING"
    DELIVERED = "DELIVERED"


INITIAL_TASK_DELIVERY_STATUS = TaskDeliveryStatus.MEASURING
TASK_DELIVERY_STATUS_VALUES: tuple[str, ...] = tuple(
    item.value for item in TaskDeliveryStatus
)

TASK_DELIVERY_TRANSITIONS: Mapping[
    TaskDeliveryStatus, frozenset[TaskDeliveryStatus]
] = MappingProxyType(
    {
        TaskDeliveryStatus.MEASURING: frozenset({TaskDeliveryStatus.PENDING_PUBLISH}),
        TaskDeliveryStatus.PENDING_PUBLISH: frozenset(
            {TaskDeliveryStatus.PENDING_DELIVERY}
        ),
        TaskDeliveryStatus.PENDING_DELIVERY: frozenset(
            {
                TaskDeliveryStatus.DELIVERY_FAILED,
                TaskDeliveryStatus.DELIVERED,
                TaskDeliveryStatus.REPAIRING,
            }
        ),
        TaskDeliveryStatus.DELIVERY_FAILED: frozenset(
            {
                TaskDeliveryStatus.PENDING_DELIVERY,
                TaskDeliveryStatus.DELIVERY_FAILED,
            }
        ),
        TaskDeliveryStatus.REPAIRING: frozenset(
            {
                TaskDeliveryStatus.DELIVERED,
                TaskDeliveryStatus.REPAIRING,
            }
        ),
        TaskDeliveryStatus.DELIVERED: frozenset({TaskDeliveryStatus.REPAIRING}),
    }
)

DELIVERY_CONFLICT_REASON = "delivery_state_conflict"
DELIVERY_CONFLICT_INTENT_STATUS = "unresolved"
DELIVERY_CONFLICT_DETECTION_ENTRY = "domain.resume.models.evaluate_delivery_transition"
DELIVERY_CONFLICT_HANDLING_STEP = "S4.2"


class PublishIntentStatus(str, Enum):
    """发布意图元数据状态；只描述意图，不拥有 TaskDeliveryStatus。"""

    PENDING = "pending"
    UNRESOLVED = "unresolved"


@dataclass(frozen=True)
class PublishIntent:
    """按阶段任务隔离的发布意图；唯一键包含 stage_task_id。"""

    stage_task_id: str
    intent_id: str
    status: PublishIntentStatus
    reason: str | None = None
    detection_entry: str | None = None
    handling_step: str | None = None

    def __post_init__(self) -> None:
        parse_stage_task_id(self.stage_task_id)
        _require_text(self.intent_id, "intent_id")
        status = _coerce_enum(self.status, PublishIntentStatus, "发布意图状态")
        object.__setattr__(self, "status", status)
        if status is PublishIntentStatus.UNRESOLVED:
            _require_text(self.reason, "unresolved 发布意图 reason")
            _require_text(self.detection_entry, "unresolved 发布意图 detection_entry")
            _require_text(self.handling_step, "unresolved 发布意图 handling_step")
        else:
            if self.reason is not None:
                _require_text(self.reason, "发布意图 reason")
            if self.detection_entry is not None:
                _require_text(self.detection_entry, "发布意图 detection_entry")
            if self.handling_step is not None:
                _require_text(self.handling_step, "发布意图 handling_step")

    @property
    def unique_key(self) -> tuple[str, str]:
        return (self.stage_task_id, self.intent_id)


@dataclass(frozen=True)
class DeliveryFacts:
    """交付状态转换所需的全部事实；默认全部为 False，调用方必须显式证明。"""

    valid_points_complete: bool = False
    grid_complete: bool = False
    complete_valid_round_exists: bool = False
    protection_cleared: bool = False
    publish_eligibility_passed: bool = False
    formal_result_registered: bool = False
    manifest_failed_artifact: bool = False
    delivery_failure: bool = False
    explicit_retry_failed: bool = False
    retry_failed_before_leaving: bool = False
    csv_completed: bool = False
    report_completed: bool = False
    artifact_files_verified: bool = False
    completed_artifact_issue: bool = False
    explicit_repair: bool = False
    repair_verified: bool = False
    repair_failed: bool = False
    manifest_fact_conflict: bool = False
    delivery_reason: str | None = None

    def __post_init__(self) -> None:
        for name in (
            "valid_points_complete",
            "grid_complete",
            "complete_valid_round_exists",
            "protection_cleared",
            "publish_eligibility_passed",
            "formal_result_registered",
            "manifest_failed_artifact",
            "delivery_failure",
            "explicit_retry_failed",
            "retry_failed_before_leaving",
            "csv_completed",
            "report_completed",
            "artifact_files_verified",
            "completed_artifact_issue",
            "explicit_repair",
            "repair_verified",
            "repair_failed",
            "manifest_fact_conflict",
        ):
            _require_bool(getattr(self, name), name)
        if self.delivery_reason is not None and not isinstance(self.delivery_reason, str):
            raise ResumeContractError("delivery_reason 必须是字符串或 None")

    @property
    def measurement_complete(self) -> bool:
        """测量完成/可发布：有效点/网格完整、无未清除保护且存在完整有效轮次。"""
        return (
            self.valid_points_complete
            and self.grid_complete
            and self.complete_valid_round_exists
            and self.protection_cleared
        )


@dataclass(frozen=True)
class DeliveryTransitionDecision:
    """交付状态转换的唯一判定结果；拒绝或冲突时结果状态保持不变。"""

    allowed: bool
    from_status: TaskDeliveryStatus
    to_status: TaskDeliveryStatus
    reason_code: str | None = None
    persisted_delivery_reason: str | None = None
    conflict: bool = False
    intent_status: str | None = None
    intent_reason: str | None = None
    detection_entry: str | None = None
    handling_step: str | None = None
    ledger_required: bool = False

    @property
    def status_changed(self) -> bool:
        return self.allowed and self.to_status is not self.from_status


def _delivery_reject(
    current: TaskDeliveryStatus,
    target: TaskDeliveryStatus,
    reason_code: str,
) -> DeliveryTransitionDecision:
    return DeliveryTransitionDecision(
        allowed=False,
        from_status=current,
        to_status=current,
        reason_code=reason_code,
    )


def evaluate_delivery_transition(
    current_status: TaskDeliveryStatus | str,
    target_status: TaskDeliveryStatus | str,
    facts: DeliveryFacts,
    *,
    delivery_reason: str | None = None,
) -> DeliveryTransitionDecision:
    """唯一冻结交付转换判定；任一未列出的转换或条件不足全部拒绝。

    ``PENDING_DELIVERY``/``DELIVERY_FAILED`` 与 manifest 事实冲突时保持当前状态
    不改写，并给出持久 ``unresolved`` 意图元数据（固定 reason 与责任入口/步骤），
    由显式 retry/repair 或人工核对解决，禁止互相猜测转换。
    """
    if not isinstance(facts, DeliveryFacts):
        raise ResumeContractError("facts 必须是 DeliveryFacts")
    current = _coerce_enum(current_status, TaskDeliveryStatus, "当前交付状态")
    target = _coerce_enum(target_status, TaskDeliveryStatus, "目标交付状态")
    reason = delivery_reason if delivery_reason is not None else facts.delivery_reason

    if current in (
        TaskDeliveryStatus.PENDING_DELIVERY,
        TaskDeliveryStatus.DELIVERY_FAILED,
    ) and facts.manifest_fact_conflict:
        return DeliveryTransitionDecision(
            allowed=False,
            from_status=current,
            to_status=current,
            reason_code=DELIVERY_CONFLICT_REASON,
            conflict=True,
            intent_status=DELIVERY_CONFLICT_INTENT_STATUS,
            intent_reason=DELIVERY_CONFLICT_REASON,
            detection_entry=DELIVERY_CONFLICT_DETECTION_ENTRY,
            handling_step=DELIVERY_CONFLICT_HANDLING_STEP,
            ledger_required=True,
        )

    if target not in TASK_DELIVERY_TRANSITIONS.get(current, frozenset()):
        return _delivery_reject(current, target, "invalid_transition")

    if current is TaskDeliveryStatus.MEASURING:
        # 仅有效完整扫描完成时原子触发；未完成/受保护/不完整/缺失轮次禁止。
        if not facts.measurement_complete:
            return _delivery_reject(current, target, "measurement_not_complete")
    elif current is TaskDeliveryStatus.PENDING_PUBLISH:
        if not facts.publish_eligibility_passed:
            return _delivery_reject(current, target, "publish_eligibility_not_passed")
        if not facts.formal_result_registered:
            return _delivery_reject(current, target, "formal_result_not_registered")
    elif current is TaskDeliveryStatus.PENDING_DELIVERY:
        if target is TaskDeliveryStatus.DELIVERY_FAILED:
            if not facts.manifest_failed_artifact:
                return _delivery_reject(current, target, "manifest_failed_fact_required")
            if not facts.delivery_failure:
                return _delivery_reject(current, target, "delivery_failure_required")
        elif target is TaskDeliveryStatus.DELIVERED:
            if not facts.formal_result_registered:
                return _delivery_reject(current, target, "formal_result_not_registered")
            if not facts.csv_completed or not facts.report_completed:
                return _delivery_reject(current, target, "artifact_completion_required")
            if not facts.artifact_files_verified:
                return _delivery_reject(current, target, "artifact_files_verified_required")
        elif target is TaskDeliveryStatus.REPAIRING:
            if not facts.formal_result_registered:
                return _delivery_reject(current, target, "formal_result_not_registered")
            if not facts.completed_artifact_issue:
                return _delivery_reject(current, target, "completed_artifact_issue_required")
            if not facts.explicit_repair:
                return _delivery_reject(current, target, "explicit_repair_required")
    elif current is TaskDeliveryStatus.DELIVERY_FAILED:
        if target is TaskDeliveryStatus.PENDING_DELIVERY:
            if not facts.explicit_retry_failed:
                return _delivery_reject(current, target, "explicit_retry_failed_required")
        else:  # DELIVERY_FAILED -> DELIVERY_FAILED
            if not facts.explicit_retry_failed:
                return _delivery_reject(current, target, "explicit_retry_failed_required")
            if not facts.retry_failed_before_leaving:
                return _delivery_reject(current, target, "retry_failed_before_leaving_required")
            if not isinstance(reason, str) or not reason.strip():
                return _delivery_reject(current, target, "delivery_reason_required")
    elif current is TaskDeliveryStatus.DELIVERED:
        if not facts.completed_artifact_issue:
            return _delivery_reject(current, target, "completed_artifact_issue_required")
        if not facts.explicit_repair:
            return _delivery_reject(current, target, "explicit_repair_required")
    elif current is TaskDeliveryStatus.REPAIRING:
        if target is TaskDeliveryStatus.DELIVERED:
            if not facts.repair_verified:
                return _delivery_reject(current, target, "repair_verified_required")
        else:  # REPAIRING -> REPAIRING 失败自环
            if not facts.repair_failed:
                return _delivery_reject(current, target, "repair_failure_required")
            if not isinstance(reason, str) or not reason.strip():
                return _delivery_reject(current, target, "delivery_reason_required")

    persisted_reason = None
    if target is TaskDeliveryStatus.REPAIRING and target is current:
        persisted_reason = reason.strip() if isinstance(reason, str) else None
    elif target is TaskDeliveryStatus.DELIVERY_FAILED and target is current:
        persisted_reason = reason.strip() if isinstance(reason, str) else None
    return DeliveryTransitionDecision(
        allowed=True,
        from_status=current,
        to_status=target,
        persisted_delivery_reason=persisted_reason,
    )


# ---------------------------------------------------------------------------
# 测量/恢复生命周期状态机（事件与快照一致规则）
# ---------------------------------------------------------------------------

class ResumeLifecycleState(str, Enum):
    """阶段任务测量/恢复生命周期状态，独立于 TaskDeliveryStatus。"""

    MEASURING = "measuring"
    STOPPED = "stopped"
    INTERRUPTED = "interrupted"
    PROTECTION_BLOCKED = "protection_blocked"
    MEASUREMENT_COMPLETE = "measurement_complete"
    DELETED = "deleted"


class ResumeEvent(str, Enum):
    CREATE = "create"
    COMMIT_POINT = "commit_point"
    STOP = "stop"
    INTERRUPT = "interrupt"
    CONTINUE = "continue"
    PROTECTION_ABORT = "protection_abort"
    RESCAN = "rescan"
    MEASUREMENT_COMPLETE = "measurement_complete"
    DELETE = "delete"


_INITIAL_STATE = ResumeLifecycleState.MEASURING
INITIAL_RESUME_STATE = _INITIAL_STATE

RESUME_TRANSITIONS: Mapping[
    ResumeLifecycleState, Mapping[ResumeEvent, ResumeLifecycleState]
] = MappingProxyType(
    {
        ResumeLifecycleState.MEASURING: MappingProxyType(
            {
                ResumeEvent.COMMIT_POINT: ResumeLifecycleState.MEASURING,
                ResumeEvent.RESCAN: ResumeLifecycleState.MEASURING,
                ResumeEvent.STOP: ResumeLifecycleState.STOPPED,
                ResumeEvent.INTERRUPT: ResumeLifecycleState.INTERRUPTED,
                ResumeEvent.PROTECTION_ABORT: ResumeLifecycleState.PROTECTION_BLOCKED,
                ResumeEvent.MEASUREMENT_COMPLETE: ResumeLifecycleState.MEASUREMENT_COMPLETE,
                ResumeEvent.DELETE: ResumeLifecycleState.DELETED,
            }
        ),
        ResumeLifecycleState.STOPPED: MappingProxyType(
            {
                ResumeEvent.CONTINUE: ResumeLifecycleState.MEASURING,
                ResumeEvent.DELETE: ResumeLifecycleState.DELETED,
            }
        ),
        ResumeLifecycleState.INTERRUPTED: MappingProxyType(
            {
                ResumeEvent.CONTINUE: ResumeLifecycleState.MEASURING,
                ResumeEvent.DELETE: ResumeLifecycleState.DELETED,
            }
        ),
        ResumeLifecycleState.PROTECTION_BLOCKED: MappingProxyType(
            {
                ResumeEvent.CONTINUE: ResumeLifecycleState.MEASURING,
                ResumeEvent.DELETE: ResumeLifecycleState.DELETED,
            }
        ),
        ResumeLifecycleState.MEASUREMENT_COMPLETE: MappingProxyType({}),
        ResumeLifecycleState.DELETED: MappingProxyType({}),
    }
)


@dataclass(frozen=True)
class ResumeFacts:
    """恢复生命周期事件所需事实；默认全部为 False，必须显式证明。"""

    explicit_user_continue: bool = False
    safety_check_passed: bool = False
    protection_cleared: bool = False
    protection_active: bool = False
    protection_triggered_point: "LogicalPointIdentity | None" = None
    resume_start_position: "ResumeStartPosition | None" = None
    point_valid: bool = False
    point_identity: "LogicalPointIdentity | None" = None
    valid_points_complete: bool = False
    grid_complete: bool = False
    complete_valid_round_exists: bool = False
    rescan_requested: bool = False
    # 阶段删除资格双事实：交付资格（交付态 MEASURING 且未测完/未占用）与归属安全。
    delete_delivery_eligible: bool = False
    delete_ownership_clear: bool = False

    def __post_init__(self) -> None:
        for name in (
            "explicit_user_continue",
            "safety_check_passed",
            "protection_cleared",
            "protection_active",
            "point_valid",
            "valid_points_complete",
            "grid_complete",
            "complete_valid_round_exists",
            "rescan_requested",
            "delete_delivery_eligible",
            "delete_ownership_clear",
        ):
            _require_bool(getattr(self, name), name)
        if self.protection_triggered_point is not None and not isinstance(
            self.protection_triggered_point, LogicalPointIdentity
        ):
            raise ResumeContractError("protection_triggered_point 必须是 LogicalPointIdentity 或 None")
        if self.resume_start_position is not None and not isinstance(
            self.resume_start_position, ResumeStartPosition
        ):
            raise ResumeContractError("resume_start_position 必须是 ResumeStartPosition 或 None")
        if self.point_identity is not None and not isinstance(
            self.point_identity, LogicalPointIdentity
        ):
            raise ResumeContractError("point_identity 必须是 LogicalPointIdentity 或 None")


@dataclass(frozen=True)
class ResumeTransitionDecision:
    allowed: bool
    from_state: ResumeLifecycleState | None
    to_state: ResumeLifecycleState | None
    event: ResumeEvent
    reason_code: str | None = None
    rescan_start: "ResumeStartPosition | None" = None
    requires_protection_rescan: bool = False


def _resume_reject(
    current: ResumeLifecycleState | None,
    event: ResumeEvent,
    reason_code: str,
) -> ResumeTransitionDecision:
    return ResumeTransitionDecision(
        allowed=False,
        from_state=current,
        to_state=current,
        event=event,
        reason_code=reason_code,
    )


def _protection_rescan_start_matches(
    triggered: LogicalPointIdentity,
    start: ResumeStartPosition,
) -> bool:
    """保护后继续必须从触发频点起点新轮次重扫；阶段归属由统一守卫判定。"""
    if start.frequency_ghz != triggered.frequency_ghz:
        return False
    if start.scan_round <= triggered.scan_round:
        return False
    if start.reason != "protection_rescan":
        return False
    if triggered.path is not None and start.path != triggered.path:
        return False
    return True


def evaluate_resume_transition(
    current_state: ResumeLifecycleState | str | None,
    event: ResumeEvent | str,
    facts: ResumeFacts,
    *,
    stage_task_id: str | None = None,
) -> ResumeTransitionDecision:
    """唯一冻结测量/恢复生命周期判定；未列出的组合与未满足守卫全部拒绝。"""
    if not isinstance(facts, ResumeFacts):
        raise ResumeContractError("facts 必须是 ResumeFacts")
    if stage_task_id is not None:
        parse_stage_task_id(stage_task_id)
    current = (
        None
        if current_state is None
        else _coerce_enum(current_state, ResumeLifecycleState, "当前恢复状态")
    )
    checked_event = _coerce_enum(event, ResumeEvent, "恢复事件")

    # 统一 payload 归属守卫：在任何事件分支逻辑之前校验所有非 None 的阶段
    # payload。携带阶段数据却缺少目标 stage_task_id 时 fail closed；显式身份时
    # foreign payload 一律拒绝（即使当前事件分支并不实际使用该字段）。无 payload
    # 的纯转换仍可省略目标身份；这是阶段归属的唯一判定点。
    payload_fields = (
        (facts.point_identity, "point_identity_mismatch", "point_identity_stage_required"),
        (
            facts.protection_triggered_point,
            "protection_point_stage_mismatch",
            "protection_point_stage_required",
        ),
        (
            facts.resume_start_position,
            "resume_start_stage_mismatch",
            "resume_start_stage_required",
        ),
    )
    for payload, mismatch_reason, required_reason in payload_fields:
        if payload is None:
            continue
        if stage_task_id is None:
            return _resume_reject(current, checked_event, required_reason)
        if payload.stage_task_id != stage_task_id:
            return _resume_reject(current, checked_event, mismatch_reason)

    if checked_event is ResumeEvent.CREATE:
        if current is not None:
            return _resume_reject(current, checked_event, "already_created")
        return ResumeTransitionDecision(
            allowed=True,
            from_state=None,
            to_state=_INITIAL_STATE,
            event=checked_event,
        )
    if current is None:
        return _resume_reject(None, checked_event, "task_not_created")

    events = RESUME_TRANSITIONS.get(current, MappingProxyType({}))
    if checked_event not in events:
        return _resume_reject(current, checked_event, "invalid_transition")
    target = events[checked_event]

    if checked_event is ResumeEvent.DELETE:
        # 生命周期 DELETE 仅覆盖 MEASURING/STOPPED/INTERRUPTED/PROTECTION_BLOCKED；
        # 仍需交付资格与归属安全双显式事实，不要求先伪造 STOP。
        if not facts.delete_delivery_eligible:
            return _resume_reject(current, checked_event, "delete_delivery_not_eligible")
        if not facts.delete_ownership_clear:
            return _resume_reject(current, checked_event, "delete_ownership_not_clear")
    elif checked_event is ResumeEvent.COMMIT_POINT:
        if not facts.point_valid or facts.point_identity is None:
            return _resume_reject(current, checked_event, "point_invalid")
    elif checked_event is ResumeEvent.PROTECTION_ABORT:
        triggered = facts.protection_triggered_point
        if triggered is None:
            return _resume_reject(current, checked_event, "protection_point_required")
        if not facts.protection_active:
            return _resume_reject(current, checked_event, "protection_not_active")
    elif checked_event is ResumeEvent.RESCAN:
        if not facts.rescan_requested:
            return _resume_reject(current, checked_event, "rescan_not_requested")
        if facts.protection_active:
            return _resume_reject(current, checked_event, "protection_active")
        if (
            facts.protection_triggered_point is not None
            and not facts.protection_cleared
        ):
            return _resume_reject(current, checked_event, "protection_clearance_required")
    elif checked_event is ResumeEvent.MEASUREMENT_COMPLETE:
        if not (
            facts.valid_points_complete
            and facts.grid_complete
            and facts.complete_valid_round_exists
        ):
            return _resume_reject(current, checked_event, "measurement_incomplete")
        if facts.protection_active or not facts.protection_cleared:
            return _resume_reject(current, checked_event, "protection_active")
    elif checked_event is ResumeEvent.CONTINUE:
        if not facts.explicit_user_continue:
            return _resume_reject(current, checked_event, "explicit_continue_required")
        if not facts.safety_check_passed:
            return _resume_reject(current, checked_event, "safety_check_required")
        if facts.protection_active:
            return _resume_reject(current, checked_event, "protection_active")
        triggered = facts.protection_triggered_point
        if triggered is not None and not facts.protection_cleared:
            return _resume_reject(
                current, checked_event, "protection_clearance_required"
            )
        start = facts.resume_start_position
        if current is ResumeLifecycleState.PROTECTION_BLOCKED:
            if not facts.protection_cleared:
                return _resume_reject(current, checked_event, "protection_clearance_required")
            if triggered is None or start is None:
                return _resume_reject(
                    current, checked_event, "protection_rescan_start_required"
                )
            if not _protection_rescan_start_matches(triggered, start):
                return _resume_reject(
                    current, checked_event, "protection_rescan_wrong_start"
                )
            return ResumeTransitionDecision(
                allowed=True,
                from_state=current,
                to_state=target,
                event=checked_event,
                rescan_start=start,
                requires_protection_rescan=True,
            )
        if start is None:
            return _resume_reject(current, checked_event, "resume_start_required")
        if triggered is not None:
            if not _protection_rescan_start_matches(triggered, start):
                return _resume_reject(
                    current, checked_event, "protection_rescan_wrong_start"
                )
        return ResumeTransitionDecision(
            allowed=True,
            from_state=current,
            to_state=target,
            event=checked_event,
            rescan_start=start,
            requires_protection_rescan=triggered is not None,
        )

    return ResumeTransitionDecision(
        allowed=True,
        from_state=current,
        to_state=target,
        event=checked_event,
    )


# ---------------------------------------------------------------------------
# 扫描轮次、轮次历史与正式结果轮次选择
# ---------------------------------------------------------------------------

class ScanRoundStatus(str, Enum):
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    PROTECTION_ABORTED = "protection_aborted"
    INTERRUPTED = "interrupted"


@dataclass(frozen=True)
class ScanRound:
    """一次扫描轮次；已完成且非保护的有效轮次才可进入正式结果。"""

    stage_task_id: str
    scan_round: int
    status: ScanRoundStatus
    started_at: str
    ended_at: str | None = None
    protection_triggered: bool = False

    def __post_init__(self) -> None:
        parse_stage_task_id(self.stage_task_id)
        _positive_int(self.scan_round, "scan_round")
        status = _coerce_enum(self.status, ScanRoundStatus, "扫描轮次状态")
        object.__setattr__(self, "status", status)
        validate_utc_timestamp(self.started_at, "started_at")
        _require_bool(self.protection_triggered, "protection_triggered")
        if self.ended_at is not None:
            validate_utc_timestamp(self.ended_at, "ended_at")
            if self.ended_at < self.started_at:
                raise ResumeContractError("ended_at 不能早于 started_at")
        if status is ScanRoundStatus.COMPLETED:
            if self.ended_at is None:
                raise ResumeContractError("完成的扫描轮次必须有结束时间")
            if self.protection_triggered:
                raise ResumeContractError("保护触发的轮次不能判为完成")
        elif status is ScanRoundStatus.PROTECTION_ABORTED:
            if not self.protection_triggered:
                raise ResumeContractError("保护中止轮次必须标记 protection_triggered")
        else:
            if self.protection_triggered:
                raise ResumeContractError("仅保护中止轮次可标记 protection_triggered")
            if status is ScanRoundStatus.IN_PROGRESS and self.ended_at is not None:
                raise ResumeContractError("进行中的扫描轮次不能有结束时间")

    @property
    def is_valid_completed(self) -> bool:
        return (
            self.status is ScanRoundStatus.COMPLETED
            and not self.protection_triggered
            and self.ended_at is not None
        )

    @property
    def read_only_viewable(self) -> bool:
        """旧轮次（含保护/中断轮次）只读可查看，不原地改写。"""
        return True


def select_formal_result_round(
    rounds: Iterable[ScanRound],
    *,
    stage_task_id: str,
) -> ScanRound:
    """选择正式结果轮次；仅驱放映射允许跨轮，非驱放维持单轮语义。

    - 线损/主功放：只允许唯一一个完成且非保护的有效轮次进入正式结果；
    - 驱放映射：同一频点可能跨轮重试，正式结果按频点选择最新完整非保护轮
      （由 :func:`select_driver_mapping_formal_rounds` 结合点事实核验）；这里返回
      这些贡献轮次中最新的完成非保护轮作为阶段正式结果轮次。
    """
    parse_stage_task_id(stage_task_id)
    _run_id, stage = parse_stage_task_id(stage_task_id)
    items = tuple(rounds)
    for item in items:
        if not isinstance(item, ScanRound):
            raise ResumeContractError("rounds 必须全部是 ScanRound")
        if item.stage_task_id != stage_task_id:
            raise ResumeContractError("轮次不能混入其它阶段任务")
    valid = [item for item in items if item.is_valid_completed]
    if not valid:
        raise ResumeContractError("没有完整有效的扫描轮次可进入正式结果")
    if stage == STAGE_DRIVER_MAPPING:
        return max(valid, key=lambda item: item.scan_round)
    if len(valid) > 1:
        raise ResumeContractError("只允许一个完成且非保护的有效轮次进入正式结果")
    return valid[0]


def _validate_driver_mapping_round_inputs(
    rounds: Iterable[ScanRound],
    points: Iterable[CommittedPoint],
    grid: PlannedMeasurementGrid,
) -> tuple[tuple[ScanRound, ...], tuple[CommittedPoint, ...]]:
    """校验驱放映射逐频点完成判据的输入归属与合法性。"""
    if not isinstance(grid, PlannedMeasurementGrid):
        raise ResumeContractError("grid 必须是 PlannedMeasurementGrid")
    if grid.stage != STAGE_DRIVER_MAPPING:
        raise ResumeContractError("驱放映射逐频点完成判据只适用于 driver_mapping 阶段")
    round_items = tuple(rounds)
    seen_rounds: set[int] = set()
    for item in round_items:
        if not isinstance(item, ScanRound):
            raise ResumeContractError("rounds 必须全部是 ScanRound")
        if item.stage_task_id != grid.stage_task_id:
            raise ResumeContractError("轮次必须属于目标阶段任务")
        if item.scan_round in seen_rounds:
            raise ResumeContractError("同一阶段任务的扫描轮次号不能重复")
        seen_rounds.add(item.scan_round)
    point_items = tuple(points)
    for item in point_items:
        if not isinstance(item, CommittedPoint):
            raise ResumeContractError("points 必须全部是 CommittedPoint")
        if item.point.stage_task_id != grid.stage_task_id:
            raise ResumeContractError("点事实必须属于目标阶段任务")
        if item.point.measurement_type != STAGE_SPECS[STAGE_DRIVER_MAPPING].measurement_type:
            raise ResumeContractError("点事实 measurement_type 与驱放映射阶段不一致")
    return round_items, point_items


def driver_mapping_frequency_round_has_distinct_raw_support(
    points: Iterable[CommittedPoint],
    *,
    frequency_ghz: float,
    scan_round: int,
    target_inputs_dbm: Iterable[float],
) -> bool:
    """Require every target hit to match a distinct same-round raw probe."""
    try:
        targets = tuple(float(target) for target in target_inputs_dbm)
    except (TypeError, ValueError, OverflowError):
        return False
    frequency_points = tuple(
        item
        for item in points
        if item.is_valid_measured_point
        and item.point.frequency_ghz == frequency_ghz
        and item.point.scan_round == scan_round
    )
    raw_rows: list[tuple[float, float]] = []
    target_rows: dict[float, tuple[float, float, float]] = {}
    try:
        for item in frequency_points:
            values = item.values
            if item.point.kind == POINT_KIND_DRIVER_RAW:
                source = values["source_power_dbm"]
                output = values["driver_output_power_dbm"]
                gain = values["gain_db"]
                analyzer_raw = values["analyzer_raw_dbm"]
                if (
                    any(isinstance(value, bool) for value in (source, output, gain, analyzer_raw))
                    or any(not isinstance(value, (int, float)) for value in (source, output, gain, analyzer_raw))
                    or any(not math.isfinite(float(value)) for value in (source, output, gain, analyzer_raw))
                    or abs(float(gain) - (float(output) - float(source))) > DRIVER_MAPPING_SOURCE_EPSILON_DB
                ):
                    return False
                if item.point.source_power_dbm is None or abs(
                    float(source) - float(item.point.source_power_dbm)
                ) > DRIVER_MAPPING_SOURCE_EPSILON_DB:
                    return False
                raw_rows.append((float(source), float(output)))
            elif item.point.kind == POINT_KIND_TARGET:
                target = item.point.target_input_dbm
                if target is None or target not in targets or target in target_rows:
                    return False
                source = values["source_power_dbm"]
                output = values["driver_output_power_dbm"]
                target_body = values["target_input_power_dbm"]
                gain = values["gain_db"]
                if any(
                    isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(float(value))
                    for value in (source, output, target_body, gain)
                ):
                    return False
                if (
                    abs(float(gain) - (float(output) - float(source)))
                    > DRIVER_MAPPING_SOURCE_EPSILON_DB
                ):
                    return False
                target_rows[float(target)] = (
                    float(source), float(output), float(target_body)
                )
    except (KeyError, TypeError, ValueError, OverflowError):
        return False
    if not raw_rows or set(target_rows) != set(targets):
        return False

    candidates: list[list[int]] = []
    for target in targets:
        source, output, target_body = target_rows[target]
        if (
            abs(target_body - target) > DRIVER_MAPPING_SOURCE_EPSILON_DB
            or abs(output - target)
            > DRIVER_MAPPING_HIT_TOLERANCE_DB + DRIVER_MAPPING_SOURCE_EPSILON_DB
        ):
            return False
        matching_raw = [
            index
            for index, (raw_source, raw_output) in enumerate(raw_rows)
            if abs(raw_source - source) <= DRIVER_MAPPING_SOURCE_EPSILON_DB
            and abs(raw_output - output) <= DRIVER_MAPPING_HIT_TOLERANCE_DB
        ]
        if not matching_raw:
            return False
        candidates.append(matching_raw)

    raw_to_target: dict[int, int] = {}

    def assign(target_index: int, visited: set[int]) -> bool:
        for raw_index in candidates[target_index]:
            if raw_index in visited:
                continue
            visited.add(raw_index)
            previous_target = raw_to_target.get(raw_index)
            if previous_target is None or assign(previous_target, visited):
                raw_to_target[raw_index] = target_index
                return True
        return False

    return all(assign(index, set()) for index in range(len(targets)))


def _driver_frequency_round_views(
    round_items: tuple[ScanRound, ...],
    point_items: tuple[CommittedPoint, ...],
    grid: PlannedMeasurementGrid,
) -> dict[float, tuple[ScanRound | None, bool, bool]]:
    """独立派生每个冻结频点的最新相关轮、目标齐备与同轮 raw 事实。

    同一频点取包含有效已提交点（target 或 raw）的最新轮次（包含未完成轮与
    保护中止轮），不向更旧轮次回退拼接。该最新轮本身还必须完整有效且非保护；
    目标覆盖全部冻结目标输入且同一轮内存在有效 raw probe 才能闭合。
    """
    valid_points = tuple(
        item for item in point_items if item.is_valid_measured_point
    )
    target_set = set(grid.target_inputs_dbm)
    views: dict[float, tuple[ScanRound | None, bool, bool]] = {}
    for frequency in grid.frequencies:
        relevant_rounds = sorted(
            {
                item.scan_round: item
                for item in round_items
                if any(
                    point.point.scan_round == item.scan_round
                    and point.point.frequency_ghz == frequency
                    and point.point.kind in (POINT_KIND_TARGET, POINT_KIND_DRIVER_RAW)
                    for point in valid_points
                )
            }.values(),
            key=lambda item: item.scan_round,
        )
        if not relevant_rounds:
            views[frequency] = (None, False, False)
            continue
        latest = relevant_rounds[-1]
        covered_targets = {
            point.point.target_input_dbm
            for point in valid_points
            if point.point.scan_round == latest.scan_round
            and point.point.frequency_ghz == frequency
            and point.point.kind == POINT_KIND_TARGET
            and point.point.target_input_dbm in target_set
        }
        targets_complete = target_set <= covered_targets
        raw_present = any(
            point.point.scan_round == latest.scan_round
            and point.point.frequency_ghz == frequency
            and point.point.kind == POINT_KIND_DRIVER_RAW
            for point in valid_points
        )
        raw_support_complete = raw_present and driver_mapping_frequency_round_has_distinct_raw_support(
            valid_points,
            frequency_ghz=frequency,
            scan_round=latest.scan_round,
            target_inputs_dbm=grid.target_inputs_dbm,
        )
        views[frequency] = (latest, targets_complete, raw_support_complete)
    return views


def select_driver_mapping_formal_rounds(
    rounds: Iterable[ScanRound],
    points: Iterable[CommittedPoint],
    grid: PlannedMeasurementGrid,
    *,
    require_all_frequencies: bool = True,
) -> dict[float, ScanRound]:
    """按冻结目标网格逐频点选择驱放映射最新完整有效非保护轮次。

    每个频点独立取包含有效已提交点的最新相关轮次（不向更旧轮次回退），该轮次
    自身必须完整有效且非保护中止，并在同一轮覆盖全部目标输入且存在同轮有效
    raw probe；正式 target 命中与 raw probe 只来自这一个轮次。不同频点可以来自
    不同扫描轮次，但每个被选频点轮次都必须自身满足完成条件。
    """
    round_items, point_items = _validate_driver_mapping_round_inputs(
        rounds, points, grid
    )
    views = _driver_frequency_round_views(round_items, point_items, grid)
    selected: dict[float, ScanRound] = {}
    problems: list[str] = []
    for frequency in grid.frequencies:
        latest, targets_complete, raw_present = views[frequency]
        if latest is None:
            problems.append(f"{frequency:g} GHz 缺少包含有效点的扫描轮次")
            continue
        if not latest.is_valid_completed:
            problems.append(
                f"{frequency:g} GHz 最新扫描轮次 {latest.scan_round} 未完成或受保护"
            )
            continue
        if not targets_complete:
            problems.append(
                f"{frequency:g} GHz 最新扫描轮次 {latest.scan_round} 目标输入未齐"
            )
            continue
        if not raw_present:
            problems.append(
                f"{frequency:g} GHz 最新扫描轮次 {latest.scan_round} 缺少同轮原始探测"
            )
            continue
        selected[frequency] = latest
    if require_all_frequencies and problems:
        raise ResumeContractError("驱放映射完成事实不完整: " + "; ".join(problems))
    return selected


# ---------------------------------------------------------------------------
# 有效点逻辑身份、提交记录与进度
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class LogicalPointIdentity:
    """逻辑点稳定身份：含 stage_task_id、类型、路径/目标/功率坐标与扫描轮次。

    不使用回调次数或列表位置；同一逻辑点重试在同一扫描轮次内键相同，可幂等
    去重；不同扫描轮次是不同事实，旧轮次只读可查看。
    """

    stage_task_id: str
    measurement_type: str
    scan_round: int
    frequency_ghz: float
    path: str | None = None
    target_input_dbm: float | None = None
    power_dbm: float | None = None
    kind: str = POINT_KIND_TARGET
    source_power_dbm: float | None = None

    def __post_init__(self) -> None:
        _run_id, stage = parse_stage_task_id(self.stage_task_id)
        spec = STAGE_SPECS[stage]
        if self.measurement_type != spec.measurement_type:
            raise ResumeContractError("点身份 measurement_type 与阶段映射不一致")
        _positive_int(self.scan_round, "scan_round")
        object.__setattr__(
            self,
            "frequency_ghz",
            _finite_number(self.frequency_ghz, "frequency_ghz", positive=True),
        )
        kind = _require_text(self.kind, "kind")
        if kind not in _POINT_KINDS:
            raise ResumeContractError(
                f"点种类必须是 {'/'.join(_POINT_KINDS)} 之一"
            )
        object.__setattr__(self, "kind", kind)
        if kind == POINT_KIND_DRIVER_RAW:
            if stage != STAGE_DRIVER_MAPPING:
                raise ResumeContractError("驱放原始探测只允许出现在驱放映射阶段")
            if self.source_power_dbm is None:
                raise ResumeContractError("驱放原始探测必须给出源功率坐标")
            if (
                self.path is not None
                or self.target_input_dbm is not None
                or self.power_dbm is not None
            ):
                raise ResumeContractError("驱放原始探测不得携带路径、目标或功率坐标")
            object.__setattr__(
                self,
                "source_power_dbm",
                _finite_number(self.source_power_dbm, "source_power_dbm"),
            )
            return
        if self.source_power_dbm is not None:
            raise ResumeContractError("目标网格点不得携带源功率坐标")
        if stage == STAGE_CABLE_LOSS:
            if self.path not in _CABLE_PATHS:
                raise ResumeContractError("线损点身份必须给出 path1/path2 路径坐标")
            if self.target_input_dbm is not None or self.power_dbm is not None:
                raise ResumeContractError("线损点身份不得携带目标或功率坐标")
        elif stage == STAGE_DRIVER_MAPPING:
            if self.target_input_dbm is None:
                raise ResumeContractError("驱放点身份必须给出目标输入功率坐标")
            if self.path is not None or self.power_dbm is not None:
                raise ResumeContractError("驱放点身份不得携带路径或功率坐标")
            object.__setattr__(
                self,
                "target_input_dbm",
                _finite_number(self.target_input_dbm, "target_input_dbm"),
            )
        else:
            if self.power_dbm is None:
                raise ResumeContractError("主功放点身份必须给出功率坐标")
            if self.path is not None or self.target_input_dbm is not None:
                raise ResumeContractError("主功放点身份不得携带路径或目标坐标")
            object.__setattr__(
                self,
                "power_dbm",
                _finite_number(self.power_dbm, "power_dbm"),
            )

    @property
    def logical_key(self) -> tuple[Any, ...]:
        return (
            self.stage_task_id,
            self.measurement_type,
            self.scan_round,
            self.frequency_ghz,
            self.path,
            self.target_input_dbm,
            self.power_dbm,
            self.kind,
            self.source_power_dbm,
        )


@dataclass(frozen=True)
class CommittedPoint:
    """一个已提交测量点；只有完整且有效的点计入进度/正式结果。"""

    point: LogicalPointIdentity
    values: Mapping[str, Any]
    valid: bool
    complete: bool

    def __post_init__(self) -> None:
        if not isinstance(self.point, LogicalPointIdentity):
            raise ResumeContractError("point 必须是 LogicalPointIdentity")
        if not isinstance(self.values, Mapping):
            raise ResumeContractError("values 必须是映射")
        object.__setattr__(self, "values", MappingProxyType(dict(self.values)))
        _require_bool(self.valid, "valid")
        _require_bool(self.complete, "complete")

    @property
    def has_measured_values(self) -> bool:
        """正文是否包含本点实测值：非空映射且至少一个值不是 ``None``。

        只判断“有数据”，不校验字段名或测量业务有效性（归 S2.1–S2.4）；
        ``0``/``False``/空字符串仍是实际值，缺失值用 ``None`` 表示。
        """
        return bool(self.values) and any(
            value is not None for value in self.values.values()
        )

    @property
    def is_valid_measured_point(self) -> bool:
        """完整有效且正文含实测值；raw 与 target 都可用它表示已成功保存。"""
        return self.valid and self.complete and self.has_measured_values

    @property
    def is_counted_valid_point(self) -> bool:
        """只有目标网格点计入目标进度；驱放原始探测不计入。"""
        return (
            self.point.kind == POINT_KIND_TARGET
            and self.is_valid_measured_point
        )


@dataclass(frozen=True)
class PlannedMeasurementGrid:
    """三类测量的计划网格；用于完成边界与首版续测起点。"""

    stage_task_id: str
    stage: str
    frequencies: tuple[float, ...]
    paths: tuple[str, ...] = ()
    power_points_dbm: tuple[float, ...] = ()
    target_inputs_dbm: tuple[float, ...] = ()

    def __post_init__(self) -> None:
        _run_id, parsed_stage = parse_stage_task_id(self.stage_task_id)
        checked_stage = validate_stage(self.stage)
        if checked_stage != parsed_stage:
            raise ResumeContractError("计划网格 stage 与 stage_task_id 不一致")
        if not isinstance(self.frequencies, tuple) or not self.frequencies:
            raise ResumeContractError("计划频点必须是非空元组")
        frequencies = tuple(
            _finite_number(item, "计划频点", positive=True) for item in self.frequencies
        )
        if len(set(frequencies)) != len(frequencies):
            raise ResumeContractError("计划频点不能重复")
        object.__setattr__(self, "frequencies", frequencies)

        if checked_stage == STAGE_CABLE_LOSS:
            if not self.paths or not set(self.paths) <= set(_CABLE_PATHS):
                raise ResumeContractError("线损计划路径必须是 path1/path2 的非空集合")
            if len(set(self.paths)) != len(self.paths):
                raise ResumeContractError("线损计划路径不能重复")
            if self.power_points_dbm or self.target_inputs_dbm:
                raise ResumeContractError("线损计划网格不得携带功率或目标网格")
            object.__setattr__(self, "paths", tuple(self.paths))
        elif checked_stage == STAGE_DRIVER_MAPPING:
            if self.paths or self.power_points_dbm:
                raise ResumeContractError("驱放计划网格不得携带路径或功率网格")
            if not isinstance(self.target_inputs_dbm, tuple) or not self.target_inputs_dbm:
                raise ResumeContractError("驱放计划目标输入功率网格必须非空")
            targets = tuple(
                _finite_number(item, "目标输入功率") for item in self.target_inputs_dbm
            )
            if len(set(targets)) != len(targets):
                raise ResumeContractError("驱放目标输入功率不能重复")
            object.__setattr__(self, "target_inputs_dbm", targets)
        else:
            if self.paths or self.target_inputs_dbm:
                raise ResumeContractError("主功放计划网格不得携带路径或目标网格")
            if not isinstance(self.power_points_dbm, tuple) or not self.power_points_dbm:
                raise ResumeContractError("主功放计划功率网格必须非空")
            powers = tuple(
                _finite_number(item, "计划功率点") for item in self.power_points_dbm
            )
            if len(set(powers)) != len(powers):
                raise ResumeContractError("主功放计划功率点不能重复")
            object.__setattr__(self, "power_points_dbm", powers)

    @property
    def planned_points_total(self) -> int:
        """返回冻结网格的计划点数；不依赖任何实际提交读数。

        - 线损：路径 × 频点；
        - 驱放映射：频点 × 目标输入功率网格；
        - 主功放：频点 × 计划功率点。
        """
        if self.stage == STAGE_CABLE_LOSS:
            factor = len(self.paths)
        elif self.stage == STAGE_DRIVER_MAPPING:
            factor = len(self.target_inputs_dbm)
        else:
            factor = len(self.power_points_dbm)
        return len(self.frequencies) * factor

    def contains_point(self, point: LogicalPointIdentity) -> bool:
        """判断逻辑点是否落在本网格内；用于拒绝网格外的事实。

        - 目标点仍须命中对应路径/目标/功率坐标；
        - 驱放原始探测只要求频点属于冻结频点，允许源功率不在目标输入网格内，
          且不带目标/路径/功率坐标（身份构造已保证）。
        """
        if not isinstance(point, LogicalPointIdentity):
            raise ResumeContractError("point 必须是 LogicalPointIdentity")
        if point.stage_task_id != self.stage_task_id:
            return False
        if point.measurement_type != STAGE_SPECS[self.stage].measurement_type:
            return False
        if point.frequency_ghz not in set(self.frequencies):
            return False
        if point.kind == POINT_KIND_DRIVER_RAW:
            return self.stage == STAGE_DRIVER_MAPPING
        if self.stage == STAGE_CABLE_LOSS:
            return point.path in set(self.paths)
        if self.stage == STAGE_DRIVER_MAPPING:
            return point.target_input_dbm in set(self.target_inputs_dbm)
        return point.power_dbm in set(self.power_points_dbm)


@dataclass(frozen=True)
class CompletionMarkers:
    """路径/频点/目标网格完成标记；必须与构成结论的数据同事务一致。"""

    stage_task_id: str
    scan_round: int
    completed_paths: tuple[str, ...] = ()
    completed_path_frequencies: tuple[tuple[str, float], ...] = ()
    completed_frequencies: tuple[float, ...] = ()
    completed_target_points: tuple[tuple[float, float], ...] = ()

    def __post_init__(self) -> None:
        _run_id, stage = parse_stage_task_id(self.stage_task_id)
        _positive_int(self.scan_round, "scan_round")
        paths = tuple(self.completed_paths)
        if any(not isinstance(item, str) or item not in _CABLE_PATHS for item in paths):
            raise ResumeContractError("completed_paths 只能包含 path1/path2")
        if len(set(paths)) != len(paths):
            raise ResumeContractError("completed_paths 不能重复")
        object.__setattr__(self, "completed_paths", paths)

        path_frequencies: list[tuple[str, float]] = []
        for item in tuple(self.completed_path_frequencies):
            if not isinstance(item, (tuple, list)) or len(item) != 2:
                raise ResumeContractError("completed_path_frequencies 元素必须是 (path, frequency)")
            path, frequency = item
            if not isinstance(path, str) or path not in _CABLE_PATHS:
                raise ResumeContractError("路径完成标记必须使用 path1/path2")
            path_frequencies.append((path, _finite_number(frequency, "路径完成频点", positive=True)))
        if len(set(path_frequencies)) != len(path_frequencies):
            raise ResumeContractError("completed_path_frequencies 不能重复")
        object.__setattr__(self, "completed_path_frequencies", tuple(path_frequencies))

        frequencies = tuple(
            _finite_number(item, "完成频点", positive=True)
            for item in tuple(self.completed_frequencies)
        )
        if len(set(frequencies)) != len(frequencies):
            raise ResumeContractError("completed_frequencies 不能重复")
        object.__setattr__(self, "completed_frequencies", frequencies)

        target_points: list[tuple[float, float]] = []
        for item in tuple(self.completed_target_points):
            if not isinstance(item, (tuple, list)) or len(item) != 2:
                raise ResumeContractError("completed_target_points 元素必须是 (frequency, target)")
            frequency, target = item
            target_points.append(
                (
                    _finite_number(frequency, "目标完成频点", positive=True),
                    _finite_number(target, "目标完成目标"),
                )
            )
        if len(set(target_points)) != len(target_points):
            raise ResumeContractError("completed_target_points 不能重复")
        object.__setattr__(self, "completed_target_points", tuple(target_points))

        if stage == STAGE_CABLE_LOSS:
            if frequencies or target_points:
                raise ResumeContractError("线损标记不得包含整频点或目标完成标记")
        elif stage == STAGE_DRIVER_MAPPING:
            if paths or path_frequencies:
                raise ResumeContractError("驱放标记不得包含路径完成标记")
        else:
            if paths or path_frequencies or target_points:
                raise ResumeContractError("主功放标记不得包含路径或目标完成标记")

    def is_path_completed(self, path: str, grid: PlannedMeasurementGrid | None = None) -> bool:
        if path not in _CABLE_PATHS:
            raise ResumeContractError("路径必须是 path1/path2")
        if path in self.completed_paths:
            return True
        if grid is None:
            return False
        return all(
            (path, frequency) in set(self.completed_path_frequencies)
            for frequency in grid.frequencies
        )

    def is_frequency_completed(self, frequency_ghz: float) -> bool:
        return _finite_number(frequency_ghz, "frequency_ghz", positive=True) in set(
            self.completed_frequencies
        )

    def is_target_completed(self, frequency_ghz: float, target_input_dbm: float) -> bool:
        key = (
            _finite_number(frequency_ghz, "frequency_ghz", positive=True),
            _finite_number(target_input_dbm, "target_input_dbm"),
        )
        return key in set(self.completed_target_points)

    def is_frequency_group_complete(
        self, frequency_ghz: float, grid: PlannedMeasurementGrid
    ) -> bool:
        """单频点完成唯一判据：与 ``is_grid_complete`` 使用完全一致依据。

        - 驱放映射：频点完成标记与目标网格全部目标点标记同时齐备；
        - 主功放：该频点已完成（压缩正常提前结束视为完成；保护触发不得标记完成）。
        """
        if not isinstance(grid, PlannedMeasurementGrid):
            raise ResumeContractError("grid 必须是 PlannedMeasurementGrid")
        if grid.stage_task_id != self.stage_task_id:
            raise ResumeContractError("完成标记与计划网格不属于同一阶段任务")
        frequency = _finite_number(frequency_ghz, "frequency_ghz", positive=True)
        _run, stage = parse_stage_task_id(self.stage_task_id)
        if stage == STAGE_DRIVER_MAPPING:
            if frequency not in set(self.completed_frequencies):
                return False
            completed_targets = set(self.completed_target_points)
            return all(
                (frequency, target) in completed_targets
                for target in grid.target_inputs_dbm
            )
        if stage == STAGE_AMPLIFIER:
            return frequency in set(self.completed_frequencies)
        raise ResumeContractError("仅驱放映射/主功放使用整频点完成判定")

    def is_grid_complete(self, grid: PlannedMeasurementGrid) -> bool:
        if not isinstance(grid, PlannedMeasurementGrid):
            raise ResumeContractError("grid 必须是 PlannedMeasurementGrid")
        if grid.stage_task_id != self.stage_task_id:
            raise ResumeContractError("完成标记与计划网格不属于同一阶段任务")
        _run, stage = parse_stage_task_id(self.stage_task_id)
        if stage == STAGE_CABLE_LOSS:
            completed_path_freqs = set(self.completed_path_frequencies)
            for path in grid.paths:
                if path in self.completed_paths:
                    continue
                if any((path, freq) not in completed_path_freqs for freq in grid.frequencies):
                    return False
            return True
        return all(
            self.is_frequency_group_complete(freq, grid)
            for freq in grid.frequencies
        )


@dataclass(frozen=True)
class RecoveryPosition:
    """最后成功提交位置/恢复位置；恢复以最后一次成功提交为准。"""

    stage_task_id: str
    scan_round: int
    point: LogicalPointIdentity | None
    valid_points: int

    def __post_init__(self) -> None:
        _run_id, stage = parse_stage_task_id(self.stage_task_id)
        _positive_int(self.scan_round, "scan_round")
        _nonnegative_int(self.valid_points, "valid_points")
        if self.point is not None:
            if not isinstance(self.point, LogicalPointIdentity):
                raise ResumeContractError("point 必须是 LogicalPointIdentity 或 None")
            if self.point.stage_task_id != self.stage_task_id:
                raise ResumeContractError("恢复位置 point 必须属于同一阶段任务")
            if self.point.scan_round != self.scan_round:
                raise ResumeContractError("恢复位置 point 的 scan_round 必须与位置一致")
            if self.point.measurement_type != STAGE_SPECS[stage].measurement_type:
                raise ResumeContractError("恢复位置 point 类型与阶段不一致")


@dataclass(frozen=True)
class ProgressSnapshot:
    """进度快照：只统计完整有效点，与完成标记同轮次。"""

    stage_task_id: str
    scan_round: int
    planned_points_total: int
    committed_valid_points: int
    markers: CompletionMarkers
    last_committed: RecoveryPosition | None = None
    valid_frequencies: tuple[float, ...] = ()

    def __post_init__(self) -> None:
        parse_stage_task_id(self.stage_task_id)
        _positive_int(self.scan_round, "scan_round")
        _nonnegative_int(self.planned_points_total, "planned_points_total")
        _nonnegative_int(self.committed_valid_points, "committed_valid_points")
        if self.committed_valid_points > self.planned_points_total:
            raise ResumeContractError("已提交有效点数不能超过计划点数")
        if not isinstance(self.markers, CompletionMarkers):
            raise ResumeContractError("markers 必须是 CompletionMarkers")
        if (
            self.markers.stage_task_id != self.stage_task_id
            or self.markers.scan_round != self.scan_round
        ):
            raise ResumeContractError("完成标记必须与进度快照同阶段任务、同轮次")
        frequencies = tuple(
            _finite_number(item, "valid_frequencies", positive=True)
            for item in tuple(self.valid_frequencies)
        )
        if len(set(frequencies)) != len(frequencies):
            raise ResumeContractError("valid_frequencies 不能重复")
        object.__setattr__(self, "valid_frequencies", frequencies)
        if self.last_committed is not None:
            if not isinstance(self.last_committed, RecoveryPosition):
                raise ResumeContractError("last_committed 必须是 RecoveryPosition 或 None")
            if self.last_committed.stage_task_id != self.stage_task_id:
                raise ResumeContractError("最后提交位置必须属于同一阶段任务")
            if self.last_committed.valid_points != self.committed_valid_points:
                raise ResumeContractError("最后提交位置的有效点数必须与进度一致")

    @property
    def all_planned_points_valid(self) -> bool:
        return (
            self.planned_points_total > 0
            and self.committed_valid_points == self.planned_points_total
        )


# ---------------------------------------------------------------------------
# 保护状态、恢复起点、完成边界
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ProtectionRecord:
    """保护触发/清除状态；未由操作者排除并记录清除时禁止直接续测。"""

    stage_task_id: str
    triggered: bool
    active: bool
    operator_cleared: bool = False
    trigger_reason: str | None = None
    triggered_round: int | None = None
    triggered_point: LogicalPointIdentity | None = None
    cleared_at: str | None = None

    def __post_init__(self) -> None:
        _run_id, stage = parse_stage_task_id(self.stage_task_id)
        _require_bool(self.triggered, "triggered")
        _require_bool(self.active, "active")
        _require_bool(self.operator_cleared, "operator_cleared")
        if not self.triggered:
            if self.active or self.operator_cleared:
                raise ResumeContractError("未触发保护不能处于活动或已清除状态")
            if (
                self.trigger_reason is not None
                or self.triggered_round is not None
                or self.triggered_point is not None
                or self.cleared_at is not None
            ):
                raise ResumeContractError("未触发保护不得携带触发/清除字段")
            return
        _require_text(self.trigger_reason, "trigger_reason")
        _positive_int(self.triggered_round, "triggered_round")
        if not isinstance(self.triggered_point, LogicalPointIdentity):
            raise ResumeContractError("触发保护必须给出触发的逻辑点")
        if self.triggered_point.stage_task_id != self.stage_task_id:
            raise ResumeContractError("触发保护点必须属于同一阶段任务")
        if self.triggered_point.measurement_type != STAGE_SPECS[stage].measurement_type:
            raise ResumeContractError("触发保护点类型与阶段不一致")
        if self.active:
            if self.operator_cleared:
                raise ResumeContractError("保护仍有效时不能标记已由操作者清除")
            if self.cleared_at is not None:
                raise ResumeContractError("保护仍有效时不能记录清除时间")
        else:
            if not self.operator_cleared:
                raise ResumeContractError("保护触发后仅操作者显式清除才能解除")
            validate_utc_timestamp(self.cleared_at, "cleared_at")

    @property
    def blocks_resume(self) -> bool:
        return self.active and not self.operator_cleared


@dataclass(frozen=True)
class ResumeStartPosition:
    """首版续测起点；保护触发时必须回到触发频点的起点重扫。"""

    stage_task_id: str
    stage: str
    scan_round: int
    path: str | None
    frequency_ghz: float
    power_dbm: float | None
    target_input_dbm: float | None
    reason: str

    def __post_init__(self) -> None:
        _run_id, parsed_stage = parse_stage_task_id(self.stage_task_id)
        checked_stage = validate_stage(self.stage)
        if checked_stage != parsed_stage:
            raise ResumeContractError("恢复起点 stage 与 stage_task_id 不一致")
        _positive_int(self.scan_round, "scan_round")
        object.__setattr__(
            self,
            "frequency_ghz",
            _finite_number(self.frequency_ghz, "frequency_ghz", positive=True),
        )
        _require_text(self.reason, "reason")
        if checked_stage == STAGE_CABLE_LOSS:
            if self.path not in _CABLE_PATHS:
                raise ResumeContractError("线损恢复起点必须给出 path1/path2")
            if self.power_dbm is not None or self.target_input_dbm is not None:
                raise ResumeContractError("线损恢复起点不得携带功率/目标坐标")
        elif checked_stage == STAGE_DRIVER_MAPPING:
            if self.target_input_dbm is None:
                raise ResumeContractError("驱放恢复起点必须给出目标输入功率")
            if self.path is not None or self.power_dbm is not None:
                raise ResumeContractError("驱放恢复起点不得携带路径/功率坐标")
            object.__setattr__(
                self,
                "target_input_dbm",
                _finite_number(self.target_input_dbm, "target_input_dbm"),
            )
        else:
            if self.power_dbm is None:
                raise ResumeContractError("主功放恢复起点必须给出功率坐标")
            if self.path is not None or self.target_input_dbm is not None:
                raise ResumeContractError("主功放恢复起点不得携带路径/目标坐标")
            object.__setattr__(
                self,
                "power_dbm",
                _finite_number(self.power_dbm, "power_dbm"),
            )

    def to_point_identity(self) -> LogicalPointIdentity:
        return LogicalPointIdentity(
            stage_task_id=self.stage_task_id,
            measurement_type=STAGE_SPECS[self.stage].measurement_type,
            scan_round=self.scan_round,
            frequency_ghz=self.frequency_ghz,
            path=self.path,
            target_input_dbm=self.target_input_dbm,
            power_dbm=self.power_dbm,
        )


def determine_resume_start(
    stage_task_id: str,
    grid: PlannedMeasurementGrid,
    markers: CompletionMarkers,
    *,
    next_scan_round: int,
    protection: ProtectionRecord | None = None,
) -> ResumeStartPosition | None:
    """按阶段类型计算首版续测起点（返回 None 表示已完成）。

    - 线损：跳过已完成路径/频点，从当前路径首个未完成频点继续；
    - 驱放/主功放：跳过已完成频点，在中断频点从头重扫整组（主功放从首个计划功率点
      重新确定小信号增益和压缩点）；
    - 保护触发且清除后：从触发频点起点开始新的扫描轮次（reason=protection_rescan）。
    """
    parse_stage_task_id(stage_task_id)
    if not isinstance(grid, PlannedMeasurementGrid):
        raise ResumeContractError("grid 必须是 PlannedMeasurementGrid")
    if not isinstance(markers, CompletionMarkers):
        raise ResumeContractError("markers 必须是 CompletionMarkers")
    if grid.stage_task_id != stage_task_id or markers.stage_task_id != stage_task_id:
        raise ResumeContractError("计划网格/完成标记必须属于目标阶段任务")
    _positive_int(next_scan_round, "next_scan_round")
    if protection is not None:
        if not isinstance(protection, ProtectionRecord):
            raise ResumeContractError("protection 必须是 ProtectionRecord 或 None")
        if protection.stage_task_id != stage_task_id:
            raise ResumeContractError("保护状态必须属于目标阶段任务")
        if protection.blocks_resume:
            raise ResumeContractError("保护未由操作者排除前禁止直接续测")

    _run_id, stage = parse_stage_task_id(stage_task_id)
    if protection is not None and protection.triggered and protection.operator_cleared:
        triggered = protection.triggered_point
        if triggered is None:
            raise ResumeContractError("保护记录缺少触发点")
        frequency = triggered.frequency_ghz
        if frequency not in grid.frequencies:
            raise ResumeContractError("触发保护频点不在计划网格内")
        if stage == STAGE_CABLE_LOSS:
            path = triggered.path
            if path not in grid.paths:
                raise ResumeContractError("触发保护路径不在计划网格内")
            return ResumeStartPosition(
                stage_task_id=stage_task_id,
                stage=stage,
                scan_round=next_scan_round,
                path=path,
                frequency_ghz=frequency,
                power_dbm=None,
                target_input_dbm=None,
                reason="protection_rescan",
            )
        if stage == STAGE_DRIVER_MAPPING:
            return ResumeStartPosition(
                stage_task_id=stage_task_id,
                stage=stage,
                scan_round=next_scan_round,
                path=None,
                frequency_ghz=frequency,
                power_dbm=None,
                target_input_dbm=grid.target_inputs_dbm[0],
                reason="protection_rescan",
            )
        return ResumeStartPosition(
            stage_task_id=stage_task_id,
            stage=stage,
            scan_round=next_scan_round,
            path=None,
            frequency_ghz=frequency,
            power_dbm=grid.power_points_dbm[0],
            target_input_dbm=None,
            reason="protection_rescan",
        )

    if stage == STAGE_CABLE_LOSS:
        completed_pairs = set(markers.completed_path_frequencies)
        for path in grid.paths:
            if path in markers.completed_paths:
                continue
            for frequency in grid.frequencies:
                if (path, frequency) in completed_pairs:
                    continue
                return ResumeStartPosition(
                    stage_task_id=stage_task_id,
                    stage=stage,
                    scan_round=next_scan_round,
                    path=path,
                    frequency_ghz=frequency,
                    power_dbm=None,
                    target_input_dbm=None,
                    reason="next_incomplete_path_frequency",
                )
        return None

    if stage == STAGE_DRIVER_MAPPING:
        for frequency in grid.frequencies:
            if markers.is_frequency_group_complete(frequency, grid):
                continue
            return ResumeStartPosition(
                stage_task_id=stage_task_id,
                stage=stage,
                scan_round=next_scan_round,
                path=None,
                frequency_ghz=frequency,
                power_dbm=None,
                target_input_dbm=grid.target_inputs_dbm[0],
                reason="unfinished_frequency_group",
            )
        return None

    for frequency in grid.frequencies:
        if markers.is_frequency_group_complete(frequency, grid):
            continue
        return ResumeStartPosition(
            stage_task_id=stage_task_id,
            stage=stage,
            scan_round=next_scan_round,
            path=None,
            frequency_ghz=frequency,
            power_dbm=grid.power_points_dbm[0],
            target_input_dbm=None,
            reason="unfinished_frequency",
        )
    return None


@dataclass(frozen=True)
class CompletionAssessment:
    """测量完成/可发布判定；不涉及最终交付完成。"""

    stage_task_id: str
    valid_points_complete: bool
    grid_complete: bool
    complete_valid_round_exists: bool
    protection_cleared: bool
    reasons: tuple[str, ...] = ()

    @property
    def measurement_complete(self) -> bool:
        return (
            self.valid_points_complete
            and self.grid_complete
            and self.complete_valid_round_exists
            and self.protection_cleared
            and not self.reasons
        )

    def as_delivery_facts(self) -> DeliveryFacts:
        return DeliveryFacts(
            valid_points_complete=self.valid_points_complete,
            grid_complete=self.grid_complete,
            complete_valid_round_exists=self.complete_valid_round_exists,
            protection_cleared=self.protection_cleared,
        )


def _valid_points_complete(
    stage: str,
    progress: ProgressSnapshot,
    grid: PlannedMeasurementGrid,
) -> bool:
    """有效点完成判据。

    - 线损/驱放：沿用严格判据，已计入点数必须等于冻结计划总数；
    - 主功放：允许压缩早停造成计划功率点少于计划总数，但本轮必须覆盖全部
      冻结频点，且每个已闭合频点至少有一条计入的有效目标数据。当前实现只
      接受由持久数据推导的 ``valid_frequencies``，调用方不能只凭 flags 放行。
    """
    if stage == STAGE_AMPLIFIER:
        frequencies = set(progress.valid_frequencies)
        return (
            progress.committed_valid_points > 0
            and progress.committed_valid_points >= len(frequencies)
            and frequencies == set(grid.frequencies)
        )
    return progress.all_planned_points_valid


def _driver_mapping_completion_flags(
    round_items: tuple[ScanRound, ...],
    points: Iterable[CommittedPoint] | None,
    grid: PlannedMeasurementGrid,
) -> tuple[bool, bool, bool]:
    """驱放映射完成事实：持久化逐频点轮次/点判据，不读取当前轮进度声明。"""
    if points is None:
        return False, False, False
    round_items, point_items = _validate_driver_mapping_round_inputs(
        round_items, points, grid
    )
    views = _driver_frequency_round_views(round_items, point_items, grid)
    complete_valid_round_exists = bool(views) and all(
        latest is not None and latest.is_valid_completed
        for latest, _targets_complete, _raw_present in views.values()
    )
    grid_complete = complete_valid_round_exists and all(
        targets_complete
        for _latest, targets_complete, _raw_present in views.values()
    )
    valid_points_complete = grid_complete and all(
        raw_present for _latest, _targets_complete, raw_present in views.values()
    )
    return (
        valid_points_complete,
        grid_complete,
        complete_valid_round_exists,
    )


def evaluate_measurement_completion(
    *,
    markers: CompletionMarkers,
    grid: PlannedMeasurementGrid,
    progress: ProgressSnapshot,
    rounds: Iterable[ScanRound],
    protection: ProtectionRecord | None = None,
    points: Iterable[CommittedPoint] | None = None,
) -> CompletionAssessment:
    """综合有效点、网格、轮次与保护状态判定测量完成/可发布。

    - 线损/主功放保持当前单轮完成语义；
    - 驱放映射按 ``points`` 中的持久化逐频点轮次/点事实独立核验：每个冻结频点
      各自取最新非保护轮覆盖全部目标输入且同轮存在 raw probe，跨频点可来自不同
      轮次；``ProgressSnapshot``/``CompletionMarkers`` 仍只表示当前扫描轮概览。
    """
    if not isinstance(markers, CompletionMarkers):
        raise ResumeContractError("markers 必须是 CompletionMarkers")
    if not isinstance(grid, PlannedMeasurementGrid):
        raise ResumeContractError("grid 必须是 PlannedMeasurementGrid")
    if not isinstance(progress, ProgressSnapshot):
        raise ResumeContractError("progress 必须是 ProgressSnapshot")
    stage_task_id = markers.stage_task_id
    if grid.stage_task_id != stage_task_id:
        raise ResumeContractError("计划网格必须属于同一阶段任务")
    if progress.stage_task_id != stage_task_id:
        raise ResumeContractError("进度快照必须属于同一阶段任务")
    if markers != progress.markers:
        raise ResumeContractError(
            "传入 markers 必须与进度快照 progress.markers 一致；不一致时拒绝完成判定"
        )
    if protection is not None:
        if not isinstance(protection, ProtectionRecord):
            raise ResumeContractError("protection 必须是 ProtectionRecord 或 None")
        if protection.stage_task_id != stage_task_id:
            raise ResumeContractError("保护记录必须属于同一阶段任务")
    round_items = tuple(rounds)
    for item in round_items:
        if not isinstance(item, ScanRound):
            raise ResumeContractError("rounds 必须全部是 ScanRound")
        if item.stage_task_id != stage_task_id:
            raise ResumeContractError("轮次必须属于同一阶段任务")

    _run_id, stage = parse_stage_task_id(stage_task_id)
    if stage == STAGE_DRIVER_MAPPING:
        (
            valid_points_complete,
            grid_complete,
            complete_valid_round_exists,
        ) = _driver_mapping_completion_flags(round_items, points, grid)
    else:
        valid_points_complete = _valid_points_complete(stage, progress, grid)
        grid_complete = progress.markers.is_grid_complete(grid)
        try:
            selected = select_formal_result_round(round_items, stage_task_id=stage_task_id)
            complete_valid_round_exists = selected.scan_round == progress.scan_round
        except ResumeContractError:
            complete_valid_round_exists = False
    protection_cleared = protection is None or (
        not protection.active
        and (not protection.triggered or protection.operator_cleared)
    )
    reasons: list[str] = []
    if not valid_points_complete:
        reasons.append("valid_points_incomplete")
    if not grid_complete:
        reasons.append("grid_incomplete")
    if not complete_valid_round_exists:
        reasons.append("no_complete_valid_round")
    if not protection_cleared:
        reasons.append("protection_not_cleared")
    return CompletionAssessment(
        stage_task_id=stage_task_id,
        valid_points_complete=valid_points_complete,
        grid_complete=grid_complete,
        complete_valid_round_exists=complete_valid_round_exists,
        protection_cleared=protection_cleared,
        reasons=tuple(reasons),
    )


# ---------------------------------------------------------------------------
# 尝试、中断与恢复历史（异常退出未知时间/原因必须如实标记）
# ---------------------------------------------------------------------------

class InterruptionKind(str, Enum):
    MANUAL_STOP = "manual_stop"
    NORMAL_EXIT = "normal_exit"
    COMMUNICATION_ERROR = "communication_error"
    ABNORMAL_EXIT = "abnormal_exit"
    PROTECTION_TRIGGERED = "protection_triggered"
    WRITE_FAILURE = "write_failure"


@dataclass(frozen=True)
class InterruptionRecord:
    """一次中断事实；未知时间/原因如实标明，禁止误报为正常停止。"""

    stage_task_id: str
    attempt_id: int
    started_at: str
    interrupted_at: str | None
    time_known: bool
    reason_known: bool
    kind: InterruptionKind | None
    abnormal: bool
    recovery_position: RecoveryPosition | None = None

    def __post_init__(self) -> None:
        parse_stage_task_id(self.stage_task_id)
        _positive_int(self.attempt_id, "attempt_id")
        validate_utc_timestamp(self.started_at, "started_at")
        _require_bool(self.time_known, "time_known")
        _require_bool(self.reason_known, "reason_known")
        _require_bool(self.abnormal, "abnormal")
        if self.time_known:
            validate_utc_timestamp(self.interrupted_at, "interrupted_at")
            if self.interrupted_at < self.started_at:
                raise ResumeContractError("interrupted_at 不能早于 started_at")
        else:
            if self.interrupted_at is not None:
                raise ResumeContractError("时间未知时 interrupted_at 必须为 None")
        if self.reason_known:
            if self.kind is None:
                raise ResumeContractError("原因已知时必须给出中断原因")
            kind = _coerce_enum(self.kind, InterruptionKind, "中断原因")
            object.__setattr__(self, "kind", kind)
            if self.abnormal and kind in (
                InterruptionKind.MANUAL_STOP,
                InterruptionKind.NORMAL_EXIT,
            ):
                raise ResumeContractError("异常中断不得误报为手动停止或正常退出")
            if kind is InterruptionKind.ABNORMAL_EXIT and not self.abnormal:
                raise ResumeContractError("异常退出必须标记 abnormal")
        else:
            if self.kind is not None:
                raise ResumeContractError("原因未知时 kind 必须为 None")
            if not self.abnormal:
                raise ResumeContractError("原因未知不能按正常停止处理，必须标记异常")
        if not self.time_known and not self.abnormal:
            raise ResumeContractError("时间未知不能按正常停止处理，必须标记异常")
        if self.recovery_position is not None:
            if not isinstance(self.recovery_position, RecoveryPosition):
                raise ResumeContractError("recovery_position 必须是 RecoveryPosition 或 None")
            if self.recovery_position.stage_task_id != self.stage_task_id:
                raise ResumeContractError("恢复位置必须属于同一阶段任务")


class AttemptOutcome(str, Enum):
    ACTIVE = "active"
    STOPPED = "stopped"
    INTERRUPTED = "interrupted"
    PROTECTION_ABORTED = "protection_aborted"
    COMPLETED = "completed"


@dataclass(frozen=True)
class AttemptRecord:
    """一次测量尝试；保留开始/结束时间、结果与关联中断记录。"""

    stage_task_id: str
    attempt_id: int
    started_at: str
    ended_at: str | None
    outcome: AttemptOutcome
    interruption: InterruptionRecord | None = None

    def __post_init__(self) -> None:
        parse_stage_task_id(self.stage_task_id)
        _positive_int(self.attempt_id, "attempt_id")
        validate_utc_timestamp(self.started_at, "started_at")
        if self.ended_at is not None:
            validate_utc_timestamp(self.ended_at, "ended_at")
            if self.ended_at < self.started_at:
                raise ResumeContractError("ended_at 不能早于 started_at")
        outcome = _coerce_enum(self.outcome, AttemptOutcome, "尝试结果")
        object.__setattr__(self, "outcome", outcome)
        if outcome is AttemptOutcome.ACTIVE:
            if self.ended_at is not None or self.interruption is not None:
                raise ResumeContractError("进行中的尝试不能有结束时间或中断记录")
        elif outcome is AttemptOutcome.COMPLETED:
            if self.ended_at is None:
                raise ResumeContractError("完成的尝试必须有结束时间")
            if self.interruption is not None:
                raise ResumeContractError("正常完成的尝试不得关联中断记录")
        else:
            if self.interruption is None:
                raise ResumeContractError("停止/中断/保护中止尝试必须有关联中断记录")
            if not isinstance(self.interruption, InterruptionRecord):
                raise ResumeContractError("interruption 必须是 InterruptionRecord")
            if (
                self.interruption.stage_task_id != self.stage_task_id
                or self.interruption.attempt_id != self.attempt_id
            ):
                raise ResumeContractError("中断记录必须属于同一阶段任务与尝试")
            if outcome in (
                AttemptOutcome.STOPPED,
                AttemptOutcome.PROTECTION_ABORTED,
            ) and self.ended_at is None:
                raise ResumeContractError("停止或保护中止尝试必须有结束时间")


@dataclass(frozen=True)
class RecoveryRecord:
    """一次恢复事实；必须由显式继续并经安全检查通过后才允许记录。"""

    stage_task_id: str
    attempt_id: int
    resumed_at: str
    start_position: ResumeStartPosition
    explicit_continue: bool
    safety_check_id: str
    protection_rescan: bool = False

    def __post_init__(self) -> None:
        parse_stage_task_id(self.stage_task_id)
        _positive_int(self.attempt_id, "attempt_id")
        validate_utc_timestamp(self.resumed_at, "resumed_at")
        if not isinstance(self.start_position, ResumeStartPosition):
            raise ResumeContractError("start_position 必须是 ResumeStartPosition")
        if self.start_position.stage_task_id != self.stage_task_id:
            raise ResumeContractError("开始位置必须属于同一阶段任务")
        _require_bool(self.explicit_continue, "explicit_continue")
        if not self.explicit_continue:
            raise ResumeContractError("恢复必须来自用户显式继续")
        _require_text(self.safety_check_id, "safety_check_id")
        _require_bool(self.protection_rescan, "protection_rescan")
        is_protection_rescan = self.start_position.reason == "protection_rescan"
        if self.protection_rescan != is_protection_rescan:
            raise ResumeContractError("protection_rescan 必须与恢复起点原因一致")


# ---------------------------------------------------------------------------
# S1.2 持久化列/唯一约束/CHECK 规则（SQL 落点见 infrastructure/persistence/resume_schema.py）
# ---------------------------------------------------------------------------

PERSISTED_STAGE_TASK_COLUMNS: tuple[str, ...] = (
    "stage_task_id",
    "run_id",
    "stage",
    "created_at",
    "measurement_type",
    "formal_result_schema_version",
    "formal_result_status",
    "delivery_status",
    "delivery_reason",
)
STAGE_TASK_UNIQUE_CONSTRAINTS: tuple[str, ...] = (
    "stage_task_id UNIQUE NOT NULL",
    "(run_id, stage) UNIQUE",
)
STAGE_TASK_ID_SQL_CHECK = "stage_task_id = run_id || ':' || stage"
STAGE_TASK_MAPPING_SQL_CHECK = (
    "stage, measurement_type, formal_result_schema_version must match fixed stage mapping"
)
DELIVERY_STATUS_COLUMN_RULE = (
    "delivery_status TEXT NOT NULL CHECK (delivery_status IN ('MEASURING', "
    "'PENDING_PUBLISH', 'PENDING_DELIVERY', 'DELIVERY_FAILED', 'REPAIRING', "
    "'DELIVERED')); no NULL, no empty string, no empty default"
)

TASK_SCOPED_TABLES: tuple[str, ...] = (
    "stage_tasks",
    "points",
    "progress_snapshots",
    "completion_markers",
    "scan_rounds",
    "frozen_documents",
    "attempts",
    "interruptions",
    "recoveries",
    "protection_states",
    "delivery_states",
    "publish_intents",
)
TASK_SCOPED_TABLE_RULES: Mapping[str, str] = MappingProxyType(
    {
        table: (
            "stage_task_id NOT NULL; PRIMARY KEY/UNIQUE includes stage_task_id; "
            "each transaction/query reads and writes only the target stage_task_id rows"
        )
        for table in TASK_SCOPED_TABLES
    }
)

__all__ = [
    "DELIVERY_CONFLICT_DETECTION_ENTRY",
    "DELIVERY_CONFLICT_HANDLING_STEP",
    "DELIVERY_CONFLICT_INTENT_STATUS",
    "DELIVERY_CONFLICT_REASON",
    "DELIVERY_STATUS_COLUMN_RULE",
    "FORMAL_RESULT_SCHEMA_AMPLIFIER",
    "FORMAL_RESULT_SCHEMA_CABLE_LOSS",
    "FORMAL_RESULT_SCHEMA_DRIVER_MAPPING",
    "FORMAL_RESULT_STATUS_COMPLETED",
    "INITIAL_RESUME_STATE",
    "INITIAL_TASK_DELIVERY_STATUS",
    "MEASUREMENT_TYPE_AMPLIFIER",
    "MEASUREMENT_TYPE_CABLE_LOSS",
    "MEASUREMENT_TYPE_DRIVER_POWER_MAPPING",
    "PERSISTED_STAGE_TASK_COLUMNS",
    "POINT_KIND_DRIVER_RAW",
    "POINT_KIND_TARGET",
    "RESUME_TRANSITIONS",
    "STAGE_AMPLIFIER",
    "STAGE_CABLE_LOSS",
    "STAGE_DRIVER_MAPPING",
    "STAGE_SPECS",
    "STAGE_TASK_ID_SQL_CHECK",
    "STAGE_TASK_ID_SEPARATOR",
    "STAGE_TASK_MAPPING_SQL_CHECK",
    "STAGE_TASK_UNIQUE_CONSTRAINTS",
    "TASK_DELIVERY_STATUS_VALUES",
    "TASK_DELIVERY_TRANSITIONS",
    "TASK_SCOPED_TABLE_RULES",
    "TASK_SCOPED_TABLES",
    "AttemptOutcome",
    "AttemptRecord",
    "CommittedPoint",
    "CompletionAssessment",
    "CompletionMarkers",
    "DeliveryFacts",
    "DeliveryTransitionDecision",
    "InterruptionKind",
    "InterruptionRecord",
    "LogicalPointIdentity",
    "PlannedMeasurementGrid",
    "ProgressSnapshot",
    "ProtectionRecord",
    "PublishIntent",
    "PublishIntentStatus",
    "RecoveryPosition",
    "RecoveryRecord",
    "ResumeContractError",
    "ResumeEvent",
    "ResumeFacts",
    "ResumeLifecycleState",
    "ResumeStartPosition",
    "ResumeTransitionDecision",
    "ScanRound",
    "ScanRoundStatus",
    "StageSpec",
    "StageTaskIdentity",
    "TaskDeliveryStatus",
    "build_stage_task_id",
    "determine_resume_start",
    "evaluate_delivery_transition",
    "evaluate_measurement_completion",
    "evaluate_resume_transition",
    "formal_result_schema_for_stage",
    "measurement_type_for_stage",
    "parse_stage_task_id",
    "select_driver_mapping_formal_rounds",
    "select_formal_result_round",
    "validate_run_id_for_resume",
    "validate_stage",
    "validate_utc_timestamp",
]
