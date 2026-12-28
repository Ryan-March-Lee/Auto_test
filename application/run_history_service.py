"""历史运行管理的应用用例。

把“导出页面”收敛成“历史运行/结果管理”后，页面需要三件事：

1. **列出历史运行及其阶段/产物状态**：事实来自 :class:`RunArchiveStatusPort`
   （只读 manifest 与运行目录），页面不接触路径，也不判断文件是否存在；
2. **补生成交付产物**：缺失的 ``completed`` 产物按 manifest 登记的校验值原样重建，
   ``failed`` 产物显式重试一次；两者都复用 :class:`application.archival_service.
   ResultArchivalService`，把产物写回**原运行目录**的受控路径，而不是另存副本
   （另存副本走 :class:`application.export_service.ResultExportUseCase`）；
3. **删除用户选中的历史运行**：整目录删除，只接受历史列表中的运行标识；进行中的
   运行明确拒绝，未知运行与单个删除失败按运行逐项返回，不影响同批次的其它运行；
4. **按结果定位最终报告**（S4.3）：经 S1.1 只读发现/摘要端口的只读方法
   （``load_task`` / ``read_summary``）与规范 ``stage_task_id={run_id}:{stage}``、
   确定性 ``measurement_id`` 只读核对归属（只读发现端口由 ``_report_discovery``
   或只读依赖的 ``report_discovery`` 属性提供，不改变本用例公开的构造签名，
   也不接入任何管理写入端口、不打开 SQLite 连接、不执行 SQL）：
   已确认归属新阶段任务的正式结果（覆盖线损、驱放、主功放，未完成阶段任务除外）按所属
   运行 manifest 中该阶段正式结果 ``source_result`` 的 ``REPORT`` ``ArtifactRecord`` 定位，
   并复用 ``RunRepositoryPort.verify_artifact`` 校验文件存在性与摘要/大小（``completed``
   且校验通过→``AVAILABLE``、``pending`` 或无记录→``PENDING``、``failed``→``UNAVAILABLE``
   含原因、``completed`` 文件缺失→``MISSING``、摘要/读取异常→``UNAVAILABLE`` 提示显式修复；
   新阶段任务不继承历史 ``not_applicable``（若 manifest 异常残留该记录则返回 ``UNAVAILABLE``
   且不携带位置，manifest 原记录不改写）。
   定位绝不触发产物生成、不写库、不取会话锁、不调用仪器、不产生 stage-dir 报告。无阶段任务
   归属的旧历史结果保持原兼容路径：旧非主功放固定 ``NOT_APPLICABLE``；旧运行目录完整结果按
   运行内来源路径精确定位；无匹配 manifest 报告的遗留阶段目录结果仅只读定位既有
   ``<id>_report.html`` sidecar。旧部分结果与非 ``completed`` 结果仅供只读历史查看，
   不作为正式报告来源。

边界：

- 重新生成只接受历史列表中的 ``run_id``：用例自己重新列一遍运行摘要并核对，页面无法
  用任意字符串触发归档；阶段取自已登记产物所属的阶段，不接受调用方指定。
- 删除同样先核对历史列表，并额外依赖独立的 :class:`RunDeletionPort`：历史浏览、
  导出与位置端口仍是只读的，删除能力不能从查询对象上“顺手”获得。
- 用例不读文件、不拼路径、不生成页面文案：产物路径与失败原因都在
  :class:`application.dto.archival.ArchivalOutcome` 里，措辞由界面层生成；删除的
  逐项失败原因由删除端口给出，页面负责展示。报告定位同样只返回位置与原因，用户
  可见文案属于页面。
- 运行不可用、没有失败产物、未装配归档/删除服务或归档契约失败，统一抛出
  :class:`RunHistoryRequestError`；其它异常（端口实现缺陷）不在这里兜底。
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any, Iterable

from application.archival_service import ResultArchivalService
from application.dto.measurement_results import MeasurementStatus
from application.dto.archival import (
    ArchivalOutcome,
    ArchivalRequest,
    ArtifactRepairOutcome,
)
from application.dto.run_deletion import RunDeletionFailure, RunDeletionOutcome
from application.dto.run_history import (
    ResultReportLocation,
    ResultReportState,
    RunHistorySummary,
)
from application.ports.gui_data_service import (
    RESULT_SOURCE_STAGE,
    ResultQueryPort,
    RunArchiveStatusPort,
    RunDeletionPort,
    RunLocationPort,
)
from application.ports.resume_store import ResumeStoreError
from application.ports.result_artifacts import ArtifactGenerationError
from application.ports.run_repository import RunRepositoryError, SessionOwnershipPort
from application.ports.stage_result_repository import measurement_stage_for_type
from domain.resume.models import (
    ResumeLifecycleState,
    TaskDeliveryStatus,
    parse_stage_task_id,
)
from domain.run.models import (
    AMPLIFIER_RESULT_PATH,
    CABLE_LOSS_INPUT_PATH,
    DRIVER_MAPPING_INPUT_PATH,
    ArtifactKind,
    ArtifactStatus,
    RunStatus,
    StageStatus,
)

logger = logging.getLogger("pa_auto_test." + __name__)

# S4.1 冻结公式 ``f"{stage}_{SHA256(...)[:32]}"`` 的身份形态；完整公式与计算只归
# ``application.resume.formal_result_builder`` 所有，这里只做只读归属形态匹配。
_DETERMINISTIC_STAGE_MID_PATTERN = {
    "cable_loss": re.compile(r"^cable_loss_[0-9a-f]{32}$"),
    "driver_mapping": re.compile(r"^driver_mapping_[0-9a-f]{32}$"),
    "amplifier": re.compile(r"^amplifier_[0-9a-f]{32}$"),
}


class RunHistoryRequestError(ValueError):
    """历史运行请求无法执行：运行不可用、不在历史列表中，或没有可重新生成的产物。"""


class RunHistoryArgumentError(RunHistoryRequestError):
    """历史请求的调用参数无效。"""


class RunHistoryNotFoundError(RunHistoryRequestError):
    """请求的运行不在历史列表中。"""


class RunHistoryService:
    """历史运行查询、交付产物补生成与用户删除的用例入口。"""

    def __init__(
        self,
        *,
        statuses: RunArchiveStatusPort,
        archival: ResultArchivalService | None = None,
        locations: RunLocationPort | None = None,
        deletions: RunDeletionPort | None = None,
        results: ResultQueryPort | None = None,
        session_ownership: SessionOwnershipPort | None = None,
    ) -> None:
        if not callable(getattr(statuses, "list_run_summaries", None)):
            raise TypeError("历史运行服务需要状态端口提供 list_run_summaries()")
        if archival is not None and not callable(getattr(archival, "archive", None)):
            raise TypeError("历史运行服务的归档入口必须提供 archive()")
        if locations is not None and not callable(
            getattr(locations, "artifact_location", None)
        ):
            raise TypeError("历史运行服务的位置入口必须提供 artifact_location()")
        if deletions is not None and not callable(
            getattr(deletions, "delete_run", None)
        ):
            raise TypeError("历史运行服务的删除入口必须提供 delete_run(run_id)")
        if session_ownership is not None and not callable(
            getattr(session_ownership, "is_session_active", None)
        ):
            raise TypeError("历史运行服务的会话所有权端口必须提供 is_session_active()")
        if results is not None and (
            not callable(getattr(results, "list_results", None))
            or not callable(getattr(results, "load", None))
        ):
            raise TypeError(
                "历史运行服务的结果查询入口必须提供 list_results() 与 load(result_id)"
            )
        self.statuses = statuses
        self.archival = archival
        self.locations = locations
        self.deletions = deletions
        self.results = results
        self.session_ownership = session_ownership
        # S4.3 报告归属只读端口：保持 S1.4f 冻结的 __init__ 签名不变，不新增公开参数。
        # 由测试 fixture 或后续生产组合根在构造后显式写入只读发现端口（load_task/read_summary），
        # 或经现有只读位置/状态依赖上的 ``report_discovery`` 属性提供；不参与整运行删除链。
        self._report_discovery: Any | None = None

    # -- 查询 ---------------------------------------------------------------

    def list_runs(self) -> tuple[RunHistorySummary, ...]:
        """返回历史运行摘要；读取失败按请求错误上报，不返回半份列表。"""
        try:
            summaries = self.statuses.list_run_summaries()
        except (OSError, ValueError, RunRepositoryError) as error:
            raise RunHistoryRequestError(f"无法读取历史运行列表: {error}") from error
        return tuple(summaries)

    # -- 重新生成 -----------------------------------------------------------

    def regenerate_failed_artifacts(self, run_id: str) -> ArchivalOutcome:
        """对已登记运行重新生成失败的交付产物，写回原运行目录。

        ``run_id`` 必须先出现在历史列表中：这样“重新生成”只能基于已登记的运行，
        不能把任意字符串或运行目录外的位置当作输入。
        """
        summary = self._require_run(run_id)
        stage = summary.regeneration_stage
        if stage is None:
            raise RunHistoryRequestError(
                f"运行 {summary.run_id} 没有失败的交付产物，无需重新生成"
            )
        if self.archival is None:
            raise RunHistoryRequestError("未装配归档服务，无法重新生成交付产物")
        try:
            return self.archival.archive(
                ArchivalRequest(run_id=summary.run_id, stage=stage),
                retry_failed=True,
            )
        except (OSError, ValueError, RunRepositoryError) as error:
            # ArchivalRequestError 是 ValueError；manifest 写回失败是 OSError。这里只把
            # 可预期的归档失败转成历史请求错误，正式结果与 manifest 保持原样。
            raise RunHistoryRequestError(
                f"运行 {summary.run_id} 的产物重新生成失败: {error}"
            ) from error

    def repair_artifacts(
        self, run_id: str, *, retry_failed: bool = True
    ) -> ArtifactRepairOutcome:
        """按固定阶段顺序遍历修复已登记运行中缺失或失败的交付产物。

        与 :meth:`regenerate_failed_artifacts` 不同，本入口同时处理“文件被误删”：
        ``completed`` 记录的文件缺失时按 manifest 登记的校验值原样重建，不重跑测量，
        也不改写 ``completed`` 记录。按 ``cable_loss → driver_mapping → amplifier``
        遍历本运行已登记正式结果的完成阶段（含整体 ``PARTIAL`` 但本阶段已完成），
        每个阶段只修复自己的 ``(source_result, kind)`` 产物；返回的
        :class:`ArtifactRepairOutcome` 在 ``stages`` 中给出逐阶段完整结果，顶层为
        兼容旧调用方的去重摘要（多阶段任一阶段失败则 ``has_failures`` 为真）。
        方法签名保持不变。运行不可用、没有归档服务或归档契约失败时抛出
        :class:`RunHistoryRequestError`；参数无效与运行未登记分别抛出
        :class:`RunHistoryArgumentError` 与 :class:`RunHistoryNotFoundError`。
        """
        if not isinstance(retry_failed, bool):
            raise RunHistoryArgumentError("retry_failed 必须是布尔值")
        summary = self._require_run(run_id)
        if self.archival is None:
            raise RunHistoryRequestError("未装配归档服务，无法补生成交付产物")
        repair = getattr(self.archival, "repair_artifacts", None)
        if not callable(repair):
            raise RunHistoryRequestError("归档服务不支持补生成交付产物")
        try:
            return repair(summary.run_id, retry_failed=retry_failed)
        except (OSError, ValueError, RunRepositoryError) as error:
            raise RunHistoryRequestError(
                f"运行 {summary.run_id} 的交付产物补生成失败: {error}"
            ) from error

    # -- 删除 ---------------------------------------------------------------

    def delete_runs(self, run_ids: Iterable[str]) -> RunDeletionOutcome:
        """经独立历史授权链删除选中的历史运行容器目录（整运行及其全部阶段、结果与产物）。

        本入口仅用于用户对整运行容器单独明确确认后的历史批量删除，授权范围覆盖整个
        ``run_id`` 及全部阶段、正式结果与产物；与「未完成测量」阶段删除
        （``ResumeManagementPort.delete_task``）互不替代、互不借用。本服务不依赖
        ``ResumeManagementPort``；底层 ``RunDeletionPort.delete_run`` 统一经
        ``FileRunDeletion.delete_run`` → ``RunRepositoryPort.discard_run`` →
        ``recover_interrupted_deletions``（``pg01-run-deletion-v2``）执行。

        ``run_ids`` 必须是历史列表中已登记的运行标识：用例先重新列出摘要并核对，
        页面无法用任意字符串触发目录删除。进行中的运行、未知运行、活动会话占用
        （无论 ``session_ownership`` 是否装配，底层非重入会话锁均硬拒）、续测库
        损坏/归属不明或 ``store_read_error`` 拒清，以及单个删除失败都按
        :class:`RunDeletionFailure` 逐项返回，**不中断**同一批次的其它运行。
        """
        normalized = _unique_run_ids(run_ids)
        if self.deletions is None:
            raise RunHistoryRequestError("未装配运行删除入口，无法删除历史运行")
        summaries = {summary.run_id: summary for summary in self.list_runs()}
        deleted: list[str] = []
        failures: list[RunDeletionFailure] = []
        for run_id in normalized:
            summary = summaries.get(run_id)
            if summary is None:
                failures.append(
                    RunDeletionFailure(run_id, "运行不在历史列表中")
                )
                continue
            if summary.run_status is RunStatus.RUNNING:
                failures.append(
                    RunDeletionFailure(run_id, "运行正在进行中，不能删除")
                )
                continue
            if self.session_ownership is not None:
                try:
                    active_session = self.session_ownership.is_session_active(run_id)
                except (OSError, ValueError, RunRepositoryError) as error:
                    failures.append(
                        RunDeletionFailure(run_id, f"无法确认会话所有权，拒绝删除: {error}")
                    )
                    continue
                if active_session:
                    failures.append(
                        RunDeletionFailure(run_id, "运行存在活动测量会话，不能删除")
                    )
                    continue
            try:
                self.deletions.delete_run(run_id)
            except (OSError, ValueError, RunRepositoryError) as error:
                logger.warning("删除历史运行 %s 失败: %s", run_id, error)
                failures.append(
                    RunDeletionFailure(run_id, f"删除运行目录失败: {error}")
                )
            else:
                logger.info("已删除历史运行 %s", run_id)
                deleted.append(run_id)
        return RunDeletionOutcome(tuple(deleted), tuple(failures))

    # -- 位置定位 -----------------------------------------------------------

    def artifact_location(
        self,
        run_id: str,
        kind: ArtifactKind,
        *,
        source_result: str | None = None,
    ) -> str | None:
        """返回历史运行中某类交付产物的本地位置；没有可用产物时返回 ``None``。"""
        summary = self._require_run(run_id)
        if not isinstance(kind, ArtifactKind):
            raise RunHistoryRequestError(f"未知的交付产物类型: {kind!r}")
        if source_result is not None and (
            not isinstance(source_result, str) or not source_result.strip()
        ):
            raise RunHistoryRequestError("来源结果标识必须是非空字符串或 None")
        if self.locations is None:
            raise RunHistoryRequestError("未装配运行位置入口，无法打开交付产物")
        try:
            target = self.locations.artifact_location(
                summary.run_id, kind, source_result=source_result
            )
        except (OSError, ValueError, RunRepositoryError) as error:
            raise RunHistoryRequestError(
                f"运行 {summary.run_id} 的{kind.value}产物位置不可用: {error}"
            ) from error
        return target if isinstance(target, str) and target.strip() else None

    def report_for_result(self, result_id: str) -> ResultReportLocation:
        """按历史结果只读定位它的报告（S4.3：新阶段任务优先走 manifest，旧历史保持兼容）。

        结果不在历史列表中属于调用错误，直接抛 :class:`RunHistoryRequestError`；
        报告待生成、缺失、失败或不可打开属于可展示状态，用 ``ResultReportState`` 结构化返回。
        全过程只读：不调用生成、不打开/写入 SQLite、不取会话锁、不调用仪器。
        """
        if not isinstance(result_id, str) or not result_id.strip():
            raise RunHistoryRequestError("打开测试报告必须指定历史结果标识")
        if self.results is None:
            return ResultReportLocation(
                result_id,
                ResultReportState.UNAVAILABLE,
                reason="未装配历史结果查询，无法定位测试报告",
            )
        try:
            rows = self.results.list_results()
        except (OSError, ValueError, RunRepositoryError) as error:
            raise RunHistoryRequestError(f"无法读取历史结果列表: {error}") from error
        row = next((item for item in rows if item.result_id == result_id), None)
        if row is None:
            raise RunHistoryRequestError(
                f"结果不在历史列表中，无法打开测试报告: {result_id}"
            )
        if not row.run_id and row.source != RESULT_SOURCE_STAGE:
            return ResultReportLocation(
                result_id,
                ResultReportState.UNAVAILABLE,
                reason="历史结果没有登记所属运行，无法定位测试报告",
            )
        try:
            loaded = self.results.load(result_id)
        except (OSError, ValueError, RunRepositoryError) as error:
            return ResultReportLocation(
                result_id,
                ResultReportState.UNAVAILABLE,
                reason=f"无法读取历史结果: {error}",
            )

        measurement_id = loaded.result.measurement_id
        try:
            stage_name = measurement_stage_for_type(
                loaded.result.measurement_type
            ).value
        except (ValueError, TypeError):
            stage_name = None

        owner_run_id = row.run_id or (
            loaded.result.run_id if row.source == RESULT_SOURCE_STAGE else None
        )
        ownership = "not_task"
        task_summary = None
        if owner_run_id and stage_name is not None:
            ownership, task_summary = self._resolve_stage_task_ownership(
                owner_run_id,
                stage_name,
                loaded.result.measurement_type,
                measurement_id,
            )

        if ownership == "unresolved":
            return ResultReportLocation(
                result_id,
                ResultReportState.UNAVAILABLE,
                reason="阶段任务存档归属暂无法经只读发现端口确认，拒绝猜测报告来源",
            )

        if ownership == "task":
            # 已确认属于新阶段任务（含三阶段）：严格按 manifest REPORT ArtifactRecord 映射，
            # 绝不回退 stage-dir sidecar 或伪作旧记录，也不把未完成/非 completed 结果当正式来源打开。
            assert task_summary is not None
            if task_summary.delivery_status is TaskDeliveryStatus.MEASURING:
                return ResultReportLocation(
                    result_id,
                    ResultReportState.UNAVAILABLE,
                    reason="阶段任务尚未完成测量，不能作为正式结果定位或打开测试报告",
                )
            if task_summary.resume_state is ResumeLifecycleState.DELETED:
                return ResultReportLocation(
                    result_id,
                    ResultReportState.UNAVAILABLE,
                    reason="阶段任务已删除，不能作为正式结果定位或打开测试报告",
                )
            if getattr(loaded.result, "status", None) is not MeasurementStatus.COMPLETED:
                return ResultReportLocation(
                    result_id,
                    ResultReportState.UNAVAILABLE,
                    reason="该结果不是 completed 正式状态，仅作只读查看，不能作为正式报告来源",
                )
            if not isinstance(measurement_id, str) or not measurement_id.strip():
                return ResultReportLocation(
                    result_id,
                    ResultReportState.UNAVAILABLE,
                    reason="阶段结果缺少测量身份，无法按阶段任务定位测试报告",
                )
            run_repo = self._run_repository()
            if run_repo is None:
                return ResultReportLocation(
                    result_id,
                    ResultReportState.UNAVAILABLE,
                    reason="未装配运行只读仓储，无法校验新阶段任务报告 manifest 记录",
                )
            try:
                manifest = run_repo.load_manifest(owner_run_id)
            except (OSError, ValueError, RunRepositoryError) as error:
                return ResultReportLocation(
                    result_id,
                    ResultReportState.UNAVAILABLE,
                    reason=f"读取所属运行 manifest 失败: {error}",
                )
            # 来源与确定性身份核对：行来源（run::...）或同阶段新身份与 manifest 已登记
            # 正式指针不一致时，不冒充该阶段任务的正式结果；旧非主功放仍回旧历史
            # NOT_APPLICABLE，旧完整主功放回旧运行目录精确定位。
            registered_source = self._registered_stage_source(stage_name, manifest)
            belongs_to_stage_task = self._matches_stage_task_result(
                row,
                stage_name,
                measurement_id,
                registered_source,
            )
            if not belongs_to_stage_task:
                return self._legacy_non_task_result_report(
                    result_id, loaded, row, stage_name, measurement_id
                )
            stage_record = manifest.stages.get(stage_name)
            if (
                registered_source is None
                or stage_record is None
                or stage_record.status is not StageStatus.COMPLETED
            ):
                # 新阶段任务正式结果尚未在 manifest 完成登记：不借用默认路径上可能存在的
                # 旧产物记录，也不回退 stage-dir sidecar，明确按“尚无产物记录”返回 PENDING。
                return ResultReportLocation(
                    result_id,
                    ResultReportState.PENDING,
                    reason="新阶段任务正式结果尚未在 manifest 完成登记，测试报告尚无产物记录（待生成后可打开）",
                )
            expected_source = registered_source
            pointer_error = self._pointer_measurement_mismatch(
                run_repo, owner_run_id, stage_record, measurement_id
            )
            if pointer_error is not None:
                return ResultReportLocation(
                    result_id, ResultReportState.UNAVAILABLE, reason=pointer_error
                )
            record = manifest.find_artifact(
                ArtifactKind.REPORT, source_result=expected_source
            )
            return self._report_from_manifest_record(
                run_repo, owner_run_id, record, result_id, new_stage_task=True
            )

        return self._legacy_non_task_result_report(
            result_id, loaded, row, stage_name, measurement_id
        )

    def _legacy_non_task_result_report(
        self,
        result_id: str,
        loaded: Any,
        row: Any,
        stage_name: str | None,
        measurement_id: str | None,
    ) -> ResultReportLocation:
        """未归属（或未命中）新阶段任务正式结果时的旧历史兼容定位。"""
        if not loaded.result.is_amplifier:
            return ResultReportLocation(
                result_id,
                ResultReportState.NOT_APPLICABLE,
                reason="只有主功放测试结果会生成测试报告",
            )
        if getattr(loaded.result, "status", None) is not MeasurementStatus.COMPLETED:
            # 旧部分结果（如 results/*_partial.json）只读可见，但不是正式报告来源，
            # 绝不返回可供打开或引导生成正式报告的 MISSING/AVAILABLE 位置。
            return ResultReportLocation(
                result_id,
                ResultReportState.UNAVAILABLE,
                reason="部分/非完成历史结果仅供只读查看，不是正式报告来源",
            )
        if row.source != RESULT_SOURCE_STAGE:
            return self._legacy_run_report(result_id, row)

        # 遗留阶段目录主功放结果。
        if measurement_id is None:
            return ResultReportLocation(
                result_id,
                ResultReportState.UNAVAILABLE,
                reason="阶段结果缺少测量身份，无法定位同目录测试报告",
            )
        # 已登记 manifest REPORT 记录（且来源指针身份与本次 measurement_id 精确匹配）的
        # 阶段结果按 manifest 定位唯一权威报告；无匹配记录时只读回退旧 sidecar 定位。
        manifest_location = self._manifest_stage_report_if_registered(
            result_id, row, stage_name, measurement_id
        )
        if manifest_location is not None:
            return manifest_location
        return self._report_for_stage_result(
            result_id, loaded.result.measurement_type, measurement_id
        )

    # -- 报告归属与 manifest 只读定位辅助（S4.3） ----------------------------

    @staticmethod
    def _stage_source_result(stage_name: str, manifest: Any) -> str | None:
        stage_record = manifest.stages.get(stage_name)
        if (
            stage_record is not None
            and isinstance(stage_record.result, str)
            and stage_record.result
            and stage_record.status is StageStatus.COMPLETED
        ):
            return stage_record.result
        return None

    @staticmethod
    def _registered_stage_source(stage_name: str | None, manifest: Any) -> str | None:
        if stage_name is None:
            return None
        return RunHistoryService._stage_source_result(stage_name, manifest)

    def _matches_stage_task_result(
        self,
        row: Any,
        stage_name: str,
        measurement_id: str,
        registered_source: str | None,
    ) -> bool:
        """判断当前结果是否就是该 ``stage_task_id`` 的正式结果（而非同 run_id 旧/旁支结果）。"""
        run_id = row.run_id
        if row.source != RESULT_SOURCE_STAGE:
            # 旧运行目录文档（含经引用指针解析到正式正文的情形）：仅当它的运行内来源
            # 正是 manifest 该阶段登记的正式结果路径时才属于该阶段任务。
            return (
                registered_source is not None
                and row.source_result == registered_source
            )

        run_repo = self._run_repository()
        pointer_mid = (
            self._read_pointer_measurement_id(run_repo, run_id, registered_source)
            if run_repo is not None and registered_source is not None
            else None
        )
        if pointer_mid is not None:
            # manifest 来源指针已明确绑定 measurement_id：只有身份精确相等的结果才是
            # 该阶段正式结果，其它阶段目录文件不借用本阶段任务的 manifest 报告。
            return pointer_mid == measurement_id
        # 尚无已绑定身份的 manifest 来源指针：按 S4.1 冻结确定性身份格式核对
        # ``<stage>_<32位小写 hex>``（公式本身由 S4.1 builder 唯一拥有，此处只识别形态）。
        pattern = _DETERMINISTIC_STAGE_MID_PATTERN.get(stage_name)
        return pattern is not None and pattern.fullmatch(measurement_id) is not None

    @staticmethod
    def _read_pointer_measurement_id(
        run_repo: Any, run_id: str, relative_path: str
    ) -> str | None:
        try:
            try:
                document = run_repo.read_run_json(run_id, relative_path, verify=False)
            except TypeError:
                document = run_repo.read_run_json(run_id, relative_path)
        except (OSError, ValueError, RunRepositoryError):
            return None
        if isinstance(document, dict):
            value = document.get("measurement_id")
            if isinstance(value, str) and value:
                return value
        return None

    def _run_repository(self) -> Any | None:
        """从已注入只读端口取得 ``RunRepositoryPort`` 兼容对象（不导入基础设施）。"""
        for candidate in (
            self.locations,
            getattr(self.locations, "runs", None),
            getattr(self.statuses, "runs", None),
        ):
            if candidate is not None and all(
                callable(getattr(candidate, name, None))
                for name in ("load_manifest", "verify_artifact", "layout", "read_run_json")
            ):
                return candidate
        return None

    def _resume_store_file_exists(self, run_id: str) -> bool | None:
        """返回 ``resume_store_path`` 是否已存在；无法解析布局时返回 ``None``（不建库）。"""
        run_repo = self._run_repository()
        if run_repo is None:
            return None
        try:
            path = run_repo.layout(run_id).resume_store_path
        except (OSError, ValueError, RunRepositoryError, AttributeError):
            return None
        if not isinstance(path, (str, Path)) and not hasattr(path, "is_file"):
            return None
        try:
            return bool(path.is_file() if hasattr(path, "is_file") else os.path.isfile(path))
        except OSError:
            return None

    def _has_resume_store_file(self, run_id: str) -> bool:
        return self._resume_store_file_exists(run_id) is True

    def _report_discovery_port(self) -> Any | None:
        """取得报告归属专用只读发现端口（不改动公开构造签名，也不暴露写管理入口）。"""
        if self._report_discovery is not None:
            return self._report_discovery
        for owner in (self.locations, self.statuses):
            candidate = getattr(owner, "report_discovery", None)
            if candidate is not None and (
                callable(getattr(candidate, "load_task", None))
                or callable(getattr(candidate, "read_summary", None))
            ):
                return candidate
        return None

    def _resolve_stage_task_ownership(
        self,
        run_id: str,
        stage_name: str,
        measurement_type: Any,
        measurement_id: str | None,
    ) -> tuple[str, Any | None]:
        """经 S1.1 只读发现/摘要端口核对规范 ``stage_task_id`` 行归属。

        返回 ``("task", summary)`` / ``("not_task", None)`` / ``("unresolved", None)``。
        仅调用只读发现端口的 ``load_task`` / ``read_summary`` 只读方法，不执行 SQL、
        不直接打开 SQLite 连接、不取会话锁、不重整尝试。

        已确认无 ``resume.sqlite3`` 的旧运行直接判 ``not_task``；有库时按规范
        ``stage_task_id={run_id}:{stage}`` 查行并核对行内 ``run_id``/``stage``/
        ``measurement_type``。返回 ``task`` 后由调用方继续核对确定性
        ``measurement_id``（``<stage>_<32位小写 hex>`` 形态或 manifest 正式来源指针
        ``measurement_id`` 精确绑定），确保同容器内的旧身份结果不会冒充新阶段任务
        正式结果，而新阶段任务身份也不会回退到旧 sidecar。
        """
        canonical_sid = f"{run_id}:{stage_name}"
        try:
            parse_stage_task_id(canonical_sid)
        except (ValueError, TypeError):
            return "not_task", None

        # 明确确认运行目录无 resume.sqlite3 时直接按旧运行兼容处理：不打开数据库、
        # 不创建库文件、也不把无库旧结果伪装成新阶段任务 PENDING/归属查询。
        db_exists = self._resume_store_file_exists(run_id)
        if db_exists is False:
            return "not_task", None

        discovery = self._report_discovery_port()
        if discovery is not None:
            summary = None
            load_task = getattr(discovery, "load_task", None)
            read_summary = getattr(discovery, "read_summary", None)
            try:
                if callable(load_task):
                    detail = load_task(canonical_sid)
                    summary = getattr(detail, "summary", detail)
                elif callable(read_summary):
                    summary = read_summary(canonical_sid)
                else:
                    # 仅有 list_incomplete_tasks 的端口看不到 DELIVERED 任务；不能据此判定无行。
                    return (
                        ("unresolved", None)
                        if self._has_resume_store_file(run_id)
                        else ("not_task", None)
                    )
            except ResumeStoreError as error:
                reason_code = getattr(error, "reason_code", None)
                if reason_code in (
                    "stage_task_not_found",
                    "task_not_found",
                    "not_found",
                    "store_not_found",
                ):
                    return "not_task", None
                if reason_code is None and not self._has_resume_store_file(run_id):
                    # 仅确认库文件不存在且端口未给出结构化 reason_code 时视为无行；
                    # 有库但读取失败（含无 reason_code 的读异常）绝不降级为旧历史。
                    return "not_task", None
                return "unresolved", None
            except (ValueError, TypeError) as error:
                # 端口解析 stage_task_id 失败或返回的只读 DTO 契约不符，属于无法确认归属，
                # 不能静默当作无任务行。
                logger.warning("只读发现端口归属核对参数/契约异常 sid=%s: %s", canonical_sid, error)
                return "unresolved", None
            if summary is None:
                return "not_task", None
            summary_sid = getattr(summary, "stage_task_id", None)
            identity = getattr(summary, "identity", None)
            if summary_sid != canonical_sid or identity is None:
                return "unresolved", None
            if (
                getattr(identity, "run_id", None) != run_id
                or getattr(identity, "stage", None) != stage_name
            ):
                return "unresolved", None
            expected_type = getattr(identity, "measurement_type", None)
            actual_type = getattr(measurement_type, "value", measurement_type)
            if expected_type is not None and expected_type != actual_type:
                return "unresolved", None
            return "task", summary

        # 未显式注入发现端口（如旧组合根）：仅通过布局路径判断库文件是否存在，绝不打开库文件。
        if not self._has_resume_store_file(run_id):
            return "not_task", None
        return "unresolved", None

    def _pointer_measurement_mismatch(
        self, run_repo: Any, run_id: str, stage_record: Any, measurement_id: str
    ) -> str | None:
        """若 manifest 已登记来源指针且指针 ``measurement_id`` 与当前结果不符，返回原因。"""
        if stage_record is None or not stage_record.result:
            return None
        try:
            try:
                document = run_repo.read_run_json(run_id, stage_record.result, verify=False)
            except TypeError:
                document = run_repo.read_run_json(run_id, stage_record.result)
        except (OSError, ValueError, RunRepositoryError):
            return None
        if isinstance(document, dict):
            pointer_mid = document.get("measurement_id")
            if isinstance(pointer_mid, str) and pointer_mid and pointer_mid != measurement_id:
                return "当前结果测量身份与所属运行该阶段已登记的正式结果不一致"
        return None

    def _report_from_manifest_record(
        self,
        run_repo: Any,
        run_id: str,
        record: Any,
        result_id: str,
        *,
        new_stage_task: bool = True,
    ) -> ResultReportLocation:
        """把 manifest ``ArtifactRecord`` 映射为报告状态；completed 走 S4.2 ``verify_artifact``。

        ``new_stage_task=True`` 仅用于已确认归属新阶段任务的正式结果：新阶段任务
        不继承历史 ``not_applicable``，若 manifest 异常残留该记录返回 ``UNAVAILABLE``。
        """
        if record is None:
            return ResultReportLocation(
                result_id,
                ResultReportState.PENDING,
                reason="测试报告尚未生成（尚无产物记录），待生成后可打开",
            )
        return self._map_manifest_record(
            run_repo, run_id, record, result_id, new_stage_task=new_stage_task
        )

    def _map_manifest_record(
        self,
        run_repo: Any,
        run_id: str,
        record: Any,
        result_id: str,
        *,
        new_stage_task: bool = False,
    ) -> ResultReportLocation:
        status = record.status
        if status is ArtifactStatus.PENDING:
            return ResultReportLocation(
                result_id,
                ResultReportState.PENDING,
                reason="测试报告正在生成或等待生成（pending），完成后可打开",
            )
        if status is ArtifactStatus.FAILED:
            detail = record.error or "未记录失败原因"
            return ResultReportLocation(
                result_id,
                ResultReportState.UNAVAILABLE,
                reason=f"测试报告生成失败：{detail}；请显式重试或修复",
            )
        if status is ArtifactStatus.NOT_APPLICABLE:
            if new_stage_task:
                # 新阶段任务冻结契约不允许继承旧历史 NOT_APPLICABLE；同时保持
                # manifest 记录原样不改写、不回退 stage-dir sidecar、不误报 PENDING/AVAILABLE。
                return ResultReportLocation(
                    result_id,
                    ResultReportState.UNAVAILABLE,
                    reason=(
                        "新阶段任务的报告产物记录异常为历史不适用（not_applicable），"
                        "新阶段任务不继承历史不适用状态；请核对产物登记并显式修复"
                    ),
                )
            # 旧历史路径：manifest 存有历史 not_applicable 记录时如实返回 NOT_APPLICABLE，
            # 绝不改写 manifest 中的历史 not_applicable 记录本身。
            return ResultReportLocation(
                result_id,
                ResultReportState.NOT_APPLICABLE,
                reason="该运行的测试报告记录为历史不适用（not_applicable，不改判）",
            )
        if status is not ArtifactStatus.COMPLETED:
            return ResultReportLocation(
                result_id,
                ResultReportState.UNAVAILABLE,
                reason=f"未知的报告产物状态: {status!r}",
            )
        try:
            verified = run_repo.verify_artifact(run_id, record)
        except FileNotFoundError:
            return ResultReportLocation(
                result_id,
                ResultReportState.MISSING,
                reason="已登记的测试报告文件缺失，需显式修复（repair）后打开",
            )
        except (OSError, ValueError, RunRepositoryError) as error:
            return ResultReportLocation(
                result_id,
                ResultReportState.UNAVAILABLE,
                reason=f"测试报告摘要/大小或读取校验未通过（{error}），请执行显式修复（repair）",
            )
        return ResultReportLocation(
            result_id,
            ResultReportState.AVAILABLE,
            location=str(verified),
        )

    def _manifest_stage_report_if_registered(
        self, result_id: str, row: Any, stage_name: str | None, measurement_id: str
    ) -> ResultReportLocation | None:
        """无阶段任务归属的阶段结果：若 manifest 登记了匹配该身份的 REPORT 记录则按记录定位。"""
        if stage_name is None:
            return None
        run_repo = self._run_repository()
        if run_repo is None:
            return None
        try:
            manifest = run_repo.load_manifest(row.run_id)
        except (OSError, ValueError, RunRepositoryError):
            return None
        stage_record = manifest.stages.get(stage_name)
        expected_source = self._stage_source_result(stage_name, manifest)
        record = manifest.find_artifact(
            ArtifactKind.REPORT, source_result=expected_source
        )
        if record is None:
            return None
        if self._pointer_measurement_mismatch(
            run_repo, row.run_id, stage_record, measurement_id
        ) is not None:
            # 指针属于另一份结果（例如同容器另一阶段/另一次运行残留）：不得拿别人的报告顶替。
            return None
        if stage_record is None or not stage_record.result:
            return None
        return self._map_manifest_record(run_repo, row.run_id, record, result_id)

    def _legacy_run_report(self, result_id: str, row: Any) -> ResultReportLocation:
        """旧运行目录结果的既有 manifest 兼容定位（保持原状态与提示不变）。"""
        if not row.source_result:
            return ResultReportLocation(
                result_id,
                ResultReportState.UNAVAILABLE,
                reason="历史结果没有登记运行内来源路径，无法确认哪份报告属于它",
            )
        if self.locations is None:
            return ResultReportLocation(
                result_id,
                ResultReportState.UNAVAILABLE,
                reason="未装配运行位置入口，无法打开测试报告",
            )
        try:
            target = self.locations.artifact_location(
                row.run_id,
                ArtifactKind.REPORT,
                source_result=row.source_result,
            )
        except (OSError, ValueError, RunRepositoryError) as error:
            return ResultReportLocation(
                result_id,
                ResultReportState.UNAVAILABLE,
                reason=f"无法定位测试报告: {error}",
            )
        if target is None:
            return ResultReportLocation(
                result_id,
                ResultReportState.MISSING,
                reason=(
                    "该运行的报告未生成或文件缺失，"
                    "可用“另存为 → 测试报告…”生成副本"
                ),
            )
        return ResultReportLocation(
            result_id,
            ResultReportState.AVAILABLE,
            location=target,
        )

    def _report_for_stage_result(
        self,
        result_id: str,
        measurement_type: Any,
        measurement_id: str,
    ) -> ResultReportLocation:
        """在阶段目录中按测量身份定位 ``<id>_report.html``。"""
        locate = getattr(self.results, "stage_artifact_path", None)
        if not callable(locate):
            return ResultReportLocation(
                result_id,
                ResultReportState.UNAVAILABLE,
                reason="未装配阶段产物定位，无法打开阶段结果报告",
            )
        try:
            stage = measurement_stage_for_type(measurement_type)
            target = locate(stage, measurement_id, ArtifactKind.REPORT)
        except (ArtifactGenerationError, OSError, ValueError) as error:
            # 定位参数非法、阶段目录边界不成立等属于“无法定位”，不是“缺失”：
            # 页面据此提示不可用，而不是让用户以为文件只是尚未生成。
            return ResultReportLocation(
                result_id,
                ResultReportState.UNAVAILABLE,
                reason=f"无法定位阶段结果报告: {error}",
            )
        if target is None:
            return ResultReportLocation(
                result_id,
                ResultReportState.MISSING,
                reason=(
                    "该阶段结果的报告未生成或文件缺失，"
                    "可用“另存为 → 测试报告…”生成副本"
                ),
            )
        return ResultReportLocation(
            result_id,
            ResultReportState.AVAILABLE,
            location=target,
        )

    def _require_run(self, run_id: str) -> RunHistorySummary:
        """确认 ``run_id`` 是历史列表中可用的一次运行。"""
        if not isinstance(run_id, str) or not run_id.strip():
            raise RunHistoryArgumentError("修复或重新生成必须指定运行标识")
        for summary in self.list_runs():
            if summary.run_id != run_id:
                continue
            if not summary.browsable:
                raise RunHistoryRequestError(
                    f"运行 {run_id} 不可用，不能重新生成产物: {summary.problem}"
                )
            return summary
        raise RunHistoryNotFoundError(f"运行不在历史列表中: {run_id}")


def _unique_run_ids(value: Any) -> tuple[str, ...]:
    """把调用方输入规范成去重后的运行标识序列；结构非法时直接拒绝。"""
    if isinstance(value, (str, bytes)):
        raise RunHistoryRequestError(
            "删除历史运行必须传入运行标识列表，而不是单个字符串"
        )
    try:
        candidates = tuple(value)
    except TypeError as error:
        raise RunHistoryRequestError("删除历史运行必须传入运行标识列表") from error
    if not candidates:
        raise RunHistoryRequestError("删除历史运行必须至少指定一个运行标识")
    unique: list[str] = []
    for run_id in candidates:
        if not isinstance(run_id, str) or not run_id.strip():
            raise RunHistoryRequestError(f"运行标识不合法: {run_id!r}")
        if run_id not in unique:
            unique.append(run_id)
    return tuple(unique)


__all__ = [
    "RunHistoryArgumentError",
    "RunHistoryNotFoundError",
    "RunHistoryRequestError",
    "RunHistoryService",
]
