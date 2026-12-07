"""Shared, retry-safe window shutdown and the QML close-event bridge."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass

from PySide6.QtCore import QObject, Signal, Slot

from .application_coordinator import RunFlowState


_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class CloseActions:
    """Required frontend actions; no cleanup step is inferred from a view's shape."""

    confirm: Callable[[], bool]
    invalidate_wiring: Callable[[], None]
    compensate_finalization: Callable[[], bool]
    restore_configuration: Callable[[], None]
    stop_scan: Callable[[], bool]
    release_pages: Callable[[], None]
    report_failure: Callable[[str], None]

    def __post_init__(self) -> None:
        for name, action in vars(self).items():
            if not callable(action):
                raise TypeError(f"缺少关窗动作: {name}")


class WindowShutdown:
    """Run one ordered shutdown at a time, allowing retry after a failure."""

    def __init__(
        self,
        coordinator,
        controller,
        actions: CloseActions,
        *,
        measurement_timeout_ms: int = 5000,
    ) -> None:
        if isinstance(measurement_timeout_ms, bool) or not isinstance(measurement_timeout_ms, int) or measurement_timeout_ms < 0:
            raise ValueError("measurement_timeout_ms 必须是非负整数")
        self._coordinator = coordinator
        self._controller = controller
        self._actions = actions
        self._measurement_timeout_ms = measurement_timeout_ms
        self._running = False
        self._step = "检查运行状态"

    def __call__(self) -> bool:
        if self._running:
            return False
        self._running = True
        try:
            try:
                failure = self._run()
            except Exception as error:
                _LOG.exception("关窗失败：%s", self._step)
                failure = f"{self._step}失败：{error or type(error).__name__}；窗口保持打开，请重试"
            if failure:
                try:
                    self._actions.report_failure(failure)
                except Exception:
                    _LOG.exception("无法显示关窗失败原因：%s", failure)
            return failure is None
        finally:
            self._running = False

    def _run(self) -> str | None:
        """Return None on success, an empty string on cancel, or a failure message."""
        coordinator, controller, actions = self._coordinator, self._controller, self._actions
        self._step = "检查运行状态"
        active = (
            controller.is_busy
            or coordinator.has_instrument_worker()
            or coordinator.state is RunFlowState.FINALIZING
            or coordinator.has_pending_run()
        )
        self._step = "确认退出"
        if active and not actions.confirm():
            return ""

        self._step = "作废接线确认"
        actions.invalidate_wiring()
        self._step = "停止测量线程"
        if controller.is_busy and not controller.shutdown(timeout_ms=self._measurement_timeout_ms):
            return "测量线程未能在关闭期限内停止；窗口保持打开"
        self._step = "停止仪器连接线程"
        if not coordinator.stop_instrument_worker(5000):
            return "仪器连接线程未能在关闭期限内停止；窗口保持打开"

        # Finalization may have completed while the confirmation dialog was open.
        self._step = "撤销最终动作"
        if coordinator.state is RunFlowState.FINALIZING and not actions.compensate_finalization():
            actions.restore_configuration()
            return "最终动作未能安全撤销；请完成仪器清理后再退出"
        self._step = "撤销待提交运行"
        if coordinator.has_pending_run():
            if not coordinator.abandon_pending_run():
                # 协调器只在存在未决端口时拒绝撤销待提交运行。关窗是最后的清理
                # 入口，界面不会再给第二次点击机会：必须先重试清理再撤销一次，
                # 否则窗口会永久卡在“存在未完成的仪器清理”。
                if not coordinator.has_unreleased_ports():
                    return "待提交运行未能撤销；请完成仪器清理后再退出"
                failure = self._retry_unreleased_ports()
                if failure:
                    return failure
                if not coordinator.abandon_pending_run():
                    return "待提交运行未能撤销；请完成仪器清理后再退出"
        self._step = "清理仪器端口"
        released = coordinator.release_instrument_port()
        if not released and not coordinator.has_unreleased_ports():
            # 端口没有被记进未决清单，说明它是被测量占用而拒绝释放，重试也无效。
            return "仪器端口未能确认清理；请在现场确认后重试清理"
        failure = self._retry_unreleased_ports()
        if failure:
            return failure

        self._step = "停止设备扫描"
        if not actions.stop_scan():
            return "设备扫描线程尚未退出；窗口保持打开"
        self._step = "释放页面"
        actions.release_pages()
        return None

    def _retry_unreleased_ports(self) -> str | None:
        """主动重试未决端口清理；返回 ``None`` 表示已无未决清理。

        关窗是清理的最后入口：界面不会再给用户第二次点击机会，只检查未决清单会让
        窗口永久拒绝关闭。重试路径会重新核对仪器身份并由漏极联锁放行，因此“现场
        已确认断开”的用户意图能在这里真正生效。重试后仍有端口未确认时保持窗口
        打开，并说明现场需要做什么。
        """
        coordinator = self._coordinator
        if not coordinator.has_unreleased_ports():
            return None
        if coordinator.instrument_worker_running():
            # 连接线程仍占用端口，重试会被协调器直接拒绝；先如实报告。
            return "仪器连接线程仍在运行；请等待连接结束后重试清理"
        self._step = "重试未决仪器清理"
        if not coordinator.retry_unreleased_ports():
            return (
                f"重试清理后仍有 {coordinator.unreleased_port_count()} 个仪器端口未确认断开；"
                "请在现场手动确认仪器已断电后重试，清理完成前不能退出"
            )
        return None


class WindowCloseBinding(QObject):
    """One-shot permission bridge between Python shutdown and QML ``closing``."""

    closePermitted = Signal()
    closeFailed = Signal(str)

    def __init__(
        self,
        close_request: Callable[[], bool],
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._close_request = close_request
        self._close_permitted = False
        self._request_pending = False

    @Slot(result=bool)
    def consumePermission(self) -> bool:
        """Consume the one close retry authorized by a completed shutdown."""
        if not self._close_permitted:
            return False
        self._close_permitted = False
        return True

    @Slot()
    def requestClose(self) -> None:
        """Ask Python to clean up, then schedule one QML close retry on success."""
        if self._request_pending or self._close_permitted:
            return
        self._request_pending = True
        try:
            self._close_permitted = bool(self._close_request())
        except Exception as error:
            _LOG.exception("QML 关窗请求失败")
            self.closeFailed.emit(f"关窗请求失败：{error or type(error).__name__}；窗口保持打开")
        finally:
            self._request_pending = False
        if self._close_permitted:
            self.closePermitted.emit()


__all__ = ["CloseActions", "WindowCloseBinding", "WindowShutdown"]
