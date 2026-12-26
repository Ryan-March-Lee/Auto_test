"""Persistent workbench state for the independent QML window."""

import math
import weakref

import shiboken6
from PySide6.QtCore import QObject, Property, Signal, Slot

from ..measurement_state import MeasurementStatus
from ..measurement_stage import MEASUREMENT_STAGES
from ..stage_result_loading import (
    backfill_simulated_calibration,
    load_amplifier_cable_loss,
    load_amplifier_driver_mapping,
    load_cable_loss_result,
    load_driver_mapping_cable_loss,
)
from ..workspace_state import WorkspaceRunState, mode_text
from ..load_target_model import (
    LOAD_CATEGORIES,
    LOAD_CATEGORY_CALIBRATION,
    LOAD_CATEGORY_FORMAL_RESULT,
    LOAD_CATEGORY_LABELS,
    LOAD_CATEGORY_UNFINISHED,
    UNFINISHED_LOAD_KEY,
)
from .history_session import HistorySession
from .measurement_session import AmplifierSession, CableLossSession, DriverMappingSession
from .resume_session import ResumeSession
from .stage_result_picker_adapter import PickerAdapter
from .stage_rail_adapter import StageRailAdapter, stage_rail_theme
from .status_line_adapter import StatusAdapter
from .workspace_progress_adapter import ProgressAdapter
from .workspace_status_adapter import BadgeAdapter
from .wiring import Wiring


_RESULT_PICKERS = {
    "cable_loss": ("选择线损测量结果", "cable_loss_results_dir", load_cable_loss_result),
    "driver_cable_loss": ("选择驱动映射使用的线损测量结果", "cable_loss_results_dir",
                          load_driver_mapping_cable_loss),
    "amplifier_cable_loss": ("选择主功放使用的线损测量结果", "cable_loss_results_dir",
                             load_amplifier_cable_loss),
    "amplifier_driver_mapping": ("选择主功放使用的驱动映射结果", "driver_mapping_results_dir",
                                  load_amplifier_driver_mapping),
}


class Workspace(QObject):
    changed = Signal()
    stageChanged = Signal(int)
    calibrationChanged = Signal()

    def __init__(
        self,
        wizard,
        *,
        resume_discovery=None,
        resume_management=None,
        resume_safety_gate=None,
        current_config_provider=None,
        restart_run_id_factory=None,
    ):
        super().__init__(wizard)
        self.wizard = wizard
        self._window = None
        self.coordinator = wizard.coordinator
        self.controller = self.coordinator.controller
        self._stages = {stage.key: stage for stage in MEASUREMENT_STAGES}
        self._rail = StageRailAdapter(MEASUREMENT_STAGES, self)
        self._rail.set_stage_enabled("driver_mapping", False)
        self._rail.stage_selected.connect(self.navigate)
        self._rail_theme = stage_rail_theme()
        self._progress = ProgressAdapter(self)
        self._badge = BadgeAdapter(self, mode_text(None))
        self._status = StatusAdapter(self)
        self._run_state = WorkspaceRunState()
        self._stage_statuses = {}
        self._start_blocks = {}
        self._stage = ""
        self._wiring = Wiring(self)
        self.cable_loss_page = CableLossSession(self)
        self.driver_mapping_page = DriverMappingSession(self)
        self.amplifier_page = AmplifierSession(self)
        self._sessions = {session.key: session for session in (
            self.cable_loss_page, self.driver_mapping_page, self.amplifier_page,
        )}
        self._picker = PickerAdapter(self)
        self._picker.selected.connect(self._result_selected)
        self._picker.selection_cancelled.connect(self._result_cancelled)
        self._pending_result = None
        self._calibration_open = False

        # S3.3「未完成测量」：端口从显式关键字参数或 coordinator 注入取得；未注入时
        # 发现端口的替身返回空列表，绝不触碰文件、锁或仪器。
        coordinator_discovery = getattr(self.coordinator, "resume_discovery", None) or getattr(self.coordinator, "resume_discovery_port", None)
        coordinator_management = getattr(self.coordinator, "resume_management", None) or getattr(self.coordinator, "resume_management_port", None)
        coordinator_gate = getattr(self.coordinator, "resume_safety_gate", None) or getattr(self.coordinator, "resume_continue_gate", None)
        self._load_category = LOAD_CATEGORY_CALIBRATION
        self._resume_panel_open = False
        self._resume_session = ResumeSession(
            discovery=resume_discovery if resume_discovery is not None else coordinator_discovery,
            management=resume_management if resume_management is not None else coordinator_management,
            safety_gate=resume_safety_gate if resume_safety_gate is not None else coordinator_gate,
            parent=self,
            current_config_provider=current_config_provider,
            restart_run_id_factory=restart_run_id_factory,
            log=wizard.add_log_message,
        )
        for stage_session in self._sessions.values():
            stage_session._attach_shared_resume_session(self._resume_session)

        self._simulation_history_services = None
        self._history = HistorySession(
            self.coordinator.gui_data_service.results,
            reports=self.coordinator.gui_data_service.run_history,
            exports=self.coordinator.gui_data_service.export_requests, parent=self,
            can_open=lambda: (self._stage == "visualization" and not self._other_dialog_blocked()
                              and not self.controller.is_busy),
            log=wizard.add_log_message,
        )
        self.controller.signals.state_changed.connect(self._observe_state)
        self._wiring.changed.connect(self._history.actionsChanged.emit)
        self.calibrationChanged.connect(self._history.actionsChanged.emit)
        wizard.closeConfirmationChanged.connect(self._history.actionsChanged.emit)
        for session in self._sessions.values():
            session.bind_controller(self.controller)
        self.controller.signals.progress.connect(self._observe_progress)
        self.controller.signals.message.connect(wizard.add_log_message)
        self.controller.signals.rejected.connect(wizard.add_log_message)
        self.controller.signals.thread_finished.connect(self._thread_finished)
        self.controller.signals.result.connect(self._backfill_calibration)
        wizard.motionChanged.connect(self._sync_motion)
        wizard.pageChanged.connect(self._sync_page)
        wizard.sessionReset.connect(self.reset)
        wizard.test.runStatusChanged.connect(self._session_changed)

    @property
    def window(self):
        """当前独立窗口；只留弱引用，避免与 QML 根窗口互相持有形成引用环。

        QML 根窗口是 :class:`QQmlApplicationEngine` 的 ``rootObject``，引擎删除后
        它在 C++ 侧已经销毁。工作台若还握着这个 Python 包装对象的强引用，两者就
        构成只能由循环 GC 回收的环：下一次装配窗体的过程中被 GC 回收时，Qt 仍在
        使用已销毁的包装对象，表现为访问冲突或 ``Cannot create window: no screens
        available`` 后进程中止。这里只保存弱引用，窗口随引擎一并释放。
        """
        target = self._window
        if target is None:
            return None
        window = target()
        return window if window is not None and shiboken6.isValid(window) else None

    @window.setter
    def window(self, value):
        self._window = None if value is None else weakref.ref(value)

    rail = Property(QObject, lambda self: self._rail, constant=True)
    progress = Property(QObject, lambda self: self._progress, constant=True)
    badge = Property(QObject, lambda self: self._badge, constant=True)
    status = Property(QObject, lambda self: self._status, constant=True)
    railTheme = Property("QVariantMap", lambda self: self._rail_theme, constant=True)
    wiring = Property(QObject, lambda self: self._wiring, constant=True)
    picker = Property(QObject, lambda self: self._picker, constant=True)
    history = Property(QObject, lambda self: self._history, constant=True)
    session = Property(QObject, lambda self: self._sessions.get(self._stage), notify=changed)
    cableLossSession = Property(QObject, lambda self: self.cable_loss_page, constant=True)
    driverMappingSession = Property(QObject, lambda self: self.driver_mapping_page, constant=True)
    amplifierSession = Property(QObject, lambda self: self.amplifier_page, constant=True)
    calibrationOpen = Property(bool, lambda self: self._calibration_open, notify=calibrationChanged)
    resumeSession = Property(QObject, lambda self: self._resume_session, constant=True)
    resume = Property(QObject, lambda self: self._resume_session, constant=True)
    loadCategory = Property(str, lambda self: self._load_category, notify=calibrationChanged)
    resumePanelOpen = Property(bool, lambda self: self._resume_panel_open, notify=calibrationChanged)
    resumeStartupPromptVisible = Property(
        bool,
        lambda self: self._resume_session.startupPromptVisible,
        notify=changed,
    )
    loadCategories = Property(
        "QVariantList",
        lambda self: [
            {
                "key": key,
                "label": LOAD_CATEGORY_LABELS[key],
                "selected": self._load_category == key,
            }
            for key in LOAD_CATEGORIES
        ],
        notify=calibrationChanged,
    )

    @property
    def resume_session_obj(self):
        return self._resume_session

    @Slot(str)
    def chooseLoadCategory(self, category):
        """选择「加载数据」分类：校准输入 / 完整结果 / 未完成测量互斥。"""
        normalized = {
            UNFINISHED_LOAD_KEY: LOAD_CATEGORY_UNFINISHED,
            LOAD_CATEGORY_UNFINISHED: LOAD_CATEGORY_UNFINISHED,
            LOAD_CATEGORY_CALIBRATION: LOAD_CATEGORY_CALIBRATION,
            LOAD_CATEGORY_FORMAL_RESULT: LOAD_CATEGORY_FORMAL_RESULT,
        }.get(category)
        if normalized is None or self.dialog_blocked() or self.controller.is_busy:
            return False
        previous_category = self._load_category
        self._load_category = normalized
        self._resume_panel_open = normalized == LOAD_CATEGORY_UNFINISHED
        if self._resume_panel_open:
            # 只读刷新摘要列表，不自动加载明细、不触碰安全门或仪器。
            self._resume_session.refresh()
        elif normalized != previous_category:
            # 切回校准/完整结果分类时，清除页面的未完成加载标记，恢复「开始测试」。
            for stage_session in self._sessions.values():
                if stage_session.resumeLoaded:
                    stage_session.clear_resume()
        self.calibrationChanged.emit()
        self.changed.emit()
        return True

    def enter_unfinished_category(self, *, stage_key=None):
        del stage_key
        return bool(self.chooseLoadCategory(LOAD_CATEGORY_UNFINISHED))

    def route_load_category(self, category, *, stage_key=None):
        del stage_key
        return bool(self.chooseLoadCategory(category))

    @Slot()
    def closeUnfinishedCategory(self):
        self._resume_panel_open = False
        self.calibrationChanged.emit()

    @Slot(str)
    def loadUnfinishedTask(self, stage_task_id):
        """从当前页面显式加载一个未完成阶段任务（只读；不上电、不续测）。"""
        self._resume_session.loadTask(stage_task_id)

    def _route_resume_continue_finished(self, outcome_map):
        for stage_session in self._sessions.values():
            stage_session._on_resume_continue_finished(outcome_map)

    def _route_resume_loaded(self, detail_map):
        for stage_session in self._sessions.values():
            stage_session._on_resume_loaded_signal(detail_map)

    @property
    def closing(self):
        return self.wizard.shutdown_in_progress()

    def dialog_blocked(self):
        return self._other_dialog_blocked() or self._history.pickerOpen or bool(self._history.exportRevision)

    def _other_dialog_blocked(self):
        return (self.closing or self.wizard.closeConfirmationOpen or self._wiring.dialogOpen
                or self._pending_result is not None or self._calibration_open
                or self._resume_session.confirmDeleteOpen)

    def add_log_message(self, message):
        self.wizard.add_log_message(message)

    def _backfill_calibration(self, reference):
        backfill_simulated_calibration(self, reference)

    def choose_result(self, target):
        if self.dialog_blocked() or self.controller.is_busy:
            return
        title, directory_name, loader = _RESULT_PICKERS[target]
        self._pending_result = (self.coordinator.measurement_session.current_run_id(), self._stage, loader)
        self._history.actionsChanged.emit()
        directory = getattr(self.coordinator.measurement_session.current_result_paths(), directory_name)
        self._picker.open(title, directory)

    def open_calibration_choices(self):
        self._calibration_open = True
        self.calibrationChanged.emit()

    @Slot(str)
    def finishCalibration(self, target):
        if not self._calibration_open:
            return
        self._calibration_open = False
        self.calibrationChanged.emit()
        if target in ("amplifier_cable_loss", "amplifier_driver_mapping") and self._stage == "amplifier":
            self.choose_result(target)

    def _result_selected(self, path):
        pending, self._pending_result = self._pending_result, None
        self._history.actionsChanged.emit()
        if pending is None or self.closing or self.wizard.closeConfirmationOpen or self.controller.is_busy:
            return
        run_id, stage, loader = pending
        if (self.coordinator.measurement_session.current_run_id(), self._stage) == (run_id, stage):
            loader(self, path)

    def _result_cancelled(self):
        self._result_selected("")

    def invalidate_wiring(self):
        self._wiring.invalidate()
        self.finishCalibration("")
        for session in self._sessions.values():
            session.invalidate_wiring()

    def release_sessions(self):
        self._pending_result = None
        self._history.invalidate_export()
        if not self._history.close():
            raise RuntimeError("历史任务仍在运行，无法关闭窗口，请稍后重试")
        for session in self._sessions.values():
            session.close()
        self._resume_session.reset_loaded()

    def image_providers(self):
        return (self.wiring, self._history.plot, *(session.plot for session in self._sessions.values()))

    @Property(str, notify=changed)
    def stage(self):
        return self._stage

    @Property(bool, notify=changed)
    def active(self):
        return bool(self._stage)

    @Property(bool, notify=changed)
    def canAnimate(self):
        return self.wizard.motionEnabled and not self.controller.is_busy

    def bind_run(self):
        run_id = self.coordinator.measurement_session.current_run_id()
        if run_id != self._run_state.run_id():
            self.reset(run_id)
        driver_enabled = self.coordinator.measurement_session.amplifier_driver_mode()
        self._rail.set_stage_enabled("driver_mapping", driver_enabled)
        self._badge.set_text(mode_text(driver_enabled, simulation=self.coordinator.measurement_session.is_simulated_run_active()))
        self._session_changed()

    def set_session_mode(self, driver_enabled):
        """把本次配置会话的测试模式写进顶栏：徽标与阶段条一起更新。

        欢迎页一选完模式就同步徽标，因此配置页的顶栏也显示“无驱放测试/有驱放测试”，
        不再是“未选择”。
        已经提交的运行由 :meth:`bind_run` 写入冻结模式，这里只用于会话内的配置页。
        """
        enabled = True if driver_enabled else False
        self._rail.set_stage_enabled("driver_mapping", enabled)
        self._badge.set_text(mode_text(
            enabled, simulation=self.coordinator.measurement_session.is_simulated_run_active()))
        self.changed.emit()

    def stage_status(self, kind):
        return self._stage_statuses.get(kind, MeasurementStatus.IDLE)

    def stage_start_reason(self, kind, *, refresh=False):
        if refresh:
            self._session_changed()
        return self._start_blocks.get(kind.value)

    def _refresh_start_blocks(self):
        facade = self.coordinator.measurement_session
        run = facade.prepared_run
        blocks = {}
        if facade.measurement_session_ready() and run is not None:
            try:
                # 一次 manifest 读取同时给出各阶段状态与开始门禁：不为每个阶段重复读文件。
                report = facade.stage_report(self._sessions)
                changes = self._run_state.restore_statuses(dict(report.statuses))
                for key, state in changes.items():
                    self._rail.set_state(key, state)
                blocks = dict(report.block_reasons)
            except (OSError, ValueError) as error:
                blocks = dict.fromkeys(self._sessions, f"无法确认测量阶段状态：{error}")
        self._start_blocks = blocks

    def refresh_run_stage_statuses(self):
        """导入结果后立即同步阶段条、开始门禁与控制按钮。"""
        self._session_changed()

    def reset(self, run_id=None):
        self._pending_result = None
        self._history.cancel()
        self._history.invalidate_export()
        if self.coordinator.measurement_session.is_simulated_run_active():
            if self._simulation_history_services is None:
                factory = self.wizard.simulation_history_service_factory
                if not callable(factory):
                    raise RuntimeError("Quick 工作台必须显式注入仿真历史服务工厂")
                self._simulation_history_services = factory()
            self._history.use_services(self._simulation_history_services)
        else:
            self._history.use_services(self.coordinator.gui_data_service)
        self._stage_statuses.clear()
        self._start_blocks.clear()
        self.invalidate_wiring()
        for session in self._sessions.values():
            session.reset()
        for key, state in self._run_state.reset_run(run_id).items():
            self._rail.set_state(key, state)
        for key in self._stages:
            self._rail.set_summary(key, "")
        self._progress.set_active(False)
        self._status.clear_log()
        self._history.actionsChanged.emit()
        self._resume_session.reset_loaded()
        self._resume_panel_open = False
        self._load_category = LOAD_CATEGORY_CALIBRATION

    def _observe_state(self, state):
        if self._run_state.run_id() is not None:
            if state.kind is not None:
                self._stage_statuses[state.kind] = state.status
            for key, stage_state in self._run_state.observe(state).items():
                self._rail.set_state(key, stage_state)
        self._progress.set_active(state.is_active)
        self._history.actionsChanged.emit()
        for session in self._sessions.values():
            session.consoleChanged.emit()
            session.update_activity(state.kind is session.kind and state.is_active)
        self.changed.emit()

    def _observe_progress(self, value):
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
            self._progress.set_value(value)

    def _thread_finished(self):
        if not self.closing:
            self.coordinator.measurement_session.release_port_after_measurement()
            self._session_changed()
        else:
            self.refresh_controls()
        self._history.actionsChanged.emit()
        self.changed.emit()

    def _session_changed(self):
        self._refresh_start_blocks()
        self.refresh_controls()
        for session in self._sessions.values():
            session.consoleChanged.emit()

    def refresh_controls(self):
        for session in self._sessions.values():
            session.refresh_controls()

    def _sync_motion(self):
        self._rail.set_animations_enabled(self.wizard.motionEnabled)
        self.changed.emit()

    def _sync_page(self):
        previous = self._stages.get(self._stage)
        current = self._stages.get(self.wizard.page)
        self._stage = current.key if current else ""
        if self._stage != "visualization":
            self._history.cancel()
            self._history.invalidate_export()
        elif previous != current:
            self._history.refresh_report()
        self._history.actionsChanged.emit()
        self._rail.set_host_visible(self.active)
        self._rail.set_animations_enabled(self.canAnimate)
        self._rail.set_current(self._stage or None)
        direction = 0
        if previous and current and previous != current and self.canAnimate:
            direction = 1 if current.order > previous.order else -1
        self.changed.emit()
        self.stageChanged.emit(direction)
        self._rail.set_animations_enabled(self.wizard.motionEnabled)

    @Slot(str)
    def navigate(self, key):
        if not self.active or key not in self._stages or not self._rail.item(key).available:
            return
        if not self.dialog_blocked():
            self.wizard.show_page(key)

    @Slot()
    def returnToConfiguration(self):
        if not self.active or self.dialog_blocked():
            return
        if self.controller.is_busy:
            self.wizard.add_log_message("测量正在运行；请先结束或停止测量，再返回配置")
            return
        self.wizard.returnToConfiguration()
