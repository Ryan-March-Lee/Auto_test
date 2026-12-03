"""在开启电源组之前应用并验证冻结的 DP800 保护设置。"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING

from application.errors import DeviceCapabilityError, ProtocolError
from infrastructure.logging.app_logging import get_logger

if TYPE_CHECKING:
    from .assembly_plan import HardwareAssemblyPlan
    from .drivers import ScpiPowerSupplyDriver

_SCPI_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?")
ProtectionSettings = tuple[bool | None, float | None, bool | None, float | None]
logger = get_logger(__name__)


class PowerProtectionSetup:
    def __init__(self, drivers: Mapping[str, ScpiPowerSupplyDriver], plan: HardwareAssemblyPlan) -> None:
        self._channels = {
            f"{supply.supply_id}/{channel}": (drivers[supply.supply_id], channel, settings)
            for supply in plan.supplies
            for channel, settings in supply.protections.items()
        }

    def check_before_writes(
        self, tokens: tuple[str, ...], check_cancelled: Callable[[], None] | None, *,
        phase: str, clear_history: bool = False,
    ) -> None:
        # 先检查整组；后面的通道失败时，不允许先开启前面的通道。
        for token in tokens:
            driver, channel, settings = self._channels[token]
            query = _checked_query(driver, check_cancelled)
            if output_state(query(f"OUTP? {channel}"), f"{token} 输出状态"):
                raise DeviceCapabilityError(f"{token} 输出未关闭，禁止写入电源参数和上电")
            for kind, enabled, threshold in _settings(settings):
                _require_configured(token, kind, enabled, threshold)
                if threshold is None:
                    raise DeviceCapabilityError(f"{token} 冻结配置缺少有效的 {kind} 阈值")
        if clear_history:
            self._clear_history(tokens, check_cancelled, phase=phase)
        else:
            self.check_alarms(tokens, check_cancelled, phase=phase)

    def _clear_history(
        self, tokens: tuple[str, ...], check_cancelled: Callable[[], None] | None, *, phase: str
    ) -> None:
        alarms = []
        for token in tokens:
            driver, channel, settings = self._channels[token]
            query = _checked_query(driver, check_cancelled)
            for kind, _, _ in _settings(settings):
                if _alarm_present(query, token, channel, kind, phase=phase):
                    alarms.append((token, kind))

        for token, kind in alarms:
            driver, channel, _ = self._channels[token]
            _clear_alarm_label(driver, token, channel, kind, check_cancelled)

        if alarms:
            self.check_alarms(tokens, check_cancelled, phase="清除历史标记后复查时")

    def check_alarms(
        self, tokens: tuple[str, ...], check_cancelled: Callable[[], None] | None, *, phase: str
    ) -> None:
        for token in tokens:
            driver, channel, settings = self._channels[token]
            query = _checked_query(driver, check_cancelled)
            for kind, _, _ in _settings(settings):
                _require_alarm_clear(query, token, channel, kind, phase=phase)

    def __call__(self, tokens: tuple[str, ...], check_cancelled: Callable[[], None] | None) -> None:
        self.check_before_writes(tokens, check_cancelled, phase="写入保护配置前")

        def check() -> None:
            if check_cancelled is not None:
                check_cancelled()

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
            query = _checked_query(driver, check_cancelled)
            for kind, enabled, threshold in _settings(settings):
                verify_protection(
                    query, token, channel, kind, enabled, threshold,
                    verify_inactive_threshold=True, alarm_phase="写入保护配置后",
                )


def _checked_query(
    driver: ScpiPowerSupplyDriver, check_cancelled: Callable[[], None] | None
) -> Callable[[str], str]:
    def query(command: str) -> str:
        if check_cancelled is not None:
            check_cancelled()
        return driver.transport.query(command).strip()

    return query


def _settings(settings: ProtectionSettings):
    ovp_enabled, ovp_threshold, ocp_enabled, ocp_threshold = settings
    return (("OVP", ovp_enabled, ovp_threshold), ("OCP", ocp_enabled, ocp_threshold))


def _require_configured(token: str, protection: str, enabled: bool | None, threshold: float | None) -> None:
    if enabled is None:
        raise DeviceCapabilityError(f"{token} 冻结配置未明确 {protection} 启用状态")
    if enabled and (threshold is None or threshold <= 0):
        raise DeviceCapabilityError(f"{token} 冻结配置缺少有效的 {protection} 阈值")


def _alarm_present(
    query: Callable[[str], str], token: str, channel: str, protection: str, *, phase: str | None
) -> bool:
    alarm = query(f":OUTP:{protection}:QUES? {channel}").upper()
    if alarm not in {"YES", "NO"}:
        context = f"（{phase}）" if phase is not None else ""
        raise ProtocolError(f"{token} {protection} 告警状态无法识别{context}：{alarm!r}")
    return alarm == "YES"


def _clear_alarm_label(
    driver: ScpiPowerSupplyDriver, token: str, channel: str, protection: str,
    check_cancelled: Callable[[], None] | None,
) -> None:
    query = _checked_query(driver, check_cancelled)
    source, label, unit = _protection_quantity(protection)
    threshold = read_number(query(f":OUTP:{protection}:VAL? {channel}"), f"{token} {protection} 阈值")
    setting = read_number(query(f":SOURce{channel.removeprefix('CH')}:{source}?"), f"{token} {label}")
    measured = read_number(query(f":MEASure:{source}? {channel}"), f"{token} 实测值")
    if max(setting, measured) >= threshold:
        raise DeviceCapabilityError(
            f"{token} {label} {setting:g} {unit} 或实测值 {measured:g} {unit} 未低于 "
            f"{protection} 阈值 {threshold:g} {unit}，禁止清除告警和上电"
        )
    if output_state(query(f"OUTP? {channel}"), f"{token} 输出状态"):
        raise DeviceCapabilityError(f"{token} 输出未关闭，禁止清除 {protection} 告警和上电")
    if check_cancelled is not None:
        check_cancelled()
    # DP800 的 OUTPut 形式只清标记；SOURce 形式会同时开启输出。
    driver.transport.write(f":OUTP:{protection}:CLEAR {channel}")
    if output_state(query(f"OUTP? {channel}"), f"{token} 输出状态"):
        raise DeviceCapabilityError(f"{token} 清除 {protection} 告警后输出未关闭，已停止测量")
    _require_alarm_clear(query, token, channel, protection, phase="清除历史标记后仍")
    logger.info("%s 已清除上电前的 %s 告警标记，输出仍关闭", token, protection)


def _protection_quantity(protection: str) -> tuple[str, str, str]:
    return ("VOLTage", "电压设定", "V") if protection == "OVP" else ("CURRent", "限流设定", "A")


def _require_alarm_clear(
    query: Callable[[str], str], token: str, channel: str, protection: str, *, phase: str | None = None
) -> None:
    if _alarm_present(query, token, channel, protection, phase=phase):
        if phase is None:  # 掉线恢复保持原有联锁和错误信息。
            raise DeviceCapabilityError(f"{token} {protection} 保护已触发")
        source, label, unit = _protection_quantity(protection)
        number = channel.removeprefix("CH")
        details = []
        for command, field in (
            (f":SOURce{number}:{source}?", label),
            (f":OUTP:{protection}:VAL? {channel}", f"{protection} 阈值"),
        ):
            try:
                value = read_number(query(command), f"{token} {field}")
            except ProtocolError:
                details.append(f"{field}回读失败")
            else:
                details.append(f"{field} {value:g} {unit}")
        raise DeviceCapabilityError(f"{token} {phase}检测到 {protection} 告警，未上电（{'；'.join(details)}）")


def verify_protection(
    query: Callable[[str], str],
    token: str,
    channel: str,
    protection: str,
    expected_enabled: bool | None,
    expected_threshold: float | None,
    *,
    verify_inactive_threshold: bool = False,
    alarm_phase: str | None = None,
) -> None:
    _require_alarm_clear(query, token, channel, protection, phase=alarm_phase)
    enabled = output_state(query(f":OUTP:{protection}? {channel}"), f"{token} {protection} 启用状态")
    if expected_enabled is not None and enabled != expected_enabled:
        raise DeviceCapabilityError(
            f"{token} {protection} 启用状态与冻结配置不一致"
            f"（期望 {'ON' if expected_enabled else 'OFF'}，回读 {'ON' if enabled else 'OFF'}）"
        )
    _require_configured(token, protection, expected_enabled, expected_threshold)
    # 关闭保护时，零阈值是配置占位值，DP800 不接受；恢复只核验生效的阈值。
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
