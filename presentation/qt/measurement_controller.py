"""Coordinate GUI measurement worker lifecycles without owning hardware ports."""

from __future__ import annotations

import builtins
from dataclasses import replace
from typing import Any, Callable
from uuid import uuid4

from PySide6.QtCore import QCoreApplication, QEventLoop, QObject, Signal
from application.lifecycle import MeasurementRuntimeCoordinator, StopIntent
from application.lifecycle.measurement_runtime import (
    MeasurementLaunchIdentity,
    MeasurementTerminalFact,
    MeasurementTerminalSettlement,
)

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
    terminal_settled = Signal(object)
    resume_finished = Signal(object)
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
        resume_worker_factory: Callable[..., Any] | None = None,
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
        if resume_worker_factory is not None and not callable(resume_worker_factory):
            raise TypeError("resume_worker_factory 必须是可调用对象或 None")
        self._resume_worker_factory = resume_worker_factory
        self._log_sink = log_sink
        self.signals = _ControllerSignals()
        self._state = ControllerState()
        self._worker: Any = None
        self._active_run_id: str | None = None
        self._launch: MeasurementLaunchIdentity | None = None
        self._terminal_fact: MeasurementTerminalFact | None = None
        self._resume_payload: dict[str, Any] | None = None
        self._resume_result_seen = False
        self._resume_action_result = False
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
                "terminal": self._on_terminal,
                "identity_bound": self._on_identity_bound,
                "resume_result": self._on_resume_result,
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
        self._launch = None
        self._terminal_fact = None
        self._resume_payload = None
        self._resume_result_seen = False
        self._resume_action_result = False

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
            self._launch = MeasurementLaunchIdentity(
                mode=getattr(worker, "measurement_mode", None),
                run_id=self._active_run_id,
                stage=kind.value,
            )
            self._worker_lifecycle.bind(worker)
            self._set_state(kind, preparing.run())
            worker.start()
            return True
        except Exception as error:
            self._cleanup_worker()
            self._launch = None
            self._set_state(kind, preparing.fail(str(error) or error.__class__.__name__))
            # 阶段没有进入 worker，就不会有线程结束事件；端口必须在这里交给所有者
            # 按异常阶段关闭，不能留到下一阶段被当成可复用端口。先收尾再报错，避免
            # 用户确认错误对话框期间端口还开着。
            self.signals.stage_start_failed.emit(str(error) or error.__class__.__name__)
            self.signals.error.emit(str(error))
            return False

    def start_resume_cable_loss(
        self,
        *,
        gate: Any,
        request: Any,
        stage_task_id: str | None = None,
        mode: str | None = None,
    ) -> bool:
        """启动原页异步续测 worker；真实组合根未装配工厂时失败关闭。"""
        if self._shutdown_waiting:
            self.signals.rejected.emit("测量正在关闭，不能开始续测")
            return False
        if self.is_busy:
            self.signals.rejected.emit("已有测量正在运行")
            return False
        if self._resume_worker_factory is None:
            self.signals.error.emit("未装配续测 worker 工厂，拒绝执行原页续测")
            return False
        sid = stage_task_id or getattr(request, "stage_task_id", None)
        if not isinstance(sid, str) or not sid.strip():
            self.signals.error.emit("续测目标阶段任务标识缺失")
            return False
        normalized_sid = sid.strip()
        run_id = normalized_sid.split(":", 1)[0] if ":" in normalized_sid else None
        self._stop_intent = None
        self._runtime = MeasurementRuntimeCoordinator()
        self._launch = None
        self._terminal_fact = None
        self._resume_payload = None
        self._resume_result_seen = False
        self._resume_action_result = False
        preparing = MeasurementViewState(MeasurementKind.CABLE_LOSS).prepare()
        self._set_state(MeasurementKind.CABLE_LOSS, preparing)
        try:
            worker = self._resume_worker_factory(
                gate=gate,
                request=request,
                stage_task_id=normalized_sid,
                mode=mode,
            )
            if worker is None:
                raise ValueError("续测 worker 工厂未返回有效 worker")
            self._worker = worker
            self._active_run_id = run_id
            launch_mode = mode if mode in ("formal", "mock") else getattr(
                worker, "measurement_mode", None
            )
            self._launch = MeasurementLaunchIdentity(
                mode=launch_mode if launch_mode in ("formal", "mock") else None,
                run_id=run_id,
                stage="cable_loss",
                stage_task_id=normalized_sid,
                attempt_id=None,
            )
            self._worker_lifecycle.bind(worker)
            self._set_state(MeasurementKind.CABLE_LOSS, preparing.run())
            worker.start()
            return True
        except (OSError, RuntimeError, TypeError, ValueError, KeyError, LookupError) as error:
            self._cleanup_worker()
            self._launch = None
            self._set_state(
                MeasurementKind.CABLE_LOSS,
                preparing.fail(str(error) or error.__class__.__name__),
            )
            self.signals.error.emit(str(error) or error.__class__.__name__)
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

    def _on_identity_bound(self, payload: Any) -> None:
        """记录启动后真正绑定的阶段任务与尝试标识，供终态身份比对。"""
        if self._worker is None or self._launch is None:
            return
        stage_task_id = None
        attempt_id = None
        payload_mode = None
        payload_run_id = None
        payload_stage = None
        if isinstance(payload, (tuple, list)) and len(payload) == 2:
            stage_task_id, attempt_id = payload
        else:
            stage_task_id = getattr(payload, "stage_task_id", None)
            attempt_id = getattr(payload, "attempt_id", None)
            payload_mode = getattr(payload, "mode", None)
            payload_run_id = getattr(payload, "run_id", None)
            payload_stage = getattr(payload, "stage", None)
        launch = self._launch
        if payload_run_id not in (None, launch.run_id):
            return
        if payload_stage not in (None, launch.stage):
            return
        if payload_mode in ("formal", "mock") and launch.mode in (None, payload_mode):
            payload_mode = payload_mode
        else:
            payload_mode = None
        if stage_task_id is not None:
            if not isinstance(stage_task_id, str) or not stage_task_id.strip():
                return
            if launch.run_id and launch.stage and stage_task_id != f"{launch.run_id}:{launch.stage}":
                return
        mode = launch.mode
        if mode not in ("formal", "mock"):
            mode = payload_mode or getattr(self._worker, "measurement_mode", None)
        if attempt_id is not None:
            if not isinstance(attempt_id, int) or isinstance(attempt_id, bool):
                return
            if launch.attempt_id is not None and attempt_id < launch.attempt_id:
                # 迟到的旧尝试身份不得覆盖已确认的最新尝试。
                return
        self._launch = replace(
            launch,
            mode=mode if mode in ("formal", "mock") else launch.mode,
            stage_task_id=stage_task_id,
            attempt_id=attempt_id if attempt_id is not None else launch.attempt_id,
        )

    def _on_terminal(self, fact: Any) -> None:
        """接收 worker 提取的终态事实；必须与启动时绑定的完整身份一致。"""
        if not isinstance(fact, MeasurementTerminalFact):
            return
        if self._worker is None or self._state.kind is None or self._launch is None:
            return
        launch = self._launch
        expected_stage = self._state.kind.value
        if launch.stage != expected_stage or fact.stage != expected_stage:
            return
        if not launch.identity_matches(fact):
            return
        if self._terminal_fact is not None:
            return
        self._terminal_fact = fact

    def _emit_safely(self, signal: Any, *args: Any) -> None:
        """发出 Qt 信号；单个接收槽异常不得阻断续测收尾与所有权清理。"""
        try:
            signal.emit(*args)
        except builtins.Exception as error:
            if self._log_sink is not None:
                try:
                    self._log_sink(f"事件接收方处理失败: {error}")
                except builtins.Exception:
                    return

    def _apply_resume_terminal_state(
        self,
        view: MeasurementViewState | None,
        status: MeasurementStatus,
        *,
        error_text: str | None = None,
        stop_reason: str | None = None,
        message: str | None = None,
        progress: int | None = None,
    ) -> bool:
        """按分支做合法且幂等的终态迁移；非法路径降级为直接合法终态快照。"""
        if view is None or view.status.is_terminal:
            return False
        try:
            if status is MeasurementStatus.COMPLETED:
                if view.result is not None:
                    updated = view.finish(view.result)
                else:
                    changes: dict[str, Any] = {}
                    if message is not None:
                        changes["message"] = message
                    if progress is not None:
                        changes["progress"] = progress
                    updated = view.transition(MeasurementStatus.COMPLETED, **changes)
            elif status is MeasurementStatus.CANCELLED:
                updated = view.stop(stop_reason or "测量已停止")
            elif status is MeasurementStatus.FAILED:
                updated = view.fail(error_text or "测量失败")
            else:
                updated = view.transition(status, message=message or view.message)
        except (TypeError, ValueError):
            changes = {"status": status}
            if status is MeasurementStatus.COMPLETED:
                changes["progress"] = 100 if progress is None else progress
                if message is not None:
                    changes["message"] = message
            elif status is MeasurementStatus.CANCELLED:
                changes["stop_reason"] = stop_reason or "测量已停止"
            elif status is MeasurementStatus.FAILED:
                changes["error_text"] = error_text or "测量失败"
            else:
                changes["message"] = message or view.message
            updated = replace(view, **changes)
        try:
            self._set_state(view.kind, updated)
        except builtins.Exception as error:
            # _set_state 已先更新内部状态；接收槽异常不得阻断后续终态事件。
            if self._log_sink is not None:
                try:
                    self._log_sink(f"状态事件接收方处理失败: {error}")
                except builtins.Exception:
                    pass
        return True

    def _on_resume_result(self, payload: Any) -> None:
        """处理原页续测 worker 的结构化结果，并保持页面/终态观察者顺序一致。"""
        if not isinstance(payload, dict):
            return
        if self._worker is None or self._state.kind is not MeasurementKind.CABLE_LOSS:
            return
        if self._resume_result_seen:
            return
        self._resume_result_seen = True
        stored = dict(payload)
        self._resume_payload = stored
        try:
            self._handle_resume_result_payload(stored)
        finally:
            # 非线程 worker 在此立即结算并解除所有权；真实 QThread 由线程退出
            # 信号统一结算，即使前述槽异常也不得漏掉这里的清理。
            self._cleanup_if_non_threaded()

    def _handle_resume_result_payload(self, stored: dict[str, Any]) -> None:
        kind = str(stored.get("kind") or "")
        outcome = stored.get("outcome")
        message = str(stored.get("error") or stored.get("reason") or "").strip()
        if kind == "completed":
            result_value = getattr(outcome, "measurement_result", None)
            if result_value is not None:
                try:
                    self._on_result(result_value)
                except (TypeError, ValueError) as error:
                    if self._log_sink is not None:
                        self._log_sink(f"续测结果无法更新页面: {error}")
            view = self._state.view_state
            if view is not None and not view.status.is_terminal:
                reference = view.result
                if reference is not None:
                    self._apply_resume_terminal_state(
                        view, MeasurementStatus.COMPLETED, message=message or None
                    )
                else:
                    self._apply_resume_terminal_state(
                        view,
                        MeasurementStatus.COMPLETED,
                        message=message or "续测已完成并交付",
                        progress=100,
                    )
                self._emit_safely(self.signals.finished)
            self._emit_safely(self.signals.resume_finished, stored)
            return
        if kind == "waiting":
            reason = message or "路径 2 尚未确认接线，已保留断点等待重新确认"
            view = self._state.view_state
            self._apply_resume_terminal_state(
                view, MeasurementStatus.CANCELLED, stop_reason=reason, message=reason
            )
            self._emit_safely(self.signals.resume_finished, stored)
            return
        if kind == "stopped":
            reason = message or "用户停止"
            view = self._state.view_state
            self._apply_resume_terminal_state(
                view, MeasurementStatus.CANCELLED, stop_reason=reason, message=reason
            )
            self._emit_safely(self.signals.stopped, reason)
            self._emit_safely(self.signals.resume_finished, stored)
            return
        if kind == "failed":
            text = message or "续测失败"
            view = self._state.view_state
            self._apply_resume_terminal_state(
                view, MeasurementStatus.FAILED, error_text=text, message=text
            )
            self._emit_safely(self.signals.error, text)
            self._emit_safely(self.signals.resume_finished, stored)
            return
        if kind == "rejected":
            # 纯安全门拒绝/未进入会话生命周期：保留原任务可再次确认，不触发终态锁页。
            text = message or "续测安全门拒绝继续测量"
            view = self._state.view_state
            self._apply_resume_terminal_state(
                view, MeasurementStatus.FAILED, error_text=text, message=text
            )
            self._emit_safely(self.signals.resume_finished, stored)
            return
        # new_task / publish_recovery 等零测量尝试动作结果：是已处理的动作结果态，
        # 绝不是用户取消；不得发取消事实或触发端口终态结算。
        self._resume_action_result = kind in ("new_task", "publish_recovery")
        action_message = message or (
            "按新配置另建任务已完成"
            if kind == "new_task"
            else "发布/交付恢复已完成"
            if kind == "publish_recovery"
            else "续测动作已处理"
        )
        view = self._state.view_state
        self._apply_resume_terminal_state(
            view,
            MeasurementStatus.COMPLETED,
            message=action_message,
            progress=100 if kind in ("new_task", "publish_recovery") else None,
        )
        self._emit_safely(self.signals.resume_finished, stored)

    def _emit_terminal_settled(self) -> None:
        """线程退出后发出带启动身份与缺口判据的结算包；无事实也保留启动阶段。

        - 普通测量正常完成保持 A2 既有收尾，不发终态结算包；
        - 非线损 worker 的停止/失败不进入线损原页终态阻断/日志；
        - 续测 worker 在纯安全门拒绝（未进入会话/尝试生命周期且无未释放端口）时不结算；
          否则成功、等待、停止、失败都必须结算，缺事实同样 fail-closed。
        """
        worker = self._worker
        launch = self._launch
        fact = self._terminal_fact
        is_resume_worker = bool(getattr(worker, "is_resume_worker", False))
        kind = self._state.kind
        if is_resume_worker and self._resume_action_result:
            # 零测量尝试动作结果不是取消/停止；不得进入端口终态结算。
            self._terminal_fact = None
            self._launch = None
            return
        resume_requires = True
        if is_resume_worker:
            requires_attr = getattr(worker, "requires_terminal_settlement", None)
            if callable(requires_attr):
                resume_requires = bool(requires_attr())
            elif requires_attr is not None:
                resume_requires = bool(requires_attr)
            resume_requires = bool(resume_requires or fact is not None)
        if is_resume_worker and not resume_requires:
            self._terminal_fact = None
            self._launch = None
            return
        if not is_resume_worker:
            if kind is None or kind is not MeasurementKind.CABLE_LOSS:
                self._terminal_fact = None
                self._launch = None
                return
            if self._state.status is MeasurementStatus.COMPLETED and (
                fact is None or getattr(fact, "outcome", "") == "completed"
            ):
                self._terminal_fact = None
                self._launch = None
                return
        stage = (
            launch.stage
            if launch is not None and launch.stage
            else (fact.stage if fact is not None else None)
        )
        settlement = MeasurementTerminalSettlement(
            stage=stage,
            fact=fact,
            thread_exited=True,
            port_released=None,
            launch=launch,
        )
        self._terminal_fact = None
        self._launch = None
        self._emit_safely(self.signals.terminal_settled, settlement)

    def _on_thread_finished(self) -> None:
        if self._shutdown_waiting:
            return
        try:
            if self._state.is_active:
                text = "worker 线程结束但未报告终态"
                view = self._state.view_state
                self._apply_resume_terminal_state(
                    view, MeasurementStatus.FAILED, error_text=text, message=text
                )
                self._emit_safely(self.signals.error, text)
            # 线程已退出；先按 worker 仍归 controller 所有的身份结算端口，再解除
            # worker 所有权。否则 coordinator 无法认领 worker 尚未确认关闭的端口。
            self._emit_terminal_settled()
        finally:
            self._cleanup_worker()
            self._emit_safely(self.signals.thread_finished)

    def _cleanup_if_non_threaded(self) -> None:
        if self._worker_lifecycle.thread_signal is None:
            had_worker = self._worker is not None
            try:
                if had_worker:
                    self._emit_terminal_settled()
            finally:
                self._cleanup_worker()
                if had_worker:
                    self._emit_safely(self.signals.thread_finished)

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
                    self._emit_terminal_settled()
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
