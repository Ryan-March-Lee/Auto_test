"""S4.2 正式结果发布与交付产物生成组合链路。

本模块只做**组合调用**，不复制 S4.1 的序列化、R1–R5 或 W1–W7 分支实现：

- 正式正文与 ``source_rounds`` / 摘要 / ``measurement_id`` 由 S4.1 唯一
  :mod:`application.resume.formal_result_builder` 生成；
- 资格验证、intent 预计算/持久化、暂存与原子转正、R1–R5 恢复与 W1–W7 跨存储对账
  全部委托 S4.1 唯一实现 :mod:`application.resume.formal_publish_intent`；
- S4.2 在其后按固定顺序推进目标 ``stage_task_id`` 的交付链路：

```text
资格验证与 R1–R5 正式发布（首次发布不写 DELIVERED）
→ PENDING_PUBLISH → PENDING_DELIVERY（SqliteResumeStore）
→ manifest CSV/REPORT pending → ResultArchivalService/ArchiveArtifactGenerator 生成并 publish_artifact
→ 按 S1.1 冻结表更新目标 TaskDeliveryStatus（DELIVERED / DELIVERY_FAILED / REPAIRING）
```

隔离与安全约束：

- 所有 ``TaskDeliveryStatus``（含 ``delivery_reason``）写入只经
  ``store.transition_delivery_status``，且只作用于目标 ``stage_task_id``；同运行
  其它阶段任务的状态、intent、正式结果、manifest 产物记录与文件均不被本流程改动。
- 正式 JSON 只在 ``test_results/<stage>/<measurement_id>.json``；CSV 与报告只在
  ``runs/<run_id>/artifacts/<stage>.csv`` 与 ``<stage>_report.html``，经
  ``ResultArchivalService`` / ``ArchiveArtifactGenerator`` 生成并登记到 manifest。
- 本模块不导入 ``infrastructure``、``app``、Qt 或 ``analysis``；不创建 SQLite 库；
  墓碑/已删 ``stage_task_id``、``MEASURING`` 阶段任务与 ``W7`` 矛盾一律拒绝且不返回成功。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Mapping

from application.archival_service import (
    ArchivalRequestError,
    ResultArchivalService,
    _make_ledger_bridge,
    _precheck_stage_windows_with_s41,
)
from application.dto.archival import (
    ArchivalOutcome,
    ArchivalRequest,
    ArchivalStatus,
    StageArtifactRepairOutcome,
)
from application.dto.resume import DeliveryTransitionRequest
from application.ports.resume_store import ResumeStoreError
from application.ports.run_repository import RunRepositoryError
from application.ports.stage_result_repository import (
    StageResultError,
    StageResultReference,
)
from application.resume import formal_result_builder, formal_publish_intent
from application.resume.formal_publish_intent import (
    FormalPublishError,
    PublishIntentConflictError,
    ReconciliationOutcome,
    publish_formal_result,
    reconcile_publish_windows,
)
from application.resume.formal_result_builder import FormalResultPlan
from application.run_stages import RunStageRecorder, read_stage_result_reference
from domain.resume.models import (
    DELIVERY_CONFLICT_HANDLING_STEP,
    DELIVERY_CONFLICT_REASON,
    DeliveryFacts,
    TaskDeliveryStatus,
    parse_stage_task_id,
)
from domain.run.models import (
    AMPLIFIER_RESULT_PATH,
    DEFAULT_STAGE_NAMES,
    STAGE_AMPLIFIER,
    ArtifactKind,
    ArtifactStatus,
    RunManifest,
    StageStatus,
    default_stage_result_path,
)


__all__ = [
    "DELIVERY_CONFLICT_STEP",
    "StageFormalPublishOutcome",
    "StageFormalPublishService",
    "formal_result_builder",
    "formal_publish_intent",
    "plan_formal_result",
    "publish_formal_stage",
    "publish_resume_stage_delivery",
    "reconcile_stage_windows",
    "repair_formal_stage",
]


DELIVERY_CONFLICT_STEP = DELIVERY_CONFLICT_HANDLING_STEP
_DETECTION_ENTRY = "application.resume.formal_publish"
_LEDGER_OWNER = "S4.2 formal publish owner"
_TASK_DELIVERY_VALUES = frozenset(item.value for item in TaskDeliveryStatus)
_SCHEMA_REFUSAL_CODES = frozenset(
    {
        "version_unsupported",
        "schema_version_unsupported",
        "schema_version_missing",
        "schema_tables_missing",
        "store_not_found",
    }
)

_STAGE_SOURCE_PATHS = {
    STAGE_AMPLIFIER: AMPLIFIER_RESULT_PATH,
    "cable_loss": default_stage_result_path("cable_loss") or "",
    "driver_mapping": default_stage_result_path("driver_mapping") or "",
}


@dataclass(frozen=True)
class StageFormalPublishOutcome:
    """目标阶段任务一次发布/恢复/交付组合调用的结构化结果。"""

    stage_task_id: str
    run_id: str
    stage: str
    success: bool
    delivery_status: str | None = None
    formal_result_registered: bool = False
    source_result: str | None = None
    reference: StageResultReference | None = None
    plan: FormalResultPlan | None = None
    measurement_id: str | None = None
    planned_sha256: str | None = None
    archival_outcome: ArchivalOutcome | None = None
    repair_outcome: StageArtifactRepairOutcome | None = None
    reconciliation: ReconciliationOutcome | None = None
    window: str | None = None
    rule: str | None = None
    reason: str | None = None
    reason_code: str | None = None
    ledger_entries: tuple[Mapping[str, Any], ...] = ()

    def __post_init__(self) -> None:
        parse_stage_task_id(self.stage_task_id)
        if self.measurement_id is None and self.plan is not None:
            object.__setattr__(self, "measurement_id", self.plan.measurement_id)
        if self.planned_sha256 is None and self.plan is not None:
            object.__setattr__(self, "planned_sha256", self.plan.planned_sha256)
        if self.planned_sha256 is None and self.reference is not None:
            object.__setattr__(self, "planned_sha256", self.reference.sha256)
        if self.measurement_id is None and self.reference is not None:
            object.__setattr__(self, "measurement_id", self.reference.measurement_id)
        if self.stage not in DEFAULT_STAGE_NAMES:
            raise ValueError(f"未知阶段: {self.stage!r}")
        if not isinstance(self.success, bool) or not isinstance(
            self.formal_result_registered, bool
        ):
            raise ValueError("success/formal_result_registered 必须是布尔值")
        if not self.success and not (
            (isinstance(self.reason, str) and self.reason.strip())
            or (isinstance(self.reason_code, str) and self.reason_code.strip())
        ):
            object.__setattr__(self, "reason", self.reason or "formal_publish_not_successful")
        if self.success and self.delivery_status not in (None, TaskDeliveryStatus.DELIVERED.value):
            raise ValueError("success=True 时目标阶段 delivery_status 必须为 DELIVERED")


def _stage_source_path(stage: str) -> str:
    value = _STAGE_SOURCE_PATHS.get(stage)
    if not value:
        raise ValueError(f"阶段 {stage} 没有固定正式结果引用路径")
    return value


def plan_formal_result(store: Any, stage_task_id: str) -> FormalResultPlan:
    """直接交叉调用 S4.1 共享 builder 计算目标阶段的 canonical 正文与身份（只读）。"""
    snapshot = store.read_formal_publish_snapshot(stage_task_id)
    return formal_result_builder.build_formal_result(snapshot)


class StageFormalPublishService:
    """按 ``stage_task_id`` 隔离执行 S4.2 正式结果与交付产物组合发布。"""

    def __init__(
        self,
        *,
        runs: Any,
        archival: ResultArchivalService,
        stage_results: Any,
        store: Any | None = None,
        resume_store: Any | None = None,
        store_factory: Callable[[str], Any] | None = None,
        resume_store_factory: Callable[[str], Any] | None = None,
        stage_recorder: Any | None = None,
        ledger_sink: Callable[[Mapping[str, Any]], Any] | None = None,
        hook: Callable[[str, Mapping[str, Any]], Any] | None = None,
    ) -> None:
        if runs is None:
            raise TypeError("StageFormalPublishService 需要运行仓储 runs")
        if archival is None or not callable(getattr(archival, "archive", None)):
            raise TypeError("StageFormalPublishService 需要 ResultArchivalService")
        if stage_results is None:
            stage_results = getattr(stage_recorder, "stage_results", None)
        if stage_results is None:
            raise TypeError("StageFormalPublishService 需要阶段结果仓储 stage_results")
        self.runs = runs
        self.archival = archival
        self.stage_results = stage_results
        self._store = store if store is not None else resume_store
        self._store_factory = (
            store_factory if store_factory is not None else resume_store_factory
        )
        self._stage_recorder = stage_recorder
        self._ledger_sink = ledger_sink
        self._hook = hook
        # 实例级台账出口：即使未传外部 ledger_sink，拒绝/冲突台账仍保留在实例上可查。
        self.ledger_entries: list[dict[str, Any]] = []
        # 共享同一正式结果仓储给内嵌归档服务的前置事实核验，确保 W1/W2 指针核验一致。
        if getattr(archival, "_stage_results", None) is None and stage_results is not None:
            archival._stage_results = stage_results
        if getattr(archival, "_stage_recorder", None) is None and stage_recorder is not None:
            archival._stage_recorder = stage_recorder

    # -- 公开入口 -----------------------------------------------------------

    def publish(
        self,
        stage_task_id: str,
        *,
        retry_failed: bool = False,
        hook: Callable[[str, Mapping[str, Any]], Any] | None = None,
        ledger_sink: Callable[[Mapping[str, Any]], Any] | None = None,
        result_path: str | None = None,
        extra_files: Mapping[str, Any] | None = None,
        document: Mapping[str, Any] | None = None,
    ) -> StageFormalPublishOutcome:
        """执行 S4.2 组合发布：资格 → S4.1 原子发布/恢复 → 交付状态与产物归档。"""
        return self.publish_and_archive(
            stage_task_id,
            retry_failed=retry_failed,
            hook=hook,
            ledger_sink=ledger_sink,
            result_path=result_path,
            extra_files=extra_files,
            document=document,
        )

    def publish_and_archive(
        self,
        stage_task_id: str,
        *,
        retry_failed: bool = False,
        hook: Callable[[str, Mapping[str, Any]], Any] | None = None,
        ledger_sink: Callable[[Mapping[str, Any]], Any] | None = None,
        result_path: str | None = None,
        extra_files: Mapping[str, Any] | None = None,
        document: Mapping[str, Any] | None = None,
    ) -> StageFormalPublishOutcome:
        run_id, stage = parse_stage_task_id(stage_task_id)
        source_result = result_path or _stage_source_path(stage)
        effective_hook = hook if hook is not None else self._hook
        sink, ledger_collector = self._collecting_sink(ledger_sink)

        try:
            store = self._resolve_store(run_id)
        except FormalPublishError as error:
            self._emit_ledger(
                sink,
                stage_task_id,
                str(error.reason_code or "resume_store_open_failed"),
                detail=f"续测库打开/版本门禁拒绝，拒绝回退无库路径: {error}",
            )
            return self._non_success(
                stage_task_id,
                run_id,
                stage,
                reason=str(error),
                reason_code=str(error.reason_code or "resume_store_open_failed"),
                ledger_collector=ledger_collector,
            )
        if store is None:
            return self._legacy_manifest_only(
                run_id, stage, retry_failed=retry_failed
            )

        recorder = self._recorder_for(run_id)
        try:
            presence = self._read_presence(store, stage_task_id)
        except (ResumeStoreError, ValueError) as error:
            return self._non_success(
                stage_task_id,
                run_id,
                stage,
                reason=f"目标阶段存在性读取失败: {error}",
                reason_code="store_read_failed",
                ledger_collector=ledger_collector,
            )

        if not presence.get("exists") or presence.get("retired"):
            entry = self._emit_ledger(
                sink,
                stage_task_id,
                "stage_task_retired",
                detail="目标阶段任务行不存在或已进入墓碑表，拒绝发布/归档",
            )
            del entry
            return self._non_success(
                stage_task_id,
                run_id,
                stage,
                reason="目标阶段任务已删除或存在墓碑（stage_task_retired）",
                reason_code="stage_task_retired",
                delivery_status=presence.get("delivery_status"),
                ledger_collector=ledger_collector,
            )

        raw_status = self._current_delivery_raw(store, stage_task_id, presence)
        if raw_status not in _TASK_DELIVERY_VALUES:
            # 非法/未知状态交由 S4.1 唯一完整性预检与 W7 处理（只读保护 + unresolved + 台账）。
            outcome_w = self._safe_reconcile(
                store,
                recorder,
                stage,
                stage_task_id,
                source_result,
                extra_files,
                sink,
                effective_hook,
            )
            if outcome_w is not None:
                return self._from_reconciliation_failure(
                    stage_task_id,
                    run_id,
                    stage,
                    outcome_w,
                    ledger_collector,
                )
            return self._non_success(
                stage_task_id,
                run_id,
                stage,
                reason=f"未知 TaskDeliveryStatus: {raw_status}",
                reason_code="delivery_state_conflict",
                delivery_status=raw_status,
                window="W7",
                ledger_collector=ledger_collector,
            )

        current = TaskDeliveryStatus(raw_status)
        if current is TaskDeliveryStatus.MEASURING:
            # MEASURING 不进入发布/归档；不新增 intent 行以免干扰未完成删除语义。
            self._emit_ledger(
                sink,
                stage_task_id,
                "stage_not_publishable",
                detail="目标阶段 TaskDeliveryStatus.MEASURING，拒绝进入正式结果发布/归档",
            )
            return self._non_success(
                stage_task_id,
                run_id,
                stage,
                reason="阶段任务仍在测量中（MEASURING），拒绝发布与归档",
                reason_code="stage_not_publishable",
                delivery_status=current.value,
                ledger_collector=ledger_collector,
            )

        try:
            intents = self._read_intents(store, stage_task_id)
        except ResumeStoreError as error:
            code = str(getattr(error, "reason_code", None) or "store_read_failed")
            return self._non_success(
                stage_task_id,
                run_id,
                stage,
                reason=f"发布意图只读读取被拒绝（{code}）: {error}",
                reason_code=code,
                delivery_status=current.value,
                ledger_collector=ledger_collector,
            )
        if any(str(item.get("status")) == "unresolved" for item in intents):
            # 持久 unresolved 不回退、不改写正文，直接拒绝成功并登记台账。
            reason_text = next(
                (
                    str(item.get("reason"))
                    for item in intents
                    if str(item.get("status")) == "unresolved" and item.get("reason")
                ),
                "publish_intent_unresolved",
            )
            manifest = self.runs.load_manifest(run_id)
            registered, ref = self._manifest_reference(run_id, stage, manifest)
            self._emit_ledger(
                sink,
                stage_task_id,
                reason_text,
                detail="存在 unresolved publish intent，拒绝覆盖/重复生成正式结果",
            )
            return StageFormalPublishOutcome(
                stage_task_id=stage_task_id,
                run_id=run_id,
                stage=stage,
                success=False,
                delivery_status=current.value,
                formal_result_registered=registered,
                source_result=source_result if registered else None,
                reference=ref,
                reason=reason_text,
                reason_code=reason_text,
                window="W7",
                ledger_entries=tuple(ledger_collector),
            )

        if current is TaskDeliveryStatus.PENDING_PUBLISH:
            # B1 前置保护：在任何正文/intent/manifest result 写入与状态迁移之前，
            # 先经 S4.1 唯一分类器核验目标阶段现存 manifest artifact/intent/元数据事实。
            try:
                precheck_outcome = self._precheck_registered_windows(
                    store,
                    recorder,
                    stage,
                    stage_task_id,
                    source_result,
                    extra_files,
                    sink,
                    effective_hook,
                    ledger_collector,
                )
            except (OSError, RuntimeError, ValueError) as error:
                code = str(getattr(error, "reason_code", None) or "store_read_failed")
                if not ledger_collector:
                    self._emit_ledger(
                        sink,
                        stage_task_id,
                        code,
                        detail=f"S4.1 前置窗口事实核验未通过（未写正文/manifest/未改状态）: {error}",
                    )
                return self._non_success(
                    stage_task_id,
                    run_id,
                    stage,
                    reason=f"S4.1 前置窗口事实核验被拒绝（{code}）: {error}",
                    reason_code=code,
                    delivery_status=current.value,
                    ledger_collector=ledger_collector,
                )
            if precheck_outcome is not None:
                return precheck_outcome

            outcome = self._publish_from_pending_publish(
                store,
                recorder,
                stage,
                stage_task_id,
                source_result,
                document,
                extra_files,
                sink,
                ledger_collector,
                effective_hook,
            )
            if outcome is not None:
                return self._attach_plan_if_missing(store, stage_task_id, outcome)
            # 已推进到 PENDING_DELIVERY，继续交付 CSV/报告。
            current = TaskDeliveryStatus(self._current_delivery_raw(store, stage_task_id))
        else:
            # 非 PENDING_PUBLISH 直接交付/重试前：同样先经 S4.1 分类器核验 W7/R5，
            # 避免 _deliver_registered 内的 REPAIRING/retry 转换抢在冲突阻断之前。
            precheck_w = self._precheck_registered_windows(
                store,
                recorder,
                stage,
                stage_task_id,
                source_result,
                extra_files,
                sink,
                effective_hook,
                ledger_collector,
            )
            if precheck_w is not None:
                return precheck_w

        outcome = self._deliver_registered(
            store,
            recorder,
            run_id,
            stage,
            stage_task_id,
            source_result,
            current,
            retry_failed=retry_failed,
            result_path=result_path,
            extra_files=extra_files,
            hook=effective_hook,
            sink=sink,
            ledger_collector=ledger_collector,
        )
        return self._attach_plan_if_missing(store, stage_task_id, outcome)

    def reconcile(
        self,
        stage_task_id: str,
        *,
        hook: Callable[[str, Mapping[str, Any]], Any] | None = None,
        ledger_sink: Callable[[Mapping[str, Any]], Any] | None = None,
        result_path: str | None = None,
        extra_files: Mapping[str, Any] | None = None,
    ) -> ReconciliationOutcome:
        """直接委托 S4.1 ``reconcile_publish_windows`` 执行 W1–W7 跨存储对账。"""
        run_id, stage = parse_stage_task_id(stage_task_id)
        del run_id
        store = self._resolve_store_or_raise(stage_task_id)
        recorder = self._recorder_for(stage_task_id.rsplit(":", 1)[0])
        sink, _collector = self._collecting_sink(ledger_sink)
        return reconcile_publish_windows(
            store,
            self.stage_results,
            recorder,
            stage,
            stage_task_id,
            None,
            result_path=result_path or _stage_source_path(stage),
            extra_files=extra_files,
            ledger_sink=sink,
            hook=hook if hook is not None else self._hook,
        )

    def repair(
        self,
        stage_task_id: str,
        *,
        retry_failed: bool = True,
        ledger_sink: Callable[[Mapping[str, Any]], Any] | None = None,
    ) -> StageFormalPublishOutcome:
        """只修复目标 ``stage_task_id`` 对应正式结果的已登记产物并更新其交付状态。"""
        run_id, stage = parse_stage_task_id(stage_task_id)
        source_result = _stage_source_path(stage)
        sink, ledger_collector = self._collecting_sink(ledger_sink)
        store = self._resolve_store(run_id)
        if store is None:
            raise ArchivalRequestError(
                f"阶段任务 {stage_task_id} 没有续测库，请使用 repair_artifacts 入口"
            )
        presence = self._read_presence(store, stage_task_id)
        if not presence.get("exists") or presence.get("retired"):
            self._emit_ledger(
                sink, stage_task_id, "stage_task_retired", detail="repair 拒绝墓碑/已删目标"
            )
            return self._non_success(
                stage_task_id,
                run_id,
                stage,
                reason="目标阶段任务已删除或存在墓碑（stage_task_retired）",
                reason_code="stage_task_retired",
                delivery_status=presence.get("delivery_status"),
                ledger_collector=ledger_collector,
            )
        current_raw = self._current_delivery_raw(store, stage_task_id, presence)
        if current_raw == TaskDeliveryStatus.MEASURING.value:
            return self._non_success(
                stage_task_id,
                run_id,
                stage,
                reason="MEASURING 阶段任务拒绝 repair",
                reason_code="stage_not_publishable",
                delivery_status=current_raw,
                ledger_collector=ledger_collector,
            )

        recorder = self._recorder_for(run_id)
        try:
            repair_precheck = self._precheck_registered_windows(
                store,
                recorder,
                stage,
                stage_task_id,
                source_result,
                None,
                sink,
                None,
                ledger_collector,
            )
        except (OSError, RuntimeError, ValueError) as error:
            code = str(getattr(error, "reason_code", None) or "store_read_failed")
            if not ledger_collector:
                self._emit_ledger(
                    sink,
                    stage_task_id,
                    code,
                    detail=f"修复前置核验未通过（未写产物/未改状态）: {error}",
                )
            return self._non_success(
                stage_task_id,
                run_id,
                stage,
                reason=f"修复前置核验被拒绝（{code}）: {error}",
                reason_code=code,
                delivery_status=current_raw,
                ledger_collector=ledger_collector,
            )
        if repair_precheck is not None:
            return repair_precheck
        return self._deliver_registered(
            store,
            recorder,
            run_id,
            stage,
            stage_task_id,
            source_result,
            TaskDeliveryStatus(current_raw)
            if current_raw in _TASK_DELIVERY_VALUES
            else None,
            retry_failed=retry_failed,
            result_path=None,
            extra_files=None,
            hook=None,
            sink=sink,
            ledger_collector=ledger_collector,
            repair_only=True,
        )

    # -- 内部：发布/修复前置 S4.1 核验 ----------------------------------------

    def _precheck_registered_windows(
        self,
        store: Any,
        recorder: Any,
        stage: str,
        stage_task_id: str,
        source_result: str,
        extra_files: Mapping[str, Any] | None,
        sink: Callable[[Mapping[str, Any]], Any] | None,
        hook: Callable[[str, Mapping[str, Any]], Any] | None,
        ledger_collector: list[Mapping[str, Any]],
    ) -> StageFormalPublishOutcome | None:
        """全状态 S4.1 前置核验（覆盖 W1–W5 放行、W7/R5 与 unresolved 阻断）。

        委托共享前置核验器复用 S4.1 ``_collect_reconciliation_facts`` 与唯一纯分类器，
        命中 W7/R5 时由 S4.1 ``reconcile_publish_windows`` 执行器持久 ``unresolved`` 与台账，
        然后返回非成功结构化结果，原交付状态/正文/manifest/产物现场保持不变。
        """
        run_id, _stage = parse_stage_task_id(stage_task_id)
        refusal = _precheck_stage_windows_with_s41(
            store=store,
            runs=self.runs,
            stage=stage,
            stage_task_id=stage_task_id,
            stage_results=self.stage_results,
            stage_recorder=recorder,
            result_path=source_result,
            extra_files=extra_files,
            ledger_sink=sink,
            hook=hook,
        )
        if refusal is None:
            return None
        if refusal.reconciliation is not None:
            outcome = self._from_reconciliation_failure(
                stage_task_id,
                run_id,
                stage,
                refusal.reconciliation,
                ledger_collector,
            )
        else:
            outcome = self._non_success(
                stage_task_id,
                run_id,
                stage,
                reason=refusal.reason,
                reason_code=refusal.reason_code,
                delivery_status=(
                    refusal.delivery_status
                    if refusal.delivery_status is not None
                    else self._current_delivery_raw_safe(store, stage_task_id)
                ),
                window=refusal.window,
                ledger_collector=ledger_collector,
            )
        if not outcome.ledger_entries and refusal.ledger_entries:
            outcome = replace(outcome, ledger_entries=tuple(refusal.ledger_entries))
        return outcome

    def _publish_from_pending_publish(
        self,
        store: Any,
        recorder: Any,
        stage: str,
        stage_task_id: str,
        source_result: str,
        document: Mapping[str, Any] | None,
        extra_files: Mapping[str, Any] | None,
        sink: Callable[[Mapping[str, Any]], Any],
        ledger_collector: list[Mapping[str, Any]],
        hook: Callable[[str, Mapping[str, Any]], Any] | None,
    ) -> StageFormalPublishOutcome | None:
        """经 S4.1 唯一实现完成 R1–R5 与首次引用登记，然后推进到 ``PENDING_DELIVERY``。"""
        run_id = stage_task_id.rsplit(":", 1)[0]
        reference: StageResultReference | None = None
        plan: FormalResultPlan | None = None
        rule: str | None = None
        try:
            manifest_before = self.runs.load_manifest(run_id)
            registered_before, _ref_before = self._manifest_reference(
                run_id, stage, manifest_before
            )
            intents_before = self._read_intents(store, stage_task_id)
            has_active_intent = any(
                str(item.get("status")) in ("pending", "registered")
                for item in intents_before
            )
            if registered_before and not has_active_intent:
                # W1：manifest result 已登记而 SQLite 仍 PENDING_PUBLISH → S4.1 W1/W6 幂等补状态。
                outcome_w = reconcile_publish_windows(
                    store,
                    self.stage_results,
                    recorder,
                    stage,
                    stage_task_id,
                    None,
                    result_path=source_result,
                    extra_files=extra_files,
                    ledger_sink=sink,
                    hook=hook,
                )
                after_w_raw = self._current_delivery_raw(store, stage_task_id)
                if outcome_w.window in ("W7", "R5") or (
                    not outcome_w.success
                    and after_w_raw != TaskDeliveryStatus.PENDING_DELIVERY.value
                ):
                    return self._from_reconciliation_failure(
                        stage_task_id,
                        run_id,
                        stage,
                        outcome_w,
                        ledger_collector,
                        reference=_ref_before,
                    )
            else:
                # S4.1 资格验证 + intent + R1–R5 + manifest 引用登记；首次发布不写 DELIVERED。
                reference, plan = publish_formal_result(
                    store,
                    self.stage_results,
                    recorder,
                    stage,
                    stage_task_id,
                    document,
                    result_path=source_result,
                    extra_files=extra_files,
                    ledger_sink=sink,
                    hook=hook,
                    advance_delivery_status=False,
                )
                rule = "R_PUBLISH"
        except (FormalPublishError, StageResultError, ResumeStoreError, RunRepositoryError, OSError) as error:
            reason_code = getattr(error, "reason_code", None) or "formal_publish_rejected"
            reason_text = str(error).strip() or reason_code
            if not ledger_collector:
                self._emit_ledger(
                    sink,
                    stage_task_id,
                    str(reason_code),
                    detail=f"S4.1 发布/恢复非成功: {reason_text}",
                )
            current_raw = self._current_delivery_raw_safe(store, stage_task_id)
            registered_now, ref_now = False, None
            try:
                registered_now, ref_now = self._manifest_reference(
                    run_id, stage, self.runs.load_manifest(run_id)
                )
            except (OSError, RunRepositoryError):
                pass
            return StageFormalPublishOutcome(
                stage_task_id=stage_task_id,
                run_id=run_id,
                stage=stage,
                success=False,
                delivery_status=current_raw,
                formal_result_registered=registered_now,
                source_result=source_result if registered_now else None,
                reference=ref_now,
                reason=reason_text,
                reason_code=str(reason_code),
                window="W7",
                rule=rule,
                ledger_entries=tuple(ledger_collector),
            )

        current_raw = self._current_delivery_raw(store, stage_task_id)
        if current_raw == TaskDeliveryStatus.PENDING_PUBLISH.value:
            # 正式结果已登记（manifest + 身份已核验），才允许推进 PENDING_PUBLISH→PENDING_DELIVERY。
            registered_now, ref_now = self._manifest_reference(
                run_id, stage, self.runs.load_manifest(run_id)
            )
            if not registered_now:
                return self._non_success(
                    stage_task_id,
                    run_id,
                    stage,
                    reason="正式结果未登记到 manifest，拒绝推进 PENDING_DELIVERY",
                    reason_code="formal_result_not_registered",
                    delivery_status=current_raw,
                    ledger_collector=ledger_collector,
                )
            if reference is None:
                reference = ref_now
            # 二次防线：状态迁移前再次确认不存在交付产物记录；若存在先交 S4.1 分类对账，
            # 绝不先转 PENDING_DELIVERY 造成不可回退的窗口前移。
            if self._has_any_artifact_records(run_id, source_result):
                outcome_w = self._safe_reconcile(
                    store, recorder, stage, stage_task_id, source_result,
                    extra_files, sink, hook,
                )
                if outcome_w.window in ("W7", "R5"):
                    return self._from_reconciliation_failure(
                        stage_task_id, run_id, stage, outcome_w,
                        ledger_collector, reference=reference,
                    )
                self._emit_ledger(
                    sink,
                    stage_task_id,
                    DELIVERY_CONFLICT_REASON,
                    detail="PENDING_PUBLISH 迁移前发现已存在交付产物记录，保持原状态拒绝推进",
                )
                return self._non_success(
                    stage_task_id,
                    run_id,
                    stage,
                    reason="PENDING_PUBLISH 迁移前发现已存在交付产物记录，拒绝推进",
                    reason_code=DELIVERY_CONFLICT_REASON,
                    delivery_status=self._current_delivery_raw_safe(store, stage_task_id),
                    window=outcome_w.window or "W7",
                    formal_result_registered=True,
                    reference=reference,
                    ledger_collector=ledger_collector,
                )
            try:
                decision = store.transition_delivery_status(
                    DeliveryTransitionRequest(
                        stage_task_id=stage_task_id,
                        expected_current=TaskDeliveryStatus.PENDING_PUBLISH,
                        target=TaskDeliveryStatus.PENDING_DELIVERY,
                        facts=DeliveryFacts(
                            publish_eligibility_passed=True,
                            formal_result_registered=True,
                        ),
                    )
                )
            except (ResumeStoreError, ValueError) as error:
                self._emit_ledger(
                    sink,
                    stage_task_id,
                    "delivery_state_conflict",
                    detail=f"PENDING_PUBLISH→PENDING_DELIVERY 拒绝: {error}",
                )
                return self._non_success(
                    stage_task_id,
                    run_id,
                    stage,
                    reason=f"PENDING_PUBLISH→PENDING_DELIVERY 被拒绝: {error}",
                    reason_code="delivery_state_conflict",
                    delivery_status=self._current_delivery_raw_safe(store, stage_task_id),
                    formal_result_registered=True,
                    reference=reference,
                    plan=plan,
                    ledger_collector=ledger_collector,
                )
            if not decision.allowed:
                self._emit_ledger(
                    sink,
                    stage_task_id,
                    "delivery_state_conflict",
                    detail="PENDING_PUBLISH→PENDING_DELIVERY 转换未被冻结表允许",
                )
                return self._non_success(
                    stage_task_id,
                    run_id,
                    stage,
                    reason="PENDING_PUBLISH→PENDING_DELIVERY 转换未被允许",
                    reason_code="delivery_state_conflict",
                    delivery_status=self._current_delivery_raw_safe(store, stage_task_id),
                    formal_result_registered=True,
                    reference=reference,
                    plan=plan,
                    ledger_collector=ledger_collector,
                )
        del reference
        return None

    def _has_any_artifact_records(self, run_id: str, source_result: str) -> bool:
        manifest = self.runs.load_manifest(run_id)
        return any(
            manifest.find_artifact(kind, source_result=source_result) is not None
            for kind in (ArtifactKind.CSV, ArtifactKind.REPORT)
        )

    # -- 内部：已登记正式结果后的交付与恢复 -----------------------------------

    def _deliver_registered(
        self,
        store: Any,
        recorder: Any,
        run_id: str,
        stage: str,
        stage_task_id: str,
        source_result: str,
        current: TaskDeliveryStatus | None,
        *,
        retry_failed: bool,
        result_path: str | None,
        extra_files: Mapping[str, Any] | None,
        hook: Callable[[str, Mapping[str, Any]], Any] | None,
        sink: Callable[[Mapping[str, Any]], Any],
        ledger_collector: list[Mapping[str, Any]],
        repair_only: bool = False,
    ) -> StageFormalPublishOutcome:
        if current is None:
            return self._non_success(
                stage_task_id,
                run_id,
                stage,
                reason="无法识别的 TaskDeliveryStatus",
                reason_code="delivery_state_conflict",
                ledger_collector=ledger_collector,
            )

        manifest = self.runs.load_manifest(run_id)
        registered, reference = self._manifest_reference(run_id, stage, manifest)
        if not registered:
            # 未登记正式结果却处于 PENDING_PUBLISH（无 intent 续发）或 PENDING_DELIVERY/
            # DELIVERY_FAILED/REPAIRING/DELIVERED → 交 S4.1 W7 处理（只读保护 + unresolved）。
            if current is TaskDeliveryStatus.PENDING_PUBLISH and self._has_any_artifact_records(
                run_id, source_result
            ):
                pass
            elif current is TaskDeliveryStatus.PENDING_PUBLISH:
                return self._non_success(
                    stage_task_id,
                    run_id,
                    stage,
                    reason="正式结果尚未登记且无待续发 intent",
                    reason_code="formal_result_not_registered",
                    delivery_status=current.value,
                    ledger_collector=ledger_collector,
                )
            else:
                outcome_w = self._safe_reconcile(
                    store,
                    recorder,
                    stage,
                    stage_task_id,
                    source_result,
                    extra_files,
                    sink,
                    hook,
                )
                if outcome_w is not None:
                    return self._from_reconciliation_failure(
                        stage_task_id,
                        run_id,
                        stage,
                        outcome_w,
                        ledger_collector,
                    )
                return self._non_success(
                    stage_task_id,
                    run_id,
                    stage,
                    reason="正式结果未登记且非对账目标状态",
                    reason_code=DELIVERY_CONFLICT_REASON,
                    delivery_status=current.value,
                    ledger_collector=ledger_collector,
                )

        # 跨存储窗口状态收敛：严格经 S4.1 唯一执行器 reconcile_publish_windows（外部入口已完成
        # 前置 S4.1 分类核验，此处为已放行窗口的 S4.1 授权执行；S4.2 不再做私有窗口筛选或预转状态）。
        outcome_w: ReconciliationOutcome | None = self._safe_reconcile(
            store,
            recorder,
            stage,
            stage_task_id,
            source_result,
            extra_files,
            sink,
            hook,
        )
        if outcome_w is not None:
            window = outcome_w.window
            if window in ("W7", "R5"):
                return self._from_reconciliation_failure(
                    stage_task_id,
                    run_id,
                    stage,
                    outcome_w,
                    ledger_collector,
                    reference=reference if registered else None,
                )
            if outcome_w.delivery_status not in _TASK_DELIVERY_VALUES:
                return self._from_reconciliation_failure(
                    stage_task_id,
                    run_id,
                    stage,
                    outcome_w,
                    ledger_collector,
                )
            after_w = TaskDeliveryStatus(outcome_w.delivery_status)
            if window == "CONSISTENT" and after_w is TaskDeliveryStatus.DELIVERED:
                return StageFormalPublishOutcome(
                    stage_task_id=stage_task_id,
                    run_id=run_id,
                    stage=stage,
                    success=True,
                    delivery_status=TaskDeliveryStatus.DELIVERED.value,
                    formal_result_registered=True,
                    source_result=source_result,
                    reference=reference,
                    reconciliation=outcome_w,
                    window=window,
                    ledger_entries=tuple(ledger_collector),
                )
            current = after_w

        window = outcome_w.window if outcome_w is not None else None

        # 生成/修复编排：只调用本阶段（单阶段 archive / repair_stage_artifacts）。
        archival_outcome: ArchivalOutcome | None = None
        repair_outcome: StageArtifactRepairOutcome | None = None

        if current is TaskDeliveryStatus.DELIVERY_FAILED and retry_failed:
            blocker = self._retry_precheck_blocker(manifest, source_result)
            if blocker is not None:
                self._transition_store(
                    store,
                    stage_task_id,
                    TaskDeliveryStatus.DELIVERY_FAILED,
                    TaskDeliveryStatus.DELIVERY_FAILED,
                    DeliveryFacts(
                        explicit_retry_failed=True,
                        retry_failed_before_leaving=True,
                        delivery_reason=blocker,
                    ),
                    delivery_reason=blocker,
                )
                self._emit_ledger(
                    sink,
                    stage_task_id,
                    "delivery_retry_refused",
                    detail=f"显式 retry 在离开 DELIVERY_FAILED 前拒绝，保持 manifest failed: {blocker}",
                )
                return StageFormalPublishOutcome(
                    stage_task_id=stage_task_id,
                    run_id=run_id,
                    stage=stage,
                    success=False,
                    delivery_status=TaskDeliveryStatus.DELIVERY_FAILED.value,
                    formal_result_registered=registered,
                    source_result=source_result,
                    reference=reference,
                    reason=blocker,
                    reason_code="retry_precheck_failed",
                    window=window,
                    reconciliation=outcome_w,
                    ledger_entries=tuple(ledger_collector),
                )
            # 显式 retry 已具备能力：仅此处把目标阶段 DELIVERY_FAILED→PENDING_DELIVERY 一次。
            if self._current_delivery_raw_safe(store, stage_task_id) == TaskDeliveryStatus.DELIVERY_FAILED.value:
                self._transition_store(
                    store,
                    stage_task_id,
                    TaskDeliveryStatus.DELIVERY_FAILED,
                    TaskDeliveryStatus.PENDING_DELIVERY,
                    DeliveryFacts(explicit_retry_failed=True),
                )
            current = TaskDeliveryStatus.PENDING_DELIVERY

        if current is TaskDeliveryStatus.DELIVERY_FAILED:
            # 未显式 retry（含 W2 keep_status）：保持 DELIVERY_FAILED，不改 manifest failed 记录，
            # 不隐式重生成；如实从 manifest 构造产物状态与失败原因供调用方返回。
            archival_outcome = _manifest_archival_outcome(
                self.runs.load_manifest(run_id), stage, source_result
            )
        elif current in (
            TaskDeliveryStatus.PENDING_DELIVERY,
            TaskDeliveryStatus.REPAIRING,
        ):
            use_archive = current is TaskDeliveryStatus.PENDING_DELIVERY and not repair_only
            archive_failed = False
            if use_archive:
                try:
                    archival_outcome = self.archival._archive_locked(
                        ArchivalRequest(run_id=run_id, stage=stage),
                        retry_failed=retry_failed,
                        now=None,
                    )
                except (ArchivalRequestError, OSError, RunRepositoryError):
                    # completed 产物损坏导致拒绝复用时，同步已进入 REPAIRING；随后按修复处理。
                    self._transition_to_repairing_if_issue(
                        store, stage_task_id, run_id, source_result
                    )
                    archive_failed = True
                    current = TaskDeliveryStatus(
                        self._current_delivery_raw(store, stage_task_id)
                    )
            if (not use_archive) or archive_failed or current is TaskDeliveryStatus.REPAIRING:
                # 已由 S4.1 分类/执行器授权的编排内修复执行步（外层公开入口已完成 W7/R5 阻断），
                # 不把编排中途态作为全新外部输入重复预检落 unresolved。
                try:
                    repair_outcome = self.archival._repair_stage(
                        run_id,
                        stage,
                        retry_failed=retry_failed,
                        now=None,
                        manifest=self.runs.load_manifest(run_id),
                    )
                except (ArchivalRequestError, OSError, RunRepositoryError) as error:
                    self._emit_ledger(
                        sink,
                        stage_task_id,
                        "repair_failed",
                        detail=f"目标阶段产物修复抛出可预期异常: {error}",
                    )
        elif current is TaskDeliveryStatus.DELIVERED:
            if not self._deliverables_verified(run_id, source_result):
                try:
                    repair_outcome = self.archival._repair_stage(
                        run_id,
                        stage,
                        retry_failed=retry_failed,
                        now=None,
                        manifest=self.runs.load_manifest(run_id),
                    )
                except (ArchivalRequestError, OSError, RunRepositoryError) as error:
                    self._emit_ledger(
                        sink,
                        stage_task_id,
                        "repair_failed",
                        detail=f"DELIVERED 产物修复异常: {error}",
                    )
        elif current is TaskDeliveryStatus.MEASURING:
            return self._non_success(
                stage_task_id,
                run_id,
                stage,
                reason="MEASURING 阶段任务拒绝交付",
                reason_code="stage_not_publishable",
                delivery_status=TaskDeliveryStatus.MEASURING.value,
                ledger_collector=ledger_collector,
            )

        self._converge_delivery_status(
            store,
            stage_task_id,
            run_id,
            source_result,
            sink=sink,
            retry_failed=retry_failed,
            repair_attempted=(
                repair_outcome is not None or current is TaskDeliveryStatus.REPAIRING
            ),
        )

        presence_now = self._read_presence_safe(store, stage_task_id)
        if presence_now is not None and (
            not presence_now.get("exists") or presence_now.get("retired")
        ):
            self._emit_ledger(
                sink,
                stage_task_id,
                "stage_task_retired",
                detail="交付过程中目标阶段任务被删除或进入墓碑表，拒绝返回成功",
            )
            return self._non_success(
                stage_task_id,
                run_id,
                stage,
                reason="目标阶段任务已删除或存在墓碑（stage_task_retired）",
                reason_code="stage_task_retired",
                ledger_collector=ledger_collector,
            )

        final_raw = self._current_delivery_raw_safe(store, stage_task_id)
        success = final_raw == TaskDeliveryStatus.DELIVERED.value
        reason: str | None = None
        if not success:
            reason = self._non_delivery_reason(
                store, run_id, stage_task_id, source_result, archival_outcome, repair_outcome, outcome_w
            )
            self._emit_ledger(
                sink,
                stage_task_id,
                "delivery_not_completed",
                detail=f"S4.2 交付未完成（保持当前状态，不冒充成功）: {reason}",
            )
        reference_final = reference
        if reference_final is None and success:
            registered_now, reference_final = self._manifest_reference(
                run_id, stage, self.runs.load_manifest(run_id)
            )
            del registered_now
        return StageFormalPublishOutcome(
            stage_task_id=stage_task_id,
            run_id=run_id,
            stage=stage,
            success=success,
            delivery_status=final_raw,
            formal_result_registered=self._manifest_reference(
                run_id, stage, self.runs.load_manifest(run_id)
            )[0],
            source_result=source_result,
            reference=reference_final,
            archival_outcome=archival_outcome,
            repair_outcome=repair_outcome,
            reconciliation=outcome_w,
            window=window,
            reason=reason,
            reason_code=(
                None
                if success
                else (
                    "manifest_failed_artifact"
                    if final_raw == TaskDeliveryStatus.DELIVERY_FAILED.value
                    else "delivery_not_completed"
                )
            ),
            ledger_entries=tuple(ledger_collector),
        )

    def _legacy_manifest_only(
        self, run_id: str, stage: str, *, retry_failed: bool
    ) -> StageFormalPublishOutcome:
        """无续测库容器：正式结果已登记时走唯一 manifest 归档，不创建 SQLite 库。"""
        manifest = self.runs.load_manifest(run_id)
        registered, reference = self._manifest_reference(run_id, stage, manifest)
        if not registered:
            return StageFormalPublishOutcome(
                stage_task_id=f"{run_id}:{stage}",
                run_id=run_id,
                stage=stage,
                success=False,
                formal_result_registered=False,
                reason="旧运行该阶段尚无已登记正式结果",
                reason_code="formal_result_not_registered",
            )
        outcome = self.archival.archive(
            ArchivalRequest(run_id=run_id, stage=stage), retry_failed=retry_failed
        )
        source_result = outcome.formal_result_path or _stage_source_path(stage)
        success = (
            outcome.archive_status is ArchivalStatus.COMPLETED
            and outcome.csv.status is ArtifactStatus.COMPLETED
            and outcome.report.status is ArtifactStatus.COMPLETED
        )
        return StageFormalPublishOutcome(
            stage_task_id=f"{run_id}:{stage}",
            run_id=run_id,
            stage=stage,
            success=success,
            delivery_status=TaskDeliveryStatus.DELIVERED.value if success else None,
            formal_result_registered=True,
            source_result=source_result,
            reference=reference,
            archival_outcome=outcome,
            reason=None if success else "旧运行交付产物尚未全部完成",
        )

    # -- 辅助 ----------------------------------------------------------------

    def _retry_precheck_blocker(
        self, manifest: RunManifest, source_result: str
    ) -> str | None:
        generator = getattr(self.archival, "generator", None)
        supported = getattr(self.archival, "supported_kinds", frozenset())
        if generator is None or not callable(getattr(generator, "generate", None)):
            return "未装配产物生成端口，显式 retry 在离开 DELIVERY_FAILED 前拒绝"
        for kind in (ArtifactKind.CSV, ArtifactKind.REPORT):
            rec = manifest.find_artifact(kind, source_result=source_result)
            if (
                rec is not None
                and rec.status is ArtifactStatus.FAILED
                and kind not in supported
            ):
                return f"生成端口不支持 {kind.value} 产物，显式 retry 在离开 DELIVERY_FAILED 前拒绝"
        return None

    def _converge_delivery_status(
        self,
        store: Any,
        stage_task_id: str,
        run_id: str,
        source_result: str,
        *,
        sink: Callable[[Mapping[str, Any]], Any],
        retry_failed: bool,
        repair_attempted: bool,
    ) -> None:
        """对目标 ``stage_task_id`` 幂等收敛交付状态（只经 store.transition_delivery_status）。

        若内层 ``ResultArchivalService`` 已绑定同一 store 并完成状态推进，这里读到目标态后
        不再重复转换；若内层未绑定 store，则由本方法按同一冻结表补齐目标阶段状态。
        """
        current_raw = self._current_delivery_raw_safe(store, stage_task_id)
        if current_raw not in _TASK_DELIVERY_VALUES:
            return
        current = TaskDeliveryStatus(current_raw)
        if current in (TaskDeliveryStatus.MEASURING, TaskDeliveryStatus.PENDING_PUBLISH):
            return
        manifest = self.runs.load_manifest(run_id)
        csv_rec, report_rec = self._manifest_artifact_records(manifest, source_result)
        registered = self._manifest_reference(run_id, stage_task_id.rsplit(":", 1)[1], manifest)[0]
        all_completed = (
            csv_rec is not None
            and csv_rec.status is ArtifactStatus.COMPLETED
            and report_rec is not None
            and report_rec.status is ArtifactStatus.COMPLETED
        )
        files_verified = all_completed and self._records_files_verified(
            run_id, csv_rec, report_rec
        )
        issue_reason = self._completed_issue_reason(run_id, manifest, source_result)
        has_completed_record = any(
            rec is not None and rec.status is ArtifactStatus.COMPLETED
            for rec in (csv_rec, report_rec)
        )
        has_failed = any(
            rec is not None and rec.status is ArtifactStatus.FAILED
            for rec in (csv_rec, report_rec)
        )
        first_failed_reason = next(
            (
                rec.error
                for rec in (csv_rec, report_rec)
                if rec is not None and rec.status is ArtifactStatus.FAILED and rec.error
            ),
            None,
        )

        if current is TaskDeliveryStatus.DELIVERED:
            if issue_reason is not None:
                self._transition_store(
                    store,
                    stage_task_id,
                    TaskDeliveryStatus.DELIVERED,
                    TaskDeliveryStatus.REPAIRING,
                    DeliveryFacts(
                        formal_result_registered=True,
                        completed_artifact_issue=True,
                        explicit_repair=True,
                        delivery_reason=issue_reason,
                    ),
                    delivery_reason=issue_reason,
                )
                current = TaskDeliveryStatus.REPAIRING
            else:
                return

        if current is TaskDeliveryStatus.PENDING_DELIVERY:
            if issue_reason is not None and has_completed_record:
                self._transition_store(
                    store,
                    stage_task_id,
                    TaskDeliveryStatus.PENDING_DELIVERY,
                    TaskDeliveryStatus.REPAIRING,
                    DeliveryFacts(
                        formal_result_registered=True,
                        completed_artifact_issue=True,
                        explicit_repair=True,
                        delivery_reason=issue_reason,
                    ),
                    delivery_reason=issue_reason,
                )
                current = TaskDeliveryStatus.REPAIRING
            elif has_failed:
                reason = first_failed_reason or "manifest_failed_artifact"
                self._transition_store(
                    store,
                    stage_task_id,
                    TaskDeliveryStatus.PENDING_DELIVERY,
                    TaskDeliveryStatus.DELIVERY_FAILED,
                    DeliveryFacts(
                        manifest_failed_artifact=True,
                        delivery_failure=True,
                        delivery_reason=reason,
                    ),
                    delivery_reason=reason,
                )
                return
            elif all_completed and files_verified and registered:
                self._transition_store(
                    store,
                    stage_task_id,
                    TaskDeliveryStatus.PENDING_DELIVERY,
                    TaskDeliveryStatus.DELIVERED,
                    DeliveryFacts(
                        formal_result_registered=True,
                        csv_completed=True,
                        report_completed=True,
                        artifact_files_verified=True,
                    ),
                )
                return
            else:
                return

        if current is TaskDeliveryStatus.DELIVERY_FAILED:
            # DELIVERY_FAILED 绝不进入 REPAIRING。
            return

        if current is TaskDeliveryStatus.REPAIRING:
            if files_verified and registered:
                self._transition_store(
                    store,
                    stage_task_id,
                    TaskDeliveryStatus.REPAIRING,
                    TaskDeliveryStatus.DELIVERED,
                    DeliveryFacts(repair_verified=True),
                )
            elif repair_attempted:
                reason = (
                    issue_reason
                    or first_failed_reason
                    or "repair_artifacts_digest_or_status_unverified"
                )
                self._transition_store(
                    store,
                    stage_task_id,
                    TaskDeliveryStatus.REPAIRING,
                    TaskDeliveryStatus.REPAIRING,
                    DeliveryFacts(repair_failed=True, delivery_reason=reason),
                    delivery_reason=reason,
                )
                self._emit_ledger(
                    sink,
                    stage_task_id,
                    "repair_failed",
                    detail=f"修复未通过校验，保持 REPAIRING 并持久原因: {reason}",
                )

    def _records_files_verified(
        self, run_id: str, csv_rec: Any, report_rec: Any
    ) -> bool:
        for rec in (csv_rec, report_rec):
            if rec is None or rec.status is not ArtifactStatus.COMPLETED:
                return False
            try:
                self.runs.verify_artifact(run_id, rec)
            except (OSError, ValueError, KeyError):
                return False
        return True

    @staticmethod
    def _read_presence_safe(store: Any, stage_task_id: str) -> Mapping[str, Any] | None:
        try:
            return StageFormalPublishService._read_presence(store, stage_task_id)
        except (ResumeStoreError, ValueError, KeyError, AttributeError):
            return None

    def _attach_plan_if_missing(
        self,
        store: Any,
        stage_task_id: str,
        outcome: StageFormalPublishOutcome,
    ) -> StageFormalPublishOutcome:
        if outcome.plan is not None:
            return outcome
        try:
            plan = plan_formal_result(store, stage_task_id)
            return replace(outcome, plan=plan)
        except (FormalPublishError, ValueError, KeyError, ResumeStoreError):
            return outcome

    def _transition_to_repairing_if_issue(
        self, store: Any, stage_task_id: str, run_id: str, source_result: str
    ) -> None:
        current_raw = self._current_delivery_raw_safe(store, stage_task_id)
        if current_raw not in (
            TaskDeliveryStatus.PENDING_DELIVERY.value,
            TaskDeliveryStatus.DELIVERED.value,
            TaskDeliveryStatus.REPAIRING.value,
        ):
            return
        manifest = self.runs.load_manifest(run_id)
        reason = self._completed_issue_reason(run_id, manifest, source_result)
        if reason is None or current_raw == TaskDeliveryStatus.REPAIRING.value:
            return
        self._transition_store(
            store,
            stage_task_id,
            TaskDeliveryStatus(current_raw),
            TaskDeliveryStatus.REPAIRING,
            DeliveryFacts(
                formal_result_registered=True,
                completed_artifact_issue=True,
                explicit_repair=True,
                delivery_reason=reason,
            ),
            delivery_reason=reason,
        )

    def _transition_store(
        self,
        store: Any,
        stage_task_id: str,
        current: TaskDeliveryStatus,
        target: TaskDeliveryStatus,
        facts: DeliveryFacts,
        *,
        delivery_reason: str | None = None,
    ) -> bool:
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
        except (ResumeStoreError, ValueError):
            return False
        return bool(decision.allowed)

    def _safe_reconcile(
        self,
        store: Any,
        recorder: Any,
        stage: str,
        stage_task_id: str,
        source_result: str,
        extra_files: Mapping[str, Any] | None,
        sink: Callable[[Mapping[str, Any]], Any] | None,
        hook: Callable[[str, Mapping[str, Any]], Any] | None,
    ) -> ReconciliationOutcome | None:
        return reconcile_publish_windows(
            store,
            self.stage_results,
            recorder,
            stage,
            stage_task_id,
            None,
            result_path=source_result,
            extra_files=extra_files,
            ledger_sink=sink,
            hook=hook,
        )

    def _from_reconciliation_failure(
        self,
        stage_task_id: str,
        run_id: str,
        stage: str,
        outcome_w: ReconciliationOutcome,
        ledger_collector: list[Mapping[str, Any]],
        *,
        reference: StageResultReference | None = None,
    ) -> StageFormalPublishOutcome:
        del reference
        registered, ref_now = False, None
        try:
            registered, ref_now = self._manifest_reference(
                run_id, stage, self.runs.load_manifest(run_id)
            )
        except (OSError, RunRepositoryError):
            pass
        return StageFormalPublishOutcome(
            stage_task_id=stage_task_id,
            run_id=run_id,
            stage=stage,
            success=False,
            delivery_status=str(outcome_w.delivery_status),
            formal_result_registered=registered,
            source_result=_stage_source_path(stage) if registered else None,
            reference=ref_now,
            reconciliation=outcome_w,
            window=outcome_w.window,
            reason=outcome_w.reason or "reconcile_publish_windows 返回非成功",
            reason_code=outcome_w.reason or DELIVERY_CONFLICT_REASON,
            ledger_entries=tuple(ledger_collector) or tuple(outcome_w.ledger_entries),
        )

    def _non_success(
        self,
        stage_task_id: str,
        run_id: str,
        stage: str,
        *,
        reason: str,
        reason_code: str,
        delivery_status: str | None = None,
        formal_result_registered: bool = False,
        reference: StageResultReference | None = None,
        plan: FormalResultPlan | None = None,
        window: str | None = None,
        ledger_collector: list[Mapping[str, Any]] | None = None,
    ) -> StageFormalPublishOutcome:
        return StageFormalPublishOutcome(
            stage_task_id=stage_task_id,
            run_id=run_id,
            stage=stage,
            success=False,
            delivery_status=delivery_status,
            formal_result_registered=formal_result_registered,
            reference=reference,
            plan=plan,
            window=window,
            reason=reason,
            reason_code=reason_code,
            ledger_entries=tuple(ledger_collector or ()),
        )

    def _non_delivery_reason(
        self,
        store: Any,
        run_id: str,
        stage_task_id: str,
        source_result: str,
        archival_outcome: ArchivalOutcome | None,
        repair_outcome: StageArtifactRepairOutcome | None,
        outcome_w: ReconciliationOutcome | None,
    ) -> str:
        del run_id, store
        if repair_outcome is not None and repair_outcome.failures:
            return "; ".join(
                f"{f.kind.value}: {f.reason}" for f in repair_outcome.failures
            )
        if archival_outcome is not None:
            failed = [
                f"{item.kind.value}: {item.reason}"
                for item in archival_outcome.artifacts
                if item.status is ArtifactStatus.FAILED and item.reason
            ]
            if failed:
                return "; ".join(failed)
            pending = [
                item.kind.value
                for item in archival_outcome.artifacts
                if item.status is ArtifactStatus.PENDING
            ]
            if pending:
                return "交付产物尚未完成: " + ", ".join(pending)
        del stage_task_id, source_result, outcome_w
        return "目标阶段 TaskDeliveryStatus 未达 DELIVERED"

    def _deliverables_verified(self, run_id: str, source_result: str) -> bool:
        manifest = self.runs.load_manifest(run_id)
        csv_rec, report_rec = self._manifest_artifact_records(manifest, source_result)
        for rec in (csv_rec, report_rec):
            if rec is None or rec.status is not ArtifactStatus.COMPLETED:
                return False
            try:
                self.runs.verify_artifact(run_id, rec)
            except (OSError, ValueError, KeyError):
                return False
        return True

    def _completed_issue_reason(
        self, run_id: str, manifest: RunManifest, source_result: str
    ) -> str | None:
        reasons: list[str] = []
        csv_rec, report_rec = self._manifest_artifact_records(manifest, source_result)
        for kind, rec in (
            (ArtifactKind.CSV, csv_rec),
            (ArtifactKind.REPORT, report_rec),
        ):
            if rec is None or rec.status is not ArtifactStatus.COMPLETED:
                continue
            try:
                self.runs.verify_artifact(run_id, rec)
            except (OSError, ValueError, KeyError) as error:
                reasons.append(
                    f"{kind.value} completed 文件缺失或摘要异常: {error or type(error).__name__}"
                )
        return "; ".join(reasons) if reasons else None

    @staticmethod
    def _manifest_artifact_records(
        manifest: RunManifest, source_result: str
    ) -> tuple[Any | None, Any | None]:
        return (
            manifest.find_artifact(ArtifactKind.CSV, source_result=source_result),
            manifest.find_artifact(ArtifactKind.REPORT, source_result=source_result),
        )

    def _manifest_reference(
        self, run_id: str, stage: str, manifest: RunManifest
    ) -> tuple[bool, StageResultReference | None]:
        try:
            record = manifest.stage(stage)
        except KeyError:
            return False, None
        if record.status is not StageStatus.COMPLETED or not record.result:
            return False, None
        read_json = getattr(self.runs, "read_run_json", None)
        if callable(read_json):
            try:
                pointer_doc = read_json(run_id, record.result)
            except (OSError, ValueError, KeyError, TypeError):
                return True, None
            try:
                ref = read_stage_result_reference(pointer_doc)
            except (ValueError, TypeError):
                ref = None
            return True, ref
        return True, None

    def _recorder_for(self, run_id: str) -> Any:
        candidate = self._stage_recorder
        if candidate is not None and getattr(candidate, "run_id", run_id) == run_id:
            return candidate
        return RunStageRecorder(self.runs, run_id, stage_results=self.stage_results)

    def _resolve_store(self, run_id: str) -> Any | None:
        if self._store is not None:
            return self._store
        if self._store_factory is None:
            return None
        # 不创建 SQLite 库：若运行布局明确提供 resume_store_path 且文件不存在，则不打开；
        # 但库文件一旦实际存在，工厂打开失败或返回空必须 fail-closed，绝不按无库旧运行回退。
        layout_fn = getattr(self.runs, "layout", None)
        db_path: Path | None = None
        if callable(layout_fn):
            try:
                layout = layout_fn(run_id)
                raw_db_path = getattr(layout, "resume_store_path", None)
                db_path = Path(raw_db_path) if raw_db_path is not None else None
            except (OSError, ValueError, KeyError) as error:
                raise FormalPublishError(
                    f"运行 {run_id} 的续测库布局读取失败: {error}",
                    reason_code="resume_store_layout_unavailable",
                ) from error
            if db_path is not None and not db_path.is_file():
                return None
        try:
            store = self._store_factory(run_id)
        except (OSError, RuntimeError, ValueError) as error:
            code = str(getattr(error, "reason_code", None) or "resume_store_open_failed")
            raise FormalPublishError(
                f"运行 {run_id} 的续测库打开失败（{code}）: {error}",
                reason_code=code,
            ) from error
        if store is None:
            if db_path is not None and db_path.is_file():
                raise FormalPublishError(
                    f"运行 {run_id} 的续测库文件存在但工厂返回空",
                    reason_code="resume_store_open_failed",
                )
            return None
        lister = getattr(store, "list_tasks", None)
        if callable(lister):
            try:
                lister()
            except ResumeStoreError as error:
                code = str(getattr(error, "reason_code", None) or "store_read_failed")
                raise FormalPublishError(
                    f"运行 {run_id} 的续测库读取/schema 门禁拒绝（{code}）: {error}",
                    reason_code=code,
                ) from error
        return store

    def _resolve_store_or_raise(self, stage_task_id: str) -> Any:
        run_id = stage_task_id.rsplit(":", 1)[0]
        store = self._resolve_store(run_id)
        if store is None:
            raise FormalPublishError(
                f"未提供阶段 {stage_task_id} 的续测存档 store",
                reason_code="resume_store_required",
            )
        return store

    @staticmethod
    def _read_presence(store: Any, stage_task_id: str) -> Mapping[str, Any]:
        reader = getattr(store, "read_stage_task_presence", None)
        if callable(reader):
            return reader(stage_task_id)
        summary = store.read_summary(stage_task_id)
        return {
            "exists": True,
            "retired": False,
            "delivery_status": summary.delivery_status.value,
        }

    @staticmethod
    def _current_delivery_raw(
        store: Any, stage_task_id: str, presence: Mapping[str, Any] | None = None
    ) -> str:
        if hasattr(store, "read_summary"):
            try:
                summary = store.read_summary(stage_task_id)
                value = summary.delivery_status
                return value.value if isinstance(value, TaskDeliveryStatus) else str(value)
            except (ResumeStoreError, ValueError, KeyError):
                pass
        info = presence if presence is not None else store.read_stage_task_presence(stage_task_id)
        return str(info.get("delivery_status") or "")

    @classmethod
    def _current_delivery_raw_safe(cls, store: Any, stage_task_id: str) -> str | None:
        try:
            return cls._current_delivery_raw(store, stage_task_id)
        except (ResumeStoreError, ValueError, KeyError, AttributeError):
            return None

    @staticmethod
    def _read_intents(store: Any, stage_task_id: str) -> tuple[Mapping[str, Any], ...]:
        reader = getattr(store, "read_publish_intents", None)
        if not callable(reader):
            return ()
        return tuple(reader(stage_task_id))

    def _collecting_sink(
        self, ledger_sink: Callable[[Mapping[str, Any]], Any] | None
    ) -> tuple[Callable[[Mapping[str, Any]], None], list[Mapping[str, Any]]]:
        collected: list[Mapping[str, Any]] = []

        def _sink(entry: Mapping[str, Any]) -> None:
            copied = dict(entry)
            collected.append(copied)
            self.ledger_entries.append(copied)
            if ledger_sink is not None and ledger_sink is not self._ledger_sink:
                ledger_sink(copied)
            if self._ledger_sink is not None and self._ledger_sink is not ledger_sink:
                self._ledger_sink(copied)

        return _sink, collected

    @staticmethod
    def _emit_ledger(
        sink: Callable[[Mapping[str, Any]], Any], stage_task_id: str, reason: str, *, detail: str
    ) -> Mapping[str, Any]:
        entry: dict[str, Any] = {
            "stage_task_id": stage_task_id,
            "reason": reason,
            "detection_entry": _DETECTION_ENTRY,
            "handling_step": DELIVERY_CONFLICT_STEP,
            "responsible": _LEDGER_OWNER,
            "detail": detail,
            "ledger_required": True,
        }
        sink(entry)
        return entry


# -- 函数式便捷入口 -----------------------------------------------------------


def publish_formal_stage(
    store: Any,
    runs: Any,
    stage_results: Any,
    archival: ResultArchivalService,
    stage_task_id: str,
    *,
    stage_recorder: Any | None = None,
    ledger_sink: Callable[[Mapping[str, Any]], Any] | None = None,
    hook: Callable[[str, Mapping[str, Any]], Any] | None = None,
    retry_failed: bool = False,
    result_path: str | None = None,
) -> StageFormalPublishOutcome:
    """以目标 ``stage_task_id`` 执行一次 S4.2 组合发布与归档。"""
    service = StageFormalPublishService(
        runs=runs,
        archival=archival,
        stage_results=stage_results,
        store=store,
        stage_recorder=stage_recorder,
        ledger_sink=ledger_sink,
        hook=hook,
    )
    return service.publish_and_archive(
        stage_task_id, retry_failed=retry_failed, result_path=result_path
    )


def reconcile_stage_windows(
    store: Any,
    runs: Any,
    stage_results: Any,
    stage_task_id: str,
    *,
    stage_recorder: Any | None = None,
    ledger_sink: Callable[[Mapping[str, Any]], Any] | None = None,
    hook: Callable[[str, Mapping[str, Any]], Any] | None = None,
) -> ReconciliationOutcome:
    """委托 S4.1 W1–W7 对账目标 ``stage_task_id``。"""
    service = StageFormalPublishService(
        runs=runs,
        archival=ResultArchivalService(runs=runs),
        stage_results=stage_results,
        store=store,
        stage_recorder=stage_recorder,
        ledger_sink=ledger_sink,
        hook=hook,
    )
    return service.reconcile(stage_task_id)


def repair_formal_stage(
    store: Any,
    runs: Any,
    stage_results: Any,
    archival: ResultArchivalService,
    stage_task_id: str,
    *,
    stage_recorder: Any | None = None,
    ledger_sink: Callable[[Mapping[str, Any]], Any] | None = None,
    retry_failed: bool = True,
) -> StageFormalPublishOutcome:
    """只修复目标 ``stage_task_id`` 阶段的交付产物并同步其 ``TaskDeliveryStatus``。"""
    service = StageFormalPublishService(
        runs=runs,
        archival=archival,
        stage_results=stage_results,
        store=store,
        stage_recorder=stage_recorder,
        ledger_sink=ledger_sink,
    )
    return service.repair(stage_task_id, retry_failed=retry_failed)


def publish_resume_stage_delivery(
    *,
    store: Any,
    runs: Any,
    stage_results: Any,
    stage_recorder: Any,
    archival_service: ResultArchivalService | None,
    stage: str,
    stage_task_id: str,
    result_path: str | None = None,
    ledger_sink: Callable[[Mapping[str, Any]], Any] | None = None,
) -> tuple[StageResultReference, FormalResultPlan, ArchivalOutcome | None]:
    """测量用例续测完成边界共用入口：S4.2 组合发布 + 唯一权威归档。

    - 两种模式都在写正文/intent/manifest 或状态推进前，先经 S4.1 唯一事实采集与分类器
      前置核验：命中 ``W7``/``R5`` 或未解 ``unresolved`` 时，由 S4.1 执行器持久
      ``unresolved`` 并登记台账后抛 ``PublishIntentConflictError``，绝不返回成功 ``(ref, plan, None)``。
    - ``archival_service is None``：干净兼容路径保留 S4.1 ``publish_formal_result``
      行为（停在 ``PENDING_PUBLISH``、intent ``registered``），供纯 S4.1 调用方使用；
    - ``archival_service`` 已装配：调用 S4.2 组合链路推进到 ``DELIVERED`` 或登记失败。
      正式 JSON 已登记但 CSV/报告失败时**不抛出测量失败**，通过返回的
      ``ArchivalOutcome``（``last_archival_outcome``）如实暴露失败产物。
    """
    manifest_path = result_path or _stage_source_path(stage)
    if archival_service is None:
        bridge, collected = _make_ledger_bridge(ledger_sink)
        refusal = _precheck_stage_windows_with_s41(
            store=store,
            runs=runs,
            stage=stage,
            stage_task_id=stage_task_id,
            stage_results=stage_results,
            stage_recorder=stage_recorder,
            result_path=manifest_path,
            ledger_sink=bridge,
        )
        if refusal is not None:
            reason_text = refusal.reason or refusal.reason_code
            error = PublishIntentConflictError(
                f"目标阶段 {stage_task_id} 发布被 S4.1 前置冲突保护拒绝（未写正文/manifest/未改状态）: {reason_text}",
                reason_code=refusal.reason_code or DELIVERY_CONFLICT_REASON,
            )
            error.ledger_entries = tuple(refusal.ledger_entries or tuple(collected))
            raise error
        try:
            ref, plan = publish_formal_result(
                store,
                stage_results,
                stage_recorder,
                stage,
                stage_task_id,
                None,
                result_path=result_path,
                advance_delivery_status=False,
                ledger_sink=bridge,
            )
        except FormalPublishError as error:
            if not getattr(error, "ledger_entries", None):
                if not collected:
                    fallback_reason = str(error.reason_code or "formal_publish_rejected")
                    bridge(
                        formal_publish_intent._make_ledger_entry(
                            stage_task_id,
                            fallback_reason,
                            handling_step="S4.1",
                            detail=f"S4.1 发布拒绝（未进入归档推进）: {error}",
                        )
                    )
                error.ledger_entries = tuple(collected)
            raise
        return ref, plan, None

    runs_repo = runs if runs is not None else archival_service.runs
    effective_ledger_sink = (
        ledger_sink if ledger_sink is not None else getattr(archival_service, "_ledger_sink", None)
    )
    service = StageFormalPublishService(
        runs=runs_repo,
        archival=archival_service,
        stage_results=stage_results,
        store=store,
        stage_recorder=stage_recorder,
        ledger_sink=effective_ledger_sink,
    )
    outcome = service.publish_and_archive(stage_task_id, result_path=manifest_path)
    # 严格区分 S4.1 W7/R5 冲突（抛 PublishIntentConflictError）与正常 W2 DELIVERY_FAILED
    # （保持 DELIVERY_FAILED、intent registered、不 retry、返回含 failed 原因的 ArchivalOutcome）。
    is_w2_delivery_failed = (
        outcome.delivery_status == TaskDeliveryStatus.DELIVERY_FAILED.value
        and outcome.formal_result_registered
        and outcome.window not in ("W7", "R5")
    )
    if not outcome.success and not is_w2_delivery_failed and (
        outcome.window in ("W7", "R5")
        or (outcome.archival_outcome is None and outcome.repair_outcome is None)
    ):
        error = PublishIntentConflictError(
            f"目标阶段 {stage_task_id} 发布/交付被冲突保护拒绝"
            f"（window={outcome.window}, status={outcome.delivery_status}）: {outcome.reason or ''}",
            reason_code=outcome.reason_code or DELIVERY_CONFLICT_REASON,
        )
        error.ledger_entries = tuple(outcome.ledger_entries)
        raise error
    if outcome.plan is None:
        raise FormalPublishError(
            f"目标阶段 {stage_task_id} 未生成正式结果计划: {outcome.reason or ''}",
            reason_code=outcome.reason_code or "formal_publish_rejected",
        )
    plan = outcome.plan
    if not outcome.formal_result_registered:
        raise PublishIntentConflictError(
            f"目标阶段 {stage_task_id} 正式发布被拒绝: {outcome.reason or outcome.reason_code}",
            reason_code=outcome.reason_code or "formal_publish_rejected",
        )
    reference = outcome.reference
    if reference is None:
        manifest = runs_repo.load_manifest(str(plan.document["run_id"]))
        registered, reference = service._manifest_reference(
            str(plan.document["run_id"]), stage, manifest
        )
        if not registered or reference is None:
            raise FormalPublishError(
                f"目标阶段 {stage_task_id} 引用未在 manifest 登记",
                reason_code="formal_result_not_registered",
            )
    archival_outcome = outcome.archival_outcome
    if archival_outcome is None:
        # 交付失败发生在产物生成前（如 REPAIRING）：从当前 manifest 构造真实摘要。
        manifest = runs_repo.load_manifest(str(plan.document["run_id"]))
        archival_outcome = _manifest_archival_outcome(
            manifest, stage, manifest_path
        )
    return reference, plan, archival_outcome


def _manifest_archival_outcome(
    manifest: RunManifest, stage: str, source_result: str
) -> ArchivalOutcome:
    from application.dto.archival import (
        ArchivalTestStatus,
        ArchivedArtifact,
    )

    items: list[ArchivedArtifact] = []
    for kind in (ArtifactKind.CSV, ArtifactKind.REPORT):
        rec = manifest.find_artifact(kind, source_result=source_result)
        if rec is None:
            items.append(ArchivedArtifact.pending(kind))
        elif rec.status is ArtifactStatus.COMPLETED and rec.path:
            items.append(ArchivedArtifact.completed(kind, rec.path))
        elif rec.status is ArtifactStatus.FAILED:
            items.append(ArchivedArtifact.failed(kind, rec.error or "产物生成失败"))
        elif rec.status is ArtifactStatus.NOT_APPLICABLE:
            items.append(ArchivedArtifact.not_applicable(kind))
        else:
            items.append(ArchivedArtifact.pending(kind))
    return ArchivalOutcome(
        run_id=manifest.run_id,
        stage=stage,
        test_status=(
            ArchivalTestStatus.COMPLETED
            if manifest.status.value == "completed"
            else ArchivalTestStatus.PARTIAL
        ),
        formal_result_path=source_result,
        artifacts=tuple(items),
    )



