"""Deliver connection worker results to the window on its GUI thread."""

from collections.abc import Callable

from PySide6.QtCore import QObject, Slot
from PySide6.QtWidgets import QMessageBox

from .application_coordinator import RunFlowState
from .worker_lifecycle import WorkerLifecycleCoordinator


class ConnectionWorkerBinding(QObject):
    def __init__(self, window, *, warn=None):
        super().__init__(window)
        self._window = window
        self._coordinator = window.coordinator
        self._warn = warn or (lambda title, message: QMessageBox.warning(window, title, message))
        self._worker = None
        self._lifecycle: WorkerLifecycleCoordinator | None = None
        self._recovery_lifecycle: WorkerLifecycleCoordinator | None = None

    def bind(self, worker) -> Callable[[], None]:
        """绑定五类业务信号并返回幂等解绑入口。

        生命周期协调器为每次 bind 生成身份令牌：即使 Qt 已经排队旧信号，
        disconnect 之后的迟到投递也会被丢弃。解绑不影响新 worker 的绑定。
        """
        self.unbind()
        self._worker = worker
        self._lifecycle = WorkerLifecycleCoordinator(
            {
                "result": self._on_connection_result,
                "finished": self._on_connection_finished,
                "stopped": self._on_connection_stopped,
                "error": self._on_connection_error,
                "message": self._on_connection_message,
            },
            lambda: None,
        )
        bound = False
        try:
            self._lifecycle.bind(worker)
            bound = True
        finally:
            if not bound:
                self.unbind(worker)
        return lambda: self.unbind(worker)

    def unbind(self, worker=None) -> None:
        """只解绑指定 worker；``None`` 表示解绑当前绑定，可重复调用。"""
        if worker is not None and worker is not self._worker:
            return
        lifecycle, self._lifecycle = self._lifecycle, None
        self._worker = None
        if lifecycle is not None:
            lifecycle.disconnect()
        self._unbind_recovery()

    def _bind_recovery(self, worker) -> None:
        """让恢复 worker 的完成回调也经过绑定身份过滤，避免直连业务信号。"""
        self._unbind_recovery()
        lifecycle = WorkerLifecycleCoordinator(
            {"finished": self._on_recovery_finished}, lambda: None
        )
        self._recovery_lifecycle = lifecycle
        lifecycle.bind(worker)

    def _unbind_recovery(self) -> None:
        lifecycle, self._recovery_lifecycle = self._recovery_lifecycle, None
        if lifecycle is not None:
            lifecycle.disconnect()

    def _on_recovery_finished(self) -> None:
        self._unbind_recovery()
        self._window._restore_test_config_page()

    @Slot(object)
    def _on_connection_result(self, controller):
        worker = self._worker
        take_port = getattr(type(worker), "take_handoff_port", None)
        if take_port is not None:
            controller = take_port(worker)
        if controller is not None:
            self._window.on_instrument_controller_ready(controller)

    @Slot()
    def _on_connection_finished(self):
        self._window.on_instrument_connected()

    @Slot(str)
    def _on_connection_stopped(self, reason):
        self._window.on_instrument_stopped(reason)

    @Slot(str)
    def _on_connection_error(self, message):
        self._window.on_instrument_error(message)

    @Slot(str)
    def _on_connection_message(self, message):
        self._window.add_log_message(message)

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

    @Slot()
    def recover_instrument_connection(self) -> None:
        if self._coordinator.state is RunFlowState.MANUAL_CLEANUP_REQUIRED:
            if self._coordinator.start_instrument_recovery():
                worker = self._coordinator.instrument_recovery_worker
                if worker is not None:
                    self._bind_recovery(worker)
            self._window._restore_test_config_page()
