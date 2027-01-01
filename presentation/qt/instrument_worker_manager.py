"""连接与恢复 worker 的生命周期所有权。

:class:`InstrumentWorkerManager` 唯一持有连接/恢复线程引用、信号生命周期绑定和清理
状态。它只请求端口收管、关闭未交接端口或最终化补偿，不决定运行状态、pending 所有权
和业务补偿结果；这些事务仍由协调器负责。

真实 ``QThread.finished`` 与业务 ``signals.finished`` 始终分开绑定。主动停止先等待
线程退出并丢弃已排队业务信号，再收尾资源，绝不先消费排队的连接结果。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QObject

from .worker_lifecycle import WorkerLifecycleCoordinator


class InstrumentWorkerManager:
    """集中管理连接与恢复 worker；通过回调把清理事实交回事务协调器。"""

    def __init__(
        self,
        *,
        connection_worker_factory: Callable[[Any], Any],
        recovery_worker_factory: Callable[[Any], Any],
        log: Callable[[str], Any],
        warn: Callable[[str, str], Any],
        adopt_unreleased_port: Callable[..., None],
        close_handoff_port: Callable[..., Any],
        on_connection_unreported: Callable[[], None],
        on_recovery_finished: Callable[[str, Any], None],
    ) -> None:
        callbacks = {
            "connection_worker_factory": connection_worker_factory,
            "recovery_worker_factory": recovery_worker_factory,
            "log": log,
            "warn": warn,
            "adopt_unreleased_port": adopt_unreleased_port,
            "close_handoff_port": close_handoff_port,
            "on_connection_unreported": on_connection_unreported,
            "on_recovery_finished": on_recovery_finished,
        }
        for name, callback in callbacks.items():
            if not callable(callback):
                raise TypeError(f"仪器 worker 管理器必须显式注入 {name}")
        self._connection_worker_factory = connection_worker_factory
        self._recovery_worker_factory = recovery_worker_factory
        self._log = log
        self._warn = warn
        self._adopt_unreleased_port = adopt_unreleased_port
        self._close_handoff_port = close_handoff_port
        self._on_connection_unreported = on_connection_unreported
        self._on_recovery_finished = on_recovery_finished

        self._connection_worker: Any = None
        self._connection_thread_lifecycle: WorkerLifecycleCoordinator | None = None
        self._connection_cleanup: Callable[[], None] | None = None
        self._connection_cleanup_pending = False
        # 停止意图必须跨 wait 超时保留；不能在 finally 中恢复结果投递。
        self._connection_shutdown_requested = False
        self._recovery_worker: Any | None = None
        self._recovery_run: Any = None
        self._recovery_lifecycle: WorkerLifecycleCoordinator | None = None
        self._recovery_error = ""
        self._recovery_succeeded = False
        self._recovery_terminal_reported = False

    # ---- 迁移期兼容门面 ----

    @property
    def connection_worker(self) -> Any:
        return self._connection_worker

    @connection_worker.setter
    def connection_worker(self, worker: Any) -> None:
        self._connection_worker = worker

    @property
    def connection_worker_factory(self) -> Callable[[Any], Any]:
        return self._connection_worker_factory

    @connection_worker_factory.setter
    def connection_worker_factory(self, factory: Callable[[Any], Any]) -> None:
        if not callable(factory):
            raise TypeError("连接 worker 工厂必须是可调用对象")
        self._connection_worker_factory = factory

    @property
    def recovery_worker_factory(self) -> Callable[[Any], Any]:
        return self._recovery_worker_factory

    @recovery_worker_factory.setter
    def recovery_worker_factory(self, factory: Callable[[Any], Any]) -> None:
        if not callable(factory):
            raise TypeError("恢复 worker 工厂必须是可调用对象")
        self._recovery_worker_factory = factory

    @property
    def connection_thread_lifecycle(self) -> WorkerLifecycleCoordinator | None:
        return self._connection_thread_lifecycle

    @property
    def connection_cleanup(self) -> Callable[[], None] | None:
        return self._connection_cleanup

    @connection_cleanup.setter
    def connection_cleanup(self, cleanup: Callable[[], None] | None) -> None:
        self._connection_cleanup = cleanup

    @property
    def connection_cleanup_pending(self) -> bool:
        return self._connection_cleanup_pending

    @property
    def connection_shutdown_requested(self) -> bool:
        """当前或最近一次停止是否仍要求丢弃连接结果。"""
        return self._connection_shutdown_requested

    @property
    def recovery_worker(self) -> Any | None:
        return self._recovery_worker

    @property
    def recovery_error(self) -> str:
        return self._recovery_error

    # ---- 连接 worker ----

    def prepare_connection(self) -> bool:
        """启动前收尾旧 worker；清理失败时保留引用并拒绝本次连接。"""
        if self._connection_cleanup_pending:
            self._warn(
                "仪器连接失败",
                "上一次连接 worker 尚未完成清理；请重试关闭窗口后再连接",
            )
            return False
        if self._connection_worker is not None:
            worker = self._connection_worker
            if worker.isRunning():
                self._warn("仪器连接失败", "旧连接 worker 仍在运行；请先停止并完成清理")
                return False
            try:
                cleaned = self.cleanup_connection(worker, thread_exited=True)
            except Exception as failure:  # noqa: BLE001 - 清理失败必须保留旧 worker
                self._log(f"启动新连接前的旧 worker 清理异常: {failure}")
                cleaned = False
            if not cleaned:
                self._connection_cleanup_pending = True
                self._warn("仪器连接失败", "旧连接 worker 清理未完成，已保留资源供重试")
                return False
        return True

    def start_connection(
        self,
        run: Any,
        bind_signals: Callable[[Any], Callable[[], None]] | None = None,
    ) -> bool:
        """创建、绑定并启动连接 worker；失败时保留未能收尾的资源供重试。"""
        if not self.prepare_connection():
            return False

        worker = None
        try:
            worker = self._connection_worker_factory(run)
            if worker is None:
                raise RuntimeError("连接 worker 未创建")
            # 先保存身份，绑定失败时才能按同一入口清理；真线程结束与五类业务
            # 信号分开管理，不能拿业务 signals.finished 代替 QThread.finished。
            self._connection_worker = worker
            self._connection_shutdown_requested = False
            self._connection_cleanup_pending = False
            self._connection_thread_lifecycle = WorkerLifecycleCoordinator(
                {}, self._on_connection_thread_finished
            )
            self._connection_thread_lifecycle.bind(worker)
            cleanup = bind_signals(worker) if bind_signals is not None else None
            if cleanup is not None and not callable(cleanup):
                raise TypeError("连接信号绑定入口必须返回 cleanup 可调用对象")
            self._connection_cleanup = cleanup
            worker.start()
        except Exception as failure:  # noqa: BLE001 - worker 无法启动必须回到界面并保留资源
            failure_text = str(failure) or type(failure).__name__
            if worker is not None:
                try:
                    cleaned = self.cleanup_connection(worker, thread_exited=not worker.isRunning())
                except Exception as failure:  # noqa: BLE001 - 启动失败后仍须保留资源供重试
                    self._log(f"启动失败后的连接清理异常: {failure}")
                    cleaned = False
                # 线程结束绑定已失效；失败时保留 worker 与业务 cleanup，由停止/
                # 关窗入口重试，不能用异常中断最终化事务补偿。
                if not cleaned:
                    self._connection_cleanup_pending = True
                    self._log("启动失败后连接资源未完成清理，保留 worker 供停止重试")
            self._log(f"无法启动仪器连接: {failure_text}")
            self._warn("仪器连接失败", f"无法启动仪器连接: {failure_text}")
            return False
        return True

    def cleanup_connection(
        self,
        worker: Any,
        *,
        report_unreported: bool = False,
        thread_exited: bool = False,
    ) -> bool:
        """线程确认退出后的唯一收尾入口；端口所有权先于 Qt 对象所有权。

        顺序固定为：收管 unreleased port → 取走并关闭未提交 handoff → unbind →
        清引用/cleanup → deleteLater → 请求未报告终态补偿。返回 ``False`` 时线程
        仍未退出，调用方必须保留 binding 与 worker 引用供重试。
        """
        if worker is not self._connection_worker:
            return True
        if not thread_exited and worker.isRunning():
            return False
        self.adopt_worker_port(worker)
        take_port = getattr(type(worker), "take_handoff_port", None)
        port = take_port(worker) if take_port is not None else None
        if port is not None:
            # 已提交端口由 instrument_ctrl 持有，不在 worker 中，绝不会误关。
            self._close_handoff_port(port, run=getattr(worker, "prepared_run", None))
        cleanup = self._connection_cleanup
        lifecycle = self._connection_thread_lifecycle
        cleaned = False
        try:
            if cleanup is not None:
                cleanup()
            cleaned = True
        finally:
            if lifecycle is not None:
                lifecycle.disconnect()
            if not cleaned:
                self._connection_cleanup_pending = True
        self._connection_cleanup_pending = False
        self._connection_cleanup = None
        self._connection_thread_lifecycle = None
        self._connection_worker = None
        self._connection_shutdown_requested = False
        if isinstance(worker, QObject):
            worker.deleteLater()
        # 必须先解除管理器对 worker 的持有，补偿路径才能证明端口已收管。
        if report_unreported:
            self._on_connection_unreported()
        return True

    def request_connection_stop(self) -> bool:
        """只请求连接线程取消；是否提交或补偿由协调器的取消标志决定。"""
        worker = self._connection_worker
        if worker is None:
            return False
        # 普通取消不接管同步关窗的 wait/retry；保留真实 finished 回调，
        # 即使线程已经退出但信号仍在 GUI 队列，也由它统一收管端口并通知页面。
        worker.stop()
        return True

    def adopt_worker_port(self, worker: Any) -> bool:
        """把 worker 的未确认端口交给端口管理器，避免旧线程误取新线程资源。"""
        port = vars(worker).get("unreleased_port") if worker is not None else None
        if port is None:
            return False
        if getattr(worker, "is_resume_worker", False) is True and (
            getattr(worker, "owns_measurement_port", None) is not True
        ):
            # 借入/外部注入会话的端口不归协调器所有：绝不进入未决清理或重试关闭。
            worker.unreleased_port = None
            self._log("续测 worker 携带借入会话端口；不纳入协调器重试清理")
            return False
        self._adopt_unreleased_port(port, run=getattr(worker, "prepared_run", None))
        worker.unreleased_port = None
        self._log("工作线程未能确认关闭仪器端口；已登记为未决清理")
        return True

    def _on_connection_thread_finished(self) -> None:
        """只由真正的 QThread.finished 触发正常收尾。"""
        if self._connection_shutdown_requested:
            return
        worker = self._connection_worker
        if worker is not None:
            self.cleanup_connection(worker, report_unreported=True, thread_exited=True)

    # ---- 恢复 worker ----

    def start_recovery(self, run: Any) -> bool:
        """启动只恢复连接并清理、不交接端口的恢复 worker。"""
        if self._recovery_worker is not None or self._connection_worker is not None:
            self._warn("恢复仪器连接失败", "旧仪器 worker 尚未完成收尾，不能覆盖其引用")
            return False
        worker = None
        try:
            worker = self._recovery_worker_factory(run)
            if worker is None:
                raise RuntimeError("恢复 worker 未创建")
            self._recovery_worker = worker
            self._recovery_run = run
            self._recovery_error = ""
            self._recovery_succeeded = False
            self._recovery_terminal_reported = False
            self._recovery_lifecycle = WorkerLifecycleCoordinator(
                {
                    "result": self._on_recovery_result,
                    "error": self._on_recovery_error,
                    "stopped": self._on_recovery_stopped,
                    "finished": self._on_recovery_business_finished,
                    "message": self._log,
                },
                lambda: self._on_recovery_thread_finished(worker),
            )
            self._recovery_lifecycle.bind(worker)
            worker.start()
        except Exception as error:  # noqa: BLE001 - 启动失败必须回到界面并丢弃失效绑定
            lifecycle, self._recovery_lifecycle = self._recovery_lifecycle, None
            if lifecycle is not None:
                lifecycle.disconnect()
            if worker is not None:
                self.adopt_worker_port(worker)
                if isinstance(worker, QObject):
                    worker.deleteLater()
            self._recovery_worker = None
            self._recovery_run = None
            self._recovery_error = str(error) or type(error).__name__
            self._warn("恢复仪器连接失败", self._recovery_error)
            return False
        self._log("开始恢复仪器连接；仅重建会话并清理，不恢复测量")
        return True

    def _on_recovery_result(self, succeeded: object) -> None:
        if self._recovery_worker is not None:
            self._recovery_succeeded = succeeded is True
            self._recovery_error = "" if self._recovery_succeeded else "仪器恢复结果无法判定"

    def _on_recovery_error(self, message: str) -> None:
        if self._recovery_worker is not None:
            self._recovery_succeeded = False
            self._recovery_error = message

    def _on_recovery_stopped(self, reason: str) -> None:
        if self._recovery_worker is not None:
            self._recovery_succeeded = False
            self._recovery_error = f"恢复连接已取消: {reason}"

    def _on_recovery_business_finished(self) -> None:
        """业务完成只记录事实；资源与线程收尾必须等真实 QThread.finished。"""
        self._recovery_terminal_reported = True

    def _on_recovery_thread_finished(self, worker: Any) -> None:
        if worker is self._recovery_worker and not worker.isRunning():
            self.finish_recovery(worker, notify=True)

    def finish_recovery(self, worker: Any | None = None, *, notify: bool = True) -> None:
        """真实线程退出后的唯一恢复收尾入口；先接管端口，再释放 Qt 对象。"""
        worker = self._recovery_worker if worker is None else worker
        if worker is None or worker is not self._recovery_worker or worker.isRunning():
            return
        self.adopt_worker_port(worker)
        if not self._recovery_terminal_reported:
            # 异常路径没有业务 finished；只消费线程对象写入的最终事实。
            self._recovery_error = (
                getattr(worker, "error_message", "") or self._recovery_error
            )
            self._recovery_succeeded = bool(
                getattr(worker, "succeeded", False)
            ) and not self._recovery_error
        if not self._recovery_succeeded and not self._recovery_error:
            self._recovery_error = "仪器恢复线程未返回明确的安全清理结果"
        lifecycle, self._recovery_lifecycle = self._recovery_lifecycle, None
        if lifecycle is not None:
            lifecycle.disconnect()
        run, self._recovery_run = self._recovery_run, None
        self._recovery_worker = None
        if isinstance(worker, QObject):
            worker.deleteLater()
        if notify:
            self._on_recovery_finished(self._recovery_error, run)

    # ---- 统一停止与查询 ----

    def running(self) -> bool:
        return any(
            worker is not None and worker.isRunning()
            for worker in (self._connection_worker, self._recovery_worker)
        )

    def has_worker(self) -> bool:
        return self._connection_worker is not None or self._recovery_worker is not None

    def has_unadopted_ports(self) -> bool:
        """是否仍有 worker 持有尚未交给端口管理器的端口引用。"""
        for worker in (self._connection_worker, self._recovery_worker):
            if worker is None:
                continue
            if vars(worker).get("unreleased_port") is not None:
                return True
            if vars(worker).get("_handoff_port") is not None:
                return True
        return False

    def stop(self, timeout_ms: int = 5000) -> bool:
        """有界停止；主动停止不消费已排队业务信号，超时保留绑定供重试。"""
        worker = self._connection_worker
        recovery = self._recovery_worker
        if worker is None and recovery is None:
            return True
        if worker is not None:
            self._connection_shutdown_requested = True
        if worker is not None:
            worker.stop()
            if not worker.wait(timeout_ms):
                self._log("仪器连接线程未能在关闭期限内停止")
                return False
            if not self.cleanup_connection(
                worker, report_unreported=True, thread_exited=True
            ):
                return False
        if recovery is not None:
            recovery.stop()
            if not recovery.wait(timeout_ms):
                self._log("仪器恢复线程未能在关闭期限内停止")
                return False
            # 停止后只信线程对象中的最终事实，不处理 GUI 队列里迟到的 result。
            self._recovery_error = (
                getattr(recovery, "error_message", "") or self._recovery_error
            )
            self._recovery_succeeded = bool(
                getattr(recovery, "succeeded", False)
            ) and not self._recovery_error
            self.finish_recovery(recovery, notify=True)
        return True


__all__ = ["InstrumentWorkerManager"]
