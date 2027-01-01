"""Persistent Python controls for a measurement stage in the independent window."""

from collections.abc import Mapping
from itertools import zip_longest
from math import isfinite

from PySide6.QtCore import QObject, Property, QTimer, Signal, Slot

from application.dto import AmplifierMeasurementResult, DriverPowerMappingMeasurementResult
from domain.measurement.values import Frequency

from ..archival_page import ArchivalPageMixin
from ..cable_loss_projection import CABLE_LABELS, CableLossResults, cable_loss_rows
from ..calibration_selection import (
    CABLE_LOSS_KEY,
    DRIVER_MAPPING_KEY,
    CalibrationSelection,
)
from ..connection_diagram_model import cable_loss_path2_diagram_type
from ..controller_binding import PageControllerBindingMixin
from ..history_view_model import result_plot_series
from ..measurement_controls import MeasurementAction, MeasurementControlPresenter
from ..measurement_page_session import MeasurementPageSession
from ..measurement_start_facade import MeasurementStartFacade, StartMeasurementRequest
from ..measurement_state import MeasurementKind, MeasurementStatus, driver_mapping_points
from ..realtime_buffer import (
    AmplifierResults,
    DriverMappingBuffer,
    RealtimeMeasurementBuffer,
)
from ..realtime_page import format_latest_number
from ..plot_figure import ALL_PANELS, CABLE_LOSS_PANELS, DRIVER_MAPPING_PANELS
from ..recovery_progress import RecoveryProgressWindow
from ..stage_summary import frequency_headline
from ..resume_view_model import (
    CONFIG_ACTION_NEW_TASK,
    CONFIG_ACTION_NONE,
    CONFIG_ACTION_RESTORE_FROZEN,
    CONTINUE_BUTTON_TEXT,
    ResumeManagementViewModel,
)
from ..window_close import Path2Handoff
from .measurement_controls_adapter import ControlAdapter
from .measurement_session_adapter import (
    QuickCalibrationSelectionAdapter,
    QuickMeasurementSessionAdapter,
)
from .plot import QuickPlot
from .resume_session import ResumeSession


def _is_float_text(value) -> bool:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    return isfinite(number)


def _workspace_resume_ports(workspace):
    """从 workspace/coordinator 读取可选注入的续测端口（未注入时全为 ``None``）。"""
    coordinator = workspace.coordinator
    sources = (workspace, coordinator)
    discovery = next(
        (
            getattr(src, name, None)
            for src in sources
            for name in ("resume_discovery", "resume_discovery_port")
            if getattr(src, name, None) is not None
        ),
        None,
    )
    management = next(
        (
            getattr(src, name, None)
            for src in sources
            for name in ("resume_management", "resume_management_port")
            if getattr(src, name, None) is not None
        ),
        None,
    )
    safety_gate = next(
        (
            getattr(src, name, None)
            for src in sources
            for name in ("resume_safety_gate", "resume_continue_gate")
            if getattr(src, name, None) is not None
        ),
        None,
    )
    return discovery, management, safety_gate


class MeasurementSession(ArchivalPageMixin, PageControllerBindingMixin, QObject):
    resultChanged = Signal()
    archivalChanged = Signal()
    loadToolTipChanged = Signal()
    resumeConfirmationsReset = Signal()

    def __init__(self, workspace, kind, diagram, title):
        QObject.__init__(self, workspace)
        PageControllerBindingMixin.__init__(self)
        self.workspace = workspace
        self.kind = kind
        self._diagram = diagram
        self._title = title
        self._page_session = MeasurementPageSession(kind)
        self._session_adapter = QuickMeasurementSessionAdapter(self._page_session)
        self._start_pending = False
        self._submitting = False
        self._controls = ControlAdapter(self, {})
        self._controls.action_requested.connect(self._act)
        self._presenter = MeasurementControlPresenter(kind, (MeasurementAction.START, MeasurementAction.STOP))
        self._resume_session = None
        self._resume_signal_source = None
        self._resume_projection = None
        self._resume_load_epoch = 0
        self._resume_local_status = ""
        self._resume_local_error = ""
        self._resume_feedback_sid = None
        self._terminal_block_reason = ""
        self._terminal_block_run_id = None
        self._terminal_block_mode = None
        self._async_resume_prepared = None
        self._continue_origin_key = f"measurement_session:{kind.value}:{id(self)}"
        self._resume_gate_calls: list[dict] = []
        coordinator = workspace.coordinator
        self._start_facade = MeasurementStartFacade(config_path_provider=coordinator.measurement_session.measurement_config_path)
        self._start_facade.set_stage_start_reason_provider(
            coordinator.measurement_session.measurement_stage_start_reason
        )
        self._log_callback = workspace.wizard.add_log_message
        self._error_callback = lambda message: workspace.wizard.report_warning("测量", message)
        self._setup_archival(kind, location_provider=coordinator.measurement_session.archival_location,
                             run_id_provider=coordinator.measurement_session.current_run_id)

    controls = Property(QObject, lambda self: self._controls, constant=True)
    title = Property(str, lambda self: self._title, constant=True)
    key = Property(str, lambda self: self.kind.value, constant=True)
    loadToolTip = Property(str, lambda self: self.load_tooltip_text(), notify=loadToolTipChanged)
    result = Property("QVariantMap", lambda self: self._result, notify=resultChanged)

    resumeSession = Property(QObject, lambda self: self.resume_session_obj, constant=True)

    @property
    def resume_session_obj(self):
        """当前页面的未完成测量会话（共享工作台 ``ResumeSession``）。"""
        if self._resume_session is not None:
            self._bind_resume_session_signals(self._resume_session)
            return self._resume_session
        workspace_session = getattr(self.workspace, "resume_session_obj", None)
        if workspace_session is not None:
            self._resume_session = workspace_session
            self._bind_resume_session_signals(workspace_session)
            return workspace_session
        discovery, management, safety_gate = _workspace_resume_ports(self.workspace)
        session = ResumeSession(
            discovery=discovery,
            management=management,
            safety_gate=safety_gate,
            parent=self,
            log=self._log_callback,
        )
        self._resume_session = session
        self._bind_resume_session_signals(session)
        return session

    def _bind_resume_session_signals(self, session: ResumeSession) -> None:
        if self._resume_signal_source is session:
            return
        session.taskLoaded.connect(self._on_resume_loaded_signal)
        session.continueFinished.connect(self._on_resume_continue_finished)
        self._resume_signal_source = session

    def _attach_shared_resume_session(self, session: ResumeSession) -> None:
        self._resume_session = session
        self._bind_resume_session_signals(session)

    resumeLoaded = Property(bool, lambda self: self._page_session.resume_loaded, notify=resultChanged)

    resumeLoadEpoch = Property(int, lambda self: self._resume_load_epoch, notify=resultChanged)

    @Property("QVariantMap", notify=resultChanged)
    def resumeDetail(self):
        projection = self._resume_projection
        if projection is None or not self._page_session.resume_loaded:
            return {}
        return projection.to_detail_map()

    @Property(str, notify=resultChanged)
    def resumeStatusMessage(self) -> str:
        """当前本页展示任务对应的状态/阻止原因（不串用其他任务的共享状态消息）。"""
        current_sid = self._page_session.resume_stage_task_id
        if not current_sid or not self._page_session.resume_loaded:
            return self._resume_local_status or self._resume_local_error or ""
        if self._resume_feedback_sid == current_sid and (self._resume_local_error or self._resume_local_status):
            return self._resume_local_error or self._resume_local_status
        vm = self.resume_session_obj.view_model
        status_owner = str(getattr(vm, "status_stage_task_id", "") or "")
        if not status_owner or status_owner == current_sid:
            return vm.last_error or vm.status_message
        return ""

    @Property(str, notify=resultChanged)
    def resumeLastError(self) -> str:
        current_sid = self._page_session.resume_stage_task_id
        if current_sid and self._resume_feedback_sid == current_sid and self._resume_local_error:
            return self._resume_local_error
        vm = self.resume_session_obj.view_model
        status_owner = str(getattr(vm, "status_stage_task_id", "") or "")
        if current_sid and (not status_owner or status_owner == current_sid):
            return vm.last_error
        return ""

    @Property(bool, notify=resultChanged)
    def terminalBlocked(self) -> bool:
        """终态安全阻断是否生效；解除只走显式清理确认动作或重置。"""
        return bool(self._terminal_block_reason)

    @Property(str, notify=resultChanged)
    def terminalBlockMessage(self) -> str:
        return self._terminal_block_reason

    @property
    def resume_loaded(self):
        return self._page_session.resume_loaded

    @property
    def resume_stage_task_id(self):
        return self._page_session.resume_stage_task_id

    def _reset_resume_feedback(self, sid: str | None, status: str = "", error: str = "") -> None:
        self._resume_feedback_sid = sid
        self._resume_local_status = str(status or "")
        self._resume_local_error = str(error or "")

    def _bump_resume_load_epoch(self) -> None:
        self._resume_load_epoch += 1

    def load_resume_task(self, stage_task_id: str) -> bool:
        """只读加载一个属于本测量阶段的未完成阶段任务并恢复曲线/表格显示。

        只经 S1.4c 只读发现端口读取；绝不自动进入安全门或仪器测量。
        加载异阶段任务或目标加载失败时清理/保留本页一致性并返回 ``False``。
        """
        vm = self.resume_session_obj.view_model
        projection = vm.load_task(stage_task_id)
        if projection is None:
            self._log_callback(vm.last_error or vm.status_message)
            self.resultChanged.emit()
            return False
        if projection.stage != self.key or projection.stage_task_id != str(stage_task_id or ""):
            # 异阶段任务由共享会话投影与其他对应阶段页展示，本页清除旧横幅避免错位。
            self.clear_resume()
            return False
        self._reset_resume_feedback(projection.stage_task_id, status=vm.status_message)
        self.show_resume_projection(projection)
        self.resultChanged.emit()
        return True

    def _on_resume_loaded_signal(self, detail_map):
        stage_task_id = detail_map.get("stageTaskId", "") if isinstance(detail_map, Mapping) else ""
        vm = self.resume_session_obj.view_model
        projection = vm.projection
        if not stage_task_id or projection is None or projection.stage_task_id != stage_task_id:
            if not stage_task_id and (self._resume_projection is not None or self._page_session.resume_loaded):
                self.clear_resume()
            return
        if projection.stage != self.key:
            # 跨阶段任务进入共享会话：明确清理本页旧的续测加载横幅与标记，消除「显示 A 目标 B」。
            if self._resume_projection is not None or self._page_session.resume_loaded:
                self.clear_resume()
            return
        # 同阶段任务加载（含重载同一任务）：更新本页投影并复位确认（递增 epoch）。
        self._reset_resume_feedback(projection.stage_task_id, status=vm.status_message)
        self.show_resume_projection(projection)
        self.resultChanged.emit()

    def _on_resume_continue_finished(self, outcome_map):
        if not isinstance(outcome_map, Mapping):
            return
        origin_key = str(outcome_map.get("originKey") or "")
        stage_task_id = str(outcome_map.get("stageTaskId") or "")
        sid = str(outcome_map.get("newStageTaskId") or "")
        current_sid = self._page_session.resume_stage_task_id
        disp_sid = self._resume_projection.stage_task_id if self._resume_projection is not None else None

        # 本页未加载任务，或结果事件对应的请求/新任务与本页当前加载任务无关：
        # 绝不调用 vm.load_task 覆盖共享投影、其他任务状态或本次失败提示。
        if not current_sid:
            return
        if stage_task_id != current_sid and sid != current_sid:
            return
        # 本页当前展示投影与加载标记不一致时也不代为重载覆盖。
        if disp_sid != current_sid:
            return
        # 来自其他来源（如未完成面板）的回调：只在它替换的正是本页当前展示的旧任务（new_task 新 ID）时
        # 允许本页同步切到新任务；同任务普通续测仅在本页自身发起时处理，避免多来源相互改写显示。
        is_self_initiated = (not origin_key) or (origin_key == self._continue_origin_key)
        replaces_current_with_new = bool(sid and stage_task_id == current_sid)
        if not is_self_initiated and not replaces_current_with_new:
            return

        self._resume_gate_calls.append(dict(outcome_map))
        handled = bool(outcome_map.get("handled", True))
        passed = bool(outcome_map.get("passed", False)) or bool(sid)
        vm = self.resume_session_obj.view_model

        if not handled or not passed:
            # 安全门拒绝/未通过：绝不重新 load_task 覆盖 last_error 与 status_message。
            reasons = [str(r) for r in (outcome_map.get("blockingReasons") or ()) if str(r).strip()]
            fallback = f"安全门拒绝继续测量（任务 {current_sid}）" + (f"：{'、'.join(reasons)}" if reasons else "")
            event_error = str(outcome_map.get("error") or "").strip()
            status_owner = str(getattr(vm, "status_stage_task_id", "") or "")
            if origin_key == self._continue_origin_key or not status_owner or status_owner == current_sid:
                message = event_error or vm.last_error or vm.status_message or fallback
            else:
                message = event_error or fallback
            # 续测已进入测量循环后因读数/存储故障再次中断：失败尝试和最新已提交进度
            # 已在库内，页面必须只读刷新到该进度并作废旧确认；纯安全门拒绝不改库，
            # 投影不变，仍保留原投影与确认供操作者补勾。异步 worker 路径的投影刷新
            # 必须等完整终态事实结算后由 workspace 执行，缺事实时保持阻断。
            if is_self_initiated and not outcome_map.get("asyncWorker"):
                self._refresh_projection_after_interrupted_continue(current_sid, vm)
            self._reset_resume_feedback(current_sid, status=message, error=message)
            self._log_callback(message)
            # 确认仅在未进入测量尝试时保留（与本次传入值一致）；若发起方已因消费复位，此处不强制回写。
            self.resultChanged.emit()
            self.refresh_controls()
            return

        async_worker = bool(outcome_map.get("asyncWorker"))
        action_name = str(outcome_map.get("action") or outcome_map.get("kind") or "")
        if action_name == "publish_recovery":
            # 发布/交付恢复动作成功完成后任务已交付：退出续测加载态、恢复非继续
            # 按钮文案并只读刷新未完成列表（交付任务不再属于未完成列表）。
            status_message = str(vm.status_message or f"任务 {current_sid} 发布/交付恢复已完成")
            self._bump_resume_load_epoch()
            self.clear_resume()
            self.resume_session_obj.refresh()
            self._reset_resume_feedback(None, status=status_message)
            self._log_callback(status_message)
            self.resultChanged.emit()
            self.refresh_controls()
            return
        if async_worker and action_name == "continue":
            # 异步续测成功/等待：VM 状态已更新；原页投影与 resumeLoaded/结果按钮的切换
            # 必须由完整终态事实结算后的 workspace 刷新决定，避免缺事实时提前放行。
            self._reset_resume_feedback(
                current_sid,
                status=str(vm.status_message or f"任务 {current_sid} 续测流程已处理"),
            )
            self.resumeConfirmationsReset.emit()
            self.resultChanged.emit()
            self.refresh_controls()
            return

        target_sid = sid or stage_task_id or current_sid
        projection = None
        if vm.projection is not None and vm.projection.stage_task_id == target_sid and vm.projection.stage == self.key:
            # 共享投影已是目标任务（例如续测后 VM 仍指向该任务或 new_task 已切换）：直接静默刷新快照，
            # 绝不调用 vm.load_task 改写状态消息/共享投影归属。
            if sid and target_sid != current_sid:
                projection = vm.projection
            else:
                projection = vm.refresh_projection_preserving_status(target_sid)
        else:
            # 共享投影已被切到别的任务：仅只读构建本任务的投影用于本页显示，绝不回写共享 VM。
            projection = vm.build_projection_for(target_sid)

        if projection is not None and projection.stage == self.key and projection.stage_task_id == target_sid:
            self._resume_projection = projection
            self._resume_session = self.resume_session_obj
            self._page_session.attach_resume_task(projection.stage_task_id)
            self._apply_resume_projection_to_view(projection)
            self._bump_resume_load_epoch()
            self.resumeConfirmationsReset.emit()
            self._reset_resume_feedback(
                target_sid,
                status=str(vm.status_message or f"任务 {target_sid} 续测流程已处理"),
            )
            self.refresh_controls()
        else:
            # 目标投影不可用或已离开本阶段：清理本页陈旧横幅但保留本次结果提示。
            self._bump_resume_load_epoch()
            self.clear_resume()
            self._reset_resume_feedback(None, status=str(vm.status_message or ""))
        self.resultChanged.emit()

    def show_terminal_settlement_block(
        self, message: str, *, run_id: str | None = None, mode: str | None = None
    ) -> None:
        """终态事实缺失/不匹配/失败时阻断原页启动并展示缺口与恢复条件。

        已被阻断的旧投影可以保留显示，但启动/继续/重启入口一律 fail-closed。
        """
        reason = str(message or "测量终态事实不完整，已阻断继续")
        self._terminal_block_reason = reason
        self._terminal_block_run_id = run_id if isinstance(run_id, str) and run_id.strip() else None
        self._terminal_block_mode = mode if mode in ("formal", "mock") else None
        sid = self._page_session.resume_stage_task_id if self._page_session.resume_loaded else None
        self._reset_resume_feedback(sid, status=reason, error=reason)
        self.resultChanged.emit()
        self.refresh_controls()

    def clear_terminal_block(self) -> None:
        """显式解除终态安全阻断。

        仅在操作者确认仪器端口已安全释放、或绑定新运行/重置页面时由上层显式调用；
        普通重投影、异步刷新或重新加载同一任务不得自动清除。
        """
        if not self._terminal_block_reason:
            return
        self._terminal_block_reason = ""
        self._terminal_block_run_id = None
        self._terminal_block_mode = None
        if self._page_session.resume_loaded:
            self._reset_resume_feedback(
                self._page_session.resume_stage_task_id, status=""
            )
        else:
            self._reset_resume_feedback(None)
        self.resultChanged.emit()
        self.refresh_controls()

    @property
    def terminal_blocked(self) -> bool:
        return bool(self._terminal_block_reason)

    def show_resume_projection(self, projection) -> None:
        """把只读投影显示到结果曲线/表格与主按钮（不启动测量）。"""
        if projection is None or projection.stage != self.key:
            self.clear_resume()
            return
        if self._terminal_block_reason:
            # 终态安全锁未解除前，新的/旧的重投影都不能覆盖阻断反馈或绕开启动门。
            target_sid = getattr(projection, "stage_task_id", None)
            if isinstance(target_sid, str) and target_sid.strip():
                self._reset_resume_feedback(
                    target_sid,
                    status=self._terminal_block_reason,
                    error=self._terminal_block_reason,
                )
            self.refresh_controls()
            self.resultChanged.emit()
            return
        self._resume_projection = projection
        self._resume_session = self.resume_session_obj
        self._page_session.attach_resume_task(projection.stage_task_id)
        self._apply_resume_projection_to_view(projection)
        self._bump_resume_load_epoch()
        self.resumeConfirmationsReset.emit()
        if self._terminal_block_reason:
            self._reset_resume_feedback(
                projection.stage_task_id,
                status=self._terminal_block_reason,
                error=self._terminal_block_reason,
            )
        self.refresh_controls()
        self.resultChanged.emit()

    def _refresh_projection_after_interrupted_continue(self, current_sid, vm) -> bool:
        previous = self._resume_projection
        previous_map = None
        if previous is not None and callable(getattr(previous, "to_detail_map", None)):
            previous_map = previous.to_detail_map()
        fresh = vm.refresh_projection_preserving_status(current_sid)
        if (
            fresh is None
            or fresh.stage != self.key
            or fresh.stage_task_id != current_sid
            or not callable(getattr(fresh, "to_detail_map", None))
        ):
            return False
        if previous_map == fresh.to_detail_map():
            return False
        self._resume_projection = fresh
        self._resume_session = self.resume_session_obj
        self._page_session.attach_resume_task(fresh.stage_task_id)
        self._apply_resume_projection_to_view(fresh)
        self._bump_resume_load_epoch()
        # 已进入过测量尝试：旧确认不得跨失败尝试复用。
        self.resume_session_obj.clear_confirmations()
        self.resumeConfirmationsReset.emit()
        self.refresh_controls()
        self.resultChanged.emit()
        return True

    def _apply_resume_projection_to_view(self, projection) -> None:
        raise NotImplementedError

    def clear_resume(self) -> None:
        self._resume_projection = None
        self._page_session.clear_resume_task()
        self._bump_resume_load_epoch()
        self._reset_resume_feedback(None)
        self._controls.set_labels(start_text="开始测试")
        self._controls.set_resume_loaded(False)
        self.resumeConfirmationsReset.emit()
        self.refresh_controls()
        self.resultChanged.emit()

    def dialog_blocked_for_resume(self) -> bool:
        return bool(
            self._closed
            or self.workspace.dialog_blocked()
            or bool(getattr(self.controller, "is_busy", False))
        )

    def load_tooltip_text(self):
        return "加载数据：当前模式与阶段的完整结果、校准输入和未完成测量任务（只读浏览）"

    @Property(str, notify=archivalChanged)
    def archivalText(self):
        summary = self._archival_summary
        return f"{summary.headline}：{summary.detail}" if summary else ""

    @Property(str, notify=archivalChanged)
    def archivalBannerText(self):
        summary = self._archival_summary
        return self.archivalText if summary and summary.can_regenerate and summary.run_id else ""

    def _show_archival_summary(self, summary):
        super()._show_archival_summary(summary)
        self.archivalChanged.emit()

    def _clear_archival_summary(self):
        super()._clear_archival_summary()
        self.archivalChanged.emit()

    def _connect_controller_signals(self, controller):
        signals = controller.signals
        self._connect_archival_signals(controller)
        self._connect_signal(signals.state_changed, self._state_changed)
        self._connect_signal(signals.error, self._on_error)
        self._connect_signal(signals.stopped, self._on_stopped)
        self._connect_signal(signals.finished, self._on_finished)
        resume_finished = getattr(signals, "resume_finished", None)
        if resume_finished is not None:
            self._connect_signal(resume_finished, self._on_resume_worker_finished)
        self.refresh_controls()

    def _on_resume_worker_finished(self, payload):
        prepared = self._async_resume_prepared
        if prepared is None or not isinstance(payload, Mapping):
            return
        self._async_resume_prepared = None
        try:
            session = self.resume_session_obj
            outcome_map = session.applyContinueWorkerPayload(prepared, payload)
            # 失败/拒绝/等待的页面提示由 _on_resume_continue_finished 统一处理；终态投影刷新
            # 等 workspace 在完整事实结算后执行，避免缺事实时提前刷新。
            if self._resume_signal_source is not session:
                self._on_resume_continue_finished(outcome_map)
        finally:
            self.resultChanged.emit()
            self.refresh_controls()

    @Slot(result=bool)
    def retry_terminal_cleanup(self) -> bool:
        """显式重试未释放端口清理；只有真正确认释放后才解除终态安全阻断。"""
        coordinator = self.workspace.coordinator
        retry = getattr(coordinator, "retry_unreleased_ports", None)
        if not callable(retry):
            message = "当前协调器不支持端口清理重试，无法解除安全阻断"
            self._reset_resume_feedback(
                self._page_session.resume_stage_task_id
                if self._page_session.resume_loaded
                else None,
                status=message,
                error=message,
            )
            self.resultChanged.emit()
            self.refresh_controls()
            return False
        try:
            cleaned = bool(retry())
        except (OSError, RuntimeError, ValueError, TypeError) as error:
            cleaned = False
            message = f"重试清理未释放端口失败：{error}"
        else:
            message = ""
        still_unreleased = False
        has_unreleased = getattr(coordinator, "has_unreleased_ports", None)
        if callable(has_unreleased):
            try:
                still_unreleased = bool(has_unreleased())
            except (OSError, RuntimeError, ValueError, TypeError):
                still_unreleased = True
        state = getattr(coordinator, "state", None)
        state_name = getattr(state, "name", str(state))
        if not cleaned or still_unreleased or state_name == "MANUAL_CLEANUP_REQUIRED":
            reason = message or "未释放端口仍未确认安全关闭，终态安全阻断保持有效"
            self._reset_resume_feedback(
                self._page_session.resume_stage_task_id
                if self._page_session.resume_loaded
                else None,
                status=reason,
                error=reason,
            )
            self.resultChanged.emit()
            self.refresh_controls()
            return False
        self.clear_terminal_block()
        return True

    def finish_resume_delivery(self):
        """成功交付且终态结算完整后退出续测加载态，保留正式结果与完成按钮。"""
        self.clear_resume()
        self._reset_resume_feedback(None, status="续测已完成并交付")
        self.resultChanged.emit()
        self.refresh_controls()

    def _act(self, action):
        if self._closed or self.workspace.stage != self.kind.value or self.workspace.dialog_blocked():
            return
        if action == "start" and not self.controller.is_busy and not self._start_pending and not self._submitting:
            self.start()
        elif action == "stop" and self._controls.canStop:
            self.stop()
        elif action == "load" and self._controls.canLoad:
            self.load()
        elif (
            action == "restart"
            and self._page_session.resume_loaded
            and not self._terminal_block_reason
        ):
            self.restart_loaded_resume_task()
        elif action == "diagram":
            self.workspace.wiring.open(self.diagram(view_only=True), f"{self._title}连接图")

    def load_unfinished_resume(self, stage_task_id: str) -> bool:
        return self.load_resume_task(stage_task_id)

    @Slot()
    @Slot("QVariantMap")
    @Slot("QVariantMap", str)
    def continue_resume_measurement(self, confirmations=None, config_action=None):
        """显式进入 S3.2 安全门：不直接调用 ``controller``/仪器或管理 ``continue_task``。

        调用前严格校验「本页展示任务 == 本页加载标记 == 共享 VM 投影」三者身份一致；
        不一致时失败关闭（不进入安全门），绝不用本页旧确认去续测另一个任务。
        确认快照与 scope token 从 ``ResumeSession`` 当前作用域原子读取，绝不把调用方
        传入的旧映射与当前 token 拼接；若调用方提供了映射，它必须与当前作用域生效
        快照完全一致，否则失败关闭。
        """
        if self._terminal_block_reason:
            message = self._terminal_block_reason
            sid = self._page_session.resume_stage_task_id if self._page_session.resume_loaded else None
            self._reset_resume_feedback(sid, status=message, error=message)
            self._log_callback(message)
            self.resultChanged.emit()
            self.refresh_controls()
            return None

        session = self.resume_session_obj
        scope_token, scoped_map = session.scoped_confirmation_snapshot()
        vm = session.view_model
        current_sid = self._page_session.resume_stage_task_id
        display_sid = self._resume_projection.stage_task_id if self._resume_projection is not None else None
        shared_sid = vm.projection.stage_task_id if vm.projection is not None else None

        consistent = bool(
            self._page_session.resume_loaded
            and current_sid
            and display_sid == current_sid
            and shared_sid == current_sid
            and self._resume_projection is not None
            and self._resume_projection.stage == self.key
            and vm.projection is not None
            and vm.projection.stage == self.key
        )
        if not consistent:
            message = (
                f"续测目标与当前展示不一致或本页未加载该任务（展示 {display_sid or '无'}，"
                f"当前已加载 {shared_sid or '无'}），已拒绝继续测量，请重新加载目标任务后再确认"
            )
            self._reset_resume_feedback(current_sid or display_sid, status=message, error=message)
            self._bump_resume_load_epoch()
            session.clear_confirmations()
            self.resumeConfirmationsReset.emit()
            self._log_callback(message)
            self.resultChanged.emit()
            self.refresh_controls()
            return None

        if confirmations is not None:
            supplied = session.normalized_confirmation_snapshot(confirmations)
            if supplied != scoped_map:
                message = "续测确认快照与当前作用域不一致，已拒绝继续测量，请重新确认"
                self._reset_resume_feedback(current_sid, status=message, error=message)
                self._bump_resume_load_epoch()
                session.clear_confirmations()
                self.resumeConfirmationsReset.emit()
                self._log_callback(message)
                self.resultChanged.emit()
                self.refresh_controls()
                return None

        start_resume = getattr(self.controller, "start_resume_cable_loss", None)
        if self.kind is MeasurementKind.CABLE_LOSS and callable(start_resume):
            if getattr(self.controller, "is_busy", False) or self._async_resume_prepared is not None:
                message = "续测测量正在进行中，请等待结束或先点击停止"
                self._reset_resume_feedback(current_sid, status=message, error=message)
                self._log_callback(message)
                self.resultChanged.emit()
                self.refresh_controls()
                return None
            prepared = session.prepareContinueFromMeasurementPage(
                current_sid,
                confirmations=scoped_map,
                config_action=config_action,
                origin_key=self._continue_origin_key,
                scope_token=str(scope_token or ""),
            )
            if prepared is None:
                self.resultChanged.emit()
                self.refresh_controls()
                return None
            gate = prepared.get("gate") or getattr(vm, "_safety_gate", None)
            if gate is None:
                message = "未注入 S3.2 显式继续安全门，无法启动续测"
                self._reset_resume_feedback(current_sid, status=message, error=message)
                self._log_callback(message)
                self.resultChanged.emit()
                self.refresh_controls()
                return None
            mode = session.mode or None
            if mode not in ("formal", "mock"):
                current_mode = getattr(self.workspace, "_current_resume_mode", None)
                if callable(current_mode):
                    mode = current_mode()
            self._async_resume_prepared = prepared
            if not start_resume(
                gate=gate,
                request=prepared["request"],
                stage_task_id=current_sid,
                mode=mode if mode in ("formal", "mock") else None,
            ):
                self._async_resume_prepared = None
                message = vm.last_error or "无法启动续测 worker，请检查续测服务装配"
                self._reset_resume_feedback(current_sid, status=message, error=message)
                self._log_callback(message)
                self.resultChanged.emit()
                self.refresh_controls()
                return None
            self.resultChanged.emit()
            self.refresh_controls()
            return None

        # 复用共享会话统一入口执行并发出一次 continueFinished（带本页 originKey），
        # 本页 _on_resume_continue_finished 负责处理自身投影与提示。
        outcome = session.continueFromMeasurementPage(
            current_sid,
            confirmations=scoped_map,
            config_action=config_action,
            origin_key=self._continue_origin_key,
            scope_token=str(scope_token or ""),
        )
        if self._resume_signal_source is not session:
            # 兜底：若信号未连接（异常装配），手动分发给本页一次。
            self._on_resume_continue_finished(session._outcome_map(outcome, target_sid=current_sid, origin_key=self._continue_origin_key))
        self.resultChanged.emit()
        self.refresh_controls()
        return outcome

    @Slot()
    def restart_loaded_resume_task(self):
        if self._terminal_block_reason:
            message = self._terminal_block_reason
            sid = self._page_session.resume_stage_task_id if self._page_session.resume_loaded else None
            self._reset_resume_feedback(sid, status=message, error=message)
            self._log_callback(message)
            self.resultChanged.emit()
            self.refresh_controls()
            return None
        if not self._page_session.resume_loaded:
            return None
        orig_sid = self._page_session.resume_stage_task_id
        session = self.resume_session_obj
        session.restartTask(orig_sid or "")
        vm = session.view_model
        current_sid = self._page_session.resume_stage_task_id
        if (
            vm.projection is not None
            and vm.projection.stage == self.key
            and vm.projection.stage_task_id == current_sid
        ):
            self.show_resume_projection(vm.projection)
        self.refresh_controls()
        if (
            vm.projection is not None
            and vm.projection.stage_task_id == current_sid
            and current_sid is not None
        ):
            return vm.projection.detail
        return None

    def diagram(self, *, view_only=False):
        return self._diagram

    def load(self):
        raise NotImplementedError

    def _request(self):
        return StartMeasurementRequest.from_session(
            self.kind, self.workspace.coordinator.measurement_session.resolve_measurement_session(),
        )

    def start_block_reason(self):
        return self._terminal_block_reason or None

    def _preflight_start(self):
        reason = self.workspace.stage_start_reason(self.kind, refresh=True) or self.start_block_reason()
        if reason:
            self._error_callback(reason)
            return None
        requested = self._start_facade.preflight(self._request, controller=self.controller)
        if isinstance(requested, StartMeasurementRequest):
            return requested
        requested.report(self._log_callback, self._error_callback)
        return None

    def start(self):
        if self._terminal_block_reason:
            message = self._terminal_block_reason
            sid = self._page_session.resume_stage_task_id if self._page_session.resume_loaded else None
            self._reset_resume_feedback(sid, status=message, error=message)
            self._error_callback(message)
            self.resultChanged.emit()
            self.refresh_controls()
            return
        if self._page_session.resume_loaded:
            # 唯一主按钮：携带此刻真实勾选值与已准备的配置意图进入续测安全门；
            # 确认快照在同一时刻按当前作用域（加载代次+任务身份）取得并核对。
            session = self.resume_session_obj
            return self.continue_resume_measurement(
                session.confirmationMap,
                session.configAction or None,
            )
        if not self.workspace.coordinator.measurement_session.measurement_session_ready():
            self._error_callback(self.workspace.coordinator.measurement_session.run_status_text())
            return
        requested = self._preflight_start()
        if requested is None:
            return
        if not self._page_session.request_start(
            controller=self.controller,
            run_id=self._current_run_id(),
            request=requested,
        ):
            return
        self._start_pending = self.workspace.wiring.open(
            self.diagram(), self.start_confirmation_title(), self._confirm_start,
        )
        if not self._start_pending:
            self._page_session.cancel_confirmation()
        self.refresh_controls()

    def start_confirmation_title(self):
        return f"确认{self._title}接线"

    def _revalidate_start(self):
        """接线确认返回后重做 preflight：页面资格、准备状态与启动门禁都重新核对。"""
        if self._closed or self.workspace.stage != self.key:
            return None
        if not self.workspace.coordinator.measurement_session.measurement_session_ready():
            return None
        return self._preflight_start()

    def _confirm_start(self, accepted):
        self._start_pending = False
        self._submitting = True
        try:
            token = self._page_session.confirmation_token
            if not self._page_session.confirm_start(
                accepted,
                token=token,
                controller=self.controller,
                run_id=self._current_run_id(),
                revalidate=self._revalidate_start,
            ):
                return
            decision = self._start_facade.prepare_confirmed(
                token.request, controller=token.controller
            )
            self._log_callback(f"{self._title}现场接线已确认")
            self._launch(decision)
        finally:
            self._submitting = False
            self.refresh_controls()

    def _launch(self, decision):
        started = self._commit(decision.launch)
        self._page_session.finish_submission(bool(started))
        return started

    def _commit(self, launch):
        # Only an explicit False is a rejection; the archive wrapper publishes the
        # acceptance before synchronous terminal events are replayed, so archival
        # status and the accepted run's snapshot stay in order.
        return self._page_session.commit_launch(
            launch,
            replace_results=self.clear_results,
            error_feedback=(self._on_error,),
            before_replay=lambda run: self._archival_try_start(
                run, f"{self._title}未能启动"
            ),
        )

    def invalidate_wiring(self):
        self._start_pending = False
        self._page_session.cancel_confirmation()
        self.refresh_controls()

    def refresh_controls(self):
        controller = self.controller
        state = getattr(controller, "state", None)
        status = self.workspace.stage_status(self.kind)
        # Calibrated stages return the command area to idle after the run;
        # the stage rail and recent status still report the terminal outcome.
        if self.kind is not MeasurementKind.CABLE_LOSS and status.is_terminal:
            status = MeasurementStatus.IDLE
        available = self._presenter.availability(state)
        coordinator = self.workspace.coordinator.measurement_session
        resume_loaded = self._page_session.resume_loaded
        busy = bool(getattr(controller, "is_busy", False)) if controller is not None else False
        start_available = bool(
            not self._terminal_block_reason
            and not busy
            and self._async_resume_prepared is None
        )
        self._controls.publish(
            **self._session_adapter.controls(
                start_enabled=(
                    False
                    if not start_available
                    else (
                        available.is_enabled(MeasurementAction.START)
                        if resume_loaded
                        else (
                            coordinator.measurement_session_ready()
                            and not self.workspace.stage_start_reason(self.kind)
                            and available.is_enabled(MeasurementAction.START)
                        )
                    )
                ),
                stop_enabled=available.is_enabled(MeasurementAction.STOP),
                ready=controller is not None,
                busy=busy,
                status=status,
            ),
            start_text=(
                CONTINUE_BUTTON_TEXT if resume_loaded else self._controls.startText
            ),
            restart_enabled=bool(
                resume_loaded
                and not self._terminal_block_reason
                and not busy
            ),
        )
        self._controls.set_labels(
            start_text=(
                self._page_session.start_text
                if resume_loaded
                else self._controls._labels["start"]
            )
        )
        self._controls.resumeSession = self.resume_session_obj

    def _state_changed(self, state):
        self._page_session.observe(state)
        if self._start_pending and state.is_active:
            self.workspace.wiring.invalidate()
            self.invalidate_wiring()
        self.refresh_controls()

    def close(self):
        self._page_session.close()
        super().close()

    def stop(self):
        self.controller.stop()

    def _on_error(self, message):
        if self._page_session.defer_launch_event(self._on_error, message):
            return
        if self.controller.state.kind is self.kind:
            self._archival_test_failed(message)
            self._error_callback(message)

    def _on_stopped(self, reason):
        if self._page_session.defer_launch_event(self._on_stopped, reason):
            return
        if self.controller.state.kind is self.kind:
            self._archival_test_stopped(reason, self._partial_result_path())

    def _on_finished(self):
        if self._page_session.defer_launch_event(self._on_finished):
            return
        if self.controller.state.kind is self.kind:
            self._archival_test_finished()

    def _finalize_pending_results(self):
        """终止事件前的最后一帧：共享归档钩子只在这里触发一次结果刷新。"""
        self.flush_results()

    def _on_archival_progress(self, value):
        if self.controller.state.kind is self.kind and not self._page_session.defer_launch_event(self._on_archival_progress, value):
            super()._on_archival_progress(value)

    def show_archival(self, outcome):
        if getattr(outcome, "stage", None) == self.key and not self._page_session.defer_launch_event(self.show_archival, outcome):
            super().show_archival(outcome)

    def flush_results(self):
        pass

    def reset(self):
        self._terminal_block_reason = ""
        self._terminal_block_run_id = None
        self._terminal_block_mode = None
        self._async_resume_prepared = None
        self.clear_resume()
        self.invalidate_wiring()
        self._clear_archival_summary()
        self.clear_results()

    def clear_results(self):
        raise NotImplementedError


class CableLossSession(MeasurementSession):
    def __init__(self, workspace):
        super().__init__(workspace, MeasurementKind.CABLE_LOSS, "cable_loss_path1", "线损测量")
        self._path2 = Path2Handoff(
            self._page_session, controller=lambda: self.controller, run_id=self._current_run_id,
            show=self._show_path2, dismiss=workspace.wiring.invalidate,
            proceed=lambda: self.controller.continue_cable_loss_stage2(),
        )
        workspace.wizard.closeConfirmationChanged.connect(self._close_confirmation_changed)
        # 投影、来源与最新/浏览频点由共享结果持有；本会话只调度刷新与绘制。
        self._results = CableLossResults()
        self._plot = QuickPlot(self.kind.value, self, CABLE_LOSS_PANELS)
        self._result = {}
        self._result_timer = QTimer(self, singleShot=True, interval=QuickPlot.DRAW_INTERVAL_MS)
        self._result_timer.timeout.connect(self.flush_results)
        self._publish_result()

    plot = Property(QObject, lambda self: self._plot, constant=True)

    def _connect_controller_signals(self, controller):
        super()._connect_controller_signals(controller)
        self._connect_signal(controller.signals.step_pause, self._on_step_pause)
        self._connect_signal(controller.signals.data_update, self._receive_point)
        self._connect_signal(controller.signals.result, self._receive_result)

    def diagram(self, *, view_only=False):
        if view_only:
            return cable_loss_path2_diagram_type(
                self.workspace.coordinator.measurement_session.amplifier_driver_mode(), view_only=True,
            )
        return super().diagram()

    def start_confirmation_title(self):
        return "确认线损路径 1 接线"

    def load(self):
        return self.workspace.openLoadSelector(self.key)

    def bind_controller(self, controller):
        if controller is not self.controller:
            self._path2.cancel(stop_waiting=True)
        super().bind_controller(controller)

    def _launch(self, decision):
        return self._commit(lambda: self._path2.launch(decision.launch))

    def _on_step_pause(self, message):
        if not self.workspace.closing:
            self._path2.pause(message, self._prepare_path2)

    def _prepare_path2(self, message):
        self._log_callback(message)
        self.flush_results()

    def _close_confirmation_changed(self):
        if self.workspace.wizard.closeConfirmationOpen:
            self._path2.suspend()

    def resume_path2(self):
        self._path2.resume()

    def _show_path2(self, answer):
        self.workspace.wiring.invalidate()
        if not self.workspace.wiring.open(
            cable_loss_path2_diagram_type(self.workspace.coordinator.measurement_session.amplifier_driver_mode()),
            "确认线损路径 2 接线",
            answer,
        ):
            answer(False)

    def _state_changed(self, state):
        self._path2.check_wait()
        super()._state_changed(state)

    def invalidate_wiring(self):
        self._path2.shutdown()
        super().invalidate_wiring()

    def stop(self):
        self.workspace.wiring.invalidate()
        self.invalidate_wiring()
        super().stop()

    def _receive_point(self, data):
        if self._page_session.defer_launch_event(self._receive_point, data):
            return
        if self.controller.state.kind is self.kind and self._results.store(data):
            if not self._result_timer.isActive():
                self._result_timer.start()

    def _receive_result(self, reference):
        if reference.kind is not self.kind:
            return
        if self._page_session.defer_launch_event(self._receive_result, reference):
            return
        rows = cable_loss_rows(reference.value)
        if rows is None:
            self._error_callback("线损测量结果不是正式结果模型，无法显示")
            return
        self._results.merge(rows)
        self.flush_results()

    def show_loaded_result(self, reference, *, filename):
        self.clear_resume()
        rows = cable_loss_rows(reference.value) if reference.kind is self.kind else None
        if rows is None:
            self._error_callback("线损测量结果不是正式结果模型，无法显示")
            return
        self._result_timer.stop()
        # 先清空旧画面：与 Widgets 页一样记录“已清空”再记录“已加载”，
        # 两端状态行的最近消息与 tooltip 历史保持同一序列。
        self.clear_results()
        self._results.load(rows, filename=filename)
        self._plot.clear_plots()
        self._clear_archival_summary()
        self.flush_results()
        self._log_callback(f"已加载线损测量结果，共 {self._results.point_count} 个频点")

    def clear_results(self):
        self.clear_resume()
        self._result_timer.stop()
        self._results.clear()
        self._plot.clear_plots()
        self._publish_result()
        # 与 Widgets 页清空时写同一条日志：开始新一轮时两端“最近状态”显示同一事实。
        self._log_callback("已清空上一次线损测量结果")

    def _apply_resume_projection_to_view(self, projection) -> None:
        self._result_timer.stop()
        self._plot.clear_plots()
        current_map = projection.to_detail_map()
        series_map = current_map.get("series") or {}
        path1_x = list(series_map.get("path1_x") or [])
        path1_y = list(series_map.get("path1_y") or [])
        path2_x = list(series_map.get("path2_x") or [])
        path2_y = list(series_map.get("path2_y") or [])

        # 通过共享 CableLossResults 生成标准快照 series 键名与结果行，避免手写线缆字段名。
        panel_keys = list(CABLE_LOSS_PANELS)
        p1_map = dict(zip(path1_x, path1_y, strict=False))
        p2_map = dict(zip(path2_x, path2_y, strict=False))
        points_map: dict[float, dict[str, float]] = {}
        last_by_path: dict[str, float] = {}
        for freq in sorted(set(path1_x) | set(path2_x)):
            v1 = p1_map.get(freq)
            v2 = p2_map.get(freq)
            losses_map = {}
            if v1 is not None:
                losses_map[panel_keys[0]] = v1
                last_by_path["path1"] = v1
            if v2 is not None and len(panel_keys) > 1:
                losses_map[panel_keys[1]] = v2
                last_by_path["path2"] = v2
            if not losses_map:
                continue
            points_map[float(freq)] = losses_map

        self._results.load(
            (
                {"frequency": freq, "cable_losses": losses_map}
                for freq, losses_map in points_map.items()
            ),
            filename=f"未完成测量存档 {projection.stage_task_id}",
        )
        snapshot = self._results.flush()
        self._plot.update_plot_snapshot(lambda: {"series": snapshot.series})
        self._publish_result(snapshot)
        self._result = {
            **self._result,
            "columns": list(projection.columns),
            "rows": [list(row) for row in projection.rows],
            "summary": (
                f"{projection.progress_text}\n"
                f"{projection.saved_position_text}\n"
                f"{projection.next_position_text}\n"
                f"{projection.path_and_frequency_text}\n"
                f"{projection.power_point_text}\n"
                f"{projection.interruption_text}"
            ),
            "source": f"未完成测量存档：{projection.stage_task_id}",
            "metrics": [
                {
                    "label": label,
                    "value": (
                        f"{last_by_path[key]:.3f} dB"
                        if key in last_by_path
                        else "—"
                    ),
                }
                for label, key in zip(
                    CABLE_LABELS,
                    ("path1", "path2", "path1", "path2"),
                    strict=True,
                )
            ],
        }
        self.resultChanged.emit()

    def close(self):
        self._path2.cancel(stop_waiting=True)
        self._result_timer.stop()
        super().close()

    def flush_results(self):
        self._result_timer.stop()
        snapshot = self._results.flush()
        self._publish_result(snapshot)
        if snapshot.point_count:
            self._plot.update_plot_snapshot(lambda: {"series": snapshot.series})
            self._plot.flush_pending()

    def _publish_result(self, snapshot=None):
        if snapshot is None:
            snapshot = self._results.snapshot()
        current = snapshot.current
        self._result = {
            "frequencies": list(snapshot.frequencies),
            "current": snapshot.current_frequency,
            "summary": snapshot.summary,
            "source": snapshot.source,
            "columns": [], "rows": [], "browsing": snapshot.browsing,
            "metrics": [
                {"label": label, "value": f"{current.losses[index]:.3f} dB"
                 if current and index in current.losses else "—"}
                for index, label in enumerate(CABLE_LABELS, 1)
            ],
        }
        self.workspace.rail.set_summary(self.kind.value, frequency_headline(snapshot.point_count) if snapshot.point_count else "")
        self.resultChanged.emit()

    @Slot(float)
    def selectFrequency(self, frequency):
        if self._results.select(frequency):
            self._publish_result()

    @Slot()
    def followLatest(self):
        self._results.follow_latest()
        self._publish_result()


class CalibratedSession(MeasurementSession):
    frequencyBrowsed = Signal()
    buffer_type = RealtimeMeasurementBuffer

    def __init__(self, workspace, kind, diagram, title, panels):
        super().__init__(workspace, kind, diagram, title)
        self._calibration = CalibrationSelection()
        self._calibration_adapter = QuickCalibrationSelectionAdapter(
            owner=title,
            selection=lambda: self._calibration,
            requires_driver_mapping=self.requires_driver_mapping,
        )
        self._buffer = self.buffer_type(follow_arrivals=True)
        self._plot = QuickPlot(kind.value, self, panels)
        self._result = {"metrics": self.readout_metrics({}, ()), "frequencies": [], "current": 0.0,
                        "summary": "", "source": "", "columns": [], "rows": [], "browsing": False}
        self._result_timer = QTimer(self, singleShot=True, interval=QuickPlot.DRAW_INTERVAL_MS)
        self._result_timer.timeout.connect(self.flush_results)
        self._plot.adapter.previous_requested.connect(self.previous_frequency)
        self._plot.adapter.next_requested.connect(self.next_frequency)
        self._plot.adapter.follow_latest_requested.connect(self.followLatest)
        self._plot.adapter.frequency_selected.connect(self.selectFrequency)

    plot = Property(QObject, lambda self: self._plot, constant=True)

    def _connect_controller_signals(self, controller):
        super()._connect_controller_signals(controller)
        self._connect_signal(controller.signals.data_update, self._receive_point)
        self._connect_signal(controller.signals.result, self._receive_result)

    def _receive_point(self, data):
        if self._page_session.defer_launch_event(self._receive_point, data):
            return
        # 频点缓存与目标带都由共享结果持有：store 同时记录该点的压缩目标带。
        if isinstance(data, Mapping) and self.controller.state.kind is self.kind and self._buffer.store(data):
            self.workspace.coordinator.store_realtime_data(dict(data))
            if not self._result_timer.isActive():
                self._result_timer.start()

    def _receive_result(self, reference):
        if reference.kind is not self.kind:
            return
        if self._page_session.defer_launch_event(self._receive_result, reference):
            return
        value = reference.value
        if not isinstance(value, self.result_type):
            self._error_callback(f"{self._title}结果不是正式结果模型，无法显示")
            return
        series, frequencies = result_plot_series(value)
        self._apply_archived_bands(value)
        for frequency in frequencies:
            record = {"frequency": frequency, **series[str(frequency)]}
            self._buffer.store(record)
        self.flush_results()

    def _apply_archived_bands(self, result):
        """载入/完成的正式结果替换目标带来源；默认这类会话没有目标带。"""
        return None

    def clear_results(self):
        self.clear_resume()
        self._buffer.clear()
        self._plot.clear_plots()
        self.workspace.coordinator.clear_realtime_data()
        self.flush_results()

    def show_loaded_result(self, reference, *, filename):
        self.clear_results()
        self.clear_resume()
        self._receive_result(reference)
        self._log_callback(f"已加载{self._title}完整结果：{filename}")

    def _apply_resume_projection_to_view(self, projection) -> None:
        self._result_timer.stop()
        self._buffer.clear()
        self._plot.clear_plots()
        current_map = projection.to_detail_map()
        detail_rows = list(current_map.get("currentRows") or [])
        columns = [list(pair) for pair in self.result_columns()]
        labels_units = [f"{label} ({unit})" for _, label, unit in self.result_columns()]

        # 依据表格行直接构建曲线 sweep_data（主功放行与列一致；驱放映射按目标行生成）。
        sweep_data: dict[str, list[float]] = {}
        if projection.stage == "amplifier":
            keys = ["input_power_dut", "output_power_dut", "gain", "efficiency"]
            col_indices = [2, 3, 4, 5]
        else:
            keys = ["input_power_sg", "output_power_driver", "gain"]
            col_indices = [2, 3, 4]
        for key, idx in zip(keys, col_indices, strict=True):
            vals = []
            for row in detail_rows:
                try:
                    vals.append(float(row[idx]))
                except (ValueError, TypeError, IndexError):
                    continue
            sweep_data[key] = vals

        record = {
            "frequency": projection.next_start.frequency_ghz if projection.next_start else 0.0,
            "sweep_data": sweep_data,
        }
        self._plot.update_plot(record)

        all_rows = [list(row) for row in projection.rows]
        if projection.stage == "driver_mapping":
            target_rows = [row for row in all_rows if len(row) > 1 and str(row[1]).startswith("目标")]
            shown_rows = [
                [row[2], row[3], row[4]] for row in target_rows
            ] or [list(r) for r in projection.current_frequency_rows]
        else:
            shown_rows = [list(row) for row in detail_rows] or all_rows

        metrics = []
        last_row = detail_rows[-1] if detail_rows else None
        for idx, (key, label, unit) in enumerate(self.result_columns()):
            if projection.stage == "amplifier":
                col_pos = (2, 3, 4, 5, 6)[idx]
                val_text = last_row[col_pos] if last_row is not None and col_pos < len(last_row) else "—"
            else:
                col_pos = (2, 3, 4)[idx] if idx < 3 else None
                val_text = last_row[col_pos] if last_row is not None and col_pos is not None and col_pos < len(last_row) else "—"
            if key == "efficiency" and last_row is not None:
                val_text = last_row[5] if len(last_row) > 5 else val_text
            metrics.append({"label": label, "value": str(val_text), "unit": unit})

        freqs = sorted({
            float(row[0]) for row in all_rows if row and _is_float_text(row[0])
        })
        current_freq = record["frequency"] if record["frequency"] else (freqs[-1] if freqs else 0.0)
        self._result = {
            "frequencies": freqs,
            "current": current_freq,
            "metrics": metrics,
            "summary": f"{projection.progress_text}\n{projection.saved_position_text}\n{projection.next_position_text}\n{projection.interruption_text}",
            "source": f"未完成测量存档：{projection.stage_task_id}（{projection.calibration_summary}）",
            "columns": labels_units,
            "rows": shown_rows if projection.stage == "driver_mapping" else [list(r) for r in projection.rows],
            "browsing": False,
        }
        # 在 result 字典中同时附带完整恢复行，供逐项核对已保存的测量数据。
        self._result["resumeRows"] = all_rows
        self._result["resumeCurrentRows"] = [list(r) for r in detail_rows]
        self.workspace.rail.set_summary(
            self.kind.value,
            f"续测存档 {projection.summary.progress.committed_valid_points}/{projection.summary.progress.planned_points_total} 点",
        )
        self.resultChanged.emit()

    def close(self):
        self._result_timer.stop()
        super().close()

    def flush_results(self):
        self._result_timer.stop()
        current = self._buffer.current()
        frequencies = self._buffer.frequencies
        columns = self.result_columns()
        record = current or {}
        sweep = record.get("sweep_data")
        if not isinstance(sweep, Mapping):
            sweep = {}
        series = [sweep.get(key) for key, _, _ in columns]
        series = [values if isinstance(values, (list, tuple)) else () for values in series]
        rows = [
            [f"{value:.3f}" if isinstance(value, (float, int)) and isfinite(value) else "—" for value in row]
            for row in zip_longest(*series, fillvalue=None)
        ]
        metrics = self.readout_metrics(sweep, frequencies)
        self._plot.adapter.set_frequency_navigation(
            frequencies, self._buffer.current_index, self._buffer.user_browsing,
        )
        self._plot.set_target_bands(self._buffer.bands_for(record.get("frequency")))
        self._plot.update_plot_snapshot(lambda: {
            "frequency": record.get("frequency"),
            "frequency_records": self._buffer.data.values(),
        })
        self._plot.flush_pending()
        headline = frequency_headline(len(frequencies)) if frequencies else ""
        self.workspace.rail.set_summary(self.kind.value, headline)
        self._result = {
            "frequencies": frequencies, "current": record.get("frequency", 0.0),
            "metrics": metrics, "summary": headline, "source": "",
            "columns": [f"{label} ({unit})" for _, label, unit in columns],
            "rows": rows, "browsing": self._buffer.user_browsing,
        }
        self.resultChanged.emit()

    def readout_metrics(self, sweep, frequencies):
        return [
            {"label": label, "value": format_latest_number(sweep.get(key), 2 if key == "dc_power" else 1),
             "unit": unit}
            for key, label, unit in self.result_columns()
            if key != "input_power_dut"
        ]

    def previous_frequency(self):
        self._buffer.previous()
        self.flush_results()
        self.frequencyBrowsed.emit()

    def next_frequency(self):
        self._buffer.next()
        self.flush_results()
        self.frequencyBrowsed.emit()

    @Slot(float)
    def selectFrequency(self, frequency):
        index = self._buffer.index_of(frequency)
        if index is not None and self._buffer.select(index):
            self.flush_results()
            self.frequencyBrowsed.emit()

    @Slot()
    def followLatest(self):
        self._buffer.follow_latest()
        self.flush_results()

    def requires_driver_mapping(self):
        return False

    def start_block_reason(self):
        return self._terminal_block_reason or self._calibration_adapter.start_block_reason()

    def _request(self):
        return StartMeasurementRequest.from_session(
            self.kind, self.workspace.coordinator.measurement_session.resolve_measurement_session(),
            **self._calibration_adapter.request_fields(),
        )

    @property
    def cable_loss_selection(self):
        return self._calibration.cable_loss

    @property
    def driver_mapping_selection(self):
        return self._calibration.driver_mapping

    def show_loaded_cable_loss(self, *, path, filename, created_at, sha256, size_bytes):
        self._calibration = self._calibration.record(
            CABLE_LOSS_KEY, path=path, filename=filename, created_at=created_at,
            sha256=sha256, size_bytes=size_bytes,
        )
        self._report_selection(self._calibration.cable_loss)

    def show_loaded_driver_mapping(self, *, path, filename, created_at, sha256, size_bytes):
        self._calibration = self._calibration.record(
            DRIVER_MAPPING_KEY, path=path, filename=filename, created_at=created_at,
            sha256=sha256, size_bytes=size_bytes,
        )
        self._report_selection(self._calibration.driver_mapping)

    def _report_selection(self, selection):
        self._log_callback(f"已选择{self._title}的校准输入：{selection.filename}（{selection.created_at}）")
        self.loadToolTipChanged.emit()

    def load_tooltip_text(self):
        base = self._calibration_adapter.load_tooltip_text()
        return f"{base}\n也可在同一选择器选择完整结果与未完成任务（只读查看，不作为校准输入）"

    def reset(self):
        self._calibration = CalibrationSelection()
        super().reset()
        self.loadToolTipChanged.emit()


class DriverMappingSession(CalibratedSession):
    result_type = DriverPowerMappingMeasurementResult
    buffer_type = DriverMappingBuffer

    def __init__(self, workspace):
        super().__init__(workspace, MeasurementKind.DRIVER_MAPPING, "driver_mapping", "驱动映射",
                         DRIVER_MAPPING_PANELS)

    def _receive_result(self, reference):
        """正式 DTO 与存量页面结果走同一归一化，再按频点并入共享缓冲。"""
        if reference.kind is not self.kind:
            return
        if self._page_session.defer_launch_event(self._receive_result, reference):
            return
        normalized = driver_mapping_points(getattr(reference, "value", None))
        if normalized is None:
            self._error_callback(f"{self._title}结果不是正式结果模型，无法显示")
            return
        for point in normalized.points:
            record = self._buffer.merge_point(point)
            if record is not None:
                self._buffer.store(record)
        self.flush_results()
        if normalized.invalid:
            self._error_callback("驱动映射结果包含无效功率点，已跳过无效数据")

    def load(self):
        return self.workspace.openLoadSelector(self.key)

    def result_columns(self):
        return (("input_power_sg", "输入功率", "dBm"),
                ("output_power_driver", "输出功率", "dBm"), ("gain", "增益", "dB"))


class AmplifierSession(CalibratedSession):
    result_type = AmplifierMeasurementResult
    buffer_type = AmplifierResults

    def __init__(self, workspace):
        super().__init__(workspace, MeasurementKind.AMPLIFIER, "amplifier_test", "主功放测量", ALL_PANELS)
        self._recovery = RecoveryProgressWindow(
            self, parent_window=lambda: workspace.window, request_stop=self.stop,
            run_id_provider=lambda: workspace.controller.active_run_id,
        )

    def _connect_controller_signals(self, controller):
        self._recovery.clear()
        super()._connect_controller_signals(controller)
        recovery = getattr(controller.signals, "recovery_progress", None)
        if recovery is not None:
            self._connect_signal(recovery, self._on_recovery_progress)

    def _on_recovery_progress(self, event):
        if not self._closed and not self._page_session.defer_launch_event(self._on_recovery_progress, event):
            self._recovery.receive(event, self.controller.state)

    def _state_changed(self, state):
        self._recovery.sync_state(state)
        super()._state_changed(state)

    def reset(self):
        self._recovery.clear()
        super().reset()

    def close(self):
        self._recovery.close()
        super().close()

    def requires_driver_mapping(self):
        return self.workspace.coordinator.measurement_session.amplifier_driver_mode()

    def diagram(self, *, view_only=False):
        return "amplifier_test" if self.requires_driver_mapping() else "amplifier_test_no_driver"

    def load(self):
        return self.workspace.openLoadSelector(self.key)

    def _apply_archived_bands(self, result):
        """正式结果按频点整体替换目标带来源（本次载入，不与实时点混用）。"""
        self._buffer.replace_bands(
            (
                Frequency.from_document_key(row.frequency_ghz).ghz,
                row.small_signal_gain_db,
                row.compression_type,
            )
            for row in result.frequencies
        )

    def target_bands_for(self, frequency):
        """某个频点的压缩目标带：共享结果的只读视图，供对照用例读取。"""
        return self._buffer.bands_for(frequency)

    def result_columns(self):
        return (("input_power_dut", "输入功率", "dBm"), ("output_power_dut", "输出功率", "dBm"),
                ("gain", "增益", "dB"), ("efficiency", "效率", "%"), ("dc_power", "DC功耗", "W"))
