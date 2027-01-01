"""Application use case for the two-step cable-loss measurement."""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

from application.errors import MeasurementError
from application.ports.cancellation import CancellationMode, CancellationToken, MeasurementCancelled
from application.archival_service import ArchivalOutcome, archive_completed_stage
from application.dto import (
    CableLossMeasurementRequest,
    CableLossMeasurementResult,
    MeasurementResult,
    MeasurementStatus,
    generate_measurement_id,
)
from application.measurements.cleanup import (
    attach_secondary_error,
    cleanup_facts,
    finish_cleanup_with_events,
)
from application.lifecycle.measurement_runtime import (
    InterruptionCause,
    MeasurementInterruptionCoordinator,
    finish_usecase_interruption,
)
from application.measurements.cable_loss_service import CableLossService
from application.measurements.timing import (
    DEFAULT_CABLE_LOSS_SETTLE_DELAY_S,
    settle_delay_from_config,
)
from application.ports.measurement_session import CleanupRecord, SafetyCleanupError
from application.ports.stage_result_repository import MeasurementStage
from application.ports.terminal_accounting import (
    CleanupFacts,
    TerminalAccountingError,
    TerminalTarget,
    as_terminal_accounting_error,
    attach_terminal_accounting_error,
)
from application.run_stages import StageResultNotRecorded
from domain.resume.models import InterruptionKind
from domain.run.models import STAGE_CABLE_LOSS, default_stage_result_path


logger = logging.getLogger(__name__)


class CableLossUseCase:
    """Coordinate cable-loss measurement without GUI or persistence details.

    The first call to :meth:`measure_all_frequencies` measures path 1 and
    returns a waiting result.  :meth:`continue_to_step2` resumes the same
    service, measures path 2, and persists the completed result into the
    independent ``test_results/cable_loss/`` stage directory.

    正式结果写入由注入的阶段结果仓库完成：成功结果先写入 ``cable_loss/``，
    再由阶段记录器把引用登记到当前运行 manifest。运行目录不再保存正式结果的
    第二份副本，manifest 只记录阶段目录文件的路径与校验值；测量失败/取消只登记
    阶段状态，不产生阶段结果文件。阶段文件已提交、运行引用登记失败时保留这份正式
    结果并以 :class:`StageResultNotRecorded` 报告，而不是把它当成失败测量删除。
    部分结果（用户停止）仍按运行契约写在 ``results/`` 下，只供浏览/导出，不会被
    当作正式输入。
    """

    def __init__(
        self,
        request: CableLossMeasurementRequest,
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
            raise ValueError("CableLossUseCase 必须由应用组装层注入 measurement_port")
        settle_delay_s = settle_delay_from_config(
            request.configuration,
            default=DEFAULT_CABLE_LOSS_SETTLE_DELAY_S,
            stage="线损",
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
            raise ValueError("CableLossUseCase 必须注入 result_repository")
        self.safety_cleanup = request.safety_cleanup
        if self.safety_cleanup is None:
            raise ValueError("CableLossUseCase 必须由应用组装层注入 safety_cleanup")
        # 阶段结果仓库是正式结果写入边界（步骤 7）：结果写入独立阶段目录，
        # 运行 manifest 只登记引用。
        self.stage_result_repository = request.stage_result_repository
        if self.stage_result_repository is None:
            raise ValueError(
                "CableLossUseCase 必须由应用组装层注入 stage_result_repository"
            )
        # 阶段记录器是请求契约的一部分（D1）：阶段状态与结果引用写入当前运行。
        self.stage_recorder = request.stage_recorder
        # 只有阶段已开始且尚未结束的阶段才允许写入 failed/cancelled。
        self._stage_open = False
        # 阶段成功提交后的自动归档入口；组装层总是注入。
        self.archival_service = request.archival_service
        self.last_archival_outcome: ArchivalOutcome | None = None
        self.sleep_fn = time.sleep if sleep_fn is None else sleep_fn
        self._token = request.cancellation_token or CancellationToken()
        self._resume_store = resume_store
        self._service = CableLossService(
            self.config,
            self.inst_ctrl,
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
        self._waiting_for_path2 = False
        self._started = False
        self._completed = False
        self._terminal = False
        self._cleaned_after_stop = False
        self._partial_saved = False
        self._step_pause_callback: Callable[[str], None] | None = None
        self._attempt_observer: Callable[[], None] | None = None
        self.last_result: MeasurementResult | None = None
        self.last_partial_result: MeasurementResult | None = None
        self.last_partial_error: BaseException | None = None
        # S3.1：测量会话租约由调用方持有并注入（不在用例内重取非重入租约，也不释放它）。
        options = request.safety_options if isinstance(request.safety_options, Mapping) else {}
        self._lease = lease if lease is not None else options.get("resume_lease")
        self._session_ownership = session_ownership
        self._interruptions = MeasurementInterruptionCoordinator(
            run_id=self.run_id,
            stage=STAGE_CABLE_LOSS,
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
    def stage_task_id(self) -> str | None:
        """本次测量尝试绑定的阶段任务标识（未启用断点时为 None）。"""

        return self._service.stage_task_id

    @property
    def attempt_id(self) -> int | None:
        """当前未关闭尝试标识；未启用断点或尝试尚未开始时为 None。"""

        return self._interruptions.active_attempt_id

    def set_attempt_observer(self, callback: Callable[[], None] | None) -> None:
        """在尝试真正绑定/复用后通知 worker 刷新启动身份快照。"""

        self._attempt_observer = callback if callable(callback) else None

    def _notify_attempt_bound(self) -> None:
        observer = getattr(self, "_attempt_observer", None)
        if callable(observer):
            observer()

    @property
    def last_stop_report(self) -> Any | None:
        """最近一次停止/中断统一收尾产出的停机报告（含最后提交位置与进度）。"""

        return self._interruptions.last_stop_report

    @property
    def stop_report(self) -> Any | None:
        """``last_stop_report`` 的等价别名。"""

        return self._interruptions.last_stop_report

    @property
    def interruption_coordinator(self) -> MeasurementInterruptionCoordinator:
        """暴露当前用例的中断/租约尝试协调器（用于报告与凭租约重整）。"""

        return self._interruptions

    def _uses_resume_archive(self) -> bool:
        return bool(self._service.resume_enabled)

    def begin_authorized_resume(
        self,
        safety_check_request: Any,
        *,
        safety_check_id: str,
    ) -> int | None:
        """在调用方持有的同一租约内登记显式继续握手（供 S3.2 安全门调用）。

        顺序：租约内重检授权起点 → ``lease.start_attempt`` → 持久化 ``RecoveryRecord``。
        不进入 ``lease`` 上下文、不释放租约。
        """

        attempt_id = self._interruptions.begin_attempt(
            store=getattr(self._service, "_resume_store", None),
            grid=getattr(self._service, "_grid", None),
            explicit_continue=True,
            safety_check_request=safety_check_request,
            safety_check_id=safety_check_id,
        )
        self._notify_attempt_bound()
        return attempt_id

    def _handle_resumable_stop(
        self,
        error: BaseException,
    ) -> None:
        finish_usecase_interruption(
            coordinator=self._interruptions,
            error=error,
            service=self._service,
            token=self._token,
            event_sink=self.request.event_sink,
            cleanup_events=self.request.cleanup_events,
            run_id=self.run_id,
            stage=STAGE_CABLE_LOSS,
            cleanup_action=self._service.cleanup,
            stage_recorder=self.stage_recorder,
            stage_open=self._stage_open,
            use_resume_archive=True,
            cleanup_facts_fn=self._cleanup_facts,
            operation_id=self._service.cleanup_operation_id,
            legacy_failure_recorder=self._record_failure,
        )
        self._stage_open = False

    @property
    def path1_losses(self) -> dict[Any, float]:
        """Return the path-1 measurements as an explicit result view."""
        return self._service.path1_losses

    @property
    def last_cleanup_record(self) -> CleanupRecord | None:
        """Return the structured record of the latest safety cleanup."""
        return self._service.last_cleanup_record

    @property
    def cable_losses(self) -> dict[float, dict[str, float]]:
        """Return completed cable-loss values, normalized to float keys."""
        result = self.last_result
        if not isinstance(result, CableLossMeasurementResult):
            return {}
        return {
            float(frequency): dict(losses)
            for frequency, losses in result.cable_losses().items()
        }

    def set_step_pause_callback(self, callback: Callable[[str], None] | None) -> None:
        """Register the presentation callback for the path-2 checkpoint."""
        self._step_pause_callback = callback

    def measure_path_loss(self, frequency: float) -> float:
        return self._service.measure_path_loss(frequency)

    def resume_state(self) -> Any:
        """只读返回当前线损存档恢复视图（不触发仪器或写库）。"""
        return self._service.resume_state()

    def confirm_wiring(self, confirmed_path: str | int) -> None:
        """在当前尝试内显式确认接线对应路径（属于尝试状态，跨重启不继承）。"""
        self._service.confirm_wiring(confirmed_path)

    def measure_all_frequencies(
        self,
        *,
        path2_confirmed: bool | None = None,
        confirmed_path: str | int | None = None,
    ) -> MeasurementResult:
        """首轮测路径 1 后等待路径 2 确认；续测部分路径 1 存档须先确认路径 1 接线。"""
        if self._terminal:
            raise RuntimeError("线损测量已经结束，不能重复执行")
        if self._started:
            raise RuntimeError("线损测量已经开始，不能重复开始")
        run_path2: bool | None = False
        run_confirmed: str | int | None = None
        if self._service.resume_enabled:
            state = self._service.resume_state()
            if (
                confirmed_path is None
                and state.pending_path == "path1"
                and (
                    state.committed_valid_points > 0
                    or state.completed_path_frequencies
                )
                and state.attempt_confirmed_path != "path1"
            ):
                raise MeasurementError("当前待测路径 1 接线尚未确认，拒绝自动开测")
            if path2_confirmed is not None:
                run_path2 = path2_confirmed
            # 接线确认与存档状态预检必须在 stage_recorder.start 和任何仪器动作之前：
            # 预检失败时阶段保持未开始且用例非终态，操作者确认正确接线后可重新发起。
            self._service.preflight_resume(
                path2_confirmed=run_path2, confirmed_path=confirmed_path
            )
            run_confirmed = confirmed_path
        self._started = True
        try:
            self._interruptions.begin_attempt(
                store=getattr(self._service, "_resume_store", None),
                grid=getattr(self._service, "_grid", None),
            )
            self._notify_attempt_bound()
            self._begin_stage()
            payload = self._service.run(
                path2_confirmed=run_path2, confirmed_path=run_confirmed
            )
            self._waiting_for_path2 = payload.get("status") == "waiting"
            result = CableLossMeasurementResult.from_service_payload(
                payload,
                run_id=self.run_id,
            )
            self.last_result = result
            if self._waiting_for_path2 and self._step_pause_callback:
                self._step_pause_callback("请连接路径2")
            if self._service.resume_enabled and not self._waiting_for_path2:
                if not self._service.is_formal_result_complete():
                    raise MeasurementError("线损双路径未完成，拒绝生成或保存正式结果")
                result = self._save(result)
                self.last_result = result
                self._completed = True
                self._terminal = True
                self._interruptions.complete_attempt()
            elif not self._waiting_for_path2:
                self._interruptions.complete_attempt()
            return result
        except MeasurementCancelled as error:
            if self._uses_resume_archive():
                self._handle_resumable_stop(error)
            else:
                self._finish_cancelled(error)
                self._interruptions.close_attempt_for_error(error)
            raise
        except Exception as error:
            if self._uses_resume_archive():
                self._waiting_for_path2 = False
                self._handle_resumable_stop(error)
                self._terminal = True
            else:
                if self._waiting_for_path2:
                    # waiting 是服务有意保留资源的边界；后续 DTO/回调失败仍须由
                    # 用例补做清理，不能留下已打开但未登记的所有权。
                    try:
                        finish_cleanup_with_events(
                            self._service.cleanup,
                            events=self.request.cleanup_events,
                            run_id=self.run_id,
                            stage=STAGE_CABLE_LOSS,
                            reason="cable_waiting_boundary_cleanup",
                            operation_id=self._service.cleanup_operation_id,
                        )
                    finally:
                        self._waiting_for_path2 = False
                self._record_failure(error)
                self._interruptions.close_attempt_for_error(error)
                self._terminal = True
            raise
        finally:
            if not self._waiting_for_path2:
                self._started = False

    def continue_to_step2(
        self, *, confirmed_path: str | int | None = None
    ) -> MeasurementResult:
        if self._terminal:
            raise RuntimeError("线损测量已经结束，不能继续")
        if not self._waiting_for_path2:
            reopened_path2 = self._service.resume_enabled and (
                self._service.resume_state().pending_path == "path2"
            )
            if not reopened_path2:
                raise RuntimeError("线损测量当前不在等待路径2确认状态")
        if self._service.resume_enabled:
            self._service.preflight_resume(
                path2_confirmed=True, confirmed_path=confirmed_path
            )
        try:
            self._interruptions.begin_attempt(
                store=getattr(self._service, "_resume_store", None),
                grid=getattr(self._service, "_grid", None),
            )
            self._notify_attempt_bound()
            if self._service.resume_enabled and not self._stage_open:
                self._begin_stage()
            payload = self._service.run(
                path2_confirmed=True, confirmed_path=confirmed_path
            )
            if self._service.resume_enabled and (
                payload.get("status") == "waiting"
                or not self._service.is_formal_result_complete()
            ):
                raise MeasurementError("线损双路径未完成，拒绝生成或保存正式结果")
            result = CableLossMeasurementResult.from_service_payload(
                payload,
                run_id=self.run_id,
            )
            self.last_result = result
            result = self._save(result)
            self.last_result = result
            self._completed = True
            self._terminal = True
            self._interruptions.complete_attempt()
            return result
        except MeasurementCancelled as error:
            if self._uses_resume_archive():
                self._handle_resumable_stop(error)
            else:
                self._finish_cancelled(error)
                self._interruptions.close_attempt_for_error(error)
            raise
        except Exception as error:
            if self._uses_resume_archive():
                self._handle_resumable_stop(error)
            else:
                self._record_failure(error)
                self._interruptions.close_attempt_for_error(error)
            self._terminal = True
            raise
        finally:
            self._waiting_for_path2 = False
            self._started = False

    def stop_measurement(self) -> None:
        """只表达停止意图（幂等且不覆盖首因）；worker 在自己的收尾边界完成清理和记账。"""
        if not self._token.is_cancelled:
            self._token.request_stop(reason="用户停止")

    def finish_pending_stop(self) -> None:
        """Finish a path-2 wait on the worker, exactly once, as cancellation."""
        if not self._waiting_for_path2 or self._cleaned_after_stop:
            return
        self._waiting_for_path2 = False
        self._started = False
        self._cleaned_after_stop = True
        primary = MeasurementCancelled(
            self._token.mode or CancellationMode.STOP,
            self._token.reason or "用户停止",
        )
        try:
            finish_cleanup_with_events(
                self._service.cleanup,
                events=self.request.cleanup_events,
                run_id=self.run_id,
                stage=STAGE_CABLE_LOSS,
                reason="cable_wait_stop_cleanup",
                primary=primary,
                operation_id=self._service.cleanup_operation_id,
            )
        finally:
            # 非续测路径保持“清理后保存部分结果，再登记 cancelled”；
            # 续测存档路径只按 S1.4b 租约关闭本次尝试并生成停机报告（不写部分 JSON、
            # 不把阶段/运行推入终态，保证后续显式继续可恢复）。
            self._finish_cancelled(primary)
        raise primary

    def _finish_cancelled(self, primary: MeasurementCancelled) -> None:
        """在同一 worker 收尾边界完成取消记账（续测存档路径不写部分 JSON）。"""
        if self._uses_resume_archive():
            cause = InterruptionCause(
                kind=InterruptionKind.MANUAL_STOP,
                reason=getattr(primary, "reason", None) or "用户停止",
                reason_code="manual_stop",
            )
            closed, notes = self._interruptions.close_attempt(InterruptionKind.MANUAL_STOP)
            report = self._interruptions.build_report(
                cause,
                cleanup_record=self.last_cleanup_record,
                closed_attempt=closed,
                partial_result_saved=False,
                extra_notes=notes,
            )
            self._interruptions.attach_report_to_error(primary, report)
            self._stage_open = False
            return
        try:
            self._save_partial(primary.reason, primary=primary)
        finally:
            # 停止必须是确定的终态：部分结果保存（含意外异常）不得让阶段
            # 停留在 running，也不得改动“本次已停止”的语义。
            self._terminal = True
            self._record_cancel(
                self._cancellation_reason(
                    getattr(primary, "reason", None) or "测量已取消", primary
                ),
                primary=primary,
            )
        self._interruptions.close_attempt_for_error(primary)

    def _save_partial(
        self, reason: str, *, primary: BaseException | None = None
    ) -> None:
        """保存停止前已经完整测完的频点（仅非续测历史兼容路径调用）。"""
        if self._uses_resume_archive() or self._partial_saved or not self._stage_open:
            return
        try:
            payload = self._service.partial_payload()
            result = CableLossMeasurementResult.from_service_payload(
                payload,
                run_id=self.run_id,
                status=MeasurementStatus.CANCELLED,
                termination={"intent": "stop", "reason": reason or "用户停止"},
            )
            if not result.points:
                logger.info("停止时没有完整的线损频点，未保存部分结果")
                return
            reference = self.stage_recorder.save_partial(
                STAGE_CABLE_LOSS,
                result.to_dict(),
                description="用户停止时保存的部分结果",
            )
            self.last_partial_result = result.with_saved_result(
                archive_path=str(Path(self.run_directory) / reference.path)
            )
            self._partial_saved = True
        except (OSError, TypeError, ValueError) as error:
            logger.exception("保存线损部分结果失败")
            self._attach_partial_error(primary, error)
        except Exception as error:
            logger.exception("保存线损部分结果出现意外异常")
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

    def _begin_stage(self) -> None:
        """开始当前运行的线损阶段。"""
        self.stage_recorder.start(STAGE_CABLE_LOSS)
        self._stage_open = True

    def _record_complete(self, reference: Any) -> Any:
        """把阶段结果引用登记到当前运行 manifest。"""
        run_reference = self.stage_recorder.complete_with_stage_result(
            STAGE_CABLE_LOSS, reference
        )
        self._stage_open = False
        return run_reference

    def _record_failure(self, error: Exception) -> None:
        if not self._stage_open:
            return
        self._stage_open = False
        reason = str(error) or error.__class__.__name__
        accounting_error = self._try_record(
            lambda: self.stage_recorder.fail(
                STAGE_CABLE_LOSS,
                reason,
                cleanup=self._cleanup_facts(error),
                operation_id=self._service.cleanup_operation_id,
            ),
            run_id=self.run_id,
            stage=STAGE_CABLE_LOSS,
            target=TerminalTarget.FAILED,
            reason=reason,
        )
        if accounting_error is not None:
            attach_terminal_accounting_error(error, accounting_error)

    def _record_cancel(
        self, reason: str, *, primary: BaseException | None = None
    ) -> None:
        if not self._stage_open:
            return
        self._stage_open = False
        accounting_error = self._try_record(
            lambda: self.stage_recorder.cancel(
                STAGE_CABLE_LOSS,
                reason,
                cleanup=self._cleanup_facts(primary),
                operation_id=self._service.cleanup_operation_id,
            ),
            run_id=self.run_id,
            stage=STAGE_CABLE_LOSS,
            target=TerminalTarget.CANCELLED,
            reason=reason,
        )
        if accounting_error is None:
            return
        if primary is not None:
            attach_terminal_accounting_error(primary, accounting_error)
            return
        if accounting_error.compatibility:
            logger.error("线损取消终态已提交，但恢复事实未持久化，需要人工核查")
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
            logger.exception("线损阶段状态记录失败")
            return as_terminal_accounting_error(
                error,
                run_id=run_id,
                stage=stage,
                target_status=target,
                reason=reason,
            )
        outcome = getattr(self.stage_recorder, "last_accounting_outcome", None)
        if outcome is not None and outcome.manual_review:
            logger.error("线损终态已提交，但恢复事实未持久化，需要人工核查")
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

    def _save(self, result: MeasurementResult) -> MeasurementResult:
        """正式完成保存：续测任务经 S4.2 组合链路发布并归档，非续测走权威归档。"""
        resume_task_id = self._service.stage_task_id
        if self._service.resume_enabled and self._resume_store is not None and resume_task_id:
            from application.dto.measurement_results import measurement_result_from_document
            from application.resume.formal_publish import publish_resume_stage_delivery

            reference, plan, archival_outcome = publish_resume_stage_delivery(
                store=self._resume_store,
                runs=getattr(self.stage_recorder, "repository", None),
                stage_results=self.stage_result_repository,
                stage_recorder=self.stage_recorder,
                archival_service=self.archival_service,
                stage=STAGE_CABLE_LOSS,
                stage_task_id=resume_task_id,
            )
            self._stage_open = False
            self.last_archival_outcome = archival_outcome
            formal = measurement_result_from_document(plan.document)
            return formal.with_saved_result(archive_path=str(reference.path))

        formal = self._formal_result(result)
        stage_reference = self.stage_result_repository.save(
            MeasurementStage.CABLE_LOSS, formal
        )
        try:
            self._record_complete(stage_reference)
        except Exception as error:
            # 已提交的正式结果不能因为运行记账失败而被删除或隐藏：删除本身也可能
            # 失败，而且会丢掉一次已完成的测量。调用方据异常消息提示结果位置。
            raise StageResultNotRecorded(
                STAGE_CABLE_LOSS,
                stage_reference,
                str(error) or error.__class__.__name__,
                run_id=self.run_id,
                result_path=default_stage_result_path(STAGE_CABLE_LOSS),
                operation="complete_stage",
                cause=error,
            ) from error
        self.last_archival_outcome = archive_completed_stage(
            self.archival_service,
            run_id=self.run_id,
            stage=STAGE_CABLE_LOSS,
        )
        return formal.with_saved_result(archive_path=str(stage_reference.path))

    @staticmethod
    def _formal_result(result: MeasurementResult) -> CableLossMeasurementResult:
        """为新正式结果分配自身身份；已带身份的结果保持不变。"""
        if not isinstance(result, CableLossMeasurementResult):
            raise ValueError("CableLossUseCase 只能保存 CableLossMeasurementResult")
        if result.measurement_id is not None:
            return result
        return replace(result, measurement_id=generate_measurement_id())


def _service_config(configuration: Any) -> Mapping[str, Any]:
    """Convert the validated configuration model to the service contract."""
    if isinstance(configuration, Mapping):
        return configuration
    plan = configuration.test_plan
    return {
        "test_frequencies": list(plan.frequencies),
        "driver_enabled": plan.driver_enabled,
    }
