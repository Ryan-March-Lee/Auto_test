"""Ceyear 4082F 的固定测量带宽；每个新会话只配置一次。"""

from __future__ import annotations

import math
from time import monotonic
from typing import Protocol

from application.errors import DeviceCapabilityError, MeasurementError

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
    """在测量前设置手动带宽并回读验证，所有 I/O 共享一个超时预算。"""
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

    analyzer.set_resolution_bandwidth_auto(False, timeout_s=remaining("BAND:RES:AUTO"))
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
    return actual_rbw, actual_vbw


def _require_applied(actual: float, expected: float, query: str) -> None:
    # 设备可能静默钳位且 SYST:ERR? 仍返回无错，必须比对数值。
    if not math.isclose(actual, expected, rel_tol=_BANDWIDTH_RELATIVE_TOLERANCE):
        raise SpectrumAnalyzerBandwidthError(
            f"频谱仪带宽未生效：{query} 目标 {expected:g} Hz，回读 {actual:g} Hz"
        )
