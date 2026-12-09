"""Coordinate GUI measurement worker lifecycles without owning hardware ports."""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Callable
from uuid import uuid4

from PySide6.QtCore import QCoreApplication, QEventLoop, QObject, Signal
from application.lifecycle import MeasurementRuntimeCoordinator, StopIntent

from .measurement_controller_contract import (
    ControllerState,
    MeasurementCommand,
    WorkerFactories,
)
from .measurement_state import (
    MeasurementKind,
    MeasurementResultReference,
    MeasurementStatus,
    MeasurementViewState,
)
from .worker_lifecycle import WorkerLifecycleCoordinator


class _ControllerSignals(QObject):
    """Qt signals keep page callbacks on their receiver's Qt thread."""

    progress = Signal(int)
    recovery_progress = Signal(object)
    message = Signal(str)
    data_update = Signal(object)
    result = Signal(object)
    archival = Signal(object)
    finished = Signal()
    stopped = Signal(str)
    error = Signal(str)
    step_pause = Signal(str)
    rejected = Signal(str)
    state_changed = Signal(object)
    thread_finished = Signal()
    stage_start_failed = Signal(str)

    def __init__(self) -> None:
        super().__init__()


class MeasurementController:
    """Own measurement workers and expose a stable, framework-neutral event API."""

    def __init__(
        self,
        worker_factories: WorkerFactories,
        config_path_provider: Callable[[], str],
        *,
        measurement_port: Any = None,
        log_sink: Callable[[str], Any] | None = None,
    ) -> None:
        """Create a controller.

        ``config_path_provider`` is the runtime configuration authority.  The
        path carried by a page command is retained as page input metadata, but
        is intentionally replaced by the provider value before worker
        construction so stale page input cannot select another run.

        The command's ``prepared_run`` (the configuration-phase run contract) is
        forwarded unchanged to the worker factory, so measurements started from
        a page reuse the frozen run instead of re-preparing from GUI state.

        仿真运行与正式运行共用同一张工厂表：读数来源由协调器注入的端口决定，
        controller 不区分“模拟/正式”两种执行模式。
        """
        self._worker_factories = dict(worker_factories)
        self._config_path_provider = config_path_provider
        self._measurement_port = measurement_port
        self._log_sink = log_sink
        self.signals = _ControllerSignals()
        self._state = ControllerState()
        self._worker: Any = None
        self._active_run_id: str | None = None
        self._worker_lifecycle = WorkerLifecycleCoordinator(
            {
                "progress": self._on_progress,
                "recovery_progress": self._on_recovery_progress,
                "message": self._on_message,
                "data_update": self.signals.data_update.emit,
                "result": self._on_result,
                "archival": self._on_archival,
                "finished": self._on_finished,
                "stopped": self._on_stopped,
                "error": self._on_error,
                "step_pause": self._on_step_pause,
            },
            self._on_thread_finished,
        )
        self._shutdown_waiting = False
        self._stop_intent: StopIntent | None = None
        self._runtime = MeasurementRuntimeCoordinator()

    @property
    def state(self) -> ControllerState:
        return self._state

    @property
    def active_run_id(self) -> str | None:
        """当前活动测量身份；终态或启动失败后不提供旧 run 身份。"""
        return self._active_run_id if self._state.is_active else None

    @property
    def current_worker(self) -> Any:
        """当前活动 worker；仅供生命周期诊断，不转移 worker 所有权。"""
        return self._worker

    @property
    def is_busy(self) -> bool:
        """业务已到终态，但尚未收完线程时，端口仍不能交接。"""
        return self._state.is_active or self._worker is not None

    def set_measurement_port(self, measurement_port: Any) -> None:
        """更新由 GUI/runtime 注入的当前测量端口引用。"""
        if self.is_busy:
            raise RuntimeError("测量运行期间不能替换测量端口")
        self._measurement_port = measurement_port

    def start_cable_loss(self, command: MeasurementCommand) -> bool:
        return self._start(MeasurementKind.CABLE_LOSS, command)

    def start_driver_mapping(self, command: MeasurementCommand) -> bool:
        return self._start(MeasurementKind.DRIVER_MAPPING, command)

    def start_amplifier(self, command: MeasurementCommand) -> bool:
        return self._start(MeasurementKind.AMPLIFIER, command)

    def _start(self, kind: MeasurementKind, command: MeasurementCommand) -> bool:
        if not isinstance(command, MeasurementCommand):
            raise TypeError("command 必须是 MeasurementCommand")
        if self._shutdown_waiting:
            self.signals.rejected.emit("测量正在关闭，不能开始新的测量")
            return False
        if self.is_busy:
            self.signals.rejected.emit("已有测量正在运行")
            return False
        self._stop_intent = None
        self._runtime = MeasurementRuntimeCoordinator()

        preparing = MeasurementViewState(kind).prepare()
        self._set_state(kind, preparing)
        try:
            # 复用同一端口时，下一阶段开始前必须先确认上一阶段已安全结算。
            begin_stage = getattr(self._measurement_port, "begin_stage", None)
            if callable(begin_stage):
                begin_stage()
            if kind not in self._worker_factories:
                raise ValueError(f"未装配正式测量 worker 工厂: {kind.value}")
            factory = self._worker_factories[kind]
            config_path = self._config_path_provider()
            if not isinstance(config_path, str) or not config_path.strip():
                raise ValueError("配置路径提供者返回了空路径")
            effective_command = MeasurementCommand(
                config_path,
                command.prepared_run,
                options=command.options,
                cable_loss_path=command.cable_loss_path,
                driver_mapping_path=command.driver_mapping_path,
                cable_loss_digest=command.cable_loss_digest,
                driver_mapping_digest=command.driver_mapping_digest,
            )
            worker = factory(
                effective_command,
                measurement_port=self._measurement_port,
            )
            self._worker = worker
            self._active_run_id = effective_command.prepared_run.run_id
            self._worker_lifecycle.bind(worker)
            self._set_state(kind, preparing.run())
            worker.start()
            return True
        except Exception as error:
            self._cleanup_worker()
            self._set_state(kind, preparing.fail(str(error) or error.__class__.__name__))
            # 阶段没有进入 worker，就不会有线程结束事件；端口必须在这里交给所有者
            # 按异常阶段关闭，不能留到下一阶段被当成可复用端口。先收尾再报错，避免
            # 用户确认错误对话框期间端口还开着。
            self.signals.stage_start_failed.emit(str(error) or error.__class__.__name__)
            self.signals.error.emit(str(error))
            return False

    def _set_state(self, kind: MeasurementKind, view_state: MeasurementViewState) -> None:
        self._state = ControllerState(kind, view_state.status, view_state)
        self.signals.state_changed.emit(self._state)

    def _update_view(self, **changes: Any) -> None:
        view = self._state.view_state
        if view is None:
            return
        updated = replace(view, **changes) if view.status in {
            MeasurementStatus.WAITING_FOR_CONTINUE,
            MeasurementStatus.STOPPING,
        } else view.transition(view.status, **changes)
        self._set_state(self._state.kind, updated)

    def _on_progress(self, value: int) -> None:
        if self._state.view_state is not None and self._state.status is MeasurementStatus.RUNNING:
            self._update_view(progress=max(0, min(100, int(value))))
        self.signals.progress.emit(value)

    def _on_recovery_progress(self, event: Any) -> None:
        if event.run_id != self._active_run_id:
            return
        if self._state.kind is not MeasurementKind.AMPLIFIER:
            return
        if self._state.status in (MeasurementStatus.RUNNING, MeasurementStatus.STOPPING):
            self.signals.recovery_progress.emit(event)

    def _on_message(self, text: str) -> None:
        if self._log_sink is not None:
            self._log_sink(text)
        if self._state.view_state is not None and not self._state.status.is_terminal:
            self._update_view(message=text)
        self.signals.message.emit(text)

    def _on_result(self, value: Any) -> None:
        kind = self._state.kind
        if kind is None:
            return
        reference = MeasurementResultReference(str(uuid4()), kind, value)
        self._update_view(result=reference)
        self.signals.result.emit(reference)

    def _on_archival(self, outcome: Any) -> None:
        """转发自动归档结果；只转发与当前测量类型对应的阶段。

        页面据此生成用户文案和按钮状态，controller 不解释产物含义，也不读取文件。
        """
        stage = getattr(outcome, "stage", None)
        kind = self._state.kind
        if kind is None or stage != kind.value:
            return
        self.signals.archival.emit(outcome)

    def _on_step_pause(self, message: str) -> None:
        if self._state.kind is MeasurementKind.CABLE_LOSS and self._state.status is MeasurementStatus.RUNNING:
            view = self._state.view_state.wait_for_continue(message)
            self._set_state(MeasurementKind.CABLE_LOSS, view)
        self.signals.step_pause.emit(message)

    def _on_finished(self) -> None:
        view = self._state.view_state
        if view is not None and not view.status.is_terminal:
            decision = self._runtime.finished(view.result)
            if decision.status is not MeasurementStatus.COMPLETED:
                if decision.status is MeasurementStatus.CANCELLED:
                    self._set_state(view.kind, view.stop(decision.reason or "用户停止"))
                    self.signals.stopped.emit(decision.reason or "用户停止")
                else:
                    self._set_state(view.kind, view.fail(decision.error or "测量失败"))
                    self.signals.error.emit(decision.error or "测量失败")
                self._cleanup_if_non_threaded()
                return
            try:
                self._set_state(view.kind, view.finish(decision.result))
            except ValueError:
                self._set_state(view.kind, view.transition(MeasurementStatus.FAILED, error_text="worker 在非法状态下完成"))
                self.signals.error.emit("worker 在非法状态下完成")
        self.signals.finished.emit()
        self._cleanup_if_non_threaded()

    def _on_stopped(self, reason: str) -> None:
        view = self._state.view_state
        decision = self._runtime.stopped(reason)
        final_reason = decision.reason or (view.stop_reason if view is not None else None) or "用户停止"
        if view is not None and not view.status.is_terminal:
            if self._stop_intent is not None:
                final_reason = view.stop_reason or "用户停止"
            else:
                final_reason = reason or view.stop_reason or "用户停止"
            try:
                self._set_state(view.kind, view.stop(final_reason))
            except ValueError:
                self._set_state(view.kind, view.transition(MeasurementStatus.CANCELLED, stop_reason=final_reason))
        self.signals.stopped.emit(final_reason)
        self._cleanup_if_non_threaded()

    def _on_error(self, text: str) -> None:
        view = self._state.view_state
        if view is not None and not view.status.is_terminal:
            decision = self._runtime.failed(text)
            self._set_state(view.kind, view.fail(decision.error or "测量失败"))
        self.signals.error.emit(text)
        self._cleanup_if_non_threaded()

    def _on_thread_finished(self) -> None:
        if self._shutdown_waiting:
            return
        if self._state.is_active:
            text = "worker 线程结束但未报告终态"
            view = self._state.view_state
            if view is not None:
                try:
                    self._set_state(view.kind, view.fail(text))
                except ValueError:
                    pass
            self.signals.error.emit(text)
        self._cleanup_worker()
        self.signals.thread_finished.emit()

    def _cleanup_if_non_threaded(self) -> None:
        if self._worker_lifecycle.thread_signal is None:
            self._cleanup_worker()
            self.signals.thread_finished.emit()

    def _cleanup_worker(self) -> None:
        """只在启动失败、非线程 worker 完成、或线程退出已确认后解除所有权。"""
        worker = self._worker
        self._worker_lifecycle.disconnect()
        self._worker = None
        self._active_run_id = None
        if isinstance(worker, QObject):
            worker.deleteLater()

    def stop(self) -> bool:
        if not self._state.is_active or self._worker is None:
            self.signals.rejected.emit("当前没有可停止的测量")
            return False
        return self._request_stop()

    def _request_stop(self) -> bool:
        view = self._state.view_state
        reason = "用户停止"
        self._stop_intent = StopIntent.STOP
        self._runtime.request(StopIntent.STOP)
        if view is not None and view.status in {MeasurementStatus.RUNNING, MeasurementStatus.WAITING_FOR_CONTINUE, MeasurementStatus.PREPARING}:
            self._set_state(view.kind, view.stop(reason, stopping=True))
        try:
            self._worker.stop()
        except Exception as error:
            self._on_error(str(error) or error.__class__.__name__)
            return False
        return True

    def shutdown(self, timeout_ms: int = 5000) -> bool:
        """请求停止并在有限时间内等待 worker 退出。

        关闭窗口时不能无限期阻塞 Qt GUI 线程。若 worker 未在期限内退出，
        保留 worker 引用并返回 ``False``，由窗口拒绝关闭，等待后续重试。
        线程退出后只消费 worker 的真实终态信号；若没有任何终态信号，则登记失败，
        不能把停止请求本身当作成功停止。controller 不负责关闭外部注入的 measurement port。
        """
        if not isinstance(timeout_ms, int) or timeout_ms < 0:
            raise ValueError("timeout_ms 必须是非负整数")
        if self._shutdown_waiting:
            return False
        worker = self._worker
        if worker is None:
            return not self._state.is_active
        self._shutdown_waiting = True
        try:
            if self._state.is_active and not self._request_stop():
                return False
            if self._worker is not worker:
                return not self.is_busy
            wait = getattr(worker, "wait", None)
            if not callable(wait):
                return False
            completed = wait(timeout_ms)
            if not completed:
                self.signals.error.emit("测量线程未能在关闭期限内停止")
                return False

            # worker 的 stopped/error/finished 信号与 QThread.finished 一样采用 queued
            # 连接。等待线程退出后只消费必要的 Qt 事件，排除用户输入，避免关窗期间重入。
            if self._worker_lifecycle.thread_signal is not None:
                QCoreApplication.processEvents(
                    QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents
                )
            # 终态兜底必须能执行；等待期间的线程结束回调仍被上面的标志抑制。
            self._shutdown_waiting = False
            if self._worker is worker:
                if self._state.is_active:
                    # 线程确实已退出，但没有报告任何业务终态：这是失败，而不是成功停止。
                    self._on_thread_finished()
                else:
                    self._cleanup_worker()
                    self.signals.thread_finished.emit()
            return not self.is_busy
        finally:
            self._shutdown_waiting = False

    def continue_cable_loss_stage2(self) -> bool:
        if self._state.kind is not MeasurementKind.CABLE_LOSS or self._state.status is not MeasurementStatus.WAITING_FOR_CONTINUE or self._worker is None:
            self.signals.rejected.emit("线损测量当前不在等待二阶段继续状态")
            return False
        method = getattr(self._worker, "continue_stage2_measurement", None)
        if method is None:
            self.signals.rejected.emit("当前线损 worker 不支持二阶段继续")
            return False
        try:
            method()
        except Exception as error:
            self._on_error(str(error))
            return False
        view = self._state.view_state
        self._set_state(MeasurementKind.CABLE_LOSS, view.continue_running())
        return True


__all__ = ["MeasurementController"]
