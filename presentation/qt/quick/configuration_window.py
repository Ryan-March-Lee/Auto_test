"""Independent Qt Quick window composition."""

import logging

from PySide6.QtCore import QCoreApplication, QEvent, QObject, Property, Signal, Slot
from PySide6.QtGui import QGuiApplication
from application.configuration_view_model import ConfigurationViewModel
from app.qt_composition import (
    build_coordinator_kwargs,
    build_device_scanner_factory,
    build_simulation_history_service_factory,
    default_paths,
)

from ..application_coordinator import ApplicationCoordinator
from ..connection_worker_binding import ConnectionWorkerBinding
from ..config_form_bindings import effective_device_bindings
from ..config_projection import default_power_config
from ..configuration_editor import ConfigurationEditor
from ..configuration_session import apply_discovered_devices
from ..rack_layout import configured_power_supply_ids, normalize_rack_slots
from ..run_flow_state import RunFlowState
from ..test_mode import apply_test_mode
from ..window_geometry import fit_window_to_screen
from ..window_close import CloseActions, WindowCloseBinding, WindowShutdown
from .application_window import load_application_window
from .discovery_session import DiscoverySession
from .power_edit_session import PowerEditSession
from .rack_session import RackSession
from .snapshot_adapters import SnapshotList, SnapshotName
from .test_edit_session import TestEditSession
from .theme import quick_theme
from .welcome import WelcomeBinding
from .workspace import Workspace

_LOG = logging.getLogger(__name__)
WIZARD_THEME = quick_theme()
_FROZEN_RUN_REASON = "当前执行会话使用冻结配置；返回欢迎页可开始新的配置会话。"


class ConfigurationWizard(QObject):
    pageLeaving = Signal(str, str)
    pageChanged = Signal()
    motionChanged = Signal()
    sessionReset = Signal()
    snapshotPickerChanged = Signal()
    snapshotNameChanged = Signal()
    messageChanged = Signal()
    closeConfirmationChanged = Signal()
    wiringInvalidated = Signal()
    configurationRebuildChanged = Signal()

    def __init__(
        self,
        coordinator,
        scanner_factory,
        *,
        simulation_history_service_factory,
    ):
        super().__init__()
        if not callable(simulation_history_service_factory):
            raise TypeError("Quick 配置窗口必须显式注入仿真历史服务工厂")
        self.coordinator = coordinator
        self.simulation_history_service_factory = simulation_history_service_factory
        self.welcome = WelcomeBinding(None, self)
        self.welcome.modeSelected.connect(self.start_session)
        self.welcome.loadRequested.connect(self.open_snapshot_picker)
        self._page = "welcome"
        self._motion_enabled = True
        self._rack_confirmed = False
        self._reset_power_on_entry = False
        self._snapshot_picker_open = False
        self._snapshot_name_open = False
        self._message = ""
        self.snapshots = SnapshotList(
            coordinator.configuration_snapshots, _LOG.warning, self,
            choose=self.load_snapshot, cancel=self.dismissSnapshotPicker,
            active=lambda: self._snapshot_picker_open and self._page == "welcome",
        )
        self.snapshot_name = SnapshotName(
            self, submit=self.save_snapshot, cancel=self.dismissSnapshotName,
            active=lambda: self._snapshot_name_open and self._page == "test",
        )
        self.view_model = ConfigurationViewModel()
        self.discovery = DiscoverySession(self, scanner_factory)
        self.rack = RackSession(self)
        self.test = TestEditSession(self, self.view_model)
        self.power = PowerEditSession(self)
        self.editor = ConfigurationEditor(self.test, self.power)
        coordinator.bind_test_config_page(self.test)
        coordinator.bind_power_page(self.power)
        coordinator.configuration_editor = self.editor
        self.test_config_page = self.test
        self.test.runStatusChanged.connect(self.power.changed)
        self.connection = ConnectionWorkerBinding(self, warn=self.report_warning)
        self._confirming_close = False
        self._close_approved = False
        self._shutdown_active = False
        self._shutdown_complete = False
        self._shutdown_failed = False
        self._handoff_deferred = False
        self._measurement_return = None
        self.workspace = Workspace(self)
        self.wiringInvalidated.connect(self.workspace.invalidate_wiring)
        self.shutdown = WindowShutdown(coordinator, coordinator.controller, CloseActions(
            confirm=lambda: self._close_approved,
            invalidate_wiring=self.wiringInvalidated.emit,
            compensate_finalization=lambda: coordinator.cancel_finalization("窗口关闭"),
            restore_configuration=self._restore_test_config_page,
            stop_scan=self.discovery.shutdown,
            release_pages=self._release_wizard,
            report_failure=self.report_shutdown_failure,
        ))
        self.close_binding = WindowCloseBinding(self._request_close, self)

    @Property(str, notify=pageChanged)
    def page(self):
        return self._page

    def show_page(self, page):
        if page != self._page:
            self.pageLeaving.emit(self._page, page)
            self._page = page
            # The retained form's navigation actions depend on the current page.
            if page == "test":
                self.test.changed.emit()
            self.pageChanged.emit()

    @Property(bool, notify=motionChanged)
    def motionEnabled(self):
        return self._motion_enabled

    @motionEnabled.setter
    def motionEnabled(self, enabled):
        if enabled != self._motion_enabled:
            self._motion_enabled = enabled
            self.motionChanged.emit()

    def reset_measurement_projection(self):
        self.coordinator.clear_realtime_data()
        self.sessionReset.emit()

    @Property(str, notify=messageChanged)
    def message(self):
        return self._message

    def report_message(self, message):
        self._message = message
        self.messageChanged.emit()

    @Slot(str)
    def reportCloseError(self, message):
        self.report_shutdown_failure(message)

    def report_shutdown_failure(self, message):
        self.report_warning("退出失败", message)

    def add_log_message(self, message):
        _LOG.info(message)
        self.workspace.status.add_log_message(message)

    def report_warning(self, title, message):
        _LOG.warning("%s: %s", title, message)
        self.report_message(f"{title}：{message}")
        self.workspace.status.add_log_message(self.message)

    def write_block_reason(self):
        """The same guard applies to all configuration mutations, regardless of page."""
        return (self.test.read_only_reason or self.test.simulation_reason
                or self.run_edit_block_reason())

    @Property(bool, notify=configurationRebuildChanged)
    def configurationRebuildRequired(self):
        return bool(self.coordinator.configuration_rebuild_required())

    @Slot(result=bool)
    def rebuildConfigurationFromTemplate(self):
        rebuilt = self.coordinator.rebuild_configuration_from_template()
        self.configurationRebuildChanged.emit()
        if rebuilt:
            self.report_message("已按当前模板重新创建配置，原文件已备份到 config_backups/")
        return rebuilt

    def run_edit_block_reason(self):
        if self.coordinator.state is RunFlowState.MANUAL_CLEANUP_REQUIRED:
            return "请先完成仪器清理。"
        if self.coordinator.measurement_session.prepared_run is not None or self.coordinator.measurement_session.is_simulated_run_active():
            return _FROZEN_RUN_REASON
        if self.coordinator.state is RunFlowState.FINALIZING:
            return "正在连接仪器。"
        return None

    @Property(bool, notify=snapshotPickerChanged)
    def snapshotPickerOpen(self):
        return self._snapshot_picker_open

    @Slot()
    def open_snapshot_picker(self):
        if self._page == "welcome":
            self.snapshots.refresh()
            self._snapshot_picker_open = True
            self.snapshotPickerChanged.emit()

    @Slot()
    def dismissSnapshotPicker(self):
        if self._snapshot_picker_open:
            self._snapshot_picker_open = False
            self.snapshotPickerChanged.emit()

    def load_snapshot(self, snapshot):
        if self._page != "welcome":
            return
        self.dismissSnapshotPicker()
        coordinator = self.coordinator

        def prepare(config):
            nonlocal rack_projection
            ids = configured_power_supply_ids(config)
            slots = normalize_rack_slots(snapshot.rack_slots, ids)
            rack_projection = self.rack.project(config, slots, supply_ids=ids)

        rack_projection = None
        if not coordinator.load_named_configuration(
            snapshot.configuration_path, display_name=snapshot.display_name, prepare_projection=prepare,
        ):
            self.report_message(f"加载配置失败：{coordinator.last_load_error}")
            return
        self.configurationRebuildChanged.emit()
        self.report_message("")
        self.discovery.reset(self.view_model.view_state().instrument_addresses)
        self.rack.apply_projection(rack_projection)
        self.power.set_rack_slots(self.rack.slots())
        self._rack_confirmed = True
        self._reset_power_on_entry = False
        coordinator.begin_configuration()
        self.reset_measurement_projection()
        self.show_page("test")

    @Property(bool, notify=snapshotNameChanged)
    def snapshotNameOpen(self):
        return self._snapshot_name_open

    def open_snapshot_name(self):
        if self.write_block_reason():
            return
        errors = self.editor.input_errors()
        if errors:
            self.test.show_error("；".join(errors.values()))
            return
        self.test.show_error("")
        self._snapshot_name_open = True
        self.snapshotNameChanged.emit()

    @Slot()
    def dismissSnapshotName(self):
        if self._snapshot_name_open:
            self._snapshot_name_open = False
            self.snapshotNameChanged.emit()

    def save_snapshot(self, name):
        self.dismissSnapshotName()
        if self.write_block_reason():
            return
        outcome = self.coordinator.save_named_configuration(name.strip(), rack_slots=self.power.rack_slots())
        if outcome.configuration_saved:
            self.editor.mark_clean()
        if outcome.snapshot is not None:
            self.report_message(f"配置已保存：{outcome.snapshot.display_name}")
        else:
            self.report_message(str(outcome.error or "配置保存失败"))

    @Slot(bool)
    def start_session(self, driver_enabled):
        if self._page != "welcome" or self._snapshot_picker_open:
            return
        self.report_message("")
        coordinator = self.coordinator
        config = apply_test_mode(dict(coordinator.load_configuration()), driver_enabled)
        self.configurationRebuildChanged.emit()
        coordinator.config = config
        self.editor.apply_config(config)
        self.discovery.reset(self.view_model.view_state().instrument_addresses)
        self._rack_confirmed = False
        self._reset_power_on_entry = True
        self.power.set_rack_slots({})
        self.rack.load(config)
        self.reset_measurement_projection()
        self.workspace.set_session_mode(driver_enabled)
        coordinator.begin_device_selection()
        self.show_page("discovery")

    @Slot()
    def returnToWelcome(self):
        if self._page == "welcome":
            return
        if not self.coordinator.abandon_current_session():
            self._show_cleanup_page()
            return
        self.discovery.clear()
        self._measurement_return = None
        self.reset_measurement_projection()
        self.show_page("welcome")

    def apply_discovery(self, devices, *, simulated):
        """Apply the selection and advance, returning only an error for the scan page."""
        reason = self.write_block_reason()
        if reason:
            return reason
        outcome = apply_discovered_devices(self.view_model, devices, simulated=simulated)
        if not outcome.result.ok:
            return "；".join(issue.message for issue in outcome.result.issues)
        self.coordinator.config["device_bindings"] = outcome.state.bindings_snapshot()
        self.test.device_bindings = effective_device_bindings(self.coordinator.config)
        self.test.device_selection_finished.emit(outcome.result, "已应用设备")
        self.editor.refresh()
        self.rack.load(self.coordinator.config, self.rack.slots() if self._rack_confirmed else None)
        self.rack.set_discovered_addresses(self.discovery.selectedCards)
        self.show_page("rack")
        return ""

    def accept_rack(self):
        if self.write_block_reason():
            return
        if self._reset_power_on_entry:
            self.power.apply_config(default_power_config(self.power.config, self.power.device_bindings))
            self.editor.refresh()
        self._reset_power_on_entry = False
        self._rack_confirmed = True
        self.coordinator.begin_configuration()
        self.power.set_rack_slots(self.rack.slots())
        self.show_page("power")

    def finalize(self):
        if self._page != "test" or self._snapshot_name_open or not self.test.can_finalize():
            return
        self.report_message("")
        self.test.show_error("")
        self.editor.set_finalizing(True)
        if not self.coordinator.finalize_configuration(self.connection.bind):
            self._restore_test_config_page()
        elif self.coordinator.measurement_session.is_simulated_run_active():
            self.on_instrument_connected()

    def _restore_test_config_page(self):
        self.editor.set_finalizing(False)
        self.test.changed.emit()

    def on_instrument_controller_ready(self, controller):
        self.coordinator.commit_finalization(controller)

    def on_instrument_connected(self):
        self._restore_test_config_page()
        if self._confirming_close:
            self._handoff_deferred = True
            return
        if (not self._shutdown_active and not self._shutdown_complete
                and self.coordinator.measurement_session.measurement_session_ready() and self._page == "test"):
            self.report_message("")
            self.workspace.bind_run()
            self.add_log_message(self.coordinator.measurement_session.measurement_entry_message())
            self.show_page("cable_loss")

    def _show_cleanup_page(self):
        if self.coordinator.state is RunFlowState.MANUAL_CLEANUP_REQUIRED:
            self.show_page("test")

    def on_instrument_error(self, message):
        self.coordinator.fail_finalization(message)
        self._restore_test_config_page()
        self.report_warning("连接失败", message)

    def on_instrument_stopped(self, reason):
        self.coordinator.cancel_finalization(reason)
        self._restore_test_config_page()

    @Slot()
    def returnToConfiguration(self):
        if self.workspace.active and not self.coordinator.controller.is_busy and not self.workspace.dialog_blocked():
            self._measurement_return = (self.coordinator.measurement_session.current_run_id(), self.workspace.stage)
            self.show_page("test")

    def can_return_to_measurement(self):
        return (self._page == "test" and self._measurement_return is not None
                and self._measurement_return[0] == self.coordinator.measurement_session.current_run_id()
                and self.coordinator.measurement_session.measurement_session_ready())

    def return_to_measurement(self):
        if self.can_return_to_measurement() and not self.workspace.dialog_blocked():
            _, stage = self._measurement_return
            self.show_page(stage)

    def shutdown_in_progress(self):
        return self._shutdown_active or self._shutdown_complete

    @Property(bool, notify=closeConfirmationChanged)
    def closeConfirmationOpen(self):
        return self._confirming_close

    def _request_close(self):
        if self._shutdown_complete:
            return True
        coordinator = self.coordinator
        needs_confirmation = (
            coordinator.controller.is_busy or coordinator.has_instrument_worker()
            or coordinator.state is RunFlowState.FINALIZING or coordinator.has_pending_run()
            or self.discovery.worker is not None
            or self.workspace.wiring.dialogOpen
        )
        if (needs_confirmation or self._confirming_close) and not self._close_approved:
            if not self._confirming_close:
                self._confirming_close = True
                self.closeConfirmationChanged.emit()
            return False
        self._shutdown_active = True
        try:
            if self._shutdown_failed and coordinator.has_unreleased_ports():
                if not coordinator.retry_unreleased_ports():
                    self.report_warning("仪器清理未完成", coordinator.measurement_session.run_status_text())
                    return False
            self._shutdown_complete = self.shutdown()
            self._shutdown_failed = not self._shutdown_complete
            if self._shutdown_failed:
                self._show_cleanup_page()
            return self._shutdown_complete
        finally:
            self._shutdown_active = False

    @Slot(bool)
    def confirmClose(self, confirmed):
        if not self._confirming_close:
            return
        self._confirming_close = False
        self.closeConfirmationChanged.emit()
        deferred, self._handoff_deferred = self._handoff_deferred, False
        if confirmed:
            self._close_approved = True
            try:
                self.close_binding.requestClose()
            finally:
                self._close_approved = False
        else:
            if deferred:
                self.on_instrument_connected()
            self.workspace.cable_loss_page.resume_path2()

    def _release_wizard(self):
        self.dismissSnapshotPicker()
        self.dismissSnapshotName()
        self.workspace.release_sessions()
        # release_sessions 的历史任务停机失败会抛错，由 WindowShutdown 报告并拒绝关闭。
        # 此处不再继续拆 wizard 的其他资源，调用方可在任务退出后重试。


def build_configuration_window(*, paths=None, config_path=None, scanner_factory=None, controller=None):
    paths = paths or default_paths()
    def warn(title, message):
        wizard.report_warning(title, message)

    coordinator = ApplicationCoordinator(
        **build_coordinator_kwargs(paths, config_path=config_path),
        controller=controller,
        log=lambda message: wizard.add_log_message(message), warn=warn,
        error=lambda message: warn("错误", message),
    )
    wizard = ConfigurationWizard(
        coordinator,
        scanner_factory or build_device_scanner_factory(paths),
        simulation_history_service_factory=build_simulation_history_service_factory(paths),
    )
    coordinator.add_finalization_settled_observer(wizard._restore_test_config_page)
    coordinator.add_instrument_recovery_settled_observer(wizard._restore_test_config_page)
    engine, window = load_application_window({
        "wizard": wizard, "welcomeForm": wizard.welcome, "tokens": WIZARD_THEME,
        "discoveryForm": wizard.discovery,
        "rackForm": wizard.rack,
        "testForm": wizard.test,
        "powerForm": wizard.power,
        "snapshotForm": wizard.snapshots,
        "snapshotNameForm": wizard.snapshot_name,
        "closeBinding": wizard.close_binding,
        "workspaceForm": wizard.workspace,
    }, plots=wizard.workspace.image_providers())
    wizard.workspace.window = window
    return engine, window, wizard


def run_application(argv):
    app = QGuiApplication.instance() or QGuiApplication(argv)
    app.setApplicationName("PA自动测试系统")
    app.setApplicationVersion("1.0")
    app.setOrganizationName("PA Test Lab")
    # 引擎和注入的适配器必须存活整个事件循环。正常关窗先由 WindowShutdown
    # 完成业务安全停机；这里只收尾宿主所有权，不能替代业务清理。
    engine, window, _wizard = build_configuration_window()
    try:
        window.show()
        fit_window_to_screen(window)
        return app.exec()
    finally:
        engine.destroy()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
