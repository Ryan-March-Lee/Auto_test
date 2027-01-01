"""Qt-only thread adapters for application measurement use cases."""

from __future__ import annotations

from datetime import datetime
from dataclasses import replace
from threading import Event, Lock
from types import SimpleNamespace
import time

from PySide6.QtCore import QThread, QObject, Signal

from application.ports.cancellation import CancellationToken, MeasurementCancelled
from application.errors import AutoTestError
from application.lifecycle.measurement_runtime import (
    MeasurementLaunchIdentity,
    build_measurement_completion_fact,
    build_measurement_terminal_fact,
)
from infrastructure.logging.app_logging import get_logger
from .run_contract import require_prepared_run

logger = get_logger(__name__)


def _close_errors(result) -> list[BaseException]:
    """把 ``close_all()`` 的返回值收敛成错误列表（``None`` 视为已关闭）。"""
    if result is None:
        return []
    if isinstance(result, BaseException):
        return [result]
    try:
        items = tuple(result)
    except TypeError:
        return [RuntimeError(f"端口关闭返回了无法判定的结果: {result!r}")]
    return [
        item if isinstance(item, BaseException) else RuntimeError(str(item))
        for item in items
        if item is not None
    ]


class WorkerSignals(QObject):
    finished = Signal()
    error = Signal(str)
    stopped = Signal(str)
    result = Signal(object)
    # 结构化归档结果（application.dto.archival.ArchivalOutcome）；未启用自动归档时不发。
    archival = Signal(object)
    progress = Signal(int)
    recovery_progress = Signal(object)
    message = Signal(str)
    data_update = Signal(dict)
    step_pause = Signal(str)
    terminal = Signal(object)
    identity_bound = Signal(object)
    resume_result = Signal(object)


class BaseWorker(QThread):
    """Common Qt lifecycle and cancellation adapter."""

    def __init__(self) -> None:
        super().__init__()
        # signals 与 worker 同线程创建，C++ 所有权归 worker；Qt queued
        # connection 负责把业务事件投递到 GUI，不能把 signals move 到工作线程。
        self.signals = WorkerSignals(self)
        self._service = None
        # 唯一跨线程停止意图：stop() 只设置令牌，不调用服务或执行清理。
        self._cancellation_token = CancellationToken()
        # Construction compensation can fail after opening a port. Keep that
        # reference alive until the coordinator adopts it for manual cleanup.
        self.unreleased_port = None

    @property
    def service(self):
        return self._service

    @property
    def cancellation_token(self) -> CancellationToken:
        return self._cancellation_token

    @property
    def stop_reason(self) -> str:
        return self._cancellation_token.reason or "用户停止"

    @property
    def _stop_requested(self) -> bool:
        return self._cancellation_token.is_cancelled

    def stop(self) -> None:
        """请求取消并唤醒等待；清理与终态由 worker 线程收尾负责。"""
        self._cancellation_token.request_stop(reason="用户停止")

    def _emit_stopped(self, reason: str) -> None:
        """先交出停止前保存的部分结果（如果有），再报告停止。"""
        partial = getattr(self._service, "last_partial_result", None)
        if partial is not None:
            self.signals.result.emit(partial)
        self.signals.stopped.emit(reason)

    def emit_message(self, message: str) -> None:
        self.signals.message.emit(f"[{datetime.now().strftime('%H:%M:%S')}] {message}")

    def _emit_archival(self) -> None:
        """把应用层自动归档结果转发给页面；未启用归档时不发事件。

        worker 只转发结构化 DTO，不解释产物含义；文案与按钮状态由页面生成。
        """
        outcome = getattr(self._service, "last_archival_outcome", None)
        if outcome is not None:
            self.signals.archival.emit(outcome)

    def _retain_unreleased_port(self, error: BaseException) -> bool:
        """保留未确认端口所有权；任何终态都不能绕过协调器的人工清理登记。"""
        port = getattr(error, "unreleased_port", None)
        if port is None:
            return False
        self.unreleased_port = port
        return True

    def _failed(self, label: str, error: Exception) -> None:
        if self._retain_unreleased_port(error):
            self.signals.error.emit(f"{label}: {error}")
            return
        if isinstance(error, MeasurementCancelled):
            self._emit_stopped(error.reason)
            return
        if self._stop_requested:
            # 用户已经请求停止：停止后的次生异常（例如部分结果保存失败）不得把
            # “已停止”改写成“测量失败”。异常详情写入运行日志，终态仍是停止。
            self.emit_message(f"{label}: {error}")
            self._emit_stopped(self.stop_reason)
            return
        self.signals.error.emit(f"{label}: {error}")

    def _construction_failed(self, error: Exception) -> None:
        unconfirmed = self._retain_unreleased_port(error)
        if isinstance(error, MeasurementCancelled) and not unconfirmed:
            # 构造边界主动传播取消且没有未确认端口时，它与运行中取消具有同一
            # 业务终态；若仍持有未释放端口，则必须走 error 让协调器收管。
            self._emit_stopped(error.reason)
            return
        self.signals.error.emit(f"应用用例构造失败: {error}")

class InstrumentWorker(BaseWorker):
    """按运行契约连接仪器；没有运行对象时不得打开任何设备。

    ``prepared_run`` 是连接的唯一输入：硬件配置由运行契约的冻结快照解析，因此
    “连的是本次运行的仪器”可以被证明。worker 不再接收配置路径参数——连接入口
    只接受运行对象，配置来源没有第二条通道。
    """

    def __init__(
        self,
        prepared_run,
        *,
        sleep_fn=None,
        measurement_port=None,
        connect_factory,
    ):
        super().__init__()
        if not callable(connect_factory):
            raise TypeError("InstrumentWorker 必须显式注入 connect_factory")
        self.prepared_run = prepared_run
        self.sleep_fn = sleep_fn or time.sleep
        self.measurement_port = measurement_port
        self.connect_factory = connect_factory
        # 自行关闭但未确认关闭的端口：保留引用，由协调器收管为未决清理。
        self.unreleased_port = None
        self._handoff_port = None

    def take_handoff_port(self):
        """Claim the result once, from the GUI thread or after waiting for shutdown."""
        port, self._handoff_port = self._handoff_port, None
        return port

    def _close_own_port(self, controller) -> None:
        """关闭尚未交接的端口；未确认关闭时保留引用并报告，绝不静默丢弃。"""
        self.measurement_port = None
        close = getattr(controller, "close_all", None)
        if close is None:
            return
        errors: list[BaseException] = []
        try:
            result = close(close_rf=True)
        except Exception as error:  # noqa: BLE001 - 关闭失败必须上报，不能覆盖原始错误
            errors.append(error)
        else:
            errors.extend(_close_errors(result))
        if not errors:
            return
        self.unreleased_port = controller
        detail = "；".join(str(error) or type(error).__name__ for error in errors)
        self.emit_message(f"仪器关闭未确认: {detail}")
        logger.warning("仪器关闭未确认: %s", detail)

    def run(self) -> None:
        controller = None
        handed_off = False
        try:
            self.emit_message("正在初始化仪器控制...")
            self.signals.progress.emit(25)
            # 缺少运行契约时明确失败：连接仪器必须绑定本次运行，绝不使用全局配置。
            prepared = require_prepared_run(self.prepared_run, "仪器连接")
            connect_instruments = self.connect_factory
            if self._stop_requested:
                self._emit_stopped(self.stop_reason)
                return
            controller = connect_instruments(prepared)
            self.measurement_port = controller
            if self._stop_requested:
                self._close_own_port(controller)
                self._emit_stopped(self.stop_reason)
                return
            self.signals.progress.emit(75)
            self.sleep_fn(1)
            if self._stop_requested:
                self._close_own_port(controller)
                self._emit_stopped(self.stop_reason)
                return
            self.signals.progress.emit(100)
            self._handoff_port = controller
            handed_off = True
            self.signals.result.emit(controller)
            self.signals.finished.emit()
        except Exception as error:
            if controller is not None and not handed_off:
                self._close_own_port(controller)
            self._failed("仪器连接失败", error)


class InstrumentRecoveryWorker(BaseWorker):
    """重建当前运行的仪器会话，并在同一线程内完成安全清理。

    该 worker 不提交端口，也不恢复测量；只有新会话的 RF、电源与资源清理全部确认
    成功后才报告结果。失败时保留新端口引用，交由协调器并入未决清理清单。
    """

    def __init__(self, prepared_run, *, connect_factory):
        super().__init__()
        if not callable(connect_factory):
            raise TypeError("InstrumentRecoveryWorker 必须显式注入 connect_factory")
        self.prepared_run = prepared_run
        self.connect_factory = connect_factory
        self.succeeded = False
        self.error_message = ""

    def _close_connected_port(self, controller) -> None:
        close = getattr(controller, "close_all", None)
        if close is None:
            self.unreleased_port = controller
            raise RuntimeError("仪器端口没有安全清理入口，无法确认恢复后的安全状态")
        rf_off = getattr(controller, "rf_output_off", None)
        confirm_rf_off = getattr(controller, "confirm_rf_off", None)
        try:
            if callable(rf_off) and callable(confirm_rf_off):
                rf_off()
                confirm_rf_off()
                errors = _close_errors(close(close_rf=False))
            else:
                errors = _close_errors(close(close_rf=True))
        except Exception as error:
            self.unreleased_port = controller
            raise RuntimeError(f"仪器已恢复连接，但安全清理失败: {error}") from error
        if errors:
            self.unreleased_port = controller
            detail = "；".join(str(error) or type(error).__name__ for error in errors)
            raise RuntimeError(f"仪器已恢复连接，但安全清理未确认: {detail}")

    def run(self) -> None:
        controller = None
        try:
            prepared = require_prepared_run(self.prepared_run, "仪器恢复连接")
            if self._stop_requested:
                self._emit_stopped(self.stop_reason)
                return
            connect_instruments = self.connect_factory
            controller = connect_instruments(prepared)
            self._close_connected_port(controller)
            self.succeeded = True
            self.signals.result.emit(True)
            self.signals.finished.emit()
        except Exception as error:
            self.error_message = str(error) or type(error).__name__
            self._failed("恢复仪器连接失败", error)


class CableLossWorker(BaseWorker):
    """装配并驱动线损测量用例；运行契约是唯一输入。"""

    def __init__(
        self,
        *,
        prepared_run,
        sleep_fn=None,
        measurement_port=None,
        measurement_factory,
        measurement_mode=None,
    ):
        super().__init__()
        if not callable(measurement_factory):
            raise TypeError("测量 worker 必须显式注入 measurement_factory")
        self.sleep_fn = sleep_fn
        self.measurement_port = measurement_port
        self.measurement_factory = measurement_factory
        self.prepared_run = prepared_run
        self.measurement_mode = measurement_mode
        self.last_terminal_fact = None
        self._terminal_emitted = False
        self._continue_event = Event()
        self._continue_lock = Lock()
        self._waiting_for_continue = False
        self._continue_requested = False

    @property
    def stage_task_id(self) -> str | None:
        service = self._service
        value = getattr(service, "stage_task_id", None) if service is not None else None
        if value is None:
            value = getattr(self.prepared_run, "stage_task_id", None)
        return value

    @property
    def attempt_id(self) -> int | None:
        service = self._service
        value = getattr(service, "attempt_id", None) if service is not None else None
        if value is None:
            value = getattr(self.prepared_run, "attempt_id", None)
        return value

    def _emit_identity(self) -> None:
        """发布当前已绑定的阶段任务与尝试标识，供 controller 记录启动身份。"""
        run_id = getattr(self.prepared_run, "run_id", None)
        self.signals.identity_bound.emit(
            MeasurementLaunchIdentity(
                mode=self.measurement_mode,
                run_id=run_id if isinstance(run_id, str) else None,
                stage="cable_loss",
                stage_task_id=self.stage_task_id,
                attempt_id=self.attempt_id,
            )
        )

    def run(self) -> None:
        try:
            self.emit_message("开始线损测量...")
            try:
                create_measurement = self.measurement_factory
                # 缺少运行契约时明确失败，绝不在 worker 内隐式创建执行上下文。
                prepared = require_prepared_run(self.prepared_run, "线损测量")
                # 校验通过后、装配测量用例前再次检查停止意图：应用组装层可能连接仪器，
                # 因此停止请求必须在这里拦下，而不是等到组装完成。
                if self._stop_requested:
                    self._emit_terminal("stopped", self.stop_reason)
                    self._emit_stopped(self.stop_reason)
                    return
                self._service = create_measurement(prepared_run=prepared,
                    progress_callback=self.signals.progress.emit, message_callback=self.signals.message.emit,
                    data_callback=self.signals.data_update.emit, sleep_fn=self.sleep_fn,
                    measurement_port=self.measurement_port,
                    cancellation_token=self._cancellation_token)
            except Exception as error:
                self._construction_failed(error)
                return
            set_attempt_observer = getattr(self._service, "set_attempt_observer", None)
            if callable(set_attempt_observer):
                set_attempt_observer(self._emit_identity)
            self._emit_identity()
            # 停止可能发生在装配期间。即使令牌已设置，也必须进入用例的取消路径，
            # 让 worker 线程完成清理、部分结果保存和 cancelled 记账后再发 stopped。
            self._service.set_step_pause_callback(self._on_step_pause)
            self._service.measure_all_frequencies()
            # 路径 2 提示发布前 _on_step_pause 已进入可确认状态；这里保留同一
            # 等待边界，并兼容不发布检查点的服务替身。
            with self._continue_lock:
                if not self._stop_requested:
                    self._waiting_for_continue = True
            # 继续与停止共用同一个唤醒点，但分支互斥：停止只走用例的取消
            # 收尾（清理、部分结果、cancelled 记账），绝不启动路径 2。
            self._continue_event.wait()
            with self._continue_lock:
                self._waiting_for_continue = False
            if self._stop_requested:
                self._service.finish_pending_stop()
            self._service.continue_to_step2()
            result = getattr(self._service, "last_result", None)
            if result is None:
                raise RuntimeError("线损测量完成但未提供结构化结果")
            self.signals.result.emit(result)
            self._emit_archival()
            self.emit_message("线损测量完成！")
            # 正常完成保持 A2 既有收尾：不进入停止/报错终态阻断。
            self.signals.finished.emit()
        except Exception as error:
            self._failed("线损测量失败", error)
        finally:
            with self._continue_lock:
                self._waiting_for_continue = False
            self.measurement_port = None

    def _emit_terminal(self, outcome: str, reason: str = "", error: BaseException | None = None) -> None:
        """在仍持有用例时提取报告/清理事实并交给 controller；每次运行只发一次。"""
        if self._terminal_emitted:
            return
        self._terminal_emitted = True
        fact = build_measurement_terminal_fact(
            mode=self.measurement_mode,
            prepared_run=self.prepared_run,
            stage="cable_loss",
            service=self._service,
            outcome=outcome,
            reason=reason,
            error=error,
        )
        self.last_terminal_fact = fact
        self.signals.terminal.emit(fact)

    def _failed(self, label: str, error: Exception) -> None:
        if isinstance(error, MeasurementCancelled) or self._stop_requested:
            reason = getattr(error, "reason", None) or self.stop_reason
            self._emit_terminal("stopped", reason, error)
        else:
            self._emit_terminal("failed", str(error) or type(error).__name__, error)
        super()._failed(label, error)

    def _construction_failed(self, error: Exception) -> None:
        outcome = (
            "stopped"
            if isinstance(error, MeasurementCancelled)
            and getattr(error, "unreleased_port", None) is None
            else "failed"
        )
        self._emit_terminal(outcome, str(error) or type(error).__name__, error)
        super()._construction_failed(error)

    def _on_step_pause(self, message: str) -> None:
        """先让本次等待可接收确认，再发布路径 2 提示，避免早到确认被丢弃。"""
        with self._continue_lock:
            if self._stop_requested or self._continue_requested:
                return
            self._waiting_for_continue = True
        self.signals.step_pause.emit(message)

    def continue_stage2_measurement(self) -> None:
        with self._continue_lock:
            if (
                self._service is None
                or not self._waiting_for_continue
                or self._continue_requested
                or self._stop_requested
            ):
                return
            self._continue_requested = True
        self._continue_event.set()

    def stop(self) -> None:
        with self._continue_lock:
            super().stop()
            self._continue_event.set()


class ResumeCableLossWorker(BaseWorker):
    """在可取消 worker 生命周期内执行原页线损显式继续安全门。

    该 worker 不构造新测量用例，只驱动注入的安全门：
    - 通过观察者持有真实用例、会话、端口与已绑定的最新尝试身份；
    - 用户停止或故障后由仍在 worker 线程内的用例提取停止报告/清理事实；
    - 纯安全门拒绝（未进入会话/尝试生命周期且无未释放端口）不触发原页终态锁页；
    - 成功交付、路径 2 等待、停止或失败后均交出完整终态事实包供 controller/coordinator
      在同一身份上结算线程退出与端口释放。
    """

    is_resume_worker = True

    def __init__(
        self,
        *,
        gate,
        request,
        stage_task_id=None,
        mode=None,
    ):
        super().__init__()
        if gate is None or not (
            callable(getattr(gate, "explicit_continue", None))
            or callable(getattr(gate, "continue_explicitly", None))
            or callable(gate)
        ):
            raise TypeError("ResumeCableLossWorker 必须注入显式继续安全门")
        sid = stage_task_id or getattr(request, "stage_task_id", None)
        self.gate = gate
        self.request = request
        self.stage_task_id_value = str(sid).strip() if isinstance(sid, str) and sid.strip() else None
        self.measurement_mode = mode if mode in ("formal", "mock") else None
        run_id = None
        if self.stage_task_id_value and ":" in self.stage_task_id_value:
            run_id = self.stage_task_id_value.split(":", 1)[0]
        self._run_id = run_id
        # 未决端口登记时由协调器回退到自身持有的真实冻结运行，绝不伪造运行对象。
        self.prepared_run = None
        self.measurement_port = None
        self.entered_lifecycle = False
        self._use_case = None
        self._session = None
        self._port = None
        self._attempt_id = None
        self._terminal_emitted = False
        self.last_terminal_fact = None
        self._resume_payload = None
        # 显式端口所有权来源（仅由安全门默认工厂创建的端口为 True；借入/注入会话
        # 必须为 False）。不得在 use_case 缺失时默认猜测为拥有端口。
        self.owns_measurement_port = False
        self._port_ownership_known = False

    @property
    def requires_terminal_settlement(self) -> bool:
        return bool(
            self.entered_lifecycle
            or self._terminal_emitted
            or self.unreleased_port is not None
        )

    def _emit_identity(self) -> None:
        run_id = self._run_id
        self.signals.identity_bound.emit(
            MeasurementLaunchIdentity(
                mode=self.measurement_mode,
                run_id=run_id,
                stage="cable_loss",
                stage_task_id=self.stage_task_id_value,
                attempt_id=self._attempt_id,
            )
        )

    def _on_session(self, session) -> None:
        self.entered_lifecycle = True
        self._session = session
        port = getattr(session, "instrument", None)
        if port is not None:
            self._port = port

    def _on_port(self, port) -> None:
        if port is not None:
            self._port = port

    def _on_attempt(self, attempt_id) -> None:
        if isinstance(attempt_id, int) and not isinstance(attempt_id, bool):
            if self._attempt_id is not None and attempt_id < self._attempt_id:
                return
            self._attempt_id = attempt_id
            self.entered_lifecycle = True
            self._emit_identity()

    def _on_use_case(self, use_case) -> None:
        self._use_case = use_case

    def _set_port_ownership(self, owned) -> None:
        if isinstance(owned, bool):
            self.owns_measurement_port = owned
            self._port_ownership_known = True

    def _on_ownership(self, owned) -> None:
        self._set_port_ownership(owned)

    def _resolves_owns_port(self) -> bool:
        if self._port_ownership_known:
            return bool(self.owns_measurement_port)
        service = getattr(self._use_case, "_service", None)
        if service is not None:
            value = getattr(service, "owns_measurement_port", None)
            if isinstance(value, bool):
                self.owns_measurement_port = value
                self._port_ownership_known = True
                return value
        # 没有显式所有权来源时 fail-closed：绝不把未知/借入端口收管为 owned。
        return False

    def run(self) -> None:
        try:
            self.emit_message("开始续测...")
            if self._stop_requested:
                self._emit_resume(
                    {
                        "kind": "rejected",
                        "error": "续测已取消（未进入安全门）",
                        "reason": self.stop_reason,
                        "stageTaskId": self.stage_task_id_value or "",
                        "attemptId": None,
                        "enteredLifecycle": False,
                        "rejected": True,
                        "outcome": None,
                        "terminalFact": None,
                    }
                )
                return
            outcome = self._invoke_gate()
        except (
            AutoTestError,
            MeasurementCancelled,
            OSError,
            RuntimeError,
            TypeError,
            ValueError,
            KeyError,
            LookupError,
        ) as error:
            self._handle_failure(error)
            return
        finally:
            self.measurement_port = None
        self._handle_outcome(outcome)

    def _invoke_gate(self):
        kwargs = dict(
            cancellation_token=self._cancellation_token,
            use_case_observer=self._on_use_case,
            attempt_observer=self._on_attempt,
            session_observer=self._on_session,
            port_observer=self._on_port,
            ownership_observer=self._on_ownership,
        )
        entry = getattr(self.gate, "explicit_continue", None)
        if callable(entry):
            return entry(self.request, **kwargs)
        legacy = getattr(self.gate, "continue_explicitly", None)
        if callable(legacy):
            return legacy(self.request, **kwargs)
        if callable(self.gate):
            return self.gate(self.request, **kwargs)
        raise TypeError("注入的安全门不提供显式继续入口")

    def _emit_resume(self, payload: dict) -> None:
        self._resume_payload = dict(payload)
        self.signals.resume_result.emit(dict(payload))

    def _emit_terminal_once(self, fact) -> None:
        if self._terminal_emitted:
            return
        self._terminal_emitted = True
        self.last_terminal_fact = fact
        self.signals.terminal.emit(fact)

    @staticmethod
    def _status_value(cleanup, name: str):
        return getattr(getattr(cleanup, name, None), "value", getattr(cleanup, name, None))

    def _cleanup_port_ok(self, cleanup) -> tuple[bool, bool]:
        """返回 (cleanup_ok, port_release_ok)，只按显式所有权来源判定。"""
        owns_port = self._resolves_owns_port()
        if cleanup is None:
            return False, not owns_port
        statuses = {
            name: self._status_value(cleanup, name)
            for name in ("rf_output", "power_supplies", "resources")
        }
        outputs_ok = (
            statuses["rf_output"] in ("performed", "skipped")
            and statuses["power_supplies"] in ("performed", "skipped")
        )
        resources_ok = statuses["resources"] == "performed"
        cleanup_ok = bool(outputs_ok and getattr(cleanup, "succeeded", False) and (resources_ok or not owns_port))
        port_ok = bool((resources_ok or not owns_port) and getattr(cleanup, "succeeded", True))
        return cleanup_ok, port_ok

    def _adopt_port_on_failure(self, cleanup) -> None:
        if self._port is None or not self._resolves_owns_port():
            return
        cleanup_ok, port_ok = self._cleanup_port_ok(cleanup)
        if not cleanup_ok or not port_ok:
            self.unreleased_port = self._port

    def _handle_failure(self, error: BaseException) -> None:
        cancelled = isinstance(error, MeasurementCancelled) or self._stop_requested
        error_text = str(error) or type(error).__name__
        owns_port = self._resolves_owns_port()
        unreleased = getattr(error, "unreleased_port", None)
        if unreleased is not None:
            # 只有本次拥有的端口才进入 worker 未决收管；借入/注入会话端口
            # 即使清理失败也绝不交给协调器重试关闭。
            if owns_port:
                self.unreleased_port = unreleased
            if self._port is None:
                self._port = unreleased
        if not self.entered_lifecycle and self.unreleased_port is None:
            # 纯安全门拒绝/连接建立前失败：零连接或已安全关闭端口，保留原页可再次确认。
            self._emit_resume(
                {
                    "kind": "rejected",
                    "error": error_text,
                    "reason": error_text,
                    "reasonCode": str(getattr(error, "reason_code", "") or ""),
                    "blockingReasons": [
                        str(item)
                        for item in (getattr(error, "blocking_reasons", ()) or ())
                        if str(item).strip()
                    ],
                    "stageTaskId": self.stage_task_id_value or "",
                    "attemptId": self._attempt_id,
                    "enteredLifecycle": False,
                    "rejected": True,
                    "outcome": None,
                    "terminalFact": None,
                }
            )
            return
        outcome = "stopped" if cancelled else "failed"
        reason = (
            (getattr(error, "reason", None) or self.stop_reason)
            if cancelled
            else error_text
        )
        use_case = self._use_case
        fact = build_measurement_terminal_fact(
            mode=self.measurement_mode,
            prepared_run=(
                self.prepared_run
                if self.prepared_run is not None
                else SimpleNamespace(run_id=self._run_id)
            ),
            stage="cable_loss",
            service=use_case,
            outcome=outcome,
            reason=reason,
            error=error,
        )
        cleanup = getattr(fact, "cleanup_record", None)
        if cleanup is None:
            cleanup = getattr(error, "cleanup_record", None)
        self._adopt_port_on_failure(cleanup)
        cleanup_ok, port_ok = self._cleanup_port_ok(cleanup)
        if fact.cleanup_succeeded and not (cleanup_ok and port_ok):
            fact = replace(fact, cleanup_succeeded=False)
        if latest_stage := self.stage_task_id_value:
            if fact.stage_task_id != latest_stage or fact.attempt_id != self._attempt_id:
                fact = replace(
                    fact,
                    stage_task_id=fact.stage_task_id or latest_stage,
                    attempt_id=(
                        fact.attempt_id
                        if fact.attempt_id is not None
                        else self._attempt_id
                    ),
                )
        self._emit_identity()
        self._emit_terminal_once(fact)
        self._emit_resume(
            {
                "kind": outcome,
                "error": error_text,
                "reason": reason,
                "reasonCode": str(getattr(error, "reason_code", "") or ""),
                "blockingReasons": [
                    str(item)
                    for item in (getattr(error, "blocking_reasons", ()) or ())
                    if str(item).strip()
                ],
                "stageTaskId": fact.stage_task_id or self.stage_task_id_value or "",
                "attemptId": fact.attempt_id,
                "enteredLifecycle": True,
                "rejected": False,
                "outcome": None,
                "terminalFact": fact,
                "deliveryStatus": None,
            }
        )

    @staticmethod
    def _result_status(result):
        status = result.get("status") if isinstance(result, dict) else getattr(result, "status", None)
        return getattr(status, "value", status)

    def _handle_outcome(self, outcome) -> None:
        outcome_owned = getattr(outcome, "owns_measurement_port", None)
        if isinstance(outcome_owned, bool):
            self._set_port_ownership(outcome_owned)
        action = str(getattr(outcome, "action", "continue") or "continue")
        sid = (
            getattr(outcome, "stage_task_id", None)
            or self.stage_task_id_value
            or ""
        )
        if action == "new_task":
            self._emit_resume(
                {
                    "kind": "new_task",
                    "error": "",
                    "reason": "",
                    "stageTaskId": sid,
                    "attemptId": None,
                    "enteredLifecycle": False,
                    "rejected": False,
                    "outcome": outcome,
                    "terminalFact": None,
                    "deliveryStatus": None,
                }
            )
            return
        if action == "publish_recovery":
            delivery_raw = getattr(outcome, "delivery_status", None)
            delivery = getattr(delivery_raw, "value", delivery_raw)
            self._emit_resume(
                {
                    "kind": "publish_recovery",
                    "error": "",
                    "reason": "",
                    "stageTaskId": sid,
                    "attemptId": getattr(outcome, "attempt_id", None),
                    "enteredLifecycle": False,
                    "rejected": False,
                    "outcome": outcome,
                    "terminalFact": None,
                    "deliveryStatus": delivery,
                }
            )
            return
        attempt_id = getattr(outcome, "attempt_id", None)
        if attempt_id is not None and self._attempt_id != attempt_id:
            self._attempt_id = attempt_id
            self._emit_identity()
        delivery_raw = getattr(outcome, "delivery_status", None)
        delivery = getattr(delivery_raw, "value", delivery_raw)
        result = getattr(outcome, "measurement_result", None)
        status_value = self._result_status(result)
        completed = bool(
            getattr(outcome, "measurement_completed", False)
            and delivery == "DELIVERED"
            and result is not None
            and status_value == "completed"
        )
        waiting = bool(
            not completed
            and (
                status_value in ("waiting", "waiting_for_continue")
                or getattr(outcome, "attempt_close_kind", None) is not None
            )
        )
        if attempt_id is not None and (completed or waiting):
            use_case = self._use_case
            cleanup = getattr(use_case, "last_cleanup_record", None) if use_case is not None else None
            if cleanup is None:
                cleanup = getattr(outcome, "cleanup_record", None)
            if cleanup is None:
                cleanup_error = getattr(outcome, "cleanup_error", None)
                if cleanup_error is not None:
                    cleanup = getattr(cleanup_error, "record", None)
            cleanup_ok, port_ok = self._cleanup_port_ok(cleanup)
            if not (cleanup_ok and port_ok):
                self._adopt_port_on_failure(cleanup)
            fact_outcome = "completed" if completed else "waiting"
            reason = (
                "完成交付"
                if completed
                else f"路径 2 尚未确认接线（{status_value or 'waiting'}）"
            )
            attempt_end_confirmed = bool(
                getattr(outcome, "attempt_end_confirmed", False)
                and attempt_id == self._attempt_id
            )
            fact = build_measurement_completion_fact(
                mode=self.measurement_mode,
                run_id=self._run_id or (sid.split(":", 1)[0] if ":" in sid else None),
                stage="cable_loss",
                stage_task_id=sid,
                attempt_id=attempt_id,
                outcome=fact_outcome,
                reason=reason,
                cleanup_record=cleanup,
                attempt_end_confirmed=attempt_end_confirmed,
                delivery_status=delivery,
                port_release_confirmed=bool(cleanup_ok and port_ok),
            )
            self._emit_identity()
            self._emit_terminal_once(fact)
            self._emit_resume(
                {
                    "kind": "completed" if completed else "waiting",
                    "error": "",
                    "reason": reason,
                    "stageTaskId": sid,
                    "attemptId": attempt_id,
                    "enteredLifecycle": True,
                    "rejected": False,
                    "outcome": outcome,
                    "terminalFact": fact,
                    "deliveryStatus": delivery,
                }
            )
            return
        # 无测量尝试而正常返回（极少见）：按安全拒绝显示，不伪造终态锁页。
        self._emit_resume(
            {
                "kind": "rejected",
                "error": "续测未建立可确认的测量尝试，请重新确认后重试",
                "reason": "",
                "stageTaskId": sid,
                "attemptId": attempt_id,
                "enteredLifecycle": bool(self.entered_lifecycle),
                "rejected": True,
                "outcome": outcome,
                "terminalFact": None,
                "deliveryStatus": delivery,
            }
        )


class DriverMappingWorker(BaseWorker):
    """装配并驱动驱动映射测量用例；运行契约与显式线损来源是唯一输入。"""

    def __init__(
        self,
        *,
        prepared_run,
        cable_loss_path=None,
        cable_loss_digest=None,
        sleep_fn=None,
        measurement_port=None,
        measurement_factory,
    ):
        super().__init__()
        if not callable(measurement_factory):
            raise TypeError("测量 worker 必须显式注入 measurement_factory")
        self.sleep_fn = sleep_fn
        self.measurement_port = measurement_port
        self.measurement_factory = measurement_factory
        self.prepared_run = prepared_run
        # 页面在点击开始时冻结的显式线损来源；None 表示旧调用方走运行引用。
        self.cable_loss_path = cable_loss_path
        # 选择时的文件事实，随路径原样交给测量工厂复核。
        self.cable_loss_digest = cable_loss_digest

    def run(self) -> None:
        self._run_measurement("开始驱动功放映射测量...", "驱动映射测量")

    def _run_measurement(self, start_message, label):
        try:
            self.emit_message(start_message)
            if self._stop_requested:
                self._emit_stopped(self.stop_reason)
                return
            try:
                create_measurement = self.measurement_factory
                # 缺少运行契约时明确失败，绝不在 worker 内隐式创建执行上下文。
                prepared = require_prepared_run(self.prepared_run, "驱动映射测量")
                if self._stop_requested:
                    self._emit_stopped(self.stop_reason)
                    return
                self._service = create_measurement(prepared_run=prepared,
                    cable_loss_path=self.cable_loss_path,
                    cable_loss_digest=self.cable_loss_digest,
                    progress_callback=self.signals.progress.emit, message_callback=self.signals.message.emit,
                    data_callback=self.signals.data_update.emit, sleep_fn=self.sleep_fn,
                    measurement_port=self.measurement_port,
                    cancellation_token=self._cancellation_token)
            except Exception as error:
                self._construction_failed(error)
                return
            # 装配期间收到的停止意图仍由用例在安全边界收尾；这里不能绕过清理
            # 直接发布 stopped。真实用例会消费取消令牌并抛出 MeasurementCancelled。
            self._service.measure_all_frequencies()
            result = getattr(self._service, "last_result", None)
            if result is None:
                raise RuntimeError(f"{label}完成但未提供结构化结果")
            self.signals.result.emit(result)
            self._emit_archival()
            self.emit_message(f"{label}完成！")
            self.signals.finished.emit()
        except Exception as error:
            self._failed(f"{label}失败", error)
        finally:
            self.measurement_port = None


class AmplifierWorker(BaseWorker):
    """装配并驱动主功放测量用例；运行契约与显式校准来源是唯一输入。"""

    def __init__(
        self,
        *,
        prepared_run,
        cable_loss_path=None,
        driver_mapping_path=None,
        cable_loss_digest=None,
        driver_mapping_digest=None,
        sleep_fn=None,
        measurement_port=None,
        measurement_factory,
    ):
        super().__init__()
        if not callable(measurement_factory):
            raise TypeError("测量 worker 必须显式注入 measurement_factory")
        self.sleep_fn = sleep_fn
        self.measurement_port = measurement_port
        self.measurement_factory = measurement_factory
        self.prepared_run = prepared_run
        # 页面在点击开始时冻结的显式校准来源；None 表示旧调用方走运行引用。
        self.cable_loss_path = cable_loss_path
        self.driver_mapping_path = driver_mapping_path
        # 选择时的文件事实，随路径原样交给测量工厂复核。
        self.cable_loss_digest = cable_loss_digest
        self.driver_mapping_digest = driver_mapping_digest

    def run(self) -> None:
        try:
            self.emit_message("开始主功放测量...")
            if self._stop_requested:
                self._emit_stopped(self.stop_reason)
                return
            try:
                create_measurement = self.measurement_factory
                # 缺少运行契约时明确失败，绝不在 worker 内隐式创建执行上下文。
                prepared = require_prepared_run(self.prepared_run, "主功放测量")
                if self._stop_requested:
                    self._emit_stopped(self.stop_reason)
                    return
                self._service = create_measurement(prepared_run=prepared,
                    cable_loss_path=self.cable_loss_path,
                    driver_mapping_path=self.driver_mapping_path,
                    cable_loss_digest=self.cable_loss_digest,
                    driver_mapping_digest=self.driver_mapping_digest,
                    progress_callback=self.signals.progress.emit, message_callback=self.signals.message.emit,
                    recovery_progress_callback=self.signals.recovery_progress.emit,
                    data_callback=self.signals.data_update.emit, sleep_fn=self.sleep_fn,
                    measurement_port=self.measurement_port,
                    cancellation_token=self._cancellation_token)
            except Exception as error:
                self._construction_failed(error)
                return
            # 装配期间收到的停止意图仍由用例在安全边界收尾；这里不能绕过清理
            # 直接发布 stopped。真实用例会消费取消令牌并抛出 MeasurementCancelled。
            self._service.measure_all_frequencies()
            result = getattr(self._service, "last_result", None)
            if result is None:
                raise RuntimeError("主功放测量完成但未提供结构化结果")
            self.signals.result.emit(result)
            self._emit_archival()
            self.emit_message("主功放测量完成！")
            self.signals.finished.emit()
        except Exception as error:
            self._failed("主功放测量失败", error)
        finally:
            self.measurement_port = None


__all__ = ["WorkerSignals", "BaseWorker", "InstrumentWorker", "CableLossWorker", "DriverMappingWorker", "AmplifierWorker"]
