"""步骤 12：连接与安全关闭使用动态电源集合。

固定的行为：

- ``instruments.power_supplies`` 以 ``supply_id`` 为键时，多台电源各按自己的
  地址连接、各自做 ``*IDN?`` 身份检查和“初始输出已关闭”检查；
- 供电分配可以写 ``supply_id``（新配置），也可以写该电源自己的 ``label`` 或
  旧文件残留的 ``visual`` 槽位；三者都唯一解析到同一台电源，含混时在连接前失败；
- 物理路由统一是 ``supply_id/CHx``，急停只关闭实际声明的通道，并按全局上电顺序逆序；
- 任意异常路径（身份不符 / 初始输出未关闭 / 第二台连接失败 / 准备失败）都关闭
  所有已打开的资源，并把 ResourceManager 一起释放；
- 日志中出现 ``DP8B1519/CH1`` 形式的短标签与通道；集合键与 ``label`` 不同时，通道动作
  日志写 ``现场短标签/CHx``，路由仍发给 token；
- 每台电源连接前打印一行身份核对，含完整身份、``*IDN?`` 原文与核对结论
  （一致 / 不一致 / 无法比较）。

验证方式：

```powershell
& ".venv\Scripts\python.exe" -m unittest tests.test_multi_supply_connection -v
```
"""

import unittest
from unittest.mock import patch

from pyvisa import constants, errors

from application.errors import CleanupError, DeviceCapabilityError, DeviceConnectionError, ProtocolError
from instrument.assembly_plan import hardware_assembly_plan
from instrument.measurement_adapter import PortMeasurementAdapter
from instrument.measurement_factory import (
    _ConfiguredPowerSupply,
    _VisaSession,
    create_measurement_port,
)
from instrument.simulation import CommandRecorder, SimulatedPowerSupply
from infrastructure.logging import app_logging
from tests.support.spectrum_bandwidth import BANDWIDTH_OPERATIONS, SPECTRUM_IDENTITY, BandwidthState

SIGNAL = "SG"
SPECTRUM = "SA"
SUPPLY_A = "TCPIP0::192.168.1.102::inst0::INSTR"
SUPPLY_B = "TCPIP0::192.168.1.103::inst0::INSTR"
SUPPLY_C = "TCPIP0::192.168.1.104::inst0::INSTR"
DP821A_IDN = "RIGOL TECHNOLOGIES,DP821A,DP8E214900358,00.01.16"


def _unused_recovery_scanner_factory():
    raise AssertionError("非恢复测试不应创建扫描器")


def _supply(
    *,
    address: str,
    label: str | None = None,
    visual: str | None = None,
    gate: str = "CH1",
    drain: str = "CH2",
    enabled: bool = True,
) -> dict:
    """一台 DP832A：gate/drain 通道角色显式写在通道上。"""
    channels = {
        gate: {"role": "gate", "voltage": {"value": 2.8}, "current": {"value": 0.1}},
        drain: {"role": "drain", "voltage": {"value": 28.0}, "current": {"value": 2.0}},
    }
    for channel in channels.values():
        for kind in ("voltage", "current"):
            channel[kind].update(protection=0.0, protection_enabled=False)
    item = {"address": address, "enabled": enabled, "channels": channels}
    if label is not None:
        item["label"] = label
    if visual is not None:
        item["visual"] = visual
    return item


def _routes_plan(*routes, delay=0.0):
    return {
        "power_sequence": [
            {"supply_id": supply_id, "channel": channel}
            for supply_id, channel in routes
        ],
        "inter_channel_delay_s": delay,
    }


def _empty_plan() -> dict:
    return _routes_plan()


def _two_supply_config() -> dict:
    """DUT 用 DP8B1519 的 CH1/CH2，驱动功放用 DP8B0950 的 CH1/CH2。

    ``key`` 是集合键（就是 ``supply_id``），``label`` 是它的现场短标签，
    ``visual`` 是旧文件残留的槽位名——三者写在不同的电源上，覆盖三种引用写法。
    """
    return {
        "instruments": {
            "signal_generator": {"address": SIGNAL, "enabled": True},
            "spectrum_analyzer": {"address": SPECTRUM, "enabled": True},
            "power_supplies": {
                "DP8B1519": _supply(address=SUPPLY_A),
                "DP8B0950": _supply(address=SUPPLY_B, label="DP8B0950"),
                "DP8B0885": _supply(address=SUPPLY_C, label="DP8B0885", visual="PS3"),
            },
        },
        "power_supply_assignment": {
            "dut_amplifier": {
                "power_plan": _routes_plan(("DP8B1519", "CH1"), ("DP8B1519", "CH2"))
            },
            "driver_amplifier": {
                "power_plan": _routes_plan(("DP8B0950", "CH1"), ("DP8B0950", "CH2"))
            },
        },
    }


def _mixed_supply_config() -> dict:
    config = _two_supply_config()
    supplies = config["instruments"]["power_supplies"]
    dp821a = supplies.pop("DP8B1519")
    supplies["DP8E0358"] = dp821a
    dp821a.update(model="DP821A", full_code="DP8E214900358", label="DP8E0358")
    dp821a["channels"]["CH1"]["voltage"].update(value=32, protection=35.2, protection_enabled=True)
    dp821a["channels"]["CH1"]["current"].update(value=1, protection=1.1, protection_enabled=True)
    dp821a["channels"]["CH2"]["voltage"].update(value=5.3, protection=5.83)
    dp821a["channels"]["CH2"]["current"].update(value=0.1, protection=0.11)
    config["power_supply_assignment"]["dut_amplifier"]["power_plan"] = _routes_plan(
        ("DP8E0358", "CH2"), ("DP8E0358", "CH1"),
    )
    return config


def _mixed_supply_manager(identity=DP821A_IDN):
    return _FakeResourceManager(resource_factory=lambda address: _FakeResource(
        address, identity=identity if address == SUPPLY_A else None,
    ))


class _FakeResource:
    """一台假的 DP832A／假仪器；``outputs`` 返回初始输出状态。"""

    def __init__(self, address, *, outputs="OFF", identity=None):
        self.address = address
        self.timeout = None
        self.closed = False
        self.closed_at = None
        self.commands = []
        self.center_frequency_hz = 0.0
        self.rf_enabled = False
        # 频谱仪的带宽持续状态：装配时下发一次，之后一直继承（与真机一致）。
        self.bandwidth = BandwidthState()
        self._outputs = outputs
        self.output_overrides = {}
        self.protection_settings = {}
        self.protection_readback_overrides = {}
        self._identity = identity or (SPECTRUM_IDENTITY if address == SPECTRUM else "RIGOL TECHNOLOGIES,DP832A,TEST,1.0")

    def write(self, command):
        self.commands.append(("write", command))
        if command.startswith("OUTP:STAT "):
            self.rf_enabled = command.rsplit(" ", 1)[1].upper() == "ON"
            return
        header, _, value = command.partition(" ")
        if header.startswith(":SOURce") and ":PROTection" in header:
            self.protection_settings[header] = value
        if command.startswith("FREQ:CENT "):
            self.center_frequency_hz = float(command.split(" ", 1)[1])
        self.bandwidth.write(command)

    def query(self, command):
        self.commands.append(("query", command))
        bandwidth = self.bandwidth.query(command)
        if bandwidth is not None:
            return bandwidth
        if command == "*IDN?":
            return self._identity
        if command == "OUTP:STAT?":
            return "1" if self.rf_enabled else "0"
        if command.startswith("OUTP?"):
            return self.output_overrides.get(command.split()[1], self._outputs)
        if command in self.protection_readback_overrides:
            response = self.protection_readback_overrides[command]
            return response() if callable(response) else response
        for kind, source in (("OVP", "VOLTage"), ("OCP", "CURRent")):
            if command.startswith(f":OUTP:{kind}"):
                field, channel = command.split()
                header = f":SOURce{channel[-1]}:{source}:PROTection"
                return {
                    f":OUTP:{kind}:QUES?": "NO",
                    f":OUTP:{kind}?": self.protection_settings.get(f"{header}:STATe", "ON"),
                    f":OUTP:{kind}:VAL?": self.protection_settings.get(header, "0.01"),
                }[field]
        if command.startswith(":MEASure:VOLTage?"):
            return "2.8"
        if command.startswith(":MEASure:CURRent?"):
            return "0.25"
        return {
            "*OPC?": "1",
            "INIT:CONT?": "0",
            "CALC:MARK1:TRAC?": "1",
            "TRAC1:TYPE?": "WRIT",
            "TRAC1:UPD?": "1",
            "SWE:POIN?": "1001",
            "SYST:ERR?": '0,"No Error"',
            "CALC:MARK1:X?": repr(self.center_frequency_hz),
        }.get(command, "-30.0")

    def close(self):
        self.closed = True


class _FakeResourceManager:
    """按地址打开假的 VISA 资源；记录打开顺序与释放情况。

    ``outputs`` 按地址给出该电源初始输出查询结果（默认 ``OFF``）；测试需要时
    可以给单台电源设成 ``"ON"`` / ``1`` 来覆盖“初始输出未关闭”的分支。
    """

    def __init__(self, *, fail_open=(), resource_factory=None, outputs=None):
        self.resources = []
        self.opened_addresses = []
        self.closed = False
        self._fail_open = set(fail_open)
        self._outputs = {str(key): value for key, value in dict(outputs or {}).items()}
        self._resource_factory = resource_factory or (
            lambda address: _FakeResource(
                address, outputs=str(self._outputs.get(address, "OFF"))
            )
        )

    def open_resource(self, address):
        if address in self._fail_open:
            raise errors.VisaIOError(constants.StatusCode.error_resource_not_found)
        self.opened_addresses.append(address)
        resource = self._resource_factory(address)
        self.resources.append(resource)
        return resource

    def close(self):
        self.closed = True

    def resource(self, address):
        for resource in self.resources:
            if resource.address == address:
                return resource
        raise AssertionError(f"没有打开过 {address}")


class _LogCapture:
    """临时给工厂/适配器的 logger 挂一个记录 handler。"""

    def __init__(self, *loggers):
        import logging

        self.messages = []
        self._records = []
        for logger in loggers:
            handler = logging.Handler()
            handler.emit = self._records.append
            logger.addHandler(handler)
            logger.setLevel(logging.INFO)
            self.messages.append((logger, handler))

    def text(self):
        return "\n".join(record.getMessage() for record in self._records)

    def close(self):
        for logger, handler in self.messages:
            logger.removeHandler(handler)


class _PatchedManager:
    def __init__(self, manager):
        self.manager = manager
        self._patch = None

    def __enter__(self):
        self._patch = patch(
            "instrument.measurement_factory.pyvisa.ResourceManager",
            return_value=self.manager,
        )
        self._patch.start()
        return self.manager

    def __exit__(self, *exc):
        self._patch.stop()
        return False


class _ConfigFile:
    """保留原调用方的上下文形式，直接交付内存配置而不写临时文件。"""

    def __init__(self, config):
        self.config = config

    def __enter__(self):
        return self.config

    def __exit__(self, *exc):
        return False


class MultiSupplyConnectionTests(unittest.TestCase):
    def test_dp821a_and_dp832a_can_power_different_groups(self):
        manager = _mixed_supply_manager()
        with _ConfigFile(_mixed_supply_config()) as path, _PatchedManager(manager):
            port = create_measurement_port(path, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)
            self.assertEqual(port.dut_power_plan.tokens, ("DP8E0358/CH2", "DP8E0358/CH1"))
            port.setup_dut_power()
            port.setup_driver_amplifier_power()
            port.power_on_driver()
            port.power_on_sequence()
            port.power_off_sequence()
            port.power_off_driver()
            self.assertEqual(port.close_all(), [])
        commands = manager.resource(SUPPLY_A).commands
        self.assertIn(("write", ":SOURce1:VOLTage 32"), commands)
        self.assertIn(("write", ":SOURce2:VOLTage 5.3"), commands)
        self.assertIn(("query", ":OUTP:OCP:VAL? CH1"), commands[:commands.index(("write", ":OUTPut CH2,ON"))])
        self.assertEqual([cmd for kind, cmd in commands if kind == "write" and cmd.startswith(":OUTPut ")], [
            ":OUTPut CH2,ON", ":OUTPut CH1,ON", ":OUTPut CH1,OFF", ":OUTPut CH2,OFF",
        ])

    def test_dp821a_rejects_unsupported_channel_or_values_before_any_power_write(self):
        for channel, kind, setting, value, message in (
            ("CH3", "voltage", "value", 1, "没有通道 CH3"),
            ("CH2", "voltage", "value", 28, "CH2 .*工作电压.*超出范围"),
            ("CH1", "current", "value", 1.01, "CH1 .*限流.*超出范围"),
            ("CH2", "voltage", "protection", 9, "CH2 .*OVP 阈值.*超出范围"),
            ("CH1", "current", "protection", 1.2, "CH1 .*OCP 阈值.*超出范围"),
        ):
            with self.subTest(channel=channel, kind=kind, setting=setting):
                config = _mixed_supply_config()
                channels = config["instruments"]["power_supplies"]["DP8E0358"]["channels"]
                channels.setdefault(channel, {}).setdefault(kind, {})[setting] = value
                manager = _mixed_supply_manager()
                with _ConfigFile(config) as path, _PatchedManager(manager):
                    with self.assertRaisesRegex(DeviceCapabilityError, message):
                        create_measurement_port(path, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)
                self.assertFalse(any(kind == "write" for kind, _ in manager.resource(SUPPLY_A).commands))
                self.assertTrue(manager.closed)

    def test_dp821a_checks_both_physical_outputs_even_with_one_declared_channel(self):
        config = _mixed_supply_config()
        del config["instruments"]["power_supplies"]["DP8E0358"]["channels"]["CH2"]
        config["power_supply_assignment"]["dut_amplifier"]["power_plan"] = _routes_plan(("DP8E0358", "CH1"))

        def resource(address):
            device = _FakeResource(address, identity=DP821A_IDN if address == SUPPLY_A else None)
            if address == SUPPLY_A:
                device.output_overrides["CH2"] = "ON"
            return device

        manager = _FakeResourceManager(resource_factory=resource)
        with _ConfigFile(config) as path, _PatchedManager(manager):
            with self.assertRaisesRegex(DeviceCapabilityError, "初始输出未关闭.*DP8E0358/CH2"):
                create_measurement_port(path, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)
        self.assertEqual(manager.resource(SUPPLY_A).commands, [
            ("query", "*IDN?"), ("query", "OUTP? CH1"), ("query", "OUTP? CH2"),
        ])

    def test_dp821a_requires_an_exact_supported_model_and_vendor(self):
        for identity, message in (
            (DP821A_IDN.replace("DP821A", "DP821AX"), "不支持用于生产供电"),
            (DP821A_IDN.replace("RIGOL", "NOT RIGOL"), "不支持用于生产供电"),
            (DP821A_IDN.replace("DP821A", "DP832A"), "型号与配置不符"),
        ):
            with self.subTest(identity=identity):
                manager = _mixed_supply_manager(identity)
                with _ConfigFile(_mixed_supply_config()) as path, _PatchedManager(manager):
                    with self.assertRaisesRegex(DeviceCapabilityError, message):
                        create_measurement_port(path, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)
                self.assertEqual(manager.resource(SUPPLY_A).commands, [("query", "*IDN?")])

    def test_two_supplies_are_connected_and_checked_individually(self):
        config = _two_supply_config()
        manager = _FakeResourceManager(outputs={SUPPLY_B: "0"})
        with _ConfigFile(config) as path, _PatchedManager(manager):
            port = create_measurement_port(path, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)

        # 连接的电源是“被分配引用的那两台”，按 supply_id 排序。
        self.assertEqual(manager.opened_addresses, [SIGNAL, SPECTRUM, SUPPLY_B, SUPPLY_A])
        for address in (SUPPLY_A, SUPPLY_B):
            resource = manager.resource(address)
            # 每台都做过身份检查和初始输出检查（只查自己分配的通道）。
            self.assertIn(("query", "*IDN?"), resource.commands)
            self.assertIn(("query", "OUTP? CH1"), resource.commands)
            self.assertIn(("query", "OUTP? CH2"), resource.commands)
        # 路由前缀是 supply_id：DUT 与驱动功放各自落在自己的电源上。
        self.assertEqual(
            port.dut_power_plan.tokens, ("DP8B1519/CH1", "DP8B1519/CH2")
        )
        self.assertEqual(
            port.driver_power_plan.tokens,
            ("DP8B0950/CH1", "DP8B0950/CH2"),
        )
        self.assertEqual(port.close_all(close_rf=True), [])
        self.assertTrue(manager.closed)

    def test_identity_is_checked_on_every_supply_before_any_output_is_touched(self):
        manager = _FakeResourceManager(
            resource_factory=lambda address: _FakeResource(
                address,
                identity=(
                    "KEYSIGHT TECHNOLOGIES,E3631A,0,1.0"
                    if address == SUPPLY_B
                    else None
                ),
            )
        )
        with _ConfigFile(_two_supply_config()) as path, _PatchedManager(manager):
            with self.assertRaises(DeviceCapabilityError) as raised:
                create_measurement_port(path, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)

        self.assertIn("DP8B0950", str(raised.exception))
        self.assertTrue(all(resource.closed for resource in manager.resources))
        self.assertTrue(manager.closed)

    def test_initial_output_check_is_per_supply(self):
        # "0" 与 "OFF" 都是已关闭；只有一台报告非关闭时整体失败。
        manager = _FakeResourceManager(outputs={SUPPLY_B: 1})
        with _ConfigFile(_two_supply_config()) as path, _PatchedManager(manager):
            with self.assertRaisesRegex(DeviceCapabilityError, "初始输出未关闭"):
                create_measurement_port(path, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)

        self.assertTrue(all(resource.closed for resource in manager.resources))
        self.assertTrue(manager.closed)

    def test_second_supply_connection_failure_closes_the_first_supply(self):
        # DP8B0950 排序在前、先被打开并完成检查；DP8B1519 打不开时它必须被释放。
        manager = _FakeResourceManager(fail_open={SUPPLY_A})
        with _ConfigFile(_two_supply_config()) as path, _PatchedManager(manager):
            with self.assertRaises(DeviceConnectionError):
                create_measurement_port(path, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)

        # 先打开并检查过的 DP8B0950 必须释放；信号源/频谱仪同样是本函数打开的。
        self.assertEqual(manager.opened_addresses, [SIGNAL, SPECTRUM, SUPPLY_B])
        self.assertTrue(manager.resource(SUPPLY_B).closed)
        self.assertTrue(manager.resource(SIGNAL).closed)
        self.assertTrue(manager.resource(SPECTRUM).closed)
        self.assertTrue(manager.closed)

    def test_prepare_failure_closes_every_supply(self):
        def failing_session_factory(*args, **kwargs):
            session = _VisaSession(*args, **kwargs)

            def fail_prepare(*_args, **_kwargs):
                raise RuntimeError("prepare failed")

            session.prepare = fail_prepare
            return session

        manager = _FakeResourceManager()
        with _ConfigFile(_two_supply_config()) as path, _PatchedManager(manager):
            with patch(
                "instrument.measurement_factory._VisaSession",
                side_effect=failing_session_factory,
            ):
                with self.assertRaisesRegex(RuntimeError, "prepare failed"):
                    create_measurement_port(path, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)

        self.assertTrue(manager.resource(SUPPLY_A).closed)
        self.assertEqual(manager.opened_addresses, [SIGNAL, SPECTRUM, SUPPLY_B, SUPPLY_A])
        self.assertTrue(manager.resource(SUPPLY_B).closed)
        self.assertTrue(manager.resource(SUPPLY_B).closed)
        self.assertTrue(manager.resource(SIGNAL).closed)
        self.assertTrue(manager.resource(SPECTRUM).closed)
        self.assertTrue(manager.closed)

    def test_emergency_shutdown_covers_both_supplies_in_reverse_global_order(self):
        manager = _FakeResourceManager()
        with _ConfigFile(_two_supply_config()) as path, _PatchedManager(manager):
            port = create_measurement_port(path, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)
            self.assertEqual(port.emergency_power_off_all(), [])
            self.assertEqual(port.close_all(close_rf=True), [])

        self.assertEqual(
            port._last_emergency_power_off_succeeded,
            [
                (0, "DP8B0950/CH2"),
                (0, "DP8B0950/CH1"),
                (1, "DP8B1519/CH2"),
                (1, "DP8B1519/CH1"),
            ],
        )
        self.assertIn(("write", ":OUTPut CH2,OFF"), manager.resource(SUPPLY_B).commands)
        self.assertIn(("write", ":OUTPut CH1,OFF"), manager.resource(SUPPLY_A).commands)

    def test_emergency_shutdown_only_touches_declared_channels(self):
        manager = _FakeResourceManager()
        with _ConfigFile(_two_supply_config()) as path, _PatchedManager(manager):
            port = create_measurement_port(path, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)
            # 第三台电源已启用、有地址，但没有被任何分配引用：不连接、不关闭。
            self.assertEqual(port.emergency_power_off_all(), [])
            self.assertEqual(port.close_all(close_rf=True), [])

        self.assertNotIn(SUPPLY_C, manager.opened_addresses)
        for channel in port._last_emergency_power_off_succeeded:
            self.assertIn(channel[1].split("/")[0], {"DP8B1519", "DP8B0950"})

    def test_measurement_path_uses_each_supply_channel(self):
        """上电、读取与测量分别落在各自电源的通道上，不串到另一台设备。"""
        manager = _FakeResourceManager()
        with _ConfigFile(_two_supply_config()) as path, _PatchedManager(manager):
            port = create_measurement_port(path, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)
            port.setup_driver_amplifier_power()
            port.setup_dut_power()
            port.power_on_driver()
            port.power_on_sequence()
            port.start_measurement()
            port.set_frequency(2.3)
            port.set_span(10)
            driver_voltage = port.read_voltage("DP8B0950", "CH1")
            dut_current = port.read_current("DP8B1519", "CH2")
            measured = port.measure_power_with_average()
            self.assertEqual(port.close_all(close_rf=True), [])

        self.assertEqual(driver_voltage, 2.8)
        self.assertEqual(dut_current, 0.25)
        self.assertEqual(measured, -30.0)
        driver = manager.resource(SUPPLY_B)
        dut = manager.resource(SUPPLY_A)
        self.assertIn(("write", ":SOURce1:VOLTage 2.8"), driver.commands)
        self.assertIn(("write", ":SOURce2:VOLTage 28"), dut.commands)
        self.assertIn(("write", ":OUTPut CH1,ON"), driver.commands)
        self.assertIn(("write", ":OUTPut CH2,ON"), dut.commands)
        self.assertIn(("query", ":MEASure:CURRent? CH2"), dut.commands)
        self.assertNotIn(("query", ":MEASure:CURRent? CH2"), driver.commands)
        # 收尾：两台电源都掉电并释放。
        for resource in (driver, dut):
            self.assertIn(("write", ":OUTPut CH1,OFF"), resource.commands)
            self.assertIn(("write", ":OUTPut CH2,OFF"), resource.commands)
            self.assertTrue(resource.closed)

    def test_protections_are_written_and_read_back_before_any_output_in_each_group(self):
        config = _two_supply_config()
        ch1 = config["instruments"]["power_supplies"]["DP8B1519"]["channels"]["CH1"]
        ch1["voltage"].update(protection=3.08, protection_enabled=False)
        ch1["current"].update(protection=0.11, protection_enabled=True)
        manager = _FakeResourceManager()
        with _ConfigFile(config) as path, _PatchedManager(manager):
            port = create_measurement_port(path, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)
            self.addCleanup(port.close_all)
            port.setup_driver_amplifier_power()
            port.power_on_driver()
            port.setup_dut_power()
            port.power_on_sequence()

        dut = manager.resource(SUPPLY_A).commands
        first_on = dut.index(("write", ":OUTPut CH1,ON"))
        self.assertEqual(dut.count(("query", "OUTP? CH1")), 3)  # 连接 + 两次写入前
        before, after_setpoints, before_protection, after_protection = [
            index for index, operation in enumerate(dut) if operation == ("query", ":OUTP:OVP:QUES? CH2")
        ]
        self.assertLess(before, dut.index(("write", ":SOURce1:VOLTage 2.8")))
        self.assertLess(dut.index(("write", ":SOURce2:CURRent 2")), after_setpoints)
        self.assertLess(after_setpoints, before_protection)
        self.assertLess(before_protection, dut.index(("write", ":SOURce1:VOLTage:PROTection 3.08")))
        self.assertLess(dut.index(("write", ":SOURce2:CURRent:PROTection:STATe OFF")), after_protection)
        self.assertLess(after_protection, first_on)
        self.assertLess(dut.index(("write", ":SOURce1:VOLTage:PROTection:STATe OFF")),
                        dut.index(("write", ":SOURce1:VOLTage:PROTection 3.08")))
        self.assertLess(dut.index(("write", ":SOURce1:CURRent:PROTection 0.11")),
                        dut.index(("write", ":SOURce1:CURRent:PROTection:STATe ON")))
        for command in (":OUTP:OVP:VAL? CH1", ":OUTP:OCP:VAL? CH1", ":OUTP:OVP? CH2", ":OUTP:OCP? CH2"):
            self.assertLess(dut.index(("query", command)), first_on)
        self.assertNotIn(("write", ":SOURce2:VOLTage:PROTection 0"), dut)
        self.assertNotIn(("query", ":OUTP:OVP:VAL? CH2"), dut)
        driver = manager.resource(SUPPLY_B).commands
        self.assertLess(driver.index(("query", ":OUTP:OCP? CH2")), driver.index(("write", ":OUTPut CH1,ON")))

    def test_protection_readback_failure_blocks_the_entire_group(self):
        for command, response, error, message in (
            (":OUTP:OVP? CH2", "ON", DeviceCapabilityError, "期望 OFF，回读 ON"),
            (":OUTP:OVP:VAL? CH2", "30", DeviceCapabilityError, "OVP 阈值 30 偏离冻结值 30.8"),
            (":OUTP:OCP? CH2", "unknown", ProtocolError, "OCP 启用状态 无法识别"),
            (":OUTP:OCP:QUES? CH2", "YES", DeviceCapabilityError, "写入保护配置前检测到 OCP 告警"),
        ):
            with self.subTest(command=command):
                config = _two_supply_config()
                ch2 = config["instruments"]["power_supplies"]["DP8B1519"]["channels"]["CH2"]
                ch2["voltage"]["protection"] = 30.8
                manager = _FakeResourceManager()
                with _ConfigFile(config) as path, _PatchedManager(manager):
                    port = create_measurement_port(path, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)
                    dut = manager.resource(SUPPLY_A)
                    dut.protection_readback_overrides[command] = response
                    with self.assertRaisesRegex(error, f"DP8B1519/CH2 .*{message}"):
                        port.power_on_sequence()
                    self.assertEqual(port.close_all(), [])
                self.assertFalse(any(command.startswith(":OUTPut ") for _, command in dut.commands))

    def test_ovp_alarm_reports_the_write_phase_and_blocks_the_entire_group(self):
        clear = ("write", ":OUTP:OVP:CLEAR CH2")
        setpoint = ("write", ":SOURce2:VOLTage 28")
        protection = ("write", ":SOURce2:VOLTage:PROTection 30.8")
        for has_history, trigger, phase, expected_threshold in (
            (False, setpoint, "写入电压/限流后", "32"),
            (False, protection, "写入保护配置后", "30.8"),
            (True, setpoint, "写入电压/限流后", "32"),
        ):
            with self.subTest(has_history=has_history, phase=phase):
                config = _two_supply_config()
                ch2 = config["instruments"]["power_supplies"]["DP8B1519"]["channels"]["CH2"]
                ch2["voltage"].update(protection=30.8, protection_enabled=True)
                manager = _FakeResourceManager()
                with _ConfigFile(config) as path, _PatchedManager(manager):
                    port = create_measurement_port(path, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)
                    self.addCleanup(port.close_all)
                    dut = manager.resource(SUPPLY_A)
                    dut.protection_readback_overrides.update({
                        ":OUTP:OVP:QUES? CH2": lambda: (
                            "YES" if trigger in dut.commands or (has_history and clear not in dut.commands) else "NO"
                        ),
                        ":SOURce2:VOLTage?": lambda: "28" if setpoint in dut.commands else "16",
                        ":OUTP:OVP:VAL? CH2": lambda: "30.8" if protection in dut.commands else "32",
                    })
                    with self.assertRaisesRegex(DeviceCapabilityError, f"DP8B1519/CH2 {phase}检测到 OVP 告警，未上电") as error:
                        port.setup_dut_power()
                        port.power_on_sequence()
                    self.assertEqual(port.close_all(), [])
                self.assertIn("电压设定 28 V", str(error.exception))
                self.assertIn(f"OVP 阈值 {expected_threshold} V", str(error.exception))
                writes = [command for kind, command in dut.commands if kind == "write"]
                self.assertFalse(any(command.startswith(":OUTPut ") for command in writes))
                self.assertEqual([command for command in writes if "CLEAR" in command.upper()],
                                 [clear[1]] if has_history else [])
                if trigger == setpoint:
                    self.assertIn(setpoint[1], writes)
                    self.assertFalse(any(":PROTection" in command for command in writes))
                else:
                    self.assertIn(protection[1], writes)

    def test_safe_old_protection_alarm_is_cleared_once_before_setting_or_power_on(self):
        for kind, source, setting, threshold in (("OVP", "VOLTage", "16", "17.6"), ("OCP", "CURRent", "1", "1.1")):
            with self.subTest(protection=kind):
                clear = ("write", f":OUTP:{kind}:CLEAR CH2")
                alarm = ("query", f":OUTP:{kind}:QUES? CH2")
                manager = _FakeResourceManager()
                with _ConfigFile(_two_supply_config()) as path, _PatchedManager(manager):
                    port = create_measurement_port(path, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)
                    self.addCleanup(port.close_all)
                    dut = manager.resource(SUPPLY_A)
                    dut.protection_readback_overrides.update({
                        alarm[1]: lambda: "NO" if clear in dut.commands else "YES",
                        f":SOURce2:{source}?": setting,
                        f":OUTP:{kind}:VAL? CH2": threshold,
                        f":MEASure:{source}? CH2": "0",
                    })
                    port.setup_dut_power()
                    port.power_on_sequence()
                    self.assertEqual(port.close_all(), [])
                commands = dut.commands
                cleared_at = commands.index(clear)
                first_setpoint = commands.index(("write", ":SOURce1:VOLTage 2.8"))
                self.assertIn(("query", f":MEASure:{source}? CH2"), commands[:cleared_at])
                self.assertEqual(commands[cleared_at + 1:cleared_at + 3], [("query", "OUTP? CH2"), alarm])
                self.assertLess(cleared_at, first_setpoint)
                self.assertIn(("write", ":OUTPut CH2,ON"), commands[first_setpoint:])
                self.assertEqual([op for op in commands if op[0] == "write" and "CLEAR" in op[1].upper()], [clear])

    def test_old_alarm_stops_if_values_or_clear_readback_are_not_safe(self):
        clear = ("write", ":OUTP:OVP:CLEAR CH2")
        for setting, measured, output_after, message, expected_writes in (
            ("17.6", "0", "OFF", "未低于 OVP 阈值", []),
            ("16", "20", "OFF", "未低于 OVP 阈值", []),
            ("16", "invalid", "OFF", "实测值 无法解析", []),
            ("16", "0", "OFF", "清除历史标记后仍检测到 OVP 告警", [clear]),
            ("16", "0", "ON", "清除 OVP 告警后输出未关闭", [clear]),
        ):
            with self.subTest(setting=setting, measured=measured, output_after=output_after):
                manager = _FakeResourceManager()
                with _ConfigFile(_two_supply_config()) as path, _PatchedManager(manager):
                    port = create_measurement_port(path, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)
                    self.addCleanup(port.close_all)
                    dut = manager.resource(SUPPLY_A)
                    original_query = dut.query
                    dut.query = lambda command: (
                        output_after if command == "OUTP? CH2" and clear in dut.commands else original_query(command)
                    )
                    dut.protection_readback_overrides.update({
                        ":OUTP:OVP:QUES? CH2": "YES",
                        ":SOURce2:VOLTage?": setting,
                        ":MEASure:VOLTage? CH2": measured,
                        ":OUTP:OVP:VAL? CH2": "17.6",
                    })
                    error = ProtocolError if measured == "invalid" else DeviceCapabilityError
                    with self.assertRaisesRegex(error, f"DP8B1519/CH2 .*{message}"):
                        port.setup_dut_power()
                    self.assertEqual(port.close_all(), [])
                self.assertEqual([op for op in dut.commands if op[0] == "write"], expected_writes)

    def test_live_output_or_incomplete_protection_config_prevents_any_protection_write(self):
        for failure, message in (
            ("output", "输出未关闭"),
            ("enabled", "冻结配置未明确 OVP 启用状态"),
            ("threshold", "冻结配置缺少有效的 OVP 阈值"),
        ):
            with self.subTest(failure=failure):
                config = _two_supply_config()
                voltage = config["instruments"]["power_supplies"]["DP8B1519"]["channels"]["CH2"]["voltage"]
                if failure == "enabled":
                    del voltage["protection_enabled"]
                if failure == "threshold":
                    voltage["protection_enabled"] = True  # 零阈值不能用于已开启的保护
                manager = _FakeResourceManager()
                with _ConfigFile(config) as path, _PatchedManager(manager):
                    port = create_measurement_port(path, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)
                    dut = manager.resource(SUPPLY_A)
                    if failure == "output":
                        dut.output_overrides["CH2"] = "1"
                    with self.assertRaisesRegex(DeviceCapabilityError, f"DP8B1519/CH2 .*{message}"):
                        port.power_on_sequence()
                    self.assertEqual(port.close_all(), [])
                self.assertFalse(any(kind == "write" for kind, _ in dut.commands))

    def test_two_stages_reuse_the_same_visa_resources(self):
        """成功阶段结算后端口保留：跨阶段不重新打开资源或配置带宽。"""
        manager = _FakeResourceManager()
        with _ConfigFile(_two_supply_config()) as path, _PatchedManager(manager):
            port = create_measurement_port(path, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)
            opened = list(manager.opened_addresses)
            spectrum = manager.resource(SPECTRUM)
            self.assertEqual(spectrum.commands, [("query", "*IDN?"), *BANDWIDTH_OPERATIONS])

            for _stage in range(3):
                port.begin_stage()
                port.setup_driver_amplifier_power()
                port.setup_dut_power()
                port.power_on_driver()
                port.power_on_sequence()
                port.start_measurement()
                port.set_frequency(2.3)
                port.set_span(0.3)
                port.rf_output_on()
                port.measure_power_with_average()
                port.rf_output_off()
                port.power_off_driver()
                port.power_off_sequence()
                port.end_stage()

            # 三个阶段既不写入也不回读带宽；span 不会重置已锁定的带宽。
            self.assertEqual(
                [
                    (kind, command) for kind, command in spectrum.commands
                    if command.startswith("BAND:")
                ],
                BANDWIDTH_OPERATIONS,
            )
            self.assertEqual(spectrum.bandwidth.hz, {"BAND:RES": 10e3, "BAND:VID": 3e3})
            self.assertEqual(spectrum.commands.count(("write", "FREQ:SPAN 300000")), 3)
            self.assertEqual(manager.opened_addresses, opened)
            self.assertFalse(
                any(resource.closed for resource in manager.resources),
                "阶段之间不得关闭 VISA 连接",
            )

            self.assertEqual(port.close_all(close_rf=True), [])

        self.assertTrue(all(resource.closed for resource in manager.resources))
        self.assertTrue(manager.closed)

    def test_initial_output_check_covers_every_configured_channel(self):
        """安全前提：整台电源的输出都必须已关闭，未分配的通道也不例外。"""
        manager = _FakeResourceManager()
        with _ConfigFile(_two_supply_config()) as path, _PatchedManager(manager):
            create_measurement_port(path, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)

        # DP8B0950 的通道全部被分配，检查的就是这些通道。
        self.assertEqual(
            [
                command
                for kind, command in manager.resource(SUPPLY_B).commands
                if kind == "query" and command.startswith("OUTP?")
            ],
            ["OUTP? CH1", "OUTP? CH2"],
        )
        # 错误消息点名检查过的 ``短标签/CHx``，操作者能核对现场标签。
        config = _two_supply_config()
        config["instruments"]["power_supplies"]["DP8B0950"]["label"] = "现场 B 电源"
        manager = _FakeResourceManager(outputs={SUPPLY_B: "ON"})
        with _ConfigFile(config) as path, _PatchedManager(manager):
            with self.assertRaises(DeviceCapabilityError) as raised:
                create_measurement_port(path, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)
        self.assertIn("现场 B 电源/CH1", str(raised.exception))
        self.assertIn("现场 B 电源/CH2", str(raised.exception))

    def test_logs_name_the_short_label_and_channel(self):
        capture = _LogCapture(app_logging.get_logger("instrument.measurement_factory"))
        manager = _FakeResourceManager()
        try:
            with _ConfigFile(_two_supply_config()) as path, _PatchedManager(manager):
                port = create_measurement_port(path, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)
                self.assertEqual(port.emergency_power_off_all(), [])
                self.assertEqual(port.close_all(close_rf=True), [])
        finally:
            capture.close()

        text = capture.text()
        self.assertIn("DP8B1519/CH1", text)
        self.assertIn("DP8B0950/CH2", text)
        self.assertIn("DP8B1519", text)

    def test_connection_writes_one_identity_line_per_supply(self):
        """审计：每台电源一行身份核对，含短标签、型号、完整序列号与核对结论。"""
        config = _two_supply_config()
        config["instruments"]["power_supplies"]["DP8B1519"].update(
            {
                "model": "DP832A",
                "full_code": "DP8B214901519",
                "device_key": "rigol technologies:dp8b214901519",
            }
        )
        # 设备自己应答的序列号与配置一致：结论必须是“一致”。
        manager = _FakeResourceManager(
            resource_factory=lambda address: _FakeResource(
                address,
                identity=(
                    "RIGOL TECHNOLOGIES,DP832A,DP8B214901519,00.01.16"
                    if address == SUPPLY_A
                    else "RIGOL TECHNOLOGIES,DP832A,DP8B174700950,00.01.14" if address == SUPPLY_B
                    else None
                ),
            )
        )
        capture = _LogCapture(
            app_logging.get_logger("instrument.measurement_factory")
        )
        try:
            with _ConfigFile(config) as path, _PatchedManager(manager):
                create_measurement_port(path, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)
        finally:
            capture.close()

        text = capture.text()
        # 型号（缩写设备码）在前，完整设备码与设备键在后：日志能直接对应实物，也能追溯。
        self.assertIn(
            "生产电源身份核对: DP832A（DP8B1519） · 完整设备码 DP8B214901519"
            " · 设备键 rigol technologies:dp8b214901519",
            text,
        )
        # 设备自己应答的 ``*IDN?`` 原文同样在日志里，不只看配置里写的那份身份。
        self.assertIn(
            "设备应答 *IDN? RIGOL TECHNOLOGIES,DP832A,DP8B214901519,00.01.16", text
        )
        self.assertIn("核对结果 一致", text)
        # 没有型号/完整设备码的电源只显示缩写设备码，也没有可比对的完整设备码。
        self.assertIn("生产电源身份核对: DP8B0950；", text)
        self.assertIn("核对结果 无法比较（配置没有完整设备码，设备完整设备码 DP8B174700950）", text)

    def test_identity_mismatch_is_reported_with_both_full_codes(self):
        """配置与实物不是同一台时必须能在日志里看出来，而不是两份身份并排放着。"""
        config = _two_supply_config()
        config["instruments"]["power_supplies"]["DP8B1519"]["full_code"] = "DP8B214901519"
        # 地址上应答的是另一台 DP832A（完整设备码不同）。
        manager = _FakeResourceManager(
            resource_factory=lambda address: _FakeResource(
                address,
                identity=(
                    "RIGOL TECHNOLOGIES,DP832A,DP8B174400885,00.01.14"
                    if address == SUPPLY_A
                    else None
                ),
            )
        )
        capture = _LogCapture(app_logging.get_logger("instrument.measurement_factory"))
        try:
            with _ConfigFile(config) as path, _PatchedManager(manager):
                create_measurement_port(path, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)
        finally:
            capture.close()

        text = capture.text()
        self.assertIn(
            "核对结果 不一致（配置 DP8B214901519，设备完整设备码 DP8B174400885）", text
        )

    def test_channel_actions_log_the_short_label_not_the_routing_key(self):
        """通道动作（上电/掉电/急停）日志写现场短标签；路由仍发给 ``supply_id/CHx``。"""
        config = _two_supply_config()
        config["instruments"]["power_supplies"]["DP8B1519"]["label"] = "现场 A 电源"
        manager = _FakeResourceManager()
        capture = _LogCapture(
            app_logging.get_logger("instrument.power_control"),
            app_logging.get_logger("instrument.measurement_adapter"),
        )
        try:
            with _ConfigFile(config) as path, _PatchedManager(manager):
                port = create_measurement_port(path, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)
                port.power_on_sequence()
                self.assertEqual(port.emergency_power_off_all(), [])
                self.assertEqual(port.close_all(close_rf=True), [])
        finally:
            capture.close()

        text = capture.text()
        self.assertIn("打开电源通道 现场 A 电源/CH1", text)
        self.assertIn("紧急关闭电源通道 现场 A 电源/CH2", text)
        # 日志不能把集合键当成设备名。
        self.assertNotIn("打开电源通道 DP8B1519/CH1", text)
        # 设备实际收到的仍是路由 token。
        resource = manager.resource(SUPPLY_A)
        self.assertIn(("write", ":OUTPut CH1,ON"), resource.commands)
        self.assertIn(("write", ":OUTPut CH2,OFF"), resource.commands)

    def test_route_uses_the_supply_id_when_the_label_differs(self):
        """短标签只用于显示：标签与集合键不同时，物理路由仍按 ``supply_id/CHx``。"""
        config = _two_supply_config()
        config["instruments"]["power_supplies"]["DP8B1519"]["label"] = "现场 A 电源"
        manager = _FakeResourceManager()
        capture = _LogCapture(app_logging.get_logger("instrument.measurement_factory"))
        try:
            with _ConfigFile(config) as path, _PatchedManager(manager):
                port = create_measurement_port(path, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)
                self.assertEqual(
                    port.dut_power_plan.tokens,
                    ("DP8B1519/CH1", "DP8B1519/CH2"),
                )
                # 配置 + 上电 + 读取都落在被分配的那台电源上，且不会被标签挡住。
                port.setup_dut_power()
                port.power_on_sequence()
                self.assertEqual(port.read_voltage("DP8B1519", "CH1"), 2.8)
                self.assertEqual(port.emergency_power_off_all(), [])
                self.assertEqual(port.close_all(close_rf=True), [])
        finally:
            capture.close()

        resource = manager.resource(SUPPLY_A)
        self.assertIn(("write", ":SOURce1:VOLTage 2.8"), resource.commands)
        self.assertIn(("write", ":OUTPut CH1,ON"), resource.commands)
        self.assertIn(("query", ":MEASure:VOLTage? CH1"), resource.commands)
        self.assertEqual(
            port._last_emergency_power_off_succeeded,
            [
                (0, "DP8B0950/CH2"),
                (0, "DP8B0950/CH1"),
                (1, "DP8B1519/CH2"),
                (1, "DP8B1519/CH1"),
            ],
        )
        # 日志说人话：短标签 + 通道。
        text = capture.text()
        self.assertIn("现场 A 电源/CH1", text)



class AssignmentReferenceTests(unittest.TestCase):
    def _plan(self, config, reference):
        """把 DUT 计划换成只引用 ``reference`` 的一条路由，并清空驱动计划。"""
        config["power_supply_assignment"]["dut_amplifier"]["power_plan"] = _routes_plan(
            (reference, "CH1")
        )
        config["power_supply_assignment"]["driver_amplifier"]["power_plan"] = _empty_plan()
        return hardware_assembly_plan(config)

    def test_supply_id_and_label_resolve_to_the_same_supply(self):
        for reference, supply_id in (("DP8B1519", "DP8B1519"), ("DP8B0950", "DP8B0950")):
            with self.subTest(reference=reference):
                plan = self._plan(_two_supply_config(), reference)
                self.assertEqual([supply.supply_id for supply in plan.supplies], [supply_id])
                self.assertEqual(plan.dut_power_plan.tokens[0], f"{supply_id}/CH1")

    def test_visual_slot_resolves_to_the_supply_actually_named_by_the_config(self):
        # 旧文件里 ``visual: PS3`` 指向 DP8B0885；这里按身份解析，不按槽位序号。
        config = _two_supply_config()
        config["instruments"]["power_supplies"]["DP8B0885"]["enabled"] = True
        plan = self._plan(config, "PS3")
        self.assertEqual([supply.supply_id for supply in plan.supplies], ["DP8B0885"])
        self.assertEqual(plan.supply_labels["DP8B0885"], "DP8B0885")
        self.assertEqual(plan.dut_power_plan.tokens[0], "DP8B0885/CH1")

    def test_supply_without_a_label_uses_its_supply_id(self):
        plan = self._plan(_two_supply_config(), "DP8B1519")
        self.assertEqual(plan.supply_labels["DP8B1519"], "DP8B1519")

    def test_unknown_reference_fails_before_opening_anything(self):
        manager = _FakeResourceManager()
        config = _two_supply_config()
        config["power_supply_assignment"]["dut_amplifier"]["power_plan"] = _routes_plan(
            ("PS1", "CH1")
        )
        with _ConfigFile(config) as path, _PatchedManager(manager):
            with self.assertRaisesRegex(ValueError, "不存在的电源"):
                create_measurement_port(path, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)
        self.assertEqual(manager.opened_addresses, [])

    def test_ambiguous_supply_id_alias_fails_instead_of_picking_one(self):
        # 另一台电源挂着这个集合键当 label：同一个名字指向两台设备，必须失败。
        config = _two_supply_config()
        config["instruments"]["power_supplies"]["DP8B0885"]["label"] = "DP8B0950"
        config["instruments"]["power_supplies"]["DP8B0885"]["enabled"] = True
        with self.assertRaisesRegex(ValueError, "同时是另一台电源的 label/visual"):
            self._plan(config, "DP8B0950")

    def test_two_labels_with_the_same_name_fail_instead_of_picking_one(self):
        config = _two_supply_config()
        config["instruments"]["power_supplies"]["DP8B0885"]["label"] = "DP8B0950"
        config["instruments"]["power_supplies"]["DP8B0885"]["enabled"] = True
        config["instruments"]["power_supplies"]["DP8B0950"]["visual"] = "DUP"
        config["instruments"]["power_supplies"]["DP8B0885"]["visual"] = "DUP"
        with self.assertRaisesRegex(ValueError, "对应多台电源"):
            self._plan(config, "DUP")

    def test_disabled_supply_is_not_a_resolution_target(self):
        config = _two_supply_config()
        config["instruments"]["power_supplies"]["DP8B1519"]["enabled"] = False
        with self.assertRaisesRegex(ValueError, "未启用的电源"):
            self._plan(config, "DP8B1519")

    def test_duplicate_short_labels_fail_instead_of_lying_in_the_log(self):
        """两台电源显示名相同：日志无法指向唯一设备，装配前就拒绝。"""
        config = _two_supply_config()
        config["instruments"]["power_supplies"]["DP8B0950"]["label"] = "DP8B1519"
        config["instruments"]["power_supplies"]["DP8B0885"]["label"] = "DP8B1519"
        config["instruments"]["power_supplies"]["DP8B0885"]["enabled"] = True
        # 引用另一台已启用但没被引用的电源，避免先撞上“同名别名”这条更早的
        # 引用歧义规则；这里专门覆盖显示名重复。
        config["power_supply_assignment"]["dut_amplifier"]["power_plan"] = _routes_plan(
            ("DP8B0885", "CH1"), ("DP8B0885", "CH2")
        )
        with self.assertRaisesRegex(ValueError, "短标签重复"):
            hardware_assembly_plan(config)


class ConfiguredPowerSupplyRoutingTests(unittest.TestCase):
    def test_routing_uses_the_supply_id_and_rejects_unknown_tokens(self):
        first = SimulatedPowerSupply(CommandRecorder())
        second = SimulatedPowerSupply(CommandRecorder())
        power = _ConfiguredPowerSupply(
            {"DP8B1519": first, "DP8B0950": second},
            supply_labels={"DP8B1519": "DP8B1519", "DP8B0950": "DP8B0950"},
        )
        power.connect()
        power.set_voltage_v("DP8B1519/CH1", 2.8)
        power.set_current_limit_a("DP8B0950/CH2", 1.5)

        self.assertEqual(first.voltages, {"CH1": 2.8})
        self.assertEqual(second.currents, {"CH2": 1.5})
        with self.assertRaisesRegex(ValueError, "未配置的生产电源通道"):
            power.set_voltage_v("DP8B0885/CH1", 1.0)
        with self.assertRaisesRegex(ValueError, "未配置的生产电源通道"):
            power.set_voltage_v("CH1", 1.0)
        power.close()

    def test_close_failure_names_the_supply_label_and_still_closes_the_others(self):
        recorder = CommandRecorder()

        def fail_close(*_args, **_kwargs):
            raise OSError("visa close failed")

        failing = SimulatedPowerSupply(recorder)
        failing.connect()
        failing.close = fail_close
        healthy = SimulatedPowerSupply(recorder)
        healthy.connect()
        power = _ConfiguredPowerSupply({"DP8B1519": failing, "DP8B0950": healthy})

        with self.assertRaises(CleanupError) as raised:
            power.close()

        # 失败记录点名出问题的那台电源，而不是编号；其余电源照常释放。
        self.assertEqual(
            [failure.action for failure in raised.exception.failures], ["DP8B1519"]
        )
        self.assertFalse(healthy.connected)

    def test_port_adapter_is_the_formal_hardware_port(self):
        manager = _FakeResourceManager()
        with _ConfigFile(_two_supply_config()) as path, _PatchedManager(manager):
            port = create_measurement_port(path, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)
            self.assertIsInstance(port, PortMeasurementAdapter)
            self.assertEqual(port.close_all(close_rf=True), [])


if __name__ == "__main__":
    unittest.main()
