"""配置 1.1→1.2 迁移预览的不可变值对象（DTO 层）。

归属：application.dto。只依赖标准库，不导入业务实现、基础设施或 Qt；
预览结果供后续控制器、执行用例与界面经边界消费。所有嵌套映射/列表在构造
时冻结为只读视图或元组，调用方不能通过预览修改内部状态；缺失键使用
:data:`MISSING` 哨兵，与显式 ``None`` 保持可区分。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Any, Mapping, Optional, Tuple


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
    """迁移预览中的校验/冲突问题。"""

    code: str
    path: str
    message: str
    severity: str = "error"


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


__all__ = [
    "MISSING",
    "ConfigurationMigrationChange",
    "ConfigurationMigrationCompletionItem",
    "ConfigurationMigrationConfirmationItem",
    "ConfigurationMigrationIssue",
    "ConfigurationMigrationOutcome",
    "ConfigurationMigrationPreview",
    "ConfigurationMigrationSourceKind",
    "freeze_value",
    "thaw_value",
]
