"""Persistent Python controls for a measurement stage in the independent window."""

from PySide6.QtCore import QObject, Property, Signal

from ..archival_page import ArchivalPageMixin
from ..measurement_controls import MeasurementAction, MeasurementControlPresenter
from ..measurement_start_facade import MeasurementStartFacade, StartMeasurementRequest
from ..measurement_state import MeasurementKind, MeasurementStatus
from ..pages import PageControllerBindingMixin
from .measurement_controls import ControlAdapter


class MeasurementSession(ArchivalPageMixin, PageControllerBindingMixin, QObject):
    changed = Signal()

    def __init__(self, workspace, kind, diagram, title):
        QObject.__init__(self, workspace)
        PageControllerBindingMixin.__init__(self)
        self.workspace = workspace
        self.kind = kind
        self._diagram = diagram
        self._title = title
        self._start_pending = False
        self._submitting = False
        self._controls = ControlAdapter(self, {})
        self._controls.action_requested.connect(self._act)
        self._presenter = MeasurementControlPresenter(kind, (MeasurementAction.START, MeasurementAction.STOP))
        coordinator = workspace.coordinator
        self._start_facade = MeasurementStartFacade(config_path_provider=coordinator.measurement_config_path)
        self._log_callback = workspace.wizard.add_log_message
        self._error_callback = lambda message: workspace.wizard.report_warning("测量", message)
        self._setup_archival(kind, location_provider=coordinator.archival_location,
                             run_id_provider=coordinator.current_run_id)

    controls = Property(QObject, lambda self: self._controls, constant=True)
    title = Property(str, lambda self: self._title, constant=True)

    def _connect_controller_signals(self, controller):
        signals = controller.signals
        self._connect_archival_signals(controller)
        self._connect_signal(signals.state_changed, self._state_changed)
        self._connect_signal(signals.thread_finished, self.refresh_controls)
        self._connect_signal(signals.error, self._on_error)
        self._connect_signal(signals.stopped, self._on_stopped)
        self._connect_signal(signals.finished, self._on_finished)
        self.refresh_controls()

    def _act(self, action):
        if self._closed or self.workspace.stage != self.kind.value or self.workspace.dialog_blocked():
            return
        if action == "start" and self._controls.canStart:
            self.start()
        elif action == "stop" and self._controls.canStop:
            self.stop()
        elif action == "load" and self._controls.canLoad:
            self.load()
        elif action == "diagram":
            self.workspace.wiring.open(self.diagram(view_only=True), f"{self._title}连接图")

    def diagram(self, *, view_only=False):
        return self._diagram

    def load(self):
        pass

    def _request(self):
        return StartMeasurementRequest.from_session(
            self.kind, self.workspace.coordinator.resolve_measurement_session(),
        )

    def start(self):
        requested = self._start_facade.preflight(self._request, controller=self.controller)
        if not isinstance(requested, StartMeasurementRequest):
            requested.report(self._log_callback, self._error_callback)
            return
        self._start_pending = self.workspace.wiring.open(
            self.diagram(), self.start_confirmation_title(), lambda accepted: self._confirm_start(requested, accepted),
        )
        self.refresh_controls()

    def start_confirmation_title(self):
        return f"确认{self._title}接线"

    def _confirm_start(self, original, accepted):
        self._start_pending = False
        self._submitting = True
        try:
            if not accepted or self._closed:
                return
            current = self._start_facade.preflight(self._request, controller=self.controller)
            if not isinstance(current, StartMeasurementRequest):
                current.report(self._log_callback, self._error_callback)
                return
            if current.prepared_run is not original.prepared_run or current != original:
                return
            decision = self._start_facade.prepare_confirmed(original, controller=self.controller)
            self._log_callback(f"{self._title}现场接线已确认")
            self._archival_try_start(lambda: self._launch(decision), f"{self._title}未能启动")
        finally:
            self._submitting = False
            self.refresh_controls()

    def _launch(self, decision):
        return decision.launch()

    def invalidate_wiring(self):
        self._start_pending = False
        self.refresh_controls()

    def refresh_controls(self):
        controller = self.controller
        state = getattr(controller, "state", None)
        own = state is not None and state.kind is self.kind
        status = state.status if own else MeasurementStatus.IDLE
        available = self._presenter.availability(state)
        idle = controller is not None and not controller.is_busy and not self._start_pending and not self._submitting
        self._controls.publish(
            start=idle and not self._closed and available.is_enabled(MeasurementAction.START),
            stop=not self._closed and own and available.is_enabled(MeasurementAction.STOP)
            and status is not MeasurementStatus.STOPPING,
            load=idle and not self._closed,
            status=status,
            confirming=self.kind is MeasurementKind.CABLE_LOSS and self._start_pending,
        )
        self.changed.emit()

    def _state_changed(self, state):
        if self._start_pending and state.is_active:
            self.workspace.wiring.invalidate()
            self.invalidate_wiring()
        self.refresh_controls()

    def stop(self):
        self.controller.stop()

    def _on_error(self, message):
        if self.controller.state.kind is self.kind:
            self.flush_results()
            self._archival_test_failed(message)
            self._error_callback(message)

    def _on_stopped(self, reason):
        if self.controller.state.kind is self.kind:
            self.flush_results()
            self._archival_test_stopped(reason, self._partial_result_path())

    def _on_finished(self):
        if self.controller.state.kind is self.kind:
            self.flush_results()
            self._archival_test_finished()

    def flush_results(self):
        pass

    def reset(self):
        self.invalidate_wiring()
        self._clear_archival_summary()


class CableLossSession(MeasurementSession):
    def __init__(self, workspace):
        super().__init__(workspace, MeasurementKind.CABLE_LOSS, "cable_loss_path1", "线损测量")
        self._path2_worker = None

    def _connect_controller_signals(self, controller):
        super()._connect_controller_signals(controller)
        self._connect_signal(controller.signals.step_pause, self._on_step_pause)

    def diagram(self, *, view_only=False):
        return "cable_loss_paths" if view_only else super().diagram()

    def start_confirmation_title(self):
        return "确认线损路径 1 接线"

    def _waiting(self, worker):
        state = self.controller.state
        return (worker is not None and self.controller.current_worker is worker
                and state.kind is self.kind and state.status is MeasurementStatus.WAITING_FOR_CONTINUE)

    def _on_step_pause(self, message):
        worker = self.controller.current_worker
        if self._path2_worker is not None or not self._waiting(worker) or self.workspace.closing:
            return
        self._log_callback(message)
        self.flush_results()
        self.workspace.wiring.invalidate()
        self._path2_worker = worker
        run_id = self._current_run_id()
        if not self.workspace.wiring.open(
            "cable_loss_path2", "确认线损路径 2 接线",
            lambda accepted: self._confirm_path2(worker, run_id, accepted),
        ):
            self.stop()

    def _confirm_path2(self, worker, run_id, accepted):
        if self._path2_worker is not worker:
            return
        self._path2_worker = None
        if not self._waiting(worker):
            return
        if accepted and self._current_run_id() == run_id:
            self.controller.continue_cable_loss_stage2()
        else:
            self.controller.stop()

    def _state_changed(self, state):
        if self._path2_worker is not None and not self._waiting(self._path2_worker):
            self.workspace.wiring.invalidate()
            self._path2_worker = None
        super()._state_changed(state)

    def invalidate_wiring(self):
        self._path2_worker = None
        super().invalidate_wiring()

    def stop(self):
        self.workspace.wiring.invalidate()
        self.invalidate_wiring()
        super().stop()
