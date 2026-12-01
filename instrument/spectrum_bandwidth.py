"""Ceyear 4082F 的固定测量带宽；每个新会话只配置一次。"""

from __future__ import annotations

import math
from time import monotonic
from typing import Protocol

from application.errors import AutoTestError, DeviceCapabilityError, MeasurementError, ProtocolError

from .transport import ScpiTransportTimeoutError


DEFAULT_RESOLUTION_BANDWIDTH_HZ = 1_000_000.0
DEFAULT_VIDEO_BANDWIDTH_HZ = 300_000.0
SPECTRUM_RBW_MIN_HZ = 0.1
SPECTRUM_RBW_MAX_HZ = 20e6
SPECTRUM_VBW_MIN_HZ = 1.0
SPECTRUM_VBW_MAX_HZ = 20e6
_BANDWIDTH_RELATIVE_TOLERANCE = 1e-6


class _BandwidthControl(Protocol):
    """装配专用能力，不扩大测量服务端口。"""

    def set_resolution_bandwidth_auto(self, enabled: bool, *, timeout_s: float) -> None: ...
    def set_video_bandwidth_auto(self, enabled: bool, *, timeout_s: float) -> None: ...
    def set_resolution_bandwidth_hz(self, bandwidth_hz: float, *, timeout_s: float) -> None: ...
    def set_video_bandwidth_hz(self, bandwidth_hz: float, *, timeout_s: float) -> None: ...
    def read_resolution_bandwidth_auto(self, *, timeout_s: float) -> bool: ...
    def read_video_bandwidth_auto(self, *, timeout_s: float) -> bool: ...
    def read_resolution_bandwidth_hz(self, *, timeout_s: float) -> float: ...
    def read_video_bandwidth_hz(self, *, timeout_s: float) -> float: ...


class SpectrumAnalyzerBandwidthError(MeasurementError, ValueError):
    """设备回读有效，但未达到规定的带宽或手动模式。"""


def require_supported_spectrum_analyzer(identity: str) -> None:
    """在任何带宽写入之前，对照 SCPI 身份的厂商和型号字段。"""
    fields = [field.strip().casefold() for field in identity.split(",")]
    if len(fields) < 2 or fields[0] not in {"ceyear", "ceyear technologies"} or fields[1] != "4082f":
        raise DeviceCapabilityError(f"固定带宽仅支持 Ceyear 4082F；频谱仪 *IDN? 返回 {identity!r}")


def apply_spectrum_analyzer_bandwidth(
    analyzer: _BandwidthControl, *, timeout_s: float = 5.0,
) -> tuple[float, float]:
    """设置与回读共用 timeout_s；写入失败后的恢复另有同样长的独立预算。"""
    try:
        timeout_s = float(timeout_s)
    except (TypeError, ValueError) as exc:
        raise ValueError("timeout_s 必须是数字") from exc
    if not math.isfinite(timeout_s) or timeout_s <= 0:
        raise ValueError("timeout_s 必须是有限正数")
    rbw, vbw = DEFAULT_RESOLUTION_BANDWIDTH_HZ, DEFAULT_VIDEO_BANDWIDTH_HZ
    if not (SPECTRUM_RBW_MIN_HZ <= rbw <= SPECTRUM_RBW_MAX_HZ
            and SPECTRUM_VBW_MIN_HZ <= vbw <= SPECTRUM_VBW_MAX_HZ):
        raise ValueError("固定 RBW/VBW 超出 Ceyear 4082F 规格")
    deadline = monotonic() + timeout_s

    def remaining(command: str) -> float:
        budget = deadline - monotonic()
        if budget <= 0:
            raise ScpiTransportTimeoutError("频谱仪固定带宽初始化超时", operation="bandwidth", command=command)
        return budget

    # 先保存原状态；读不到原状态时不写入，写入失败时尽力恢复。
    previous = (
        analyzer.read_resolution_bandwidth_hz(timeout_s=remaining("BAND:RES?")),
        analyzer.read_video_bandwidth_hz(timeout_s=remaining("BAND:VID?")),
        analyzer.read_resolution_bandwidth_auto(timeout_s=remaining("BAND:RES:AUTO?")),
        analyzer.read_video_bandwidth_auto(timeout_s=remaining("BAND:VID:AUTO?")),
    )
    first_write_timeout = remaining("BAND:RES:AUTO")
    try:
        # 先关自动耦合，再写两项，避免第二项写入改变第一项。
        analyzer.set_resolution_bandwidth_auto(False, timeout_s=first_write_timeout)
        analyzer.set_video_bandwidth_auto(False, timeout_s=remaining("BAND:VID:AUTO"))
        analyzer.set_resolution_bandwidth_hz(rbw, timeout_s=remaining("BAND:RES"))
        analyzer.set_video_bandwidth_hz(vbw, timeout_s=remaining("BAND:VID"))

        # 先写两项再回读，以发现 VBW 写入对 RBW 的联动。每项读完立即校验。
        actual_rbw = analyzer.read_resolution_bandwidth_hz(timeout_s=remaining("BAND:RES?"))
        _require_applied(actual_rbw, rbw, "BAND:RES?")
        actual_vbw = analyzer.read_video_bandwidth_hz(timeout_s=remaining("BAND:VID?"))
        _require_applied(actual_vbw, vbw, "BAND:VID?")
        if analyzer.read_resolution_bandwidth_auto(timeout_s=remaining("BAND:RES:AUTO?")):
            raise SpectrumAnalyzerBandwidthError("频谱仪 RBW 仍在自动模式：BAND:RES:AUTO?")
        if analyzer.read_video_bandwidth_auto(timeout_s=remaining("BAND:VID:AUTO?")):
            raise SpectrumAnalyzerBandwidthError("频谱仪 VBW 仍在自动模式：BAND:VID:AUTO?")
        remaining("BAND:VID:AUTO?")
        return actual_rbw, actual_vbw
    except (AutoTestError, ValueError, RuntimeError, TypeError) as error:
        try:
            restore_spectrum_analyzer_bandwidth(analyzer, previous, timeout_s=timeout_s)
        except (AutoTestError, ValueError, RuntimeError, TypeError) as restore_error:
            error.add_note(f"频谱仪带宽失败后的状态恢复也失败：{restore_error}")
        raise


def _require_applied(actual: float, expected: float, query: str) -> None:
    # 设备可能静默钳位且 SYST:ERR? 仍返回无错，必须比对数值。
    try:
        actual = float(actual)
    except (TypeError, ValueError) as exc:
        raise ProtocolError(f"频谱仪返回无效带宽：{query}: {actual!r}") from exc
    if not math.isfinite(actual) or actual <= 0:
        raise ProtocolError(f"频谱仪返回无效带宽：{query}: {actual!r}")
    if not math.isclose(actual, expected, rel_tol=_BANDWIDTH_RELATIVE_TOLERANCE):
        raise SpectrumAnalyzerBandwidthError(
            f"频谱仪带宽未生效：{query} 目标 {expected:g} Hz，回读 {actual:g} Hz"
        )


def restore_spectrum_analyzer_bandwidth(
    analyzer: _BandwidthControl,
    previous: tuple[float, float, bool, bool],
    *,
    timeout_s: float,
) -> None:
    """尽力恢复固定初始化前的状态；恢复有独立预算，并为每步保留时间片。"""
    rbw, vbw, rbw_auto, vbw_auto = previous
    deadline = monotonic() + timeout_s
    failures: list[Exception] = []
    operation_timeout = timeout_s / 10  # 最多八项 I/O，余量留给调度与校验。

    def recovery_budget(command: str) -> float:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise ScpiTransportTimeoutError(
                "频谱仪带宽状态恢复超时", operation="bandwidth", command=command
            )
        return min(operation_timeout, remaining)

    def call(action, command: str) -> None:
        try:
            action(timeout_s=recovery_budget(command))
        except (AutoTestError, ValueError, RuntimeError, TypeError) as error:
            failures.append(error)

    if not rbw_auto:
        call(lambda *, timeout_s: analyzer.set_resolution_bandwidth_auto(False, timeout_s=timeout_s), "BAND:RES:AUTO")
    if not vbw_auto:
        call(lambda *, timeout_s: analyzer.set_video_bandwidth_auto(False, timeout_s=timeout_s), "BAND:VID:AUTO")
    if not rbw_auto:
        call(lambda *, timeout_s: analyzer.set_resolution_bandwidth_hz(rbw, timeout_s=timeout_s), "BAND:RES")
    if not vbw_auto:
        call(lambda *, timeout_s: analyzer.set_video_bandwidth_hz(vbw, timeout_s=timeout_s), "BAND:VID")
    if rbw_auto:
        call(lambda *, timeout_s: analyzer.set_resolution_bandwidth_auto(True, timeout_s=timeout_s), "BAND:RES:AUTO")
    if vbw_auto:
        call(lambda *, timeout_s: analyzer.set_video_bandwidth_auto(True, timeout_s=timeout_s), "BAND:VID:AUTO")

    def verify(action, query: str, expected: float | bool) -> None:
        try:
            actual = action(timeout_s=recovery_budget(query))
            if isinstance(expected, bool):
                if actual is not expected:
                    raise SpectrumAnalyzerBandwidthError(
                        f"恢复后 {query} 目标 {expected}，回读 {actual}"
                    )
            else:
                _require_applied(actual, float(expected), query)
        except (AutoTestError, ValueError, RuntimeError, TypeError) as error:
            failures.append(error)

    verify(analyzer.read_resolution_bandwidth_auto, "BAND:RES:AUTO?", rbw_auto)
    verify(analyzer.read_video_bandwidth_auto, "BAND:VID:AUTO?", vbw_auto)
    if not rbw_auto:
        verify(analyzer.read_resolution_bandwidth_hz, "BAND:RES?", rbw)
    if not vbw_auto:
        verify(analyzer.read_video_bandwidth_hz, "BAND:VID?", vbw)
    if monotonic() >= deadline:
        failures.append(ScpiTransportTimeoutError("频谱仪带宽状态恢复超时", operation="bandwidth"))
    if failures:
        raise RuntimeError("；".join(str(error) for error in failures)) from failures[0]
