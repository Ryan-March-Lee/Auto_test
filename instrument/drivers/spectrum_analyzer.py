"""SCPI spectrum-analyzer driver."""

from __future__ import annotations

import math
import re
import sys
from time import monotonic

from application.errors import MeasurementError, ProtocolError
from application.measurements.cleanup import attach_secondary_error, finish_action

from ..transport.scpi_transport import ScpiTransportError, ScpiTransportTimeoutError
from ._base import DriverTransport, ScpiDriverBase


class SpectrumAnalyzerMeasurementError(MeasurementError, ValueError):
    """Raised when a spectrum-analyzer measurement cannot be interpreted."""


class SpectrumAnalyzerDeviceError(SpectrumAnalyzerMeasurementError):
    """Raised when the analyzer returns a SCPI device-error response."""


#: 落点异常时重新采集，而不是对同一条轨迹反复搜峰。
PEAK_MEASUREMENT_MAX_ATTEMPTS = 3
#: 扫描超时也要尽力恢复原模式；恢复与测量分别限时。
SWEEP_MODE_RESTORE_TIMEOUT_S = 1.0


class ScpiSpectrumAnalyzerDriver(ScpiDriverBase):
    """SCPI 频谱仪驱动。

    每次读数都触发一次单次扫描，且只在逐扫刷新、未冻结的轨迹上读取峰值。
    marker 落点用于发现范围不一致，不能证明同频切功率后的轨迹新鲜度。
    """

    def __init__(self, transport: DriverTransport, *,
                 min_frequency_hz: float | None = None,
                 max_frequency_hz: float | None = None,
                 min_span_hz: float | None = None,
                 max_span_hz: float | None = None,
                 min_resolution_bandwidth_hz: float | None = None,
                 max_resolution_bandwidth_hz: float | None = None,
                 min_video_bandwidth_hz: float | None = None,
                 max_video_bandwidth_hz: float | None = None) -> None:
        super().__init__(transport)
        # 最近一次成功下发的中心频率/span（Hz）：读取峰值时用它判断 marker 是否落在
        # **当前**扫描范围，而不是上一条轨迹留下的位置。
        self._center_frequency_hz: float | None = None
        self._span_hz: float | None = None
        raw_limits = {
            "frequency_hz": (min_frequency_hz, max_frequency_hz),
            "span_hz": (min_span_hz, max_span_hz),
            "resolution_bandwidth_hz": (min_resolution_bandwidth_hz, max_resolution_bandwidth_hz),
            "video_bandwidth_hz": (min_video_bandwidth_hz, max_video_bandwidth_hz),
        }
        self._range_limits = {
            name: self._validate_limits(name, limits)
            for name, limits in raw_limits.items()
        }

    def set_center_frequency_hz(self, frequency_hz: float, *, timeout_s: float = 5.0) -> None:
        frequency_hz = self._validate_value(frequency_hz, "frequency_hz")
        self._set_timeout(timeout_s)
        self._require_connected()
        programmed = f"{frequency_hz:g}"
        self.transport.write(f"FREQ:CENT {programmed}")
        self._center_frequency_hz = float(programmed)

    def set_span_hz(self, span_hz: float, *, timeout_s: float = 5.0) -> None:
        span_hz = self._validate_value(span_hz, "span_hz")
        self._set_timeout(timeout_s)
        self._require_connected()
        programmed = f"{span_hz:g}"
        self.transport.write(f"FREQ:SPAN {programmed}")
        self._span_hz = float(programmed)

    def set_resolution_bandwidth_hz(self, bandwidth_hz: float, *, timeout_s: float = 5.0) -> None:
        bandwidth_hz = self._validate_value(bandwidth_hz, "resolution_bandwidth_hz")
        self._set_timeout(timeout_s)
        self._require_connected()
        self.transport.write(f"BAND:RES {bandwidth_hz:g}")

    def read_resolution_bandwidth_hz(self, *, timeout_s: float = 5.0) -> float:
        return self._read_bandwidth_hz("BAND:RES?", timeout_s)

    def set_video_bandwidth_hz(self, bandwidth_hz: float, *, timeout_s: float = 5.0) -> None:
        bandwidth_hz = self._validate_value(bandwidth_hz, "video_bandwidth_hz")
        self._set_timeout(timeout_s)
        self._require_connected()
        self.transport.write(f"BAND:VID {bandwidth_hz:g}")

    def read_video_bandwidth_hz(self, *, timeout_s: float = 5.0) -> float:
        return self._read_bandwidth_hz("BAND:VID?", timeout_s)

    def set_resolution_bandwidth_auto(self, enabled: bool, *, timeout_s: float = 5.0) -> None:
        self._set_bandwidth_auto("BAND:RES:AUTO", enabled, timeout_s)

    def set_video_bandwidth_auto(self, enabled: bool, *, timeout_s: float = 5.0) -> None:
        self._set_bandwidth_auto("BAND:VID:AUTO", enabled, timeout_s)

    def read_resolution_bandwidth_auto(self, *, timeout_s: float = 5.0) -> bool:
        return self._read_bandwidth_auto("BAND:RES:AUTO?", timeout_s)

    def read_video_bandwidth_auto(self, *, timeout_s: float = 5.0) -> bool:
        return self._read_bandwidth_auto("BAND:VID:AUTO?", timeout_s)

    def _set_bandwidth_auto(self, command: str, enabled: bool, timeout_s: float) -> None:
        if not isinstance(enabled, bool):
            raise TypeError("enabled 必须是 bool")
        self._require_connected()
        self._set_timeout(timeout_s)
        self.transport.write(f"{command} {'ON' if enabled else 'OFF'}")

    def _query_bandwidth(self, command: str, timeout_s: float) -> str:
        self._require_connected()
        # VISA query 内部的写、读共享调用方分配给本次查询的预算。
        self._set_timeout(timeout_s / 2)
        response = self.transport.query(command)
        if not isinstance(response, str):
            raise ProtocolError(f"频谱仪返回非文本响应：{command}: {response!r}")
        return response.strip()

    def _read_bandwidth_hz(self, command: str, timeout_s: float) -> float:
        response = self._query_bandwidth(command, timeout_s)
        try:
            value = float(response)
        except (TypeError, ValueError) as exc:
            raise ProtocolError(f"频谱仪返回无效带宽：{command}: {response!r}") from exc
        if not math.isfinite(value) or value <= 0:
            raise ProtocolError(f"频谱仪返回无效带宽：{command}: {response!r}")
        return value

    def _read_bandwidth_auto(self, command: str, timeout_s: float) -> bool:
        response = self._query_bandwidth(command, timeout_s)
        normalized = response.upper()
        if normalized in {"1", "+1", "ON"}:
            return True
        if normalized in {"0", "+0", "OFF"}:
            return False
        raise ProtocolError(f"频谱仪返回无效自动带宽状态：{command}: {response!r}")

    def measure_peak_power_dbm(self, *, timeout_s: float = 10.0) -> float:
        """主动采集当前的峰值功率，所有采集尝试共享一个超时预算。"""
        self._set_timeout(timeout_s)
        self._require_connected()
        center_hz, span_hz = self._center_frequency_hz, self._span_hz
        if center_hz is None or span_hz is None:
            raise SpectrumAnalyzerMeasurementError("频谱仪必须先完成中心频率和 Span 配置")
        deadline = monotonic() + float(timeout_s)
        continuous = self._query_switch("INIT:CONT?", deadline)
        trace = self._query_integer("CALC:MARK1:TRAC?", deadline, minimum=1, maximum=6)
        trace_type = self._query(f"TRAC{trace}:TYPE?", deadline).upper()
        if trace_type not in {"WRIT", "WRITE"} or not self._query_switch(f"TRAC{trace}:UPD?", deadline):
            raise SpectrumAnalyzerMeasurementError(
                f"频谱仪 marker 1 的轨迹 {trace} 必须设为逐扫刷新（Write）且开启更新，"
                "不能使用保持、平均或冻结轨迹"
            )
        points = self._query_integer("SWE:POIN?", deadline, minimum=2)
        value = None
        completed = False
        try:
            if continuous:
                self._write("INIT:CONT OFF", deadline)
                self._wait_for_sweep(deadline)
            value = self._measure_single_sweep_peak(deadline, center_hz, span_hz, points)
            completed = True
        finally:
            # 测量失败时尽力恢复原扫描模式并回读（包含 ``INIT:CONT OFF`` 已生效后的
            # 协议错误与计划外原始异常）；恢复失败只作为次要诊断，不能取代主异常。
            # ``completed`` 防止调用者已有异常经 ``sys.exception`` 误判为本次失败；
            # KeyboardInterrupt/SystemExit 等 BaseException 保持原退出语义，不恢复不改写。
            primary = None if completed else sys.exception()
            if primary is None:
                if continuous:
                    self._restore_sweep_mode(continuous)
            elif isinstance(primary, Exception):
                finish_action(
                    lambda: self._restore_sweep_mode(continuous),
                    primary=primary,
                    on_error=lambda restore_error: attach_secondary_error(
                        primary,
                        "sweep_restore_error",
                        "频谱仪扫描模式恢复失败",
                        restore_error,
                    ),
                )
        return value

    def _measure_single_sweep_peak(
        self, deadline: float, center_hz: float, span_hz: float, points: int,
    ) -> float:
        for _ in range(PEAK_MEASUREMENT_MAX_ATTEMPTS):
            self._write("INIT:IMM", deadline)
            self._wait_for_sweep(deadline)
            self._require_no_device_error(deadline)
            if self._query_switch("INIT:CONT?", deadline):
                raise SpectrumAnalyzerMeasurementError("频谱仪未进入单次扫描，无法确认峰值来自同一条轨迹")
            # MAX 会移动 marker，明确使用绝对位置，避免把差值模式的 Y 当成 dBm。
            self._write("CALC:MARK1:MODE POS", deadline)
            self._write("CALC:MARK1:MAX", deadline)
            value = self._peak_reading(deadline)
            marker_hz = self._peak_marker_frequency(deadline)
            self._require_no_device_error(deadline)
            # 一个采样间距用于边缘误差，不使用固定 Hz 下限放大窄 span。
            if marker_hz >= 0 and abs(marker_hz - center_hz) <= span_hz / 2 + span_hz / (points - 1):
                return value
        raise SpectrumAnalyzerMeasurementError(
            f"峰值 marker 不在当前扫描轨迹范围内：{marker_hz / 1e9:g} GHz，"
            f"当前范围 {center_hz / 1e9:g} GHz ± {span_hz / 2e6:g} MHz，"
            f"重新采集 {PEAK_MEASUREMENT_MAX_ATTEMPTS} 次仍不匹配"
        )

    def _restore_sweep_mode(self, continuous: bool) -> None:
        deadline = monotonic() + SWEEP_MODE_RESTORE_TIMEOUT_S
        self._write("INIT:CONT ON" if continuous else "INIT:CONT OFF", deadline)
        if self._query_switch("INIT:CONT?", deadline) != continuous:
            raise SpectrumAnalyzerMeasurementError("频谱仪未恢复原扫描模式")

    def _wait_for_sweep(self, deadline: float) -> None:
        response = self._query("*OPC?", deadline)
        if response not in {"1", "+1"}:
            raise SpectrumAnalyzerMeasurementError(f"频谱仪未确认操作完成: *OPC?: {response!r}")

    def _peak_reading(self, deadline: float) -> float:
        """读取 ``CALC:MARK1:Y?`` 并把响应收敛为有限数值。"""
        response = self._query("CALC:MARK1:Y?", deadline)
        if not response:
            raise SpectrumAnalyzerMeasurementError("峰值功率查询返回空值")
        try:
            value = float(response)
        except (TypeError, ValueError) as exc:
            raise SpectrumAnalyzerMeasurementError(
                f"峰值功率查询返回非数字: CALC:MARK1:Y?: {response}"
            ) from exc
        if not math.isfinite(value):
            raise SpectrumAnalyzerMeasurementError(
                f"峰值功率查询返回非有限数字: CALC:MARK1:Y?: {response}"
            )
        return value

    def _peak_marker_frequency(self, deadline: float) -> float:
        """读取 marker 横坐标（Hz）；响应非法时按测量错误上报，不猜落点。"""
        response = self._query("CALC:MARK1:X?", deadline)
        if not response:
            raise SpectrumAnalyzerMeasurementError("峰值 marker 频率查询返回空值")
        try:
            marker_hz = float(response)
        except (TypeError, ValueError) as exc:
            raise SpectrumAnalyzerMeasurementError(
                f"峰值 marker 频率查询返回非数字: CALC:MARK1:X?: {response}"
            ) from exc
        if not math.isfinite(marker_hz):
            raise SpectrumAnalyzerMeasurementError(
                f"峰值 marker 频率查询返回非有限数字: CALC:MARK1:X?: {response}"
            )
        return marker_hz

    def _query_switch(self, command: str, deadline: float) -> bool:
        response = self._query(command, deadline).upper()
        if response in {"1", "+1", "ON"}:
            return True
        if response in {"0", "+0", "OFF"}:
            return False
        raise SpectrumAnalyzerMeasurementError(f"频谱仪返回无效开关状态: {command}: {response!r}")

    def _query_integer(
        self, command: str, deadline: float, *, minimum: int, maximum: int | None = None,
    ) -> int:
        response = self._query(command, deadline)
        try:
            value = int(response)
        except ValueError as error:
            raise SpectrumAnalyzerMeasurementError(f"频谱仪返回无效整数: {command}: {response!r}") from error
        if value < minimum or (maximum is not None and value > maximum):
            raise SpectrumAnalyzerMeasurementError(f"频谱仪返回越界整数: {command}: {value}")
        return value

    def _require_no_device_error(self, deadline: float) -> None:
        response = self._query("SYST:ERR?", deadline)
        try:
            code = int(response.split(",", 1)[0].strip())
        except ValueError as error:
            raise SpectrumAnalyzerMeasurementError(f"频谱仪返回无效错误状态: SYST:ERR?: {response!r}") from error
        if code != 0:
            raise SpectrumAnalyzerDeviceError(f"频谱仪返回设备错误: SYST:ERR?: {response}")

    def _query(self, command: str, deadline: float) -> str:
        # VISA query 内部的写、读各自使用同一个 I/O 超时，各分配一半剩余预算。
        self.transport.set_timeout_s(self._remaining(command, deadline) / 2)
        response = self.transport.query(command).strip()
        self._remaining(command, deadline)
        if _is_scpi_error_response(response):
            raise SpectrumAnalyzerDeviceError(f"频谱仪返回设备错误: {command}: {response}")
        return response

    def _write(self, command: str, deadline: float) -> None:
        self.transport.set_timeout_s(self._remaining(command, deadline))
        self.transport.write(command)
        self._remaining(command, deadline)

    @staticmethod
    def _remaining(command: str, deadline: float) -> float:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise ScpiTransportTimeoutError(
                "频谱仪峰值采集或扫描模式恢复超时", operation="sweep", command=command,
            )
        return remaining

    @staticmethod
    def _validate_limits(
        name: str, limits: tuple[float | None, float | None]
    ) -> tuple[float | None, float | None]:
        minimum, maximum = limits
        normalized: list[float | None] = []
        for value in limits:
            if value is None:
                normalized.append(None)
                continue
            try:
                numeric = float(value)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{name} 范围必须是数字") from exc
            if not math.isfinite(numeric) or numeric <= 0:
                raise ValueError(f"{name} 范围必须是有限正数")
            normalized.append(numeric)
        minimum, maximum = normalized
        if minimum is not None and maximum is not None and minimum > maximum:
            raise ValueError(f"{name} 最小范围不能大于最大范围")
        return minimum, maximum

    def _validate_value(self, value: float, name: str) -> float:
        value = self._positive(value, name)
        minimum, maximum = self._range_limits[name]
        if minimum is not None and value < float(minimum):
            raise ValueError(f"{name} 小于设备允许的最小值 {minimum:g}")
        if maximum is not None and value > float(maximum):
            raise ValueError(f"{name} 大于设备允许的最大值 {maximum:g}")
        return value


def _is_scpi_error_response(response: str) -> bool:
    """区分错误队列格式和合法的整数读数（例如 -100 dBm）。"""
    match = re.match(r"^([+-]?\d+)\s*,", response)
    return match is not None and int(match[1]) != 0
