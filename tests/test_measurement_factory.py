import unittest
from pathlib import Path
from types import MappingProxyType
from unittest.mock import Mock, patch

from pyvisa import constants, errors

from application.errors import (
    DeviceCapabilityError,
    DeviceConnectionError,
    ErrorCategory,
    ProtocolError,
    SpectrumAnalyzerCommunicationError,
)
from instrument.drivers.spectrum_analyzer import SpectrumAnalyzerMeasurementError
from instrument.measurement_adapter import PortMeasurementAdapter
from instrument.measurement_factory import create_measurement_port, _VisaSession
from instrument.power_control import PowerGroupPlan
from instrument.ports import PowerSupplyPort
from instrument.simulation import SimulatedSignalGenerator, SimulatedSpectrumAnalyzer, SimulatedPowerSupply
from instrument.transport import ScpiTransportTimeoutError
from instrument.transport.visa_transport import is_visa_transfer_failure
from tests.support.spectrum_bandwidth import BANDWIDTH_OPERATIONS, SPECTRUM_IDENTITY, BandwidthState


def _unused_recovery_scanner_factory():
    raise AssertionError("非恢复测试不应创建扫描器")


def _plan(*routes, delay=0.0):
    return {
        "power_sequence": [
            {"supply_id": supply_id, "channel": channel}
            for supply_id, channel in routes
        ],
        "inter_channel_delay_s": delay,
    }


def _assignment(dut=(), driver=(), dut_delay=0.0):
    """一份只含上电计划的编辑段；电源选择由计划路由表达。"""
    return {
        "dut_amplifier": {"power_plan": _plan(*dut, delay=dut_delay)},
        "driver_amplifier": {"power_plan": _plan(*driver)},
    }


class MeasurementFactoryTests(unittest.TestCase):
    def test_simulation_mode_assembles_new_session_and_adapter(self):
        port = create_measurement_port(
            mode="simulation",
            dut_power_plan=PowerGroupPlan.from_channels(["A", "B"]),
            driver_power_plan=PowerGroupPlan.from_channels(["C", "D"]),
        )
        self.assertIsInstance(port, PortMeasurementAdapter)
        self.assertEqual(port.session.state.value, "prepared")
        port.close_all()
        self.assertEqual(port.session.state.value, "cleaned")

    def test_unknown_mode_is_rejected_before_hardware_creation(self):
        with self.assertRaisesRegex(ValueError, "不支持"):
            create_measurement_port(mode="unknown")

    def test_hardware_mode_requires_explicit_configuration(self):
        with self.assertRaisesRegex(ValueError, "hardware_config"):
            create_measurement_port(mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)

    def test_hardware_mode_rejects_string_and_path_before_creating_manager(self):
        """G1 已删除路径加载包装：字符串/Path 不能触发资源管理器或配置 I/O。"""
        for value in ("legacy/config.json", Path("legacy/config.json")):
            with self.subTest(value=value), patch(
                "instrument.measurement_factory.pyvisa.ResourceManager"
            ) as manager_factory:
                with self.assertRaisesRegex(ValueError, "hardware_config"):
                    create_measurement_port(
                        value,
                        mode="hardware",
                        recovery_scanner_factory=_unused_recovery_scanner_factory,
                    )
                manager_factory.assert_not_called()

    def test_hardware_mode_rejects_removed_configuration_keywords(self):
        """旧关键字不能再作为隐式配置入口；未知关键字在调用边界失败。"""
        for keyword in ("hardware_config_path", "config_loader"):
            with self.subTest(keyword=keyword), patch(
                "instrument.measurement_factory.pyvisa.ResourceManager"
            ) as manager_factory:
                with self.assertRaises(TypeError):
                    create_measurement_port(
                        mode="hardware",
                        recovery_scanner_factory=_unused_recovery_scanner_factory,
                        **{keyword: object()},
                    )
                manager_factory.assert_not_called()

    def test_hardware_mode_rejects_invalid_mapping_before_creating_manager(self):
        with patch("instrument.measurement_factory.pyvisa.ResourceManager") as manager_factory:
            with self.assertRaises(ValueError):
                create_measurement_port({}, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)
        manager_factory.assert_not_called()

    def test_hardware_mode_requires_recovery_scanner_before_opening_resources(self):
        with patch("instrument.measurement_factory.pyvisa.ResourceManager") as manager_factory:
            with self.assertRaisesRegex(ValueError, "recovery_scanner_factory"):
                create_measurement_port(_hardware_config(), mode="hardware")
        manager_factory.assert_not_called()

    def test_hardware_mode_rejects_noncallable_recovery_scanner_before_opening_resources(self):
        with patch("instrument.measurement_factory.pyvisa.ResourceManager") as manager_factory:
            with self.assertRaisesRegex(ValueError, "recovery_scanner_factory"):
                create_measurement_port(
                    _hardware_config(), mode="hardware", recovery_scanner_factory=object()
                )
        manager_factory.assert_not_called()

    def test_hardware_mode_injects_recovery_scanner_factory(self):
        manager = _FakeResourceManager()
        factory = Mock()
        with patch("instrument.measurement_factory.pyvisa.ResourceManager", return_value=manager):
            port = create_measurement_port(
                _hardware_config(), mode="hardware", recovery_scanner_factory=factory
            )
        self.assertIs(port.session.power_supply._recovery.scanner_factory, factory)
        factory.assert_not_called()
        port.close_all(close_rf=True)

    def test_hardware_mode_accepts_an_immutable_mapping(self):
        config = MappingProxyType(_hardware_config())
        manager = _FakeResourceManager()
        with patch("instrument.measurement_factory.pyvisa.ResourceManager", return_value=manager):
            port = create_measurement_port(config, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)
        self.assertEqual(manager.opened_addresses, ["SG", "SA", "PS"])
        self.assertEqual(port.close_all(close_rf=True), [])

    def test_visa_manager_waits_for_session_cleanup_and_retries(self):
        manager = _CloseRecorder()
        signal = SimulatedSignalGenerator()
        analyzer = SimulatedSpectrumAnalyzer()
        power = SimulatedPowerSupply()
        session = _VisaSession(manager, signal, analyzer, power, ("A", "B"))
        session.validate()
        session.connect()
        session.prepare()
        signal.inject_failure("rf_off")

        with self.assertRaises(RuntimeError):
            session.close()
        self.assertEqual(manager.close_calls, 0)
        signal.fail_on = None
        session.close()
        self.assertEqual(manager.close_calls, 1)
        self.assertTrue(session.resources_closed)

    def test_hardware_mode_assembles_drivers_and_closes_owned_resources(self):
        config = {
            "instruments": {
                "signal_generator": {"address": "SG", "enabled": True},
                "spectrum_analyzer": {"address": "SA", "enabled": True},
                "power_supplies": {
                    "PS1": {
                        "address": "PS", "enabled": True,
                        "channels": {
                            "CH1": {"role": "gate", "voltage": {"value": 2.8}, "current": {"value": 0.1}},
                            "CH2": {"role": "drain", "voltage": {"value": 28.0}, "current": {"value": 2.0}},
                        },
                    }
                },
            },
            "power_supply_assignment": _assignment(
                dut=(("PS1", "CH1"), ("PS1", "CH2"))
            ),
        }
        manager = _FakeResourceManager()
        with patch("instrument.measurement_factory.pyvisa.ResourceManager", return_value=manager):
            port = create_measurement_port(config, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)
        self.assertEqual(manager.opened_addresses, ["SG", "SA", "PS"])
        # 装配完成即下发默认带宽并回读确认：三个阶段沿用同一台频谱仪，设一次即可。
        spectrum = manager.resources[1]
        self.assertEqual(
            spectrum.commands,
            [("query", "*IDN?"), *BANDWIDTH_OPERATIONS],
        )
        port.set_frequency(2.3)
        port.set_span(10)
        port.measure_power_with_average()
        errors = port.close_all(close_rf=True)
        self.assertEqual(errors, [])
        self.assertTrue(manager.closed)
        self.assertTrue(all(resource.closed for resource in manager.resources))

    def test_hardware_mode_uses_configured_supply_and_channel_only(self):
        config = _base_hardware_config()
        config["power_supply_assignment"] = _assignment(dut=(("PS1", "CH1"), ("PS1", "CH2")))
        manager = _FakeResourceManager()
        with patch("instrument.measurement_factory.pyvisa.ResourceManager", return_value=manager):
            port = create_measurement_port(config, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)
        self.assertEqual(manager.opened_addresses, ["SG", "SA", "PS"])
        port.set_voltage("PS1", "CH1", 2.8)
        port.power_on_sequence()
        resource = manager.resources[2]
        self.assertIn(("write", ":SOURce1:VOLTage 2.8"), resource.commands)
        self.assertIn(("write", ":OUTPut CH1,ON"), resource.commands)
        self.assertEqual(port.close_all(close_rf=True), [])
        self.assertTrue(all(resource.closed for resource in manager.resources))

    def test_spectrum_io_error_reopens_only_analyzer_and_restores_bandwidth(self):
        manager = _FakeResourceManager()
        with patch("instrument.measurement_factory.pyvisa.ResourceManager", return_value=manager):
            port = create_measurement_port(
            _hardware_config(), recovery_scanner_factory=_unused_recovery_scanner_factory
        )
        self.addCleanup(port.close_all, close_rf=True)
        port.set_frequency(2.3)
        port.set_span(0.3)
        old = manager.resources[1]
        original_query = old.query
        with patch.object(old, "query", side_effect=lambda cmd: "garbled" if cmd == "INIT:CONT?" else original_query(cmd)):
            with self.assertRaisesRegex(SpectrumAnalyzerMeasurementError, "无效开关状态"):
                port.measure_power_with_average()
        visa_error = errors.VisaIOError(constants.StatusCode.error_io)
        with patch.object(old, "query", side_effect=visa_error):
            with self.assertRaisesRegex(SpectrumAnalyzerCommunicationError, r"频谱仪.*INIT:CONT\?") as captured:
                port.measure_power_with_average()
        self.assertIs(captured.exception.__cause__.original_error, visa_error)
        self.assertEqual(manager.opened_addresses, ["SG", "SA", "PS"])

        port.recover_spectrum_analyzer(check_cancelled=lambda: None)
        replacement = manager.resources[-1]
        self.assertEqual(manager.opened_addresses, ["SG", "SA", "PS", "SA"])
        self.assertIs(port.session.spectrum_analyzer.transport.resource, replacement)
        self.assertTrue(old.closed)
        self.assertEqual(replacement.commands, [("query", "*IDN?"), *BANDWIDTH_OPERATIONS])
        port.set_frequency(2.3)
        port.set_span(0.3)
        self.assertEqual(port.measure_power_with_average(), -30.0)
        self.assertEqual(port.close_all(close_rf=True), [])
        self.assertTrue(all(resource.closed for resource in manager.resources))

    def test_spectrum_raw_programming_failure_after_off_restores_without_reconnect(self):
        manager = _FakeResourceManager()
        with patch("instrument.measurement_factory.pyvisa.ResourceManager", return_value=manager):
            port = create_measurement_port(
                _hardware_config(), mode="hardware",
                recovery_scanner_factory=_unused_recovery_scanner_factory,
            )
        self.addCleanup(port.close_all, close_rf=True)
        port.set_frequency(2.3)
        port.set_span(0.3)
        resource = manager.resources[1]
        state = {"continuous": True, "writes": [], "queries": []}
        failure = RuntimeError("local timeout parsing response")
        original_write = resource.write
        original_query = resource.query

        def write(command):
            original_write(command)
            state["writes"].append(command)
            if command == "INIT:CONT OFF":
                state["continuous"] = False
            elif command == "INIT:CONT ON":
                state["continuous"] = True

        def query(command):
            state["queries"].append(command)
            if command == "INIT:CONT?":
                resource.commands.append(("query", command))
                return "1" if state["continuous"] else "0"
            if command == "CALC:MARK1:Y?" and not state["continuous"]:
                resource.commands.append(("query", command))
                raise failure
            return original_query(command)

        resource.write = write
        resource.query = query

        with self.assertRaises(RuntimeError) as raised:
            port.measure_power_with_average()

        self.assertIs(raised.exception, failure)
        self.assertNotIsInstance(raised.exception, SpectrumAnalyzerCommunicationError)
        self.assertEqual(manager.opened_addresses, ["SG", "SA", "PS"])
        self.assertTrue(state["continuous"])
        self.assertEqual(state["writes"].count("INIT:IMM"), 1)
        self.assertEqual(state["writes"][-1], "INIT:CONT ON")
        on_index = max(
            index for index, item in enumerate(resource.commands)
            if item == ("write", "INIT:CONT ON")
        )
        self.assertIn(("query", "INIT:CONT?"), resource.commands[on_index + 1:])

    def test_spectrum_wrapper_carries_restore_note_in_message_without_duplicating_notes(self):
        manager = _FakeResourceManager()
        with patch("instrument.measurement_factory.pyvisa.ResourceManager", return_value=manager):
            port = create_measurement_port(
                _hardware_config(), mode="hardware",
                recovery_scanner_factory=_unused_recovery_scanner_factory,
            )
        self.addCleanup(port.close_all, close_rf=True)
        port.set_frequency(2.3)
        port.set_span(0.3)
        resource = manager.resources[1]
        opened_before = list(manager.opened_addresses)
        original_write = resource.write
        original_query = resource.query
        state = {"continuous": True}
        visa_error = errors.VisaIOError(constants.StatusCode.error_timeout)
        restore_failure = RuntimeError("restore failed after measurement fault")

        def write(command):
            if command == "INIT:CONT OFF":
                state["continuous"] = False
                original_write(command)
                return
            if command == "INIT:CONT ON":
                resource.commands.append(("write", command))
                raise restore_failure
            original_write(command)

        def query(command):
            if command == "INIT:CONT?":
                resource.commands.append(("query", command))
                return "1" if state["continuous"] else "0"
            if command == "CALC:MARK1:Y?" and not state["continuous"]:
                resource.commands.append(("query", command))
                raise visa_error
            return original_query(command)

        resource.write = write
        resource.query = query

        with self.assertRaises(SpectrumAnalyzerCommunicationError) as raised:
            port.measure_power_with_average()

        wrapped = raised.exception
        self.assertEqual(manager.opened_addresses, opened_before)
        self.assertIn("扫描模式恢复失败", str(wrapped))
        self.assertIn(str(restore_failure), str(wrapped))
        self.assertEqual(getattr(wrapped, "__notes__", ()), ())
        cause = wrapped.__cause__
        self.assertIsInstance(cause, ScpiTransportTimeoutError)
        self.assertIs(cause.original_error, visa_error)
        self.assertIs(getattr(cause, "sweep_restore_error", None), restore_failure)
        cause_notes = "\n".join(getattr(cause, "__notes__", ()))
        self.assertIn("扫描模式恢复失败", cause_notes)
        self.assertIn(str(restore_failure), cause_notes)

    def test_spectrum_write_recorder_failure_does_not_reconnect_or_retry(self):
        recorder_calls = []
        armed = {"value": False}
        recorder_error = RuntimeError("recorder local timeout after write")

        def recorder(operation, command, *rest):
            recorder_calls.append((operation, command, *rest))
            if armed["value"] and operation == "write" and command == "FREQ:CENT 2.3e+09":
                raise recorder_error

        manager = _FakeResourceManager()
        with patch("instrument.measurement_factory.pyvisa.ResourceManager", return_value=manager):
            port = create_measurement_port(
                _hardware_config(), mode="hardware",
                recovery_scanner_factory=_unused_recovery_scanner_factory,
                recorder=recorder,
            )
        self.addCleanup(port.close_all, close_rf=True)
        resource = manager.resources[1]
        opened_before = list(manager.opened_addresses)
        armed["value"] = True

        with self.assertRaises(RuntimeError) as raised:
            port.set_center_frequency(2.3)

        self.assertIs(raised.exception, recorder_error)
        self.assertNotIsInstance(raised.exception, SpectrumAnalyzerCommunicationError)
        self.assertEqual(manager.opened_addresses, opened_before)
        self.assertEqual(
            [item for item in resource.commands if item == ("write", "FREQ:CENT 2.3e+09")],
            [("write", "FREQ:CENT 2.3e+09")],
        )
        self.assertEqual(
            [call for call in recorder_calls if call[:2] == ("write", "FREQ:CENT 2.3e+09")],
            [("write", "FREQ:CENT 2.3e+09")],
        )

    def test_spectrum_recorder_transport_error_does_not_trigger_link_recovery(self):
        recorder_calls = []
        armed = {"value": False}
        recorder_error = ScpiTransportTimeoutError(
            "recorder timeout after successful write", operation="write", command="FREQ:CENT 2.3e+09"
        )

        def recorder(operation, command, *rest):
            recorder_calls.append((operation, command, *rest))
            if armed["value"] and operation == "write" and command == "FREQ:CENT 2.3e+09":
                raise recorder_error

        manager = _FakeResourceManager()
        with patch("instrument.measurement_factory.pyvisa.ResourceManager", return_value=manager):
            port = create_measurement_port(
                _hardware_config(), mode="hardware",
                recovery_scanner_factory=_unused_recovery_scanner_factory,
                recorder=recorder,
            )
        self.addCleanup(port.close_all, close_rf=True)
        resource = manager.resources[1]
        opened_before = list(manager.opened_addresses)
        armed["value"] = True

        with self.assertRaises(ScpiTransportTimeoutError) as raised:
            port.set_center_frequency(2.3)

        self.assertIs(raised.exception, recorder_error)
        self.assertNotIsInstance(raised.exception, SpectrumAnalyzerCommunicationError)
        self.assertFalse(is_visa_transfer_failure(raised.exception))
        self.assertEqual(manager.opened_addresses, opened_before)
        self.assertEqual(
            [item for item in resource.commands if item == ("write", "FREQ:CENT 2.3e+09")],
            [("write", "FREQ:CENT 2.3e+09")],
        )
        self.assertEqual(
            [call for call in recorder_calls if call[:2] == ("write", "FREQ:CENT 2.3e+09")],
            [("write", "FREQ:CENT 2.3e+09")],
        )

    def test_spectrum_recovery_recorder_error_is_not_retried_or_adopted(self):
        armed = {"value": False}
        recorder_error = ScpiTransportTimeoutError(
            "recovery recorder timeout", operation="query", command="*IDN?"
        )
        recorder_calls = []

        def recorder(operation, command, *rest):
            recorder_calls.append((operation, command, *rest))
            if armed["value"] and operation == "query" and command == "*IDN?":
                raise recorder_error

        manager = _FakeResourceManager()
        with patch("instrument.measurement_factory.pyvisa.ResourceManager", return_value=manager):
            port = create_measurement_port(
                _hardware_config(), mode="hardware",
                recovery_scanner_factory=_unused_recovery_scanner_factory,
                recorder=recorder,
            )
        self.addCleanup(port.close_all, close_rf=True)
        old = manager.resources[1]
        recorder_calls.clear()
        armed["value"] = True

        with self.assertRaises(ScpiTransportTimeoutError) as raised:
            port.recover_spectrum_analyzer(check_cancelled=lambda: None)

        self.assertIs(raised.exception, recorder_error)
        self.assertFalse(is_visa_transfer_failure(raised.exception))
        self.assertEqual(manager.opened_addresses, ["SG", "SA", "PS", "SA"])
        replacement = manager.resources[-1]
        self.assertTrue(replacement.closed)
        self.assertFalse(old.closed)
        self.assertIs(port.session.spectrum_analyzer.transport.resource, old)
        self.assertEqual(len(manager.resources), 4)
        self.assertEqual(
            len([call for call in recorder_calls if call[:2] == ("query", "*IDN?")]), 1
        )

    def test_spectrum_recovery_rejects_a_different_serial_before_writing(self):
        manager = _FakeResourceManager()
        with patch("instrument.measurement_factory.pyvisa.ResourceManager", return_value=manager):
            port = create_measurement_port(
            _hardware_config(), recovery_scanner_factory=_unused_recovery_scanner_factory
        )
        self.addCleanup(port.close_all, close_rf=True)
        candidate = _FakeResource("SA")
        with patch.object(manager, "open_resource", return_value=candidate):
            with patch.object(candidate, "query", return_value=SPECTRUM_IDENTITY.replace(",TEST,", ",OTHER,")) as query:
                with self.assertRaisesRegex(DeviceCapabilityError, "不同设备身份"):
                    port.recover_spectrum_analyzer(check_cancelled=lambda: None)
        query.assert_called_once_with("*IDN?")
        self.assertEqual(candidate.commands, [])
        self.assertTrue(candidate.closed)
        self.assertFalse(manager.resources[1].closed)

    def test_hardware_mode_rejects_missing_power_plan(self):
        config = _base_hardware_config()
        config["instruments"]["power_supplies"]["PS2"] = {
            "address": "PS2", "enabled": True, "channels": {}
        }
        config["power_supply_assignment"] = _assignment()
        manager = _DiscoveryResourceManager()
        with patch("instrument.measurement_factory.pyvisa.ResourceManager", return_value=manager):
            with self.assertRaisesRegex(ValueError, "必须显式配置电源上电计划"):
                create_measurement_port(config, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)

    def test_hardware_mode_rejects_unenabled_assigned_supply(self):
        config = _base_hardware_config()
        config["instruments"]["power_supplies"]["PS1"]["enabled"] = False
        config["power_supply_assignment"] = _assignment(dut=(("PS1", "CH1"), ("PS1", "CH2")))
        with patch("instrument.measurement_factory.pyvisa.ResourceManager", return_value=_FakeResourceManager()):
            with self.assertRaisesRegex(ValueError, "未启用"):
                create_measurement_port(config, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)

    def test_hardware_mode_accepts_a_single_channel_assignment(self):
        config = _base_hardware_config()
        config["power_supply_assignment"] = _assignment(dut=(("PS1", "CH1"),))
        manager = _FakeResourceManager()
        with patch("instrument.measurement_factory.pyvisa.ResourceManager", return_value=manager):
            port = create_measurement_port(config, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)
        self.assertEqual(port.dut_power_plan.tokens, ("PS1/CH1",))
        self.assertEqual(port.close_all(close_rf=True), [])

    def test_hardware_mode_rejects_unknown_assigned_channel(self):
        config = _base_hardware_config()
        config["power_supply_assignment"] = _assignment(dut=(("PS1", "CH9"),))
        with patch("instrument.measurement_factory.pyvisa.ResourceManager", return_value=_FakeResourceManager()):
            with self.assertRaisesRegex(ValueError, "不存在的通道"):
                create_measurement_port(config, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)

    def test_hardware_mode_rejects_duplicate_instrument_addresses_before_opening(self):
        config = _base_hardware_config()
        config["instruments"]["power_supplies"]["PS2"] = {
            "address": "PS",
            "enabled": True,
            "channels": {
                "CH1": {"role": "gate", "voltage": {"value": 5.0}, "current": {"value": 0.2}},
                "CH2": {"role": "drain", "voltage": {"value": 30.0}, "current": {"value": 1.0}},
            },
        }
        config["power_supply_assignment"] = _assignment(
            dut=(("PS1", "CH1"), ("PS2", "CH2"))
        )
        manager = _FakeResourceManager()
        with patch("instrument.measurement_factory.pyvisa.ResourceManager", return_value=manager):
            with self.assertRaisesRegex(ValueError, "地址重复"):
                create_measurement_port(config, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)
        self.assertEqual(manager.opened_addresses, [])

    def test_hardware_mode_ignores_channel_roles_when_building_the_plan(self):
        config = _base_hardware_config()
        del config["instruments"]["power_supplies"]["PS1"]["channels"]["CH1"]["role"]
        config["instruments"]["power_supplies"]["PS1"]["channels"]["CH2"]["role"] = "gate"
        config["power_supply_assignment"] = _assignment(dut=(("PS1", "CH1"), ("PS1", "CH2")))
        manager = _FakeResourceManager()
        with patch("instrument.measurement_factory.pyvisa.ResourceManager", return_value=manager):
            port = create_measurement_port(config, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)
        self.assertEqual(port.dut_power_plan.tokens, ("PS1/CH1", "PS1/CH2"))
        self.assertEqual(port.close_all(close_rf=True), [])

    def test_hardware_mode_uses_the_power_plan_sequence(self):
        config = _base_hardware_config()
        config["power_supply_assignment"] = _assignment(
            dut=(("PS1", "CH2"), ("PS1", "CH1")), dut_delay=2.0
        )
        manager = _FakeResourceManager()
        with patch("instrument.measurement_factory.pyvisa.ResourceManager", return_value=manager):
            port = create_measurement_port(config, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)
        self.assertEqual(port.dut_power_plan.tokens, ("PS1/CH2", "PS1/CH1"))
        self.assertEqual(port.dut_power_plan.inter_channel_delay_s, 2.0)
        self.assertEqual(port.close_all(close_rf=True), [])

    def test_hardware_mode_rejects_identical_signal_and_spectrum_address_before_opening(self):
        config = _base_hardware_config()
        config["instruments"]["spectrum_analyzer"]["address"] = "SG"
        config["power_supply_assignment"] = _assignment(dut=(("PS1", "CH1"), ("PS1", "CH2")))
        manager = _FakeResourceManager()
        with patch("instrument.measurement_factory.pyvisa.ResourceManager", return_value=manager):
            with self.assertRaisesRegex(ValueError, "信号源与频谱仪的 VISA 地址重复"):
                create_measurement_port(config, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)
        self.assertEqual(manager.opened_addresses, [])

    def test_hardware_mode_rejects_dut_and_driver_channel_overlap_before_opening(self):
        config = _base_hardware_config()
        config["power_supply_assignment"] = _assignment(
            dut=(("PS1", "CH1"), ("PS1", "CH2")),
            driver=(("PS1", "CH1"), ("PS1", "CH2")),
        )
        manager = _FakeResourceManager()
        with patch("instrument.measurement_factory.pyvisa.ResourceManager", return_value=manager):
            with self.assertRaisesRegex(ValueError, "占用了同一个电源通道"):
                create_measurement_port(config, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)
        self.assertEqual(manager.opened_addresses, [])

    def test_hardware_mode_routes_explicit_supply_channel_tokens(self):
        config = _base_hardware_config()
        config["power_supply_assignment"] = _assignment(dut=(("PS1", "CH1"), ("PS1", "CH2")))
        manager = _FakeResourceManager()
        with patch("instrument.measurement_factory.pyvisa.ResourceManager", return_value=manager):
            port = create_measurement_port(config, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)

        port.set_voltage("PS1", "CH1", 2.8)
        self.assertIsInstance(port.power_supply, PowerSupplyPort)
        self.assertEqual(port.read_voltage("PS1", "CH1"), 2.8)
        self.assertEqual(port.read_current("PS1", "CH2"), 1.0)
        with self.assertRaisesRegex(ValueError, "未配置的生产电源通道"):
            port.set_voltage("PS9", "CH1", 2.8)

        resource = manager.resources[2]
        self.assertIn(("write", ":SOURce1:VOLTage 2.8"), resource.commands)
        self.assertIn(("query", ":MEASure:VOLTage? CH1"), resource.commands)
        self.assertIn(("query", ":MEASure:CURRent? CH2"), resource.commands)
        self.assertEqual(port.close_all(close_rf=True), [])

    def test_hardware_mode_emergency_power_off_uses_configured_channels(self):
        config = _base_hardware_config()
        config["power_supply_assignment"] = _assignment(dut=(("PS1", "CH1"), ("PS1", "CH2")))
        manager = _FakeResourceManager()
        with patch("instrument.measurement_factory.pyvisa.ResourceManager", return_value=manager):
            port = create_measurement_port(config, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)

        self.assertEqual(port.emergency_power_off_all(), [])
        self.assertEqual(
            port._last_emergency_power_off_succeeded,
            [(0, "PS1/CH2"), (0, "PS1/CH1")],
        )
        commands = manager.resources[2].commands
        self.assertIn(("write", ":OUTPut CH2,OFF"), commands)
        self.assertIn(("write", ":OUTPut CH1,OFF"), commands)
        self.assertEqual(port.close_all(close_rf=True), [])

    def test_emergency_power_off_order_is_the_reverse_of_the_power_plan(self):
        """通道在配置里的书写顺序不影响急停顺序：按上电计划逆序。"""
        config = _base_hardware_config()
        config["instruments"]["power_supplies"]["PS1"]["channels"] = {
            "CH2": {"role": "drain", "voltage": {"value": 28.0}, "current": {"value": 2.0}},
            "CH1": {"role": "gate", "voltage": {"value": 2.8}, "current": {"value": 0.1}},
        }
        config["power_supply_assignment"] = _assignment(dut=(("PS1", "CH1"), ("PS1", "CH2")))
        manager = _FakeResourceManager()
        with patch("instrument.measurement_factory.pyvisa.ResourceManager", return_value=manager):
            port = create_measurement_port(config, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)

        self.assertEqual(port.emergency_power_off_all(), [])
        self.assertEqual(
            port._last_emergency_power_off_succeeded,
            [(0, "PS1/CH2"), (0, "PS1/CH1")],
        )
        self.assertEqual(port.close_all(close_rf=True), [])

    def test_emergency_power_off_only_switches_assigned_channels(self):
        """急停覆盖全部已分配角色通道，未分配的通道不属于本次装配。"""
        config = _base_hardware_config()
        config["instruments"]["power_supplies"]["PS1"]["channels"]["CH3"] = {
            "voltage": {"value": 0.0}, "current": {"value": 0.0}
        }
        config["power_supply_assignment"] = _assignment(dut=(("PS1", "CH1"), ("PS1", "CH2")))
        manager = _FakeResourceManager()
        with patch("instrument.measurement_factory.pyvisa.ResourceManager", return_value=manager):
            port = create_measurement_port(config, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)

        self.assertEqual(port.emergency_power_off_all(), [])
        self.assertEqual(
            [channel for _index, channel in port._last_emergency_power_off_succeeded],
            ["PS1/CH2", "PS1/CH1"],
        )
        self.assertEqual(port.close_all(close_rf=True), [])


def _base_hardware_config():
    return {
        "instruments": {
            "signal_generator": {"address": "SG", "enabled": True},
            "spectrum_analyzer": {"address": "SA", "enabled": True},
            "power_supplies": {
                "PS1": {
                    "address": "PS", "enabled": True,
                    "channels": {
                        "CH1": {
                            "role": "gate",
                            "voltage": {"value": 2.8, "protection": 0.0, "protection_enabled": False},
                            "current": {"value": 0.1, "protection": 0.0, "protection_enabled": False},
                        },
                        "CH2": {
                            "role": "drain",
                            "voltage": {"value": 28.0, "protection": 0.0, "protection_enabled": False},
                            "current": {"value": 2.0, "protection": 0.0, "protection_enabled": False},
                        },
                    },
                }
            },
        }
    }


class _FakeResource:
    def __init__(self, address):
        self.address = address
        self.timeout = None
        self.closed = False
        self.commands = []
        self.center_frequency_hz = 0.0
        # 频谱仪的带宽持续状态：装配时下发一次，之后一直继承（与真机一致）。
        self.bandwidth = BandwidthState()

    def write(self, command):
        self.commands.append(("write", command))
        if command.startswith("FREQ:CENT "):
            self.center_frequency_hz = float(command.split(" ", 1)[1])
        self.bandwidth.write(command)

    def bandwidth_response(self, command):
        return self.bandwidth.query(command)

    def sweep_response(self, command):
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

    def query(self, command):
        self.commands.append(("query", command))
        bandwidth = self.bandwidth_response(command)
        if bandwidth is not None:
            return bandwidth
        if command == "*IDN?" and self.address == "SA":
            return SPECTRUM_IDENTITY
        if command == "*IDN?" and self.address.startswith("PS"):
            return "RIGOL TECHNOLOGIES,DP832A,TEST,1.0"
        if command.startswith("OUTP?") and self.address.startswith("PS"):
            return "OFF"
        if command.startswith((":OUTP:OVP:QUES? ", ":OUTP:OCP:QUES? ")):
            return "NO"
        if command.startswith((":OUTP:OVP? ", ":OUTP:OCP? ")):
            return "OFF"
        if command == ":MEASure:VOLTage? CH1":
            return "2.8"
        if command == ":MEASure:CURRent? CH2":
            return "1.0"
        return self.sweep_response(command)

    def close(self):
        self.closed = True


class _FakeResourceManager:
    def __init__(self):
        self.resources = []
        self.opened_addresses = []
        self.closed = False

    def open_resource(self, address, *, open_timeout=None):
        self.opened_addresses.append(address)
        resource = _FakeResource(address)
        self.resources.append(resource)
        return resource

    def list_resources(self):
        return ("SG", "SA", "PS")

    def close(self):
        self.closed = True


class _CloseRecorder:
    def __init__(self):
        self.close_calls = 0

    def close(self):
        self.close_calls += 1


class _DiscoveryResourceManager(_FakeResourceManager):
    def __init__(self):
        super().__init__()
        self.resources_by_address = {}

    def list_resources(self):
        return ("SG", "SA", "PS-A", "PS-B")

    def open_resource(self, address):
        self.opened_addresses.append(address)
        resource = _DiscoveryResource(address)
        self.resources.append(resource)
        self.resources_by_address[address] = resource
        return resource


class _DiscoveryResource(_FakeResource):
    def query(self, command):
        self.commands.append(("query", command))
        bandwidth = self.bandwidth_response(command)
        if bandwidth is not None:
            return bandwidth
        if command == "*IDN?":
            if self.address == "SA":
                return SPECTRUM_IDENTITY
            return "RIGOL TECHNOLOGIES,DP832A,TEST,1.0" if self.address.startswith("PS-") else "TEST,DEVICE,1,1"
        if command.startswith("OUTP?"):
            return "OFF"
        return self.sweep_response(command)


class _IdentityFailingManager(_FakeResourceManager):
    """打开成功、身份查询失败：用于区分“连不上”和“命令层失败”。"""

    def open_resource(self, address):
        self.opened_addresses.append(address)
        resource = _IdentityFailingResource(address)
        self.resources.append(resource)
        return resource


class _IdentityFailingResource(_FakeResource):
    def query(self, command):
        if command == "*IDN?" and self.address.startswith("PS"):
            raise errors.VisaIOError(constants.StatusCode.error_timeout)
        return super().query(command)


class _WrongModelManager(_FakeResourceManager):
    def __init__(self, wrong_address):
        super().__init__()
        self.wrong_address = wrong_address

    def open_resource(self, address):
        self.opened_addresses.append(address)
        resource = _WrongModelResource(address, self.wrong_address)
        self.resources.append(resource)
        return resource


class _WrongModelResource(_FakeResource):
    def __init__(self, address, wrong_address):
        super().__init__(address)
        self.wrong_address = wrong_address

    def query(self, command):
        if command == "*IDN?" and self.address == self.wrong_address:
            self.commands.append(("query", command))
            if self.address == "SA":
                return "KEYSIGHT TECHNOLOGIES,N9020A,TEST,1.0"
            return "KEYSIGHT TECHNOLOGIES,E3631A,0,1.0"
        return super().query(command)


def _hardware_config():
    config = _base_hardware_config()
    config["power_supply_assignment"] = _assignment(dut=(("PS1", "CH1"), ("PS1", "CH2")))
    return config


class ConnectionErrorClassificationTests(unittest.TestCase):
    """连接失败有独立分类，且失败时仍释放已经打开的资源。"""

    def test_unreachable_instrument_is_reported_as_device_connection_error(self):
        config = _base_hardware_config()
        config["power_supply_assignment"] = _assignment(dut=(("PS1", "CH1"), ("PS1", "CH2")))
        manager = _FakeResourceManager()

        def fail_open(address):
            raise errors.VisaIOError(constants.StatusCode.error_resource_not_found)

        manager.open_resource = fail_open
        with patch(
            "instrument.measurement_factory.pyvisa.ResourceManager", return_value=manager
        ):
            with self.assertRaises(DeviceConnectionError) as raised:
                create_measurement_port(config, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)

        self.assertIs(raised.exception.category, ErrorCategory.CONNECTION)
        self.assertIsInstance(raised.exception.__cause__, errors.VisaIOError)
        self.assertTrue(manager.closed, "连接失败后仍必须释放已创建的 ResourceManager")

    def test_missing_visa_backend_is_reported_as_device_connection_error(self):
        """ResourceManager 自身创建失败也属于连接分类，不再是裸 pyvisa 异常。"""
        config = _hardware_config()
        with patch(
            "instrument.measurement_factory.pyvisa.ResourceManager",
            side_effect=OSError("VISA library not found"),
        ):
            with self.assertRaises(DeviceConnectionError) as raised:
                create_measurement_port(config, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)

        self.assertIs(raised.exception.category, ErrorCategory.CONNECTION)
        self.assertIsInstance(raised.exception.__cause__, OSError)

    def test_identity_query_failure_is_reported_as_protocol_error(self):
        """已打开的仪器查询失败属于命令层失败，不伪装成连不上。"""
        manager = _IdentityFailingManager()
        config = _hardware_config()
        with patch(
            "instrument.measurement_factory.pyvisa.ResourceManager", return_value=manager
        ):
            with self.assertRaises(ProtocolError) as raised:
                create_measurement_port(config, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)

        self.assertIs(raised.exception.category, ErrorCategory.PROTOCOL)
        self.assertIsInstance(raised.exception.__cause__, errors.VisaIOError)
        self.assertTrue(manager.closed, "装配失败后必须释放 ResourceManager")
        self.assertTrue(all(resource.closed for resource in manager.resources))

    def test_wrong_power_supply_model_is_reported_as_capability_error(self):
        manager = _WrongModelManager("PS")
        config = _hardware_config()
        with patch(
            "instrument.measurement_factory.pyvisa.ResourceManager", return_value=manager
        ):
            with self.assertRaises(DeviceCapabilityError) as raised:
                create_measurement_port(config, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)

        self.assertIs(raised.exception.category, ErrorCategory.CAPABILITY)
        self.assertIn("DP832A", str(raised.exception))
        self.assertTrue(manager.closed)

    def test_wrong_spectrum_model_is_rejected_before_any_bandwidth_write(self):
        manager = _WrongModelManager("SA")
        config = _hardware_config()
        with patch("instrument.measurement_factory.pyvisa.ResourceManager", return_value=manager):
            with self.assertRaises(DeviceCapabilityError):
                create_measurement_port(config, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)
        self.assertEqual(manager.resources[1].commands, [("query", "*IDN?")])
        self.assertEqual(manager.opened_addresses, ["SG", "SA"])
        self.assertTrue(all(resource.closed for resource in manager.resources))
        self.assertTrue(manager.closed)

    def test_bandwidth_setup_failure_closes_all_hardware_resources(self):
        manager = _FakeResourceManager()
        close_order = []
        failure = RuntimeError("simulated bandwidth setup failure")

        def fail_setup(_analyzer):
            for resource in manager.resources:
                def close(resource=resource):
                    close_order.append(resource.address)
                    resource.closed = True
                    if resource.address == "SA":
                        raise OSError("simulated close failure")
                resource.close = close
            raise failure

        config = _hardware_config()
        with patch("instrument.measurement_factory.pyvisa.ResourceManager", return_value=manager), patch(
            "instrument.measurement_factory.apply_spectrum_analyzer_bandwidth",
            side_effect=fail_setup,
        ):
            with self.assertRaises(RuntimeError) as raised:
                create_measurement_port(config, mode="hardware", recovery_scanner_factory=_unused_recovery_scanner_factory)
        self.assertIs(raised.exception, failure)
        self.assertEqual(close_order, ["PS", "SA", "SG"])
        self.assertFalse(any(kind == "write" for res in manager.resources for kind, _ in res.commands))
        self.assertTrue(all(resource.closed for resource in manager.resources))
        self.assertTrue(manager.closed)

    def test_simulation_bandwidth_setup_failure_closes_session(self):
        from instrument.simulation import CommandRecorder

        recorder = CommandRecorder()
        with patch(
            "instrument.measurement_factory.apply_spectrum_analyzer_bandwidth",
            side_effect=RuntimeError("simulated bandwidth setup failure"),
        ):
            with self.assertRaisesRegex(RuntimeError, "bandwidth setup failure"):
                create_measurement_port(mode="simulation", recorder=recorder)
        closed = [device for device, action, _value in recorder.commands if action == "close"]
        self.assertCountEqual(closed, ["signal_generator", "spectrum_analyzer", "power_supply"])


if __name__ == "__main__":
    unittest.main()
