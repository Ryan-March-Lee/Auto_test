"""按阶段任务隔离的发布意图持久化、R1–R5 恢复与 W1–W7 跨存储对账（S4.1）。

冻结职责边界：

- 本模块只维护目标 ``stage_task_id`` 的发布意图元数据（``pending``/``unresolved``/
  ``registered``），不直接写 ``stage_tasks``/``delivery_states``。
- 所有 ``TaskDeliveryStatus``（含 ``delivery_reason``）更新只经 ``store``
  （``SqliteResumeStore``）的 ``transition_delivery_status`` 按 S1.1 冻结转换表执行。
- 正式正文/暂存/原子提升通过 ``stage_result_repository``（仓储端口及其实现的暂存原语）
  完成；manifest 引用/产物记录只通过 ``stage_recorder`` / 运行仓储所有者接口更新。
- 本模块不直接打开 SQLite、不导入 ``infrastructure``、不触碰同运行其它阶段任务。
- R1–R5 与 W1–W7 在本模块唯一冻结；S4.2/S5.1 只组合调用本模块与共享
  ``formal_result_builder.build_formal_result``，不复制分支或序列化规则。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any
from uuid import uuid4

from application.dto.resume import DeliveryTransitionRequest
from application.errors import ConfigurationError
from application.ports.resume_store import ResumeStoreCorruptionError, ResumeStoreError
from application.ports.stage_result_repository import (
    MeasurementStage,
    StageResultError,
    StageResultReference,
    coerce_measurement_stage,
)
from application.resume.formal_eligibility import check_formal_eligibility
from application.resume.formal_result_builder import (
    FormalResultBuildError,
    FormalResultPlan,
    SourceRoundSelectionError,
    build_formal_result,
    canonical_json_bytes,
    compute_measurement_id,
    result_path_for,
    sha256_hex,
    staging_path_for,
)
from application.run_stages import (
    default_stage_result_path,
    read_stage_result_reference,
)
from domain.resume.models import (
    DELIVERY_CONFLICT_HANDLING_STEP,
    DELIVERY_CONFLICT_REASON,
    TASK_DELIVERY_STATUS_VALUES,
    DeliveryFacts,
    TaskDeliveryStatus,
    parse_stage_task_id,
)
from domain.run.models import (
    AMPLIFIER_RESULT_PATH,
    ArtifactKind,
    ArtifactRecord,
    ArtifactStatus,
    StageStatus,
)


DETECTION_ENTRY = "application.resume.formal_publish_intent"
LEDGER_OWNER = "主控/人工核对（显式 retry 或 repair）"

#: 快照读取/解析失败属于墓碑/已删或 schema 版本/写门禁拒绝时，必须保留拒绝语义，
#: 不得吞掉或改写为业务 ``unresolved``。
_NON_REBUILDABLE_REFUSAL_CODES = frozenset(
    {
        "stage_task_retired",
        "stage_task_not_found",
        "stage_task_id_retired",
        "version_unsupported",
        "schema_version_unsupported",
        "schema_version_missing",
        "schema_tables_missing",
    }
)

PRECOMPUTED_INTENT_FIELDS: tuple[str, ...] = (
    "measurement_id",
    "result_path",
    "staging_path",
    "planned_sha256",
    "size_bytes",
    "source_rounds",
    "source_rounds_digest",
    "points_digest",
)

#: 测试/子进程崩溃故障注入钩子（可选）：``(phase: str, context: Mapping[str, Any]) -> None``。
PublishHook = Callable[[str, Mapping[str, Any]], None]


class FormalPublishError(ConfigurationError):
    """首次发布、R1–R5 或 W1–W7 被资格门/冲突阻断的非成功错误（``ValueError`` 子类）。"""

    def __init__(self, message: str, *, reason_code: str = "formal_publish_rejected") -> None:
        self.reason_code = str(reason_code)
        super().__init__(message)


class PublishIntentConflictError(FormalPublishError):
    """发布意图与持久事实/正式文件/manifest 冲突，已持久 ``unresolved``。"""


@dataclass(frozen=True)
class RecoveryDecision:
    """R1–R5 唯一纯分类结果。"""

    rule: str  # R1 / R2 / R3 / R4 / R5
    action: str
    reason: str | None = None
    ledger_required: bool = False


@dataclass(frozen=True)
class RecoveryOutcome:
    """R1–R5 执行结果（非成功时 ``success=False``，``ledger_entries`` 已给出登记事实）。"""

    stage_task_id: str
    success: bool
    rule: str
    reason: str | None = None
    intent: Mapping[str, Any] | None = None
    reference: StageResultReference | None = None
    plan: FormalResultPlan | None = None
    manifest_registered_now: bool = False
    removed_staging: tuple[str, ...] = ()
    retained_staging: tuple[str, ...] = ()
    ledger_entries: tuple[Mapping[str, Any], ...] = ()


@dataclass(frozen=True)
class ReconciliationFacts:
    """W1–W7 纯分类器所需的**目标阶段**事实快照（全部来自持久读取/文件校验）。"""

    stage_task_id: str
    delivery_status: str
    presence_exists: bool = True
    presence_retired: bool = False
    intent_present: bool = False
    intent_status: str | None = None
    intent_metadata_valid: bool = True
    fixed_metadata_valid: bool = True
    manifest_has_result: bool = False
    manifest_registered: bool = False  # manifest result 已登记且 identity/digest 匹配 intent
    manifest_result_conflict: bool = False  # manifest 有 result 但 identity/digest 与 intent 冲突
    csv_status: str | None = None
    report_status: str | None = None
    completed_files_verified: bool = False
    extra_artifact_facts: bool = False  # 目标阶段已存在交付阶段产物/其它归属 artifact 事实
    unrebuildable_reason: str | None = None  # 目标库快照读取/冻结校验失败导致的 R5 不可重建原因

    @property
    def all_completed(self) -> bool:
        return self.csv_status == "completed" and self.report_status == "completed"

    @property
    def has_failed_artifact(self) -> bool:
        return self.csv_status == "failed" or self.report_status == "failed"

    @property
    def has_pending_artifact(self) -> bool:
        return self.csv_status == "pending" or self.report_status == "pending"

    @property
    def any_artifact_record(self) -> bool:
        return self.csv_status is not None or self.report_status is not None

    @property
    def artifact_records_complete(self) -> bool:
        return self.csv_status is not None and self.report_status is not None

    @property
    def has_completed_artifact(self) -> bool:
        return self.csv_status == "completed" or self.report_status == "completed"

    @property
    def completed_artifacts_ok(self) -> bool:
        """W2 前置：无 completed 项时允许；一旦存在 completed 项其文件/摘要必须核对通过。"""
        return (not self.has_completed_artifact) or self.completed_files_verified

    @property
    def unknown_artifact_status(self) -> bool:
        allowed = {"pending", "completed", "failed", "not_applicable", None}
        return self.csv_status not in allowed or self.report_status not in allowed


@dataclass(frozen=True)
class ReconciliationDecision:
    """W1–W7 互斥分类结果。

    ``window`` 为命中的主窗口（``W1``–``W5``、``W7``、``"CONTINUE_R"`` 或 ``"CONSISTENT"``）；
    ``w6_applied`` 仅在主窗口属于 ``W1``–``W5`` 且满足 W6 回写条件时为真，``windows``
    按冻结核对顺序列出（如 ``("W3", "W6")``），与 ``"W7"`` 严格互斥。
    """

    window: str
    target_status: str | None = None
    reason: str | None = None
    w6_applied: bool = False
    ledger_required: bool = False
    action: str = ""

    @property
    def windows(self) -> tuple[str, ...]:
        if self.window in ("W1", "W2", "W3", "W4", "W5"):
            return (self.window, "W6") if self.w6_applied else (self.window,)
        return (self.window,) if self.window not in ("CONSISTENT", "NOT_PUBLISHING") else ()


@dataclass(frozen=True)
class ReconciliationOutcome:
    stage_task_id: str
    success: bool
    decision: ReconciliationDecision
    delivery_status: str
    intent: Mapping[str, Any] | None = None
    manifest_initialized: bool = False
    ledger_entries: tuple[Mapping[str, Any], ...] = ()

    @property
    def window(self) -> str:
        return self.decision.window

    @property
    def windows(self) -> tuple[str, ...]:
        return self.decision.windows

    @property
    def reason(self) -> str | None:
        return self.decision.reason


def _now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _make_ledger_entry(
    stage_task_id: str,
    reason: str,
    *,
    handling_step: str = DELIVERY_CONFLICT_HANDLING_STEP,
    detection_entry: str = DETECTION_ENTRY,
    detail: str = "",
) -> dict[str, Any]:
    return {
        "stage_task_id": stage_task_id,
        "reason": reason,
        "detection_entry": detection_entry,
        "handling_step": handling_step,
        "responsible": LEDGER_OWNER,
        "detail": detail,
        "ledger_required": True,
    }


def _emit_ledger(
    ledger_sink: Callable[[Mapping[str, Any]], Any] | None,
    entries: list[Mapping[str, Any]],
) -> None:
    if ledger_sink is not None:
        for entry in entries:
            ledger_sink(entry)


def _invoke_hook(hook: PublishHook | None, phase: str, **context: Any) -> None:
    if hook is not None:
        hook(phase, context)


# ---------------------------------------------------------------------------
# 墓碑/已删身份防护与快照辅助（只读）
# ---------------------------------------------------------------------------


def _read_presence(store: Any, stage_task_id: str) -> Mapping[str, Any]:
    reader = getattr(store, "read_stage_task_presence", None)
    if callable(reader):
        return reader(stage_task_id)
    try:
        summary = store.read_summary(stage_task_id)
    except ResumeStoreError as error:
        code = getattr(error, "reason_code", None) or ""
        if code in ("stage_task_not_found", "stage_task_retired", "stage_task_id_retired"):
            return {"exists": False, "retired": code != "stage_task_not_found"}
        raise
    return {
        "exists": True,
        "retired": False,
        "delivery_status": summary.delivery_status.value,
    }


def _is_retired_or_missing(presence: Mapping[str, Any]) -> bool:
    return not bool(presence.get("exists")) or bool(presence.get("retired"))


def _is_refusal_error(error: BaseException) -> bool:
    """是否为必须保留原样拒绝语义的墓碑/已删/schema 版本门禁异常。"""
    code = str(getattr(error, "reason_code", None) or "").strip()
    if code in _NON_REBUILDABLE_REFUSAL_CODES:
        return True
    text = str(error)
    return "version_unsupported" in text or "schema_version_missing" in text


def _is_store_integrity_refusal(error: BaseException) -> bool:
    """是否为物理 SQLite CHECK/quick_check 完整性拒写（B6 只读保护：不得绕过或写库）。"""
    if not isinstance(error, ResumeStoreCorruptionError):
        return False
    code = str(getattr(error, "reason_code", None) or "").strip()
    if code in _NON_REBUILDABLE_REFUSAL_CODES:
        return False
    return code == "store_corrupt" and "结构校验失败" in str(error)


_STORE_QUICK_CHECK_FAILED_REASON = "store_quick_check_failed"


def _raw_delivery_status_safe(store: Any, stage_task_id: str) -> str | None:
    """只读原样读取目标 ``delivery_status``（不转枚举；读不到时返回 ``None``）。"""
    reader = getattr(store, "read_stage_task_presence", None)
    if callable(reader):
        try:
            info = reader(stage_task_id)
            value = info.get("delivery_status")
            return None if value is None else str(value)
        except (ResumeStoreError, ValueError, TypeError):
            return None
    return None


def _preflight_integrity_guard(
    store: Any, stage_task_id: str
) -> tuple[str, str, str] | None:
    """所有发布/恢复/对账入口最前的只读完整性预检（不修改库、文件或 manifest）。

    返回 ``(reason, detail, delivery_status_raw)`` 表示必须走统一只读保护出口；
    返回 ``None`` 表示物理 ``PRAGMA quick_check`` 通过且目标 ``delivery_status`` 属于六值合法枚举
    （目标不存在/墓碑时返回 ``None``，交由既有墓碑拒绝分支处理）。
    schema 版本门禁拒绝（``version_unsupported`` 等）原样重抛，绝不吞成 ``unresolved`` 或台账。
    """
    reader = getattr(store, "preflight_publish_integrity", None)
    if callable(reader):
        try:
            info = reader(stage_task_id)
        except ResumeStoreError as error:
            if _is_refusal_error(error):
                raise
            if _is_store_integrity_refusal(error):
                raw_status = _raw_delivery_status_safe(store, stage_task_id)
                invalid_status = (
                    raw_status is not None
                    and raw_status not in TASK_DELIVERY_STATUS_VALUES
                )
                reason = (
                    DELIVERY_CONFLICT_REASON
                    if invalid_status
                    else _STORE_QUICK_CHECK_FAILED_REASON
                )
                return (
                    reason,
                    f"物理完整性 quick_check 预检失败，只读零写拒绝: {error}",
                    raw_status or "UNKNOWN",
                )
            raise
        raw_status = info.get("delivery_status")
        raw_text = "UNKNOWN" if raw_status is None else str(raw_status)
        invalid_delivery = (
            info.get("exists")
            and not info.get("retired")
            and raw_text not in TASK_DELIVERY_STATUS_VALUES
        )
        if invalid_delivery or not info.get("quick_check_ok", True):
            messages = "; ".join(str(m) for m in info.get("quick_check_messages", ()))
            detail = (
                f"目标交付状态非法且/或物理完整性预检未通过: delivery_status={raw_text}; "
                f"quick_check={info.get('quick_check_messages')} {messages}"
            )
            return (
                DELIVERY_CONFLICT_REASON if invalid_delivery else _STORE_QUICK_CHECK_FAILED_REASON,
                detail,
                raw_text,
            )
        return None
    # 最小内存端口替身（无物理 SQLite）：只读核对 delivery_status 枚举合法性。
    raw_status = _raw_delivery_status_safe(store, stage_task_id)
    if raw_status is not None and raw_status not in TASK_DELIVERY_STATUS_VALUES:
        return DELIVERY_CONFLICT_REASON, f"目标交付状态非法: {raw_status}", raw_status
    return None


def _safe_persist_unresolved_with_guard(
    store: Any,
    stage_task_id: str,
    *,
    reason: str,
    operation_id: str | None = None,
) -> Mapping[str, Any] | None:
    """R5/冲突落 unresolved 的安全包装：物理完整性拒写时不抛无台账裸异常，返回 ``None``。

    调用方在返回 ``None`` 后必须走各自的非成功 + 台账出口（绝不继续写文件/manifest/状态）。
    """
    try:
        return _safe_persist_unresolved(
            store,
            stage_task_id,
            reason=reason,
            operation_id=operation_id,
            precomputed_intent=None,
        )
    except ResumeStoreError as persist_error:
        if _is_store_integrity_refusal(persist_error):
            return None
        raise


def _rebuild_failure_reason(error: BaseException) -> str:
    code = str(getattr(error, "reason_code", None) or "").strip()
    if code:
        return code
    if isinstance(error, (FormalResultBuildError, SourceRoundSelectionError)):
        return "publish_rebuild_failed"
    return "task_store_unrebuildable"


def _safe_persist_unresolved(
    store: Any,
    stage_task_id: str,
    *,
    reason: str,
    operation_id: str | None = None,
    precomputed_intent: Mapping[str, Any] | None = None,
) -> Mapping[str, Any] | None:
    """持久 ``unresolved``；若任务已删除/墓碑存在则绝不复活，返回 ``None``。

    目标 intent 行已存在于库内时，只更新该行 ``status='unresolved'`` 与非空 ``reason``，
    **保留八列预计算值原值**，绝不把固定元数据/公式不匹配的候选 ``precomputed_intent``
    传入阻断式存储校验而导致自我击败抛错。仅当库内确无目标行且允许新建时，才插入
    八列全 NULL（或真实已验证 builder 预计算值）的 ``unresolved`` 行。
    """
    try:
        if hasattr(store, "mark_publish_intent_conflict_unresolved"):
            op_hint = operation_id
            if op_hint is None and precomputed_intent is not None:
                raw_op = precomputed_intent.get("operation_id")
                op_hint = str(raw_op) if raw_op else None
            marked = store.mark_publish_intent_conflict_unresolved(
                stage_task_id, reason=reason, operation_id=op_hint
            )
            if marked is not None:
                return marked
            # 库内尚无任何目标 intent 行：仅在不带候选 precomputed_intent（全 NULL 分支）
            # 时经公开原语补一条八列全 NULL unresolved；不带 precomputed_intent 时不伪造八列。
            if precomputed_intent is None:
                return store.record_unresolved_publish_intent(
                    stage_task_id,
                    reason=reason,
                    operation_id=operation_id,
                    precomputed_intent=None,
                )
            return None
        if operation_id is not None and precomputed_intent is None:
            store.mark_publish_intent(
                stage_task_id, operation_id, status="unresolved", reason=reason
            )
        elif precomputed_intent is not None:
            row = dict(precomputed_intent)
            row["status"] = "unresolved"
            row["reason"] = reason
            row["updated_at"] = _now_utc()
            store.create_publish_intent(row)
        return None
    except ResumeStoreError as error:
        code = getattr(error, "reason_code", None)
        if code in ("stage_task_retired", "stage_task_not_found", "stage_task_id_retired"):
            return None
        raise


# ---------------------------------------------------------------------------
# R1–R5：唯一分类表与执行实现
# ---------------------------------------------------------------------------


def _intent_fixed_metadata_matches_task(
    intent: Mapping[str, Any], task: Mapping[str, Any]
) -> bool:
    expected = {
        "stage_task_id": task.get("stage_task_id"),
        "run_id": task.get("run_id"),
        "stage": task.get("stage"),
        "measurement_type": task.get("measurement_type"),
        "created_at": task.get("created_at"),
        "schema_version": task.get("formal_result_schema_version"),
        "formal_status": task.get("formal_result_status"),
    }
    for key, value in expected.items():
        if intent.get(key) != value or not isinstance(value, str) or not value:
            return False
    if intent.get("stage_task_id") != f"{task.get('run_id')}:{task.get('stage')}":
        return False
    return True


def _intent_formulas_valid(intent: Mapping[str, Any]) -> bool:
    try:
        stage = str(intent["stage"])
        stage_task_id = str(intent["stage_task_id"])
        measurement_id = intent["measurement_id"]
        operation_id = intent["operation_id"]
        if not isinstance(measurement_id, str) or not measurement_id:
            return False
        if intent["result_path"] != result_path_for(stage, measurement_id):
            return False
        if intent["staging_path"] != staging_path_for(stage, measurement_id, str(operation_id)):
            return False
        import json

        source_rounds = json.loads(str(intent["source_rounds"]))
        if canonical_json_bytes(source_rounds).decode("utf-8") != str(intent["source_rounds"]):
            return False
        if sha256_hex(canonical_json_bytes(source_rounds)) != intent["source_rounds_digest"]:
            return False
        expected_id = compute_measurement_id(
            stage_task_id,
            stage,
            str(intent["source_rounds_digest"]),
            str(intent["points_digest"]),
        )
        return measurement_id == expected_id
    except (KeyError, TypeError, ValueError):
        return False


def _body_digest_matches(body: bytes | None, intent: Mapping[str, Any]) -> bool:
    if body is None:
        return False
    return (
        len(body) == intent.get("size_bytes")
        and sha256_hex(body) == intent.get("planned_sha256")
    )


def _formal_body_identity_matches(body: bytes, intent: Mapping[str, Any]) -> bool:
    from application.dto.measurement_results import (
        measurement_result_from_document,
        require_measurement_identity,
    )

    try:
        import json

        document = json.loads(body.decode("utf-8"))
        if not isinstance(document, Mapping):
            return False
        dto = measurement_result_from_document(document)
        require_measurement_identity(dto)
        require_id = getattr(dto, "measurement_id", None)
        return (
            require_id == intent["measurement_id"]
            and dto.run_id == intent["run_id"]
            and dto.measurement_type.value == intent["measurement_type"]
            and dto.status.value == intent["formal_status"]
            and dto.created_at == intent["created_at"]
            and document.get("schema_version", intent["schema_version"]) == intent["schema_version"]
        )
    except (UnicodeDecodeError, TypeError, ValueError, KeyError):
        return False


def classify_recovery_branch(
    *,
    intent: Mapping[str, Any] | None,
    task: Mapping[str, Any] | None,
    presence_exists: bool,
    presence_retired: bool,
    result_bytes: bytes | None,
    staging_bytes: bytes | None,
    staging_ownership_known: bool = True,
) -> RecoveryDecision:
    """唯一冻结 R1–R5 分类（按目标 ``stage_task_id`` 与单条 ``intent`` 独立判定）。

    优先级：身份/墓碑/固定元数据/路径公式前置守卫 → R5；随后目标存在性分流：
    目标存在且匹配→R1、目标存在不匹配→R5；目标不存在时暂存匹配→R2、暂存损坏但归属
    当前 intent→R4、暂存归属不明→R5、目标与暂存均不存在→R3。
    """
    if intent is None:
        return RecoveryDecision("R5", "unresolved", "publish_intent_missing", True)
    if intent.get("status") == "unresolved":
        return RecoveryDecision(
            "R5",
            "keep_unresolved",
            str(intent.get("reason") or "publish_intent_unresolved"),
            True,
        )
    if presence_retired or not presence_exists:
        return RecoveryDecision("R5", "refuse_retired", "stage_task_retired", True)
    if task is None or not _intent_fixed_metadata_matches_task(intent, task):
        return RecoveryDecision("R5", "unresolved", "fixed_metadata_conflict", True)
    if not _intent_formulas_valid(intent):
        return RecoveryDecision("R5", "unresolved", "publish_intent_path_conflict", True)

    if result_bytes is not None:
        if _body_digest_matches(result_bytes, intent) and _formal_body_identity_matches(
            result_bytes, intent
        ):
            return RecoveryDecision("R1", "register_only")
        return RecoveryDecision("R5", "unresolved", "publish_file_conflict", True)

    if staging_bytes is not None:
        if _body_digest_matches(staging_bytes, intent):
            return RecoveryDecision("R2", "promote_and_register")
        if staging_ownership_known:
            return RecoveryDecision("R4", "clean_owned_and_rebuild")
        return RecoveryDecision("R5", "unresolved", "staging_ownership_unknown", True)

    return RecoveryDecision("R3", "rebuild_and_register")


def _staging_ownership(repository: Any, stage: MeasurementStage, intent: Mapping[str, Any]) -> tuple[bool, list[str], list[str]]:
    """返回 ``(本 intent staging_path 归属是否已知, 可清理的归属残留, 保留的其它残留)``。"""
    staging_path = str(intent["staging_path"])
    measurement_id = str(intent["measurement_id"])
    operation_id = str(intent["operation_id"])
    expected_filename = f"{measurement_id}.{operation_id}.tmp.json"
    owned = [staging_path]
    retained: list[str] = []
    lister = getattr(repository, "list_staging_residuals", None)
    if not callable(lister):
        return True, owned, retained
    try:
        residuals = lister(stage)
    except (OSError, StageResultError):
        return True, owned, retained
    prefix = f"test_results/{stage.value}/.resume_staging/"
    for rel in residuals:
        if rel == staging_path:
            continue
        filename = rel[len(prefix):] if rel.startswith(prefix) else rel
        if filename.startswith(f"{measurement_id}.{operation_id}."):
            # 同 stage_task_id（路径前缀）+ measurement_id + operation_id 归属
            if filename == expected_filename or filename.startswith(f"{measurement_id}.{operation_id}."):
                if rel not in owned:
                    owned.append(rel)
                continue
        retained.append(rel)
    return True, owned, sorted(retained)


def _repository_file_api_available(repository: Any) -> bool:
    return all(
        callable(getattr(repository, name, None))
        for name in (
            "read_intent_file_bytes",
            "write_intent_staging",
            "promote_intent_staging",
            "remove_intent_staging",
        )
    )


def _make_reference(
    repository: Any, stage: MeasurementStage, intent: Mapping[str, Any]
) -> StageResultReference:
    result_rel = str(intent["result_path"])
    resolver = getattr(repository, "resolve_intent_result_path", None)
    target_abs = resolver(stage, result_rel) if callable(resolver) else Path(result_rel)
    return StageResultReference(
        stage=stage,
        measurement_id=str(intent["measurement_id"]),
        path=target_abs,
        sha256=str(intent["planned_sha256"]),
        size_bytes=int(intent["size_bytes"]),
    )


def _manifest_stage_record(manifest: Any, stage_value: str) -> Any | None:
    try:
        return manifest.stage(stage_value)
    except (KeyError, ValueError, TypeError):
        return None


def _manifest_result_state(
    stage_recorder: Any,
    run_id: str,
    stage: MeasurementStage,
    intent: Mapping[str, Any] | None,
    stage_result_repository: Any = None,
) -> tuple[bool, bool, Any | None, str | None]:
    """返回 ``(has_result, registered_and_matches, manifest, conflict_reason)``。"""
    repo = getattr(stage_recorder, "repository", None)
    manifest = None
    if callable(getattr(stage_recorder, "manifest", None)):
        try:
            manifest = stage_recorder.manifest()
        except (OSError, ValueError, KeyError):
            return False, False, None, None
    elif repo is not None and callable(getattr(repo, "load_manifest", None)):
        try:
            manifest = repo.load_manifest(run_id)
        except (OSError, ValueError, KeyError):
            return False, False, None, None
    if manifest is None or not callable(getattr(manifest, "stage", None)):
        return False, False, None, None
    record = _manifest_stage_record(manifest, stage.value)
    if record is None:
        return False, False, manifest, None
    record_result = getattr(record, "result", None)
    record_status = getattr(record, "status", None)
    has_result = record_result is not None or record_status is StageStatus.COMPLETED
    if record_result is None or record_status is not StageStatus.COMPLETED:
        return has_result, False, manifest, None

    pointer_doc = None
    if repo is not None and callable(getattr(repo, "read_run_json", None)):
        try:
            pointer_doc = repo.read_run_json(run_id, record_result)
        except (OSError, ValueError, TypeError):
            return True, False, manifest, "manifest_pointer_unreadable"
    else:
        return True, False, manifest, None
    try:
        pointer = read_stage_result_reference(pointer_doc)
    except (TypeError, ValueError):
        pointer = None
    expected_mid = intent.get("measurement_id") if isinstance(intent, Mapping) else None
    if pointer is None:
        # 非标准引用指针文档（旧运行目录正文文档或摘要字典）：绝不能只信 measurement_id/status
        # 字符串，必须实际核验权威阶段正文文件存在、DTO identity/run/type 与 intent 一致，
        # 且真实字节摘要/大小等于 intent 的 planned_sha256/size_bytes。
        if intent is None or expected_mid is None or not isinstance(pointer_doc, Mapping):
            return True, False, manifest, "manifest_nonpointer_unverifiable"
        if pointer_doc.get("status") != "completed":
            return True, False, manifest, "manifest_nonpointer_not_completed"
        if (
            pointer_doc.get("measurement_id") is not None
            and pointer_doc.get("measurement_id") != expected_mid
        ):
            return True, False, manifest, "manifest_identity_conflict"
        if (
            pointer_doc.get("run_id") is not None
            and pointer_doc.get("run_id") != intent.get("run_id")
        ):
            return True, False, manifest, "manifest_identity_conflict"
        if (
            pointer_doc.get("measurement_type") is not None
            and pointer_doc.get("measurement_type") != intent.get("measurement_type")
        ):
            return True, False, manifest, "manifest_identity_conflict"
        if not repository_reference_from_intent_available(stage_result_repository):
            return True, False, manifest, "manifest_formal_file_unverified"
        rel_result = intent.get("result_path") or (
            f"test_results/{stage.value}/{expected_mid}.json"
        )
        try:
            abs_result = _resolve_intent_result_abs_path(
                stage_result_repository, stage, str(rel_result)
            )
            loaded = stage_result_repository.load(stage, abs_result)
        except (StageResultError, OSError, ValueError, TypeError):
            return True, False, manifest, "manifest_formal_file_missing"
        result_dto = loaded.result
        if (
            loaded.measurement_id != expected_mid
            or getattr(result_dto, "measurement_id", None) != expected_mid
            or result_dto.run_id != intent.get("run_id")
            or result_dto.measurement_type.value != intent.get("measurement_type")
            or result_dto.status.value != "completed"
        ):
            return True, False, manifest, "manifest_formal_file_identity_mismatch"
        if (
            loaded.sha256 != intent.get("planned_sha256")
            or loaded.size_bytes != intent.get("size_bytes")
        ):
            return True, False, manifest, "manifest_formal_file_digest_mismatch"
        # 若非指针文档本身携带完整正文字段，也须能按正式 DTO 解析且身份与摘要一致。
        try:
            from application.dto.measurement_results import (
                measurement_result_from_document,
            )

            pointer_dto = measurement_result_from_document(pointer_doc)
        except (TypeError, ValueError, KeyError):
            pointer_dto = None
        if pointer_dto is not None and (
            pointer_dto.measurement_id != expected_mid
            or pointer_dto.run_id != intent.get("run_id")
            or pointer_dto.measurement_type.value != intent.get("measurement_type")
        ):
            return True, False, manifest, "manifest_nonpointer_dto_conflict"
        return True, True, manifest, None

    if expected_mid is None:
        return _verify_manifest_formal_ref(
            stage_result_repository, stage, pointer, run_id, None, manifest
        )
    matches = (
        pointer.measurement_id == expected_mid
        and pointer.stage is stage
        and pointer.sha256 == intent.get("planned_sha256")
        and pointer.size_bytes == intent.get("size_bytes")
    )
    if not matches:
        return True, False, manifest, "manifest_identity_conflict"
    # intent 有值时若仓储可用也顺带核验磁盘文件仍与 digest 一致，避免假登记。
    if repository_reference_from_intent_available(stage_result_repository):
        return _verify_manifest_formal_ref(
            stage_result_repository, stage, pointer, run_id, expected_mid, manifest
        )
    return True, True, manifest, None


def repository_reference_from_intent_available(repository: Any) -> bool:
    return repository is not None and callable(getattr(repository, "load", None))


def _resolve_intent_result_abs_path(
    repository: Any, stage: MeasurementStage, rel_result: str
) -> Any:
    """将 intent 相对 ``result_path`` 解析为不依赖进程 CWD 的阶段目录绝对路径。"""
    resolver = getattr(repository, "resolve_intent_result_path", None)
    if callable(resolver):
        return resolver(stage, str(rel_result))
    path = Path(str(rel_result))
    return path if path.is_absolute() else path.resolve()


def _verify_manifest_formal_ref(
    stage_result_repository: Any,
    stage: MeasurementStage,
    reference: Any,
    run_id: str,
    expected_mid: str | None,
    manifest: Any,
) -> tuple[bool, bool, Any | None, str | None]:
    if reference is None or not repository_reference_from_intent_available(stage_result_repository):
        return True, False, manifest, "manifest_formal_file_unverified"
    try:
        if isinstance(reference, StageResultReference):
            loaded = stage_result_repository.load(stage, reference.path)
            if (loaded.sha256, loaded.size_bytes, loaded.measurement_id) != (
                reference.sha256, reference.size_bytes, reference.measurement_id
            ):
                return True, False, manifest, "manifest_formal_file_digest_mismatch"
        else:
            mid = reference.get("measurement_id")
            rel = str(reference.get("path") or f"test_results/{stage.value}/{mid}.json")
            loaded = stage_result_repository.load(
                stage, _resolve_intent_result_abs_path(stage_result_repository, stage, rel)
            )
    except (StageResultError, OSError, ValueError, TypeError):
        if isinstance(reference, Mapping) and expected_mid is None:
            # 旧运行内完整正文：文件不在阶段目录但正文文档自身已是正式结果
            return True, True, manifest, None
        return True, False, manifest, "manifest_formal_file_missing"
    if loaded.result.run_id != run_id or loaded.result.status.value != "completed":
        return True, False, manifest, "manifest_formal_file_identity_mismatch"
    if expected_mid is not None and loaded.measurement_id != expected_mid:
        return True, False, manifest, "manifest_formal_file_identity_mismatch"
    return True, True, manifest, None


def _register_manifest_if_needed(
    stage_recorder: Any,
    run_id: str,
    stage: MeasurementStage,
    intent: Mapping[str, Any],
    reference: StageResultReference,
    *,
    result_path: str | None,
    extra_files: Mapping[str, Any] | None,
    stage_result_repository: Any = None,
) -> tuple[bool, str | None]:
    """幂等补齐目标阶段 manifest result 登记；返回 ``(本次是否写入, 冲突原因)``。"""
    has_result, registered_ok, manifest, conflict = _manifest_result_state(
        stage_recorder, run_id, stage, intent, stage_result_repository
    )
    del manifest
    if conflict is not None:
        return False, conflict
    if registered_ok:
        return False, None
    if has_result:
        return False, "manifest_stage_already_completed_different_result"
    manifest_path = (
        result_path
        or default_stage_result_path(stage.value)
        or (AMPLIFIER_RESULT_PATH if stage.value == "amplifier" else None)
    )
    if manifest_path is None:
        return False, "stage_result_path_missing"
    stage_recorder.complete_with_stage_result(
        stage.value,
        reference,
        result_path=manifest_path,
        extra_files=extra_files,
    )
    return True, None


def _transition_delivery(
    store: Any,
    stage_task_id: str,
    current: TaskDeliveryStatus,
    target: TaskDeliveryStatus,
    facts: DeliveryFacts,
    *,
    delivery_reason: str | None = None,
) -> bool:
    """只经 ``store.transition_delivery_status`` 按冻结表补状态；返回是否被允许写入。

    对携带非空 ``delivery_reason`` 的合法自环（如 W5 ``REPAIRING→REPAIRING`` 持久本次失败
    reason）不短路，必须经 ``store.transition_delivery_status`` 实际持久化。
    """
    persist_reason_self_loop = (
        current is target
        and target is TaskDeliveryStatus.REPAIRING
        and bool(facts.repair_failed)
    )
    if current is target and not persist_reason_self_loop:
        return True
    try:
        decision = store.transition_delivery_status(
            DeliveryTransitionRequest(
                stage_task_id=stage_task_id,
                expected_current=current,
                target=target,
                facts=facts,
                delivery_reason=delivery_reason,
            )
        )
    except ResumeStoreError as error:
        if _is_store_integrity_refusal(error):
            return False
        raise
    return bool(decision.allowed)


def _current_delivery_status(store: Any, stage_task_id: str) -> TaskDeliveryStatus:
    summary = store.read_summary(stage_task_id)
    status = summary.delivery_status
    return status if isinstance(status, TaskDeliveryStatus) else TaskDeliveryStatus(status)


def _promote_or_write_with_fallback(
    repository: Any,
    stage: MeasurementStage,
    intent: Mapping[str, Any],
    body: bytes,
    *,
    use_staging: bool,
    hook: PublishHook | None = None,
) -> StageResultReference:
    """真实仓储走暂存原语；最小测试替身回退到 ``save_canonical_bytes``。"""
    if use_staging:
        if staging_file := getattr(repository, "write_intent_staging", None):
            digest, size = staging_file(stage, str(intent["staging_path"]), body)
            if digest != intent["planned_sha256"] or size != intent["size_bytes"]:
                raise StageResultError("暂存写入后大小或摘要与 intent 不一致")
            _invoke_hook(
                hook,
                "after_staging_written",
                stage_task_id=str(intent["stage_task_id"]),
                operation_id=str(intent["operation_id"]),
            )
        promoted = repository.promote_intent_staging(
            stage,
            str(intent["staging_path"]),
            str(intent["result_path"]),
            expected_measurement_id=str(intent["measurement_id"]),
            expected_sha256=str(intent["planned_sha256"]),
            expected_size_bytes=int(intent["size_bytes"]),
        )
        return promoted
    saver = getattr(repository, "save_canonical_bytes", None)
    if callable(saver):
        return saver(
            stage,
            str(intent["measurement_id"]),
            body,
            operation_id=str(intent["operation_id"]),
        )
    # 仅实现基础 StageResultRepository 端口（save/load）的轻量替身回退：正文仍来自共享 builder
    # 预计算字节解析出的同一 DTO（measurement_id/created_at/数据均与 intent 逐字节同源）。
    port_save = getattr(repository, "save", None)
    if callable(port_save):
        from application.dto.measurement_results import measurement_result_from_document

        dto = measurement_result_from_document(json.loads(body.decode("utf-8")))
        return port_save(stage, dto)
    raise StageResultError("阶段结果仓储不支持正式正文保存")


def _recover_unrebuildable_outcome(
    store: Any,
    stage_task_id: str,
    chosen: Mapping[str, Any] | None,
    error: ResumeStoreError,
    ledger_sink: Callable[[Mapping[str, Any]], Any] | None,
) -> RecoveryOutcome:
    """R5「阶段任务库数据不可重建」：持久 unresolved、台账登记、不改交付状态/文件并返回非成功。"""
    reason = _rebuild_failure_reason(error)
    # NB-1：首次无既有 intent（chosen is None）同样必须持久 unresolved（八列全 NULL +
    # 非空 reason），与 publish/prepare/reconcile 在 R5 不可重建下结果一致；
    # 若因墓碑/已删或物理完整性拒写返回 None，保留非成功 + 台账出口，绝不写正文/状态。
    updated = _safe_persist_unresolved_with_guard(
        store,
        stage_task_id,
        reason=reason,
        operation_id=None if chosen is None else str(chosen["operation_id"]),
    ) or chosen
    entry = _make_ledger_entry(
        stage_task_id,
        reason,
        handling_step="S4.1",
        detail=f"R5 目标阶段库数据不可重建: {error}",
    )
    _emit_ledger(ledger_sink, [entry])
    return RecoveryOutcome(
        stage_task_id=stage_task_id,
        success=False,
        rule="R5",
        reason=reason,
        intent=updated,
        ledger_entries=(entry,),
    )


def recover_publish_intent(
    store: Any,
    repository: Any,
    stage_recorder: Any,
    stage: MeasurementStage | str,
    stage_task_id: str,
    intent: Mapping[str, Any] | None = None,
    *,
    result_path: str | None = None,
    extra_files: Mapping[str, Any] | None = None,
    ledger_sink: Callable[[Mapping[str, Any]], Any] | None = None,
    hook: PublishHook | None = None,
    advance_delivery_status: bool = True,
) -> RecoveryOutcome:
    """按唯一 R1–R5 表恢复目标 ``stage_task_id`` 的单条 intent（不读写兄弟阶段）。"""
    stage_value = coerce_measurement_stage(stage)
    # RB-B6：最前做只读完整性预检（先于任何 store 读取/写调用或文件/manifest 写入）。
    preflight = _preflight_integrity_guard(store, stage_task_id)
    if preflight is not None:
        reason, detail, _raw_status = preflight
        entry = _make_ledger_entry(
            stage_task_id, reason, handling_step="S4.1", detail=detail
        )
        _emit_ledger(ledger_sink, [entry])
        return RecoveryOutcome(
            stage_task_id=stage_task_id,
            success=False,
            rule="R5",
            reason=reason,
            intent=intent,
            ledger_entries=(entry,),
        )
    presence = _read_presence(store, stage_task_id)

    chosen = intent
    if chosen is None:
        intents = store.read_publish_intents(stage_task_id)
        non_unresolved = [row for row in intents if row["status"] != "unresolved"]
        if len(non_unresolved) == 1:
            chosen = non_unresolved[0]
        elif len(non_unresolved) > 1:
            chosen = non_unresolved[0]
            decision = RecoveryDecision("R5", "unresolved", "multiple_publish_intents", True)
            rows = []
            for item in non_unresolved:
                updated = _safe_persist_unresolved_with_guard(
                    store,
                    stage_task_id,
                    reason="multiple_publish_intents",
                    operation_id=str(item["operation_id"]),
                )
                if updated is not None:
                    rows.append(updated)
            entry = _make_ledger_entry(stage_task_id, decision.reason or "multiple_publish_intents")
            _emit_ledger(ledger_sink, [entry])
            latest = _current_delivery_status(store, stage_task_id)
            del latest
            return RecoveryOutcome(
                stage_task_id=stage_task_id,
                success=False,
                rule="R5",
                reason=decision.reason,
                intent=rows[0] if rows else chosen,
                ledger_entries=(entry,),
            )
        elif intents:
            chosen = intents[0]
        else:
            chosen = None

    if _is_retired_or_missing(presence):
        # 墓碑/已删：绝不写正式文件、不写 manifest、不改墓碑、不复活行、不把 intent 改 registered。
        entry = _make_ledger_entry(stage_task_id, "stage_task_retired")
        _emit_ledger(ledger_sink, [entry])
        return RecoveryOutcome(
            stage_task_id=stage_task_id,
            success=False,
            rule="R5",
            reason="stage_task_retired",
            intent=chosen,
            ledger_entries=(entry,),
        )

    try:
        snapshot = store.read_formal_publish_snapshot(stage_task_id)
    except ResumeStoreError as error:
        if _is_refusal_error(error):
            raise
        return _recover_unrebuildable_outcome(
            store, stage_task_id, chosen, error, ledger_sink
        )
    task = snapshot.get("task")
    run_id = str(task["run_id"])

    native_files = _repository_file_api_available(repository)
    result_bytes = (
        repository.read_intent_file_bytes(stage_value, str(chosen["result_path"]), staging=False)
        if native_files and chosen is not None and chosen.get("result_path")
        else None
    )
    staging_bytes = (
        repository.read_intent_file_bytes(stage_value, str(chosen["staging_path"]), staging=True)
        if native_files and chosen is not None and chosen.get("staging_path")
        else None
    )
    ownership_known, owned_paths, retained_paths = (
        _staging_ownership(repository, stage_value, chosen)
        if chosen is not None and chosen.get("staging_path")
        else (True, [], [])
    )
    decision = classify_recovery_branch(
        intent=chosen,
        task=task if isinstance(task, Mapping) else None,
        presence_exists=bool(presence.get("exists")),
        presence_retired=bool(presence.get("retired")),
        result_bytes=result_bytes,
        staging_bytes=staging_bytes,
        staging_ownership_known=ownership_known,
    )
    _invoke_hook(
        hook,
        "r_branch_classified",
        stage_task_id=stage_task_id,
        rule=decision.rule,
        operation_id=chosen.get("operation_id") if chosen else None,
    )

    if decision.rule == "R5":
        reason = decision.reason or "publish_conflict"
        updated = chosen
        if chosen is not None and decision.action != "refuse_retired":
            updated = _safe_persist_unresolved_with_guard(
                store,
                stage_task_id,
                reason=reason,
                operation_id=str(chosen["operation_id"]),
            ) or chosen
        entry = _make_ledger_entry(stage_task_id, reason)
        _emit_ledger(ledger_sink, [entry])
        return RecoveryOutcome(
            stage_task_id=stage_task_id,
            success=False,
            rule="R5",
            reason=reason,
            intent=updated,
            retained_staging=tuple(retained_paths),
            ledger_entries=(entry,),
        )

    assert chosen is not None
    plan: FormalResultPlan | None = None
    removed: list[str] = []

    minimal_already_saved = (
        not native_files
        and not callable(getattr(repository, "save_canonical_bytes", None))
        and chosen.get("status") == "registered"
    )
    if decision.rule == "R1" or minimal_already_saved:
        if minimal_already_saved:
            # 最小端口替身无法读取目标文件：以已落 registered 的 intent 元数据重建同构引用，
            # 不重复调用 save 产生第二份记录。
            reference = StageResultReference(
                stage=stage_value,
                measurement_id=str(chosen["measurement_id"]),
                path=Path(str(chosen["result_path"])),
                sha256=str(chosen["planned_sha256"]),
                size_bytes=int(chosen["size_bytes"]),
            )
        else:
            reference = _make_reference(repository, stage_value, chosen)
    elif decision.rule == "R2":
        if native_files:
            reference = repository.promote_intent_staging(
                stage_value,
                str(chosen["staging_path"]),
                str(chosen["result_path"]),
                expected_measurement_id=str(chosen["measurement_id"]),
                expected_sha256=str(chosen["planned_sha256"]),
                expected_size_bytes=int(chosen["size_bytes"]),
            )
        else:
            reference = _promote_or_write_with_fallback(
                repository, stage_value, chosen, staging_bytes or b"", use_staging=False
            )
    else:  # R3 或 R4
        if decision.rule == "R4" and native_files:
            for owned in owned_paths:
                if repository.remove_intent_staging(stage_value, owned):
                    removed.append(owned)
            _invoke_hook(
                hook, "after_owned_staging_cleaned", stage_task_id=stage_task_id, rule="R4"
            )
        try:
            rebuilt = build_formal_result(snapshot)
        except (FormalResultBuildError, SourceRoundSelectionError) as error:
            reason = error.reason_code or "publish_rebuild_failed"
            updated = _safe_persist_unresolved_with_guard(
                store, stage_task_id, reason=reason, operation_id=str(chosen["operation_id"])
            ) or chosen
            entry = _make_ledger_entry(stage_task_id, reason, handling_step="S4.1")
            _emit_ledger(ledger_sink, [entry])
            return RecoveryOutcome(
                stage_task_id=stage_task_id,
                success=False,
                rule="R5",
                reason=reason,
                intent=updated,
                ledger_entries=(entry,),
            )
        except ResumeStoreError as error:
            if _is_refusal_error(error):
                raise
            return _recover_unrebuildable_outcome(
                store, stage_task_id, chosen, error, ledger_sink
            )
        plan = rebuilt
        if (
            plan.measurement_id != chosen["measurement_id"]
            or plan.planned_sha256 != chosen["planned_sha256"]
            or plan.size_bytes != chosen["size_bytes"]
        ):
            reason = "publish_digest_conflict"
            updated = _safe_persist_unresolved_with_guard(
                store, stage_task_id, reason=reason, operation_id=str(chosen["operation_id"])
            ) or chosen
            entry = _make_ledger_entry(stage_task_id, reason, handling_step="S4.1")
            _emit_ledger(ledger_sink, [entry])
            return RecoveryOutcome(
                stage_task_id=stage_task_id,
                success=False,
                rule="R5",
                reason=reason,
                intent=updated,
                retained_staging=tuple(retained_paths),
                ledger_entries=(entry,),
            )
        if native_files:
            _promote_or_write_with_fallback(
                repository, stage_value, chosen, plan.body, use_staging=True, hook=hook
            )
            reference = _make_reference(repository, stage_value, chosen)
        else:
            reference = _promote_or_write_with_fallback(
                repository, stage_value, chosen, plan.body, use_staging=False, hook=hook
            )

    _invoke_hook(
        hook, "after_result_file_written", stage_task_id=stage_task_id, rule=decision.rule
    )

    wrote_manifest, manifest_error = _register_manifest_if_needed(
        stage_recorder,
        run_id,
        stage_value,
        chosen,
        reference,
        result_path=result_path,
        extra_files=extra_files,
        stage_result_repository=repository,
    )
    if manifest_error is not None:
        reason = manifest_error
        updated = _safe_persist_unresolved_with_guard(
            store, stage_task_id, reason=reason, operation_id=str(chosen["operation_id"])
        ) or chosen
        entry = _make_ledger_entry(stage_task_id, reason)
        _emit_ledger(ledger_sink, [entry])
        return RecoveryOutcome(
            stage_task_id=stage_task_id,
            success=False,
            rule="R5",
            reason=reason,
            intent=updated,
            reference=reference,
            ledger_entries=(entry,),
        )

    _invoke_hook(
        hook, "after_manifest_registered", stage_task_id=stage_task_id, rule=decision.rule
    )
    # 进入交付状态推进（PENDING_PUBLISH→PENDING_DELIVERY）前通知组合层（S4.2 可在此生成归档
    # 产物后再转 PENDING_DELIVERY，避免 manifest 尚无产物记录就落入 W4 空产物初始化）。
    _invoke_hook(
        hook, "pre_advance_delivery", stage_task_id=stage_task_id, rule=decision.rule
    )

    # 仅当当前仍处于 PENDING_PUBLISH 时按冻结表补 PENDING_PUBLISH→PENDING_DELIVERY；不写 DELIVERED。
    current_delivery = _current_delivery_status(store, stage_task_id)
    if advance_delivery_status and current_delivery is TaskDeliveryStatus.PENDING_PUBLISH:
        ok = _transition_delivery(
            store,
            stage_task_id,
            TaskDeliveryStatus.PENDING_PUBLISH,
            TaskDeliveryStatus.PENDING_DELIVERY,
            DeliveryFacts(publish_eligibility_passed=True, formal_result_registered=True),
        )
        if not ok:
            updated = _safe_persist_unresolved_with_guard(
                store,
                stage_task_id,
                reason=DELIVERY_CONFLICT_REASON,
                operation_id=str(chosen["operation_id"]),
            ) or chosen
            entry = _make_ledger_entry(stage_task_id, DELIVERY_CONFLICT_REASON)
            _emit_ledger(ledger_sink, [entry])
            return RecoveryOutcome(
                stage_task_id=stage_task_id,
                success=False,
                rule="R5",
                reason=DELIVERY_CONFLICT_REASON,
                intent=updated,
                reference=reference,
                ledger_entries=(entry,),
            )
    elif current_delivery is not TaskDeliveryStatus.PENDING_PUBLISH and current_delivery not in (
        TaskDeliveryStatus.PENDING_DELIVERY,
        TaskDeliveryStatus.DELIVERED,
        TaskDeliveryStatus.REPAIRING,
        TaskDeliveryStatus.DELIVERY_FAILED,
    ):
        updated = _safe_persist_unresolved_with_guard(
            store,
            stage_task_id,
            reason=DELIVERY_CONFLICT_REASON,
            operation_id=str(chosen["operation_id"]),
        ) or chosen
        entry = _make_ledger_entry(stage_task_id, DELIVERY_CONFLICT_REASON)
        _emit_ledger(ledger_sink, [entry])
        return RecoveryOutcome(
            stage_task_id=stage_task_id,
            success=False,
            rule="R5",
            reason=DELIVERY_CONFLICT_REASON,
            intent=updated,
            reference=reference,
            ledger_entries=(entry,),
        )

    # 再次核墓碑/存在后才回写 intent registered。
    presence_after = _read_presence(store, stage_task_id)
    if _is_retired_or_missing(presence_after):
        entry = _make_ledger_entry(stage_task_id, "stage_task_retired")
        _emit_ledger(ledger_sink, [entry])
        return RecoveryOutcome(
            stage_task_id=stage_task_id,
            success=False,
            rule="R5",
            reason="stage_task_retired",
            reference=reference,
            ledger_entries=(entry,),
        )
    try:
        marked = store.mark_publish_intent(
            stage_task_id, str(chosen["operation_id"]), status="registered"
        )
    except ResumeStoreError as mark_error:
        if not _is_store_integrity_refusal(mark_error):
            raise
        entry = _make_ledger_entry(
            stage_task_id,
            _STORE_QUICK_CHECK_FAILED_REASON,
            handling_step="S4.1",
            detail=f"intent registered 回写被物理完整性拒写拦截: {mark_error}",
        )
        _emit_ledger(ledger_sink, [entry])
        return RecoveryOutcome(
            stage_task_id=stage_task_id,
            success=False,
            rule="R5",
            reason=_STORE_QUICK_CHECK_FAILED_REASON,
            reference=reference,
            ledger_entries=(entry,),
        )
    if native_files:
        # R1/R2 后仅清理仍存在的本 intent 精确暂存文件，其它残留一律不动。
        for owned in owned_paths:
            if repository.remove_intent_staging(stage_value, owned):
                removed.append(owned)
    retained = tuple(p for p in retained_paths if p not in removed)
    ledger_entries: list[Mapping[str, Any]] = []
    for orphan in retained:
        ledger_entries.append(
            _make_ledger_entry(
                stage_task_id,
                "orphan_staging_residual",
                handling_step="S4.1",
                detail=f"保留非本 intent 暂存残留待人工核查: {orphan}",
            )
        )
    _emit_ledger(ledger_sink, ledger_entries)
    return RecoveryOutcome(
        stage_task_id=stage_task_id,
        success=True,
        rule=decision.rule,
        intent=marked if isinstance(marked, Mapping) else chosen,
        reference=reference,
        plan=plan,
        manifest_registered_now=wrote_manifest,
        removed_staging=tuple(dict.fromkeys(removed)),
        retained_staging=retained,
        ledger_entries=tuple(ledger_entries),
    )


# ---------------------------------------------------------------------------
# W1–W7：唯一互斥分类器与对账执行
# ---------------------------------------------------------------------------


def _base_window(facts: ReconciliationFacts) -> str:
    status = facts.delivery_status

    # 身份/固定元数据/墓碑/未知交付状态/未知 artifact 状态优先判为 W7（不被 W1–W6 吸收）。
    if (
        facts.presence_retired
        or not facts.presence_exists
        or not facts.fixed_metadata_valid
        or not facts.intent_metadata_valid
        or status not in TASK_DELIVERY_STATUS_VALUES
        or facts.unknown_artifact_status
        or facts.manifest_result_conflict
    ):
        return "W7"

    # W1: manifest result 已登记且 SQLite 仍 PENDING_PUBLISH（含 intent 已登记）；
    # 若同时已有交付阶段产物记录，属于“PENDING_PUBLISH 却已有交付阶段产物事实”矛盾 → W7。
    if facts.manifest_registered and status == TaskDeliveryStatus.PENDING_PUBLISH.value:
        if facts.any_artifact_record or facts.extra_artifact_facts:
            return "W7"
        return "W1"

    # W2: manifest result 已登记 + manifest artifacts 记录齐全 + 已存在 completed 项的文件/摘要
    # 核对通过 + pending/failed 事实。半套记录或 completed 文件损坏绝不冒用 W2（及其 W6）。
    if (
        facts.manifest_registered
        and status in (
            TaskDeliveryStatus.PENDING_DELIVERY.value,
            TaskDeliveryStatus.DELIVERY_FAILED.value,
        )
        and facts.artifact_records_complete
        and facts.completed_artifacts_ok
    ):
        if status == TaskDeliveryStatus.PENDING_DELIVERY.value and facts.has_failed_artifact:
            return "W2"
        if (
            status == TaskDeliveryStatus.PENDING_DELIVERY.value
            and facts.has_pending_artifact
            and not facts.all_completed
        ):
            return "W2"
        if status == TaskDeliveryStatus.DELIVERY_FAILED.value and facts.has_failed_artifact:
            return "W2"

    # W3: manifest result 已登记 + CSV/报告均 completed + SQLite PENDING_DELIVERY。
    if (
        facts.manifest_registered
        and status == TaskDeliveryStatus.PENDING_DELIVERY.value
        and facts.all_completed
    ):
        return "W3"

    # W3 修复分流（计划 W3 明文）：正式结果已登记 + PENDING_DELIVERY + 存在 completed 产物但文件
    # 缺失/摘要异常（即使其它记录仍 pending/failed 或尚未齐全，只要不满足 W2），按计划合法的
    # PENDING_DELIVERY→REPAIRING+reason 处理，绝不借 W2 转 DELIVERY_FAILED；此分支不叠加 W6。
    if (
        facts.manifest_registered
        and status == TaskDeliveryStatus.PENDING_DELIVERY.value
        and not facts.all_completed
        and facts.has_completed_artifact
        and not facts.completed_files_verified
    ):
        return "W3"

    # W4: manifest result 已登记 + SQLite PENDING_DELIVERY + manifest artifact 记录尚不存在。
    if (
        facts.manifest_registered
        and status == TaskDeliveryStatus.PENDING_DELIVERY.value
        and not facts.any_artifact_record
        and not facts.extra_artifact_facts
    ):
        return "W4"

    # W5（修复窗口）：manifest result 已登记 + 两 artifact 均 completed，且当前为 REPAIRING（含摘要失败自环），
    # 或为 DELIVERED 但 completed 文件缺失/摘要异常（按 S1.1 合法 DELIVERED→REPAIRING 修复分流）。
    # 半套记录、pending/failed/not_applicable、extra 事实或身份/元数据冲突均不满足前提，仍严格落 W7。
    if (
        facts.manifest_registered
        and facts.all_completed
        and (
            status == TaskDeliveryStatus.REPAIRING.value
            or (
                status == TaskDeliveryStatus.DELIVERED.value
                and not facts.completed_files_verified
                and not facts.extra_artifact_facts
            )
        )
    ):
        return "W5"

    # 正常测量中状态（MEASURING 且无 manifest 结果/产物）非矛盾事实，不属 W7。
    if (
        status == TaskDeliveryStatus.MEASURING.value
        and not facts.manifest_has_result
        and not facts.any_artifact_record
        and not facts.extra_artifact_facts
    ):
        return "NOT_PUBLISHING"
    # 未命中 W1–W5：区分无需推进的正常待续发/一致状态与 W7 矛盾事实集。
    if (
        status == TaskDeliveryStatus.PENDING_PUBLISH.value
        and not facts.manifest_has_result
        and not facts.any_artifact_record
        and not facts.extra_artifact_facts
    ):
        return "CONTINUE_R"
    if (
        status == TaskDeliveryStatus.DELIVERED.value
        and facts.manifest_registered
        and facts.all_completed
        and facts.completed_files_verified
        and not facts.extra_artifact_facts
    ):
        return "CONSISTENT"
    return "W7"


def classify_reconciliation_window(facts: ReconciliationFacts) -> ReconciliationDecision:
    """唯一冻结 W1–W7 互斥分类（W6 仅在命中 W1–W5 时叠加，W7 绝不与 W1–W6 同中）。"""
    base = _base_window(facts)
    if base == "W7":
        return ReconciliationDecision(
            window="W7",
            target_status=None,
            reason=DELIVERY_CONFLICT_REASON,
            w6_applied=False,
            ledger_required=True,
            action="unresolved_no_transition",
        )
    if base == "CONTINUE_R":
        return ReconciliationDecision(
            window="CONTINUE_R", target_status=facts.delivery_status, action="continue_r1_r5"
        )
    if base == "NOT_PUBLISHING":
        return ReconciliationDecision(
            window="NOT_PUBLISHING", target_status=facts.delivery_status, action="none"
        )
    if base == "CONSISTENT":
        return ReconciliationDecision(
            window="CONSISTENT", target_status=facts.delivery_status, action="none"
        )

    target_status: str | None = None
    reason: str | None = None
    action = "none"
    if base == "W1":
        target_status = TaskDeliveryStatus.PENDING_DELIVERY.value
        action = "to_pending_delivery"
    elif base == "W2":
        if facts.delivery_status == TaskDeliveryStatus.PENDING_DELIVERY.value and facts.has_failed_artifact:
            target_status = TaskDeliveryStatus.DELIVERY_FAILED.value
            reason = "manifest_failed_artifact"
            action = "to_delivery_failed"
        else:
            target_status = facts.delivery_status
            action = "keep_status"
    elif base == "W3":
        if facts.completed_files_verified:
            target_status = TaskDeliveryStatus.DELIVERED.value
            action = "to_delivered"
        else:
            target_status = TaskDeliveryStatus.REPAIRING.value
            reason = "completed_artifact_missing_or_digest_mismatch"
            action = "to_repairing"
    elif base == "W4":
        target_status = TaskDeliveryStatus.PENDING_DELIVERY.value
        action = "init_pending_artifacts"
    elif base == "W5":
        if facts.completed_files_verified:
            target_status = TaskDeliveryStatus.DELIVERED.value
            action = "repair_to_delivered"
        elif facts.delivery_status == TaskDeliveryStatus.DELIVERED.value:
            # DELIVERED 下全部 completed 记录但文件缺失/摘要异常：DELIVERED→REPAIRING+非空 reason。
            target_status = TaskDeliveryStatus.REPAIRING.value
            reason = "completed_artifact_missing_or_digest_mismatch"
            action = "to_repairing"
        else:
            target_status = TaskDeliveryStatus.REPAIRING.value
            reason = "repair_artifact_digest_mismatch"
            action = "repair_failed_keep"

    w6 = bool(
        facts.manifest_registered
        and facts.intent_present
        and facts.intent_status in ("pending", "registered")
        and facts.intent_metadata_valid
        and facts.fixed_metadata_valid
        # 文件损坏修复分流不叠加 W6 回写 registered（W3 非全 completed 与 DELIVERED 损坏修复分流）。
        and not (
            (
                base == "W3"
                and not facts.all_completed
                and not facts.completed_files_verified
            )
            or (
                base == "W5"
                and facts.delivery_status == TaskDeliveryStatus.DELIVERED.value
            )
        )
    )
    return ReconciliationDecision(
        window=base,
        target_status=target_status,
        reason=reason,
        w6_applied=w6,
        ledger_required=False,
        action=action,
    )


def _artifacts_for_result(manifest: Any, source_result: str | None) -> tuple[Any | None, Any | None, bool]:
    csv_rec = None
    report_rec = None
    extra = False
    if manifest is None or not hasattr(manifest, "artifacts"):
        return None, None, False
    for record in manifest.artifacts:
        rec_source = getattr(record, "source_result", None)
        rec_kind = getattr(record, "kind", None)
        kind_value = rec_kind.value if hasattr(rec_kind, "value") else str(rec_kind)
        if source_result is None or rec_source == source_result:
            if kind_value == ArtifactKind.CSV.value:
                csv_rec = record
            elif kind_value == ArtifactKind.REPORT.value:
                report_rec = record
            else:
                extra = True
        elif rec_source is not None and rec_source != source_result and rec_kind in (ArtifactKind.CSV, ArtifactKind.REPORT):
            # 兄弟阶段自己的产物记录不属于目标阶段矛盾；只有同 source_result 才计入。
            continue
    return csv_rec, report_rec, extra


def _collect_reconciliation_facts(
    store: Any,
    repository: Any,
    stage_recorder: Any,
    stage: MeasurementStage,
    stage_task_id: str,
    intent: Mapping[str, Any] | None,
) -> ReconciliationFacts:
    presence = _read_presence(store, stage_task_id)
    snapshot: Mapping[str, Any] | None = None
    task: Mapping[str, Any] | None = None
    unrebuildable_reason: str | None = None
    if presence.get("exists") and not presence.get("retired"):
        try:
            snapshot = store.read_formal_publish_snapshot(stage_task_id)
            task = snapshot.get("task") if isinstance(snapshot.get("task"), Mapping) else None
        except ResumeStoreError as error:
            if _is_refusal_error(error):
                raise
            # 点 JSON 损坏/冻结副本损坏导致快照不可重建：保留 task 固定行与交付状态，
            # 交由 R5 不可重建分支持久 unresolved + 台账（不抛通用异常逃逸）。
            # 但物理 quick_check/CHECK 完整性失败由外层 B6 只读保护分支拦截，不尝试写库。
            if not _is_store_integrity_refusal(error):
                unrebuildable_reason = _rebuild_failure_reason(error)
            task = presence.get("task") if isinstance(presence.get("task"), Mapping) else None

    if task is not None:
        delivery_status = str(task.get("delivery_status"))
    else:
        delivery_status = str(presence.get("delivery_status") or "UNKNOWN")

    intent_metadata_valid = True
    fixed_metadata_valid = True
    if intent is not None:
        if task is None or not _intent_fixed_metadata_matches_task(intent, task):
            intent_metadata_valid = False
        elif not _intent_formulas_valid(intent):
            intent_metadata_valid = False

    _has_result, registered_ok, manifest, conflict = _manifest_result_state(
        stage_recorder,
        str(task.get("run_id")) if task else stage_task_id.rsplit(":", 1)[0],
        stage,
        intent,
        repository,
    )
    record = _manifest_stage_record(manifest, stage.value) if manifest is not None else None
    source_result = getattr(record, "result", None) if record is not None else None
    if source_result is None:
        # manifest result 尚未登记时按该阶段固定 manifest 结果路径归属产物记录，
        # 避免把兄弟阶段产物算作本阶段事实、也不漏掉本阶段已有交付产物。
        candidate_paths = {
            default_stage_result_path(stage.value),
            AMPLIFIER_RESULT_PATH if stage.value == "amplifier" else None,
        } - {None}
        filtered = type("M", (), {})()
        filtered.artifacts = tuple(
            item for item in getattr(manifest, "artifacts", ())
            if getattr(item, "source_result", None) in candidate_paths
        ) if manifest is not None else ()
        csv_rec, report_rec, extra = _artifacts_for_result(filtered, None)
    else:
        csv_rec, report_rec, extra = _artifacts_for_result(manifest, source_result)

    def status_of(rec: Any) -> str | None:
        if rec is None:
            return None
        raw = getattr(rec, "status", None)
        return raw.value if hasattr(raw, "value") else str(raw)

    csv_status = status_of(csv_rec)
    report_status = status_of(report_rec)
    completed_records = tuple(
        rec for rec in (csv_rec, report_rec)
        if status_of(rec) == "completed"
    )
    completed_files_verified = False
    if completed_records:
        runs_repo = getattr(stage_recorder, "repository", None)
        verify_fn = getattr(runs_repo, "verify_artifact", None)
        run_id = str(task.get("run_id")) if task else stage_task_id.rsplit(":", 1)[0]
        if callable(verify_fn):
            ok = True
            for rec in completed_records:
                try:
                    verify_fn(run_id, rec)
                except (OSError, ValueError, KeyError, TypeError):
                    ok = False
                    break
            completed_files_verified = ok

    if intent is not None and not intent_metadata_valid and task is not None:
        fixed_metadata_valid = _intent_fixed_metadata_matches_task(intent, task)

    return ReconciliationFacts(
        stage_task_id=stage_task_id,
        delivery_status=delivery_status,
        presence_exists=bool(presence.get("exists")),
        presence_retired=bool(presence.get("retired")),
        intent_present=intent is not None,
        intent_status=None if intent is None else str(intent.get("status")),
        intent_metadata_valid=intent_metadata_valid,
        fixed_metadata_valid=fixed_metadata_valid,
        manifest_has_result=_has_result,
        manifest_registered=registered_ok,
        manifest_result_conflict=bool(conflict is not None),
        csv_status=csv_status,
        report_status=report_status,
        completed_files_verified=completed_files_verified,
        extra_artifact_facts=extra,
        unrebuildable_reason=unrebuildable_reason,
    )


def _init_pending_artifact_records(
    stage_recorder: Any, run_id: str, source_result: str, now: datetime | None = None
) -> bool:
    """W4：仅追加尚不存在的 ``(source_result, kind)`` pending 记录，按 csv→report 固定顺序。"""
    repo = getattr(stage_recorder, "repository", None)
    if repo is None or not callable(getattr(repo, "mutate_manifest", None)):
        return False
    changed = False

    def mutate(manifest: Any) -> Any:
        nonlocal changed
        updated = manifest
        for kind in (ArtifactKind.CSV, ArtifactKind.REPORT):
            if updated.find_artifact(kind, source_result=source_result) is None:
                updated = updated.with_artifact(
                    ArtifactRecord(
                        kind=kind,
                        status=ArtifactStatus.PENDING,
                        source_result=source_result,
                    ),
                    now=now,
                )
                changed = True
        return updated

    repo.mutate_manifest(run_id, mutate, operation=f"s4_1_init_pending_artifacts:{source_result}")
    return changed


def reconcile_publish_windows(
    store: Any,
    repository: Any,
    stage_recorder: Any,
    stage: MeasurementStage | str,
    stage_task_id: str,
    intent: Mapping[str, Any] | None = None,
    *,
    result_path: str | None = None,
    extra_files: Mapping[str, Any] | None = None,
    ledger_sink: Callable[[Mapping[str, Any]], Any] | None = None,
    hook: PublishHook | None = None,
) -> ReconciliationOutcome:
    """按唯一 W1–W7 表对账目标 ``stage_task_id``；W7 不改交付状态、不写结果/产物。"""
    stage_value = coerce_measurement_stage(stage)
    # RB-B6：所有 W/CONTINUE_R 窗口最前的只读完整性预检（先于任何 store 读取/写与文件/manifest 改动）。
    preflight = _preflight_integrity_guard(store, stage_task_id)
    if preflight is not None:
        reason, detail, raw_status = preflight
        decision = ReconciliationDecision(
            window="W7",
            target_status=None,
            reason=reason,
            w6_applied=False,
            ledger_required=True,
            action="integrity_readonly_refuse",
        )
        entry = _make_ledger_entry(
            stage_task_id, reason, handling_step=DELIVERY_CONFLICT_HANDLING_STEP, detail=detail
        )
        _emit_ledger(ledger_sink, [entry])
        return ReconciliationOutcome(
            stage_task_id=stage_task_id,
            success=False,
            decision=decision,
            delivery_status=raw_status,
            intent=intent,
            ledger_entries=(entry,),
        )

    presence = _read_presence(store, stage_task_id)

    chosen = intent
    if chosen is None and hasattr(store, "read_publish_intents"):
        rows = store.read_publish_intents(stage_task_id)
        active = [r for r in rows if r["status"] in ("pending", "registered")]
        if len(active) == 1:
            chosen = active[0]
        elif not active and rows:
            chosen = rows[-1]

    # 墓碑/已删身份：拒绝任何正式文件/manifest 写入或状态改写；intent 不改 registered。
    if _is_retired_or_missing(presence):
        entry = _make_ledger_entry(stage_task_id, "stage_task_retired")
        _emit_ledger(ledger_sink, [entry])
        return ReconciliationOutcome(
            stage_task_id=stage_task_id,
            success=False,
            decision=ReconciliationDecision(
                window="W7",
                target_status=None,
                reason="stage_task_retired",
                ledger_required=True,
                action="refuse_retired",
            ),
            delivery_status=str(presence.get("delivery_status") or "RETIRED"),
            intent=chosen,
            ledger_entries=(entry,),
        )

    facts = _collect_reconciliation_facts(
        store, repository, stage_recorder, stage_value, stage_task_id, chosen
    )
    # B6 主控裁决（优先只读保护）：目标 delivery_status 非法或物理 CHECK/quick_check 已失败时，
    # store 保持零写、不绕过完整性检查、不改写 intent/status，返回非成功结构化结果并登记台账。
    if facts.delivery_status not in TASK_DELIVERY_STATUS_VALUES:
        reason = DELIVERY_CONFLICT_REASON
        decision = ReconciliationDecision(
            window="W7",
            target_status=None,
            reason=reason,
            w6_applied=False,
            ledger_required=True,
            action="integrity_readonly_refuse",
        )
        entry = _make_ledger_entry(
            stage_task_id,
            reason,
            handling_step=DELIVERY_CONFLICT_HANDLING_STEP,
            detail=f"物理 CHECK/未知交付状态完整性保护，store 零写；检测入口={DETECTION_ENTRY}",
        )
        _emit_ledger(ledger_sink, [entry])
        return ReconciliationOutcome(
            stage_task_id=stage_task_id,
            success=False,
            decision=decision,
            delivery_status=facts.delivery_status,
            intent=chosen,
            ledger_entries=(entry,),
        )

    if facts.unrebuildable_reason is not None and facts.intent_metadata_valid and facts.fixed_metadata_valid:
        reason = facts.unrebuildable_reason
        decision = ReconciliationDecision(
            window="R5",
            target_status=None,
            reason=reason,
            w6_applied=False,
            ledger_required=True,
            action="r5_store_unrebuildable",
        )
        updated_intent = chosen
        try:
            if chosen is not None and chosen.get("status") != "unresolved":
                updated_intent = _safe_persist_unresolved_with_guard(
                    store,
                    stage_task_id,
                    reason=reason,
                    operation_id=str(chosen["operation_id"]),
                ) or chosen
            elif chosen is None:
                updated_intent = _safe_persist_unresolved_with_guard(
                    store,
                    stage_task_id,
                    reason=reason,
                ) or chosen
        except ResumeStoreError as persist_error:
            if not _is_store_integrity_refusal(persist_error):
                raise
        entry = _make_ledger_entry(
            stage_task_id,
            reason,
            handling_step="S4.1",
            detail="R5 对账快照读取/冻结副本校验不可重建",
        )
        _emit_ledger(ledger_sink, [entry])
        return ReconciliationOutcome(
            stage_task_id=stage_task_id,
            success=False,
            decision=decision,
            delivery_status=facts.delivery_status,
            intent=updated_intent,
            ledger_entries=(entry,),
        )
    decision = classify_reconciliation_window(facts)
    _invoke_hook(
        hook,
        "w_window_classified",
        stage_task_id=stage_task_id,
        window=decision.window,
        windows=decision.windows,
    )

    if decision.window == "CONTINUE_R":
        # manifest result 未登记且处于 PENDING_PUBLISH：按 R1–R5 从 pending intent 续发。
        if chosen is None or chosen["status"] == "unresolved":
            return ReconciliationOutcome(
                stage_task_id=stage_task_id,
                success=False,
                decision=decision,
                delivery_status=facts.delivery_status,
                intent=chosen,
            )
        recovered = recover_publish_intent(
            store,
            repository,
            stage_recorder,
            stage_value,
            stage_task_id,
            chosen,
            result_path=result_path,
            extra_files=extra_files,
            ledger_sink=ledger_sink,
            hook=hook,
        )
        return ReconciliationOutcome(
            stage_task_id=stage_task_id,
            success=recovered.success,
            decision=ReconciliationDecision(
                window="CONTINUE_R",
                target_status=facts.delivery_status,
                reason=recovered.reason,
                action="continue_r1_r5",
                ledger_required=not recovered.success,
            ),
            delivery_status=_current_delivery_status(store, stage_task_id).value,
            intent=recovered.intent,
            ledger_entries=recovered.ledger_entries,
        )

    if decision.window == "W7":
        reason = decision.reason or DELIVERY_CONFLICT_REASON
        # MEASURING 无库内 intent 时不新增 intent 行（避免使可删任务产生 publish_intent_exists
        # 拒删事实）；若库内已有 intent 行则仅改 status/reason、保留八列原值。
        updated_intent = chosen
        has_db_intent = hasattr(store, "read_publish_intents") and bool(
            store.read_publish_intents(stage_task_id)
        )
        if facts.delivery_status != TaskDeliveryStatus.MEASURING.value or has_db_intent:
            try:
                updated_intent = _safe_persist_unresolved_with_guard(
                    store,
                    stage_task_id,
                    reason=reason,
                    operation_id=None if chosen is None else str(chosen["operation_id"]),
                ) or chosen
            except ResumeStoreError as persist_error:
                if not _is_store_integrity_refusal(persist_error):
                    raise
                # B6 只读保护兜底：物理完整性拒写时不改写 intent/status，仍给出台账与非成功结果。
                updated_intent = chosen
        entry = _make_ledger_entry(
            stage_task_id,
            reason,
            handling_step=DELIVERY_CONFLICT_HANDLING_STEP,
            detail=f"window=W7; 检测入口={DETECTION_ENTRY}; 责任步骤={DELIVERY_CONFLICT_HANDLING_STEP}",
        )
        _emit_ledger(ledger_sink, [entry])
        after_status = (
            _current_delivery_status(store, stage_task_id).value
            if facts.delivery_status in TASK_DELIVERY_STATUS_VALUES
            else facts.delivery_status
        )
        return ReconciliationOutcome(
            stage_task_id=stage_task_id,
            success=False,
            decision=decision,
            delivery_status=after_status,
            intent=updated_intent,
            ledger_entries=(entry,),
        )

    if decision.window in ("CONSISTENT", "NOT_PUBLISHING"):
        after_status = _current_delivery_status(store, stage_task_id).value
        return ReconciliationOutcome(
            stage_task_id=stage_task_id,
            success=True,
            decision=decision,
            delivery_status=after_status,
            intent=chosen,
        )

    # W4：先仅补齐缺失 pending ArtifactRecord，不覆盖已有记录/结果。
    initialized = False
    if decision.action == "init_pending_artifacts" and facts.manifest_registered:
        manifest_now = None
        repo = getattr(stage_recorder, "repository", None)
        if repo is not None and callable(getattr(repo, "load_manifest", None)):
            manifest_now = repo.load_manifest(stage_task_id.rsplit(":", 1)[0])
        elif callable(getattr(stage_recorder, "manifest", None)):
            manifest_now = stage_recorder.manifest()
        rec = _manifest_stage_record(manifest_now, stage_value.value) if manifest_now is not None else None
        source_result = getattr(rec, "result", None) if rec is not None else None
        if isinstance(source_result, str) and source_result:
            initialized = _init_pending_artifact_records(
                stage_recorder, stage_task_id.rsplit(":", 1)[0], source_result
            )

    # W1–W5 按命中的窗口补目标阶段任务状态（只经 store.transition_delivery_status）。
    try:
        current = TaskDeliveryStatus(facts.delivery_status)
    except ValueError:
        current = None

    if current is not None and decision.target_status is not None:
        target = TaskDeliveryStatus(decision.target_status)
        if target != current or decision.action == "repair_failed_keep":
            if decision.action == "to_delivery_failed":
                dfacts = DeliveryFacts(manifest_failed_artifact=True, delivery_failure=True)
                _transition_delivery(
                    store, stage_task_id, current, target, dfacts,
                    delivery_reason=decision.reason or "manifest_failed_artifact",
                )
            elif decision.action == "to_repairing":
                dfacts = DeliveryFacts(
                    formal_result_registered=True,
                    completed_artifact_issue=True,
                    explicit_repair=True,
                    delivery_reason=decision.reason,
                )
                _transition_delivery(
                    store, stage_task_id, current, target, dfacts,
                    delivery_reason=decision.reason,
                )
            elif decision.action == "to_delivered":
                dfacts = DeliveryFacts(
                    formal_result_registered=True,
                    csv_completed=True,
                    report_completed=True,
                    artifact_files_verified=True,
                )
                _transition_delivery(store, stage_task_id, current, target, dfacts)
            elif decision.action == "repair_to_delivered":
                dfacts = DeliveryFacts(repair_verified=True)
                _transition_delivery(store, stage_task_id, current, target, dfacts)
            elif decision.action == "repair_failed_keep":
                dfacts = DeliveryFacts(
                    repair_failed=True, delivery_reason=decision.reason
                )
                _transition_delivery(
                    store, stage_task_id, current, target, dfacts,
                    delivery_reason=decision.reason,
                )
            else:
                dfacts = DeliveryFacts(
                    publish_eligibility_passed=True, formal_result_registered=True
                )
                _transition_delivery(store, stage_task_id, current, target, dfacts)

    # W6 叠加：仅在命中 W1–W5 且意图/manifest/固定元数据一致时回写 intent registered。
    latest_intent = chosen
    if decision.w6_applied and chosen is not None:
        presence_now = _read_presence(store, stage_task_id)
        if not _is_retired_or_missing(presence_now):
            latest_intent = store.mark_publish_intent(
                stage_task_id, str(chosen["operation_id"]), status="registered"
            )
            _invoke_hook(
                hook, "after_w6_intent_registered", stage_task_id=stage_task_id, window=decision.window
            )

    final_status = _current_delivery_status(store, stage_task_id).value
    expected_reached = (
        final_status == decision.target_status
        and decision.action not in ("repair_failed_keep", "to_repairing")
    )
    return ReconciliationOutcome(
        stage_task_id=stage_task_id,
        success=expected_reached,
        decision=decision,
        delivery_status=final_status,
        intent=latest_intent,
        manifest_initialized=initialized,
    )


# ---------------------------------------------------------------------------
# 首次发布与意图预计算入口
# ---------------------------------------------------------------------------


def _build_intent_row(
    task: Mapping[str, Any],
    *,
    operation_id: str,
    status: str,
    plan: FormalResultPlan | None,
    reason: str | None,
) -> dict[str, Any]:
    now = _now_utc()
    stage = str(task["stage"])
    row: dict[str, Any] = {
        "stage_task_id": str(task["stage_task_id"]),
        "run_id": str(task["run_id"]),
        "measurement_type": str(task["measurement_type"]),
        "stage": stage,
        "created_at": str(task["created_at"]),
        "schema_version": str(task["formal_result_schema_version"]),
        "formal_status": str(task["formal_result_status"]),
        "operation_id": operation_id,
        "status": status,
        "updated_at": now,
        "measurement_id": None,
        "result_path": None,
        "staging_path": None,
        "planned_sha256": None,
        "size_bytes": None,
        "source_rounds": None,
        "source_rounds_digest": None,
        "points_digest": None,
        "reason": reason,
    }
    if plan is not None:
        row.update(
            {
                "measurement_id": plan.measurement_id,
                "result_path": result_path_for(stage, plan.measurement_id),
                "staging_path": staging_path_for(stage, plan.measurement_id, operation_id),
                "planned_sha256": plan.planned_sha256,
                "size_bytes": plan.size_bytes,
                "source_rounds": canonical_json_bytes(plan.source_rounds).decode("utf-8"),
                "source_rounds_digest": plan.source_rounds_digest,
                "points_digest": plan.points_digest,
            }
        )
    return row


def _publish_unrebuildable_conflict(
    store: Any,
    stage_task_id: str,
    chosen: Mapping[str, Any] | None,
    reason: str,
    detail: str,
    ledger_sink: Callable[[Mapping[str, Any]], Any] | None,
    *,
    insert_when_missing: bool = False,
) -> None:
    """持久 R5 不可重建 ``unresolved`` + 主台账，随后抛 ``PublishIntentConflictError``。

    与 ``publish_formal_result`` 既有冲突拒绝契约一致（返回非成功以带 ``reason_code``
    的 ``PublishIntentConflictError`` 表达），保证持久标记与台账已先于异常落盘。
    """
    updated = _safe_persist_unresolved_with_guard(
        store,
        stage_task_id,
        reason=reason,
        operation_id=None if chosen is None else str(chosen["operation_id"]),
    )
    if updated is None and insert_when_missing:
        try:
            updated = store.record_unresolved_publish_intent(
                stage_task_id,
                reason=reason,
                operation_id=None if chosen is None else str(chosen["operation_id"]),
                precomputed_intent=None,
            )
        except ResumeStoreError as insert_error:
            if _is_refusal_error(insert_error):
                raise
    entry = _make_ledger_entry(
        stage_task_id, reason, handling_step="S4.1", detail=detail
    )
    _emit_ledger(ledger_sink, [entry])
    raise PublishIntentConflictError(
        f"目标阶段库数据不可重建（R5）: {detail}",
        reason_code=reason,
    )


def prepare_publish_intent(
    store: Any,
    stage_task_id: str,
    document: Mapping[str, Any] | None = None,
    *,
    operation_id: str | None = None,
    ledger_sink: Callable[[Mapping[str, Any]], Any] | None = None,
) -> tuple[Mapping[str, Any], FormalResultPlan | None]:
    """资格通过后由共享 builder 预计算正文并先持久 ``pending`` intent（或失败 ``unresolved``）。

    - ``MEASURING``、保护/未完成非 ``PENDING_PUBLISH`` 或后状态（``PENDING_DELIVERY`` 等）
      首次准入一律拒绝且不写入新 intent 行、不触碰任何文件，抛 ``FormalPublishError``；
    - 处于 ``PENDING_PUBLISH`` 但源轮次缺失/重复/保护/不完整/冲突或 builder 预计算未完成：
      持久 ``status='unresolved'`` + 稳定 ``reason`` + 八列全 NULL，返回 ``(intent, None)``；
    - builder 已完成但后续固定元数据/冲突校验失败：持久 ``unresolved`` 且保留共享 builder
      真实预计算的八列原值，返回 ``(intent, plan_or_none)``。
    """
    # RB-B6：首次准入预计算/写 intent 前做只读完整性预检（预检不通过时先 emit 台账再抛受控异常）。
    preflight = _preflight_integrity_guard(store, stage_task_id)
    if preflight is not None:
        reason, detail, _raw_status = preflight
        entry = _make_ledger_entry(
            stage_task_id, reason, handling_step="S4.1", detail=detail
        )
        _emit_ledger(ledger_sink, [entry])
        raise PublishIntentConflictError(
            f"首次发布意图预计算被完整性只读保护拒绝: {detail}", reason_code=reason
        )

    eligibility = check_formal_eligibility(store, stage_task_id)
    if not eligibility.eligible or eligibility.snapshot is None:
        reason = eligibility.reason_code or "stage_not_publishable"
        if eligibility.snapshot is None:
            # 快照不可读/不可解析导致首次发布无法预计算：持久八列全 NULL unresolved + 台账后抛非成功冲突。
            # 墓碑/已删与 schema 版本门禁拒绝保留原拒绝语义（绝不吞成 unresolved）；其余存储/JSON/冻结
            # 损坏原因码（point_json_corrupt / frozen_document_corrupt / store_corrupt /
            # snapshot_unavailable / task_store_unrebuildable 等）一律走 R5 不可重建，不误称墓碑。
            tombstone_codes = {
                "stage_task_not_found", "stage_task_retired", "stage_task_id_retired",
            }
            version_codes = {
                "version_unsupported", "schema_version_unsupported",
                "schema_version_missing", "schema_tables_missing",
            }
            if reason in tombstone_codes:
                raise FormalPublishError(
                    "目标阶段任务已删除或存在墓碑，拒绝发布", reason_code=reason
                )
            if reason in version_codes:
                raise FormalPublishError(
                    f"目标阶段库 schema 版本不受支持，拒绝发布: {reason}", reason_code=reason
                )
            _publish_unrebuildable_conflict(
                store,
                stage_task_id,
                None,
                reason,
                f"首次发布快照读取/解析不可重建: {reason}",
                ledger_sink,
                insert_when_missing=True,
            )
        if reason in ("stage_task_not_found", "stage_task_retired"):
            raise FormalPublishError(
                "目标阶段任务已删除或存在墓碑，拒绝发布", reason_code=reason
            )
        if reason in ("point_json_corrupt", "frozen_document_corrupt", "store_corrupt", "task_store_unrebuildable"):
            # 快照可读但冻结副本/点正文损坏导致不可重建：同样落 R5 unresolved + 台账。
            snap_task = eligibility.snapshot.get("task")
            if isinstance(snap_task, Mapping) and snap_task.get("delivery_status") == TaskDeliveryStatus.PENDING_PUBLISH.value:
                _publish_unrebuildable_conflict(
                    store,
                    stage_task_id,
                    None,
                    reason,
                    f"首次发布冻结/点数据不可重建: {reason}",
                    ledger_sink,
                    insert_when_missing=True,
                )
        snap_task = eligibility.snapshot.get("task")
        delivery = (
            snap_task.get("delivery_status") if isinstance(snap_task, Mapping) else None
        )
        # 仅目标 PENDING_PUBLISH 的源轮次缺失/重复/保护/不完整/冲突或测量事实异常
        # 进入预计算前 unresolved（八列全 NULL，builder 未运行，不伪造身份/摘要）。
        unresolved_codes = {
            "missing_source_round",
            "duplicate_source_round",
            "protected_round",
            "source_round_conflict",
            "measurement_incomplete",
            "protection_active",
            "non_finite_number",
            "incomplete_point_values",
            "invalid_point_entry",
            "unsupported_value_type",
            "builder_precompute_failed",
        }
        if delivery == TaskDeliveryStatus.PENDING_PUBLISH.value and reason in unresolved_codes:
            presence_now = _read_presence(store, stage_task_id)
            if _is_retired_or_missing(presence_now):
                raise FormalPublishError(
                    "目标阶段任务已删除或存在墓碑，拒绝发布", reason_code="stage_task_retired"
                )
            row = _build_intent_row(
                snap_task,
                operation_id=operation_id or uuid4().hex,
                status="unresolved",
                plan=None,
                reason=str(eligibility.snapshot.get("source_round_error") or reason),
            )
            try:
                intent = store.create_publish_intent(row)
            except ResumeStoreError:
                intent = store.record_unresolved_publish_intent(
                    str(snap_task["stage_task_id"]), reason=row["reason"]
                )
            return intent, None
        raise FormalPublishError(
            f"formal publication rejected: {reason}", reason_code=reason
        )

    snapshot = dict(eligibility.snapshot)
    task = snapshot["task"]
    stage_task_id = str(task["stage_task_id"])
    presence = _read_presence(store, stage_task_id)
    if _is_retired_or_missing(presence):
        raise FormalPublishError(
            "目标阶段任务已删除或存在墓碑，拒绝发布", reason_code="stage_task_retired"
        )

    op = operation_id or uuid4().hex
    source_rounds = snapshot.get("source_rounds")
    point_entries = snapshot.get("point_entries")

    if source_rounds is None:
        reason = str(snapshot.get("source_round_error") or "missing_source_round")
        row = _build_intent_row(
            task, operation_id=op, status="unresolved", plan=None, reason=reason
        )
        intent = store.create_publish_intent(row)
        return intent, None

    # 调用共享唯一 builder 在写任何暂存/正式文件前预计算正文。
    builder_input = dict(snapshot)
    builder_input["source_rounds"] = source_rounds
    if point_entries:
        builder_input["point_entries"] = point_entries
    precompute_error = snapshot.get("source_round_error")
    if precompute_error in (
        "non_finite_number",
        "incomplete_point_values",
        "invalid_point_entry",
        "unsupported_value_type",
    ):
        # builder 预计算因点数值非有限/缺失等无法完成：八列全 NULL + 稳定原因码，不伪造身份。
        row = _build_intent_row(
            task,
            operation_id=op,
            status="unresolved",
            plan=None,
            reason=str(precompute_error),
        )
        intent = store.create_publish_intent(row)
        return intent, None
    try:
        plan = build_formal_result(builder_input, document)
    except FormalResultBuildError as error:
        code = error.reason_code or "builder_precompute_failed"
        precomputed_plan: FormalResultPlan | None = None
        if code in ("fixed_metadata_conflict", "invalid_document"):
            # 仅固定元数据/document 冲突时，尝试用持久点规范数据得到真实 builder 预计算列。
            try:
                precomputed_plan = build_formal_result(builder_input, None)
            except FormalResultBuildError:
                precomputed_plan = None
        row = _build_intent_row(
            task,
            operation_id=op,
            status="unresolved",
            plan=precomputed_plan,
            reason=code,
        )
        try:
            intent = store.create_publish_intent(row)
        except ResumeStoreError as create_error:
            if getattr(create_error, "reason_code", None) in (
                "publish_intent_constraint_conflict",
                "publish_intent_conflict",
            ):
                intent = store.record_unresolved_publish_intent(
                    stage_task_id, reason=code, precomputed_intent=row if precomputed_plan else None
                )
            else:
                raise
        return intent, precomputed_plan

    # 写 intent 前交叉核对共享 builder 预计算：若快照含持久选中点且输入 document 给出，
    # 只有 document 类型数据与持久点重建一致才落 pending；不一致落真实 builder 八列 unresolved。
    if document is not None and snapshot.get("selected_points"):
        try:
            persisted_plan = build_formal_result(snapshot, None)
        except FormalResultBuildError:
            persisted_plan = None
        if persisted_plan is not None and (
            persisted_plan.body != plan.body
            or persisted_plan.measurement_id != plan.measurement_id
        ):
            # 保留持久共享 builder 真实预计算的八列原值不改写（不伪造/不猜测落盘）。
            row = _build_intent_row(
                task,
                operation_id=op,
                status="unresolved",
                plan=persisted_plan,
                reason="publish_digest_conflict",
            )
            try:
                intent = store.create_publish_intent(row)
            except ResumeStoreError:
                intent = store.record_unresolved_publish_intent(
                    stage_task_id, reason="publish_digest_conflict", precomputed_intent=row
                )
            return intent, persisted_plan

    row = _build_intent_row(
        task, operation_id=op, status="pending", plan=plan, reason=None
    )
    intent = store.create_publish_intent(row)
    return intent, plan


def publish_formal_result(
    store: Any,
    repository: Any,
    stage_recorder: Any,
    stage: MeasurementStage | str,
    stage_task_id: str,
    document: Mapping[str, Any] | None = None,
    *,
    result_path: str | None = None,
    extra_files: Mapping[str, Any] | None = None,
    ledger_sink: Callable[[Mapping[str, Any]], Any] | None = None,
    hook: PublishHook | None = None,
    advance_delivery_status: bool = True,
) -> tuple[StageResultReference, FormalResultPlan]:
    """首次发布/续发唯一入口：intent 先落 SQLite，再走 R1–R5/W1–W7，绝不生成第二结果。

    ``advance_delivery_status=False`` 供组合层（S4.2）在正式正文与 manifest 登记后、
    生成归档产物前调用，先停在 ``PENDING_PUBLISH``（intent 仍按事实标 ``registered``），
    随后由 S4.2 按冻结表推进 ``PENDING_PUBLISH→PENDING_DELIVERY`` 或经 W1/W6 对账。
    """
    stage_value = coerce_measurement_stage(stage)
    # RB-B6：在读取 presence/intents 或任何写文件/manifest 前最前做完整性预检，原库零写零触。
    preflight = _preflight_integrity_guard(store, stage_task_id)
    if preflight is not None:
        reason, detail, _raw_status = preflight
        entry = _make_ledger_entry(
            stage_task_id, reason, handling_step="S4.1", detail=detail
        )
        _emit_ledger(ledger_sink, [entry])
        raise PublishIntentConflictError(
            f"发布被完整性只读保护拒绝（库/状态完整性预检未通过）: {detail}", reason_code=reason
        )

    presence = _read_presence(store, stage_task_id)
    if _is_retired_or_missing(presence):
        entry = _make_ledger_entry(stage_task_id, "stage_task_retired")
        _emit_ledger(ledger_sink, [entry])
        raise FormalPublishError("目标阶段任务已删除或存在墓碑，拒绝发布", reason_code="stage_task_retired")

    intents = store.read_publish_intents(stage_task_id)
    if any(item["status"] == "unresolved" for item in intents):
        reason = next(
            (str(item.get("reason")) for item in intents if item["status"] == "unresolved"),
            "publish_intent_unresolved",
        )
        raise PublishIntentConflictError(
            f"unresolved publish intent requires explicit reconciliation: {reason}",
            reason_code=reason,
        )

    non_unresolved = [item for item in intents if item["status"] in ("pending", "registered")]
    if len(non_unresolved) > 1:
        for item in non_unresolved:
            _safe_persist_unresolved_with_guard(
                store,
                stage_task_id,
                reason="multiple_publish_intents",
                operation_id=str(item["operation_id"]),
            )
        entry = _make_ledger_entry(stage_task_id, "multiple_publish_intents")
        _emit_ledger(ledger_sink, [entry])
        raise PublishIntentConflictError(
            "multiple publish intents exist for stage task", reason_code="multiple_publish_intents"
        )

    current_delivery = _current_delivery_status(store, stage_task_id)

    if non_unresolved:
        intent = non_unresolved[0]
        try:
            snapshot = store.read_formal_publish_snapshot(stage_task_id)
            plan = build_formal_result(snapshot)
        except (FormalResultBuildError, SourceRoundSelectionError) as error:
            reason = error.reason_code or "publish_rebuild_failed"
            _safe_persist_unresolved_with_guard(
                store,
                stage_task_id,
                reason=reason,
                operation_id=str(intent["operation_id"]),
            )
            entry = _make_ledger_entry(
                stage_task_id, reason, handling_step="S4.1",
                detail=f"R5 builder 重建失败: {error}",
            )
            _emit_ledger(ledger_sink, [entry])
            raise PublishIntentConflictError(
                "持久源轮次/点已不能重建 pending intent 正文",
                reason_code=reason,
            ) from error
        except ResumeStoreError as error:
            if _is_refusal_error(error):
                raise
            _publish_unrebuildable_conflict(
                store,
                stage_task_id,
                intent,
                _rebuild_failure_reason(error),
                f"续发快照读取/解析不可重建: {error}",
                ledger_sink,
            )
        if (
            plan.measurement_id != intent["measurement_id"]
            or plan.planned_sha256 != intent["planned_sha256"]
            or plan.size_bytes != intent["size_bytes"]
        ):
            _safe_persist_unresolved_with_guard(
                store,
                stage_task_id,
                reason="publish_digest_conflict",
                operation_id=str(intent["operation_id"]),
            )
            # NB-2：首次检测摘要/id/size 冲突转 unresolved 时必须先投递一次台账再抛错
            # （ledger_sink 是本入口唯一台账通道）；后续重试走上方已有 unresolved 分支
            # 安全非成功拒绝且不重复刷台账，避免无限重复 ledger。
            entry = _make_ledger_entry(
                stage_task_id, "publish_digest_conflict", handling_step="S4.1",
                detail="R5 续发重建正文的 measurement_id/planned_sha256/size_bytes 与 pending intent 预计算不符",
            )
            _emit_ledger(ledger_sink, [entry])
            raise PublishIntentConflictError(
                "pending publish intent no longer matches persisted measurement",
                reason_code="publish_digest_conflict",
            )
    else:
        # 首次准入：仅 PENDING_PUBLISH 可首次创建；后状态无 intent 只走 W 对账/repair，不生成第二结果。
        if current_delivery is not TaskDeliveryStatus.PENDING_PUBLISH:
            if current_delivery in (
                TaskDeliveryStatus.PENDING_DELIVERY,
                TaskDeliveryStatus.DELIVERY_FAILED,
                TaskDeliveryStatus.REPAIRING,
                TaskDeliveryStatus.DELIVERED,
            ):
                outcome = reconcile_publish_windows(
                    store,
                    repository,
                    stage_recorder,
                    stage_value,
                    stage_task_id,
                    None,
                    result_path=result_path,
                    extra_files=extra_files,
                    ledger_sink=ledger_sink,
                    hook=hook,
                )
                raise FormalPublishError(
                    f"阶段已处于 {current_delivery.value} 且无 intent：仅执行 W 对账（{outcome.window}），拒绝重新首次发布生成第二结果",
                    reason_code="stage_not_publishable",
                )
            raise FormalPublishError(
                f"首次发布只接受 PENDING_PUBLISH，当前为 {current_delivery.value}",
                reason_code="stage_not_publishable",
            )
        intent, plan_or_none = prepare_publish_intent(
            store,
            stage_task_id,
            document,
            operation_id=uuid4().hex,
            ledger_sink=ledger_sink,
        )
        if intent["status"] != "pending" or plan_or_none is None:
            reason = str(intent.get("reason") or "source_round_unresolved")
            entry = _make_ledger_entry(stage_task_id, reason, handling_step="S4.1")
            _emit_ledger(ledger_sink, [entry])
            raise PublishIntentConflictError(
                f"publish intent persisted as unresolved before visible output: {reason}",
                reason_code=reason,
            )
        plan = plan_or_none

    # 若已有 registered intent 且当前已完成对账（PENDING_DELIVERY 等），仍经 R1–R5 幂等核对正文/登记。
    recovered = recover_publish_intent(
        store,
        repository,
        stage_recorder,
        stage_value,
        stage_task_id,
        intent,
        result_path=result_path,
        extra_files=extra_files,
        ledger_sink=ledger_sink,
        hook=hook,
        advance_delivery_status=advance_delivery_status,
    )
    if not recovered.success or recovered.reference is None:
        raise PublishIntentConflictError(
            f"publish recovery {recovered.rule} refused success: {recovered.reason}",
            reason_code=recovered.reason or "publish_recovery_failed",
        )
    final_plan = recovered.plan if recovered.plan is not None else plan
    return recovered.reference, final_plan


__all__ = [
    "DETECTION_ENTRY",
    "PRECOMPUTED_INTENT_FIELDS",
    "FormalPublishError",
    "PublishIntentConflictError",
    "ReconciliationDecision",
    "ReconciliationFacts",
    "ReconciliationOutcome",
    "RecoveryDecision",
    "RecoveryOutcome",
    "classify_reconciliation_window",
    "classify_recovery_branch",
    "prepare_publish_intent",
    "publish_formal_result",
    "reconcile_publish_windows",
    "recover_publish_intent",
]
