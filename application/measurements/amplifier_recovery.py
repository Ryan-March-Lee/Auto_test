"""主功放测量期间的通信恢复编排。

主功放扫描时，电源或频谱仪链路可能在任一频点中途断开。恢复策略决定“先确认 RF
已关闭、再重连原地址、核验活动偏置，然后重扫当前频点”，并负责失败退避、停止取消
和清理失败事实的聚合。它属于 application：恢复时机与重试语义是测量用例的决定，
不随 VISA 适配器或具体仪器实现变化。

本模块只通过 :class:`application.ports.measurement_instrument.PowerRecoveryPort` /
:class:`application.ports.measurement_instrument.SpectrumRecoveryPort` 与注入的
RF 关闭、取消和等待回调工作：

- 不打开/关闭 VISA 资源，不实现仪器侧重连动作，也不直接持有设备端口；
- 不拥有扫描点和测量结果，硬件动作仍由
  :class:`application.measurements.amplifier_service.AmplifierMeasurementService` 执行；
- ``DeviceCapabilityError`` 不进入自动重试：身份、配置或保护能力不满足时保留人工
  确认入口，不能把未知偏置状态当成可继续测量；
- 恢复前已被消费的异常上的清理失败事实必须保留并转移给最终主异常。
"""

from __future__ import annotations

import logging
import sys
from typing import Callable, TypeVar

from application.dto.measurement_events import RecoveryProgressEvent
from application.errors import (
    CleanupError,
    DeviceCapabilityError,
    MeasurementError,
    PowerCommunicationError,
    ProtocolError,
    SpectrumAnalyzerCommunicationError,
    is_recorder_failure,
)
from application.measurements.cleanup import extend_cleanup_failures
from application.ports.cancellation import MeasurementCancelled
from application.ports.measurement_events import EventSink
from application.ports.measurement_instrument import (
    MeasurementInstrumentPort,
    PowerRecoveryPort,
    SpectrumRecoveryPort,
)
from domain.measurement.values import Frequency


logger = logging.getLogger("pa_auto_test." + __name__)

__all__ = [
    "RECONNECT_RETRY_DELAYS_S",
    "RECONNECT_MAX_RETRY_DELAY_S",
    "AmplifierRecoveryCoordinator",
    "power_communication_fault",
]

# 通信恢复由用户停止请求终止；退避避免故障期间高速扫描和占用 VISA 后端。
RECONNECT_RETRY_DELAYS_S: tuple[float, ...] = (1.0, 2.0, 4.0, 8.0)
RECONNECT_MAX_RETRY_DELAY_S = 10.0

# 可重试的恢复异常：链路暂时不可达、协议超时或重连期间的本地读写失败。
_RETRIABLE_RECOVERY_ERRORS = (ProtocolError, OSError, RuntimeError, ValueError)

_T = TypeVar("_T")

CleanupFailure = tuple[str, BaseException | str]


def power_communication_fault(error: BaseException) -> PowerCommunicationError | None:
    """在清理聚合错误里定位首个电源通信故障（按结构化失败链递归）。"""
    if isinstance(error, PowerCommunicationError):
        return error
    for failure in getattr(error, "failures", ()):
        found = power_communication_fault(failure.error)
        if found is not None:
            return found
    return None


class AmplifierRecoveryCoordinator:
    """主功放扫描的电源/频谱仪恢复编排。

    构造时从仪器对象解析可选恢复能力：没有对应端口时不尝试恢复，原通信故障
    直接向上抛出。取消与等待通过注入回调完成，服务仍是唯一决定稳定延时和取消
    令牌边界的位置。
    """

    def __init__(
        self,
        instrument: MeasurementInstrumentPort,
        *,
        run_id: str,
        event_sink: EventSink | None,
        check_cancelled: Callable[[], None],
        wait_or_cancel: Callable[[float], None],
        rf_output_off: Callable[[], None],
    ) -> None:
        if not isinstance(run_id, str) or not run_id.strip():
            raise ValueError("恢复编排必须提供有效运行 ID")
        if not callable(check_cancelled):
            raise TypeError("check_cancelled 必须是可调用对象")
        if not callable(wait_or_cancel):
            raise TypeError("wait_or_cancel 必须是可调用对象")
        if not callable(rf_output_off):
            raise TypeError("rf_output_off 必须是可调用对象")
        self.run_id = run_id
        self.event_sink = event_sink
        self._check_cancelled = check_cancelled
        self._wait_or_cancel = wait_or_cancel
        self._rf_output_off = rf_output_off
        self.power_recovery: PowerRecoveryPort | None = (
            instrument if isinstance(instrument, PowerRecoveryPort) else None
        )
        self.spectrum_recovery: SpectrumRecoveryPort | None = (
            instrument if isinstance(instrument, SpectrumRecoveryPort) else None
        )
        self._cleanup_failures: tuple[CleanupFailure, ...] = ()

    @property
    def cleanup_failures(self) -> tuple[CleanupFailure, ...]:
        """恢复前已被消费的异常所携带的清理失败事实。"""
        return self._cleanup_failures

    def _event(
        self,
        supply_id: str,
        phase: str,
        message: str,
        done: int = 0,
        total: int = 0,
        *,
        device_kind: str = "power_supply",
        attempt: int = 0,
    ) -> None:
        if self.event_sink is None:
            return
        event = RecoveryProgressEvent(
            self.run_id,
            phase=phase,
            supply_id=supply_id,
            message=message,
            done=done,
            total=total,
            device_kind=device_kind,
            attempt=attempt,
        )
        try:
            self.event_sink.publish(event)
        except Exception as error:  # 页面/日志观察失败只能记录，不能替换测量或清理事实
            logger.error(
                "恢复进度事件发布失败 run_id=%s phase=%s: %s",
                self.run_id,
                phase,
                error,
                exc_info=error,
            )

    def _recover_supply(self, error: PowerCommunicationError, *, verify_bias: bool) -> None:
        """确认 RF 关闭并重连一次电源；失败原样交给上层决定退避或停止。"""
        port = self.power_recovery
        assert port is not None
        supply_id = error.supply_id
        logger.warning("主功放电源通信故障 run_id=%s: %s", self.run_id, error, exc_info=error)
        self._event(supply_id, "reconnecting", "正在确认射频已关闭")
        self._rf_output_off()
        port.confirm_rf_off()
        port.recover_power_supply(
            supply_id,
            report=lambda phase, message, done=0, total=0: self._event(
                supply_id, phase, message, done, total
            ),
            check_cancelled=self._check_cancelled if verify_bias else lambda: None,
            verify_bias=verify_bias,
        )

    @staticmethod
    def _retry_delay(attempt: int) -> float:
        if attempt > len(RECONNECT_RETRY_DELAYS_S):
            return RECONNECT_MAX_RETRY_DELAY_S
        return RECONNECT_RETRY_DELAYS_S[attempt - 1]

    def _wait_for_retry(
        self,
        attempt: int,
        recovery_error: Exception,
        *,
        supply_id: str,
        device_kind: str,
        label: str,
    ) -> None:
        delay = self._retry_delay(attempt)
        message = f"第 {attempt} 次重连失败：{recovery_error}；{delay:g} 秒后重试"
        logger.warning(
            "主功放 %s重连失败 run_id=%s attempt=%s: %s",
            label, self.run_id, attempt, recovery_error,
        )
        self._event(
            supply_id, "reconnecting", message, done=attempt,
            device_kind=device_kind, attempt=attempt,
        )
        try:
            self._wait_or_cancel(delay)
        except MeasurementCancelled:
            self._event(
                supply_id, "stopping", "已请求停止，正在安全下电",
                device_kind=device_kind, attempt=attempt,
            )
            raise

    def recover_power(
        self, error: PowerCommunicationError, frequency: Frequency
    ) -> None:
        """恢复电源并核验偏置；只有链路类失败才退避重试。

        ``DeviceCapabilityError`` 表示身份、配置或保护状态不满足，不能自动续测，
        也不能在状态未知时关闭偏置：交给端口保持人工确认状态后立即失败。
        """
        port = self.power_recovery
        assert port is not None
        attempt = 0
        while True:
            try:
                self._check_cancelled()
                self._recover_supply(error, verify_bias=True)
                self._check_cancelled()
            except MeasurementCancelled:
                self._event(error.supply_id, "stopping", "已请求停止，正在安全下电")
                raise
            except DeviceCapabilityError as recovery_error:
                message = f"电源 {error.supply_id} 恢复失败，偏置状态待人工确认: {recovery_error}"
                port.hold_power_shutdown(message, supply_id=error.supply_id)
                self._event(error.supply_id, "failed", message)
                raise MeasurementError(message) from error
            except _RETRIABLE_RECOVERY_ERRORS as recovery_error:
                if is_recorder_failure(recovery_error):
                    raise
                attempt += 1
                self._wait_for_retry(
                    attempt, recovery_error, supply_id=error.supply_id,
                    device_kind="power_supply", label="电源",
                )
            else:
                break
        self._event(
            error.supply_id, "recovered",
            f"供电核验通过，重扫 {frequency.key} GHz",
        )

    def recover_spectrum(
        self,
        error: SpectrumAnalyzerCommunicationError,
        frequency: Frequency,
    ) -> None:
        """恢复频谱仪并核验活动偏置；核验时发现的电源掉线也走电源恢复。"""
        spectrum, power = self.spectrum_recovery, self.power_recovery
        assert spectrum is not None and power is not None

        def report(phase: str, message: str, *, attempt: int = 0) -> None:
            self._event(
                "", phase, message, device_kind="spectrum_analyzer", attempt=attempt,
            )

        logger.warning(
            "主功放频谱仪通信故障 run_id=%s: %s", self.run_id, error, exc_info=error,
        )
        attempt = 0
        while True:
            # 第一阶段只负责频谱仪重连。它自己的链路故障必须继续重连或失败，
            # 不能被当成“电源在核验时才掉线”，否则会在频谱仪尚未重连成功时
            # 直接发布 recovered 并重扫。
            try:
                self._check_cancelled()
                report("reconnecting", "正在确认射频已关闭，再重连原地址", attempt=attempt + 1)
                self._rf_output_off()
                power.confirm_rf_off()
                spectrum.recover_spectrum_analyzer(check_cancelled=self._check_cancelled)
            except MeasurementCancelled:
                report("stopping", "已请求停止，正在安全下电", attempt=attempt + 1)
                raise
            except DeviceCapabilityError as recovery_error:
                message = f"频谱仪故障后未能恢复测量：{recovery_error}（原始故障：{error}）"
                report("failed", message, attempt=attempt + 1)
                raise MeasurementError(message) from recovery_error
            except _RETRIABLE_RECOVERY_ERRORS as recovery_error:
                if is_recorder_failure(recovery_error):
                    raise
                attempt += 1
                self._wait_for_retry(
                    attempt, recovery_error, supply_id="",
                    device_kind="spectrum_analyzer", label="频谱仪",
                )
                continue
            # 第二阶段：频谱仪已重连后核验活动偏置。只有这里出现的电源通信故障
            # 才转入电源恢复；核验失败也按原语义重连并重新核验。
            try:
                report("verifying", "频谱仪已重连，正在核验活动偏置通道", attempt=attempt + 1)
                spectrum.verify_active_bias(check_cancelled=self._check_cancelled)
                self._check_cancelled()
            except PowerCommunicationError as power_error:
                # 频谱仪链路先报错时，直流掉线可能直到这次核验才被发现。
                # 电源恢复会重新核验全部活动通道，不能直接使用故障点的读数。
                self.recover_power(power_error, frequency)
                break
            except MeasurementCancelled:
                report("stopping", "已请求停止，正在安全下电", attempt=attempt + 1)
                raise
            except DeviceCapabilityError as recovery_error:
                message = f"频谱仪故障后未能恢复测量：{recovery_error}（原始故障：{error}）"
                report("failed", message, attempt=attempt + 1)
                raise MeasurementError(message) from recovery_error
            except _RETRIABLE_RECOVERY_ERRORS as recovery_error:
                if is_recorder_failure(recovery_error):
                    raise
                attempt += 1
                self._wait_for_retry(
                    attempt, recovery_error, supply_id="",
                    device_kind="spectrum_analyzer", label="频谱仪",
                )
                continue
            break
        report("recovered", f"频谱仪和供电核验通过，重扫 {frequency.key} GHz")

    def sweep_with_recovery(
        self,
        sweep: Callable[[], _T],
        *,
        frequency: Frequency,
        on_before_retry: Callable[[], None] | None = None,
    ) -> _T:
        """执行一次扫描；通信故障被恢复后重扫同一频点。

        缺少对应恢复端口时原故障直接上抛。被恢复消费的故障若还带有清理失败
        事实，必须转移到随后上抛的恢复异常上，不能因为重试而丢失。
        ``on_before_retry``（S2.4）在每次恢复成功、即将发起下一次整频点扫描前
        调用（默认 ``None`` 完全兼容旧调用方）：用于把上一轮未完成轮标为
        ``INTERRUPTED`` 并分配新轮次，保证整频点重扫落在独立新 ``ScanRound``。
        首次扫描前不调用；恢复本身抛异常时不调用（不会发起重试扫描）。
        """
        if on_before_retry is not None and not callable(on_before_retry):
            raise TypeError("on_before_retry 必须是可调用对象或 None")
        retry_prepared = False
        while True:
            self._check_cancelled()
            if retry_prepared and on_before_retry is not None:
                on_before_retry()
            retry_prepared = False
            try:
                return sweep()
            except PowerCommunicationError as error:
                self._remember_cleanup_failures(error)
                if self.power_recovery is None:
                    raise
                try:
                    self.recover_power(error, frequency)
                    retry_prepared = True
                finally:
                    recovery_error = sys.exception()
                    if recovery_error is not None:
                        extend_cleanup_failures(
                            recovery_error, getattr(error, "cleanup_failures", ())
                        )
            except SpectrumAnalyzerCommunicationError as error:
                self._remember_cleanup_failures(error)
                if self.spectrum_recovery is None or self.power_recovery is None:
                    raise
                try:
                    self.recover_spectrum(error, frequency)
                    retry_prepared = True
                finally:
                    recovery_error = sys.exception()
                    if recovery_error is not None:
                        extend_cleanup_failures(
                            recovery_error, getattr(error, "cleanup_failures", ())
                        )

    def _remember_cleanup_failures(self, error: BaseException) -> None:
        """收集恢复前局部清理失败；按异常对象身份去重，结果跨重试保留。"""
        failures = tuple(getattr(error, "cleanup_failures", ()))
        known = tuple(item[1] for item in self._cleanup_failures)
        additions: list[CleanupFailure] = []
        for action, failure in failures:
            if any(failure is known_failure for known_failure in known):
                continue
            known = known + (failure,)
            additions.append((action, failure))
        self._cleanup_failures += tuple(additions)
        for action, failure in additions:
            logger.error(
                "主功放恢复前的局部清理失败 run_id=%s action=%s error=%s",
                self.run_id,
                action,
                failure,
            )

    def power_off_with_recovery(self, power_off: Callable[[], None]) -> None:
        """安全下电遇电源通信故障时重连一次并完成下电。

        重连失败或重试下电仍失败都不得伪装成已释放：保留端口的人工确认状态，
        并让原始清理错误带着结构化的第二次失败继续上抛。
        """
        port = self.power_recovery
        try:
            power_off()
        except CleanupError as error:
            fault = power_communication_fault(error)
            if fault is None or port is None:
                raise
            try:
                self._recover_supply(fault, verify_bias=False)
            except _RETRIABLE_RECOVERY_ERRORS as recovery_error:
                message = f"安全下电未完成，偏置状态待人工确认: {recovery_error}"
                port.hold_power_shutdown(message, supply_id=fault.supply_id)
                self._record_cleanup_failure_fact(
                    error, "安全下电重连", recovery_error,
                    summary=f"安全下电重连失败: {recovery_error}",
                )
                self._event(fault.supply_id, "failed", message)
                raise error from recovery_error
            try:
                power_off()
            except _RETRIABLE_RECOVERY_ERRORS as retry_error:
                message = f"安全下电重试失败，偏置状态待人工确认: {retry_error}"
                port.hold_power_shutdown(message, supply_id=fault.supply_id)
                self._record_cleanup_failure_fact(
                    error, "安全下电重试", retry_error,
                    summary=f"安全下电重试失败: {retry_error}",
                )
                self._event(fault.supply_id, "failed", message)
                raise error from retry_error
            self._event(fault.supply_id, "recovered", "通信已恢复，安全下电已完成")

    @staticmethod
    def _record_cleanup_failure_fact(
        error: CleanupError,
        action: str,
        failure: BaseException | str,
        *,
        summary: str | None = None,
    ) -> None:
        """把随后发现的关断失败同时登记到异常消息与清理事实。

        重连失败或第二次关断失败都发生在原清理异常抛出之后；只挂在异常链上会让
        阶段终态记录只看到第一次失败。``cleanup_failures`` 是清理事实合并入口，
        ``add_failure`` 保证 ``errors`` 与持久化消息同步。
        """
        error.add_failure(action, failure, summary=summary)
        existing = tuple(getattr(error, "cleanup_failures", ()))
        if not any(item[1] is failure for item in existing):
            error.cleanup_failures = existing + ((action, failure),)
