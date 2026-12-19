"""配置 1.1→1.2 迁移的纯预览用例。

归属：application。复用 domain 纯文档转换、四项保存级 domain 校验与 S1.3
唯一版本分类入口；不调用 ``author_document``、不读写文件、不访问仓储或网络。
本模块只装配不可变预览 DTO（``application.dto.configuration_migration``）；
后续根配置/命名快照执行步骤与界面经该 DTO 消费同一份差异与问题。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping, Tuple

from application.configuration_authoring import (
    ConfigurationVersionStatus,
    classify_configuration_version,
)
from application.dto.configuration_migration import (
    MISSING as DTO_MISSING,
    ConfigurationMigrationChange,
    ConfigurationMigrationCompletionItem,
    ConfigurationMigrationConfirmationItem,
    ConfigurationMigrationIssue,
    ConfigurationMigrationOutcome,
    ConfigurationMigrationPreview,
    ConfigurationMigrationSourceKind,
)
from domain.configuration.document import RunConfiguration
from domain.configuration.mapping import RunResourceMapping
from domain.configuration.migration import (
    MISSING as DOMAIN_MISSING,
    DocumentMigrationIssue,
    convert_configuration_document,
)
from domain.configuration.plan import TestPlan
from domain.configuration.rules import (
    validate_hardware_connections,
    validate_power_plan,
)
from domain.configuration.validation_document import validate_run_configuration
from domain.configuration.validation_plan import validate_test_plan
from domain.configuration.versions import SUPPORTED_SCHEMA_VERSION

_VALIDATION_CODE = "configuration.migration.validation"
_PARSE_FAILURES = (
    TypeError,
    ValueError,
    KeyError,
    AttributeError,
    IndexError,
    OverflowError,
)


def preview_configuration_migration(
    document: Mapping[str, Any] | None,
    *,
    source_kind: ConfigurationMigrationSourceKind | str = ConfigurationMigrationSourceKind.ROOT,
    confirm_power_reference: bool = False,
    driver_max_input_power: Any = None,
) -> ConfigurationMigrationPreview:
    """生成配置迁移的不可变预览。

    版本判定只消费 :func:`classify_configuration_version`：可升级的 1.1 文档
    经 domain 纯文档转换生成候选 1.2 文档并执行四项保存级校验；当前 1.2 与
    无版本新草稿不需要迁移；1.0、含正式段的无版本文档、未知/更高版本按分类
    结果拒绝。缺失语义标记/驱放上限只列入确认/补全项，未提供时绝不默认填值；
    输入文档不会被修改，任何调用都不写盘。
    """
    kind = ConfigurationMigrationSourceKind(source_kind)
    fingerprint = configuration_document_fingerprint(document)
    if not isinstance(document, Mapping):
        return ConfigurationMigrationPreview(
            source_kind=kind,
            source_version=None,
            target_version=None,
            outcome=ConfigurationMigrationOutcome.REJECTED,
            changes=(),
            preserved_fields=(),
            confirmation_items=(),
            completion_items=(),
            issues=(
                ConfigurationMigrationIssue(
                    code="configuration.migration.invalid_document",
                    path="configuration",
                    message=(
                        "配置文档必须是 JSON 对象（映射），收到 "
                        f"{type(document).__name__}"
                    ),
                ),
            ),
            source_fingerprint=fingerprint,
            candidate_document=None,
        )

    classification = classify_configuration_version(document)
    source_version = document.get("schema_version")
    if classification.status is ConfigurationVersionStatus.UPGRADABLE:
        conversion = convert_configuration_document(
            document,
            confirm_power_reference=confirm_power_reference,
            driver_max_input_power=driver_max_input_power,
        )
        issues = [
            _to_dto_issue(issue) for issue in conversion.issues
        ]
        issues.extend(_collect_validation_issues(conversion.candidate_document))
        changes = tuple(
            ConfigurationMigrationChange(
                path=change.path,
                old_value=_to_dto_value(change.old_value),
                new_value=_to_dto_value(change.new_value),
            )
            for change in conversion.changes
        )
        confirmation_items = tuple(
            ConfigurationMigrationConfirmationItem(
                path=item.path,
                field=item.field,
                required_value=_to_dto_value(item.required_value),
                current_value=_to_dto_value(item.current_value),
                message=item.message,
            )
            for item in conversion.confirmation_items
        )
        completion_items = tuple(
            ConfigurationMigrationCompletionItem(
                path=item.path,
                field=item.field,
                current_value=_to_dto_value(item.current_value),
                message=item.message,
            )
            for item in conversion.completion_items
        )
        return ConfigurationMigrationPreview(
            source_kind=kind,
            source_version=source_version,
            target_version=SUPPORTED_SCHEMA_VERSION,
            outcome=ConfigurationMigrationOutcome.UPGRADE_AVAILABLE,
            changes=changes,
            preserved_fields=conversion.preserved_fields,
            confirmation_items=confirmation_items,
            completion_items=completion_items,
            issues=_deduplicate_issues(issues),
            source_fingerprint=fingerprint,
            candidate_document=conversion.candidate_document,
        )

    if classification.status in (
        ConfigurationVersionStatus.CURRENT,
        ConfigurationVersionStatus.MISSING_NEW_DRAFT,
    ):
        return ConfigurationMigrationPreview(
            source_kind=kind,
            source_version=source_version,
            target_version=None,
            outcome=ConfigurationMigrationOutcome.NOT_REQUIRED,
            changes=(),
            preserved_fields=(),
            confirmation_items=(),
            completion_items=(),
            issues=(),
            source_fingerprint=fingerprint,
            candidate_document=None,
        )

    return ConfigurationMigrationPreview(
        source_kind=kind,
        source_version=source_version,
        target_version=None,
        outcome=ConfigurationMigrationOutcome.REJECTED,
        changes=(),
        preserved_fields=(),
        confirmation_items=(),
        completion_items=(),
        issues=(
            ConfigurationMigrationIssue(
                code=classification.code,
                path=classification.path,
                message=classification.message,
                severity="error",
            ),
        ),
        source_fingerprint=fingerprint,
        candidate_document=None,
    )


def configuration_document_fingerprint(document: Any) -> str:
    """返回配置文档的稳定 SHA-256 指纹（键序无关的规范 JSON）。"""
    canonical = json.dumps(
        _canonical_json_value(document),
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _canonical_json_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            (key if isinstance(key, str) else repr(key)): _canonical_json_value(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_canonical_json_value(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return repr(value)


def _to_dto_value(value: Any) -> Any:
    return DTO_MISSING if value is DOMAIN_MISSING else value


def _to_dto_issue(issue: DocumentMigrationIssue) -> ConfigurationMigrationIssue:
    return ConfigurationMigrationIssue(
        code=issue.code,
        path=issue.path,
        message=issue.message,
        severity=issue.severity,
    )


def _deduplicate_issues(
    issues: List[ConfigurationMigrationIssue],
) -> Tuple[ConfigurationMigrationIssue, ...]:
    seen: set[tuple[str, str, str, str]] = set()
    unique: List[ConfigurationMigrationIssue] = []
    for issue in issues:
        key = (issue.path, issue.code, issue.message, issue.severity)
        if key in seen:
            continue
        seen.add(key)
        unique.append(issue)
    return tuple(unique)


def _collect_validation_issues(
    candidate: Mapping[str, Any],
) -> List[ConfigurationMigrationIssue]:
    """对候选文档运行四项保存级 domain 校验并投影为预览问题。"""
    issues: List[ConfigurationMigrationIssue] = []
    seen: set[tuple[str, str, str, str]] = set()

    def add(issue: ConfigurationMigrationIssue) -> None:
        key = (issue.path, issue.code, issue.message, issue.severity)
        if key in seen:
            return
        seen.add(key)
        issues.append(issue)

    def add_domain_result(result: Any) -> None:
        for source in (*result.errors, *result.warnings):
            add(
                ConfigurationMigrationIssue(
                    code=_VALIDATION_CODE,
                    path=source.path or "configuration",
                    message=source.message,
                    severity="warning" if source.level == "warning" else "error",
                )
            )

    plan_section = candidate.get("test_plan")
    mapping_section = candidate.get("run_mapping")
    if not isinstance(plan_section, Mapping):
        add(
            ConfigurationMigrationIssue(
                code=_VALIDATION_CODE,
                path="test_plan",
                message="缺少 test_plan 正式配置段或不是对象",
            )
        )
    else:
        try:
            plan_result = validate_test_plan(plan_section)
        except _PARSE_FAILURES as failure:
            add(
                ConfigurationMigrationIssue(
                    code=_VALIDATION_CODE,
                    path="test_plan",
                    message=f"test_plan 无法解析为正式配置段：{failure}",
                )
            )
        else:
            add_domain_result(plan_result)

    if not isinstance(mapping_section, Mapping):
        add(
            ConfigurationMigrationIssue(
                code=_VALIDATION_CODE,
                path="run_mapping",
                message="缺少 run_mapping 正式配置段或不是对象",
            )
        )

    plan_object: TestPlan | None = None
    mapping_object: RunResourceMapping | None = None
    if isinstance(plan_section, Mapping):
        try:
            plan_object = TestPlan.from_dict(plan_section)
        except _PARSE_FAILURES as failure:
            add(
                ConfigurationMigrationIssue(
                    code=_VALIDATION_CODE,
                    path="test_plan",
                    message=f"test_plan 无法解析为正式配置段：{failure}",
                )
            )
    if isinstance(mapping_section, Mapping):
        try:
            mapping_object = RunResourceMapping.from_dict(mapping_section)
        except _PARSE_FAILURES as failure:
            add(
                ConfigurationMigrationIssue(
                    code=_VALIDATION_CODE,
                    path="run_mapping",
                    message=f"run_mapping 无法解析为正式配置段：{failure}",
                )
            )
    if plan_object is not None and mapping_object is not None:
        try:
            configuration_result = validate_run_configuration(
                RunConfiguration(plan_object, mapping_object),
                require_runnable=False,
            )
        except _PARSE_FAILURES as failure:
            add(
                ConfigurationMigrationIssue(
                    code=_VALIDATION_CODE,
                    path="configuration",
                    message=f"正式配置段无法完成运行配置校验：{failure}",
                )
            )
        else:
            add_domain_result(configuration_result)

    try:
        power_result = validate_power_plan(candidate)
    except _PARSE_FAILURES as failure:
        add(
            ConfigurationMigrationIssue(
                code=_VALIDATION_CODE,
                path="configuration",
                message=f"编辑段上电计划无法完成校验：{failure}",
            )
        )
    else:
        add_domain_result(power_result)

    try:
        connection_result = validate_hardware_connections(dict(candidate))
    except _PARSE_FAILURES as failure:
        add(
            ConfigurationMigrationIssue(
                code=_VALIDATION_CODE,
                path="configuration",
                message=f"硬件连接无法完成校验：{failure}",
            )
        )
    else:
        add_domain_result(connection_result)

    return issues


__all__ = [
    "configuration_document_fingerprint",
    "preview_configuration_migration",
]
