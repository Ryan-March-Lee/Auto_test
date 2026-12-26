"""断点续测的只读摘要、管理请求与安全门检查 DTO（S1.1 首次定型）。

DTO 不读写文件/数据库，不依赖 Qt、仪器或基础设施；状态与校验语义来自
``domain.resume.models``。读取/浏览/加载与主动继续在契约上分离：本模块中的
``ResumeSafetyCheckRequest`` 只表达用户在显式点击“继续测量”后的检查输入，不包含
任何上电、射频或自动续测动作。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from enum import Enum
from typing import Any

from domain.run.models import SHA256_PATTERN
from domain.resume.models import (
    INITIAL_TASK_DELIVERY_STATUS,
    AttemptRecord,
    CommittedPoint,
    DeliveryFacts,
    InterruptionRecord,
    PlannedMeasurementGrid,
    ProgressSnapshot,
    ProtectionRecord,
    RecoveryPosition,
    RecoveryRecord,
    ResumeContractError,
    ResumeLifecycleState,
    ScanRound,
    STAGE_AMPLIFIER,
    STAGE_DRIVER_MAPPING,
    StageTaskIdentity,
    TaskDeliveryStatus,
    parse_stage_task_id,
    select_formal_result_round,
    validate_utc_timestamp,
)


def _require_text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ResumeContractError(f"{label} 必须是非空且无首尾空白的字符串")
    return value


def _require_bool(value: Any, label: str) -> bool:
    if not isinstance(value, bool):
        raise ResumeContractError(f"{label} 必须是布尔值")
    return value


def _coerce_enum(value: Any, enum_type: type[Enum], label: str) -> Any:
    if isinstance(value, enum_type):
        return value
    if isinstance(value, str):
        try:
            return enum_type(value)
        except ValueError:
            raise ResumeContractError(f"{label} 不是合法枚举值: {value!r}") from None
    raise ResumeContractError(f"{label} 必须是 {enum_type.__name__}")


def _validate_sha256(value: Any, label: str) -> str:
    if not isinstance(value, str) or not SHA256_PATTERN.fullmatch(value):
        raise ResumeContractError(f"{label} 必须是 64 位小写十六进制 sha256")
    return value


class FrozenDocumentKind(str, Enum):
    CONFIG = "config"
    CALIBRATION = "calibration"


@dataclass(frozen=True)
class FrozenDocument:
    """阶段任务冻结的配置/校准正文字节；来源路径仅作追溯、不作为恢复权威。"""

    stage_task_id: str
    kind: FrozenDocumentKind
    schema_version: str
    body: bytes
    source_path: str | None = None

    def __post_init__(self) -> None:
        parse_stage_task_id(self.stage_task_id)
        kind = _coerce_enum(self.kind, FrozenDocumentKind, "冻结文档类型")
        object.__setattr__(self, "kind", kind)
        _require_text(self.schema_version, "schema_version")
        if not isinstance(self.body, bytes):
            raise ResumeContractError("冻结正文 body 必须是 bytes")
        if self.source_path is not None:
            _require_text(self.source_path, "source_path")

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.body).hexdigest()

    @property
    def reference(self) -> "FrozenDocumentReference":
        return FrozenDocumentReference(
            stage_task_id=self.stage_task_id,
            kind=self.kind,
            sha256=self.sha256,
            schema_version=self.schema_version,
            source_path=self.source_path,
            byte_size=len(self.body),
        )


@dataclass(frozen=True)
class FrozenDocumentReference:
    """冻结文档引用；数据库内正文与摘要按 stage_task_id 唯一且权威。"""

    stage_task_id: str
    kind: FrozenDocumentKind
    sha256: str
    schema_version: str
    source_path: str | None = None
    byte_size: int | None = None

    def __post_init__(self) -> None:
        parse_stage_task_id(self.stage_task_id)
        kind = _coerce_enum(self.kind, FrozenDocumentKind, "冻结文档类型")
        object.__setattr__(self, "kind", kind)
        _validate_sha256(self.sha256, "sha256")
        _require_text(self.schema_version, "schema_version")
        if self.source_path is not None:
            _require_text(self.source_path, "source_path")
        if self.byte_size is not None:
            if isinstance(self.byte_size, bool) or not isinstance(self.byte_size, int) or self.byte_size < 0:
                raise ResumeContractError("byte_size 必须是非负整数或 None")


@dataclass(frozen=True)
class ResumeTaskSummary:
    """未完成/续测阶段任务的只读摘要，不触发仪器动作。"""

    identity: StageTaskIdentity
    created_at: str
    display_name: str | None
    delivery_status: TaskDeliveryStatus
    resume_state: ResumeLifecycleState
    progress: ProgressSnapshot
    last_interruption: InterruptionRecord | None
    protection: ProtectionRecord | None
    frozen_config_sha256: str
    frozen_calibration_sha256: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.identity, StageTaskIdentity):
            raise ResumeContractError("identity 必须是 StageTaskIdentity")
        validate_utc_timestamp(self.created_at, "created_at")
        if self.display_name is not None:
            _require_text(self.display_name, "display_name")
        object.__setattr__(
            self,
            "delivery_status",
            _coerce_enum(self.delivery_status, TaskDeliveryStatus, "交付状态"),
        )
        object.__setattr__(
            self,
            "resume_state",
            _coerce_enum(self.resume_state, ResumeLifecycleState, "恢复状态"),
        )
        if not isinstance(self.progress, ProgressSnapshot):
            raise ResumeContractError("progress 必须是 ProgressSnapshot")
        if self.progress.stage_task_id != self.identity.stage_task_id:
            raise ResumeContractError("progress 必须属于同一阶段任务")
        if self.last_interruption is not None:
            if not isinstance(self.last_interruption, InterruptionRecord):
                raise ResumeContractError("last_interruption 必须是 InterruptionRecord 或 None")
            if self.last_interruption.stage_task_id != self.identity.stage_task_id:
                raise ResumeContractError("last_interruption 必须属于同一阶段任务")
        if self.protection is not None:
            if not isinstance(self.protection, ProtectionRecord):
                raise ResumeContractError("protection 必须是 ProtectionRecord 或 None")
            if self.protection.stage_task_id != self.identity.stage_task_id:
                raise ResumeContractError("protection 必须属于同一阶段任务")
        _validate_sha256(self.frozen_config_sha256, "frozen_config_sha256")
        if self.frozen_calibration_sha256 is not None:
            _validate_sha256(self.frozen_calibration_sha256, "frozen_calibration_sha256")

    @property
    def stage_task_id(self) -> str:
        return self.identity.stage_task_id

    @property
    def run_id(self) -> str:
        return self.identity.run_id

    @property
    def stage(self) -> str:
        return self.identity.stage

    @property
    def measurement_type(self) -> str:
        return self.identity.measurement_type

    @property
    def formal_result_schema_version(self) -> str:
        return self.identity.formal_result_schema_version

    @property
    def requires_protection_clearance(self) -> bool:
        return self.protection is not None and self.protection.blocks_resume


@dataclass(frozen=True)
class ResumeTaskDetail:
    """加载阶段任务的只读明细；轮次/尝试/恢复/点均为只读历史视图。"""

    summary: ResumeTaskSummary
    frozen_documents: tuple[FrozenDocumentReference, ...]
    rounds: tuple[ScanRound, ...]
    attempts: tuple[AttemptRecord, ...]
    recoveries: tuple[RecoveryRecord, ...]
    points: tuple[CommittedPoint, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.summary, ResumeTaskSummary):
            raise ResumeContractError("summary 必须是 ResumeTaskSummary")
        stage_task_id = self.summary.stage_task_id
        for name in ("frozen_documents", "rounds", "attempts", "recoveries", "points"):
            value = getattr(self, name)
            if not isinstance(value, tuple):
                raise ResumeContractError(f"{name} 必须是元组")
        for item in self.frozen_documents:
            if not isinstance(item, FrozenDocumentReference) or item.stage_task_id != stage_task_id:
                raise ResumeContractError("冻结文档引用必须属于同一阶段任务")
        for item in self.rounds:
            if not isinstance(item, ScanRound) or item.stage_task_id != stage_task_id:
                raise ResumeContractError("轮次必须属于同一阶段任务")
        for item in self.attempts:
            if not isinstance(item, AttemptRecord) or item.stage_task_id != stage_task_id:
                raise ResumeContractError("尝试记录必须属于同一阶段任务")
        for item in self.recoveries:
            if not isinstance(item, RecoveryRecord) or item.stage_task_id != stage_task_id:
                raise ResumeContractError("恢复记录必须属于同一阶段任务")
        for item in self.points:
            if not isinstance(item, CommittedPoint) or item.point.stage_task_id != stage_task_id:
                raise ResumeContractError("已提交点必须属于同一阶段任务")

    @property
    def read_only_view(self) -> bool:
        return True

    @property
    def formal_result_round(self) -> ScanRound | None:
        """返回代表正式结果的有效轮次；未完成交付/线损冲突时返回 None。

        驱放与主功放按频点跨轮闭合：``MEASURING`` 阶段即使已有部分闭合轮也
        返回 ``None``，避免把部分频点的轮次展示为全阶段正式结果；线损仍只接受
        唯一完成且非保护轮。
        """
        _run_id, stage = parse_stage_task_id(self.summary.stage_task_id)
        if (
            stage in (STAGE_DRIVER_MAPPING, STAGE_AMPLIFIER)
            and self.summary.delivery_status is TaskDeliveryStatus.MEASURING
        ):
            return None
        try:
            return select_formal_result_round(
                self.rounds, stage_task_id=self.summary.stage_task_id
            )
        except ResumeContractError:
            return None


@dataclass(frozen=True)
class CreateResumeTaskRequest:
    """创建阶段任务请求；实现必须在同一事务冻结计划网格并初始化为 MEASURING。"""

    identity: StageTaskIdentity
    grid: PlannedMeasurementGrid
    created_at: str
    frozen_documents: tuple[FrozenDocument, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.identity, StageTaskIdentity):
            raise ResumeContractError("identity 必须是 StageTaskIdentity")
        if not isinstance(self.grid, PlannedMeasurementGrid):
            raise ResumeContractError("grid 必须是 PlannedMeasurementGrid")
        if self.grid.stage_task_id != self.identity.stage_task_id:
            raise ResumeContractError("计划网格必须属于目标阶段任务")
        if self.grid.stage != self.identity.stage:
            raise ResumeContractError("计划网格 stage 必须与阶段任务一致")
        validate_utc_timestamp(self.created_at, "created_at")
        if not isinstance(self.frozen_documents, tuple) or not self.frozen_documents:
            raise ResumeContractError("frozen_documents 必须是非空元组")
        kinds: list[FrozenDocumentKind] = []
        for item in self.frozen_documents:
            if not isinstance(item, FrozenDocument):
                raise ResumeContractError("frozen_documents 只能包含 FrozenDocument")
            if item.stage_task_id != self.identity.stage_task_id:
                raise ResumeContractError("冻结文档必须属于目标阶段任务")
            if item.kind in kinds:
                raise ResumeContractError("同一阶段任务的冻结文档类型不能重复")
            kinds.append(item.kind)
        if FrozenDocumentKind.CONFIG not in kinds:
            raise ResumeContractError("创建阶段任务必须冻结阶段配置正文")

    @property
    def initial_delivery_status(self) -> TaskDeliveryStatus:
        return INITIAL_TASK_DELIVERY_STATUS


@dataclass(frozen=True)
class PointCommitResult:
    """逐点事务提交结果；返回最后成功提交位置与同事务进度。"""

    stage_task_id: str
    accepted: bool
    idempotent_duplicate: bool
    last_committed: RecoveryPosition
    progress: ProgressSnapshot

    def __post_init__(self) -> None:
        parse_stage_task_id(self.stage_task_id)
        _require_bool(self.accepted, "accepted")
        _require_bool(self.idempotent_duplicate, "idempotent_duplicate")
        if not isinstance(self.last_committed, RecoveryPosition):
            raise ResumeContractError("last_committed 必须是 RecoveryPosition")
        if self.last_committed.stage_task_id != self.stage_task_id:
            raise ResumeContractError("last_committed 必须属于目标阶段任务")
        if not isinstance(self.progress, ProgressSnapshot):
            raise ResumeContractError("progress 必须是 ProgressSnapshot")
        if self.progress.stage_task_id != self.stage_task_id:
            raise ResumeContractError("progress 必须属于目标阶段任务")


@dataclass(frozen=True)
class DeliveryTransitionRequest:
    """只有 SqliteResumeStore 可执行的交付状态写请求（目标阶段任务唯一）。"""

    stage_task_id: str
    expected_current: TaskDeliveryStatus
    target: TaskDeliveryStatus
    facts: DeliveryFacts
    delivery_reason: str | None = None

    def __post_init__(self) -> None:
        parse_stage_task_id(self.stage_task_id)
        object.__setattr__(
            self,
            "expected_current",
            _coerce_enum(self.expected_current, TaskDeliveryStatus, "当前交付状态"),
        )
        object.__setattr__(
            self,
            "target",
            _coerce_enum(self.target, TaskDeliveryStatus, "目标交付状态"),
        )
        if not isinstance(self.facts, DeliveryFacts):
            raise ResumeContractError("facts 必须是 DeliveryFacts")
        if self.delivery_reason is not None and not isinstance(self.delivery_reason, str):
            raise ResumeContractError("delivery_reason 必须是字符串或 None")


@dataclass(frozen=True)
class RenameResumeTaskRequest:
    stage_task_id: str
    new_name: str

    def __post_init__(self) -> None:
        parse_stage_task_id(self.stage_task_id)
        _require_text(self.new_name, "new_name")


@dataclass(frozen=True)
class DeleteResumeTaskRequest:
    """删除单个未完成阶段任务请求；仅含目标 ``stage_task_id``，取消时不构造写入。"""

    stage_task_id: str

    def __post_init__(self) -> None:
        parse_stage_task_id(self.stage_task_id)


@dataclass(frozen=True)
class RestartResumeTaskRequest:
    """重新开始：在全新 ``run_id`` 容器为同 ``stage`` 建独立新任务，原任务不变。"""

    original_stage_task_id: str
    replacement: CreateResumeTaskRequest

    def __post_init__(self) -> None:
        original_run_id, original_stage = parse_stage_task_id(self.original_stage_task_id)
        if not isinstance(self.replacement, CreateResumeTaskRequest):
            raise ResumeContractError("replacement 必须是 CreateResumeTaskRequest")
        replacement_identity = self.replacement.identity
        if replacement_identity.stage != original_stage:
            raise ResumeContractError("重新开始必须保持原阶段 stage 不变")
        if replacement_identity.run_id == original_run_id:
            raise ResumeContractError("重新开始必须创建新的 run_id 容器，不能复用原 run_id")
        if replacement_identity.stage_task_id == self.original_stage_task_id:
            raise ResumeContractError("重新开始必须创建新的阶段任务，不能复用原身份")


@dataclass(frozen=True)
class ResumeSafetyCheckRequest:
    """显式点击“继续测量”后的安全检查输入；只读/加载路径不得构造为自动继续。"""

    stage_task_id: str
    explicit_user_continue: bool
    instrument_connection_verified: bool
    wiring_confirmed: bool
    power_confirmed: bool
    configuration_confirmed: bool
    calibration_confirmed: bool
    communication_recovered: bool
    protection_cause_cleared: bool
    device_actual_safety_confirmed: bool

    def __post_init__(self) -> None:
        parse_stage_task_id(self.stage_task_id)
        for name in (
            "explicit_user_continue",
            "instrument_connection_verified",
            "wiring_confirmed",
            "power_confirmed",
            "configuration_confirmed",
            "calibration_confirmed",
            "communication_recovered",
            "protection_cause_cleared",
            "device_actual_safety_confirmed",
        ):
            _require_bool(getattr(self, name), name)

    @property
    def all_conditions_confirmed(self) -> bool:
        return (
            self.explicit_user_continue
            and self.instrument_connection_verified
            and self.wiring_confirmed
            and self.power_confirmed
            and self.configuration_confirmed
            and self.calibration_confirmed
            and self.communication_recovered
            and self.protection_cause_cleared
            and self.device_actual_safety_confirmed
        )


@dataclass(frozen=True)
class ResumeSafetyCheckResult:
    stage_task_id: str
    passed: bool
    blocking_reasons: tuple[str, ...]
    checked_at: str

    def __post_init__(self) -> None:
        parse_stage_task_id(self.stage_task_id)
        _require_bool(self.passed, "passed")
        validate_utc_timestamp(self.checked_at, "checked_at")
        if not isinstance(self.blocking_reasons, tuple):
            raise ResumeContractError("blocking_reasons 必须是元组")
        for reason in self.blocking_reasons:
            _require_text(reason, "blocking_reason")
        if self.passed and self.blocking_reasons:
            raise ResumeContractError("检查通过时不能同时给出阻止原因")
        if not self.passed and not self.blocking_reasons:
            raise ResumeContractError("检查未通过必须给出阻止原因")


def evaluate_resume_safety_check(
    request: ResumeSafetyCheckRequest,
    *,
    checked_at: str,
) -> ResumeSafetyCheckResult:
    """纯函数安全检查判定；调用方仍需经独立安全门端口执行设备侧检查。"""
    if not isinstance(request, ResumeSafetyCheckRequest):
        raise ResumeContractError("request 必须是 ResumeSafetyCheckRequest")
    validate_utc_timestamp(checked_at, "checked_at")
    reasons: list[str] = []
    if not request.explicit_user_continue:
        reasons.append("explicit_continue_required")
    if not request.instrument_connection_verified:
        reasons.append("instrument_connection_unverified")
    if not request.wiring_confirmed:
        reasons.append("wiring_unconfirmed")
    if not request.power_confirmed:
        reasons.append("power_unconfirmed")
    if not request.configuration_confirmed:
        reasons.append("configuration_unconfirmed")
    if not request.calibration_confirmed:
        reasons.append("calibration_unconfirmed")
    if not request.communication_recovered:
        reasons.append("communication_not_recovered")
    if not request.protection_cause_cleared:
        reasons.append("protection_cause_not_cleared")
    if not request.device_actual_safety_confirmed:
        reasons.append("device_safety_unconfirmed")
    return ResumeSafetyCheckResult(
        stage_task_id=request.stage_task_id,
        passed=not reasons,
        blocking_reasons=tuple(reasons),
        checked_at=checked_at,
    )


__all__ = [
    "CreateResumeTaskRequest",
    "DeleteResumeTaskRequest",
    "DeliveryTransitionRequest",
    "FrozenDocument",
    "FrozenDocumentKind",
    "FrozenDocumentReference",
    "PointCommitResult",
    "RenameResumeTaskRequest",
    "RestartResumeTaskRequest",
    "ResumeSafetyCheckRequest",
    "ResumeSafetyCheckResult",
    "ResumeTaskDetail",
    "ResumeTaskSummary",
    "evaluate_resume_safety_check",
]
