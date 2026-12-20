"""配置 1.1→1.2 迁移预览的不可变值对象（DTO 层）。

归属：application.dto。只依赖标准库，不导入业务实现、基础设施或 Qt；
预览结果供后续控制器、执行用例与界面经边界消费。所有嵌套映射/列表在构造
时冻结为只读视图或元组，调用方不能通过预览修改内部状态；缺失键使用
:data:`MISSING` 哨兵，与显式 ``None`` 保持可区分。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import PurePosixPath, PureWindowsPath
from types import MappingProxyType
from typing import Any, Mapping, Optional, Tuple, Union


CONFIGURATION_MIGRATION_AUDIT_SCHEMA = (
    "auto_test.configuration_migration_audit/1"
)
_CONFIRMATION_VALUE_STATES = frozenset({"present", "confirmed"})
_CONTROL_CHARACTERS = frozenset(
    [chr(code) for code in range(32)] + ["\x7f"]
)


class _MissingValue:
    """缺失键哨兵；与显式 ``None`` 不同，且不可被复制成新实例。"""

    __slots__ = ()

    def __repr__(self) -> str:
        return "<missing>"

    def __copy__(self) -> "_MissingValue":
        return self

    def __deepcopy__(self, memo: Any) -> "_MissingValue":
        return self


MISSING = _MissingValue()


def freeze_value(value: Any) -> Any:
    """递归冻结 JSON 风格值：映射转只读视图，列表/元组转不可变元组。"""
    if value is MISSING:
        return MISSING
    if isinstance(value, Mapping):
        return MappingProxyType(
            {key: freeze_value(item) for key, item in value.items()}
        )
    if isinstance(value, (list, tuple)):
        return tuple(freeze_value(item) for item in value)
    return value


def thaw_value(value: Any) -> Any:
    """把冻结值还原成独立可写副本，供测试或后续执行用例使用。"""
    if value is MISSING:
        return MISSING
    if isinstance(value, Mapping):
        return {key: thaw_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [thaw_value(item) for item in value]
    return value


class ConfigurationMigrationSourceKind(str, Enum):
    """迁移来源种类。"""

    ROOT = "root"
    SNAPSHOT = "snapshot"


class ConfigurationMigrationOutcome(str, Enum):
    """预览结论：可升级、当前文档不需要迁移、或按分类规则拒绝。"""

    UPGRADE_AVAILABLE = "upgrade_available"
    NOT_REQUIRED = "not_required"
    REJECTED = "rejected"


@dataclass(frozen=True)
class ConfigurationMigrationChange:
    """一个变更项的路径与旧值/新值；嵌套值同样不可修改。"""

    path: str
    old_value: Any
    new_value: Any

    def __post_init__(self) -> None:
        object.__setattr__(self, "old_value", freeze_value(self.old_value))
        object.__setattr__(self, "new_value", freeze_value(self.new_value))


@dataclass(frozen=True)
class ConfigurationMigrationConfirmationItem:
    """缺失的 ``signal_source.power_reference`` 需确认项。"""

    path: str
    field: str
    required_value: Any
    current_value: Any
    message: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "required_value", freeze_value(self.required_value))
        object.__setattr__(self, "current_value", freeze_value(self.current_value))


@dataclass(frozen=True)
class ConfigurationMigrationCompletionItem:
    """驱动启用时缺失的 ``driver_mode.max_input_power`` 需补全项。"""

    path: str
    field: str
    current_value: Any
    message: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "current_value", freeze_value(self.current_value))


@dataclass(frozen=True)
class ConfigurationMigrationIssue:
    """迁移预览/执行结果中的校验或冲突问题。"""

    code: str
    path: str
    message: str
    severity: str = "error"

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "path": self.path,
            "message": self.message,
            "severity": self.severity,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ConfigurationMigrationIssue":
        if not isinstance(value, Mapping):
            raise ValueError("迁移校验问题必须是 JSON 对象")
        _require_allowed_keys(
            value, {"code", "path", "message"}, {"severity"}, "迁移校验问题"
        )
        return cls(
            code=value["code"],
            path=value["path"],
            message=value["message"],
            severity=value.get("severity", "error"),
        )


@dataclass(frozen=True)
class ConfigurationMigrationPreview:
    """迁移预览的不可变结果。

    字段对应来源种类、原/新版本、候选文档、变更项、保留字段摘要、确认项、
    补全项、校验问题与源文档指纹。``candidate_document`` 在拒绝或不需要
    迁移时为 ``None``；可升级时为深度冻结的候选 1.2 文档。
    """

    source_kind: ConfigurationMigrationSourceKind
    source_version: Any
    target_version: Optional[str]
    outcome: ConfigurationMigrationOutcome
    changes: Tuple[ConfigurationMigrationChange, ...]
    preserved_fields: Tuple[str, ...]
    confirmation_items: Tuple[ConfigurationMigrationConfirmationItem, ...]
    completion_items: Tuple[ConfigurationMigrationCompletionItem, ...]
    issues: Tuple[ConfigurationMigrationIssue, ...]
    source_fingerprint: str
    candidate_document: Optional[Mapping[str, Any]] = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "source_kind", ConfigurationMigrationSourceKind(self.source_kind)
        )
        object.__setattr__(
            self, "outcome", ConfigurationMigrationOutcome(self.outcome)
        )
        object.__setattr__(self, "source_version", freeze_value(self.source_version))
        object.__setattr__(
            self, "target_version", freeze_value(self.target_version)
        )
        object.__setattr__(self, "changes", tuple(self.changes))
        object.__setattr__(self, "preserved_fields", tuple(self.preserved_fields))
        object.__setattr__(
            self, "confirmation_items", tuple(self.confirmation_items)
        )
        object.__setattr__(self, "completion_items", tuple(self.completion_items))
        object.__setattr__(self, "issues", tuple(self.issues))
        if self.candidate_document is not None:
            object.__setattr__(
                self, "candidate_document", freeze_value(self.candidate_document)
            )


def _require_text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label}必须是非空字符串")
    if value != value.strip():
        raise ValueError(f"{label}不能包含首尾空白")
    if any(character in _CONTROL_CHARACTERS for character in value):
        raise ValueError(f"{label}不能包含控制字符")
    return value


def _normalize_utc_timestamp(value: Any) -> str:
    text = _require_text(value, "迁移审计事件时间戳")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as error:
        raise ValueError("迁移审计事件时间戳必须是 ISO 8601 时间") from error
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise ValueError("迁移审计事件时间戳必须使用 UTC")
    timespec = "microseconds" if parsed.microsecond else "seconds"
    return (
        parsed.astimezone(timezone.utc)
        .isoformat(timespec=timespec)
        .replace("+00:00", "Z")
    )


def _validate_logical_target(value: Any) -> str:
    text = _require_text(value, "迁移审计事件目标")
    if text in {".", ".."} or any(separator in text for separator in ("/", "\\", ":")):
        raise ValueError("迁移审计事件目标只能是逻辑文件名或快照显示名")
    if (
        PureWindowsPath(text).is_absolute()
        or PurePosixPath(text).is_absolute()
        or PureWindowsPath(text).drive
    ):
        raise ValueError("迁移审计事件目标不得是绝对机器路径")
    return text


def _validate_logical_reference(value: Any, label: str) -> str:
    text = _require_text(value, label)
    if (
        text.startswith(("/", "\\"))
        or ":" in text
        or "\\" in text
        or PureWindowsPath(text).is_absolute()
        or PurePosixPath(text).is_absolute()
        or PureWindowsPath(text).drive
    ):
        raise ValueError(f"{label}必须是相对逻辑引用，不得是绝对机器路径")
    parts = text.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError(f"{label}必须是规范化的相对逻辑引用")
    return text


def _require_exact_keys(
    value: Mapping[str, Any], expected: set[str], label: str
) -> None:
    keys = set(value.keys())
    if keys != expected:
        missing = sorted(expected - keys)
        extra = sorted(keys - expected)
        raise ValueError(f"{label}字段无效：缺少 {missing}，多余 {extra}")


def _require_allowed_keys(
    value: Mapping[str, Any],
    required: set[str],
    optional: set[str],
    label: str,
) -> None:
    keys = set(value.keys())
    missing = sorted(required - keys)
    extra = sorted(keys - required - optional)
    if missing or extra:
        raise ValueError(f"{label}字段无效：缺少 {missing}，多余 {extra}")


class ConfigurationMigrationAuditSource(str, Enum):
    """审计事件的迁移来源分类，与预览来源种类保持独立。"""

    ROOT_CONFIG = "root_config"
    NAMED_SNAPSHOT = "named_snapshot"


class ConfigurationMigrationResultStatus(str, Enum):
    """迁移执行结果状态。"""

    SUCCEEDED = "succeeded"
    PARTIAL_SUCCESS = "partial_success"
    ABORTED = "aborted"
    FAILED = "failed"


class ConfigurationMigrationFailureStage(str, Enum):
    """迁移失败或部分成功发生的阶段。"""

    NONE = "none"
    PRE_WRITE = "pre_write"
    BACKUP = "backup"
    ARCHIVE = "archive"
    WRITE = "write"
    POST_WRITE_VALIDATION = "post_write_validation"
    AUDIT = "audit"


@dataclass(frozen=True)
class ConfigurationMigrationFailureReason:
    """结构化的迁移失败原因：稳定 code 与可读 message。"""

    code: str
    message: str

    def __post_init__(self) -> None:
        _require_text(self.code, "迁移失败原因 code")
        _require_text(self.message, "迁移失败原因 message")

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message}

    @classmethod
    def from_dict(
        cls, value: Mapping[str, Any]
    ) -> "ConfigurationMigrationFailureReason":
        if not isinstance(value, Mapping):
            raise ValueError("迁移失败原因必须是 JSON 对象")
        _require_exact_keys(value, {"code", "message"}, "迁移失败原因")
        return cls(code=value["code"], message=value["message"])


@dataclass(frozen=True)
class ConfigurationMigrationConfirmationSummary:
    """审计事件确认摘要，只允许 power_reference 与 max_input_power。

    ``power_reference`` 只记录确认或已有状态；``max_input_power`` 记录用户
    提供的有限数值（``int`` 精确保留，``float`` 必须为有限值）。唯一例外：
    驱动关闭且配置中没有 ``max_input_power`` 时，``0`` 是 not applicable
    （不适用）标记，不代表用户提供值，也不会写回配置文档；其余情况不接受
    字符串状态、布尔、``None``、NaN 或无穷；不得携带凭据或任意额外字段。
    """

    power_reference: str
    max_input_power: Union[int, float]

    def __post_init__(self) -> None:
        if (
            not isinstance(self.power_reference, str)
            or self.power_reference not in _CONFIRMATION_VALUE_STATES
        ):
            raise ValueError("power_reference 确认状态必须是 present 或 confirmed")
        value = self.max_input_power
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("max_input_power 必须是有限数值")
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("max_input_power 必须是有限数值")

    def to_dict(self) -> dict[str, Any]:
        return {
            "power_reference": self.power_reference,
            "max_input_power": self.max_input_power,
        }

    @classmethod
    def from_dict(
        cls, value: Mapping[str, Any]
    ) -> "ConfigurationMigrationConfirmationSummary":
        if not isinstance(value, Mapping):
            raise ValueError("迁移确认摘要必须是 JSON 对象")
        _require_exact_keys(
            value, {"power_reference", "max_input_power"}, "迁移确认摘要"
        )
        return cls(
            power_reference=value["power_reference"],
            max_input_power=value["max_input_power"],
        )


@dataclass(frozen=True)
class ConfigurationMigrationResult:
    """迁移执行结果；``partial_success`` 必须携带非 ``none`` 的阶段。

    ``validation_issues`` 只在写后核对等需要向调用方展示校验问题的场景
    携带（为空时保持既有序列化键集合不变）；其中保存的文案必须是安全文案，
    不得夹带异常原文、凭据或绝对机器路径。
    """

    status: ConfigurationMigrationResultStatus
    failure_stage: ConfigurationMigrationFailureStage = (
        ConfigurationMigrationFailureStage.NONE
    )
    failure_reason: Optional[ConfigurationMigrationFailureReason] = None
    validation_issues: Tuple[ConfigurationMigrationIssue, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "status", ConfigurationMigrationResultStatus(self.status)
        )
        object.__setattr__(
            self,
            "failure_stage",
            ConfigurationMigrationFailureStage(self.failure_stage),
        )
        if (
            self.failure_reason is not None
            and not isinstance(
                self.failure_reason, ConfigurationMigrationFailureReason
            )
        ):
            raise ValueError(
                "failure_reason 必须是 ConfigurationMigrationFailureReason 或空"
            )
        issues = tuple(self.validation_issues)
        if any(
            not isinstance(issue, ConfigurationMigrationIssue) for issue in issues
        ):
            raise ValueError(
                "validation_issues 只能包含 ConfigurationMigrationIssue"
            )
        object.__setattr__(self, "validation_issues", issues)
        if (
            self.status is ConfigurationMigrationResultStatus.PARTIAL_SUCCESS
            and self.failure_stage is ConfigurationMigrationFailureStage.NONE
        ):
            raise ValueError("partial_success 结果必须携带非 none 的失败阶段")

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "status": self.status.value,
            "failure_stage": self.failure_stage.value,
            "failure_reason": (
                None if self.failure_reason is None else self.failure_reason.to_dict()
            ),
        }
        if self.validation_issues:
            payload["validation_issues"] = [
                issue.to_dict() for issue in self.validation_issues
            ]
        return payload

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ConfigurationMigrationResult":
        if not isinstance(value, Mapping):
            raise ValueError("迁移结果必须是 JSON 对象")
        _require_allowed_keys(
            value,
            {"status"},
            {"failure_stage", "failure_reason", "validation_issues"},
            "迁移结果",
        )
        raw_reason = value.get("failure_reason")
        if raw_reason is None:
            reason = None
        elif isinstance(raw_reason, Mapping):
            reason = ConfigurationMigrationFailureReason.from_dict(raw_reason)
        else:
            raise ValueError("failure_reason 必须是 JSON 对象或 null")
        if "validation_issues" in value:
            raw_issues = value["validation_issues"]
            if not isinstance(raw_issues, (list, tuple)):
                raise ValueError("validation_issues 必须是 JSON 数组")
            issues = tuple(
                ConfigurationMigrationIssue.from_dict(item)
                for item in raw_issues
            )
        else:
            issues = ()
        return cls(
            status=value.get("status"),
            failure_stage=value.get(
                "failure_stage", ConfigurationMigrationFailureStage.NONE
            ),
            failure_reason=reason,
            validation_issues=issues,
        )


@dataclass(frozen=True)
class ConfigurationMigrationAuditEvent:
    """不可变的配置迁移审计事件，携带同一次执行的不可变结果。"""

    created_at: str
    source: ConfigurationMigrationAuditSource
    target: str
    source_version: str
    target_version: str
    confirmation: ConfigurationMigrationConfirmationSummary
    result: ConfigurationMigrationResult
    backup_reference: Optional[str] = None
    archive_reference: Optional[str] = None
    schema: str = CONFIGURATION_MIGRATION_AUDIT_SCHEMA

    def __post_init__(self) -> None:
        if self.schema != CONFIGURATION_MIGRATION_AUDIT_SCHEMA:
            raise ValueError(f"不支持的迁移审计事件 schema: {self.schema!r}")
        object.__setattr__(
            self, "created_at", _normalize_utc_timestamp(self.created_at)
        )
        object.__setattr__(
            self, "source", ConfigurationMigrationAuditSource(self.source)
        )
        object.__setattr__(self, "target", _validate_logical_target(self.target))
        _require_text(self.source_version, "迁移审计事件原版本")
        _require_text(self.target_version, "迁移审计事件新版本")
        if not isinstance(
            self.confirmation, ConfigurationMigrationConfirmationSummary
        ):
            raise ValueError(
                "迁移审计事件确认摘要必须是 "
                "ConfigurationMigrationConfirmationSummary"
            )
        if not isinstance(self.result, ConfigurationMigrationResult):
            raise ValueError(
                "迁移审计事件结果必须是 ConfigurationMigrationResult"
            )
        if self.backup_reference is not None:
            _validate_logical_reference(
                self.backup_reference, "迁移审计事件备份参考"
            )
        if self.archive_reference is not None:
            _validate_logical_reference(
                self.archive_reference, "迁移审计事件归档参考"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "created_at": self.created_at,
            "source": self.source.value,
            "target": self.target,
            "source_version": self.source_version,
            "target_version": self.target_version,
            "backup_reference": self.backup_reference,
            "archive_reference": self.archive_reference,
            "confirmation": self.confirmation.to_dict(),
            "result": self.result.to_dict(),
        }

    @classmethod
    def from_dict(
        cls, value: Mapping[str, Any]
    ) -> "ConfigurationMigrationAuditEvent":
        if not isinstance(value, Mapping):
            raise ValueError("迁移审计事件必须是 JSON 对象")
        _require_allowed_keys(
            value,
            {
                "schema",
                "created_at",
                "source",
                "target",
                "source_version",
                "target_version",
                "confirmation",
                "result",
            },
            {"backup_reference", "archive_reference"},
            "迁移审计事件",
        )
        raw_confirmation = value["confirmation"]
        if not isinstance(raw_confirmation, Mapping):
            raise ValueError("迁移审计事件确认摘要必须是 JSON 对象")
        raw_result = value["result"]
        if not isinstance(raw_result, Mapping):
            raise ValueError("迁移审计事件结果必须是 JSON 对象")
        return cls(
            schema=value["schema"],
            created_at=value["created_at"],
            source=value["source"],
            target=value["target"],
            source_version=value["source_version"],
            target_version=value["target_version"],
            backup_reference=value.get("backup_reference"),
            archive_reference=value.get("archive_reference"),
            confirmation=ConfigurationMigrationConfirmationSummary.from_dict(
                raw_confirmation
            ),
            result=ConfigurationMigrationResult.from_dict(raw_result),
        )


__all__ = [
    "CONFIGURATION_MIGRATION_AUDIT_SCHEMA",
    "MISSING",
    "ConfigurationMigrationAuditEvent",
    "ConfigurationMigrationAuditSource",
    "ConfigurationMigrationChange",
    "ConfigurationMigrationCompletionItem",
    "ConfigurationMigrationConfirmationItem",
    "ConfigurationMigrationConfirmationSummary",
    "ConfigurationMigrationFailureReason",
    "ConfigurationMigrationFailureStage",
    "ConfigurationMigrationIssue",
    "ConfigurationMigrationOutcome",
    "ConfigurationMigrationPreview",
    "ConfigurationMigrationResult",
    "ConfigurationMigrationResultStatus",
    "ConfigurationMigrationSourceKind",
    "freeze_value",
    "thaw_value",
]
