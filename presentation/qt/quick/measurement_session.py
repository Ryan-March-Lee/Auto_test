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
    DRIVER_UNUSED_DETAIL,
    CalibrationSelection,
)
from ..connection_diagram_model import cable_loss_path2_diagram_type
from ..controller_binding import PageControllerBindingMixin
from ..history_view_model import result_plot_series
from ..measurement_console_model import (
    CheckState,
    ConsoleCheck,
    archive_check,
    run_session_check,
    run_started_text,
    wiring_check,
)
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
    consoleChanged = Signal()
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
            self._reset_resume_feedback(current_sid, status=message, error=message)
            self._log_callback(message)
            # 确认仅在未进入测量尝试时保留（与本次传入值一致）；若发起方已因消费复位，此处不强制回写。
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

    def show_resume_projection(self, projection) -> None:
        """把只读投影显示到结果曲线/表格与主按钮（不启动测量）。"""
        if projection is None or projection.stage != self.key:
            self.clear_resume()
            return
        self._resume_projection = projection
        self._resume_session = self.resume_session_obj
        self._page_session.attach_resume_task(projection.stage_task_id)
        self._apply_resume_projection_to_view(projection)
        self._bump_resume_load_epoch()
        self.resumeConfirmationsReset.emit()
        self.refresh_controls()
        self.resultChanged.emit()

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

    def choose_load_category(self, category: str) -> bool:
        """「加载数据」入口的分类路由：校准/完整结果走原文件选择，未完成测量进入管理列表。

        三者互斥：未完成分类不会修改校准候选或正式结果来源；校准/正式结果分类也不会
        混入未完成阶段任务。
        """
        if self.dialog_blocked_for_resume():
            return False
        return self.workspace.route_load_category(category, stage_key=self.key)

    def dialog_blocked_for_resume(self) -> bool:
        return bool(
            self._closed
            or self.workspace.dialog_blocked()
            or bool(getattr(self.controller, "is_busy", False))
        )

    def load_tooltip_text(self):
        return "加载数据分类：校准输入 / 完整结果 / 未完成测量（三类互斥，未完成阶段任务只读浏览）"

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

    def input_checks(self):
        return ()

    def update_activity(self, active):
        result = getattr(self, "_result", None)
        if result is None or result.get("active") == active:
            return
        self._result = {**result, "active": active}
        self.resultChanged.emit()

    @Property("QVariantMap", notify=consoleChanged)
    def console(self):
        coordinator = self.workspace.coordinator
        run_id = coordinator.measurement_session.current_run_id()
        directory = self._archival_directory(run_id)
        archive_configured = self._archival_location_provider is not None
        ready = coordinator.measurement_session.measurement_session_ready()
        checks = (
            ConsoleCheck(
                "执行会话",
                CheckState.READY if ready else CheckState.WAITING,
                run_session_check(run_id).detail if ready else coordinator.measurement_session.run_status_text(),
            ),
            *self.input_checks(), wiring_check(),
            archive_check(directory, configured=archive_configured),
        )
        return {"runId": run_id or "", "started": run_started_text(run_id) or "",
                "directory": directory or "", "archiveConfigured": archive_configured,
                "checks": [
                    {"label": item.label, "state": item.state.value, "detail": item.detail} for item in checks
                ]}

    def _connect_controller_signals(self, controller):
        signals = controller.signals
        self._connect_archival_signals(controller)
        self._connect_signal(signals.state_changed, self._state_changed)
        self._connect_signal(signals.error, self._on_error)
        self._connect_signal(signals.stopped, self._on_stopped)
        self._connect_signal(signals.finished, self._on_finished)
        self.refresh_controls()

    def _act(self, action):
        if action == "unfinished" and not self._closed:
            self.open_unfinished_measurements()
            return
        if self._closed or self.workspace.stage != self.kind.value or self.workspace.dialog_blocked():
            return
        if action == "start" and not self.controller.is_busy and not self._start_pending and not self._submitting:
            self.start()
        elif action == "stop" and self._controls.canStop:
            self.stop()
        elif action == "load" and self._controls.canLoad:
            self.load()
        elif action == "unfinished":
            self.open_unfinished_measurements()
        elif action == "restart" and self._page_session.resume_loaded:
            self.restart_loaded_resume_task()
        elif action == "diagram":
            self.workspace.wiring.open(self.diagram(view_only=True), f"{self._title}连接图")

    def open_unfinished_measurements(self) -> bool:
        """打开「未完成测量」分类（只读浏览；不自动加载/续测）。"""
        if not self.workspace.enter_unfinished_category(stage_key=self.key):
            return False
        self.refresh_controls()
        return True

    def load_unfinished_resume(self, stage_task_id: str) -> bool:
        return self.load_resume_task(stage_task_id)

    @Slot()
    @Slot("QVariantMap")
    @Slot("QVariantMap", str)
    def continue_resume_measurement(self, confirmations=None, config_action=None):
        """显式进入 S3.2 安全门：不直接调用 ``controller``/仪器或管理 ``continue_task``。

        调用前严格校验「本页展示任务 == 本页加载标记 == 共享 VM 投影」三者身份一致；
        不一致时失败关闭（不进入安全门），绝不用本页旧确认去续测另一个任务。
        """
        session = self.resume_session_obj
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
            self.resumeConfirmationsReset.emit()
            self._log_callback(message)
            self.resultChanged.emit()
            self.refresh_controls()
            return None

        # 复用共享会话统一入口执行并发出一次 continueFinished（带本页 originKey），
        # 本页 _on_resume_continue_finished 负责处理自身投影与提示。
        outcome = session.continueFromMeasurementPage(
            current_sid,
            confirmations=confirmations or {},
            config_action=config_action,
            origin_key=self._continue_origin_key,
        )
        if self._resume_signal_source is not session:
            # 兜底：若信号未连接（异常装配），手动分发给本页一次。
            self._on_resume_continue_finished(session._outcome_map(outcome, target_sid=current_sid, origin_key=self._continue_origin_key))
        self.resultChanged.emit()
        self.refresh_controls()
        return outcome

    @Slot()
    def restart_loaded_resume_task(self):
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

    def _route_load_if_unfinished(self) -> bool:
        """当前「加载数据」分类为「未完成测量」时只进入该管理列表，不开校准文件框。"""
        category = getattr(self.workspace, "loadCategory", None)
        if category == "unfinished":
            self.open_unfinished_measurements()
            return True
        return False

    def _request(self):
        return StartMeasurementRequest.from_session(
            self.kind, self.workspace.coordinator.measurement_session.resolve_measurement_session(),
        )

    def start_block_reason(self):
        return None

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
        if self._page_session.resume_loaded:
            # 已加载未完成阶段任务：「继续测量」只进入 S3.2 显式继续安全门契约。
            return self.continue_resume_measurement()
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
        self._controls.publish(
            **self._session_adapter.controls(
                start_enabled=(
                    available.is_enabled(MeasurementAction.START)
                    if resume_loaded
                    else (
                        coordinator.measurement_session_ready()
                        and not self.workspace.stage_start_reason(self.kind)
                        and available.is_enabled(MeasurementAction.START)
                    )
                ),
                stop_enabled=available.is_enabled(MeasurementAction.STOP),
                ready=controller is not None,
                busy=bool(getattr(controller, "is_busy", False))
                if controller is not None
                else False,
                status=status,
            ),
            start_text=(
                CONTINUE_BUTTON_TEXT if resume_loaded else self._controls.startText
            ),
            restart_enabled=bool(resume_loaded and not getattr(controller, "is_busy", False)),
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
        if self._route_load_if_unfinished():
            return False
        self.workspace.choose_result("cable_loss")
        return None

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
            v1 = p1_map.get(freq, p2_map.get(freq, 0.0))
            v2 = p2_map.get(freq, p1_map.get(freq, 0.0))
            losses_map = {
                panel_keys[index]: (v1 if index == 0 else (v2 if index == 1 else 0.0))
                for index in range(len(panel_keys))
            }
            points_map[float(freq)] = losses_map
            last_by_path["path1"] = v1
            last_by_path["path2"] = v2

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
            "active": (self.workspace.controller.state.kind is self.kind
                       and self.workspace.controller.state.is_active),
            "summary": snapshot.summary,
            "source": snapshot.source,
            "columns": [], "rows": [], "browsing": snapshot.browsing,
            "metrics": [
                {"label": label, "value": f"{current.losses[index]:.3f} dB"
                 if current and index in current.losses else "—"}
                for index, label in enumerate(CABLE_LABELS, 1)
            ],
            "overview": [
                {
                    "label": label,
                    "value": " / ".join(
                        f"{value:.3f}" if value is not None else "—"
                        for value in (stats.maximum, stats.minimum, stats.average)
                    ),
                    "maximum": f"{stats.maximum:.3f}" if stats.maximum is not None else "—",
                    "minimum": f"{stats.minimum:.3f}" if stats.minimum is not None else "—",
                    "average": f"{stats.average:.3f}" if stats.average is not None else "—",
                }
                for label, stats in zip(CABLE_LABELS, snapshot.stats, strict=True)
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
        self._result = {"overview": [], "metrics": self.readout_metrics({}, ()), "frequencies": [], "current": 0.0,
                        "active": False,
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
            "active": False,
            "metrics": metrics,
            "overview": [],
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
            "active": (self.workspace.controller.state.kind is self.kind
                       and self.workspace.controller.state.is_active),
            "metrics": metrics, "overview": [], "summary": headline, "source": "",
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

    def input_checks(self):
        return self._calibration_adapter.input_checks()

    def start_block_reason(self):
        return self._calibration_adapter.start_block_reason()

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
        self.consoleChanged.emit()
        self.loadToolTipChanged.emit()

    def load_tooltip_text(self):
        base = self._calibration_adapter.load_tooltip_text()
        return f"{base}\n也可选择「未完成测量」分类（只读查看，不作为校准输入）"

    def reset(self):
        self._calibration = CalibrationSelection()
        super().reset()
        self.consoleChanged.emit()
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
        if self._route_load_if_unfinished():
            return False
        self.workspace.choose_result("driver_cable_loss")
        return None

    def result_columns(self):
        return (("input_power_sg", "输入功率", "dBm"),
                ("output_power_driver", "输出功率", "dBm"), ("gain", "增益", "dB"))

    def readout_metrics(self, sweep, frequencies):
        points = max((len(values) for key in ("input_power_sg", "output_power_driver")
                      if isinstance(values := sweep.get(key), (list, tuple))), default=0)
        return [
            *super().readout_metrics(sweep, frequencies)[:2],
            {"label": "扫频点", "value": str(points) if points else "—", "unit": "点"},
            {"label": "已测频点", "value": str(len(frequencies)) if frequencies else "—", "unit": "个"},
        ]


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

    def input_checks(self):
        return self._calibration_adapter.input_checks(
            driver_row_when_unused=DRIVER_UNUSED_DETAIL
        )

    def diagram(self, *, view_only=False):
        return "amplifier_test" if self.requires_driver_mapping() else "amplifier_test_no_driver"

    def load(self):
        if self._route_load_if_unfinished():
            return False
        if self.requires_driver_mapping():
            self.workspace.open_calibration_choices()
        else:
            self.workspace.choose_result("amplifier_cable_loss")
        return None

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
