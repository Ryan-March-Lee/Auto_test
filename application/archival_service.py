"""统一的结果归档应用服务（S4.2：三类阶段正式结果的唯一权威归档链路）。

职责：在测试阶段的完成边界之后，把“已登记的正式结果”收敛成结构化归档结果，
并按 ``(source_result, kind)`` 幂等地维护交付产物状态：

```text
正式结果已登记 -> 初始化产物 pending -> 生成产物 -> 校验登记 -> 写回归档状态
```

边界：

- 只依赖 :class:`application.ports.run_repository.RunRepositoryPort` 与
  :class:`application.ports.result_artifacts.ResultArtifactGeneratorPort`（以及
  可选注入的续测存档 store 工厂/端口）；不导入 Qt、基础设施实现或 ``analysis``。
- 正式结果只由阶段记录器或 S4.1/S4.2 正式发布链路写入：本服务**从不写正式结果**，
  因此“正式 JSON 永不覆盖”由调用链结构保证，而不是靠运行期判断；它只读 manifest、
  只写产物记录。
- 三类标准阶段（``cable_loss`` / ``driver_mapping`` / ``amplifier``）阶段完成后均适用
  CSV 与报告交付产物，包括整体运行仍为 ``PARTIAL``（manifest 非 ``completed``）但
  本阶段已完成的场景；``FAILED`` / ``CANCELLED`` 边界不生成交付产物。新归档不写
  新的 ``not_applicable`` 记录，已登记的历史 ``not_applicable`` 也绝不改判。
- 幂等：已完成产物默认复用；``failed`` 产物只有显式 ``retry_failed=True`` 才回到
  ``pending`` 重新生成；已登记 ``not_applicable`` 的产物不会被悄悄改判。重试同样受
  端口能力约束：当前端口没有声明的产物类型保持 ``failed`` 与原有失败原因，不会被
  复位成 ``pending``（“没有实现”不等于“正在生成”）。
- 复用已完成产物前用 ``RunRepositoryPort.verify_artifact()`` 复核文件仍存在且与
  manifest 登记值一致：``completed`` 是终态，不能因为文件丢失就原地改判，只能拒绝
  本次归档并交由显式 ``repair_artifacts`` 处理。``repair_artifacts`` 只修复缺失或
  损坏的 ``completed`` 文件与显式允许重试的 ``failed`` 产物，不改写 ``completed``
  记录，也不创建新的产物记录。
- ``repair_artifacts`` 按固定阶段顺序 ``cable_loss → driver_mapping → amplifier``
  遍历本运行所有已登记正式结果的可交付完成阶段（含整体 ``PARTIAL`` 下已完成的阶段）：
  任一阶段修复失败不阻断其它阶段已完成的修复，完整逐阶段失败细节保存在
  ``ArtifactRepairOutcome.stages[]``，顶层为去重摘要。
- 若运行容器存在续测 SQLite 库（且调用方注入 store 或 store 工厂），目标阶段任务的
  ``TaskDeliveryStatus`` 只经 ``store.transition_delivery_status`` 按 S1.1 冻结表
  更新；manifest ``ArtifactStatus`` 绝不出现 ``repairing``。无阶段任务 SQLite 库的
  旧运行只走 manifest 路径，绝不创建库文件或写 ``TaskDeliveryStatus``。
- 同一运行的产物生成可并行；每次使用独占暂存路径，发布与登记由仓储运行锁短临界区
  串行化，迟到任务不能覆盖已完成产物。
- 产物生成失败只把该产物登记为 ``failed`` 并保留正式结果；manifest 写回失败直接
  抛出，不静默成成功。

本模块同时提供阶段完成边界的调用入口 :func:`archive_completed_stage`：它只把归档契约里
可预期的失败（请求不合法、manifest 写回失败）降级为日志，绝不改变已经保存的正式结果，
也不把测量失败与产物失败混为一谈。
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping
from uuid import uuid4

from application.dto.archival import (
    ArchivalOutcome,
    ArchivalRequest,
    ArchivalTestStatus,
    ArchivedArtifact,
    ArtifactRepairFailure,
    ArtifactRepairOutcome,
    StageArtifactRepairOutcome,
)
from application.dto.measurement_results import (
    measurement_result_filename,
    measurement_result_from_document,
    validate_measurement_result_filename,
)
from application.dto.resume import DeliveryTransitionRequest
from application.ports.result_artifacts import (
    ArtifactGenerationError,
    ArtifactGenerationRequest,
    GeneratedArtifact,
    ResultArtifactGeneratorPort,
)
from application.ports.resume_store import ResumeStoreError
from application.ports.run_repository import (
    RunRepositoryError,
    RunRepositoryPort,
)
from application.ports.stage_result_repository import (
    LoadedStageResult,
    StageResultError,
    StageResultReference,
    coerce_measurement_stage,
)
from application.resume import formal_publish_intent
from domain.resume.models import (
    DELIVERY_CONFLICT_REASON,
    DeliveryFacts,
    TaskDeliveryStatus,
)
from domain.run.models import (
    AMPLIFIER_RESULT_PATH,
    DEFAULT_STAGE_NAMES,
    STAGE_AMPLIFIER,
    ArtifactKind,
    ArtifactRecord,
    ArtifactStatus,
    FileReference,
    RunManifest,
    RunStatus,
    StageStatus,
    default_artifact_path,
    default_stage_result_path,
    utc_now_iso,
)


# 挂到项目专用 ``pa_auto_test`` logger 树下（与 ``infrastructure.logging.get_logger``
# 的命名规则一致）。这里不导入 infrastructure，保持应用层依赖边界。
logger = logging.getLogger("pa_auto_test." + __name__)

# 归档只汇总这两类交付产物；顺序固定，便于 manifest 与页面展示稳定。
_DELIVERABLES = (ArtifactKind.CSV, ArtifactKind.REPORT)
_DELIVERABLE_KINDS = frozenset(_DELIVERABLES)

# 视为“运行整体可完成”的阶段状态：完成或有意跳过。
_FINISHED_STAGE_STATUSES = frozenset({StageStatus.COMPLETED, StageStatus.SKIPPED})

_DELIVERABLE_TEST_STATUSES = frozenset(
    {ArchivalTestStatus.COMPLETED, ArchivalTestStatus.PARTIAL}
)


class ArchivalRequestError(ValueError):
    """归档请求无法执行：运行/阶段状态与正式结果登记不符。"""

    def __init__(self, message: str, *, reason_code: str | None = None) -> None:
        super().__init__(message)
        self.reason_code = reason_code


_SCHEMA_REFUSAL_CODES = frozenset(
    {
        "version_unsupported",
        "schema_version_unsupported",
        "schema_version_missing",
        "schema_tables_missing",
        "store_not_found",
    }
)


class _ManifestRecorderView:
    """向 S4.1 只读事实采集提供 ``manifest()`` 与 ``repository`` 的最小只读适配。"""

    def __init__(
        self,
        runs: Any,
        manifest: RunManifest | None = None,
        *,
        run_id: str | None = None,
    ) -> None:
        self.repository = runs
        self._manifest = manifest
        self._run_id = run_id or (manifest.run_id if manifest is not None else None)

    def manifest(self) -> RunManifest | None:
        if self._manifest is not None:
            return self._manifest
        loader = getattr(self.repository, "load_manifest", None)
        if callable(loader) and self._run_id is not None:
            try:
                return loader(self._run_id)
            except (OSError, ValueError, KeyError, RunRepositoryError):
                return None
        return None


class _ReadOnlyStageResultProbe:
    """为 S4.1 只读事实采集提供 ``load`` 能力的轻量阶段正式结果探针。

    只读解析指针指向的阶段目录正式 JSON 并核验文件名/目录/正式 DTO 契约，不导入任何
    ``infrastructure`` 实现、不写任何文件；若调用方已提供 ``stage_results`` 则优先委托它。
    """

    def __init__(self, stage_results: Any = None, runs: Any = None) -> None:
        self._delegate = (
            stage_results if callable(getattr(stage_results, "load", None)) else None
        )
        self._runs = runs

    def resolve_intent_result_path(self, stage: Any, rel_result: str) -> Path:
        target_stage = coerce_measurement_stage(stage)
        delegate_resolver = getattr(self._delegate, "resolve_intent_result_path", None)
        if callable(delegate_resolver):
            return Path(delegate_resolver(target_stage, rel_result))
        expected_prefix = f"test_results/{target_stage.value}/"
        rel_text = str(rel_result)
        if rel_text.startswith(expected_prefix):
            filename = validate_measurement_result_filename(
                rel_text[len(expected_prefix):]
            )
            rel_clean = f"{expected_prefix}{filename}"
            runs_root = getattr(self._runs, "root", None)
            if runs_root is not None:
                candidate = Path(runs_root).resolve().parent / Path(rel_clean)
                if candidate.is_file():
                    return candidate
        return Path(rel_text).resolve()

    def load(self, stage: Any, path: Any) -> LoadedStageResult:
        target_stage = coerce_measurement_stage(stage)
        if self._delegate is not None:
            return self._delegate.load(target_stage, path)
        target = Path(path)
        try:
            resolved = target.resolve()
            parent_name = resolved.parent.name
            if resolved.parent.parent.name != "test_results" or parent_name != target_stage.value:
                raise StageResultError(f"阶段结果路径不在目标阶段目录内: {resolved}")
            filename = validate_measurement_result_filename(resolved.name)
            if filename != resolved.name or not resolved.is_file():
                raise StageResultError(f"阶段结果文件不存在或文件名非法: {resolved}")
            raw_bytes = resolved.read_bytes()
        except (OSError, ValueError) as error:
            raise StageResultError(str(error) or "阶段结果文件不可读") from error
        try:
            document = json.loads(raw_bytes.decode("utf-8"))
            result = measurement_result_from_document(document)
        except (TypeError, ValueError, UnicodeDecodeError) as error:
            raise StageResultError(f"阶段结果文件不是有效正式结果: {error}") from error
        if measurement_result_filename(result.measurement_id) != resolved.name:
            raise StageResultError(f"阶段结果文件名与 measurement_id 不一致: {resolved}")
        reference = StageResultReference(
            stage=target_stage,
            measurement_id=result.measurement_id,
            path=resolved,
            sha256=hashlib.sha256(raw_bytes).hexdigest(),
            size_bytes=len(raw_bytes),
        )
        return LoadedStageResult(reference=reference, result=result, raw_bytes=raw_bytes)


@dataclass(frozen=True)
class _StageGuardRefusal:
    """共享 S4.1 前置核验的非成功拒绝事实（未改业务状态/正文/产物）。"""

    reason: str
    reason_code: str
    delivery_status: str | None
    ledger_entries: tuple[Mapping[str, Any], ...]
    window: str | None = None
    reconciliation: Any | None = None


def _make_ledger_bridge(
    external_sink: Callable[[Mapping[str, Any]], Any] | None,
    *extra_sinks: Callable[[Mapping[str, Any]], Any] | None,
) -> tuple[Callable[[Mapping[str, Any]], None], list[Mapping[str, Any]]]:
    """创建非 None 的 S4.1 台账收集通道：收集返回值 + 回调外部 sink + 写应用日志。

    S4.1 ``ledger handling contract``：台账事实既经 ``ledger_sink`` 回调投递，也由返回 DTO
    的 ``ledger_entries`` 承载；即使外部 ``ledger_sink=None``，收集器仍非 None，确保所有
    台账条目被完整收集、记录日志并可随返回值/异常 ``ledger_entries`` 交给调用方。
    """
    collected: list[Mapping[str, Any]] = []

    def _bridge(entry: Mapping[str, Any]) -> None:
        copied = dict(entry)
        collected.append(copied)
        seen: list[Callable[[Mapping[str, Any]], Any]] = []
        for candidate in (external_sink, *extra_sinks):
            if candidate is not None and not any(candidate is s for s in seen):
                seen.append(candidate)
                candidate(copied)
        logger.warning("交付冲突/对账台账: %s", copied)

    return _bridge, collected


def _precheck_stage_windows_with_s41(
    *,
    store: Any,
    runs: Any,
    stage: str,
    stage_task_id: str,
    stage_results: Any = None,
    stage_recorder: Any | None = None,
    result_path: str | None = None,
    extra_files: Mapping[str, Any] | None = None,
    ledger_sink: Callable[[Mapping[str, Any]], Any] | None = None,
    extra_ledger_sinks: tuple[Callable[[Mapping[str, Any]], Any] | None, ...] = (),
    hook: Callable[[str, Mapping[str, Any]], Any] | None = None,
) -> _StageGuardRefusal | None:
    """严格复用 S4.1 事实采集、唯一分类器 ``classify_reconciliation_window`` 与执行器核验。

    - S4.1 分类器为最终权威：凡 ``classify_reconciliation_window`` 判 ``W7`` 的事实（以及 S4.1
      ``R5`` 不可重建事实），一律调用 S4.1 唯一执行器 ``reconcile_publish_windows`` 持久
      ``unresolved`` + 非空 ``reason`` 并发送台账，随后返回非成功拒绝；不豁免任何窗口/瞬态。
    - 已存在 ``unresolved`` intent 时保持首个 ``reason`` 不改写、保留原状态，发台账并返回非成功，
      二次及后续调用持续非成功。全程不复制 W1–W7 分类规则。
    - 仅当 S4.1 分类为非 ``W7``/``R5`` 窗口时返回 ``None``，交由各公开入口原有路径处理。
    """
    target_stage = coerce_measurement_stage(stage)
    bridge, collected = _make_ledger_bridge(ledger_sink, *extra_ledger_sinks)
    try:
        reader_presence = getattr(store, "read_stage_task_presence", None)
        presence = (
            reader_presence(stage_task_id)
            if callable(reader_presence)
            else store.read_summary(stage_task_id)
        )
        if isinstance(presence, Mapping):
            exists = bool(presence.get("exists"))
            retired = bool(presence.get("retired"))
            raw_delivery = str(presence.get("delivery_status") or "UNKNOWN")
        else:
            summary = presence
            exists, retired = True, False
            raw_delivery = str(getattr(getattr(summary, "delivery_status", None), "value", ""))
    except (ResumeStoreError, ValueError, KeyError, OSError) as error:
        code = str(getattr(error, "reason_code", None) or "store_read_failed")
        entry = formal_publish_intent._make_ledger_entry(
            stage_task_id, code, detail=f"S4.1 前置只读存在性核验失败: {error}"
        )
        bridge(entry)
        return _StageGuardRefusal(
            reason=f"目标阶段状态只读核验被拒绝（{code}）: {error}",
            reason_code=code,
            delivery_status=None,
            ledger_entries=tuple(collected),
            window="W7",
        )

    if not exists or retired:
        return None

    reader_intents = getattr(store, "read_publish_intents", None)
    try:
        intents = tuple(reader_intents(stage_task_id)) if callable(reader_intents) else ()
    except (ResumeStoreError, ValueError, OSError) as error:
        code = str(getattr(error, "reason_code", None) or "store_read_failed")
        bridge(
            formal_publish_intent._make_ledger_entry(
                stage_task_id, code, detail=f"S4.1 前置只读 intent 核验失败: {error}"
            )
        )
        return _StageGuardRefusal(
            reason=f"目标阶段 intent 只读核验被拒绝（{code}）: {error}",
            reason_code=code,
            delivery_status=raw_delivery,
            ledger_entries=tuple(collected),
            window="W7",
        )

    unresolved = [row for row in intents if str(row.get("status")) == "unresolved"]
    if unresolved:
        reason_text = next(
            (str(row.get("reason")) for row in unresolved if row.get("reason")),
            "publish_intent_unresolved",
        )
        bridge(
            formal_publish_intent._make_ledger_entry(
                stage_task_id,
                reason_text,
                detail="前置保护：目标阶段已存在 unresolved publish intent，拒绝写入与状态推进",
            )
        )
        return _StageGuardRefusal(
            reason=f"目标阶段已持有 unresolved publish intent（{reason_text}），拒绝归档/发布/修复",
            reason_code=reason_text,
            delivery_status=raw_delivery,
            ledger_entries=tuple(collected),
            window="W7",
        )

    result_probe = _ReadOnlyStageResultProbe(stage_results, runs)
    effective_stage_results = (
        stage_results
        if callable(getattr(stage_results, "load", None))
        else result_probe
    )

    if raw_delivery not in formal_publish_intent.TASK_DELIVERY_STATUS_VALUES:
        # 非法物理 delivery_status：完全交给 S4.1 reconcile 的 B6 零写只读保护出口。
        outcome_w = formal_publish_intent.reconcile_publish_windows(
            store,
            effective_stage_results,
            stage_recorder if stage_recorder is not None else _ManifestRecorderView(runs, run_id=stage_task_id.rsplit(":", 1)[0]),
            target_stage,
            stage_task_id,
            None,
            result_path=result_path,
            extra_files=extra_files,
            ledger_sink=bridge,
            hook=hook,
        )
        reason_code = str(outcome_w.reason or DELIVERY_CONFLICT_REASON)
        return _StageGuardRefusal(
            reason=outcome_w.reason or reason_code,
            reason_code=reason_code,
            delivery_status=str(outcome_w.delivery_status),
            ledger_entries=tuple(collected or outcome_w.ledger_entries),
            window=outcome_w.window,
            reconciliation=outcome_w,
        )

    active = [row for row in intents if str(row.get("status")) in ("pending", "registered")]
    chosen = (
        active[0] if len(active) == 1
        else (intents[-1] if not active and intents else None)
    )
    recorder_view = (
        stage_recorder
        if stage_recorder is not None
        else _ManifestRecorderView(runs, run_id=stage_task_id.rsplit(":", 1)[0])
    )

    def _run_s41_reconcile() -> _StageGuardRefusal | None:
        outcome_w = formal_publish_intent.reconcile_publish_windows(
            store,
            effective_stage_results,
            recorder_view,
            target_stage,
            stage_task_id,
            None,
            result_path=result_path,
            extra_files=extra_files,
            ledger_sink=bridge,
            hook=hook,
        )
        if outcome_w.success:
            return None
        reason_code = str(outcome_w.reason or DELIVERY_CONFLICT_REASON)
        return _StageGuardRefusal(
            reason=str(outcome_w.reason or reason_code),
            reason_code=reason_code,
            delivery_status=str(outcome_w.delivery_status),
            ledger_entries=tuple(collected or outcome_w.ledger_entries),
            window=outcome_w.window,
            reconciliation=outcome_w,
        )

    preflight = formal_publish_intent._preflight_integrity_guard(store, stage_task_id)
    if preflight is not None:
        refused = _run_s41_reconcile()
        if refused is not None:
            return refused
        entry = formal_publish_intent._make_ledger_entry(
            stage_task_id, preflight[0], detail=preflight[1]
        )
        bridge(entry)
        return _StageGuardRefusal(
            reason=preflight[1] or preflight[0],
            reason_code=preflight[0],
            delivery_status=raw_delivery,
            ledger_entries=tuple(collected),
            window="W7",
        )

    facts = formal_publish_intent._collect_reconciliation_facts(
        store,
        effective_stage_results,
        recorder_view,
        target_stage,
        stage_task_id,
        chosen,
    )
    decision = formal_publish_intent.classify_reconciliation_window(facts)
    is_r5_unrebuildable = (
        facts.unrebuildable_reason is not None
        and facts.intent_metadata_valid
        and facts.fixed_metadata_valid
    )
    if decision.window != "W7" and not is_r5_unrebuildable:
        return None

    # W7/R5 事实：无条件委托 S4.1 唯一执行器持久 unresolved 并发出台账，严禁任何豁免。
    refused = _run_s41_reconcile()
    if refused is not None:
        return refused
    reason_code = str(
        (facts.unrebuildable_reason if is_r5_unrebuildable else None)
        or decision.reason
        or DELIVERY_CONFLICT_REASON
    )
    if not collected:
        bridge(
            formal_publish_intent._make_ledger_entry(
                stage_task_id,
                reason_code,
                handling_step="S4.1",
                detail="S4.1 W7/R5 前置阻断（未推进状态）",
            )
        )
    return _StageGuardRefusal(
        reason=f"S4.1 分类阻断（{decision.window}，{reason_code}），拒绝发布/归档/修复",
        reason_code=reason_code,
        delivery_status=raw_delivery,
        ledger_entries=tuple(collected),
        window="R5" if is_r5_unrebuildable else "W7",
    )


class ResultArchivalService:
    """按运行与阶段归档正式结果，并维护交付产物的结构化状态。"""

    def __init__(
        self,
        *,
        runs: RunRepositoryPort,
        generator: ResultArtifactGeneratorPort | None = None,
        resume_store_factory: Callable[[str], Any | None] | None = None,
        store: Any | None = None,
        resume_store: Any | None = None,
        ledger_sink: Callable[[dict[str, Any]], Any] | None = None,
        stage_results: Any | None = None,
        stage_recorder: Any | None = None,
    ) -> None:
        # verify_artifact 是必需能力：复用已完成产物前必须确认文件仍与登记一致。
        for name in ("load_manifest", "mutate_manifest", "verify_artifact", "publish_artifact"):
            if not callable(getattr(runs, name, None)):
                raise TypeError(f"归档服务需要运行仓储提供 {name}()")
        if generator is not None and not callable(getattr(generator, "generate", None)):
            raise TypeError("产物生成端口必须提供 generate()")
        if resume_store_factory is not None and not callable(resume_store_factory):
            raise TypeError("resume_store_factory 必须可调用")
        self.runs = runs
        self.generator = generator
        self._resume_store_factory = resume_store_factory
        self._store = store
        self._resume_store = resume_store
        self._ledger_sink = ledger_sink
        self._stage_results = stage_results
        self._stage_recorder = stage_recorder
        # 实例级台账出口（S4.1 ledger handling contract 之一）：即使未注入 ledger_sink，
        # 本次实例所有台账条目仍完整收集在 ledger_entries 供调用方读取。
        self.ledger_entries: list[dict[str, Any]] = []
        # 端口声明的生成能力；未声明的交付产物停在 pending，等实现方补齐。
        self.supported_kinds = _declared_kinds(generator)

    # -- 入口 -------------------------------------------------------------

    def archive(
        self,
        request: ArchivalRequest,
        *,
        retry_failed: bool = False,
        now: datetime | None = None,
    ) -> ArchivalOutcome:
        """归档一次阶段完成边界，返回结构化归档结果。

        ``retry_failed=True`` 是唯一的“重新生成失败产物”入口；其余情况下失败产物
        保持 ``failed``，已完成与不适用的产物保持原状，重复调用不会产生第二份正式
        结果，也不会改写已经登记的产物状态。
        """
        if not isinstance(request, ArchivalRequest):
            raise ArchivalRequestError("归档入口只接受 ArchivalRequest")
        if not isinstance(retry_failed, bool):
            raise ArchivalRequestError("retry_failed 必须是布尔值")
        self.ledger_entries.clear()
        manifest = self._load(request.run_id)
        refusal = self._delivery_guard_refusal(
            request.run_id, request.stage, manifest
        )
        if refusal is not None:
            formal_result = manifest.stage(request.stage).result
            return self._refused_archive_outcome(
                request, formal_result, now, refusal
            )
        return self._archive_locked(request, retry_failed=retry_failed, now=now)

    def _archive_locked(
        self,
        request: ArchivalRequest,
        *,
        retry_failed: bool,
        now: datetime | None,
    ) -> ArchivalOutcome:
        """执行一次归档主体（公开入口 ``archive`` 已先完成 S4.1 前置核验）。"""
        manifest = self._load(request.run_id)
        test_status = _derive_test_status(manifest, request.stage)
        formal_result = self._formal_result(manifest, request, test_status)
        applicable = test_status in _DELIVERABLE_TEST_STATUSES
        # 新归档不写 not_applicable；FAILED/CANCELLED 只在本次返回中表达不适用。
        persists_not_applicable = False

        task_id: str | None = None
        store: Any | None = None
        effective_retry_failed = retry_failed
        precheck_reason: str | None = None
        if applicable and formal_result is not None:
            store = self._store_for_run(request.run_id)
            if store is not None:
                task_id = self._task_id_for_stage(
                    store, request.run_id, request.stage, manifest
                )
            if task_id is not None:
                current_delivery, precheck_reason = self._prepare_delivery_for_archive(
                    store,
                    task_id,
                    manifest,
                    formal_result,
                    retry_failed=retry_failed,
                )
                if precheck_reason is not None:
                    effective_retry_failed = False
            else:
                current_delivery = None
        else:
            current_delivery = None

        try:
            manifest = self._prepare_artifacts(
                manifest,
                source_result=formal_result,
                applicable=applicable,
                persists_not_applicable=persists_not_applicable,
                retry_failed=effective_retry_failed,
                now=now,
            )
        except ArchivalRequestError as error:
            if task_id is not None and store is not None:
                self._mark_completed_issue_for_repair_if_needed(
                    store, task_id, request.run_id, manifest, formal_result
                )
            raise error

        if (
            applicable
            and self.generator is not None
            and precheck_reason is None
            and not (
                current_delivery is TaskDeliveryStatus.DELIVERY_FAILED
                and not effective_retry_failed
            )
        ):
            manifest = self._generate_pending(
                manifest,
                stage=request.stage,
                source_result=formal_result,
                now=now,
            )

        if task_id is not None and store is not None:
            manifest = self._sync_delivery_after_archive(
                store, task_id, request.run_id, formal_result, now=now
            )

        return ArchivalOutcome(
            run_id=request.run_id,
            stage=request.stage,
            test_status=test_status,
            formal_result_path=formal_result,
            artifacts=tuple(
                _archived_artifact(
                    manifest,
                    kind,
                    formal_result,
                    required=applicable,
                    force_not_applicable=not applicable,
                )
                for kind in _DELIVERABLES
            ),
            archived_at=utc_now_iso(now),
        )

    def repair_artifacts(
        self,
        run_id: str,
        *,
        retry_failed: bool = True,
        now: datetime | None = None,
    ) -> ArtifactRepairOutcome:
        """按固定阶段顺序遍历可交付完成阶段并原样修复已登记的交付产物。

        遍历顺序冻结为 ``cable_loss → driver_mapping → amplifier``，包含整体运行
        ``PARTIAL``（manifest 非 ``completed``）但本阶段已完成且登记了正式结果的阶段。

        每个阶段只处理自己的 ``(source_result, kind)`` 记录：

        - ``completed`` 产物文件被删除或替换：按 manifest 登记的 ``sha256`` / 大小
          重新生成到临时受控路径，复核一致后才原子替换原文件，**不改写** ``completed``
          记录；
        - ``failed`` 产物：``retry_failed=True`` 时显式重试一次，成功后登记为
          ``completed``；仍失败则保留最新失败原因；
        - ``pending`` 产物按生成端口能力补生成，``not_applicable``、未登记或本次未
          允许重试的产物进入 ``skipped``。

        任一阶段失败不阻断其它阶段修复；方法签名保持不变（无 ``stage`` 参数）。
        若整个运行没有任何已完成且登记正式结果的可交付阶段，抛出
        :class:`ArchivalRequestError`。
        """
        if not isinstance(run_id, str) or not run_id.strip():
            raise ArchivalRequestError("补生成必须指定运行标识")
        if not isinstance(retry_failed, bool):
            raise ArchivalRequestError("retry_failed 必须是布尔值")
        self.ledger_entries.clear()
        return self._repair_artifacts_locked(
            run_id, retry_failed=retry_failed, now=now
        )

    def repair_stage_artifacts(
        self,
        run_id: str,
        stage: str,
        *,
        retry_failed: bool = True,
        now: datetime | None = None,
    ) -> StageArtifactRepairOutcome:
        """只修复指定阶段的已登记交付产物，不读写任何兄弟阶段的记录或状态。

        供 S4.2 单阶段正式发布组合调用；整运行修复请使用 :meth:`repair_artifacts`。
        """
        if not isinstance(run_id, str) or not run_id.strip():
            raise ArchivalRequestError("补生成必须指定运行标识")
        if stage not in DEFAULT_STAGE_NAMES:
            raise ArchivalRequestError(
                f"补生成阶段必须是标准阶段: {', '.join(DEFAULT_STAGE_NAMES)}"
            )
        if not isinstance(retry_failed, bool):
            raise ArchivalRequestError("retry_failed 必须是布尔值")
        self.ledger_entries.clear()
        manifest = self._load(run_id)
        refusal = self._delivery_guard_refusal(run_id, stage, manifest)
        if refusal is not None:
            return self._refused_stage_repair_outcome(
                run_id, stage, refusal
            )
        self._require_repairable_stage(manifest, stage)
        return self._repair_stage(
            run_id,
            stage,
            retry_failed=retry_failed,
            now=now,
            manifest=manifest,
        )

    def _repair_artifacts_locked(
        self, run_id: str, *, retry_failed: bool, now: datetime | None
    ) -> ArtifactRepairOutcome:
        """按固定顺序遍历可交付阶段；单阶段失败不阻断其它阶段。

        S4.1 前置契约：整运行修复遍历前必须先对所有标准阶段做 S4.1 W7/R5/unresolved
        前置守卫（含 manifest 正式结果未登记但被直接跳过循环的阶段）。任一阶段命中
        W7/R5/unresolved/续测库冲突时，不执行任何阶段的产物写入或兄弟修复，汇总拒绝
        结果返回非成功；全部阶段放行后，单阶段修复生成失败仍不阻断其它阶段。
        """
        manifest = self._load(run_id)
        precheck_refusals: list[StageArtifactRepairOutcome] = []
        for stage in DEFAULT_STAGE_NAMES:
            refusal = self._delivery_guard_refusal(run_id, stage, manifest)
            if refusal is not None:
                precheck_refusals.append(
                    self._refused_stage_repair_outcome(run_id, stage, refusal)
                )
        if precheck_refusals:
            return ArtifactRepairOutcome.from_stages(run_id, tuple(precheck_refusals))

        stages = tuple(
            stage
            for stage in DEFAULT_STAGE_NAMES
            if self._is_deliverable_completed_stage(manifest, stage)
        )
        if not stages:
            # 无 manifest 可交付阶段且前置守卫全部放行（例如全部无 SQLite 任务行的旧运行）：
            # 保持既有“无可修复阶段”错误语义。
            raise ArchivalRequestError(
                f"运行 {run_id} 没有已完成且已登记正式结果的可交付阶段，不能补生成交付产物"
            )
        outcomes: list[StageArtifactRepairOutcome] = []
        for stage in stages:
            manifest_now = self.runs.load_manifest(run_id)
            try:
                item = self._repair_stage(
                    run_id,
                    stage,
                    retry_failed=retry_failed,
                    now=now,
                    manifest=manifest_now,
                )
            except (OSError, ValueError, RunRepositoryError) as error:
                # 单阶段仓储/契约失败不阻断其它阶段；manifest failed 记录与原因保留，
                # 若目标任务正处于 REPAIRING 则保持 REPAIRING 自环并持久 delivery_reason。
                reason = _failure_text(error)
                self._record_stage_repair_error(
                    run_id, stage, formal_result=manifest_now.stage(stage).result, reason=reason
                )
                item = self._stage_repair_error_outcome(
                    manifest_now, run_id, stage, reason
                )
            outcomes.append(item)
        return ArtifactRepairOutcome.from_stages(run_id, outcomes)

    def _record_stage_repair_error(
        self, run_id: str, stage: str, *, formal_result: str | None, reason: str
    ) -> None:
        try:
            store = self._store_for_run(run_id)
        except ArchivalRequestError as error:
            self._emit_ledger(
                f"{run_id}:{stage}",
                str(getattr(error, "reason_code", None) or "resume_store_open_failed"),
                detail=f"续测库不可用，仅记录台账不改状态: {error}",
            )
            return
        if store is None:
            self._emit_ledger(
                f"{run_id}:{stage}",
                "repair_failed",
                detail=f"阶段 {stage} 修复异常（无续测库）: {reason}",
            )
            return
        task_id = self._task_id_for_stage(store, run_id, stage, self.runs.load_manifest(run_id))
        if task_id is None:
            return
        current = self._delivery_status_of(store, task_id)
        if current is TaskDeliveryStatus.REPAIRING:
            self._transition_delivery_safe(
                store,
                task_id,
                TaskDeliveryStatus.REPAIRING,
                TaskDeliveryStatus.REPAIRING,
                DeliveryFacts(repair_failed=True, delivery_reason=reason),
                delivery_reason=reason,
            )
        self._emit_ledger(
            task_id,
            "repair_failed",
            detail=f"阶段 {stage} 修复异常，保持当前交付状态: {reason}",
        )

    def _stage_repair_error_outcome(
        self, manifest: RunManifest, run_id: str, stage: str, reason: str
    ) -> StageArtifactRepairOutcome:
        formal_result = manifest.stage(stage).result
        failures: list[ArtifactRepairFailure] = []
        skipped: list[ArtifactKind] = []
        for kind in _DELIVERABLES:
            record = (
                manifest.find_artifact(kind, source_result=formal_result)
                if formal_result
                else None
            )
            if record is None or record.status is ArtifactStatus.NOT_APPLICABLE:
                skipped.append(kind)
            else:
                failures.append(ArtifactRepairFailure(kind, reason))
        return StageArtifactRepairOutcome(
            run_id=run_id,
            stage=stage,
            failures=tuple(failures),
            skipped=tuple(skipped),
        )

    def _require_repairable_stage(self, manifest: RunManifest, stage: str) -> None:
        record = _stage_record(manifest, stage)
        if manifest.status is RunStatus.CANCELLED or record.status is not StageStatus.COMPLETED:
            raise ArchivalRequestError(
                f"运行 {manifest.run_id} 的阶段 {stage} 尚未完成"
                f"（当前 {record.status.value}），不能补生成交付产物"
            )
        if record.result != _stage_result_path(stage):
            raise ArchivalRequestError(
                f"运行 {manifest.run_id} 的阶段 {stage} 登记的正式结果不是 "
                f"{_stage_result_path(stage)}，实际: {record.result!r}"
            )
        if _registered_reference(manifest, record.result, stage=stage) is None:
            raise ArchivalRequestError(
                f"正式结果 {record.result} 未登记到运行 {manifest.run_id} 的 manifest"
            )

    @staticmethod
    def _is_deliverable_completed_stage(manifest: RunManifest, stage: str) -> bool:
        try:
            record = manifest.stage(stage)
        except KeyError:
            return False
        if manifest.status is RunStatus.CANCELLED or record.status is not StageStatus.COMPLETED:
            return False
        expected = _stage_result_path(stage)
        if record.result != expected:
            return False
        try:
            return _registered_reference(manifest, expected, stage=stage) is not None
        except ArchivalRequestError:
            return False

    def _repair_stage(
        self,
        run_id: str,
        stage: str,
        *,
        retry_failed: bool,
        now: datetime | None,
        manifest: RunManifest,
    ) -> StageArtifactRepairOutcome:
        """执行单个阶段的补生成并同步其交付状态（纯执行主体）。

        调用方必须先完成前置 S4.1 核验：公开入口 ``repair_artifacts`` /
        ``repair_stage_artifacts`` 已逐阶段执行守卫；``StageFormalPublishService``
        编排内部在公开入口严格 S4.1 前置核验通过并经 S4.1 对账授权后调用本执行步。
        """
        test_status = _derive_test_status(manifest, stage)
        request = ArchivalRequest(run_id=run_id, stage=stage)
        formal_result = self._formal_result(manifest, request, test_status)
        if formal_result is None:
            raise ArchivalRequestError(
                f"运行 {run_id} 的阶段 {stage} 没有可用的正式结果，不能补生成交付产物"
            )

        try:
            store = self._store_for_run(run_id)
        except ArchivalRequestError as error:
            return self._refused_stage_repair_outcome(
                run_id, stage, str(error)
            )
        task_id = (
            self._task_id_for_stage(store, run_id, stage, manifest)
            if store is not None
            else None
        )
        retry_left_failed_state = False
        precheck_reason: str | None = None

        if task_id is not None and store is not None:
            presence = self._read_presence_safe(store, task_id)
            if presence is not None and (
                not presence.get("exists") or presence.get("retired")
            ):
                # 墓碑/已删：拒绝为该阶段写产物或状态，不删除墓碑、不复活行。
                self._emit_ledger(
                    task_id,
                    "stage_task_retired",
                    detail="repair 前置防御：目标阶段任务已删除或存在墓碑，拒绝修复",
                )
                return self._stage_repair_error_outcome(
                    manifest, run_id, stage, "目标阶段任务已删除或存在墓碑，拒绝修复"
                )
            current = self._delivery_status_of(store, task_id)
            if current is TaskDeliveryStatus.MEASURING:
                return self._stage_repair_error_outcome(
                    manifest, run_id, stage, "阶段任务仍在测量中（MEASURING），拒绝修复"
                )

            # 前置检查 completed 文件缺失/摘要损坏：只有 completed 问题允许进 REPAIRING。
            issue_reason = self._completed_issue_reason(run_id, manifest, formal_result)
            if issue_reason is not None and current in (
                TaskDeliveryStatus.DELIVERED,
                TaskDeliveryStatus.PENDING_DELIVERY,
            ):
                self._transition_delivery_safe(
                    store,
                    task_id,
                    current,
                    TaskDeliveryStatus.REPAIRING,
                    DeliveryFacts(
                        formal_result_registered=True,
                        completed_artifact_issue=True,
                        explicit_repair=True,
                        delivery_reason=issue_reason,
                    ),
                    delivery_reason=issue_reason,
                )
            elif current is TaskDeliveryStatus.DELIVERY_FAILED and retry_failed:
                # 显式 retry：只有具备生成能力时才先离开 DELIVERY_FAILED → PENDING_DELIVERY。
                precheck_reason = self._retry_capability_blocker(
                    manifest, formal_result, retry_failed=True
                )
                if precheck_reason is not None:
                    self._transition_delivery_safe(
                        store,
                        task_id,
                        TaskDeliveryStatus.DELIVERY_FAILED,
                        TaskDeliveryStatus.DELIVERY_FAILED,
                        DeliveryFacts(
                            explicit_retry_failed=True,
                            retry_failed_before_leaving=True,
                            delivery_reason=precheck_reason,
                        ),
                        delivery_reason=precheck_reason,
                    )
                else:
                    moved = self._transition_delivery_safe(
                        store,
                        task_id,
                        TaskDeliveryStatus.DELIVERY_FAILED,
                        TaskDeliveryStatus.PENDING_DELIVERY,
                        DeliveryFacts(explicit_retry_failed=True),
                    )
                    if moved:
                        retry_left_failed_state = True
                    else:
                        precheck_reason = (
                            "显式 retry 在离开 DELIVERY_FAILED 前被状态机拒绝"
                        )
                        self._transition_delivery_safe(
                            store,
                            task_id,
                            TaskDeliveryStatus.DELIVERY_FAILED,
                            TaskDeliveryStatus.DELIVERY_FAILED,
                            DeliveryFacts(
                                explicit_retry_failed=True,
                                retry_failed_before_leaving=True,
                                delivery_reason=precheck_reason,
                            ),
                            delivery_reason=precheck_reason,
                        )

        repaired: list[ArtifactKind] = []
        failures: list[ArtifactRepairFailure] = []
        skipped: list[ArtifactKind] = []
        unchanged: list[ArtifactKind] = []
        for kind in _DELIVERABLES:
            record = manifest.find_artifact(kind, source_result=formal_result)
            if record is None:
                # 本入口只修复已登记产物；完全没有产物记录时不在这里补登记。
                skipped.append(kind)
                continue
            if record.status is ArtifactStatus.NOT_APPLICABLE:
                # 历史 not_applicable 不改判。
                skipped.append(kind)
                continue
            if record.status is ArtifactStatus.FAILED and not retry_failed:
                skipped.append(kind)
                continue
            if precheck_reason is not None and record.status is ArtifactStatus.FAILED:
                # 离态前已拒绝本次 retry：保持 manifest failed 记录不变。
                failures.append(ArtifactRepairFailure(kind, precheck_reason))
                continue
            if record.status is ArtifactStatus.COMPLETED:
                try:
                    self.runs.verify_artifact(run_id, record)
                except (OSError, ValueError):
                    failure = self._repair_completed_artifact(
                        record,
                        stage=stage,
                        source_result=formal_result,
                        source=_registered_reference(
                            manifest, formal_result, stage=stage
                        ),
                        run_id=run_id,
                    )
                    if failure is None:
                        repaired.append(kind)
                    else:
                        failures.append(failure)
                else:
                    unchanged.append(kind)
                continue
            if self.generator is None or kind not in self.supported_kinds:
                failures.append(
                    ArtifactRepairFailure(kind, "当前生成端口不支持该产物")
                )
                continue
            if record.status is ArtifactStatus.FAILED:
                manifest = self._commit(
                    run_id,
                    lambda current: current.retry_artifact(
                        kind, source_result=formal_result, now=now
                    ),
                    now=now,
                )
                record = manifest.find_artifact(kind, source_result=formal_result)
            updated = self._generate_one(
                record,
                stage=stage,
                source_result=formal_result,
                source=_registered_reference(
                    manifest, formal_result, stage=stage
                ),
                run_id=run_id,
                now=now,
            )
            if updated.status is ArtifactStatus.COMPLETED:
                repaired.append(kind)
                manifest = self.runs.load_manifest(run_id)
            else:
                manifest = self._commit(
                    manifest.run_id,
                    lambda current: current.with_artifact(updated, now=now),
                    now=now,
                )
                failures.append(
                    ArtifactRepairFailure(
                        kind, updated.error or "产物生成失败"
                    )
                )

        if task_id is not None and store is not None:
            self._sync_delivery_after_repair(
                store,
                task_id,
                run_id,
                formal_result,
                failures,
                retry_left_failed_state=retry_left_failed_state,
            )

        return StageArtifactRepairOutcome(
            run_id=run_id,
            stage=stage,
            repaired=tuple(repaired),
            failures=tuple(failures),
            skipped=tuple(skipped),
            unchanged=tuple(unchanged),
        )

    def _retry_capability_blocker(
        self,
        manifest: RunManifest,
        formal_result: str,
        *,
        retry_failed: bool,
    ) -> str | None:
        """显式 retry 离态前的能力检查；不可执行时不离开 ``DELIVERY_FAILED``。"""
        if not retry_failed:
            return "未显式允许重试失败产物"
        if self.generator is None:
            return "未装配产物生成端口，显式 retry 在离态前拒绝"
        for kind in _DELIVERABLES:
            record = manifest.find_artifact(kind, source_result=formal_result)
            if (
                record is not None
                and record.status is ArtifactStatus.FAILED
                and kind not in self.supported_kinds
            ):
                return f"当前生成端口不支持 {kind.value} 产物，显式 retry 在离态前拒绝"
        return None

    # -- 交付状态同步（只经 store.transition_delivery_status） -----------------

    def _prepare_delivery_for_archive(
        self,
        store: Any,
        task_id: str,
        manifest: RunManifest,
        formal_result: str,
        *,
        retry_failed: bool,
    ) -> tuple[TaskDeliveryStatus | None, str | None]:
        presence = self._read_presence_safe(store, task_id)
        if presence is not None and (
            not presence.get("exists") or presence.get("retired")
        ):
            self._emit_ledger(
                task_id,
                "stage_task_retired",
                detail="archive 前置防御：目标阶段任务已删除或存在墓碑，拒绝归档",
            )
            raise ArchivalRequestError(
                "目标阶段任务已删除或存在墓碑，拒绝写入交付产物"
            )
        current = self._delivery_status_of(store, task_id)
        if current is TaskDeliveryStatus.MEASURING:
            raise ArchivalRequestError(
                "目标阶段任务仍处于 MEASURING，拒绝归档交付产物"
            )
        if current is TaskDeliveryStatus.PENDING_PUBLISH:
            # 先推进 PENDING_PUBLISH→PENDING_DELIVERY，再写 manifest pending 产物，
            # 避免 PENDING_PUBLISH 与产物事实并存被判为 W7 矛盾。
            moved = self._transition_delivery_safe(
                store,
                task_id,
                current,
                TaskDeliveryStatus.PENDING_DELIVERY,
                DeliveryFacts(
                    publish_eligibility_passed=True, formal_result_registered=True
                ),
            )
            if not moved:
                raise ArchivalRequestError(
                    "PENDING_PUBLISH→PENDING_DELIVERY 状态转换被拒绝，拒绝继续归档"
                )
            current = TaskDeliveryStatus.PENDING_DELIVERY
        elif current is TaskDeliveryStatus.DELIVERY_FAILED and retry_failed:
            reason = self._retry_capability_blocker(
                manifest, formal_result, retry_failed=True
            )
            if reason is not None:
                self._transition_delivery_safe(
                    store,
                    task_id,
                    TaskDeliveryStatus.DELIVERY_FAILED,
                    TaskDeliveryStatus.DELIVERY_FAILED,
                    DeliveryFacts(
                        explicit_retry_failed=True,
                        retry_failed_before_leaving=True,
                        delivery_reason=reason,
                    ),
                    delivery_reason=reason,
                )
                return current, reason
            moved = self._transition_delivery_safe(
                store,
                task_id,
                current,
                TaskDeliveryStatus.PENDING_DELIVERY,
                DeliveryFacts(explicit_retry_failed=True),
            )
            if not moved:
                reason = "显式 retry 在离开 DELIVERY_FAILED 前被状态机拒绝"
                self._transition_delivery_safe(
                    store,
                    task_id,
                    TaskDeliveryStatus.DELIVERY_FAILED,
                    TaskDeliveryStatus.DELIVERY_FAILED,
                    DeliveryFacts(
                        explicit_retry_failed=True,
                        retry_failed_before_leaving=True,
                        delivery_reason=reason,
                    ),
                    delivery_reason=reason,
                )
                return TaskDeliveryStatus.DELIVERY_FAILED, reason
            current = TaskDeliveryStatus.PENDING_DELIVERY
        return current, None

    def _mark_completed_issue_for_repair_if_needed(
        self,
        store: Any,
        task_id: str,
        run_id: str,
        manifest: RunManifest,
        formal_result: str | None,
    ) -> None:
        if formal_result is None:
            return
        current = self._delivery_status_of(store, task_id)
        if current not in (
            TaskDeliveryStatus.PENDING_DELIVERY,
            TaskDeliveryStatus.DELIVERED,
        ):
            return
        reason = self._completed_issue_reason(run_id, manifest, formal_result)
        if reason is None:
            return
        self._transition_delivery_safe(
            store,
            task_id,
            current,
            TaskDeliveryStatus.REPAIRING,
            DeliveryFacts(
                formal_result_registered=True,
                completed_artifact_issue=True,
                explicit_repair=True,
                delivery_reason=reason,
            ),
            delivery_reason=reason,
        )

    def _sync_delivery_after_archive(
        self,
        store: Any,
        task_id: str,
        run_id: str,
        formal_result: str | None,
        *,
        now: datetime | None,
    ) -> RunManifest:
        manifest = self.runs.load_manifest(run_id)
        current = self._delivery_status_of(store, task_id)
        if current is None or formal_result is None:
            return manifest
        issue_reason = self._completed_issue_reason(run_id, manifest, formal_result)
        if issue_reason is not None and current in (
            TaskDeliveryStatus.PENDING_DELIVERY,
            TaskDeliveryStatus.DELIVERED,
        ):
            self._transition_delivery_safe(
                store,
                task_id,
                current,
                TaskDeliveryStatus.REPAIRING,
                DeliveryFacts(
                    formal_result_registered=True,
                    completed_artifact_issue=True,
                    explicit_repair=True,
                    delivery_reason=issue_reason,
                ),
                delivery_reason=issue_reason,
            )
            return manifest
        csv_rec = manifest.find_artifact(
            ArtifactKind.CSV, source_result=formal_result
        )
        report_rec = manifest.find_artifact(
            ArtifactKind.REPORT, source_result=formal_result
        )
        has_failed = any(
            rec is not None and rec.status is ArtifactStatus.FAILED
            for rec in (csv_rec, report_rec)
        )
        if current is TaskDeliveryStatus.PENDING_DELIVERY:
            if has_failed:
                reason = next(
                    (
                        rec.error
                        for rec in (csv_rec, report_rec)
                        if rec is not None and rec.error
                    ),
                    "manifest_failed_artifact",
                )
                self._transition_delivery_safe(
                    store,
                    task_id,
                    current,
                    TaskDeliveryStatus.DELIVERY_FAILED,
                    DeliveryFacts(
                        manifest_failed_artifact=True, delivery_failure=True
                    ),
                    delivery_reason=reason,
                )
            elif self._all_completed_verified(run_id, csv_rec, report_rec):
                self._transition_delivery_safe(
                    store,
                    task_id,
                    current,
                    TaskDeliveryStatus.DELIVERED,
                    DeliveryFacts(
                        formal_result_registered=True,
                        csv_completed=True,
                        report_completed=True,
                        artifact_files_verified=True,
                    ),
                )
        elif (
            current is TaskDeliveryStatus.REPAIRING
            and not has_failed
            and self._all_completed_verified(run_id, csv_rec, report_rec)
        ):
            self._transition_delivery_safe(
                store,
                task_id,
                current,
                TaskDeliveryStatus.DELIVERED,
                DeliveryFacts(repair_verified=True),
            )
        del now
        return manifest

    def _sync_delivery_after_repair(
        self,
        store: Any,
        task_id: str,
        run_id: str,
        formal_result: str,
        failures: list[ArtifactRepairFailure],
        *,
        retry_left_failed_state: bool,
    ) -> None:
        manifest = self.runs.load_manifest(run_id)
        current = self._delivery_status_of(store, task_id)
        if current is None:
            return
        csv_rec = manifest.find_artifact(
            ArtifactKind.CSV, source_result=formal_result
        )
        report_rec = manifest.find_artifact(
            ArtifactKind.REPORT, source_result=formal_result
        )
        all_ok = self._all_completed_verified(run_id, csv_rec, report_rec)
        issue_reason = self._completed_issue_reason(run_id, manifest, formal_result)

        if current is TaskDeliveryStatus.REPAIRING:
            if all_ok:
                self._transition_delivery_safe(
                    store,
                    task_id,
                    current,
                    TaskDeliveryStatus.DELIVERED,
                    DeliveryFacts(repair_verified=True),
                )
            else:
                reason = issue_reason or (
                    failures[0].reason if failures else "repair_artifacts_not_verified"
                )
                # REPAIRING→REPAIRING 失败自环持久 delivery_reason，不清理原产物。
                self._transition_delivery_safe(
                    store,
                    task_id,
                    current,
                    TaskDeliveryStatus.REPAIRING,
                    DeliveryFacts(
                        repair_failed=True, delivery_reason=reason
                    ),
                    delivery_reason=reason,
                )
                self._emit_ledger(
                    task_id,
                    "repair_failed",
                    detail=f"修复校验未通过，保持 REPAIRING 并持久原因: {reason}",
                )
            return

        if current is TaskDeliveryStatus.PENDING_DELIVERY:
            has_failed = any(
                rec is not None and rec.status is ArtifactStatus.FAILED
                for rec in (csv_rec, report_rec)
            )
            if issue_reason is not None:
                self._transition_delivery_safe(
                    store,
                    task_id,
                    current,
                    TaskDeliveryStatus.REPAIRING,
                    DeliveryFacts(
                        formal_result_registered=True,
                        completed_artifact_issue=True,
                        explicit_repair=True,
                        delivery_reason=issue_reason,
                    ),
                    delivery_reason=issue_reason,
                )
            elif has_failed:
                reason = next(
                    (
                        rec.error
                        for rec in (csv_rec, report_rec)
                        if rec is not None and rec.error
                    ),
                    failures[0].reason if failures else "manifest_failed_artifact",
                )
                self._transition_delivery_safe(
                    store,
                    task_id,
                    current,
                    TaskDeliveryStatus.DELIVERY_FAILED,
                    DeliveryFacts(
                        manifest_failed_artifact=True, delivery_failure=True
                    ),
                    delivery_reason=reason,
                )
            elif all_ok and (failures == [] or retry_left_failed_state):
                self._transition_delivery_safe(
                    store,
                    task_id,
                    current,
                    TaskDeliveryStatus.DELIVERED,
                    DeliveryFacts(
                        formal_result_registered=True,
                        csv_completed=True,
                        report_completed=True,
                        artifact_files_verified=True,
                    ),
                )
        # DELIVERY_FAILED 绝不进入 REPAIRING；DELIVERED 只在 completed 文件异常时进入 REPAIRING。
        elif current is TaskDeliveryStatus.DELIVERED and issue_reason is not None:
            self._transition_delivery_safe(
                store,
                task_id,
                current,
                TaskDeliveryStatus.REPAIRING,
                DeliveryFacts(
                    formal_result_registered=True,
                    completed_artifact_issue=True,
                    explicit_repair=True,
                    delivery_reason=issue_reason,
                ),
                delivery_reason=issue_reason,
            )

    def _completed_issue_reason(
        self, run_id: str, manifest: RunManifest, formal_result: str
    ) -> str | None:
        reasons: list[str] = []
        for kind in _DELIVERABLES:
            record = manifest.find_artifact(kind, source_result=formal_result)
            if record is None or record.status is not ArtifactStatus.COMPLETED:
                continue
            try:
                self.runs.verify_artifact(run_id, record)
            except (OSError, ValueError) as error:
                reasons.append(f"{kind.value} 文件缺失或摘要不一致: {_failure_text(error)}")
        return "; ".join(reasons) if reasons else None

    def _all_completed_verified(self, run_id: str, *records: ArtifactRecord | None) -> bool:
        for record in records:
            if record is None or record.status is not ArtifactStatus.COMPLETED:
                return False
            try:
                self.runs.verify_artifact(run_id, record)
            except (OSError, ValueError):
                return False
        return True

    # -- 续测库连接与存在性守卫（绝不创建库） ---------------------------------

    def _store_for_run(self, run_id: str) -> Any | None:
        explicit = self._store if self._store is not None else self._resume_store
        if explicit is not None:
            if getattr(explicit, "available", True) is False:
                raise ArchivalRequestError(
                    f"运行 {run_id} 的续测库显式不可用，拒绝回退为无库旧运行",
                    reason_code="resume_store_unavailable",
                )
            self._assert_store_schema_readable(explicit, run_id)
            return explicit
        factory = self._resume_store_factory
        if factory is None:
            return None
        # 只有已存在的续测库才允许打开；旧运行没有库时绝不调用工厂创建 SQLite。
        # 一旦库文件实际存在，打开失败/schema 版本错误绝不吞掉当“无库旧运行”处理。
        layout_factory = getattr(self.runs, "layout", None)
        db_path: Path | None = None
        if callable(layout_factory):
            try:
                layout = layout_factory(run_id)
            except (OSError, ValueError, KeyError) as error:
                raise ArchivalRequestError(
                    f"运行 {run_id} 的续测库布局不可读: {error}",
                    reason_code="resume_store_layout_unavailable",
                ) from error
            raw_db_path = getattr(layout, "resume_store_path", None)
            if raw_db_path is not None:
                db_path = Path(raw_db_path)
                if not db_path.is_file():
                    return None
        try:
            store = factory(run_id)
        except (OSError, RuntimeError, ValueError) as error:
            code = str(getattr(error, "reason_code", None) or "")
            reason_code = code or "resume_store_open_failed"
            logger.warning(
                "续测库存在/装配但打开失败，拒绝按旧运行回退 run=%s code=%s error=%s",
                run_id,
                reason_code,
                _failure_text(error),
            )
            raise ArchivalRequestError(
                f"运行 {run_id} 的续测库打开失败（{reason_code}）: {_failure_text(error)}",
                reason_code=reason_code,
            ) from error
        if store is None:
            if db_path is not None and db_path.is_file():
                raise ArchivalRequestError(
                    f"运行 {run_id} 的续测库文件存在但工厂返回空，拒绝按旧运行回退",
                    reason_code="resume_store_open_failed",
                )
            return None
        if getattr(store, "available", True) is False:
            raise ArchivalRequestError(
                f"运行 {run_id} 的续测库打开后不可用，拒绝按旧运行回退",
                reason_code="resume_store_unavailable",
            )
        self._assert_store_schema_readable(store, run_id)
        return store

    @staticmethod
    def _assert_store_schema_readable(store: Any, run_id: str) -> None:
        """在写状态/写文件前确认 store 至少能读取任务列表（触发 schema 版本门禁）。"""
        lister = getattr(store, "list_tasks", None)
        if not callable(lister):
            return
        try:
            lister()
        except ResumeStoreError as error:
            code = str(getattr(error, "reason_code", None) or "")
            if code in _SCHEMA_REFUSAL_CODES:
                raise ArchivalRequestError(
                    f"运行 {run_id} 的续测库 schema 版本拒绝（{code}）: {error}",
                    reason_code=code,
                ) from error
            raise ArchivalRequestError(
                f"运行 {run_id} 的续测库读取失败（{code or 'store_read_error'}）: {error}",
                reason_code=code or "store_read_error",
            ) from error

    def _delivery_guard_refusal(
        self,
        run_id: str,
        stage: str,
        manifest: RunManifest,
    ) -> _StageGuardRefusal | None:
        """archive/repair 在任何状态变化或产物写入前复用 S4.1 分类器与执行器。

        返回 ``_StageGuardRefusal`` 表示必须拒绝（已完成 S4.1 执行器持久 unresolved 与
        台账派发）；``None`` 表示可继续原有 S4.2 路径。
        """
        task_id = f"{run_id}:{stage}"
        try:
            store = self._store_for_run(run_id)
        except ArchivalRequestError as error:
            code = str(getattr(error, "reason_code", None) or DELIVERY_CONFLICT_REASON)
            refusal = _StageGuardRefusal(
                reason=str(error),
                reason_code=code,
                delivery_status=None,
                ledger_entries=(),
            )
            entries = (
                formal_publish_intent._make_ledger_entry(
                    task_id, code, detail=f"续测库打开/schema 门禁拒绝: {error}"
                ),
            )
            refusal = replace(refusal, ledger_entries=entries)
            self._dispatch_ledger_entries(refusal.ledger_entries)
            return refusal
        if store is None:
            return None

        task_id = self._task_id_for_stage(store, run_id, stage, self.runs.load_manifest(run_id))
        if task_id is None:
            return None

        refusal = _precheck_stage_windows_with_s41(
            store=store,
            runs=self.runs,
            stage=stage,
            stage_task_id=task_id,
            stage_results=self._stage_results,
            stage_recorder=self._stage_recorder,
            result_path=_stage_result_path(stage),
        )
        if refusal is not None:
            self._dispatch_ledger_entries(refusal.ledger_entries)
        return refusal

    @staticmethod
    def _refused_stage_repair_outcome(
        run_id: str,
        stage: str,
        refusal: _StageGuardRefusal | str,
    ) -> StageArtifactRepairOutcome:
        text = (refusal.reason if isinstance(refusal, _StageGuardRefusal) else refusal).strip()
        entries = refusal.ledger_entries if isinstance(refusal, _StageGuardRefusal) else ()
        text = text or DELIVERY_CONFLICT_REASON
        return StageArtifactRepairOutcome(
            run_id=run_id,
            stage=stage,
            failures=tuple(
                ArtifactRepairFailure(kind, text) for kind in _DELIVERABLES
            ),
            ledger_entries=entries,
        )

    def _refused_archive_outcome(
        self,
        request: ArchivalRequest,
        formal_result: str | None,
        now: datetime | None,
        refusal: _StageGuardRefusal | None = None,
    ) -> ArchivalOutcome:
        """构造本次被拦截的非成功归档返回（仅内存 DTO 视图，不写 manifest/文件）。"""
        entries = refusal.ledger_entries if refusal is not None else ()
        if formal_result == _stage_result_path(request.stage):
            # manifest 已登记正式结果：保留该路径，但明确本次交付产物未归档（pending），
            # 使 archive_status 为 PENDING（非成功）；manifest 与文件现场不变。
            return ArchivalOutcome(
                run_id=request.run_id,
                stage=request.stage,
                test_status=ArchivalTestStatus.COMPLETED,
                formal_result_path=formal_result,
                artifacts=tuple(
                    ArchivedArtifact.pending(kind) for kind in _DELIVERABLES
                ),
                archived_at=utc_now_iso(now),
                ledger_entries=entries,
            )
        return ArchivalOutcome(
            run_id=request.run_id,
            stage=request.stage,
            test_status=ArchivalTestStatus.FAILED,
            formal_result_path=None,
            artifacts=tuple(
                ArchivedArtifact.not_applicable(kind) for kind in _DELIVERABLES
            ),
            archived_at=utc_now_iso(now),
            ledger_entries=entries,
        )

    @staticmethod
    def _read_presence_safe(store: Any, task_id: str) -> dict[str, Any] | None:
        reader = getattr(store, "read_stage_task_presence", None)
        if not callable(reader):
            return None
        try:
            return dict(reader(task_id))
        except (ResumeStoreError, ValueError):
            return None

    @staticmethod
    def _delivery_status_of(store: Any, task_id: str) -> TaskDeliveryStatus | None:
        try:
            summary = store.read_summary(task_id)
        except (ResumeStoreError, ValueError, KeyError):
            return None
        value = getattr(summary, "delivery_status", None)
        if isinstance(value, TaskDeliveryStatus):
            return value
        try:
            return TaskDeliveryStatus(value)
        except (ValueError, TypeError):
            return None

    def _task_id_for_stage(
        self, store: Any, run_id: str, stage: str, manifest: RunManifest
    ) -> str | None:
        canonical = f"{run_id}:{stage}"
        presence = self._read_presence_safe(store, canonical)
        if presence is not None:
            if presence.get("exists") or presence.get("retired"):
                return canonical
        lister = getattr(store, "list_tasks", None)
        if callable(lister):
            try:
                summaries = lister()
            except (ResumeStoreError, ValueError):
                summaries = ()
            matches = [
                item.stage_task_id
                for item in summaries
                if getattr(item, "stage", None) == stage
                and getattr(item, "run_id", None) == run_id
            ]
            if matches:
                return sorted(matches)[0]
        if presence is None and getattr(store, "read_summary", None) is not None:
            try:
                store.read_summary(canonical)
                return canonical
            except (ResumeStoreError, ValueError, KeyError):
                return None
        del manifest
        return None

    def _transition_delivery_safe(
        self,
        store: Any,
        task_id: str,
        current: TaskDeliveryStatus,
        target: TaskDeliveryStatus,
        facts: DeliveryFacts,
        *,
        delivery_reason: str | None = None,
    ) -> bool:
        persist_self_loop = current is target and (
            (target is TaskDeliveryStatus.REPAIRING and facts.repair_failed)
            or (
                target is TaskDeliveryStatus.DELIVERY_FAILED
                and facts.retry_failed_before_leaving
            )
        )
        if current is target and not persist_self_loop:
            return True
        try:
            decision = store.transition_delivery_status(
                DeliveryTransitionRequest(
                    stage_task_id=task_id,
                    expected_current=current,
                    target=target,
                    facts=facts,
                    delivery_reason=delivery_reason,
                )
            )
        except (ResumeStoreError, ValueError) as error:
            logger.warning(
                "交付状态更新被拒绝 task=%s target=%s error=%s",
                task_id,
                target.value,
                _failure_text(error),
            )
            return False
        if getattr(decision, "ledger_required", False):
            self._emit_ledger(
                task_id,
                getattr(decision, "intent_reason", None) or "delivery_state_conflict",
                detail=f"archive/repair 交付状态冲突: {decision.reason_code}",
            )
        return bool(getattr(decision, "allowed", False))

    def _dispatch_ledger_entries(self, entries) -> None:
        """把台账条目写入实例台账出口并回调 ``self._ledger_sink``（绝不让台账随 sink None 丢失）。"""
        for item in entries:
            copied = dict(item)
            self.ledger_entries.append(copied)
            if self._ledger_sink is not None:
                self._ledger_sink(copied)
            logger.warning("归档/修复台账: %s", copied)

    def _emit_ledger(self, task_id: str, reason: str, *, detail: str) -> None:
        entry = {
            "stage_task_id": task_id,
            "reason": reason,
            "detection_entry": "application.archival_service",
            "handling_step": "S4.2",
            "responsible": "S4.2 formal publish / archival owner",
            "detail": detail,
            "ledger_required": True,
        }
        self._dispatch_ledger_entries((entry,))

    # -- 产物补生成 -------------------------------------------------------

    def _repair_completed_artifact(
        self,
        record: ArtifactRecord,
        *,
        stage: str,
        source_result: str,
        source: FileReference,
        run_id: str,
    ) -> ArtifactRepairFailure | None:
        """按 manifest 登记的校验值原样重建一个 completed 产物。

        成功返回 ``None``（文件已原子替换回原路径，manifest 记录保持不变）；失败返回
        带原因的结构化失败，绝不把不同内容覆盖到原路径上。
        """
        if self.generator is None or record.kind not in self.supported_kinds:
            return ArtifactRepairFailure(
                record.kind, "当前生成端口不支持该产物"
            )
        if record.path is None or record.sha256 is None or record.size_bytes is None:
            return ArtifactRepairFailure(
                record.kind, "completed 产物缺少路径或校验值"
            )
        temp_abs: Path | None = None
        try:
            # 临时目标仍在 artifacts/ 下，报告图表也会落在同一目录；只有校验值
            # 与登记一致时才替换正式路径，避免应用版本变化后悄悄交付另一份内容。
            request = ArtifactGenerationRequest(
                run_id=run_id,
                stage=stage,
                kind=record.kind,
                source_result=source_result,
                target_path=record.path + f".repair-{uuid4().hex}.tmp",
            )
            temp_abs = self._artifact_absolute_path(run_id, request.target_path)
            final_abs = self._artifact_absolute_path(run_id, record.path)
            generated = self.generator.generate(request)
            if not isinstance(generated, GeneratedArtifact):
                raise ArtifactGenerationError(
                    "产物生成端口必须返回 GeneratedArtifact，实际: "
                    f"{type(generated).__name__}"
                )
            if generated.path != request.target_path:
                raise ArtifactGenerationError(
                    "产物生成端口返回的路径与请求的受控目标不一致: "
                    f"期望 {request.target_path}，实际 {generated.path}"
                )
            if (
                generated.sha256 != record.sha256
                or generated.size_bytes != record.size_bytes
            ):
                if record.kind is ArtifactKind.REPORT and not request.legacy_plot_names:
                    # 早期报告引用固定图表名；先按新布局重建，摘要不符再按
                    # 旧布局确定性重试。仍不一致则说明内容/环境已变化，不覆盖旧记录。
                    generated = self.generator.generate(
                        replace(request, legacy_plot_names=True)
                    )
                    if not isinstance(generated, GeneratedArtifact):
                        raise ArtifactGenerationError(
                            "产物生成端口必须返回 GeneratedArtifact，实际: "
                            f"{type(generated).__name__}"
                        )
                    if generated.path != request.target_path:
                        raise ArtifactGenerationError(
                            "产物生成端口返回的路径与请求的受控暂存目标不一致: "
                            f"期望 {request.target_path}，实际 {generated.path}"
                        )
                if (
                    generated.sha256 != record.sha256
                    or generated.size_bytes != record.size_bytes
                ):
                    raise ArtifactGenerationError(
                        "重新生成的内容与 manifest 登记不一致"
                        "（应用版本或运行环境已变化），未覆盖原路径"
                    )
            self.runs.publish_artifact(
                run_id,
                record,
                request.target_path,
                expected=record,
                source=source,
                operation=f"repair:{record.kind.value}:{uuid4().hex}",
            )
            try:
                self.runs.verify_artifact(run_id, record)
            except (OSError, ValueError) as error:
                # 复核失败时不能让一份未通过校验的文件留在“已生成”位置。
                _remove_quietly(final_abs)
                raise ArtifactGenerationError(
                    f"补生成后的产物复核失败: {error}"
                ) from error
        except (ArtifactGenerationError, OSError, ValueError) as error:
            reason = _failure_text(error)
            logger.warning(
                "交付产物补生成失败: run=%s stage=%s kind=%s error=%s",
                run_id,
                stage,
                record.kind.value,
                reason,
            )
            return ArtifactRepairFailure(record.kind, reason)
        finally:
            # 仓储冲突/锁错误向上传播时同样必须清理暂存文件；成功发布后该路径已不存在。
            if temp_abs is not None:
                _remove_quietly(temp_abs)
        return None

    def _artifact_absolute_path(self, run_id: str, relative_path: str) -> Path:
        """把运行目录内的产物相对路径解析成绝对路径。"""
        layout_factory = getattr(self.runs, "layout", None)
        if not callable(layout_factory):
            raise ArtifactGenerationError(
                "运行仓储不提供 layout()，无法定位运行目录内的产物"
            )
        try:
            layout = layout_factory(run_id)
        except (OSError, ValueError) as error:
            raise ArtifactGenerationError(
                f"运行 {run_id} 的目录布局不可用: {error}"
            ) from error
        return Path(layout.run_directory) / Path(*relative_path.split("/"))

    # -- 事实校验 ---------------------------------------------------------

    def _load(self, run_id: str) -> RunManifest:
        """读取 manifest；运行不存在或不可读时按归档请求失败上报。"""
        try:
            return self.runs.load_manifest(run_id)
        except FileNotFoundError as error:
            raise ArchivalRequestError(f"运行不存在或不可读: {run_id}") from error
        except ValueError as error:
            raise ArchivalRequestError(
                f"运行 {run_id} 的 manifest 不可用: {error}"
            ) from error

    def _formal_result(
        self,
        manifest: RunManifest,
        request: ArchivalRequest,
        test_status: ArchivalTestStatus,
    ) -> str | None:
        """确认正式结果已写入并登记，返回其在运行目录内的相对路径。"""
        expected = _stage_result_path(request.stage)
        if request.source_result is not None and request.source_result != expected:
            raise ArchivalRequestError(
                f"阶段 {request.stage} 的正式结果只能是 {expected}，"
                f"收到: {request.source_result!r}"
            )
        record = _stage_record(manifest, request.stage)
        if test_status is ArchivalTestStatus.CANCELLED:
            if record.result is not None:
                raise ArchivalRequestError(
                    f"运行 {manifest.run_id} 的阶段 {request.stage} 已取消但仍登记结果 "
                    f"{record.result!r}，归档状态与运行状态不一致"
                )
            return None
        if record.status is not StageStatus.COMPLETED:
            # 阶段失败且没有完成过：没有可归档的正式结果。
            return None
        if record.result != expected:
            raise ArchivalRequestError(
                f"运行 {manifest.run_id} 的阶段 {request.stage} 登记的正式结果不是 "
                f"{expected}，实际: {record.result!r}"
            )
        reference = _registered_reference(manifest, expected, stage=request.stage)
        if reference is None:
            raise ArchivalRequestError(
                f"正式结果 {expected} 未登记到运行 {manifest.run_id} 的 manifest，不能归档"
            )
        if reference.sha256 is None or reference.size_bytes is None:
            raise ArchivalRequestError(
                f"正式结果 {expected} 的 manifest 登记缺少校验值，不能确认已完整写入"
            )
        return expected

    # -- 产物状态编排 -----------------------------------------------------

    def _prepare_artifacts(
        self,
        manifest: RunManifest,
        *,
        source_result: str | None,
        applicable: bool,
        persists_not_applicable: bool,
        retry_failed: bool,
        now: datetime | None,
    ) -> RunManifest:
        """把适用的两类交付产物初始化到 pending，并按需登记显式重试。"""
        if not applicable and not persists_not_applicable:
            # 取消/失败不写产物记录，也不改判任何历史已登记产物。
            return manifest
        for kind in _DELIVERABLES:
            existing = manifest.find_artifact(kind, source_result=source_result)
            if not applicable:
                manifest = self._record_not_applicable(
                    manifest, kind, source_result, existing, now=now
                )
                continue
            if existing is not None and existing.status is ArtifactStatus.NOT_APPLICABLE:
                # 历史 not_applicable 绝不改判；拒绝在同一来源结果上强行改生成。
                raise ArchivalRequestError(
                    f"产物 {kind.value} 已登记为不适用，不能在同一来源结果上改判为待生成: "
                    f"{source_result}"
                )
            if existing is not None and existing.status is ArtifactStatus.COMPLETED:
                # 已完成是终态：复用前必须确认文件仍在且与登记一致，否则“已生成”只是
                # manifest 里的一句声明。发现不一致时按归档请求失败上报，不改写记录。
                self._verify_completed(existing, run_id=manifest.run_id)
                continue
            if (
                existing is not None
                and existing.status is ArtifactStatus.FAILED
                and retry_failed
            ):
                if kind not in self.supported_kinds:
                    logger.info(
                        "跳过产物重试：当前生成端口不支持该类型 run=%s kind=%s",
                        manifest.run_id,
                        kind.value,
                    )
                    continue
                manifest = self._commit(
                    manifest.run_id,
                    lambda current: current.retry_artifact(
                        kind, source_result=source_result, now=now
                    ),
                    now=now,
                )
                continue
            if existing is None:
                manifest = self._commit(
                    manifest.run_id,
                    lambda current: current.with_artifact(
                        ArtifactRecord(
                            kind=kind,
                            status=ArtifactStatus.PENDING,
                            source_result=source_result,
                            created_at=utc_now_iso(now),
                        ),
                        now=now,
                    ),
                    now=now,
                )
        return manifest

    def _verify_completed(self, record: ArtifactRecord, *, run_id: str) -> None:
        """复用已完成产物前确认文件仍存在且与 manifest 登记一致。"""
        try:
            self.runs.verify_artifact(run_id, record)
        except (OSError, ValueError) as error:
            raise ArchivalRequestError(
                f"已完成产物 {record.kind.value} 与 manifest 登记不一致，拒绝复用: "
                f"{record.path}（{error}）"
            ) from error

    def _record_not_applicable(
        self,
        manifest: RunManifest,
        kind: ArtifactKind,
        source_result: str | None,
        existing: ArtifactRecord | None,
        *,
        now: datetime | None,
    ) -> RunManifest:
        """保留旧兼容辅助；S4.2 正式归档不再调用它写入新 not_applicable。"""
        if existing is None:
            return self._commit(
                manifest.run_id,
                lambda current: current.with_artifact(
                    ArtifactRecord(
                        kind=kind,
                        status=ArtifactStatus.NOT_APPLICABLE,
                        source_result=source_result,
                        created_at=utc_now_iso(now),
                    ),
                    now=now,
                ),
                now=now,
            )
        if existing.status is ArtifactStatus.NOT_APPLICABLE:
            return manifest
        raise ArchivalRequestError(
            f"产物 {kind.value} 已登记为 {existing.status.value}，"
            f"不能在同一来源结果上改判为不适用: {source_result or '无正式结果'}"
        )

    def _generate_pending(
        self,
        manifest: RunManifest,
        *,
        stage: str,
        source_result: str,
        now: datetime | None,
    ) -> RunManifest:
        """对仍为 pending 的产物调用生成端口，并把结果登记为 completed / failed。"""
        for kind in _DELIVERABLES:
            record = manifest.find_artifact(kind, source_result=source_result)
            if record is None or record.status is not ArtifactStatus.PENDING:
                continue
            if record.kind not in self.supported_kinds:
                # 端口尚未提供该产物的生成能力：保持 pending，不报假失败、也不谎称完成。
                continue
            updated = self._generate_one(
                record,
                stage=stage,
                source_result=source_result,
                source=_registered_reference(manifest, source_result, stage=stage),
                run_id=manifest.run_id,
                now=now,
            )
            if updated.status is ArtifactStatus.COMPLETED:
                manifest = self.runs.load_manifest(manifest.run_id)
            else:
                manifest = self._commit(
                    manifest.run_id,
                    lambda current: current.with_artifact(updated, now=now),
                    now=now,
                )
        return manifest

    def _generate_one(
        self,
        record: ArtifactRecord,
        *,
        stage: str,
        source_result: str,
        source: FileReference,
        run_id: str,
        now: datetime | None,
    ) -> ArtifactRecord:
        """生成单个产物：失败只影响该产物，不回滚正式结果。

        只把“约定的生成失败”登记为 ``failed``：:class:`ArtifactGenerationError`、
        ``OSError`` 与 ``ValueError``。其它异常（例如来源摘要冲突或端口实现缺陷）
        不在这里兜底，向上抛出。
        """
        target_path = default_artifact_path(stage, record.kind)
        target = Path(target_path)
        staged_path = f"{target.parent.as_posix()}/.{target.name}.{uuid4().hex}.tmp"
        request = ArtifactGenerationRequest(
            run_id=run_id,
            stage=stage,
            kind=record.kind,
            source_result=source_result,
            target_path=staged_path,
        )
        temp_abs = self._artifact_absolute_path(run_id, staged_path)
        final_abs = self._artifact_absolute_path(run_id, target_path)
        try:
            if final_abs.exists() and not final_abs.is_file():
                label = "CSV " if record.kind is ArtifactKind.CSV else "报告"
                raise ArtifactGenerationError(f"{label}写入失败: 目标不是普通文件 {target_path}")
            generated = self.generator.generate(request)
            if not isinstance(generated, GeneratedArtifact):
                raise ArtifactGenerationError(
                    "产物生成端口必须返回 GeneratedArtifact，实际: "
                    f"{type(generated).__name__}"
                )
            if generated.path != staged_path:
                raise ArtifactGenerationError(
                    "产物生成端口返回的路径与请求的受控暂存目标不一致: "
                    f"期望 {staged_path}，实际 {generated.path}"
                )
            updated = record.transition_to(
                ArtifactStatus.COMPLETED,
                path=target_path,
                sha256=generated.sha256,
                size_bytes=generated.size_bytes,
                now=now,
            )
        except (ArtifactGenerationError, OSError, ValueError) as error:
            _remove_quietly(temp_abs)
            reason = _failure_text(error)
            logger.warning(
                "自动归档产物生成失败: run=%s kind=%s stage=%s error=%s",
                run_id,
                record.kind.value,
                stage,
                reason,
            )
            return record.transition_to(
                ArtifactStatus.FAILED, error=reason, now=now
            )

        # 生成已结束，正式路径只能在仓储运行锁内发布；迟到任务不能覆盖 completed。
        try:
            self.runs.publish_artifact(
                run_id,
                updated,
                staged_path,
                expected=record,
                source=source,
                operation=f"archive:{record.kind.value}:{uuid4().hex}",
                now=now,
            )
        except OSError as error:
            reason = _failure_text(error)
            logger.warning(
                "自动归档产物发布失败: run=%s kind=%s stage=%s error=%s",
                run_id, record.kind.value, stage, reason,
            )
            return record.transition_to(ArtifactStatus.FAILED, error=reason, now=now)
        finally:
            _remove_quietly(temp_abs)
        return updated

    def _commit(
        self, run_id: str, mutation, *, now: datetime | None
    ) -> RunManifest:
        """在最新 manifest 上执行纯内存变更并原子提交。"""
        return self.runs.mutate_manifest(
            run_id, mutation, operation="archive", now=now
        )


# -- 阶段完成边界的调用入口 -------------------------------------------------


def archive_completed_stage(
    service: ResultArchivalService | None,
    *,
    run_id: str,
    stage: str,
) -> ArchivalOutcome | None:
    """在阶段成功提交后自动归档，返回结构化结果供上层展示。

    这是应用层测量用例唯一的自动归档入口。归档是**测量之后**的动作：

    - ``service`` 为 ``None``（旧兼容流程、无运行契约）时什么都不做，返回 ``None``；
    - 产物级失败已经在服务内部登记进 manifest 并按结构化状态返回，不算归档失败；
    - 只有归档契约里可预期的失败（:class:`ArchivalRequestError`、manifest 写回失败）
      被降级为错误日志，正式结果、阶段状态和测量返回值都不受影响；
    - 其它异常仍然上抛：端口或服务实现缺陷不能被静默成“归档成功”。
    """
    if service is None:
        return None
    try:
        return service.archive(ArchivalRequest(run_id=run_id, stage=stage))
    except (OSError, ValueError, RunRepositoryError) as error:
        logger.error(
            "阶段完成后的自动归档失败: run=%s stage=%s error=%s",
            run_id,
            stage,
            str(error) or type(error).__name__,
        )
        return None


# -- 纯函数工具 -----------------------------------------------------------


def _declared_kinds(
    generator: ResultArtifactGeneratorPort | None,
) -> frozenset[ArtifactKind]:
    """读取端口可选声明的 ``supported_kinds``；未声明时视为支持全部交付产物。"""
    if generator is None:
        return frozenset()
    declared = getattr(generator, "supported_kinds", None)
    if declared is None:
        return _DELIVERABLE_KINDS
    if isinstance(declared, (str, bytes)) or not isinstance(
        declared, (list, tuple, set, frozenset)
    ):
        raise TypeError("产物生成端口的 supported_kinds 必须是产物类型集合")
    kinds = set()
    for item in declared:
        try:
            kind = ArtifactKind(item)
        except ValueError as error:
            raise TypeError(f"产物生成端口声明了未知产物类型: {item!r}") from error
        if kind not in _DELIVERABLE_KINDS:
            raise TypeError(f"归档只汇总 CSV 与报告产物，端口声明了: {kind.value}")
        kinds.add(kind)
    return frozenset(kinds)


def _stage_record(manifest: RunManifest, stage: str):
    try:
        return manifest.stage(stage)
    except KeyError as error:
        raise ArchivalRequestError(
            f"运行 {manifest.run_id} 的 manifest 缺少阶段 {stage}"
        ) from error


def _stage_result_path(stage: str) -> str:
    """返回阶段的固定正式结果引用路径；主功放使用显式主结果路径。"""
    if stage == STAGE_AMPLIFIER:
        return AMPLIFIER_RESULT_PATH
    expected = default_stage_result_path(stage)
    if expected is None:
        raise ArchivalRequestError(f"阶段 {stage} 没有固定的正式结果路径")
    return expected


def _derive_test_status(
    manifest: RunManifest, stage: str
) -> ArchivalTestStatus:
    """按 manifest 的阶段/运行状态推导归档测试语义。

    阶段已完成且运行整体 ``completed`` 时为 ``completed``；阶段已完成而运行仍在
    进行（含 ``running`` / ``interrupted`` 等非终态）时为 ``partial``，此时三类
    阶段同样适用 CSV 与报告交付产物。
    """
    record = _stage_record(manifest, stage)
    if manifest.status is RunStatus.CANCELLED or record.status is StageStatus.CANCELLED:
        return ArchivalTestStatus.CANCELLED
    if manifest.status is RunStatus.FAILED or record.status is StageStatus.FAILED:
        return ArchivalTestStatus.FAILED
    if record.status is StageStatus.SKIPPED:
        raise ArchivalRequestError(
            f"运行 {manifest.run_id} 的阶段 {stage} 被跳过，没有可归档的正式结果"
        )
    if record.status is not StageStatus.COMPLETED:
        raise ArchivalRequestError(
            f"运行 {manifest.run_id} 的阶段 {stage} 尚未完成"
            f"（当前 {record.status.value}），不能归档"
        )
    if manifest.status is not RunStatus.COMPLETED:
        return ArchivalTestStatus.PARTIAL
    unfinished = [
        name
        for name, item in manifest.stages.items()
        if item.status not in _FINISHED_STAGE_STATUSES
    ]
    if unfinished:
        raise ArchivalRequestError(
            f"运行 {manifest.run_id} 标记为 completed 但仍有未完成阶段: "
            + ", ".join(
                f"{name}={manifest.stage(name).status.value}" for name in unfinished
            )
        )
    return ArchivalTestStatus.COMPLETED


def _registered_reference(
    manifest: RunManifest, path: str, *, stage: str
) -> FileReference | None:
    """在 manifest 的 inputs/outputs 中查找正式结果登记。"""
    for reference in (*manifest.inputs, *manifest.outputs):
        if reference.path != path:
            continue
        if reference.stage is not None and reference.stage != stage:
            raise ArchivalRequestError(
                f"正式结果 {path} 登记的阶段是 {reference.stage}，"
                f"与归档阶段 {stage} 不一致"
            )
        return reference
    return None


def _archived_artifact(
    manifest: RunManifest,
    kind: ArtifactKind,
    source_result: str | None,
    *,
    required: bool,
    force_not_applicable: bool = False,
) -> ArchivedArtifact:
    """把 manifest 产物记录映射成归档 DTO；``required`` 时记录缺失视为契约破坏。"""
    if force_not_applicable:
        return ArchivedArtifact.not_applicable(kind)
    record = manifest.find_artifact(kind, source_result=source_result)
    if record is None:
        if required:
            raise ArchivalRequestError(
                f"manifest 缺少产物记录 {kind.value} <- "
                f"{source_result or '无正式结果'}"
            )
        return ArchivedArtifact.not_applicable(kind)
    if record.status is ArtifactStatus.COMPLETED:
        if record.path is None:
            raise ArchivalRequestError(f"completed 产物 {kind.value} 没有登记路径")
        return ArchivedArtifact.completed(kind, record.path)
    if record.status is ArtifactStatus.FAILED:
        return ArchivedArtifact.failed(kind, record.error or "产物生成失败")
    if record.status is ArtifactStatus.PENDING:
        return ArchivedArtifact.pending(kind)
    return ArchivedArtifact.not_applicable(kind)


def _failure_text(error: BaseException) -> str:
    """把产物生成失败转成可登记的非空文本。"""
    message = str(error).strip()
    return message or type(error).__name__


def _remove_quietly(path: Path) -> None:
    """清理补生成的临时文件；清理失败不覆盖已经上报的原因。"""
    try:
        path.unlink()
    except OSError:
        pass


__all__ = [
    "ArchivalRequestError",
    "ResultArchivalService",
    "archive_completed_stage",
]
