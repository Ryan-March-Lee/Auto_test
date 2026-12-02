"""生产供电支持的 RIGOL DP800 型号和 DP821A 通道规格。"""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING

from application.errors import DeviceCapabilityError, ProtocolError
from domain.instruments.models import InstrumentIdentity

if TYPE_CHECKING:
    from .assembly_plan import HardwareAssemblyPlan, SupplyPlan


DP832A = "DP832A"
DP821A = "DP821A"
SUPPORTED_MODELS = (DP832A, DP821A)
_RIGOL_VENDORS = frozenset({"rigol technologies", "rigol"})


@dataclass(frozen=True)
class _ChannelLimits:
    voltage: float
    current: float
    ovp_max: float
    ocp_min: float
    ocp_max: float
    voltage_tolerance_offset: float
    voltage_tolerance_ratio: float

    def require_setpoints(self, label: str, voltage: float | None, current: float | None) -> None:
        _require_range(label, "工作电压", voltage, 0, self.voltage, "V")
        _require_range(label, "限流", current, 0, self.current, "A")


# RIGOL DP800 数据手册额定输出与精度，以及编程指南表 2-2 的保护阈值范围。
# 恢复时将电压设定精度与电压回读精度相加，再与冻结工作值比较。
DP821A_CHANNELS = MappingProxyType({
    "CH1": _ChannelLimits(60, 1, 66, 0.0001, 1.1, 0.050, 0.002),
    "CH2": _ChannelLimits(8, 10, 8.8, 0.001, 11, 0.015, 0.001),
})


def parse_power_identity(response: str, label: str) -> InstrumentIdentity:
    try:
        return InstrumentIdentity.from_idn(response)
    except ValueError as error:
        raise ProtocolError(f"{label} 无法解析 *IDN?：{response!r}") from error


def is_supported_power_identity(identity: InstrumentIdentity) -> bool:
    return (
        identity.vendor.casefold() in _RIGOL_VENDORS
        and identity.model in SUPPORTED_MODELS
        and identity.order_no is None
    )


def power_output_check_channels(
    plan: HardwareAssemblyPlan, supply: SupplyPlan, response: str,
) -> tuple[str, tuple[str, ...]]:
    """核对连接的型号和冻结配置，返回实测型号及上电前要检查的通道。"""
    label = f"生产电源 {supply.label}"
    identity = parse_power_identity(response, label)
    model = identity.model
    if not is_supported_power_identity(identity):
        raise DeviceCapabilityError(
            f"{label} 不支持用于生产供电（支持 RIGOL {' / '.join(SUPPORTED_MODELS)}）：{response}"
        )
    if supply.model and model != supply.model:
        raise DeviceCapabilityError(f"{label} 型号与配置不符：期望 {supply.model}，设备应答 {model}")
    if model != DP821A:
        return model, supply.declared_channels

    for channel in supply.declared_channels:
        if channel not in DP821A_CHANNELS:
            raise DeviceCapabilityError(f"{label} {model} 没有通道 {channel}，只支持 CH1 / CH2")
    for group in (plan.driver_power_plan, plan.dut_power_plan):
        for step in group.channels:
            supply_id, _, channel = step.channel.partition("/")
            if supply_id != supply.supply_id:
                continue
            limits = DP821A_CHANNELS[channel]
            channel_label = f"{label}/{channel} ({model})"
            limits.require_setpoints(channel_label, step.voltage_v, step.current_a)
            _, ovp, _, ocp = supply.protections[channel]
            # 零阈值由保护流程处理（关闭时是占位值，不写入硬件）。
            if ovp:
                _require_range(channel_label, "OVP 阈值", ovp, 0.001, limits.ovp_max, "V")
            if ocp:
                _require_range(channel_label, "OCP 阈值", ocp, limits.ocp_min, limits.ocp_max, "A")
    return model, tuple(DP821A_CHANNELS)


def _require_range(
    label: str, setting: str, value: float | None, minimum: float, maximum: float, unit: str,
) -> None:
    if value is not None and not minimum <= value <= maximum:
        raise DeviceCapabilityError(
            f"{label} {setting} {value:g} {unit} 超出范围（{minimum:g}–{maximum:g} {unit}）"
        )
