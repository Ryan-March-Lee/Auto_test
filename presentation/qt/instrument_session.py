"""仪器资源会话事务。

本模块编排端口交接、释放、未决清理重试和已验证来源的连接恢复。当前端口、未决
清单、worker 与 pending 运行分别由 :class:`InstrumentPortManager`、
:class:`InstrumentWorkerManager` 和 :class:`RunSessionState` 唯一持有；这里只保存
对这些 owner 的显式引用及必要的页面反馈回调，不复制资源或运行事实。

运行最终化与 pending 补偿仍归 :class:`RunFinalizationTransaction`。本模块通过
窄回调请求该事务执行唯一补偿入口，避免出现第二个提交或撤销路径。
"""

from __future__ import annotations

from typing import Any, Callable

from .instrument_port_lifecycle import InstrumentPortManager
from .instrument_worker_manager import InstrumentWorkerManager
from .run_flow_state import RunFlowState
from .run_session_state import RunSessionState


class InstrumentSession:
    """仪器资源事务入口；协调器保留稳定 API 作为兼容门面。"""

    def __init__(
        self,
        *,
        ports: InstrumentPortManager,
        workers: InstrumentWorkerManager,
        session: RunSessionState,
        controller: Any,
        log: Callable[[str], Any],
        warn: Callable[[str, str], Any],
        state_provider: Callable[[], RunFlowState],
        set_state: Callable[[RunFlowState], Any],
        measurement_is_active: Callable[[], bool],
        refuse_while_measuring: Callable[[str], bool],
        run_status_text: Callable[[], str],
        run_status_changed: Callable[[str], Any],
        abandon_pending_run: Callable[[], bool],
        abort_finalization: Callable[[str], bool],
        notify_recovery_settled: Callable[[], Any],
        notify_finalization_settled: Callable[[], Any],
    ) -> None:
        callbacks = {
            "log": log,
            "warn": warn,
            "state_provider": state_provider,
            "set_state": set_state,
            "measurement_is_active": measurement_is_active,
            "refuse_while_measuring": refuse_while_measuring,
            "run_status_text": run_status_text,
            "run_status_changed": run_status_changed,
            "abandon_pending_run": abandon_pending_run,
            "abort_finalization": abort_finalization,
            "notify_recovery_settled": notify_recovery_settled,
            "notify_finalization_settled": notify_finalization_settled,
        }
        for name, callback in callbacks.items():
            if not callable(callback):
                raise TypeError(f"仪器资源会话必须显式注入 {name}")
        self._ports = ports
        self._workers = workers
        self._session = session
        self._controller = controller
        self._log = log
        self._warn = warn
        self._state_provider = state_provider
        self._set_state = set_state
        self._measurement_is_active = measurement_is_active
        self._refuse_while_measuring = refuse_while_measuring
        self._run_status_text = run_status_text
        self._run_status_changed = run_status_changed
        self._abandon_pending_run = abandon_pending_run
        self._abort_finalization = abort_finalization
        self._notify_recovery_settled = notify_recovery_settled
        self._notify_finalization_settled = notify_finalization_settled

    def adopt_worker_unreleased_port(self) -> bool:
        """按连接、恢复、测量顺序收管 worker 未确认关闭的端口。"""
        connection_adopted = self._workers.adopt_worker_port(
            self._workers.connection_worker
        )
        recovery_adopted = self._workers.adopt_worker_port(
            self._workers.recovery_worker
        )
        measurement_adopted = self._workers.adopt_worker_port(
            getattr(self._controller, "current_worker", None)
        )
        return connection_adopted or recovery_adopted or measurement_adopted

    def accept_instrument_controller(
        self, controller: Any, *, run: Any = None
    ) -> bool:
        """验证并提交一个新端口；不负责释放旧端口或提交运行。"""
        if controller is None:
            self._log("仪器连接没有返回端口")
            return False
        source_run = self._session.prepared_run if run is None else run
        if self._ports.current_port is not None:
            self._log("端口交接前仍持有旧端口；拒绝覆盖，请先释放旧端口")
            # 新端口已由连接线程打开：不接管就必须关闭，不能让它泄漏。
            self._ports.close_port(controller, run=source_run)
            return False
        try:
            self._controller.set_measurement_port(controller)
        except RuntimeError as failure:
            self._log(f"注入测量端口失败: {failure}")
            self._ports.close_port(controller, run=source_run)
            return False
        if not self._ports.install_port(controller, run=source_run):
            self._ports.close_port(controller, run=source_run)
            return False
        return True

    def release_instrument_port(self) -> bool:
        """释放当前端口；已连接运行随结果进入需重连或人工清理。"""
        if self._measurement_is_active():
            self._log("测量线程尚未收尾，保留仪器端口")
            return False
        port = self._ports.take_current_port()
        if port is None:
            return True
        self.detach_measurement_port()
        released = self._ports.close_port(port)
        if self._state_provider() is RunFlowState.CONNECTED:
            self._set_state(
                RunFlowState.RECONNECT_REQUIRED
                if released
                else RunFlowState.MANUAL_CLEANUP_REQUIRED
            )
        return released

    def release_instrument_for_new_run(self) -> bool:
        """切换运行前释放已连接端口；失败时保留未决引用并返回 ``False``。"""
        if self._measurement_is_active():
            self._log("测量线程尚未收尾，保留仪器端口")
            return False
        port = self._ports.take_current_port()
        if port is None:
            return True
        self.detach_measurement_port()
        if not self._ports.close_port(port):
            return False
        self._log("已释放上一次连接的仪器端口；请重新连接仪器")
        return True

    def detach_measurement_port(self) -> None:
        """让 controller 不再持有已释放的端口；测量期间保留引用待线程收尾。"""
        try:
            self._controller.set_measurement_port(None)
        except RuntimeError:
            self._log("测量运行中，暂不解除已释放端口的引用")

    def start_instrument_recovery(self) -> bool:
        """按未决端口的唯一冻结来源重建会话，并在新会话上完成安全清理。"""
        if (
            self._state_provider() is not RunFlowState.MANUAL_CLEANUP_REQUIRED
            or not self._ports.has_unreleased_ports()
        ):
            self._log("当前没有需要恢复连接的未决仪器清理")
            return False
        if self._refuse_while_measuring("恢复仪器连接失败"):
            return False
        if self._workers.connection_worker is not None or self._workers.running():
            self._warn(
                "恢复仪器连接失败",
                "仪器线程仍在运行或尚未收尾；请等待当前操作结束后重试",
            )
            return False
        run, unambiguous = self._ports.recovery_run_candidate()
        if run is None or not unambiguous:
            self._warn(
                "恢复仪器连接失败",
                "未决端口没有唯一且明确的冻结运行来源；请先重试清理或人工确认设备身份",
            )
            return False
        if not self._workers.start_recovery(run):
            return False
        self._run_status_changed(self._run_status_text())
        return True

    def on_instrument_recovery_finished(
        self, recovery_error: str, recovered_run: Any
    ) -> None:
        """真实线程退出后应用恢复事实，并通知窗口解除恢复中的展示状态。"""
        try:
            self.apply_instrument_recovery_finished(recovery_error, recovered_run)
        finally:
            self._notify_recovery_settled()

    def apply_instrument_recovery_finished(
        self, recovery_error: str, recovered_run: Any
    ) -> None:
        """接收恢复 worker 的清理事实；pending 仍交最终化事务补偿。"""
        if recovery_error:
            self._set_state(RunFlowState.MANUAL_CLEANUP_REQUIRED)
            self._log("恢复仪器连接后仍未完成清理: " + recovery_error)
            self._warn("恢复仪器连接失败", recovery_error)
            self._run_status_changed(self._run_status_text())
            return
        # 只清除本次恢复验证过的同一冻结运行；其他运行或来源不明继续阻断。
        if not self._ports.release_stale_ports_after_recovery(recovered_run):
            self._set_state(RunFlowState.MANUAL_CLEANUP_REQUIRED)
            self._warn(
                "恢复仪器连接失败",
                "仍有未决端口不属于本次验证的冻结运行；已保留清理阻断",
            )
            self._run_status_changed(self._run_status_text())
            return
        if not self._abandon_pending_run():
            self._set_state(RunFlowState.MANUAL_CLEANUP_REQUIRED)
            self._run_status_changed(self._run_status_text())
            return
        self._set_state(
            RunFlowState.RECONNECT_REQUIRED
            if self._session.prepared_run is not None
            else RunFlowState.CONFIGURING
        )
        self._log("仪器连接已恢复并完成安全清理；当前运行保留，未恢复测量")
        self._run_status_changed(self._run_status_text())

    def retry_unreleased_ports(self) -> bool:
        """重试未决端口清理；清理成功后才请求最终化事务放弃 pending。"""
        if self._workers.running():
            return False
        if (
            not self._ports.has_unreleased_ports()
            and self._session.pending_run is None
        ):
            return self._state_provider() is not RunFlowState.MANUAL_CLEANUP_REQUIRED
        cleaned = self._ports.retry_unreleased_ports()
        if (
            cleaned
            and self._state_provider() is RunFlowState.MANUAL_CLEANUP_REQUIRED
        ):
            if not self._abandon_pending_run():
                return False
            if self._session.prepared_run is not None:
                self._set_state(RunFlowState.RECONNECT_REQUIRED)
            else:
                self._set_state(RunFlowState.CONFIGURING)
        return cleaned

    def on_connection_unreported(self) -> None:
        """worker 只报告事实；最终化状态下的唯一补偿仍由最终化事务决定。"""
        if self._state_provider() is RunFlowState.FINALIZING:
            reason = (
                "用户取消连接"
                if self._session.connection_cancelling
                else "连接线程结束但未报告终态"
            )
            self._abort_finalization(reason)
            self._notify_finalization_settled()


__all__ = ["InstrumentSession"]
