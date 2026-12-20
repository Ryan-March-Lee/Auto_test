"""配置 1.1→1.2 迁移的预览与根配置执行用例。

归属：application。复用 domain 纯文档转换、四项保存级 domain 校验与 S1.3
唯一版本分类入口；不调用 ``author_document``、不访问仓储或网络。预览只装配
不可变预览 DTO（``application.dto.configuration_migration``）；根配置执行方法
经注入的配置端口与审计端口完成显式确认后的双重读取复核、写回、审计与失败
阶段报告，不新增第二写入口。
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
from datetime import datetime, timezone
from typing import Any, List, Mapping, Tuple

from application.configuration_authoring import (
    ConfigurationVersionStatus,
    classify_configuration_version,
)
from application.dto.configuration_migration import (
    MISSING as DTO_MISSING,
    ConfigurationMigrationAuditEvent,
    ConfigurationMigrationAuditSource,
    ConfigurationMigrationChange,
    ConfigurationMigrationCompletionItem,
    ConfigurationMigrationConfirmationItem,
    ConfigurationMigrationConfirmationSummary,
    ConfigurationMigrationFailureReason,
    ConfigurationMigrationFailureStage,
    ConfigurationMigrationIssue,
    ConfigurationMigrationOutcome,
    ConfigurationMigrationPreview,
    ConfigurationMigrationResult,
    ConfigurationMigrationResultStatus,
    ConfigurationMigrationSourceKind,
)
from application.ports.configuration_migration import (
    ConfigurationMigrationAuditPort,
)
from application.ports.configuration_snapshots import (
    ConfigurationSnapshot,
    ConfigurationSnapshotRepository,
)
from application.ports.gui_data_service import (
    ConfigurationBackupError,
    ConfigurationPort,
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
_LOAD_FAILURES = (OSError, ValueError, TypeError)
_AUDIT_FAILURES = (OSError, ValueError, TypeError, RuntimeError)

_ROOT_TARGET_NAME = "config.json"
_SAFE_ISSUE_MESSAGES = {
    "configuration.migration.validation": "配置未通过保存级校验",
    "configuration.migration.invalid_shape": "配置段或字段结构不符合迁移要求",
    "configuration.migration.invalid_value": "配置字段值不符合迁移要求",
    "configuration.migration.conflict": "配置字段存在冲突",
    "configuration.migration.unexpected_value": "配置字段已有非预期值",
}
_SAFE_ISSUE_FALLBACK = "配置校验未通过"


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


def _safe_issue(issue: ConfigurationMigrationIssue) -> ConfigurationMigrationIssue:
    """把校验/转换问题投影为可持久化到审计事件的安全文案。

    只保留结构化的 code/path/severity，文案按分类映射为固定安全文案，
    不携带异常原文、凭据或绝对机器路径。
    """
    return ConfigurationMigrationIssue(
        code=issue.code,
        path=issue.path,
        message=_SAFE_ISSUE_MESSAGES.get(issue.code, _SAFE_ISSUE_FALLBACK),
        severity=issue.severity,
    )


def _document_issue(
    issue: DocumentMigrationIssue,
) -> ConfigurationMigrationIssue:
    return _safe_issue(
        ConfigurationMigrationIssue(
            code=issue.code,
            path=issue.path,
            message=issue.message,
            severity=issue.severity,
        )
    )


def _reason(code: str, message: str) -> ConfigurationMigrationFailureReason:
    return ConfigurationMigrationFailureReason(code=code, message=message)


def _aborted(
    reason: ConfigurationMigrationFailureReason,
    *,
    stage: ConfigurationMigrationFailureStage = (
        ConfigurationMigrationFailureStage.PRE_WRITE
    ),
    validation_issues: Tuple[ConfigurationMigrationIssue, ...] = (),
) -> ConfigurationMigrationResult:
    return ConfigurationMigrationResult(
        status=ConfigurationMigrationResultStatus.ABORTED,
        failure_stage=stage,
        failure_reason=reason,
        validation_issues=validation_issues,
    )


def _failed(
    reason: ConfigurationMigrationFailureReason,
    *,
    stage: ConfigurationMigrationFailureStage,
) -> ConfigurationMigrationResult:
    return ConfigurationMigrationResult(
        status=ConfigurationMigrationResultStatus.FAILED,
        failure_stage=stage,
        failure_reason=reason,
    )


def _clone_document_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            key: _clone_document_value(item) for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_clone_document_value(item) for item in value]
    return copy.deepcopy(value)


def _values_deep_equal(left: Any, right: Any) -> bool:
    """按 JSON 文档语义比较两份 Mapping：键序无关，布尔与数值不混同。"""
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        if set(left.keys()) != set(right.keys()):
            return False
        return all(
            _values_deep_equal(left[key], right[key]) for key in left
        )
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        return len(left) == len(right) and all(
            _values_deep_equal(left_item, right_item)
            for left_item, right_item in zip(left, right)
        )
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return left == right
    return type(left) is type(right) and left == right


def _is_finite_number_value(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False


def _missing_power_reference(source: Mapping[str, Any]) -> bool:
    locations: List[Mapping[str, Any]] = []
    root = source.get("signal_source")
    if isinstance(root, Mapping):
        locations.append(root)
    test_plan = source.get("test_plan")
    if isinstance(test_plan, Mapping):
        formal = test_plan.get("signal_source")
        if isinstance(formal, Mapping):
            locations.append(formal)
    for section in locations:
        if "power_reference" not in section or section.get("power_reference") is None:
            return True
    return False


def _confirmation_max_input_power(
    candidate: Mapping[str, Any], provided: Any
) -> int | float:
    sections: List[Any] = [candidate.get("driver_mode")]
    test_plan = candidate.get("test_plan")
    if isinstance(test_plan, Mapping):
        sections.append(test_plan.get("driver_mode"))
    for section in sections:
        if not isinstance(section, Mapping):
            continue
        value = section.get("max_input_power")
        if _is_finite_number_value(value):
            return value
    if _is_finite_number_value(provided):
        return provided
    # 驱动关闭且未配置驱放上限时没有具体数值；S3.3 确认摘要只接受有限数值，
    # 用 0 表示本次迁移未使用驱放上限，不把它写回配置文档。
    return 0


def _build_confirmation_summary(
    source: Mapping[str, Any],
    candidate: Mapping[str, Any],
    driver_max_input_power: Any,
) -> ConfigurationMigrationConfirmationSummary:
    return ConfigurationMigrationConfirmationSummary(
        power_reference=(
            "confirmed" if _missing_power_reference(source) else "present"
        ),
        max_input_power=_confirmation_max_input_power(
            candidate, driver_max_input_power
        ),
    )


def _utc_now_text() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _archive_timestamp(moment: datetime) -> str:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _prepare_candidate(
    source: Mapping[str, Any],
    *,
    confirm_power_reference: bool,
    driver_max_input_power: Any,
) -> Tuple[
    Mapping[str, Any] | None,
    ConfigurationMigrationResult | None,
]:
    """从已校验的 1.1 源文档重建候选并执行保存级校验。

    与预览共用 domain 纯转换和同一四项校验组合；确认/补全项未完成或候选有
    错误时返回 ``pre_write`` 阶段的结构化中止结果，不写盘也不审计。
    """
    conversion = convert_configuration_document(
        source,
        confirm_power_reference=confirm_power_reference,
        driver_max_input_power=driver_max_input_power,
    )
    candidate = conversion.candidate_document
    candidate_issues: List[ConfigurationMigrationIssue] = [
        _document_issue(issue)
        for issue in conversion.issues
        if issue.severity == "error"
    ]
    candidate_issues.extend(
        _safe_issue(issue)
        for issue in _collect_validation_issues(candidate)
        if issue.severity == "error"
    )
    if conversion.confirmation_items:
        return None, _aborted(
            _reason(
                "migration.confirmation_required",
                "配置仍有需用户确认的迁移项，未执行配置迁移",
            ),
            validation_issues=tuple(candidate_issues),
        )
    if conversion.completion_items:
        return None, _aborted(
            _reason(
                "migration.completion_required",
                "配置仍有需用户补全的迁移项，未执行配置迁移",
            ),
            validation_issues=tuple(candidate_issues),
        )
    if candidate_issues:
        return None, _aborted(
            _reason(
                "migration.candidate_invalid",
                "迁移候选未通过保存级校验，未执行配置迁移",
            ),
            validation_issues=tuple(candidate_issues),
        )
    return candidate, None


def execute_root_configuration_migration(
    preview: ConfigurationMigrationPreview,
    *,
    configuration_port: ConfigurationPort,
    audit_port: ConfigurationMigrationAuditPort,
    confirmed: bool = False,
    confirm_power_reference: bool = False,
    driver_max_input_power: Any = None,
    target_name: str = _ROOT_TARGET_NAME,
) -> ConfigurationMigrationResult:
    """在显式确认后执行根配置 1.1→1.2 迁移并返回结构化结果。

    流程固定为：校验预览与显式确认 → 第一次 ``load()`` 校验当前根文档仍为
    1.1 且指纹等于预览指纹 → 以显式确认参数重建候选并跑与预览相同的四项
    保存级 domain 校验 → 紧接 ``save()`` 前第二次 ``load()`` 复核版本、指纹与
    第一次读取到的 1.1 Mapping 深度相等 → 经配置端口唯一 ``save(candidate)``
    写回 → 写回后 ``load()`` 取回原始 Mapping 复跑同一校验组合 → 追加审计
    事件。失败语义按 ``failure_stage`` 区分：

    - 未确认、预览拒绝、版本/指纹/同内容复核不通过、候选校验失败：``aborted``
      （``pre_write``），不写盘、不备份、不审计；
    - 配置仓储备份失败（``ConfigurationBackupError``）：``aborted``（``backup``），
      不写盘、不审计；
    - 写回阶段其他 ``OSError``：``failed``（``write``），原文件与已生成备份保留，
      不审计；
    - 写回成功但写后核对不通过：``partial_success``（``post_write_validation``），
      结果携带安全文案的校验问题，不回滚；
    - 写回成功但审计端口记录失败：``partial_success``（``audit``），不回滚覆盖；
    - 已是 1.2 或重复执行：``aborted``（``pre_write``），不新增备份、不写盘、
      不审计。

    审计事件只写入安全文案映射后的失败原因与校验问题，不持久化异常原文、
    凭据或绝对机器路径。
    """
    if not isinstance(preview, ConfigurationMigrationPreview):
        raise TypeError("preview 必须是 ConfigurationMigrationPreview")
    if confirmed is not True:
        return _aborted(
            _reason(
                "migration.not_confirmed",
                "未获得用户显式确认，未执行配置迁移",
            )
        )
    if preview.source_kind is not ConfigurationMigrationSourceKind.ROOT:
        return _aborted(
            _reason(
                "migration.source_kind",
                "根配置迁移只接受 root 来源的预览",
            )
        )
    if preview.outcome is ConfigurationMigrationOutcome.NOT_REQUIRED:
        return _aborted(
            _reason(
                "migration.not_required",
                "当前配置已是 1.2，不需要迁移",
            )
        )
    if preview.outcome is not ConfigurationMigrationOutcome.UPGRADE_AVAILABLE:
        return _aborted(
            _reason(
                "migration.preview_rejected",
                "迁移预览未通过，未执行配置迁移",
            )
        )

    try:
        current = configuration_port.load()
    except _LOAD_FAILURES:
        return _aborted(
            _reason(
                "migration.source_unreadable",
                "无法读取当前根配置，未执行配置迁移",
            )
        )
    if not isinstance(current, Mapping):
        return _aborted(
            _reason(
                "migration.source_unreadable",
                "当前根配置不是 JSON 对象，未执行配置迁移",
            )
        )
    classification = classify_configuration_version(current)
    if classification.status is ConfigurationVersionStatus.CURRENT:
        return _aborted(
            _reason(
                "migration.not_required",
                "当前配置已是 1.2，不需要迁移",
            )
        )
    if (
        classification.status is not ConfigurationVersionStatus.UPGRADABLE
        or configuration_document_fingerprint(current)
        != preview.source_fingerprint
    ):
        return _aborted(
            _reason(
                "migration.source_changed",
                "当前根配置与迁移预览不一致或已不是 1.1，未执行配置迁移",
            )
        )
    baseline = _clone_document_value(current)

    candidate, candidate_abort = _prepare_candidate(
        current,
        confirm_power_reference=confirm_power_reference is True,
        driver_max_input_power=driver_max_input_power,
    )
    if candidate_abort is not None:
        return candidate_abort

    try:
        refreshed = configuration_port.load()
    except _LOAD_FAILURES:
        return _aborted(
            _reason(
                "migration.source_changed",
                "写前复核无法读取当前根配置，未执行配置迁移",
            )
        )
    if not isinstance(refreshed, Mapping):
        return _aborted(
            _reason(
                "migration.source_changed",
                "写前复核的当前根配置不是 JSON 对象，未执行配置迁移",
            )
        )
    refreshed_classification = classify_configuration_version(refreshed)
    if (
        refreshed_classification.status
        is not ConfigurationVersionStatus.UPGRADABLE
        or configuration_document_fingerprint(refreshed)
        != preview.source_fingerprint
        or not _values_deep_equal(refreshed, baseline)
    ):
        return _aborted(
            _reason(
                "migration.source_changed",
                "写前复核发现源配置已变化，未执行配置迁移",
            )
        )

    try:
        configuration_port.save(candidate)
    except ConfigurationBackupError:
        return _aborted(
            _reason(
                "migration.backup_failed",
                "写入前备份原配置失败，已中止写入（原文件未改动）",
            ),
            stage=ConfigurationMigrationFailureStage.BACKUP,
        )
    except OSError:
        return _failed(
            _reason(
                "migration.write_failed",
                "写回升级后的配置失败，原文件与已保留的备份未回滚",
            ),
            stage=ConfigurationMigrationFailureStage.WRITE,
        )

    post_write_issues: List[ConfigurationMigrationIssue] = []
    try:
        written = configuration_port.load()
    except _LOAD_FAILURES:
        post_write_issues.append(
            ConfigurationMigrationIssue(
                code="configuration.migration.post_write_validation",
                path="configuration",
                message=_SAFE_ISSUE_FALLBACK,
            )
        )
    else:
        if not isinstance(written, Mapping):
            post_write_issues.append(
                ConfigurationMigrationIssue(
                    code="configuration.migration.post_write_validation",
                    path="configuration",
                    message=_SAFE_ISSUE_FALLBACK,
                )
            )
        else:
            if (
                classify_configuration_version(written).status
                is not ConfigurationVersionStatus.CURRENT
            ):
                post_write_issues.append(
                    ConfigurationMigrationIssue(
                        code="configuration.migration.post_write_validation",
                        path="schema_version",
                        message=_SAFE_ISSUE_FALLBACK,
                    )
                )
            post_write_issues.extend(
                _safe_issue(issue)
                for issue in _collect_validation_issues(written)
                if issue.severity == "error"
            )

    if post_write_issues:
        result = ConfigurationMigrationResult(
            status=ConfigurationMigrationResultStatus.PARTIAL_SUCCESS,
            failure_stage=(
                ConfigurationMigrationFailureStage.POST_WRITE_VALIDATION
            ),
            failure_reason=_reason(
                "migration.post_write_validation",
                "升级已写入，但写后校验未通过，备份已保留",
            ),
            validation_issues=tuple(post_write_issues),
        )
    else:
        result = ConfigurationMigrationResult(
            status=ConfigurationMigrationResultStatus.SUCCEEDED
        )

    try:
        event = ConfigurationMigrationAuditEvent(
            created_at=_utc_now_text(),
            source=ConfigurationMigrationAuditSource.ROOT_CONFIG,
            target=target_name,
            source_version=baseline.get("schema_version", "1.1"),
            target_version=SUPPORTED_SCHEMA_VERSION,
            confirmation=_build_confirmation_summary(
                baseline, candidate, driver_max_input_power
            ),
            result=result,
        )
        audit_port.record_event(event)
    except _AUDIT_FAILURES:
        if (
            result.status is ConfigurationMigrationResultStatus.PARTIAL_SUCCESS
            and result.failure_stage
            is ConfigurationMigrationFailureStage.POST_WRITE_VALIDATION
        ):
            return ConfigurationMigrationResult(
                status=ConfigurationMigrationResultStatus.PARTIAL_SUCCESS,
                failure_stage=(
                    ConfigurationMigrationFailureStage.POST_WRITE_VALIDATION
                ),
                failure_reason=_reason(
                    "migration.post_write_validation",
                    "升级已写入，但写后校验未通过且审计记录写入失败，备份已保留",
                ),
                validation_issues=result.validation_issues,
            )
        return ConfigurationMigrationResult(
            status=ConfigurationMigrationResultStatus.PARTIAL_SUCCESS,
            failure_stage=ConfigurationMigrationFailureStage.AUDIT,
            failure_reason=_reason(
                "migration.audit_failed",
                "升级已写入，但审计记录写入失败，备份已保留",
            ),
            validation_issues=result.validation_issues,
        )
    return result


def execute_named_snapshot_configuration_migration(
    preview: ConfigurationMigrationPreview,
    *,
    snapshot_repository: ConfigurationSnapshotRepository,
    snapshot: ConfigurationSnapshot,
    audit_port: ConfigurationMigrationAuditPort,
    confirmed: bool = False,
    confirm_power_reference: bool = False,
    driver_max_input_power: Any = None,
) -> ConfigurationMigrationResult:
    """在显式确认后把命名快照 1.1 原地升级为 1.2 并留下归档与审计。

    流程与根配置执行保持同一失败语义：要求非内置模板快照、``snapshot``
    来源且处于 ``upgrade_available`` 的预览；经快照仓储 ``load`` 读取当前
    文档校验仍为 1.1 且指纹等于预览指纹，以显式确认参数重建候选并跑同一
    保存级校验，紧接 ``save`` 前再次 ``load`` 复核版本、指纹与同内容深度
    相等，再以原显示名与原 ``rack_slots`` 调用同一
    :meth:`ConfigurationSnapshotRepository.save` 原地替换（仓储在版本变化前
    把旧配置与元数据归档到 ``.archive/<显示名>_<UTC时间>/``），写回后用
    快照仓储 ``load`` 复核并追加审计事件。

    - 未确认、预览拒绝、模板快照、来源种类不符、版本/指纹/写前同内容复核
      不通过、候选校验失败：``aborted``（``pre_write``），不归档、不写、
      不审计；
    - 归档复制失败（``ConfigurationBackupError``）：``aborted``（``archive``），
      旧快照保持可加载且不变；
    - 提交或暂存写入的其他 ``OSError``：``failed``（``write``），仓储恢复
      上一代旧快照，已生成归档保留，不审计；
    - 写回成功但写后核对不通过：``partial_success``（``post_write_validation``），
      新快照可加载、归档保留、结果携带安全文案的校验问题，不回滚；
    - 写回成功但审计端口记录失败：``partial_success``（``audit``），新快照
      可加载且归档保留，不回滚；
    - 已是 1.2 或重复执行：``aborted``（``pre_write``），不重复归档/写入/审计。
    """
    if not isinstance(preview, ConfigurationMigrationPreview):
        raise TypeError("preview 必须是 ConfigurationMigrationPreview")
    if not isinstance(snapshot, ConfigurationSnapshot):
        raise TypeError("snapshot 必须是 ConfigurationSnapshot")
    if confirmed is not True:
        return _aborted(
            _reason(
                "migration.not_confirmed",
                "未获得用户显式确认，未执行配置迁移",
            )
        )
    if preview.source_kind is not ConfigurationMigrationSourceKind.SNAPSHOT:
        return _aborted(
            _reason(
                "migration.source_kind",
                "命名快照迁移只接受 snapshot 来源的预览",
            )
        )
    if snapshot.is_template or snapshot.metadata_path is None:
        return _aborted(
            _reason(
                "migration.template_snapshot",
                "内置模板快照不支持原地升级，未执行配置迁移",
            )
        )
    if preview.outcome is ConfigurationMigrationOutcome.NOT_REQUIRED:
        return _aborted(
            _reason(
                "migration.not_required",
                "当前配置已是 1.2，不需要迁移",
            )
        )
    if preview.outcome is not ConfigurationMigrationOutcome.UPGRADE_AVAILABLE:
        return _aborted(
            _reason(
                "migration.preview_rejected",
                "迁移预览未通过，未执行配置迁移",
            )
        )

    try:
        current = snapshot_repository.load(snapshot.configuration_path)
    except _LOAD_FAILURES:
        return _aborted(
            _reason(
                "migration.source_unreadable",
                "无法读取当前命名快照，未执行配置迁移",
            )
        )
    if not isinstance(current, Mapping):
        return _aborted(
            _reason(
                "migration.source_unreadable",
                "当前命名快照不是 JSON 对象，未执行配置迁移",
            )
        )
    classification = classify_configuration_version(current)
    if classification.status is ConfigurationVersionStatus.CURRENT:
        return _aborted(
            _reason(
                "migration.not_required",
                "当前配置已是 1.2，不需要迁移",
            )
        )
    if (
        classification.status is not ConfigurationVersionStatus.UPGRADABLE
        or configuration_document_fingerprint(current)
        != preview.source_fingerprint
    ):
        return _aborted(
            _reason(
                "migration.source_changed",
                "当前命名快照与迁移预览不一致或已不是 1.1，未执行配置迁移",
            )
        )
    baseline = _clone_document_value(current)

    candidate, candidate_abort = _prepare_candidate(
        current,
        confirm_power_reference=confirm_power_reference is True,
        driver_max_input_power=driver_max_input_power,
    )
    if candidate_abort is not None:
        return candidate_abort

    try:
        refreshed = snapshot_repository.load(snapshot.configuration_path)
    except _LOAD_FAILURES:
        return _aborted(
            _reason(
                "migration.source_changed",
                "写前复核无法读取当前命名快照，未执行配置迁移",
            )
        )
    if not isinstance(refreshed, Mapping):
        return _aborted(
            _reason(
                "migration.source_changed",
                "写前复核的当前命名快照不是 JSON 对象，未执行配置迁移",
            )
        )
    refreshed_classification = classify_configuration_version(refreshed)
    if (
        refreshed_classification.status
        is not ConfigurationVersionStatus.UPGRADABLE
        or configuration_document_fingerprint(refreshed)
        != preview.source_fingerprint
        or not _values_deep_equal(refreshed, baseline)
    ):
        return _aborted(
            _reason(
                "migration.source_changed",
                "写前复核发现命名快照已变化，未执行配置迁移",
            )
        )

    moment = datetime.now(timezone.utc)
    archive_reference = (
        f".archive/{snapshot.display_name}_{_archive_timestamp(moment)}"
    )
    try:
        saved = snapshot_repository.save(
            snapshot.display_name,
            candidate,
            rack_slots=snapshot.rack_slots,
            now=moment,
        )
    except ConfigurationBackupError:
        return _aborted(
            _reason(
                "migration.archive_failed",
                "写入前归档原命名快照失败，已中止写入（原快照未改动）",
            ),
            stage=ConfigurationMigrationFailureStage.ARCHIVE,
        )
    except OSError:
        return _failed(
            _reason(
                "migration.write_failed",
                "写回升级后的命名快照失败，原快照与已保留的归档未回滚",
            ),
            stage=ConfigurationMigrationFailureStage.WRITE,
        )

    post_write_issues: List[ConfigurationMigrationIssue] = []
    try:
        written = snapshot_repository.load(saved.configuration_path)
    except _LOAD_FAILURES:
        post_write_issues.append(
            ConfigurationMigrationIssue(
                code="configuration.migration.post_write_validation",
                path="configuration",
                message=_SAFE_ISSUE_FALLBACK,
            )
        )
    else:
        if not isinstance(written, Mapping):
            post_write_issues.append(
                ConfigurationMigrationIssue(
                    code="configuration.migration.post_write_validation",
                    path="configuration",
                    message=_SAFE_ISSUE_FALLBACK,
                )
            )
        else:
            if (
                classify_configuration_version(written).status
                is not ConfigurationVersionStatus.CURRENT
            ):
                post_write_issues.append(
                    ConfigurationMigrationIssue(
                        code="configuration.migration.post_write_validation",
                        path="schema_version",
                        message=_SAFE_ISSUE_FALLBACK,
                    )
                )
            post_write_issues.extend(
                _safe_issue(issue)
                for issue in _collect_validation_issues(written)
                if issue.severity == "error"
            )

    if post_write_issues:
        result = ConfigurationMigrationResult(
            status=ConfigurationMigrationResultStatus.PARTIAL_SUCCESS,
            failure_stage=(
                ConfigurationMigrationFailureStage.POST_WRITE_VALIDATION
            ),
            failure_reason=_reason(
                "migration.post_write_validation",
                "升级已写入，但写后校验未通过，归档已保留",
            ),
            validation_issues=tuple(post_write_issues),
        )
    else:
        result = ConfigurationMigrationResult(
            status=ConfigurationMigrationResultStatus.SUCCEEDED
        )

    try:
        event = ConfigurationMigrationAuditEvent(
            created_at=_utc_now_text(),
            source=ConfigurationMigrationAuditSource.NAMED_SNAPSHOT,
            target=snapshot.display_name,
            source_version=baseline.get("schema_version", "1.1"),
            target_version=SUPPORTED_SCHEMA_VERSION,
            confirmation=_build_confirmation_summary(
                baseline, candidate, driver_max_input_power
            ),
            result=result,
            archive_reference=archive_reference,
        )
        audit_port.record_event(event)
    except _AUDIT_FAILURES:
        if (
            result.status is ConfigurationMigrationResultStatus.PARTIAL_SUCCESS
            and result.failure_stage
            is ConfigurationMigrationFailureStage.POST_WRITE_VALIDATION
        ):
            return ConfigurationMigrationResult(
                status=ConfigurationMigrationResultStatus.PARTIAL_SUCCESS,
                failure_stage=(
                    ConfigurationMigrationFailureStage.POST_WRITE_VALIDATION
                ),
                failure_reason=_reason(
                    "migration.post_write_validation",
                    "升级已写入，但写后校验未通过且审计记录写入失败，归档已保留",
                ),
                validation_issues=result.validation_issues,
            )
        return ConfigurationMigrationResult(
            status=ConfigurationMigrationResultStatus.PARTIAL_SUCCESS,
            failure_stage=ConfigurationMigrationFailureStage.AUDIT,
            failure_reason=_reason(
                "migration.audit_failed",
                "升级已写入，但审计记录写入失败，归档已保留",
            ),
            validation_issues=result.validation_issues,
        )
    return result


__all__ = [
    "configuration_document_fingerprint",
    "execute_named_snapshot_configuration_migration",
    "execute_root_configuration_migration",
    "preview_configuration_migration",
]
