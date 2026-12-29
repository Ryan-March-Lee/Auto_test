"""Deterministic instrument adapters for offline measurement and safety tests."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union


FailureRule = Union[str, Callable[[str], bool], None]


def _matches_failure(rule: FailureRule, action: str) -> bool:
    if rule is None:
        return False
    return bool(rule(action)) if callable(rule) else rule == action


@dataclass
class CommandRecorder:
    commands: List[Tuple[str, str, object]] = field(default_factory=list)

    def record(self, device: str, action: str, value: object = None) -> None:
        self.commands.append((device, action, value))


class FailureInjector:
    """统一的模拟故障注入器；默认注入一次，便于测试恢复路径。"""

    def __init__(self, fail_on: FailureRule = None):
        self.fail_on = fail_on
        self.fail_on_query: FailureRule = None
        self.fail_on_cleanup: FailureRule = None
        self._once: List[Tuple[str, FailureRule]] = []

    def inject(self, action: FailureRule, *, once: bool = True, phase: str = "action") -> None:
        if phase not in {"action", "query", "cleanup"}:
            raise ValueError("phase must be action, query or cleanup")
        if once:
            self._once.append((phase, action))
        elif phase == "action":
            self.fail_on = action
        elif phase == "query":
            self.fail_on_query = action
        else:
            self.fail_on_cleanup = action

    def should_fail(self, action: str, *, phase: str = "action") -> bool:
        for index, (rule_phase, rule) in enumerate(self._once):
            if rule_phase == phase and _matches_failure(rule, action):
                self._once.pop(index)
                return True
        rule = {
            "action": self.fail_on,
            "query": self.fail_on_query,
            "cleanup": self.fail_on_cleanup,
        }[phase]
        if rule is None and phase != "action":
            rule = self.fail_on
        return _matches_failure(rule, action)


class _SimulatedDevice:
    """共享模拟设备的记录和故障注入行为。"""

    device_name = "device"

    def _init_simulation(self, recorder: Optional[CommandRecorder], fail_on: FailureRule) -> None:
        self.recorder = recorder or CommandRecorder()
        self.fail_on = fail_on
        self.failure_injector = FailureInjector(fail_on)

    def inject_failure(self, action: FailureRule, *, once: bool = True, phase: str = "action") -> None:
        self.failure_injector.inject(action, once=once, phase=phase)
        if not once and phase == "action":
            # ``fail_on`` 是保留的公开兼容属性；同步它才能让持续注入
            # 与旧调用方式以及后续动作使用同一份规则。
            self.fail_on = action

    def _record(self, action: str, value=None, *, phase: str = "action") -> None:
        self.recorder.record(self.device_name, action, value)
        # 保持旧测试直接修改 ``fail_on`` 的兼容性。
        self.failure_injector.fail_on = self.fail_on
        if self.failure_injector.should_fail(action, phase=phase):
            display_name = self.device_name.replace("_", " ")
            raise RuntimeError(f"simulated {display_name} failure: {action}")


class SimulatedSignalGenerator(_SimulatedDevice):
    device_name = "signal_generator"
    def __init__(self, recorder: Optional[CommandRecorder] = None, *, fail_on: FailureRule = None):
        self._init_simulation(recorder, fail_on)
        self.connected = False
        self.rf_enabled = False
        self.prepared = False
        self.frequency_hz = None
        self.power_dbm = None

    def _command(self, action: str, value=None):
        self._record(action, value)

    def connect(self, *, timeout_s=10.0):
        self._command("connect")
        self.connected = True

    def set_frequency_hz(self, frequency_hz, *, timeout_s=5.0):
        self._command("set_frequency_hz", frequency_hz)
        if not self.connected or frequency_hz <= 0:
            raise ValueError("signal generator must be connected and frequency positive")
        self.frequency_hz = frequency_hz

    def set_power_dbm(self, power_dbm, *, timeout_s=5.0):
        self._command("set_power_dbm", power_dbm)
        if not self.connected or self.rf_enabled:
            raise RuntimeError("power can only be set while connected with RF off")
        self.power_dbm = power_dbm

    def set_rf_enabled(self, enabled, *, timeout_s=5.0):
        self._command("rf_on" if enabled else "rf_off")
        if enabled and (not self.connected or not self.prepared):
            raise RuntimeError("RF requires a connected and prepared signal generator")
        self.rf_enabled = bool(enabled)

    def read_rf_enabled(self, *, timeout_s=5.0):
        self._record("read_rf_enabled", phase="query")
        return bool(self.rf_enabled)

    def close(self, *, timeout_s=5.0):
        if self.connected:
            self.set_rf_enabled(False, timeout_s=timeout_s)
            self._record("close", phase="cleanup")
            self.connected = False


class SimulatedSpectrumAnalyzer(_SimulatedDevice):
    device_name = "spectrum_analyzer"
    def __init__(self, readings: Sequence[float] = (-30.0,), recorder=None, *,
                 fail_on: FailureRule = None, reading_model: Optional[Callable[[float], float]] = None,
                 input_power_source=None):
        self._init_simulation(recorder, fail_on)
        self.readings = list(readings)
        self.read_index = 0
        self.reading_model = reading_model
        self.input_power_source = input_power_source
        self.connected = False
        self.configured = False
        # 模拟仪器的带宽持续状态：设定后一直保留，跨 span/频率改动也不变，
        # 与真机（Ceyear 4082F）的继承行为一致。
        # 仿真仪器也有可被装配覆盖的“上电现状”，这样固定带宽初始化可以先保存
        # 现状、失败后恢复，而不是因为仿真对象没有初始读数而跳过这条安全契约。
        self.resolution_bandwidth_hz = 3_000_000.0
        self.video_bandwidth_hz = 1_000_000.0
        self.resolution_bandwidth_auto = True
        self.video_bandwidth_auto = True

    def _command(self, action, value=None):
        self._record(action, value)

    def connect(self, *, timeout_s=10.0):
        self._command("connect")
        self.connected = True

    def set_center_frequency_hz(self, frequency_hz, *, timeout_s=5.0):
        self._command("center_frequency_hz", frequency_hz)
        if not self.connected or frequency_hz <= 0:
            raise ValueError("analyzer must be connected and frequency positive")
        self.configured = True

    def set_span_hz(self, span_hz, *, timeout_s=5.0):
        self._command("span_hz", span_hz)
        if not self.connected or span_hz <= 0:
            raise ValueError("analyzer must be connected and span positive")
        self.configured = True

    def set_resolution_bandwidth_hz(self, bandwidth_hz, *, timeout_s=5.0):
        self._command("resolution_bandwidth_hz", bandwidth_hz)
        try:
            bandwidth_hz = float(bandwidth_hz)
        except (TypeError, ValueError) as exc:
            raise ValueError("resolution bandwidth must be numeric") from exc
        if not self.connected or not math.isfinite(bandwidth_hz) or bandwidth_hz <= 0:
            raise ValueError("analyzer must be connected and resolution bandwidth positive")
        self.resolution_bandwidth_hz = bandwidth_hz

    def read_resolution_bandwidth_hz(self, *, timeout_s=5.0):
        return self._read_bandwidth(
            "read_resolution_bandwidth_hz", self.resolution_bandwidth_hz
        )

    def set_video_bandwidth_hz(self, bandwidth_hz, *, timeout_s=5.0):
        self._command("video_bandwidth_hz", bandwidth_hz)
        try:
            bandwidth_hz = float(bandwidth_hz)
        except (TypeError, ValueError) as exc:
            raise ValueError("video bandwidth must be numeric") from exc
        if not self.connected or not math.isfinite(bandwidth_hz) or bandwidth_hz <= 0:
            raise ValueError("analyzer must be connected and video bandwidth positive")
        self.video_bandwidth_hz = bandwidth_hz

    def read_video_bandwidth_hz(self, *, timeout_s=5.0):
        return self._read_bandwidth("read_video_bandwidth_hz", self.video_bandwidth_hz)

    def _read_bandwidth(self, action: str, value: float | None) -> float:
        self._record(action, phase="query")
        if not self.connected or value is None:
            raise RuntimeError("analyzer must be connected with a configured bandwidth")
        return float(value)

    def set_resolution_bandwidth_auto(self, enabled: bool, *, timeout_s=5.0) -> None:
        self._set_bandwidth_auto("resolution_bandwidth_auto", enabled)
        self.resolution_bandwidth_auto = enabled

    def set_video_bandwidth_auto(self, enabled: bool, *, timeout_s=5.0) -> None:
        self._set_bandwidth_auto("video_bandwidth_auto", enabled)
        self.video_bandwidth_auto = enabled

    def read_resolution_bandwidth_auto(self, *, timeout_s=5.0) -> bool:
        return self._read_bandwidth_auto("read_resolution_bandwidth_auto", self.resolution_bandwidth_auto)

    def read_video_bandwidth_auto(self, *, timeout_s=5.0) -> bool:
        return self._read_bandwidth_auto("read_video_bandwidth_auto", self.video_bandwidth_auto)

    def _set_bandwidth_auto(self, action: str, enabled: bool) -> None:
        if not self.connected:
            raise RuntimeError("analyzer must be connected")
        if not isinstance(enabled, bool):
            raise TypeError("enabled must be bool")
        self._record(action, enabled)

    def _read_bandwidth_auto(self, action: str, enabled: bool) -> bool:
        self._record(action, phase="query")
        if not self.connected:
            raise RuntimeError("analyzer must be connected")
        return enabled

    def measure_peak_power_dbm(self, *, timeout_s=10.0):
        self._command("measure_peak_power_dbm")
        if self.failure_injector.should_fail("measure_peak_power_dbm", phase="query"):
            raise RuntimeError(
                "simulated spectrum_analyzer query failure: measure_peak_power_dbm"
            )
        if not self.connected or not self.configured:
            raise RuntimeError("analyzer must be connected and configured")
        if not self.readings:
            raise RuntimeError("no simulated readings configured")
        if self.reading_model is not None:
            if self.input_power_source is None or self.input_power_source.power_dbm is None:
                raise RuntimeError("no simulated input power configured")
            value = self.reading_model(float(self.input_power_source.power_dbm))
        else:
            value = self.readings[min(self.read_index, len(self.readings) - 1)]
        self.read_index += 1
        return float(value)

    def close(self, *, timeout_s=5.0):
        if self.connected:
            self._record("close", phase="cleanup")
            self.connected = False


class SimulatedPowerSupply(_SimulatedDevice):
    device_name = "power_supply"
    def __init__(self, recorder=None, *, fail_on: FailureRule = None,
                 voltage_readings: Optional[Mapping[str, float]] = None,
                 current_readings: Optional[Mapping[str, float]] = None):
        self._init_simulation(recorder, fail_on)
        self.connected = False
        self.voltages: Dict[str, float] = {}
        self.currents: Dict[str, float] = {}
        self.outputs: Dict[str, bool] = {}
        self.voltage_readings = dict(voltage_readings or {})
        self.current_readings = dict(current_readings or {})
        # 保护使能/阈值状态（离线核验路径可读；默认未设置）。
        self.ovp_enabled: Dict[str, bool] = {}
        self.ovp_threshold: Dict[str, float] = {}
        self.ocp_enabled: Dict[str, bool] = {}
        self.ocp_threshold: Dict[str, float] = {}

    def _command(self, action, value=None):
        self._record(action, value)

    def connect(self, *, timeout_s=10.0):
        self._command("connect")
        self.connected = True

    def set_voltage(self, channel, voltage_v, *, timeout_s=5.0):
        self._command("set_voltage", (channel, voltage_v))
        if not self.connected or self.outputs.get(channel, False):
            raise RuntimeError("voltage requires connection and output off")
        self.voltages[channel] = float(voltage_v)

    def set_voltage_v(self, channel, voltage_v, *, timeout_s=5.0):
        """单位明确的端口别名，与真实电源 driver 保持一致。"""
        self.set_voltage(channel, voltage_v, timeout_s=timeout_s)

    def set_current_limit(self, channel, current_a, *, timeout_s=5.0):
        self._command("set_current_limit", (channel, current_a))
        if not self.connected or current_a < 0:
            raise ValueError("current limit requires connection and non-negative current")
        self.currents[channel] = float(current_a)

    def set_current_limit_a(self, channel, current_a, *, timeout_s=5.0):
        """单位明确的端口别名，与真实电源 driver 保持一致。"""
        self.set_current_limit(channel, current_a, timeout_s=timeout_s)

    def set_output_enabled(self, channel, enabled, *, timeout_s=5.0):
        self._command("output_on" if enabled else "output_off", channel)
        if not self.connected:
            raise RuntimeError("power supply is not connected")
        self.outputs[channel] = bool(enabled)

    def read_output_enabled(self, channel, *, timeout_s=5.0):
        self._command("read_output_enabled", channel)
        if self.failure_injector.should_fail("read_output_enabled", phase="query"):
            raise RuntimeError("simulated power_supply query failure: read_output_enabled")
        if not self.connected:
            raise RuntimeError("power supply is not connected")
        return bool(self.outputs.get(channel, False))

    # 保护状态/阈值写入：离线核验路径使用；记录为可读状态，不改变输出。
    def set_voltage_protection_state(self, channel, enabled, *, timeout_s=5.0):
        self._record("set_ovp_state", (channel, bool(enabled)))
        self.ovp_enabled[channel] = bool(enabled)

    def set_voltage_protection(self, channel, threshold, *, timeout_s=5.0):
        self._record("set_ovp_threshold", (channel, float(threshold)))
        self.ovp_threshold[channel] = float(threshold)

    def set_current_protection_state(self, channel, enabled, *, timeout_s=5.0):
        self._record("set_ocp_state", (channel, bool(enabled)))
        self.ocp_enabled[channel] = bool(enabled)

    def set_current_protection(self, channel, threshold, *, timeout_s=5.0):
        self._record("set_ocp_threshold", (channel, float(threshold)))
        self.ocp_threshold[channel] = float(threshold)

    def verify_active_bias(self, active_channels, *, check_cancelled=None):
        """按给定通道范围逐路核验输出开启且已有电压设定；缺失即失败。

        仿真不冒充保护阈值核验，但与生产核验入口同形，供主功放首路 RF 前的
        计划-执行范围比对与输出回读使用。
        """
        for channel in active_channels:
            if check_cancelled is not None:
                check_cancelled()
            self._command("verify_bias", channel)
            if not self.connected:
                raise RuntimeError("power supply is not connected")
            if not self.outputs.get(channel, False):
                raise RuntimeError(f"模拟电源 {channel} 输出未开启，供电核验失败")
            if channel not in self.voltages:
                raise RuntimeError(f"模拟电源 {channel} 缺少电压设定，供电核验失败")
        if check_cancelled is not None:
            check_cancelled()

    def read_voltage(self, channel, *, timeout_s=5.0):
        self._command("read_voltage", channel)
        if self.failure_injector.should_fail("read_voltage", phase="query"):
            raise RuntimeError("simulated power_supply query failure: read_voltage")
        if not self.connected:
            raise RuntimeError("power supply is not connected")
        if channel in self.voltage_readings:
            return float(self.voltage_readings[channel])
        return self.voltages.get(channel, 0.0) if self.outputs.get(channel, False) else 0.0

    def read_voltage_v(self, channel, *, timeout_s=5.0):
        return self.read_voltage(channel, timeout_s=timeout_s)

    def read_current(self, channel, *, timeout_s=5.0):
        self._command("read_current", channel)
        if self.failure_injector.should_fail("read_current", phase="query"):
            raise RuntimeError("simulated power_supply query failure: read_current")
        if not self.connected:
            raise RuntimeError("power supply is not connected")
        return float(self.current_readings.get(channel, 0.0))

    def read_current_a(self, channel, *, timeout_s=5.0):
        return self.read_current(channel, timeout_s=timeout_s)

    def close(self, *, timeout_s=5.0):
        if self.connected:
            self._record("close", phase="cleanup")
            self.connected = False


@dataclass
class RecordedSequence:
    """Small JSON-friendly command recording suitable for sanitized replay fixtures."""
    commands: List[Tuple[str, str, object]] = field(default_factory=list)

    @classmethod
    def from_recorder(cls, recorder: CommandRecorder):
        return cls(list(recorder.commands))

    def replay(self, handler: Callable[[str, str, object], None]) -> None:
        for command in self.commands:
            handler(*command)

    def assert_order(self, *expected: Tuple[str, str, object]) -> None:
        """Assert that recorded commands occur in the supplied order.

        Other commands may occur between the expected commands.  Matching the
        complete command tuple, rather than only the action name, keeps the
        assertion useful for multi-channel safety flows.
        """
        for command in expected:
            if not isinstance(command, tuple) or len(command) != 3:
                raise ValueError("expected commands must be 3-item tuples")

        command_index = 0
        for expected_command in expected:
            try:
                command_index = self.commands.index(expected_command, command_index) + 1
            except ValueError as error:
                recorded = self.commands[max(0, command_index - 2):command_index + 3]
                raise AssertionError(
                    "expected command order was not recorded: "
                    f"{expected_command!r} after index {command_index - 1}; "
                    f"nearby commands: {recorded!r}"
                ) from error

    def assert_action_order(self, *expected: Tuple[str, str]) -> None:
        """Assert device/action order while ignoring command values."""
        for action in expected:
            if not isinstance(action, tuple) or len(action) != 2:
                raise ValueError("expected actions must be 2-item tuples")

        actions = [(device, action) for device, action, _value in self.commands]
        action_index = 0
        for expected_action in expected:
            try:
                action_index = actions.index(expected_action, action_index) + 1
            except ValueError as error:
                nearby = actions[max(0, action_index - 2):action_index + 3]
                raise AssertionError(
                    "expected device/action order was not recorded: "
                    f"{expected_action!r} after index {action_index - 1}; "
                    f"nearby actions: {nearby!r}"
                ) from error

    def to_json(self) -> str:
        return json.dumps(self.commands, ensure_ascii=False)

    @classmethod
    def from_json(cls, payload: str):
        commands = json.loads(payload)
        if not isinstance(commands, list) or any(not isinstance(item, list) or len(item) != 3 for item in commands):
            raise ValueError("invalid recorded command sequence")
        return cls([tuple(item) for item in commands])
