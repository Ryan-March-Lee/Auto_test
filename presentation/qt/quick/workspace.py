"""Persistent workbench state for the independent QML window."""

import math
import weakref
from collections.abc import Mapping

import shiboken6
from PySide6.QtCore import QObject, Property, Signal, Slot

from ..measurement_state import MeasurementStatus
from ..measurement_stage import MEASUREMENT_STAGES
from ..stage_result_loading import (
    backfill_simulated_calibration,
    load_amplifier_cable_loss,
    load_amplifier_driver_mapping,
    load_amplifier_result,
    load_cable_loss_result,
    load_driver_mapping_cable_loss,
    load_driver_mapping_result,
)
from ..workspace_state import WorkspaceRunState, mode_text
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
    "driver_mapping": ("选择驱动映射测量结果", "driver_mapping_results_dir",
                       load_driver_mapping_result),
    "amplifier": ("选择主功放测量结果", "amplifier_results_dir", load_amplifier_result),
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
        self._picker.optionSelected.connect(self._selector_option_selected)
        self._picker.unfinishedSelected.connect(self._selector_unfinished_selected)
        self._pending_result = None
        # 选择器打开时固定本阶段的选项 key 与上下文；迟到/伪造/跨阶段 key 绝不触发加载。
        self._selector_context = None
        self._selector_keys = frozenset()
        # 打开选择器时列出的当前阶段未完成任务 stage_task_id 白名单（只读刷新结果），
        # 与 selector context 同生命周期清理；未列出的同阶段/伪造/迟到 sid 一律拒绝。
        self._selector_unfinished = frozenset()
        self._load_generation = 0
        self._calibration_open = False

        # S3.3「未完成测量」：端口从显式关键字参数或 coordinator 注入取得；未注入时
        # 发现端口的替身返回空列表，绝不触碰文件、锁或仪器。工作台同时显式绑定当前
        # 正式/Mock 模式：模式切换或绑定失败时清除跨模式列表/目标/确认并拒绝操作。
        self._simulation_history_services = None
        self._explicit_resume_ports = (
            resume_discovery,
            resume_management,
            resume_safety_gate,
        )
        self._resume_mode = ""
        self._resume_binding_ok = False
        initial_mode, initial_ports, initial_error = self._initial_resume_binding()
        self._resume_session = ResumeSession(
            discovery=initial_ports[0] if initial_ports is not None else None,
            management=initial_ports[1] if initial_ports is not None else None,
            safety_gate=initial_ports[2] if initial_ports is not None else None,
            parent=self,
            current_config_provider=current_config_provider,
            restart_run_id_factory=restart_run_id_factory,
            log=wizard.add_log_message,
            mode=initial_mode,
            explicit_binding=True,
            binding_error=initial_error,
            mode_provider=self._current_resume_mode,
        )
        self._resume_mode = initial_mode if initial_mode in ("formal", "mock") else ""
        self._resume_binding_ok = bool(
            initial_ports is not None
            and not initial_error
            and not self._resume_session.bindingError
        )
        for stage_session in self._sessions.values():
            stage_session._attach_shared_resume_session(self._resume_session)

        self._history = HistorySession(
            self.coordinator.gui_data_service.results,
            reports=self.coordinator.gui_data_service.run_history,
            exports=self.coordinator.gui_data_service.export_requests, parent=self,
            can_open=lambda: (self._stage == "visualization" and not self._other_dialog_blocked()
                              and not self.controller.is_busy),
            log=wizard.add_log_message,
        )
        if initial_mode == "mock" and self._history_service_ready(
            self._simulation_history_services
        ):
            self._history.use_services(self._simulation_history_services)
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
        self._terminal_settlement_handled = False
        add_terminal_observer = getattr(
            self.coordinator, "add_terminal_settlement_observer", None
        )
        if callable(add_terminal_observer):
            add_terminal_observer(self._on_terminal_settlement)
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
    resumeStartupPromptVisible = Property(
        bool,
        lambda self: self._resume_session.startupPromptVisible,
        notify=changed,
    )

    @property
    def resume_session_obj(self):
        return self._resume_session

    def _load_selector_options(self, stage):
        rows = [
            {"key": stage, "label": "完整结果", "purpose": "complete_result"},
        ]
        if stage == "driver_mapping":
            rows.append({
                "key": "driver_cable_loss",
                "label": "校准输入：线损测量结果",
                "purpose": "calibration",
            })
        elif stage == "amplifier":
            rows.append({
                "key": "amplifier_cable_loss",
                "label": "校准输入：线损测量结果",
                "purpose": "calibration",
            })
            session = self._sessions.get("amplifier")
            if session is not None and session.requires_driver_mapping():
                rows.append({
                    "key": "amplifier_driver_mapping",
                    "label": "校准输入：驱动映射测量结果",
                    "purpose": "calibration",
                })
        return rows

    def _selector_context_valid(self, context):
        if context is None:
            return False
        run_id, stage, mode, generation = context
        return bool(
            not self.dialog_blocked()
            and not self.controller.is_busy
            and self._load_generation == generation
            and self._stage == stage
            and self.coordinator.measurement_session.current_run_id() == run_id
            and self._current_resume_mode() == mode
        )

    @Slot(str)
    def openLoadSelector(self, stage_key=""):
        """打开同一「加载数据」选择器：完整结果、校准输入与未完成任务共用。"""
        stage = stage_key or self._stage
        session = self._sessions.get(stage)
        if session is None or self.dialog_blocked() or self.controller.is_busy:
            return False
        mode = self._current_resume_mode()
        if mode not in ("formal", "mock") or not self._resume_binding_ok:
            self.add_log_message("无法确认当前工作模式或续测服务，已拒绝打开加载选择")
            return False
        # 只读刷新未完成任务摘要；不自动加载明细、不取锁、不触碰仪器。
        self._resume_session.refresh()
        options = self._load_selector_options(stage)
        unfinished = []
        for item in self._resume_session.items:
            if isinstance(item, Mapping) and str(item.get("stage") or "") == stage:
                unfinished.append(dict(item))
        # 本次只读刷新后的当前阶段列表即唯一选择依据：保存 sid 白名单，
        # 未列出的同阶段 sid、伪造或迟到 sid 在 loadUnfinishedTask 中直接拒绝。
        listed = frozenset(
            str(item.get("stageTaskId") or "")
            for item in unfinished
            if str(item.get("stageTaskId") or "")
        )
        context = (
            self.coordinator.measurement_session.current_run_id(),
            stage,
            mode,
            self._load_generation,
        )
        self._selector_context = context
        self._selector_keys = frozenset(str(row.get("key") or "") for row in options)
        self._selector_unfinished = listed
        self._picker.open_load_selector(f"加载数据 · {session.title}", options, unfinished)
        return True

    def _selector_option_selected(self, key):
        context, self._selector_context, keys = (
            self._selector_context,
            None,
            self._selector_keys,
        )
        self._selector_keys = frozenset()
        self._selector_unfinished = frozenset()
        if not self._selector_context_valid(context):
            return
        normalized = str(key or "")
        # key 必须属于本次打开上下文为该阶段构造的 options，且不能是无效用途；
        # 不能借全局 _RESULT_PICKERS 放行跨阶段或伪造 key。
        if not normalized or normalized not in keys or normalized not in _RESULT_PICKERS:
            self.add_log_message("所选加载项不属于当前阶段加载选择器，已拒绝")
            return
        self.choose_result(normalized)

    def _selector_unfinished_selected(self, stage_task_id):
        """把已由选择器确认的未完成任务交给公共只读加载槽。"""
        context, listed = self._selector_context, self._selector_unfinished
        if not self._selector_context_valid(context):
            self._selector_context = None
            self._selector_keys = frozenset()
            self._selector_unfinished = frozenset()
            return
        sid = str(stage_task_id or "")
        if sid not in listed:
            self._selector_context = None
            self._selector_keys = frozenset()
            self._selector_unfinished = frozenset()
            self.add_log_message("所选未完成任务不在本次选择器列出的当前阶段任务中，已拒绝加载")
            return
        self.loadUnfinishedTask(stage_task_id)

    @Slot(str)
    def loadUnfinishedTask(self, stage_task_id):
        """从统一选择器显式加载一个未完成阶段任务（只读；不上电、不续测）。

        公共槽只接受由 ``openLoadSelector`` 为本阶段构造且仍有效的上下文：
        模式/运行/阶段/加载代次任一变化、选择器迟到回调或控制器忙碌时拒绝，且
        ``stage_task_id`` 必须是打开选择器时列出的当前阶段未完成任务（白名单），
        绝不替换共享投影、不改页面显示或触发安全门。
        """
        context, self._selector_context = self._selector_context, None
        listed, self._selector_unfinished = self._selector_unfinished, frozenset()
        self._selector_keys = frozenset()
        if not self._selector_context_valid(context):
            self.add_log_message("当前加载选项上下文已失效，已拒绝加载未完成任务")
            return
        sid = str(stage_task_id or "")
        if not sid or sid.split(":")[-1] != context[1]:
            self.add_log_message("所选未完成任务不属于当前测量阶段，已拒绝加载")
            return
        if sid not in listed:
            self.add_log_message("所选未完成任务不在本次选择器列出的当前阶段任务中，已拒绝加载")
            return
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
        if target not in _RESULT_PICKERS or self.dialog_blocked() or self.controller.is_busy:
            return
        title, directory_name, loader = _RESULT_PICKERS[target]
        pending = (
            self.coordinator.measurement_session.current_run_id(),
            self._stage,
            loader,
            self._current_resume_mode(),
            self._load_generation,
        )
        self._pending_result = pending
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
        if not path:
            if pending is not None:
                self.add_log_message("已取消选择加载目标")
            return
        if pending is None or self.closing or self.wizard.closeConfirmationOpen or self.controller.is_busy:
            return
        run_id, stage, loader, mode, generation = pending
        current = (
            self.coordinator.measurement_session.current_run_id(),
            self._stage,
            self._current_resume_mode(),
        )
        if current == (run_id, stage, mode) and generation == self._load_generation:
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

    def _current_resume_mode(self):
        """解析当前工作模式：仅接受显式布尔 True/False，其余一律视为未知。"""
        facade = getattr(self.coordinator, "measurement_session", None)
        active_fn = getattr(facade, "is_simulated_run_active", None)
        if not callable(active_fn):
            return None
        try:
            active = active_fn()
        except (AttributeError, TypeError, ValueError, RuntimeError):
            return None
        if active is True:
            return "mock"
        if active is False:
            return "formal"
        return None

    def _formal_resume_services(self):
        services = []
        gui_service = getattr(self.coordinator, "gui_data_service", None)
        for candidate in (
            getattr(gui_service, "resume_services", None),
            getattr(self.coordinator, "resume_services", None),
        ):
            if candidate is not None and all(candidate is not item for item in services):
                services.append(candidate)
        return services

    @staticmethod
    def _resume_ports_from_service(service, expected_mode):
        label = "Mock" if expected_mode == "mock" else "正式"
        if service is None:
            return None, f"{label}续测服务缺失，已拒绝未完成测量操作"
        resume_services = getattr(service, "resume_services", None)
        if resume_services is None and any(
            hasattr(service, name)
            for name in ("discovery", "management", "safety_gate")
        ):
            # 正式组合根直接挂载 ProductionResumeServices；Mock 工厂返回的
            # GuiDataService 则把同一服务集合放在 ``resume_services`` 属性下。
            resume_services = service
        if resume_services is None:
            return None, f"{label}续测服务缺失，已拒绝未完成测量操作"
        actual_mode = getattr(resume_services, "mode", None)
        if actual_mode not in ("formal", "mock"):
            return None, f"续测服务模式未知（{actual_mode!r}），已拒绝未完成测量操作"
        if actual_mode != expected_mode:
            return None, (
                f"续测服务模式 {actual_mode!r} 与当前工作模式 {expected_mode!r} 不一致，"
                "已拒绝未完成测量操作"
            )
        return (
            getattr(resume_services, "discovery", None),
            getattr(resume_services, "management", None),
            getattr(resume_services, "safety_gate", None),
        ), ""

    def _resolve_formal_resume_ports(self):
        for service in self._formal_resume_services():
            _ports, error = self._resume_ports_from_service(service, "formal")
            if error:
                return None, error

        def pick(index, names):
            explicit = self._explicit_resume_ports[index]
            if explicit is not None:
                return explicit
            for name in names:
                value = getattr(self.coordinator, name, None)
                if value is not None:
                    return value
            return None

        discovery = pick(0, ("resume_discovery", "resume_discovery_port"))
        management = pick(1, ("resume_management", "resume_management_port"))
        safety_gate = pick(2, ("resume_safety_gate", "resume_continue_gate"))
        if discovery is None or management is None or safety_gate is None:
            services = self._formal_resume_services()
            if services:
                service = services[0]
                if discovery is None:
                    discovery = getattr(service, "discovery", None)
                if management is None:
                    management = getattr(service, "management", None)
                if safety_gate is None:
                    safety_gate = getattr(service, "safety_gate", None)
        return (discovery, management, safety_gate), ""

    @staticmethod
    def _history_service_ready(service):
        return service is not None and all(
            getattr(service, name, None) is not None
            for name in ("results", "run_history", "export_requests")
        )

    def _build_simulation_history_service(self):
        if self._simulation_history_services is not None:
            return self._simulation_history_services, ""
        factory = getattr(self.wizard, "simulation_history_service_factory", None)
        if not callable(factory):
            return None, "Quick 工作台必须显式注入仿真历史服务工厂，已拒绝未完成测量操作"
        try:
            service = factory()
        except (AttributeError, OSError, TypeError, ValueError, RuntimeError) as error:
            return None, f"仿真历史服务创建失败：{error}；已拒绝未完成测量操作"
        if service is None:
            return None, "仿真历史服务缺失，已拒绝未完成测量操作"
        self._simulation_history_services = service
        return service, ""

    def _resolve_resume_binding(self, mode):
        if mode == "formal":
            return self._resolve_formal_resume_ports()
        if mode == "mock":
            service, error = self._build_simulation_history_service()
            if service is None:
                return None, error
            return self._resume_ports_from_service(service, "mock")
        return None, "无法确认当前工作模式（正式/Mock），已拒绝未完成测量操作"

    def _initial_resume_binding(self):
        mode = self._current_resume_mode()
        ports, error = self._resolve_resume_binding(mode)
        return mode, ports, error

    def _bind_resume_mode(self, mode):
        normalized = mode if mode in ("formal", "mock") else ""
        ports, error = self._resolve_resume_binding(normalized or None)
        if not error and ports is None:
            error = "续测服务缺失，已拒绝未完成测量操作"
        if (
            not error
            and normalized == self._resume_mode
            and self._resume_binding_ok
            and not self._resume_session.bindingError
        ):
            return True
        ok = self._resume_session.bind_mode(
            normalized or None,
            discovery=None if error else ports[0],
            management=None if error else ports[1],
            safety_gate=None if error else ports[2],
            binding_error=error,
        )
        self._resume_mode = normalized
        self._resume_binding_ok = bool(ok)
        return bool(ok)

    def bind_run(self):
        run_id = self.coordinator.measurement_session.current_run_id()
        mode = self._current_resume_mode()
        mode_key = mode if mode in ("formal", "mock") else ""
        page = self.cable_loss_page
        same_run = (
            run_id == self._run_state.run_id()
            and mode_key == self._resume_mode
        )
        block_reason = page._terminal_block_reason
        block_run_id = getattr(page, "_terminal_block_run_id", None)
        block_mode = getattr(page, "_terminal_block_mode", None)
        preserved_block = bool(
            block_reason
            and (
                same_run
                or (
                    block_run_id is not None
                    and block_run_id == run_id
                    and (block_mode is None or not mode_key or block_mode == mode_key)
                )
            )
        )
        if not same_run or not self._resume_binding_ok:
            self.reset(run_id)
        if preserved_block:
            page.show_terminal_settlement_block(
                block_reason, run_id=block_run_id, mode=block_mode
            )
        driver_enabled = self.coordinator.measurement_session.amplifier_driver_mode()
        self._rail.set_stage_enabled("driver_mapping", driver_enabled)
        self._badge.set_text(mode_text(driver_enabled, simulation=mode == "mock"))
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
            enabled, simulation=self._current_resume_mode() == "mock"))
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
        mode = self._current_resume_mode()
        if mode == "mock":
            service, _error = self._build_simulation_history_service()
            if self._history_service_ready(service):
                self._history.use_services(service)
        elif mode == "formal":
            self._history.use_services(self.coordinator.gui_data_service)
        self._bind_resume_mode(mode)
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
        self._pending_result = None
        self._selector_context = None
        self._selector_keys = frozenset()
        self._selector_unfinished = frozenset()
        self._load_generation += 1
        self._picker.closeSelector()

    def _observe_state(self, state):
        if self._run_state.run_id() is not None:
            if state.kind is not None:
                self._stage_statuses[state.kind] = state.status
            for key, stage_state in self._run_state.observe(state).items():
                self._rail.set_state(key, stage_state)
        self._progress.set_active(state.is_active)
        self._history.actionsChanged.emit()
        self.changed.emit()

    def _observe_progress(self, value):
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
            self._progress.set_value(value)

    def _thread_finished(self):
        handled = self._terminal_settlement_handled
        self._terminal_settlement_handled = False
        if not self.closing:
            if not handled:
                self.coordinator.measurement_session.release_port_after_measurement()
            self._session_changed()
        else:
            self.refresh_controls()
        self._history.actionsChanged.emit()
        self.changed.emit()

    def _clear_terminal_block(self):
        page = self.cable_loss_page
        clear = getattr(page, "clear_terminal_block", None)
        if callable(clear):
            clear()

    def _show_terminal_block(self, message, launch=None):
        page = self.cable_loss_page
        setter = getattr(page, "show_terminal_settlement_block", None)
        if callable(setter):
            setter(
                message,
                run_id=getattr(launch, "run_id", None),
                mode=getattr(launch, "mode", None),
            )
        self.add_log_message(message)

    @staticmethod
    def _projection_matches_attempt(projection, attempt_id) -> bool:
        """按投影模型核对「最新尝试」标识；历史尝试、缺失或矛盾证据一律 fail-closed。"""
        if isinstance(attempt_id, bool) or not isinstance(attempt_id, int):
            return False
        detail = getattr(projection, "detail", None)
        attempts = getattr(detail, "attempts", ()) or ()
        attempt_ids: list[int] = []
        for item in attempts:
            value = getattr(item, "attempt_id", None)
            if isinstance(value, bool) or not isinstance(value, int):
                return False
            attempt_ids.append(value)
        summary = getattr(projection, "summary", None)
        interruption = getattr(summary, "last_interruption", None)
        interruption_id = None
        if interruption is not None:
            interruption_id = getattr(interruption, "attempt_id", None)
            if interruption_id is not None and (
                isinstance(interruption_id, bool)
                or not isinstance(interruption_id, int)
            ):
                return False
        if attempt_ids:
            latest = max(attempt_ids)
            if interruption_id is not None and interruption_id > latest:
                return False
            return attempt_id == latest
        if interruption_id is not None:
            return attempt_id == interruption_id
        return False

    def _on_terminal_settlement(self, settlement):
        """只在启动身份匹配且全部终态事实完整时刷新原任务；其余保持启动阻断并提示缺口。

        身份一律与启动时冻结的 mode/run/stage/task/attempt 快照比较，不使用回调时
        可能已经变化的当前模式；无 terminal 事实（stage/fact 缺失）也按当前线损页
        fail-closed，显示具体缺口。
        """
        self._terminal_settlement_handled = True
        if self.closing or settlement is None:
            return
        fact = getattr(settlement, "fact", None)
        launch = getattr(settlement, "launch", None)
        stage = getattr(settlement, "stage", None)
        if not stage:
            stage = getattr(launch, "stage", None) or getattr(fact, "stage", None)
        if not stage:
            if self._stage != "cable_loss":
                return
            stage = "cable_loss"
        if stage != "cable_loss":
            return
        gaps_method = getattr(settlement, "gaps", None)
        raw_gaps = list(gaps_method()) if callable(gaps_method) else ["终态事实缺失"]
        if launch is None:
            raw_gaps.append("启动身份快照")
        if fact is None:
            raw_gaps.append("停止/报错报告与清理事实")
        identity_ok = bool(
            launch is not None
            and fact is not None
            and callable(getattr(launch, "identity_matches", None))
            and launch.identity_matches(fact)
        )
        if fact is not None and launch is not None and not identity_ok:
            raw_gaps.append("终态身份与启动快照不匹配")
        bound_mode = self._resume_mode
        if (
            launch is not None
            and bound_mode in ("formal", "mock")
            and launch.mode != bound_mode
        ):
            raw_gaps.append("终态启动模式与页面绑定模式不匹配")
        gaps = list(dict.fromkeys(str(item) for item in raw_gaps if str(item)))
        if gaps:
            message = (
                "测量已结束但终态事实不完整，已阻断原页继续："
                + "、".join(gaps)
                + "；请在确认仪器端口已安全释放并重新连接后，从“加载数据”核对未完成任务；"
                "当前安全阻断仅在原页点击“重试清理并解除阻断”确认端口确已释放后解除，或重置页面"
            )
            self._show_terminal_block(message, launch)
            return
        sid = str(getattr(fact, "stage_task_id", "") or "")
        if getattr(fact, "outcome", "") == "completed":
            vm = self._resume_session.view_model
            fresh = vm.build_projection_for(sid)
            projection_ok = bool(
                fresh is not None
                and getattr(fresh, "stage", None) == stage
                and getattr(fresh, "stage_task_id", None) == sid
                and getattr(fresh, "run_id", None) == launch.run_id
            )
            attempt_ok = bool(
                projection_ok
                and self._projection_matches_attempt(fresh, fact.attempt_id)
            )
            if not projection_ok or not attempt_ok:
                detail = (
                    f"未找到任务 {sid or '（空）'} 的有效断点"
                    if not projection_ok
                    else f"任务 {sid} 的最新投影未确认本次尝试 #{fact.attempt_id}"
                )
                message = (
                    f"{detail}，无法完成续测交付刷新（运行 {launch.run_id} / 线损）；"
                    "已保持原任务身份，请确认仪器端口释放后点击“重试清理并解除阻断”或重置页面"
                )
                self._show_terminal_block(message, launch)
                return
            page = self.cable_loss_page
            finish = getattr(page, "finish_resume_delivery", None)
            self._resume_session.reset_loaded()
            self._resume_session.refresh()
            if callable(finish):
                finish()
            self._session_changed()
            return
        vm = self._resume_session.view_model
        existing = vm.projection
        if (
            existing is not None
            and getattr(existing, "stage_task_id", None) == sid
        ):
            self._resume_session.refreshTaskPreservingStatus(sid)
            projection = vm.projection
        else:
            self._resume_session.loadTask(sid)
            projection = vm.projection
        projection_ok = bool(
            projection is not None
            and projection.stage == stage
            and projection.stage_task_id == sid
            and getattr(projection, "run_id", None) == launch.run_id
        )
        attempt_ok = bool(
            projection_ok
            and self._projection_matches_attempt(projection, fact.attempt_id)
        )
        if not projection_ok or not attempt_ok:
            detail = (
                f"未找到任务 {sid or '（空）'} 的有效断点"
                if not projection_ok
                else f"任务 {sid} 的最新投影未确认本次尝试 #{fact.attempt_id}"
            )
            message = (
                f"{detail}，无法刷新原任务（运行 {launch.run_id} / 线损）；"
                "已保持原任务身份，请确认仪器端口释放后点击“重试清理并解除阻断”或从“加载数据”核对未完成任务"
            )
            self._show_terminal_block(message, launch)
            return
        self._session_changed()

    def _session_changed(self):
        self._refresh_start_blocks()
        self.refresh_controls()

    def refresh_controls(self):
        for session in self._sessions.values():
            session.refresh_controls()

    def _sync_motion(self):
        self._rail.set_animations_enabled(self.wizard.motionEnabled)
        self.changed.emit()

    def _sync_page(self):
        previous = self._stages.get(self._stage)
        current = self._stages.get(self.wizard.page)
        old_stage = previous.key if previous else ""
        self._stage = current.key if current else ""
        if self._stage != old_stage:
            self._pending_result = None
            self._selector_context = None
            self._selector_keys = frozenset()
            self._selector_unfinished = frozenset()
            self._load_generation += 1
            self._picker.closeSelector()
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
