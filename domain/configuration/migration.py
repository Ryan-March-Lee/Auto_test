"""1.1→1.2 配置文档的纯内存定点转换。

归属：domain。只依赖标准库、同包常量与校验 helper，不读写文件、不导入
infrastructure/json/pathlib/Qt，也不调用 authoring 写回器。

转换只允许改动以下位置，其余键（包括未知字段）原样保留：

- 根 ``schema_version`` 与 ``test_plan`` / ``run_mapping`` 的 ``schema_version``；
- 编辑段与正式段 ``signal_source`` 的 1.1 标量扫描形状包装为单段
  ``power_scan_plans``；
- 经显式确认后补齐缺失的 ``signal_source.power_reference``；
- 经用户提供有限数值后补齐缺失的 ``driver_mode.max_input_power``，
  同时写入编辑段与正式段。

缺失不得默认填值；已有非预期值或编辑段/正式段冲突值只报告问题，不静默覆盖。
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Tuple

from domain.configuration.power import (
    DRIVER_MAX_INPUT_POWER_FIELD,
    INPUT_POWER_REFERENCE,
    LEGACY_POWER_SCAN_FIELDS,
    POWER_SCAN_PLAN_FIELDS,
    SIGNAL_SOURCE_REFERENCE_FIELD,
)
from domain.configuration.rules import _validate_signal_source_scan
from domain.configuration.validation_common import _is_finite_number
from domain.configuration.versions import SUPPORTED_SCHEMA_VERSION


class _MissingValue:
    """缺失键哨兵：与显式 ``None`` 保持可区分，且复制后仍是同一实例。"""

    __slots__ = ()

    def __repr__(self) -> str:
        return "<missing>"

    def __copy__(self) -> "_MissingValue":
        return self

    def __deepcopy__(self, memo: Dict[int, Any]) -> "_MissingValue":
        return self


MISSING = _MissingValue()


@dataclass(frozen=True)
class DocumentMigrationChange:
    """一个被迁移改动的具体路径及其旧值/新值。"""

    path: str
    old_value: Any
    new_value: Any


@dataclass(frozen=True)
class DocumentMigrationConfirmation:
    """缺失的 ``signal_source.power_reference`` 需用户显式确认。"""

    path: str
    field: str
    required_value: Any
    current_value: Any
    message: str


@dataclass(frozen=True)
class DocumentMigrationCompletion:
    """驱动启用时缺失的 ``driver_mode.max_input_power`` 需用户补全。"""

    path: str
    field: str
    current_value: Any
    message: str


@dataclass(frozen=True)
class DocumentMigrationIssue:
    """迁移转换自身报告的结构/值冲突问题。"""

    code: str
    path: str
    message: str
    severity: str = "error"


@dataclass(frozen=True)
class DocumentMigrationResult:
    """纯文档转换结果：候选文档、变更、保留摘要、确认/补全项与转换问题。"""

    candidate_document: Dict[str, Any]
    changes: Tuple[DocumentMigrationChange, ...]
    preserved_fields: Tuple[str, ...]
    confirmation_items: Tuple[DocumentMigrationConfirmation, ...]
    completion_items: Tuple[DocumentMigrationCompletion, ...]
    issues: Tuple[DocumentMigrationIssue, ...]


def convert_configuration_document(
    document: Mapping[str, Any],
    *,
    confirm_power_reference: bool = False,
    driver_max_input_power: Any = None,
) -> DocumentMigrationResult:
    """把一份 1.1 组合文档副本定点转换为 1.2 候选文档。

    纯内存、无 I/O；输入文档不会被修改，返回的候选文档是独立副本。
    ``confirm_power_reference`` 只表示用户确认缺失的功率语义是
    ``dut_input``；``driver_max_input_power`` 是用户为缺失驱放上限提供的
    有限数值，``None`` 表示尚未提供。两者都只为缺失位置补值，不覆盖已有
    非预期值或冲突值；冲突与非法值通过 ``issues`` 报告。
    """
    if not isinstance(document, Mapping):
        raise TypeError(
            f"配置文档必须是对象（映射），收到 {type(document).__name__}"
        )
    source = _clone(document)
    candidate = _clone(document)
    changes: List[DocumentMigrationChange] = []
    confirmation_items: List[DocumentMigrationConfirmation] = []
    completion_items: List[DocumentMigrationCompletion] = []
    issues: List[DocumentMigrationIssue] = []

    _convert_versions(candidate, changes, issues)
    _validate_editing_signal_source_scan(candidate, issues)
    _convert_signal_source(candidate, "signal_source", "signal_source", changes, issues)
    test_plan = candidate.get("test_plan")
    if isinstance(test_plan, Mapping):
        _convert_signal_source(
            test_plan,
            "signal_source",
            "test_plan.signal_source",
            changes,
            issues,
        )

    _handle_power_reference(
        candidate,
        confirm_power_reference,
        changes,
        confirmation_items,
        issues,
    )
    _handle_driver_max_input_power(
        candidate,
        driver_max_input_power,
        changes,
        completion_items,
        issues,
    )

    changed_paths = {change.path for change in changes}
    preserved_fields = _preserved_field_paths(source, candidate, changed_paths)
    return DocumentMigrationResult(
        candidate_document=candidate,
        changes=tuple(changes),
        preserved_fields=preserved_fields,
        confirmation_items=tuple(confirmation_items),
        completion_items=tuple(completion_items),
        issues=tuple(issues),
    )


def _clone(value: Any) -> Any:
    """生成独立的 JSON 风格副本；映射统一递归复制，不共享嵌套集合。"""
    if isinstance(value, Mapping):
        return {key: _clone(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clone(item) for item in value]
    return copy.deepcopy(value)


def _values_equal(left: Any, right: Any) -> bool:
    """比较两个 JSON 风格值；布尔与数值不互相等同。"""
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        if set(left.keys()) != set(right.keys()):
            return False
        return all(_values_equal(left[key], right[key]) for key in left)
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        return len(left) == len(right) and all(
            _values_equal(left_item, right_item)
            for left_item, right_item in zip(left, right)
        )
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return left == right
    return type(left) is type(right) and left == right


def _convert_versions(
    candidate: Dict[str, Any],
    changes: List[DocumentMigrationChange],
    issues: List[DocumentMigrationIssue],
) -> None:
    """校验根/两个正式段源版本同值后再统一改为当前写入版本。

    只做相等不变量，不引入版本集合；根与任一正式段版本不一致（含缺失）时
    全部不做版本写入，并按精确路径报告结构化问题。
    """
    if "schema_version" not in candidate:
        issues.append(
            DocumentMigrationIssue(
                "configuration.migration.invalid_shape",
                "schema_version",
                "根配置缺少 schema_version：迁移不补默认版本",
            )
        )
        return
    root_version = candidate.get("schema_version")
    sections: List[Tuple[str, Mapping[str, Any]]] = []
    inconsistent = False
    for section_name in ("test_plan", "run_mapping"):
        section = candidate.get(section_name)
        if not isinstance(section, Mapping):
            continue
        path = f"{section_name}.schema_version"
        if "schema_version" not in section:
            issues.append(
                DocumentMigrationIssue(
                    "configuration.migration.invalid_shape",
                    path,
                    f"{section_name} 缺少 schema_version：迁移不补默认版本",
                )
            )
            inconsistent = True
            continue
        section_version = section.get("schema_version")
        if section_version != root_version:
            issues.append(
                DocumentMigrationIssue(
                    "configuration.migration.conflict",
                    path,
                    f"{section_name}.schema_version 必须与根节点一致"
                    f"（根为 {root_version!r}，实际为 {section_version!r}）；"
                    "版本不一致时不做版本转换",
                )
            )
            inconsistent = True
        sections.append((section_name, section))
    if inconsistent:
        return
    _set_version(candidate, "schema_version", changes)
    for section_name, section in sections:
        _set_version(section, "schema_version", changes, prefix=section_name)


def _validate_editing_signal_source_scan(
    candidate: Mapping[str, Any], issues: List[DocumentMigrationIssue]
) -> None:
    """窄复用编辑段扫描校验，避免非法 1.1 扫描被转换后静默通过。"""
    if "signal_source" not in candidate:
        return
    section = candidate.get("signal_source")
    if not isinstance(section, Mapping):
        return

    def record_scan_issue(path: str, message: str) -> None:
        issues.append(
            DocumentMigrationIssue(
                _scan_issue_code(message), path, message
            )
        )

    try:
        _validate_signal_source_scan(section, record_scan_issue)
    except OverflowError as failure:
        issues.append(
            DocumentMigrationIssue(
                "configuration.migration.invalid_value",
                "signal_source",
                f"signal_source 扫描数值超出有限范围：{failure}",
            )
        )


def _scan_issue_code(message: str) -> str:
    if any(token in message for token in ("数值", "大于", "小于", "空档", "重叠")):
        return "configuration.migration.invalid_value"
    return "configuration.migration.invalid_shape"


def _set_version(
    container: Any,
    field: str,
    changes: List[DocumentMigrationChange],
    *,
    prefix: str = "",
) -> None:
    path = f"{prefix}.{field}" if prefix else field
    old_value = container.get(field, MISSING)
    if (
        old_value is not MISSING
        and isinstance(old_value, str)
        and old_value == SUPPORTED_SCHEMA_VERSION
    ):
        return
    container[field] = SUPPORTED_SCHEMA_VERSION
    changes.append(DocumentMigrationChange(path, old_value, SUPPORTED_SCHEMA_VERSION))


def _convert_signal_source(
    container: Any,
    key: str,
    base_path: str,
    changes: List[DocumentMigrationChange],
    issues: List[DocumentMigrationIssue],
) -> None:
    """把一个 ``signal_source`` 的 1.1 标量扫描形状包装为单段计划。"""
    if key not in container:
        return
    section = container.get(key)
    if not isinstance(section, Mapping):
        issues.append(
            DocumentMigrationIssue(
                "configuration.migration.invalid_shape",
                base_path,
                f"{base_path} 必须是对象，收到 {type(section).__name__}",
            )
        )
        return
    legacy_keys = [name for name in LEGACY_POWER_SCAN_FIELDS if name in section]
    has_plans = "power_scan_plans" in section
    if has_plans and legacy_keys:
        issues.append(
            DocumentMigrationIssue(
                "configuration.migration.conflict",
                base_path,
                f"{base_path} 同时包含 power_scan_plans 与 "
                + "、".join(legacy_keys)
                + "：功率扫描只能有一个来源，不选择其中一个来源",
            )
        )
        return
    if not legacy_keys:
        # 已经是计划形状或缺失扫描字段：不补值、不猜形状，交给正式校验报告。
        return
    if len(legacy_keys) != len(LEGACY_POWER_SCAN_FIELDS):
        missing_keys = [
            name for name in LEGACY_POWER_SCAN_FIELDS if name not in section
        ]
        issues.append(
            DocumentMigrationIssue(
                "configuration.migration.invalid_shape",
                base_path,
                f"{base_path} 的 1.1 标量扫描形状不完整，缺 "
                + "、".join(missing_keys)
                + "：不补默认值、不改写",
            )
        )
        return
    plan = {
        field: _clone(section[field])
        for field in POWER_SCAN_PLAN_FIELDS
    }
    normalized = {
        name: _clone(value)
        for name, value in section.items()
        if name not in LEGACY_POWER_SCAN_FIELDS
    }
    normalized["power_scan_plans"] = [plan]
    container[key] = normalized
    for name in LEGACY_POWER_SCAN_FIELDS:
        changes.append(
            DocumentMigrationChange(
                f"{base_path}.{name}",
                _clone(section[name]),
                MISSING,
            )
        )
    changes.append(
        DocumentMigrationChange(
            f"{base_path}.power_scan_plans",
            MISSING,
            _clone([plan]),
        )
    )


def _signal_source_locations(
    candidate: Mapping[str, Any],
) -> List[Tuple[Mapping[str, Any], str]]:
    locations: List[Tuple[Mapping[str, Any], str]] = []
    root = candidate.get("signal_source")
    if isinstance(root, Mapping):
        locations.append((root, "signal_source"))
    test_plan = candidate.get("test_plan")
    if isinstance(test_plan, Mapping):
        formal = test_plan.get("signal_source")
        if isinstance(formal, Mapping):
            locations.append((formal, "test_plan.signal_source"))
    return locations


def _handle_power_reference(
    candidate: Mapping[str, Any],
    confirm_power_reference: bool,
    changes: List[DocumentMigrationChange],
    confirmation_items: List[DocumentMigrationConfirmation],
    issues: List[DocumentMigrationIssue],
) -> None:
    """处理两处 ``signal_source.power_reference`` 的缺失、非预期值与冲突。"""
    field = SIGNAL_SOURCE_REFERENCE_FIELD
    locations = _signal_source_locations(candidate)
    if not locations:
        return
    missing_locations: List[Tuple[Mapping[str, Any], str]] = []
    present_values: List[Tuple[Any, str]] = []
    has_issue = False
    for section, base_path in locations:
        if field not in section or section.get(field) is None:
            missing_locations.append((section, base_path))
            continue
        value = section.get(field)
        present_values.append((value, base_path))
        if value != INPUT_POWER_REFERENCE:
            has_issue = True
            issues.append(
                DocumentMigrationIssue(
                    "configuration.migration.unexpected_value",
                    f"{base_path}.{field}",
                    f"{base_path}.{field} 已有非预期值 {value!r}；"
                    f"迁移只接受 {INPUT_POWER_REFERENCE!r}，不静默覆盖",
                )
            )
    distinct_values = {
        _fingerprint_scalar(value) for value, _base_path in present_values
    }
    if len(distinct_values) > 1:
        has_issue = True
        issues.append(
            DocumentMigrationIssue(
                "configuration.migration.conflict",
                f"signal_source.{field}",
                f"编辑段与正式段的 {field} 冲突："
                + "、".join(f"{base}={value!r}" for value, base in present_values)
                + "；不静默覆盖",
            )
        )
    if not missing_locations or has_issue:
        return
    if confirm_power_reference:
        for section, base_path in missing_locations:
            old_value = section.get(field, MISSING)
            section[field] = INPUT_POWER_REFERENCE
            changes.append(
                DocumentMigrationChange(
                    f"{base_path}.{field}",
                    old_value,
                    INPUT_POWER_REFERENCE,
                )
            )
        return
    for section, base_path in missing_locations:
        old_value = section.get(field, MISSING)
        confirmation_items.append(
            DocumentMigrationConfirmation(
                path=f"{base_path}.{field}",
                field=field,
                required_value=INPUT_POWER_REFERENCE,
                current_value=old_value,
                message=(
                    f"缺少 {base_path}.{field}：不得默认填 "
                    f"{INPUT_POWER_REFERENCE!r}，需用户显式确认后写入"
                ),
            )
        )


def _driver_mode_locations(
    candidate: Mapping[str, Any],
) -> List[Tuple[Mapping[str, Any], str]]:
    locations: List[Tuple[Mapping[str, Any], str]] = []
    root = candidate.get("driver_mode")
    if isinstance(root, Mapping):
        locations.append((root, "driver_mode"))
    test_plan = candidate.get("test_plan")
    if isinstance(test_plan, Mapping):
        formal = test_plan.get("driver_mode")
        if isinstance(formal, Mapping):
            locations.append((formal, "test_plan.driver_mode"))
    return locations


def _is_finite_number_safely(value: Any) -> bool:
    """复用现有有限性规则；超大整数转 float 溢出时按非有限值处理。"""
    try:
        return _is_finite_number(value)
    except OverflowError:
        return False


def _handle_driver_max_input_power(
    candidate: Mapping[str, Any],
    driver_max_input_power: Any,
    changes: List[DocumentMigrationChange],
    completion_items: List[DocumentMigrationCompletion],
    issues: List[DocumentMigrationIssue],
) -> None:
    """处理两处 ``driver_mode.max_input_power`` 的缺失、非法值、冲突与补值。"""
    field = DRIVER_MAX_INPUT_POWER_FIELD
    _report_driver_mode_shape_issues(candidate, issues)
    locations = _driver_mode_locations(candidate)
    if not locations:
        return
    enabled_conflict = _report_driver_enabled_conflict(locations, issues)
    enabled = any(
        isinstance(section.get("enabled"), bool) and section.get("enabled") is True
        for section, _base_path in locations
    )
    missing_locations: List[Tuple[Mapping[str, Any], str]] = []
    present_values: List[Tuple[Any, str]] = []
    has_issue = enabled_conflict
    for section, base_path in locations:
        if field not in section or section.get(field) is None:
            missing_locations.append((section, base_path))
            continue
        value = section.get(field)
        if not _is_finite_number_safely(value):
            has_issue = True
            issues.append(
                DocumentMigrationIssue(
                    "configuration.migration.invalid_value",
                    f"{base_path}.{field}",
                    f"{base_path}.{field} 已有非有限数值 {value!r}；"
                    "迁移不静默覆盖，必须由用户显式提供有限数值",
                )
            )
            continue
        present_values.append((value, base_path))
    if len(present_values) > 1:
        first_value, _first_base = present_values[0]
        if any(
            not _values_equal(first_value, value)
            for value, _base in present_values[1:]
        ):
            has_issue = True
            issues.append(
                DocumentMigrationIssue(
                    "configuration.migration.conflict",
                    f"driver_mode.{field}",
                    f"编辑段与正式段的 driver_mode.{field} 冲突："
                    + "、".join(
                        f"{base}={value!r}" for value, base in present_values
                    )
                    + "；不静默覆盖",
                )
            )
    if not enabled or not missing_locations or has_issue:
        return
    if driver_max_input_power is None:
        _append_driver_completion_items(
            missing_locations, field, completion_items
        )
        return
    if not _is_finite_number_safely(driver_max_input_power):
        issues.append(
            DocumentMigrationIssue(
                "configuration.migration.invalid_value",
                f"driver_mode.{field}",
                f"提供的 driver_mode.{field} 必须是有限数值，收到 "
                f"{driver_max_input_power!r}；不写入候选文档",
            )
        )
        _append_driver_completion_items(
            missing_locations, field, completion_items
        )
        return
    for section, base_path in locations:
        old_value = section.get(field, MISSING)
        if old_value is not MISSING and old_value is not None and _values_equal(
            old_value, driver_max_input_power
        ):
            continue
        section[field] = _clone(driver_max_input_power)
        changes.append(
            DocumentMigrationChange(
                f"{base_path}.{field}",
                old_value,
                _clone(driver_max_input_power),
            )
        )


def _append_driver_completion_items(
    missing_locations: List[Tuple[Mapping[str, Any], str]],
    field: str,
    completion_items: List[DocumentMigrationCompletion],
) -> None:
    for section, base_path in missing_locations:
        old_value = section.get(field, MISSING)
        completion_items.append(
            DocumentMigrationCompletion(
                path=f"{base_path}.{field}",
                field=field,
                current_value=old_value,
                message=(
                    f"驱动模式启用但缺少 {base_path}.{field}：不得造值，"
                    "需用户提供有限数值后同时写入编辑段与正式段"
                ),
            )
        )


def _report_driver_mode_shape_issues(
    candidate: Mapping[str, Any], issues: List[DocumentMigrationIssue]
) -> None:
    for key, base_path in (
        ("driver_mode", "driver_mode"),
        ("test_plan", "test_plan"),
    ):
        if key == "test_plan":
            section = candidate.get("test_plan")
            if isinstance(section, Mapping) and "driver_mode" in section:
                driver = section.get("driver_mode")
                if not isinstance(driver, Mapping):
                    issues.append(
                        DocumentMigrationIssue(
                            "configuration.migration.invalid_shape",
                            "test_plan.driver_mode",
                            "test_plan.driver_mode 必须是对象，收到 "
                            f"{type(driver).__name__}",
                        )
                    )
            continue
        if key in candidate:
            driver = candidate.get(key)
            if not isinstance(driver, Mapping):
                issues.append(
                    DocumentMigrationIssue(
                        "configuration.migration.invalid_shape",
                        base_path,
                        f"{base_path} 必须是对象，收到 {type(driver).__name__}",
                    )
                )


def _report_driver_enabled_conflict(
    locations: List[Tuple[Mapping[str, Any], str]],
    issues: List[DocumentMigrationIssue],
) -> bool:
    if len(locations) < 2:
        return False
    editing, formal = locations[0][0], locations[1][0]
    if "enabled" not in editing or "enabled" not in formal:
        return False
    if _values_equal(editing.get("enabled"), formal.get("enabled")):
        return False
    issues.append(
        DocumentMigrationIssue(
            "configuration.migration.conflict",
            "test_plan.driver_mode.enabled",
            "编辑段与正式段的 driver_mode.enabled 冲突："
            f"driver_mode.enabled={editing.get('enabled')!r}，"
            f"test_plan.driver_mode.enabled={formal.get('enabled')!r}；"
            "不猜默认、不覆盖",
        )
    )
    return True


def _fingerprint_scalar(value: Any) -> Any:
    """把冲突比较用的标量收敛为可哈希键；不可哈希值退回复合 repr。"""
    if isinstance(value, (str, int, float, bool, type(None))):
        if isinstance(value, bool):
            return ("bool", value)
        if isinstance(value, (int, float)):
            return ("number", value)
        if value is None:
            return ("none", None)
        return ("string", value)
    return ("other", repr(value))


def _preserved_field_paths(
    source: Mapping[str, Any],
    candidate: Mapping[str, Any],
    changed_paths: set[str],
) -> Tuple[str, ...]:
    """列出候选文档中与源文档等值保留的路径摘要（含未知字段）。"""
    preserved: List[str] = []

    def visit(source_mapping: Mapping[str, Any], candidate_mapping: Mapping[str, Any], prefix: str) -> None:
        for key, source_value in source_mapping.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            if path in changed_paths or key not in candidate_mapping:
                continue
            candidate_value = candidate_mapping[key]
            if isinstance(source_value, Mapping) and isinstance(candidate_value, Mapping):
                if _values_equal(source_value, candidate_value):
                    preserved.append(path)
                visit(source_value, candidate_value, path)
                continue
            if _values_equal(source_value, candidate_value):
                preserved.append(path)

    visit(source, candidate, "")
    return tuple(preserved)


__all__ = [
    "MISSING",
    "DocumentMigrationChange",
    "DocumentMigrationCompletion",
    "DocumentMigrationConfirmation",
    "DocumentMigrationIssue",
    "DocumentMigrationResult",
    "convert_configuration_document",
]
