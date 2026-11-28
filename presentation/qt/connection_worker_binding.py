"""Deliver connection worker results to the window on its GUI thread."""

from PySide6.QtCore import QObject, Slot
from PySide6.QtWidgets import QMessageBox

from .application_coordinator import RunFlowState


class ConnectionWorkerBinding(QObject):
    def __init__(self, window, *, warn=None):
        super().__init__(window)
        self._window = window
        self._coordinator = window.coordinator
        self._warn = warn or (lambda title, message: QMessageBox.warning(window, title, message))

    def bind(self, worker) -> None:
        worker.signals.finished.connect(self._on_connection_finished)
        worker.signals.result.connect(self._on_connection_result)
        worker.signals.stopped.connect(self._on_connection_stopped)
        worker.signals.error.connect(self._on_connection_error)
        worker.signals.message.connect(self._window.add_log_message)

    @Slot(object)
    def _on_connection_result(self, controller):
        if not self._is_current_connection_signal():
            return
        worker = self._coordinator.instrument_worker
        take_port = getattr(type(worker), "take_handoff_port", None)
        if take_port is not None:
            controller = take_port(worker)
        if controller is not None:
            self._window.on_instrument_controller_ready(controller)

    @Slot()
    def _on_connection_finished(self):
        if self._is_current_connection_signal():
            self._window.on_instrument_connected()

    @Slot(str)
    def _on_connection_stopped(self, reason):
        if self._is_current_connection_signal():
            self._window.on_instrument_stopped(reason)

    @Slot(str)
    def _on_connection_error(self, message):
        if self._is_current_connection_signal():
            self._window.on_instrument_error(message)

    def _is_current_connection_signal(self) -> bool:
        worker = self._coordinator.instrument_worker
        return worker is not None and self.sender() is worker.signals

    @Slot()
    def cancel(self) -> None:
        if self._coordinator.request_connection_cancel():
            self._window.test_config_page.set_connection_cancelling()

    @Slot()
    def retry_cleanup(self) -> None:
        if self._coordinator.state is RunFlowState.MANUAL_CLEANUP_REQUIRED:
            if not self._coordinator.retry_unreleased_ports():
                self._warn("仪器清理未完成", self._coordinator.run_status_text())
            self._window._restore_test_config_page()
