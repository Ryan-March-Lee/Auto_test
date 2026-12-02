"""Apply and verify the frozen DP832A protections before enabling a power group."""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING

from application.errors import DeviceCapabilityError, ProtocolError

if TYPE_CHECKING:
    from .assembly_plan import HardwareAssemblyPlan
    from .drivers import ScpiPowerSupplyDriver

_SCPI_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?")
ProtectionSettings = tuple[bool | None, float | None, bool | None, float | None]


class PowerProtectionSetup:
    def __init__(self, drivers: Mapping[str, ScpiPowerSupplyDriver], plan: HardwareAssemblyPlan) -> None:
        self._channels = {
            f"{supply.supply_id}/{channel}": (drivers[supply.supply_id], channel, settings)
            for supply in plan.supplies
            for channel, settings in supply.protections.items()
        }

    def __call__(self, tokens: tuple[str, ...], check_cancelled: Callable[[], None] | None) -> None:
        def check() -> None:
            if check_cancelled is not None:
                check_cancelled()

        # 先检查整组；后面的通道失败时，不允许先开启前面的通道。
        for token in tokens:
            check()
            driver, channel, settings = self._channels[token]
            if output_state(driver.transport.query(f"OUTP? {channel}").strip(), f"{token} 输出状态"):
                raise DeviceCapabilityError(f"{token} 输出未关闭，禁止写入保护配置和上电")
            for kind, enabled, threshold in _settings(settings):
                _require_configured(token, kind, enabled, threshold)
                if threshold is None:
                    raise DeviceCapabilityError(f"{token} 冻结配置缺少有效的 {kind} 阈值")

        for token in tokens:
            driver, channel, settings = self._channels[token]
            for kind, enabled, threshold in _settings(settings):
                # 此时输出关闭。先关闭不使用的保护；要开启的保护先写阈值，避免沿用旧阈值。
                state, level = (
                    (driver.set_voltage_protection_state, driver.set_voltage_protection)
                    if kind == "OVP" else (driver.set_current_protection_state, driver.set_current_protection)
                )
                if enabled is False:
                    check()
                    state(channel, False)
                if threshold is not None and threshold > 0:
                    check()
                    level(channel, threshold)
                if enabled is True:
                    check()
                    state(channel, True)

        for token in tokens:
            driver, channel, settings = self._channels[token]

            def query(command: str) -> str:
                check()
                return driver.transport.query(command).strip()

            for kind, enabled, threshold in _settings(settings):
                verify_protection(query, token, channel, kind, enabled, threshold, verify_inactive_threshold=True)


def _settings(settings: ProtectionSettings):
    ovp_enabled, ovp_threshold, ocp_enabled, ocp_threshold = settings
    return (("OVP", ovp_enabled, ovp_threshold), ("OCP", ocp_enabled, ocp_threshold))


def _require_configured(token: str, protection: str, enabled: bool | None, threshold: float | None) -> None:
    if enabled is None:
        raise DeviceCapabilityError(f"{token} 冻结配置未明确 {protection} 启用状态")
    if enabled and (threshold is None or threshold <= 0):
        raise DeviceCapabilityError(f"{token} 冻结配置缺少有效的 {protection} 阈值")


def verify_protection(
    query: Callable[[str], str],
    token: str,
    channel: str,
    protection: str,
    expected_enabled: bool | None,
    expected_threshold: float | None,
    *,
    verify_inactive_threshold: bool = False,
) -> None:
    alarm = query(f":OUTP:{protection}:QUES? {channel}").upper()
    if alarm == "YES":
        raise DeviceCapabilityError(f"{token} {protection} 保护已触发")
    if alarm != "NO":
        raise ProtocolError(f"{token} {protection} 告警状态无法识别：{alarm!r}")
    enabled = output_state(query(f":OUTP:{protection}? {channel}"), f"{token} {protection} 启用状态")
    if expected_enabled is not None and enabled != expected_enabled:
        raise DeviceCapabilityError(
            f"{token} {protection} 启用状态与冻结配置不一致"
            f"（期望 {'ON' if expected_enabled else 'OFF'}，回读 {'ON' if enabled else 'OFF'}）"
        )
    _require_configured(token, protection, expected_enabled, expected_threshold)
    # 关闭保护时，零阈值是配置占位值，DP832A 不接受；恢复只核验生效的阈值。
    if expected_threshold is None or expected_threshold <= 0 or not (enabled or verify_inactive_threshold):
        return
    threshold = read_number(query(f":OUTP:{protection}:VAL? {channel}"), f"{token} {protection} 阈值")
    require_near(token, f"{protection} 阈值", threshold, expected_threshold, 0.001)


def output_state(response: str, label: str) -> bool:
    if response.upper() in {"1", "ON"}:
        return True
    if response.upper() in {"0", "OFF"}:
        return False
    raise ProtocolError(f"{label} 无法识别：{response!r}")


def read_number(response: str, label: str) -> float:
    if not _SCPI_NUMBER.fullmatch(response):
        raise ProtocolError(f"{label} 无法解析：{response!r}")
    value = float(response)
    if not math.isfinite(value) or value < 0:
        raise ProtocolError(f"{label} 返回无效值：{response!r}")
    return value


def require_near(token: str, label: str, actual: float, expected: float, tolerance: float) -> None:
    if abs(actual - expected) > tolerance:
        raise DeviceCapabilityError(f"{token} {label} {actual:g} 偏离冻结值 {expected:g}（容差 {tolerance:g}）")
