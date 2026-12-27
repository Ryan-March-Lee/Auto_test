"""Application use case for driver-power mapping measurement."""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

from application.errors import MeasurementError
from application.lifecycle.measurement_runtime import (
    MeasurementInterruptionCoordinator,
    finish_usecase_interruption,
)
from application.ports.cancellation import CancellationToken, MeasurementCancelled
from application.archival_service import ArchivalOutcome, archive_completed_stage
from application.dto import (
    DriverPowerMappingMeasurementResult,
    DriverPowerMappingRequest,
    MeasurementResult,
    MeasurementStatus,
    generate_measurement_id,
)
from application.measurements.cleanup import attach_secondary_error, cleanup_facts
from application.measurements.driver_mapping_service import DriverPowerMappingService
from application.measurements.timing import (
    DEFAULT_DRIVER_MAPPING_SETTLE_DELAY_S,
    settle_delay_from_config,
)
from application.dto.calibration_inputs import CalibrationInputSource
from application.dto.measurement_results import MeasurementType
from application.inputs.explicit_stage_input import (
    calibration_input_source,
    load_selected_stage_result,
)
from application.ports.measurement_session import CleanupRecord
from application.ports.stage_result_repository import MeasurementStage
from application.ports.terminal_accounting import (
    CleanupFacts,
    TerminalAccountingError,
    TerminalTarget,
    as_terminal_accounting_error,
    attach_terminal_accounting_error,
)
from application.run_stages import StageInputUnavailable, StageResultNotRecorded
from domain.run.models import STAGE_DRIVER_MAPPING, default_stage_result_path


logger = logging.getLogger("pa_auto_test." + __name__)


class DriverPowerMappingUseCase:
    """Coordinate driver mapping with explicit inputs and stage-directory persistence.

    线损输入只使用**页面显式选择的阶段结果文件**（请求中的 ``loss_data``/
    ``cable_loss_path``），允许复用其它运行的线损结果；步骤 17 起不再读取当前运行
    登记的 ``inputs/cable_loss.json``，缺失显式来源时在硬件动作前失败。已完成映射结果
    仍然写入独立阶段目录 ``test_results/driver_mapping/``，当前运行只登记指向该阶段
    文件的引用文档。线损输入缺失、损坏或阶段契约不满足时，都在硬件动作前失败；
    绝不回退到按时间扫描的“最新结果”读取。
    """

    def __init__(
        self,
        request: DriverPowerMappingRequest,
        *,
        sleep_fn: Callable[[float], None] | None = None,
        checkpoint: Any | None = None,
        resume_store: Any | None = None,
        stage_task_id: str | None = None,
        grid: Any | None = None,
        lease: Any | None = None,
        session_ownership: Any | None = None,
        auto_begin_attempt: bool = True,
    ) -> None:
        self.request = request
        if request.measurement_port is None:
            raise ValueError("DriverPowerMappingUseCase 必须由应用组装层注入 measurement_port")
        settle_delay_s = settle_delay_from_config(
            request.configuration,
            default=DEFAULT_DRIVER_MAPPING_SETTLE_DELAY_S,
            stage="驱动映射",
        )
        self.config = _service_config(request.configuration)
        self.inst_ctrl = request.measurement_port
        self.owns_measurement_port = bool(
            request.safety_options.get("owns_measurement_port", False)
        )
        self.run_id = request.run_id
        self.run_directory = request.run_directory
        self.result_repository = request.result_repository
        if self.result_repository is None:
            raise ValueError("DriverPowerMappingUseCase 必须注入 result_repository")
        self.safety_cleanup = request.safety_cleanup
        if self.safety_cleanup is None:
            raise ValueError("DriverPowerMappingUseCase 必须由应用组装层注入 safety_cleanup")
        # 阶段结果仓库是正式结果写入边界（步骤 8）：结果写入独立阶段目录，运行
        # manifest 只登记引用。
        self.stage_result_repository = request.stage_result_repository
        if self.stage_result_repository is None:
            raise ValueError(
                "DriverPowerMappingUseCase 必须由应用组装层注入 stage_result_repository"
            )
        self.input_reader = request.input_reader
        # 阶段记录器是请求契约的一部分（D1）：结果的引用登记到
        # inputs/driver_mapping.json 并更新 manifest；本次消费的线损来源也由它登记。
        self.stage_recorder = request.stage_recorder
        self._stage_open = False
        # 阶段成功提交后的自动归档入口；组装层总是注入。
        self.archival_service = request.archival_service
        self.last_archival_outcome: ArchivalOutcome | None = None
        self._calibration_sources: list[CalibrationInputSource] = []
        self.loss_data = self._load_loss_data()
        self._record_calibration_sources()
        self.sleep_fn = time.sleep if sleep_fn is None else sleep_fn
        self._token = request.cancellation_token or CancellationToken()
        self._resume_store = resume_store
        self._service = DriverPowerMappingService(
            self.config,
            self.inst_ctrl,
            self.loss_data,
            run_id=self.run_id,
            safety_cleanup=self.safety_cleanup,
            event_sink=request.event_sink,
            cancellation_token=self._token,
            sleep_fn=self.sleep_fn,
            settle_delay_s=settle_delay_s,
            owns_measurement_port=self.owns_measurement_port,
            cleanup_events=request.cleanup_events,
            checkpoint=checkpoint,
            resume_store=resume_store,
            stage_task_id=stage_task_id,
            grid=grid,
        )
        self.last_result: MeasurementResult | None = None
        self.last_partial_result: MeasurementResult | None = None
        self.last_partial_error: BaseException | None = None
        self._partial_saved = False
        options = request.safety_options if isinstance(request.safety_options, Mapping) else {}
        self._lease = lease if lease is not None else options.get("resume_lease")
        self._session_ownership = session_ownership
        self._interruptions = MeasurementInterruptionCoordinator(
            run_id=self.run_id,
            stage=STAGE_DRIVER_MAPPING,
            stage_task_id=self._service.stage_task_id,
            store=resume_store if resume_store is not None else getattr(self._service, "_resume_store", None),
            checkpoint=self._service.checkpoint,
            lease=self._lease,
            token=self._token,
            event_sink=request.event_sink,
            grid=grid,
            auto_begin_attempt=auto_begin_attempt,
        )

    @property
    def last_stop_report(self) -> Any | None:
        """最近一次停止/中断统一收尾产出的停机报告。"""

        return self._interruptions.last_stop_report

    @property
    def stop_report(self) -> Any | None:
        """``last_stop_report`` 的等价别名。"""

        return self._interruptions.last_stop_report

    @property
    def interruption_coordinator(self) -> MeasurementInterruptionCoordinator:
        return self._interruptions

    def _uses_resume_archive(self) -> bool:
        return bool(self._service.resume_enabled)

    def begin_authorized_resume(
        self,
        safety_check_request: Any,
        *,
        safety_check_id: str,
    ) -> int | None:
        """在调用方持有的同一租约内登记显式继续握手（供 S3.2 安全门调用）。"""

        return self._interruptions.begin_attempt(
            store=getattr(self._service, "_resume_store", None),
            grid=getattr(self._service, "_grid", None),
            explicit_continue=True,
            safety_check_request=safety_check_request,
            safety_check_id=safety_check_id,
        )

    def _handle_resumable_stop(self, error: BaseException) -> None:
        finish_usecase_interruption(
            coordinator=self._interruptions,
            error=error,
            service=self._service,
            token=self._token,
            event_sink=self.request.event_sink,
            cleanup_events=self.request.cleanup_events,
            run_id=self.run_id,
            stage=STAGE_DRIVER_MAPPING,
            cleanup_action=lambda: self._service._cleanup(
                power_cleanup=self._service.inst_ctrl.power_off_driver
            ),
            stage_recorder=self.stage_recorder,
            stage_open=self._stage_open,
            use_resume_archive=True,
            cleanup_facts_fn=self._cleanup_facts,
            operation_id=self._service.cleanup_operation_id,
            legacy_failure_recorder=self._record_failure,
        )
        self._stage_open = False

    @property
    def last_cleanup_record(self) -> CleanupRecord | None:
        """返回最近一次安全清理的结构化记录。"""
        return self._service.last_cleanup_record

    def stop_measurement(self) -> None:
        """Request cancellation; the service owns the safety cleanup."""
        if not self._token.is_cancelled:
            self._token.request_stop(reason="用户停止")

    def measure_all_frequencies(self) -> MeasurementResult:
        try:
            self._interruptions.begin_attempt(
                store=getattr(self._service, "_resume_store", None),
                grid=getattr(self._service, "_grid", None),
            )
            self._begin_stage()
            payload = self._service.run()
            if (
                self._service.resume_enabled
                and not self._service.is_formal_result_complete()
            ):
                raise MeasurementError(
                    "驱动映射目标网格尚未完整覆盖，拒绝生成或保存正式结果"
                )
            result = DriverPowerMappingMeasurementResult.from_service_payload(
                payload,
                run_id=self.run_id,
            )
            result = self._save(result)
            self.last_result = result
            self._interruptions.complete_attempt()
            return result
        except MeasurementCancelled as error:
            if self._uses_resume_archive():
                self._handle_resumable_stop(error)
            else:
                try:
                    self._save_partial(error.reason, primary=error)
                finally:
                    # 停止必须是确定的终态：部分结果保存（含意外异常）不得让阶段
                    # 停留在 running，也不得改动“本次已停止”的语义。
                    self._record_cancel(
                        self._cancellation_reason(
                            getattr(error, "reason", None) or "测量已取消", error
                        ),
                        primary=error,
                    )
                self._interruptions.close_attempt_for_error(error)
            raise
        except Exception as error:
            if self._uses_resume_archive():
                self._handle_resumable_stop(error)
            else:
                self._record_failure(error)
                self._interruptions.close_attempt_for_error(error)
            raise

    def _save_partial(
        self, reason: str, *, primary: BaseException | None = None
    ) -> None:
        """保存停止前已经完整扫完的频点，失败不覆盖取消主异常（仅旧非续测路径）。"""
        if self._uses_resume_archive() or self._partial_saved or not self._stage_open:
            return
        try:
            payload = self._service.partial_payload()
            result = DriverPowerMappingMeasurementResult.from_service_payload(
                payload,
                run_id=self.run_id,
                status=MeasurementStatus.CANCELLED,
                termination={"intent": "stop", "reason": reason or "用户停止"},
            )
            if not result.raw_points:
                logger.info("停止时没有完整的驱动映射频点，未保存部分结果")
                return
            reference = self.stage_recorder.save_partial(
                STAGE_DRIVER_MAPPING,
                result.to_dict(),
                description="用户停止时保存的部分结果",
            )
            self.last_partial_result = result.with_saved_result(
                archive_path=str(Path(self.run_directory) / reference.path)
            )
            self._partial_saved = True
        except (OSError, TypeError, ValueError) as error:
            logger.exception("保存驱动映射部分结果失败")
            self._attach_partial_error(primary, error)
        except Exception as error:
            logger.exception("保存驱动映射部分结果出现意外异常")
            self._attach_partial_error(primary, error)
            if primary is None:
                raise

    def _attach_partial_error(
        self, primary: BaseException | None, error: BaseException
    ) -> None:
        self.last_partial_error = error
        if primary is not None:
            attach_secondary_error(
                primary, "partial_result_error", "部分结果保存失败", error
            )

    @staticmethod
    def _cancellation_reason(reason: str, primary: BaseException) -> str:
        error = getattr(primary, "partial_result_error", None)
        if error is None:
            return reason
        detail = str(error) or type(error).__name__
        return f"{reason}\n部分结果保存失败: {type(error).__name__}: {detail}"

    # -- 运行契约：线损输入 ------------------------------------------------

    def _load_loss_data(self) -> Mapping[str, Any]:
        """解析本次测量实际消费的线损输入。

        优先级固定且不推断：组合入口预检读取的 ``loss_data``（与显式选择路径指向
        同一份文件）→ 请求中的显式 ``cable_loss_path``。两者都与 ``run_id`` 无关，
        因此可以使用其它运行产生的线损结果。步骤 17 起新正式测量链路不再读取当前
        运行目录的固定校准输入：省略显式来源时直接失败，
        :meth:`RunStageRecorder.verified_result_path` 只保留给旧数据/迁移。绝不按时间
        扫描其它运行目录或“最新结果”。

        显式路径一律经阶段结果仓库加载：阶段目录边界、文件名身份、正式 DTO、类型
        与 ``completed`` 状态都在这里校验，摘要只用于额外核对“内容仍是用户选择的那
        一份”。因此“有路径但没有选择时摘要”的调用方也无法把运行目录的旧文件当作
        新链路输入；阶段契约校验通过后，用**同一次读取**的正式结果转成线损文档，
        不再按路径二次读取，并登记这次消费的来源事实。
        """
        if self.input_reader is None:
            raise ValueError("DriverPowerMappingUseCase 必须注入 input_reader")
        preloaded = self.request.loss_data
        if preloaded is not None:
            return preloaded
        path = self.request.cable_loss_path
        if path is None:
            raise StageInputUnavailable(
                "驱动映射测量必须显式选择线损结果文件；"
                "新测量链路不再读取当前运行目录的固定校准输入"
            )
        loaded = load_selected_stage_result(
            self.stage_result_repository,
            MeasurementStage.CABLE_LOSS,
            path,
            digest=self.request.cable_loss_digest,
            label="线损",
        )
        self._calibration_sources.append(
            calibration_input_source(
                MeasurementType.DRIVER_POWER_MAPPING, loaded
            )
        )
        return self.input_reader.read_cable_loss_result(loaded.result)

    def _record_calibration_sources(self) -> None:
        """在硬件动作前登记本次实际消费的校准输入来源。

        组装层已在连接仪器前完成登记；这里覆盖绕过组装层、直接带显式阶段路径构造
        请求的调用方。记录是幂等的，同一份阶段文件重复登记不会改写既有来源。登记
        失败直接终止构造，避免带着无法追溯的输入开始测量。
        """
        if not self._calibration_sources:
            return
        self.stage_recorder.record_calibration_inputs(
            tuple(self._calibration_sources)
        )

    # -- 运行契约：阶段生命周期 --------------------------------------------

    def _begin_stage(self) -> None:
        """开始当前运行的驱动映射阶段。"""
        self.stage_recorder.start(STAGE_DRIVER_MAPPING)
        self._stage_open = True

    def _record_complete(self, reference: Any) -> Any:
        """把阶段结果引用登记到当前运行 manifest。"""
        run_reference = self.stage_recorder.complete_with_stage_result(
            STAGE_DRIVER_MAPPING, reference
        )
        self._stage_open = False
        return run_reference

    def _record_failure(self, error: Exception) -> None:
        if not self._stage_open:
            return
        self._stage_open = False
        reason = str(error) or error.__class__.__name__
        self._save_failure_diagnostics(error)
        accounting_error = self._try_record(
            lambda: self.stage_recorder.fail(
                STAGE_DRIVER_MAPPING,
                reason,
                cleanup=self._cleanup_facts(error),
                operation_id=self._service.cleanup_operation_id,
            ),
            run_id=self.run_id,
            stage=STAGE_DRIVER_MAPPING,
            target=TerminalTarget.FAILED,
            reason=reason,
        )
        if accounting_error is not None:
            attach_terminal_accounting_error(error, accounting_error)

    def _save_failure_diagnostics(self, error: Exception) -> None:
        """把服务的失败现场补上阶段与清理事实后写入运行目录。

        快照文档本身由 :mod:`application.measurements.driver_mapping_diagnostics` 构造，
        服务只发防御性副本，因此这里追加的 ``stage_error`` / ``cleanup`` 不会回写服务
        保存的现场。诊断快照不是正式结果：它走 ``save_partial``，不进入阶段结果仓储。
        """
        try:
            payload = self._service.diagnostic_failure_payload()
            if payload is None:
                return
            payload["stage_error"] = str(error) or error.__class__.__name__
            cleanup = self._service.last_cleanup_record
            if cleanup is not None:
                payload["cleanup"] = {
                    "rf_output": cleanup.rf_output.value,
                    "power_supplies": cleanup.power_supplies.value,
                    "resources": cleanup.resources.value,
                    "errors": list(cleanup.errors),
                }
            reference = self.stage_recorder.save_partial(
                STAGE_DRIVER_MAPPING,
                payload,
                result_path="results/driver_mapping_diagnostics.json",
                description="驱动映射失败诊断快照（不作为正式测量结果）",
            )
        except Exception:
            # 取副本、补写字段或落盘都属于失败现场记录；任何一步失败都只能记录，
            # 不能跳过随后的阶段 failed 记账或替换测量主异常。
            logger.exception("保存驱动映射失败诊断快照失败")
        else:
            logger.error(
                "驱动映射失败诊断快照已保存 run_id=%s path=%s",
                self.run_id,
                reference.path,
            )

    def _record_cancel(
        self, reason: str, *, primary: BaseException | None = None
    ) -> None:
        if not self._stage_open:
            return
        self._stage_open = False
        accounting_error = self._try_record(
            lambda: self.stage_recorder.cancel(
                STAGE_DRIVER_MAPPING,
                reason,
                cleanup=self._cleanup_facts(primary),
                operation_id=self._service.cleanup_operation_id,
            ),
            run_id=self.run_id,
            stage=STAGE_DRIVER_MAPPING,
            target=TerminalTarget.CANCELLED,
            reason=reason,
        )
        if accounting_error is None:
            return
        if primary is not None:
            attach_terminal_accounting_error(primary, accounting_error)
            return
        if accounting_error.compatibility:
            logger.error("驱动映射取消终态已提交，但恢复事实未持久化，需要人工核查")
            return
        raise accounting_error

    def _cleanup_facts(self, primary: BaseException | None = None) -> CleanupFacts:
        return cleanup_facts(
            primary,
            getattr(primary, "cleanup_record", self.last_cleanup_record)
            if primary is not None
            else self.last_cleanup_record,
            fallback_error=self._service.last_cleanup_error,
        )

    def _try_record(
        self,
        action: Callable[[], Any],
        *,
        run_id: str,
        stage: str,
        target: TerminalTarget,
        reason: str,
    ) -> TerminalAccountingError | None:
        """登记失败返回结构化事实；调用方负责保留主异常或明确上抛。"""
        try:
            action()
        except Exception as error:
            logger.exception("驱动映射阶段状态记录失败")
            return as_terminal_accounting_error(
                error,
                run_id=run_id,
                stage=stage,
                target_status=target,
                reason=reason,
            )
        outcome = getattr(self.stage_recorder, "last_accounting_outcome", None)
        if outcome is not None and outcome.manual_review:
            logger.error("驱动映射终态已提交，但恢复事实未持久化，需要人工核查")
            return TerminalAccountingError(
                run_id=run_id,
                stage=stage,
                target_status=target,
                reason=reason,
                operation_id=outcome.operation_id,
                registration_error=outcome.error
                or RuntimeError("恢复事实未持久化"),
                pending_recovery=outcome.pending_recovery,
                manual_review=True,
                commit_state=outcome.commit_state,
                compatibility=outcome.compatibility,
            )
        return None

    # -- 运行契约：结果持久化 ----------------------------------------------

    def _save(self, result: MeasurementResult) -> MeasurementResult:
        """正式完成保存：结果写入 ``driver_mapping/``，运行 manifest 只登记引用。

        顺序固定为“构造带身份的正式 DTO → 原子写入阶段目录 → 登记运行引用”，
        因此阶段目录文件是正式结果的权威来源，运行目录不再复制同一份结果。目标网格
        与原始实测点都保留在正式 DTO 中：前者是后续测量的目标输入，后者是审计依据。
        阶段文件保存与引用登记是两个提交边界：阶段文件已提交后登记失败，不删除这份
        正式结果，而是以 :class:`StageResultNotRecorded` 明确报告“结果已保存、运行
        引用登记失败”，错误说明里给出阶段文件位置；这份结果仍可通过阶段结果仓库
        的显式路径加载或阶段目录列举找到，不依赖运行 manifest。阶段结果提交后立即
        触发自动归档：驱动映射没有 CSV/报告交付产物，因此按契约登记为
        续测路径（S4.1）改经 ``publish_formal_result`` 先落 intent 再原子发布正文与 manifest
        引用，保持 ``PENDING_PUBLISH`` 且不生成 ``not_applicable``；交付产物与状态推进交 S4.2。
        """
        formal = self._formal_result(result)
        resume_task_id = self._service.stage_task_id
        if self._service.resume_enabled and self._resume_store is not None and resume_task_id:
            from application.dto.measurement_results import measurement_result_from_document
            from application.resume.formal_publish_intent import publish_formal_result

            stage_reference, plan = publish_formal_result(
                self._resume_store,
                self.stage_result_repository,
                self.stage_recorder,
                STAGE_DRIVER_MAPPING,
                resume_task_id,
                None,
                advance_delivery_status=False,
            )
            self._stage_open = False
            formal = measurement_result_from_document(plan.document)
            return formal.with_saved_result(archive_path=str(stage_reference.path))

        stage_reference = self.stage_result_repository.save(
            MeasurementStage.DRIVER_MAPPING, formal
        )
        try:
            self._record_complete(stage_reference)
        except Exception as error:
            # 已提交的正式结果不能因为运行记账失败而被删除或隐藏：删除本身也可能
            # 失败，而且会丢掉一次已完成的测量。调用方据异常消息提示结果位置。
            raise StageResultNotRecorded(
                STAGE_DRIVER_MAPPING,
                stage_reference,
                str(error) or error.__class__.__name__,
                run_id=self.run_id,
                result_path=default_stage_result_path(STAGE_DRIVER_MAPPING),
                operation="complete_stage",
                cause=error,
            ) from error
        self.last_archival_outcome = archive_completed_stage(
            self.archival_service,
            run_id=self.run_id,
            stage=STAGE_DRIVER_MAPPING,
        )
        return formal.with_saved_result(archive_path=str(stage_reference.path))

    @staticmethod
    def _formal_result(
        result: MeasurementResult,
    ) -> DriverPowerMappingMeasurementResult:
        """为新正式结果分配自身身份；已带身份的结果保持不变。"""
        if not isinstance(result, DriverPowerMappingMeasurementResult):
            raise ValueError(
                "DriverPowerMappingUseCase 只能保存 DriverPowerMappingMeasurementResult"
            )
        if result.measurement_id is not None:
            return result
        return replace(result, measurement_id=generate_measurement_id())


def _service_config(configuration: Any) -> Mapping[str, Any]:
    if isinstance(configuration, Mapping):
        return configuration
    plan = configuration.test_plan
    attenuator = plan.attenuator_value
    return {
        "test_frequencies": list(plan.frequencies),
        "attenuator": {"type": f"{attenuator}dB"},
        # 目标网格的正式来源是 1.2 的有序计划列表。1.1 单段在 TestPlan 读取时已经
        # 合成为一段计划，因此这里不再写旧 start_power/stop_power/step 标量，避免
        # 映射服务出现“列表与标量”两个来源。
        "signal_source": {
            "power_scan_plans": [
                {
                    "start_power": item.start_power,
                    "step": item.step,
                    "stop_power": item.stop_power,
                }
                for item in plan.power_scan_plans
            ],
        },
        # 驱动映射扫描需要目标网格上限与起点预估增益；缺失时服务在构造阶段失败，
        # 不会带着猜测值开始硬件动作。
        "max_dut_input_power": plan.max_input_power,
        "driver_gain_estimate_db": plan.driver_gain_estimate_db,
        "driver_max_input_power": plan.driver_max_input_power,
    }
