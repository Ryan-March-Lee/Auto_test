"""定向恢复一台在用电源的 VISA 路由，所有仪器操作均为只读查询。"""

from __future__ import annotations

import ipaddress
import math
import re
import time
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from pyvisa.errors import Error as VisaError

from application.errors import DeviceCapabilityError, DeviceConnectionError, ProtocolError
from domain.instruments.models import InstrumentIdentity, normalize_full_code
from infrastructure.discovery.instrument_discovery import InstrumentScanner
from infrastructure.logging.app_logging import get_logger

from .assembly_plan import HardwareAssemblyPlan, SupplyPlan
from .drivers import ScpiPowerSupplyDriver
from .power_control import PowerChannelStep
from .transport import VisaScpiTransport
from .transport.scpi_transport import ScpiTransportError

logger = get_logger(__name__)

POWER_SUPPLY_MODEL = "DP832A"
_RIGOL_VENDORS = frozenset({"rigol technologies", "rigol"})
_TCP_PROBE_TIMEOUT_S = 0.25
_OPEN_TIMEOUT_S = 0.8
_QUERY_TIMEOUT_S = 0.6
_RECOVERY_BUDGET_S = 12.0
_SCPI_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?")
_ProtectionSettings = tuple[bool | None, float | None, bool | None, float | None]


class _RecoveryBudget:
    def __init__(self, check_cancelled: Callable[[], None]) -> None:
        self.check_cancelled = check_cancelled
        self.deadline = time.monotonic() + _RECOVERY_BUDGET_S

    def remaining(self) -> float:
        self.check_cancelled()
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise DeviceConnectionError("电源重连已达到时间上限")
        return remaining

    def query(self, transport: VisaScpiTransport, command: str) -> str:
        # VISA query 可能各用一次 I/O 超时执行发送和接收。
        timeout = min(_QUERY_TIMEOUT_S, self.remaining() / 2)
        try:
            transport.set_timeout_s(timeout)
            response = transport.query(command).strip()
        except ScpiTransportError:
            self.check_cancelled()
            raise
        self.remaining()
        return response


class PowerSupplyRecovery:
    """依赖冻结装配计划，不读取或写入可变配置与设备表。"""

    def __init__(self, manager: Any, plan: HardwareAssemblyPlan, *, recorder: Any = None):
        self.manager = manager
        self.recorder = recorder
        self.plans = {supply.supply_id: supply for supply in plan.supplies}
        self.addresses = {supply.supply_id: supply.address for supply in plan.supplies}
        self.other_addresses = (plan.signal.address, plan.spectrum.address)
        self.steps = {
            step.channel: step
            for group in (plan.driver_power_plan, plan.dut_power_plan)
            for step in group.channels
        }

    def recover(
        self,
        supplies: Mapping[str, ScpiPowerSupplyDriver],
        supply_id: str,
        *,
        report: Callable[..., None],
        check_cancelled: Callable[[], None],
        verify_bias: bool,
        active_channels: Iterable[str] | None,
    ) -> None:
        budget = _RecoveryBudget(check_cancelled)
        budget.remaining()
        plan = self.plans[supply_id]
        current = self.addresses[supply_id]
        full_code = _frozen_full_code(plan)
        steps = self._active_steps(supply_id, active_channels) if verify_bias else ()
        driver = supplies[supply_id]
        address, candidate = self._reconnect(plan, current, full_code, report, budget)
        accepted = False
        try:
            if verify_bias:
                self._verify(supplies, supply_id, candidate, steps, report, budget)
            else:
                report("verifying", f"已通过 VISA 核对 {plan.label} 的完整身份", 1, 1)
            budget.remaining()
            previous = driver.transport
            # 复用驱动以保留成功写入后的输出缓存，只换故障路由的 VISA 资源。
            driver.transport = candidate
            self.addresses[supply_id] = address
            accepted = True
        finally:
            # 未通过核验或取消时，关闭候选会话并保持原路由。
            if not accepted:
                _close_released(candidate, address)
        _close_released(previous, current)
        logger.info("生产电源 %s 重连成功：%s → %s", plan.label, current, address)

    def _active_steps(
        self, supply_id: str, channels: Iterable[str] | None
    ) -> tuple[PowerChannelStep, ...]:
        if channels is None:
            raise DeviceCapabilityError("恢复测量前需要明确提供当前活动偏置通道")
        tokens = tuple(dict.fromkeys(channels))
        if not any(token.startswith(f"{supply_id}/") for token in tokens):
            raise DeviceCapabilityError(f"故障电源 {supply_id} 没有明确的活动偏置通道")
        steps = []
        for token in tokens:
            step = self.steps.get(token)
            if step is None:
                raise DeviceCapabilityError(f"{token} 缺少冻结的偏置计划")
            voltage, limit = step.voltage_v, step.current_a
            if voltage is None or limit is None or voltage < 0 or limit < 0:
                raise DeviceCapabilityError(f"{token} 未配置有效的冻结工作电压及限流")
            steps.append(step)
        return tuple(steps)

    def _reconnect(
        self,
        plan: SupplyPlan,
        current: str,
        full_code: str,
        report: Callable[..., None],
        budget: _RecoveryBudget,
    ) -> tuple[str, VisaScpiTransport]:
        last_error = None
        # 两轮原址尝试；在第一次失败后并发扫描，留出 LAN 重新上线的时间。
        for round_no in (1, 2):
            budget.remaining()
            report("reconnecting", f"正在连接 {plan.label} 原 VISA 地址（第 {round_no} 轮）")
            try:
                return current, self._open_checked(plan, current, full_code, budget)
            except (DeviceConnectionError, DeviceCapabilityError, ProtocolError) as error:
                last_error = error
                logger.info("生产电源 %s 原址 %s 未能重连：%s", plan.label, current, error)
            if round_no != 1:
                break
            scanned = self._scan_address(plan, current, full_code, report, budget)
            if scanned is not None:
                report("reconnecting", f"正在验证 {plan.label} 的新 VISA 地址 {scanned}")
                try:
                    return scanned, self._open_checked(plan, scanned, full_code, budget)
                except (DeviceConnectionError, DeviceCapabilityError, ProtocolError) as error:
                    last_error = error
                    logger.info("生产电源 %s 候选地址 %s 未能通过 VISA 核对：%s", plan.label, scanned, error)
        raise DeviceConnectionError(f"{plan.label} 无法恢复 VISA 连接：{last_error}") from last_error

    def _open_checked(
        self, plan: SupplyPlan, address: str, full_code: str, budget: _RecoveryBudget
    ) -> VisaScpiTransport:
        timeout_ms = max(1, int(min(_OPEN_TIMEOUT_S, budget.remaining()) * 1000))
        try:
            resource = self.manager.open_resource(address, open_timeout=timeout_ms)
        except (VisaError, OSError) as error:
            budget.check_cancelled()
            raise DeviceConnectionError(f"无法打开 {address}：{error}") from error
        verified = False
        try:
            budget.remaining()
            transport = VisaScpiTransport(resource, timeout_s=_QUERY_TIMEOUT_S, recorder=self.recorder)
            _require_identity(plan, address, full_code, budget.query(transport, "*IDN?"))
            verified = True
            return transport
        finally:
            if not verified:
                _close_released(resource, address)

    def _scan_address(
        self,
        plan: SupplyPlan,
        current: str,
        full_code: str,
        report: Callable[..., None],
        budget: _RecoveryBudget,
    ) -> str | None:
        hosts = (_visa_host(address) for address in (current, plan.address))
        networks = dict.fromkeys(
            ipaddress.IPv4Network(f"{host}/24", strict=False) for host in hosts if host is not None
        )
        in_use = {
            _visa_host(address)
            for supply_id, address in self.addresses.items()
            if supply_id != plan.supply_id
        } | {_visa_host(address) for address in self.other_addresses}
        candidates = set()
        for network in networks:
            budget.remaining()
            scanner = InstrumentScanner(timeout_s=_TCP_PROBE_TIMEOUT_S, max_workers=64)

            def progress(done: int, total: int) -> None:
                budget.remaining()
                report("scanning", f"正在 {network} 查找 {plan.label}", done, total)
                budget.remaining()

            result = scanner.scan(str(network), progress=progress, resolve_duplicates=False)
            budget.remaining()
            matching = {
                device.ip: device.visa_address
                for device in result.devices
                if device.ip not in in_use and _matches_identity(device.identity, full_code)
            }
            if any(
                device.ip in matching and not _matches_identity(device.identity, full_code)
                for device in result.devices
                if device.identity is not None
            ):
                raise DeviceCapabilityError(f"{plan.label} 的候选 IP 返回不同身份，无法安全重连")
            candidates.update(matching.values())
        if len(candidates) > 1:
            raise DeviceCapabilityError(f"{plan.label} 的完整设备码出现在多个 IP，无法安全重连")
        return next(iter(candidates), None)

    def _verify(
        self,
        supplies: Mapping[str, ScpiPowerSupplyDriver],
        supply_id: str,
        candidate: VisaScpiTransport,
        steps: tuple[PowerChannelStep, ...],
        report: Callable[..., None],
        budget: _RecoveryBudget,
    ) -> None:
        total = len(steps)
        budget.remaining()
        report("verifying", "正在核验所有活动偏置通道", 0, total)
        checked_supplies = {supply_id}
        for done, step in enumerate(steps, 1):
            name, _, channel = step.channel.partition("/")
            transport = candidate if name == supply_id else supplies[name].transport
            plan = self.plans[name]
            if name not in checked_supplies:
                full_code = _frozen_full_code(plan)
                _require_identity(plan, self.addresses[name], full_code, budget.query(transport, "*IDN?"))
                checked_supplies.add(name)
            protection = plan.protections.get(channel, (None, None, None, None))
            _verify_channel(budget, transport, step, channel, protection)
            report("verifying", f"已核验 {plan.label}/{channel}", done, total)


def _frozen_full_code(plan: SupplyPlan) -> str:
    full_code = normalize_full_code(plan.full_code) if isinstance(plan.full_code, str) else ""
    if not full_code:
        raise DeviceCapabilityError(f"{plan.label} 未配置完整设备码，无法安全重连")
    return full_code


def _matches_identity(identity: InstrumentIdentity | None, full_code: str) -> bool:
    return (
        identity is not None
        and identity.vendor.casefold() in _RIGOL_VENDORS
        and identity.model == POWER_SUPPLY_MODEL
        and identity.order_no is None
        and identity.full_code == full_code
    )


def _require_identity(plan: SupplyPlan, address: str, full_code: str, response: str) -> None:
    try:
        identity = InstrumentIdentity.from_idn(response)
    except ValueError as error:
        raise ProtocolError(f"{address} 无法解析 *IDN?：{response!r}") from error
    if not _matches_identity(identity, full_code):
        raise DeviceCapabilityError(
            f"{plan.label} 身份不匹配，期望 RIGOL {POWER_SUPPLY_MODEL} {full_code}，"
            f"{address} 应答 {response!r}"
        )


def _visa_host(address: str) -> str | None:
    parts = address.split("::")
    if len(parts) < 2 or not parts[0].upper().startswith("TCPIP"):
        return None
    try:
        host = ipaddress.IPv4Address(parts[1])
    except ipaddress.AddressValueError:
        return None
    if host.is_global or host.is_multicast or host.is_loopback or host.is_unspecified:
        return None
    return str(host)


def _close_released(resource: Any, address: str) -> None:
    try:
        resource.close()
    except (VisaError, OSError, ScpiTransportError) as error:
        logger.warning("释放电源 VISA 地址 %s 的旧会话或未采用会话失败：%s", address, error)


def _verify_channel(
    budget: _RecoveryBudget,
    transport: VisaScpiTransport,
    step: PowerChannelStep,
    channel: str,
    protection: _ProtectionSettings,
) -> None:
    def query(command: str) -> str:
        return budget.query(transport, command)

    token = step.channel
    voltage, limit = step.voltage_v, step.current_a
    assert voltage is not None and limit is not None  # _active_steps 已核对冻结值。
    output = _output_state(query(f"OUTP? {channel}"), f"{token} 输出状态")
    if not output:
        raise DeviceCapabilityError(f"{token} 偏置输出已关闭")
    ovp_enabled, ovp_threshold, ocp_enabled, ocp_threshold = protection
    _verify_protection(query, token, channel, "OVP", ovp_enabled, ovp_threshold)
    _verify_protection(query, token, channel, "OCP", ocp_enabled, ocp_threshold)

    number = channel.removeprefix("CH")
    voltage_setting = _read_number(query(f":SOURce{number}:VOLTage?"), f"{token} 电压设定")
    current_setting = _read_number(query(f":SOURce{number}:CURRent?"), f"{token} 限流设定")
    measured_voltage = _read_number(query(f":MEASure:VOLTage? {channel}"), f"{token} 实测电压")
    measured_current = _read_number(query(f":MEASure:CURRent? {channel}"), f"{token} 实测电流")

    # 设定值容差覆盖 DP832A 的数字分辨率；实测留出其回读精度余量。
    _require_near(token, "电压设定", voltage_setting, voltage, 0.001)
    _require_near(token, "限流设定", current_setting, limit, 0.001)
    _require_near(token, "实测电压", measured_voltage, voltage, 0.02 + 0.0005 * voltage)
    if measured_current > limit + 0.01:
        raise DeviceCapabilityError(f"{token} 实测电流 {measured_current:g} A 超出冻结限流 {limit:g} A")


def _verify_protection(
    query: Callable[[str], str],
    token: str,
    channel: str,
    protection: str,
    expected_enabled: bool | None,
    expected_threshold: float | None,
) -> None:
    alarm = query(f":OUTP:{protection}:QUES? {channel}").upper()
    if alarm == "YES":
        raise DeviceCapabilityError(f"{token} {protection} 保护已触发")
    if alarm != "NO":
        raise ProtocolError(f"{token} {protection} 告警状态无法识别：{alarm!r}")
    enabled = _output_state(query(f":OUTP:{protection}? {channel}"), f"{token} {protection} 启用状态")
    if expected_enabled is None:
        raise DeviceCapabilityError(f"{token} 冻结配置未明确 {protection} 启用状态")
    if enabled != expected_enabled:
        raise DeviceCapabilityError(f"{token} {protection} 启用状态与冻结配置不一致")
    if not enabled:
        # 已明确配置且回读为 OFF 时，阈值不会生效；告警已独立核验为 NO。
        return
    if expected_threshold is None or expected_threshold <= 0:
        raise DeviceCapabilityError(f"{token} 冻结配置缺少有效的 {protection} 阈值")
    threshold = _read_number(query(f":OUTP:{protection}:VAL? {channel}"), f"{token} {protection} 阈值")
    _require_near(token, f"{protection} 阈值", threshold, expected_threshold, 0.001)


def _output_state(response: str, label: str) -> bool:
    if response.upper() in {"1", "ON"}:
        return True
    if response.upper() in {"0", "OFF"}:
        return False
    raise ProtocolError(f"{label} 无法识别：{response!r}")


def _read_number(response: str, label: str) -> float:
    if not _SCPI_NUMBER.fullmatch(response):
        raise ProtocolError(f"{label} 无法解析：{response!r}")
    value = float(response)
    if not math.isfinite(value) or value < 0:
        raise ProtocolError(f"{label} 返回无效值：{response!r}")
    return value


def _require_near(token: str, label: str, actual: float, expected: float, tolerance: float) -> None:
    if abs(actual - expected) > tolerance:
        raise DeviceCapabilityError(f"{token} {label} {actual:g} 偏离冻结值 {expected:g}（容差 {tolerance:g}）")
