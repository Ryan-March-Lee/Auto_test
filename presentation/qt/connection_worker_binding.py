"""Deliver connection worker results to the window on its GUI thread."""

from collections.abc import Callable

from PySide6.QtCore import QObject, Slot

from infrastructure.logging.app_logging import get_logger

from .run_flow_state import RunFlowState
from .worker_lifecycle import WorkerLifecycleCoordinator

logger = get_logger(__name__)


def _log_only_warning(title: str, message: str) -> None:
    """没有注入告警通道时的兜底：写日志，不加载 Widgets 对话框。

    Widgets 窗口在装配时显式注入 ``QMessageBox.warning``（见 ``main_window``）；QML 窗口
    注入自己的浮层告警。这样本模块不直接依赖 QtWidgets，独立 QML 路径的导入闭包不会
    因为事件投递绑定而带上宿主（D7 收口）。
    """
    logger.warning("%s: %s", title, message)


class ConnectionWorkerBinding(QObject):
    def __init__(self, window, *, warn=None):
        super().__init__(window)
        self._window = window
        self._coordinator = window.coordinator
        self._warn = warn or _log_only_warning
        self._worker = None
        self._lifecycle: WorkerLifecycleCoordinator | None = None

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

    @Slot(object)
    def _on_connection_result(self, controller):
        if not self._coordinator.accepts_connection_worker_events():
            return
        worker = self._worker
        take_port = getattr(type(worker), "take_handoff_port", None)
        if take_port is not None:
            controller = take_port(worker)
        if controller is not None:
            self._window.on_instrument_controller_ready(controller)

    @Slot()
    def _on_connection_finished(self):
        if not self._coordinator.accepts_connection_worker_events():
            return
        self._window.on_instrument_connected()

    @Slot(str)
    def _on_connection_stopped(self, reason):
        if not self._coordinator.accepts_connection_worker_events():
            return
        self._window.on_instrument_stopped(reason)

    @Slot(str)
    def _on_connection_error(self, message):
        if not self._coordinator.accepts_connection_worker_events():
            return
        self._window.on_instrument_error(message)

    @Slot(str)
    def _on_connection_message(self, message):
        if not self._coordinator.accepts_connection_worker_events():
            return
        self._window.add_log_message(message)

    @Slot()
    def cancel(self) -> None:
        if self._coordinator.request_connection_cancel():
            self._window.test_config_page.set_connection_cancelling()

    @Slot()
    def retry_cleanup(self) -> None:
        if self._coordinator.state is RunFlowState.MANUAL_CLEANUP_REQUIRED:
            if not self._coordinator.retry_unreleased_ports():
                self._warn("仪器清理未完成", self._coordinator.measurement_session.run_status_text())
            self._window._restore_test_config_page()

    @Slot()
    def recover_instrument_connection(self) -> None:
        if self._coordinator.state is RunFlowState.MANUAL_CLEANUP_REQUIRED:
            self._coordinator.start_instrument_recovery()
            # 恢复线程的真实退出由管理器通知协调器，窗口不再绑定业务 finished。
            self._window._restore_test_config_page()
