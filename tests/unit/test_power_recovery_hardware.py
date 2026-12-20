"""使用离线 VISA 资源和注入假扫描器验证定向重连。"""

import ipaddress
import unittest
from dataclasses import replace
from unittest.mock import Mock

from pyvisa import constants, errors

from application.errors import (
    DeviceCapabilityError,
    DeviceConnectionError,
    PowerCommunicationError,
    ProtocolError,
)
from domain.instruments.models import InstrumentIdentity
from instrument.assembly_plan import HardwareAssemblyPlan, SignalPlan, SpectrumPlan, SupplyPlan
from instrument.drivers import ScpiPowerSupplyDriver, SignalGeneratorDriver
from instrument.measurement_factory import _ConfiguredPowerSupply
from instrument.power_control import PowerChannelStep, PowerGroupPlan
from instrument.power_recovery import PowerSupplyRecovery
from instrument.recovery_scanning import RecoveryScanDevice, RecoveryScanResult
from instrument.transport import MockScpiTransport, VisaScpiTransport
from instrument.transport.scpi_transport import ScpiTransportError, ScpiTransportTimeoutError


def _address(ip):
    return f"TCPIP0::{ip}::inst0::INSTR"


DRAIN, GATE = "DP8B1519", "DP8B0950"
OLD_IP, NEW_IP, GATE_IP = "192.168.7.25", "192.168.7.30", "192.168.7.26"
DRAIN_SERIAL, GATE_SERIAL = "DP8B214901519", "DP8B174700950"
ACTIVE = (f"{GATE}/CH2", f"{DRAIN}/CH1")


def _idn(serial):
    return f"RIGOL TECHNOLOGIES,DP832A,{serial},00.01.16"


class _Resource:
    def __init__(self, responses):
        self.responses = responses.copy()
        self.queries = []
        self.close_count = 0
        self.timeout = None

    def query(self, command):
        self.queries.append((command, self.timeout))
        response = self.responses[command]
        if isinstance(response, Exception):
            raise response
        return response

    def write(self, command):
        raise AssertionError(f"重连不应写入指令: {command}")

    def close(self):
        self.close_count += 1


class _Manager:
    def __init__(self, resources):
        self.resources = resources
        self.opens = []

    def open_resource(self, address, *, open_timeout):
        self.opens.append((address, open_timeout))
        if address not in self.resources:
            raise OSError("LAN 不可达")
        return self.resources[address]


class _Cancelled(Exception):
    pass


def _active_responses(channel, voltage, current):
    number = channel.removeprefix("CH")
    return {
        f"OUTP? {channel}": "ON\n",
        f":OUTP:OVP:QUES? {channel}": "NO",
        f":OUTP:OCP:QUES? {channel}": "NO",
        f":OUTP:OVP? {channel}": "ON",
        f":OUTP:OVP:VAL? {channel}": f"{voltage + 0.5}",
        f":OUTP:OCP? {channel}": "OFF",
        f":SOURce{number}:VOLTage?": f"{voltage}",
        f":SOURce{number}:CURRent?": f"{current}",
        f":MEASure:VOLTage? {channel}": f"{voltage}",
        f":MEASure:CURRent? {channel}": f"{current / 2}",
    }


class _FakeRecoveryScanner:
    """按 /24 生成地址并报告进度，不进行真实网络探测。"""

    def __init__(self, responses):
        self.responses = responses
        self.networks = []
        self.progress_events = []

    def scan(self, subnet, *, progress):
        self.networks.append(subnet)
        total = len(list(ipaddress.IPv4Network(subnet).hosts())) * 2
        progress(0, total)
        self.progress_events.append((0, total))
        devices = []
        for host in ipaddress.IPv4Network(subnet).hosts():
            ip = str(host)
            if ip in self.responses:
                identity = InstrumentIdentity.from_idn(self.responses[ip])
                devices.append(RecoveryScanDevice(ip, _address(ip), identity))
        progress(total, total)
        self.progress_events.append((total, total))
        return RecoveryScanResult(tuple(devices))


class TestDirectedRecovery(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.old = _Resource({})
        self.candidate = _Resource({"*IDN?": _idn(DRAIN_SERIAL), **_active_responses("CH1", 20, 1)})
        self.gate = _Resource({"*IDN?": _idn(GATE_SERIAL), **_active_responses("CH2", 2, 0.1)})
        self.manager = _Manager({_address(OLD_IP): self.candidate})
        plan = HardwareAssemblyPlan(
            signal=SignalPlan(_address("192.168.7.2"), None, None, None, None),
            spectrum=SpectrumPlan(_address("192.168.7.3")),
            supplies=(
                SupplyPlan(
                    DRAIN, _address(OLD_IP), DRAIN, DRAIN_SERIAL, DRAIN, ("CH1",),
                    protections={"CH1": (True, 20.5, False, None)},
                ),
                SupplyPlan(
                    GATE, _address(GATE_IP), GATE, GATE_SERIAL, GATE, ("CH2",),
                    protections={"CH2": (True, 2.5, False, None)},
                ),
            ),
            dut_power_plan=PowerGroupPlan((
                PowerChannelStep(ACTIVE[0], 2.0, 0.1),
                PowerChannelStep(ACTIVE[1], 20.0, 1.0),
            )),
            driver_power_plan=PowerGroupPlan(),
            channel_labels={},
            emergency_channels=(),
        )
        self.recovery = PowerSupplyRecovery(
            self.manager, plan, scanner_factory=Mock(side_effect=AssertionError("不应创建扫描器"))
        )
        self.power = _ConfiguredPowerSupply(
            {
                DRAIN: ScpiPowerSupplyDriver(VisaScpiTransport(self.old)),
                GATE: ScpiPowerSupplyDriver(VisaScpiTransport(self.gate)),
            },
            recovery=self.recovery,
        )
        self.power.connect()

    def _report(self, phase, message, done=0, total=0):
        self.events.append((phase, done, total))

    def _recover(self, *, verify_bias=True, check_cancelled=lambda: None):
        return self.power.recover_supply(
            DRAIN,
            report=self._report,
            check_cancelled=check_cancelled,
            verify_bias=verify_bias,
            active_channels=ACTIVE if verify_bias else None,
        )

    def _scanner(self, responses):
        scanner = _FakeRecoveryScanner(responses)
        factory = Mock(return_value=scanner)
        self.recovery.scanner_factory = factory
        return scanner, factory

    def test_original_address_keeps_output_on_and_verifies_all_active_channels(self):
        gate_transport = self.power.supplies[GATE].transport
        self.assertIsNone(self._recover())
        self.recovery.scanner_factory.assert_not_called()
        self.assertEqual(self.manager.opens, [(_address(OLD_IP), 800)])
        self.assertEqual(self.old.close_count, 1)
        self.assertIs(self.power.supplies[GATE].transport, gate_transport)
        self.assertIn((":MEASure:CURRent? CH2", 600), self.gate.queries)
        self.assertIn((":SOURce1:CURRent?", 600), self.candidate.queries)
        self.assertEqual([event[1:] for event in self.events if event[0] == "verifying"], [(0, 2), (1, 2), (2, 2)])
        self.assertTrue(self.power.read_output_enabled(ACTIVE[1]))
        self.power.close()
        self.assertEqual(self.candidate.close_count, 1)
        self.assertEqual(self.gate.close_count, 1)

    def test_address_change_uses_injected_scan_and_real_visa_to_adopt(self):
        self.manager.resources = {_address(NEW_IP): self.candidate}
        scanner, factory = self._scanner({NEW_IP: _idn(DRAIN_SERIAL)})
        self._recover(verify_bias=False)
        self.assertEqual([address for address, _ in self.manager.opens], [_address(OLD_IP), _address(NEW_IP)])
        self.assertEqual(scanner.networks, ["192.168.7.0/24"])
        self.assertEqual(scanner.progress_events, [(0, 508), (508, 508)])
        self.assertEqual(factory.call_count, 1)
        self.assertEqual(self.recovery.addresses[DRAIN], _address(NEW_IP))
        self.assertEqual(self.candidate.queries, [("*IDN?", 600)])
        self.assertEqual(self.gate.queries, [])
        self.assertIn("scanning", [phase for phase, _, _ in self.events])

    def test_scan_visits_each_distinct_frozen_subnet(self):
        self.recovery.other_addresses = (_address("192.168.8.2"), _address("192.168.8.3"))
        self.recovery.plans[DRAIN] = replace(self.recovery.plans[DRAIN], address=_address("192.168.8.30"))
        self.manager.resources = {_address("192.168.8.30"): self.candidate}
        scanner, factory = self._scanner({"192.168.8.30": _idn(DRAIN_SERIAL)})
        self._recover(verify_bias=False)
        self.assertEqual(scanner.networks, ["192.168.7.0/24", "192.168.8.0/24"])
        self.assertEqual(factory.call_count, 2)

    def test_dp821a_can_recover_at_new_ip_with_bias_verification(self):
        identity = _idn(DRAIN_SERIAL).replace("DP832A", "DP821A")
        self.power.supplies[DRAIN].model = "DP821A"
        self.candidate.responses["*IDN?"] = identity
        self.candidate.responses[":MEASure:VOLTage? CH1"] = "20.060"
        self.manager.resources = {_address(NEW_IP): self.candidate}
        self._scanner({NEW_IP: identity})
        self._recover()
        self.assertEqual(self.recovery.addresses[DRAIN], _address(NEW_IP))
        self.assertIn((":MEASure:VOLTage? CH1", 600), self.candidate.queries)
        self.assertEqual(self.old.close_count, 1)

    def test_dp821a_reconnect_rejects_dp832a_even_with_same_serial(self):
        self.power.supplies[DRAIN].model = "DP821A"
        self._scanner({})
        with self.assertRaisesRegex(DeviceCapabilityError, "期望 RIGOL DP821A"):
            self._recover(verify_bias=False)
        self.assertIs(self.power.supplies[DRAIN].transport.resource, self.old)

    def test_scan_cannot_authorize_an_incorrect_visa_identity(self):
        self.manager.resources = {_address(NEW_IP): self.candidate}
        self.candidate.responses["*IDN?"] = _idn(GATE_SERIAL)
        self._scanner({NEW_IP: _idn(DRAIN_SERIAL)})
        with self.assertRaises(DeviceCapabilityError):
            self._recover(verify_bias=False)
        self.assertEqual(self.candidate.close_count, 1)
        self.assertEqual(self.old.close_count, 0)

    def test_vendor_and_model_do_not_match_by_substring(self):
        for identity in (
            f"NOT RIGOL TECHNOLOGIES,DP832A,{DRAIN_SERIAL},FW",
            f"RIGOL TECHNOLOGIES,DP832AX,{DRAIN_SERIAL},FW",
            f"RIGOL TECHNOLOGIES,DP832A,NOT{DRAIN_SERIAL},FW",
        ):
            with self.subTest(identity=identity):
                self.candidate.responses["*IDN?"] = identity
                self._scanner({})
                with self.assertRaisesRegex(DeviceCapabilityError, "身份不匹配"):
                    self._recover(verify_bias=False)
        self.assertEqual(self.old.close_count, 0)

    def test_scan_rejects_same_serial_at_multiple_addresses(self):
        self.manager.resources = {}
        self._scanner({
            NEW_IP: _idn(DRAIN_SERIAL),
            "192.168.7.31": _idn(DRAIN_SERIAL),
        })
        with self.assertRaisesRegex(DeviceCapabilityError, "多个 IP"):
            self._recover(verify_bias=False)
        self.assertEqual([address for address, _ in self.manager.opens], [_address(OLD_IP)])

    def test_scan_excludes_in_use_signal_spectrum_and_other_supply_addresses(self):
        self.manager.resources = {}
        scanner, _ = self._scanner({
            NEW_IP: _idn(DRAIN_SERIAL),
            "192.168.7.26": _idn(DRAIN_SERIAL),
            "192.168.7.2": _idn(DRAIN_SERIAL),
            "192.168.7.3": _idn(DRAIN_SERIAL),
        })
        with self.assertRaisesRegex(DeviceConnectionError, "无法恢复"):
            self._recover(verify_bias=False)
        self.assertEqual(self.recovery.addresses[DRAIN], _address(OLD_IP))

    def test_scan_failure_preserves_original_route(self):
        self.manager.resources = {}
        scanner = Mock()
        scanner.scan.side_effect = OSError("扫描不可用")
        self.recovery.scanner_factory = Mock(return_value=scanner)
        with self.assertRaisesRegex(OSError, "扫描不可用"):
            self._recover(verify_bias=False)
        self.assertEqual(self.old.close_count, 0)
        self.assertEqual(self.recovery.addresses[DRAIN], _address(OLD_IP))

    def test_missing_active_channel_list_fails_before_open(self):
        with self.assertRaisesRegex(DeviceCapabilityError, "明确提供"):
            self.power.recover_supply(
                DRAIN, report=self._report, check_cancelled=lambda: None, verify_bias=True
            )
        self.assertEqual(self.manager.opens, [])

    def test_bias_verification_after_spectrum_reconnect_reports_the_disconnected_supply(self):
        self.old.responses["*IDN?"] = ConnectionResetError("连接断开")
        with self.assertRaises(PowerCommunicationError) as captured:
            self.power.verify_active_bias(ACTIVE, check_cancelled=lambda: None)
        self.assertEqual(captured.exception.channel, ACTIVE[1])
        self.assertIn((":MEASure:CURRent? CH2", 600), self.gate.queries)
        self.assertEqual(self.manager.opens, [])
        self._recover()
        self.power.verify_active_bias(ACTIVE, check_cancelled=lambda: None)

    def test_bias_rejects_invalid_readback_even_on_unrouted_healthy_supply(self):
        for command, response, error, message in (
            ("OUTP? CH2", "OFF", DeviceCapabilityError, "偏置输出已关闭"),
            (":OUTP:OCP:QUES? CH2", "YES", DeviceCapabilityError, "OCP 保护已触发"),
            (":OUTP:OVP:QUES? CH2", "OFF", ProtocolError, "告警状态无法识别"),
            (":OUTP:OCP? CH2", "", ProtocolError, "启用状态 无法识别"),
            (":OUTP:OVP? CH2", "OFF", DeviceCapabilityError, "启用状态与冻结配置不一致"),
            (":OUTP:OVP:VAL? CH2", "3.0", DeviceCapabilityError, "OVP 阈值"),
            (":MEASure:VOLTage? CH2", "1E999", ProtocolError, "返回无效值"),
            (":MEASure:VOLTage? CH2", "NaN", ProtocolError, "无法解析"),
            (":MEASure:VOLTage? CH2", "0_2", ProtocolError, "无法解析"),
            (":MEASure:VOLTage? CH2", "1.80", DeviceCapabilityError, "实测电压"),
            (":SOURce2:CURRent?", "0.11", DeviceCapabilityError, "限流设定"),
            (":MEASure:CURRent? CH2", "0.12", DeviceCapabilityError, "实测电流"),
        ):
            with self.subTest(command=command, response=response):
                original = self.gate.responses[command]
                self.gate.responses[command] = response
                try:
                    with self.assertRaisesRegex(error, message):
                        self._recover()
                finally:
                    self.gate.responses[command] = original
        self.assertEqual(self.candidate.close_count, 12)
        self.assertEqual(self.old.close_count, 0)
        self.assertIs(self.power.supplies[DRAIN].transport.resource, self.old)

    def test_unconfigured_protection_never_authorizes_resuming(self):
        self.recovery.plans[GATE] = replace(self.recovery.plans[GATE], protections={})
        with self.assertRaisesRegex(DeviceCapabilityError, "冻结配置未明确 OVP 启用状态"):
            self._recover()
        self.assertEqual(self.old.close_count, 0)
        self.assertEqual(self.candidate.close_count, 1)

    def test_stop_during_final_report_preserves_route_and_closes_candidate(self):
        def check_cancelled():
            if ("verifying", 1, 1) in self.events:
                raise _Cancelled()

        with self.assertRaises(_Cancelled):
            self._recover(verify_bias=False, check_cancelled=check_cancelled)
        self.assertEqual(self.candidate.close_count, 1)
        self.assertEqual(self.old.close_count, 0)

    def test_stop_during_failed_visa_query_takes_priority_over_io_error(self):
        self.candidate.responses["*IDN?"] = ConnectionResetError("连接已断开")

        def check_cancelled():
            if self.candidate.queries:
                raise _Cancelled()

        with self.assertRaises(_Cancelled):
            self._recover(verify_bias=False, check_cancelled=check_cancelled)
        self.recovery.scanner_factory.assert_not_called()
        self.assertEqual(self.candidate.close_count, 1)
        self.assertEqual(self.old.close_count, 0)

    def test_recorder_transport_error_during_recovery_does_not_retry_or_scan(self):
        recorder_error = ScpiTransportTimeoutError(
            "recorder timeout", operation="query", command="*IDN?"
        )

        def recorder(operation, command, *rest):
            if operation == "query" and command == "*IDN?":
                raise recorder_error

        self.recovery.recorder = recorder
        self.recovery.scanner_factory = Mock(side_effect=AssertionError("不应创建扫描器"))
        with self.assertRaises(ScpiTransportTimeoutError) as raised:
            self._recover(verify_bias=False)
        self.assertIs(raised.exception, recorder_error)
        self.assertEqual(self.manager.opens, [(_address(OLD_IP), 800)])
        self.recovery.scanner_factory.assert_not_called()
        self.assertEqual(self.candidate.close_count, 1)
        self.assertEqual(self.old.close_count, 0)
        self.assertIs(self.power.supplies[DRAIN].transport.resource, self.old)

    def test_stop_during_scan_never_opens_candidate_visa(self):
        self.manager.resources = {_address(NEW_IP): self.candidate}
        scanner, _ = self._scanner({NEW_IP: _idn(DRAIN_SERIAL)})

        def check_cancelled():
            if ("scanning", 0, 508) in self.events:
                raise _Cancelled()

        with self.assertRaises(_Cancelled):
            self._recover(check_cancelled=check_cancelled)
        self.assertEqual(scanner.networks, ["192.168.7.0/24"])
        self.assertEqual([address for address, _ in self.manager.opens], [_address(OLD_IP)])


class TestRecoveryDriverBoundaries(unittest.TestCase):
    def test_power_io_wraps_only_actual_transfer_failures(self):
        token = ACTIVE[1]
        timeout = ScpiTransportTimeoutError("查询超时", operation="query")
        visa = ScpiTransportError(
            "断连", operation="write", original_error=errors.VisaIOError(constants.StatusCode.error_connection_lost)
        )
        state = ScpiTransportError("已关闭", operation="transport", original_error=OSError())
        malformed = ScpiTransportError("格式错误", operation="query", original_error=ValueError())

        def failing_action(*args, timeout_s):
            raise failure

        for failure in (timeout, visa, state, malformed, ValueError("状态无效")):
            with self.subTest(failure=failure):
                expected = PowerCommunicationError if failure in (timeout, visa) else type(failure)
                with self.assertRaises(expected) as raised:
                    _ConfiguredPowerSupply._power_io(token, failing_action, timeout_s=1)
                if expected is PowerCommunicationError:
                    self.assertIs(raised.exception.__cause__, failure)
                    self.assertEqual(raised.exception.channel, token)
                    self.assertEqual(raised.exception.supply_id, DRAIN)
                else:
                    self.assertIs(raised.exception, failure)

    def test_rf_query_ignores_cached_state_and_parses_only_known_responses(self):
        for response, expected in ((" ON\n", True), ("1", True), ("oFf", False), ("0", False)):
            transport = MockScpiTransport({"OUTP:STAT?": response})
            signal = SignalGeneratorDriver(transport)
            signal.connect()
            signal.rf_enabled = not expected
            self.assertIs(signal.read_rf_enabled(timeout_s=0.4), expected)
            self.assertEqual(transport.timeout_s, 0.4)
            self.assertEqual(transport.writes, [])
        for response in ("", "off now", "2", "NO", "0,1"):
            transport = MockScpiTransport({"OUTP:STAT?": response})
            signal = SignalGeneratorDriver(transport)
            signal.connect()
            with self.assertRaisesRegex(ProtocolError, "RF 输出状态无法识别"):
                signal.read_rf_enabled()
