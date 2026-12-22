"""S5 连接契约：登记 → 人工绑定/apply → 连接准入。

本模块只用临时设备表和假 VISA 资源验证三件事：

- 明确不支持的频谱仪/电源身份仍可登记并人工应用绑定，但连接阶段由既有
  guard 以精确异常类型和消息拒绝，拒绝前没有带宽命令/电源输出查询，
  已打开资源全部释放；
- 支持的 Ceyear 4082F 与 RIGOL DP832A/DP821A（无订单号）保持既有连接
  装配路径，信号源登记投影保持 ``undeclared/rule_undeclared``；
- 正常拒绝 helper 在 test-scoped guard-bypass 下必须被判定为失败，且外层
  负对照观察到该失败，避免测试自身失去捕获被移除 guard 的能力。

DP821A 通道/量程/保护、初始输出失败清理、频谱带宽失败恢复与连接失败清理
的既有覆盖继续由 ``tests.test_multi_supply_connection``、
``tests.test_measurement_factory`` 与 ``tests.test_spectrum_bandwidth``
承担；本文件不替换、不放宽这些用例。
"""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

from application.configuration_view_model import ConfigurationViewModel
from application.device_binding import ApplyDeviceSelectionRequest, POWER_SUPPLY_BINDINGS
from application.device_registration import DeviceRegistrationService
from application.dto.device_registration import DeviceRegistrationRequest
from application.errors import DeviceCapabilityError, ErrorCategory
from application.ports.device_discovery import SCAN_MODE_NETWORK
from domain.instruments.model_support import (
    ModelSupportReason,
    ModelSupportStatus,
    SUPPORTED_POWER_MODELS,
    project_model_support,
)
from domain.instruments.models import InstrumentEndpoint, InstrumentIdentity
from infrastructure.filesystem.paths import PathService
from infrastructure.persistence.device_registration import FileDeviceRegistration
from infrastructure.persistence.instrument_registry import InstrumentRegistry
from instrument import measurement_factory, power_supply_models
from instrument.measurement_factory import create_measurement_port
from tests.support.spectrum_bandwidth import BANDWIDTH_OPERATIONS, BandwidthState


SUPPORTED_SPECTRUM_IDN = "Ceyear,4082F,SPU0001,1.12.04"
UNSUPPORTED_SPECTRUM_IDN = "KEYSIGHT TECHNOLOGIES,N9020A,NSA0001,1.0"
SIGNAL_GENERATOR_IDN = "Rohde&Schwarz,SMW200A,105462,5.20.043.47"
SUPPORTED_POWER_DP832A_IDN = "RIGOL TECHNOLOGIES,DP832A,DP8B214901519,00.01.16"
SUPPORTED_POWER_DP821A_IDN = "RIGOL TECHNOLOGIES,DP821A,DP8E214900358,00.01.16"
UNSUPPORTED_POWER_IDN = "KEYSIGHT TECHNOLOGIES,E3631A,SN0001,1.0"

SIGNAL_ADDRESS = "TCPIP0::192.0.2.11::inst0::INSTR"
SPECTRUM_ADDRESS = "TCPIP0::192.0.2.12::inst0::INSTR"
POWER_ADDRESS = "TCPIP0::192.0.2.13::inst0::INSTR"


def _unused_recovery_scanner_factory():
    raise AssertionError("连接准入测试不应创建恢复扫描器")


@dataclass(frozen=True)
class _DeviceCase:
    name: str
    idn: str
    role: str
    ip: str
    port: int
    address: str
    expected_status: ModelSupportStatus
    expected_reason: ModelSupportReason


class _FakeResource:
    """只实现装配期需要的 SCPI 子集；所有 I/O 都按顺序记账。"""

    def __init__(self, address: str, idn: str) -> None:
        self.address = address
        self.idn = idn
        self.timeout = None
        self.closed = False
        self.commands: list[tuple[str, str]] = []
        self.bandwidth = BandwidthState()

    def write(self, command: str) -> None:
        self.commands.append(("write", command))
        self.bandwidth.write(command)

    def query(self, command: str) -> str:
        self.commands.append(("query", command))
        bandwidth = self.bandwidth.query(command)
        if bandwidth is not None:
            return bandwidth
        if command == "*IDN?":
            return self.idn
        if command.startswith("OUTP?"):
            return "OFF"
        if command.startswith((":OUTP:OVP:QUES? ", ":OUTP:OCP:QUES? ")):
            return "NO"
        if command.startswith((":OUTP:OVP? ", ":OUTP:OCP? ")):
            return "OFF"
        raise AssertionError(f"不期望的查询: {command}")

    def close(self) -> None:
        self.closed = True


class _FakeResourceManager:
    """按地址返回假资源；不创建任何真实 VISA 资源。"""

    def __init__(self, identities: dict[str, str]) -> None:
        self.identities = dict(identities)
        self.resources: list[_FakeResource] = []
        self.opened_addresses: list[str] = []
        self.closed = False

    def open_resource(self, address, *, open_timeout=None):
        self.opened_addresses.append(address)
        resource = _FakeResource(address, self.identities[address])
        self.resources.append(resource)
        return resource

    def list_resources(self):
        return tuple(self.identities)

    def close(self) -> None:
        self.closed = True


def _power_channels() -> dict:
    """同时落在 DP832A 与 DP821A 额定范围内的通道设置。"""
    return {
        "CH1": {
            "voltage": {"value": 2.8, "protection": 1.0, "protection_enabled": False},
            "current": {"value": 0.1, "protection": 0.0, "protection_enabled": False},
        },
        "CH2": {
            "voltage": {"value": 5.0, "protection": 6.0, "protection_enabled": False},
            "current": {"value": 2.0, "protection": 2.5, "protection_enabled": False},
        },
    }


def _base_authoring_document(power_supply_id: str) -> dict:
    return {
        "test_frequencies": [2.4],
        "signal_source": {
            "start_power": -10.0,
            "stop_power": 0.0,
            "step": 1.0,
            "power_reference": "dut_input",
        },
        "compression_point": {"type": "5dB"},
        "driver_mode": {"enabled": False},
        "attenuator": {"type": "30dB"},
        "dut_config": {"max_input_power": 30.0},
        "instruments": {
            "signal_generator": {"address": "placeholder-sg", "enabled": True},
            "spectrum_analyzer": {"address": "placeholder-sa", "enabled": True},
            "power_supplies": {
                power_supply_id: {
                    "label": power_supply_id,
                    "model": "",
                    "full_code": "",
                    "device_key": "",
                    "address": "placeholder-ps",
                    "enabled": True,
                    "channels": _power_channels(),
                }
            },
        },
        "power_supply_assignment": {
            "driver_amplifier": {
                "power_plan": {"power_sequence": [], "inter_channel_delay_s": 0.0}
            },
            "dut_amplifier": {
                "power_plan": {
                    "power_sequence": [
                        {"supply_id": power_supply_id, "channel": "CH1"},
                        {"supply_id": power_supply_id, "channel": "CH2"},
                    ],
                    "inter_channel_delay_s": 0.0,
                }
            },
        },
    }


class DeviceRegistrationConnectionContractTests(unittest.TestCase):
    def _register_apply_config(self, cases: tuple[_DeviceCase, ...]):
        """在隔离临时目录完成登记与人工绑定/apply，返回连接装配配置。"""
        with tempfile.TemporaryDirectory() as directory:
            paths = PathService(Path(directory))
            protected = (
                paths.config_file,
                paths.configuration_snapshots_dir / "named.json",
                paths.root / "runs" / "trial" / "config_snapshot.json",
            )
            for index, path in enumerate(protected):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(f'{{"sentinel": {index}}}\n'.encode("utf-8"))
            before = {path: path.read_bytes() for path in protected}

            service = DeviceRegistrationService(FileDeviceRegistration(paths))
            results = {}
            identities = {}
            for case in cases:
                identity = InstrumentIdentity.from_idn(case.idn)
                endpoint = InstrumentEndpoint(case.ip, idn_port=case.port)
                request = DeviceRegistrationRequest(
                    identity, case.idn, case.role, endpoint, SCAN_MODE_NETWORK
                )
                preview = service.preview(
                    identity=identity, raw_idn=case.idn, role=case.role
                )
                result = service.register(request)
                projection = project_model_support(
                    case.role, identity=identity, raw_idn=case.idn
                )
                expected = (case.expected_status, case.expected_reason)
                self.assertEqual(
                    (projection.status, projection.reason), expected, case.name
                )
                for label, value in (
                    ("preview", preview),
                    ("result", result),
                ):
                    self.assertEqual(
                        (value.model_support_status, value.model_support_reason),
                        expected,
                        f"{case.name} {label}",
                    )
                if case.role == "signal_generator":
                    self.assertIs(
                        result.model_support_status, ModelSupportStatus.UNDECLARED
                    )
                    self.assertIs(
                        result.model_support_reason, ModelSupportReason.RULE_UNDECLARED
                    )
                    self.assertIsNot(
                        result.model_support_status, ModelSupportStatus.SUPPORTED
                    )
                    self.assertIsNot(
                        result.model_support_status, ModelSupportStatus.UNSUPPORTED
                    )
                self.assertEqual(result.instrument.role, case.role)
                self.assertEqual(result.instrument.device_key, identity.device_key)
                self.assertTrue(result.instrument.label, case.name)
                results[case.name] = result
                identities[case.name] = identity

            # 登记只写隔离临时目录中的设备表；配置与运行快照字节前后一致。
            self.assertEqual(
                {path: path.read_bytes() for path in protected}, before
            )
            registry = InstrumentRegistry.load(paths.instruments_file)
            for case in cases:
                stored = registry.get_by_device_key(identities[case.name].device_key)
                self.assertIsNotNone(stored, case.name)
                self.assertEqual(stored.role, case.role)
                self.assertEqual(stored.label, results[case.name].instrument.label)

            power_case = next(case for case in cases if case.role == "power_supply")
            power_label = results[power_case.name].instrument.label
            selections = []
            for case in cases:
                instrument = results[case.name].instrument
                selections.append(
                    {
                        "role": instrument.role,
                        "address": case.address,
                        "vendor": instrument.vendor,
                        "model": instrument.model,
                        "label": instrument.label,
                        "supply_id": (
                            instrument.label
                            if instrument.role == "power_supply"
                            else None
                        ),
                        "full_code": instrument.full_code,
                        "device_key": instrument.device_key,
                        "ip": case.ip,
                        "port": case.port,
                        "known": True,
                        "simulated": False,
                    }
                )
            view = ConfigurationViewModel()
            view.load(_base_authoring_document(power_label))
            outcome = view.apply_device_selection(
                ApplyDeviceSelectionRequest.from_assignments(selections)
            )
            self.assertTrue(outcome.ok, outcome.messages())
            bindings = outcome.state.bindings_snapshot()
            config = view.state.draft.to_document()
            self.assertIn("device_bindings", config)
            self.assertIn(POWER_SUPPLY_BINDINGS, bindings)
            for case in cases:
                result = results[case.name].instrument
                if case.role == "power_supply":
                    entry = config["instruments"]["power_supplies"][result.label]
                    self.assertEqual(entry["address"], case.address)
                    self.assertEqual(entry["label"], result.label)
                    self.assertEqual(entry["model"], result.model)
                    self.assertEqual(entry["full_code"], result.full_code)
                    self.assertEqual(entry["device_key"], result.device_key)
                    self.assertEqual(set(entry["channels"]), {"CH1", "CH2"})
                    self.assertEqual(
                        entry["channels"]["CH2"]["voltage"]["protection"], 6.0
                    )
                    bound = bindings[POWER_SUPPLY_BINDINGS][result.label]
                    self.assertEqual(bound["visa_address"], case.address)
                    self.assertEqual(
                        config["device_bindings"][POWER_SUPPLY_BINDINGS][result.label][
                            "visa_address"
                        ],
                        case.address,
                    )
                    self.assertEqual(
                        config["device_bindings"][POWER_SUPPLY_BINDINGS][result.label][
                            "device_key"
                        ],
                        result.device_key,
                    )
                else:
                    entry = config["instruments"][case.role]
                    self.assertEqual(entry["address"], case.address)
                    self.assertEqual(entry["label"], result.label)
                    self.assertEqual(entry["full_code"], result.full_code)
                    self.assertEqual(entry["device_key"], result.device_key)
                    bound = bindings[case.role]
                    self.assertEqual(bound["visa_address"], case.address)
                    self.assertEqual(
                        config["device_bindings"][case.role]["visa_address"],
                        case.address,
                    )
                    self.assertEqual(
                        config["device_bindings"][case.role]["device_key"],
                        result.device_key,
                    )
            plan = config["power_supply_assignment"]["dut_amplifier"]["power_plan"]
            self.assertEqual(
                [step["supply_id"] for step in plan["power_sequence"]],
                [power_label, power_label],
            )
            self.assertEqual(
                {path: path.read_bytes() for path in protected}, before
            )
            return config, results

    def _assert_rejected(
        self,
        *,
        config: dict,
        manager: _FakeResourceManager,
        expected_message: str,
        expected_opened: list[str],
        expected_commands: list[tuple[str, list[tuple[str, str]]]],
        forbidden_operation_tokens: tuple[str, ...],
    ) -> None:
        port = None
        raised = None
        with patch(
            "instrument.measurement_factory.pyvisa.ResourceManager",
            return_value=manager,
        ):
            try:
                port = create_measurement_port(
                    config,
                    mode="hardware",
                    recovery_scanner_factory=_unused_recovery_scanner_factory,
                )
            except DeviceCapabilityError as error:
                raised = error
            except Exception as error:
                self.fail(
                    f"expected DeviceCapabilityError({expected_message!r}), "
                    f"got {type(error).__name__}: {error}"
                )
        if port is not None:
            self.assertEqual(port.close_all(close_rf=True), [])
            self.assertTrue(all(resource.closed for resource in manager.resources))
            self.assertTrue(manager.closed)
            self.fail(
                "expected DeviceCapabilityError rejection, but connection was "
                f"assembled into a measurement port: {expected_message}"
            )
        self.assertIsNotNone(raised)
        self.assertIs(type(raised), DeviceCapabilityError)
        self.assertEqual(str(raised), expected_message)
        self.assertIs(raised.category, ErrorCategory.CAPABILITY)
        self.assertEqual(manager.opened_addresses, expected_opened)
        self.assertEqual(
            [(resource.address, resource.commands) for resource in manager.resources],
            expected_commands,
        )
        all_operations = [
            (kind, command)
            for resource in manager.resources
            for kind, command in resource.commands
        ]
        self.assertFalse(
            any(kind == "write" for kind, _command in all_operations),
            "拒绝前不得发出任何写入命令",
        )
        for token in forbidden_operation_tokens:
            self.assertFalse(
                any(token in command for _kind, command in all_operations),
                f"拒绝前不得出现 {token} 操作",
            )
        self.assertTrue(all(resource.closed for resource in manager.resources))
        self.assertTrue(manager.closed)

    def _assert_unsupported_spectrum_identity_is_rejected(self) -> None:
        cases = (
            _DeviceCase(
                "power",
                SUPPORTED_POWER_DP832A_IDN,
                "power_supply",
                "192.0.2.13",
                5555,
                POWER_ADDRESS,
                ModelSupportStatus.SUPPORTED,
                ModelSupportReason.NONE,
            ),
            _DeviceCase(
                "signal",
                SIGNAL_GENERATOR_IDN,
                "signal_generator",
                "192.0.2.11",
                5025,
                SIGNAL_ADDRESS,
                ModelSupportStatus.UNDECLARED,
                ModelSupportReason.RULE_UNDECLARED,
            ),
            _DeviceCase(
                "spectrum",
                UNSUPPORTED_SPECTRUM_IDN,
                "spectrum_analyzer",
                "192.0.2.12",
                5025,
                SPECTRUM_ADDRESS,
                ModelSupportStatus.UNSUPPORTED,
                ModelSupportReason.KNOWN_RULE_REJECTION,
            ),
        )
        config, results = self._register_apply_config(cases)
        signal_address = config["instruments"]["signal_generator"]["address"]
        spectrum_address = config["instruments"]["spectrum_analyzer"]["address"]
        power_label = results["power"].instrument.label
        power_address = config["instruments"]["power_supplies"][power_label]["address"]
        manager = _FakeResourceManager(
            {
                signal_address: SIGNAL_GENERATOR_IDN,
                spectrum_address: UNSUPPORTED_SPECTRUM_IDN,
                power_address: SUPPORTED_POWER_DP832A_IDN,
            }
        )
        self._assert_rejected(
            config=config,
            manager=manager,
            expected_message=(
                "固定带宽仅支持 Ceyear 4082F；"
                f"频谱仪 *IDN? 返回 {UNSUPPORTED_SPECTRUM_IDN!r}"
            ),
            expected_opened=[signal_address, spectrum_address],
            expected_commands=[
                (signal_address, []),
                (spectrum_address, [("query", "*IDN?")]),
            ],
            forbidden_operation_tokens=("BAND", "OUTP"),
        )

    def _assert_unsupported_power_identity_is_rejected(self) -> None:
        cases = (
            _DeviceCase(
                "power",
                UNSUPPORTED_POWER_IDN,
                "power_supply",
                "192.0.2.13",
                5555,
                POWER_ADDRESS,
                ModelSupportStatus.UNSUPPORTED,
                ModelSupportReason.KNOWN_RULE_REJECTION,
            ),
            _DeviceCase(
                "signal",
                SIGNAL_GENERATOR_IDN,
                "signal_generator",
                "192.0.2.11",
                5025,
                SIGNAL_ADDRESS,
                ModelSupportStatus.UNDECLARED,
                ModelSupportReason.RULE_UNDECLARED,
            ),
            _DeviceCase(
                "spectrum",
                SUPPORTED_SPECTRUM_IDN,
                "spectrum_analyzer",
                "192.0.2.12",
                5025,
                SPECTRUM_ADDRESS,
                ModelSupportStatus.SUPPORTED,
                ModelSupportReason.NONE,
            ),
        )
        config, results = self._register_apply_config(cases)
        signal_address = config["instruments"]["signal_generator"]["address"]
        spectrum_address = config["instruments"]["spectrum_analyzer"]["address"]
        power_label = results["power"].instrument.label
        power_address = config["instruments"]["power_supplies"][power_label]["address"]
        manager = _FakeResourceManager(
            {
                signal_address: SIGNAL_GENERATOR_IDN,
                spectrum_address: SUPPORTED_SPECTRUM_IDN,
                power_address: UNSUPPORTED_POWER_IDN,
            }
        )
        self._assert_rejected(
            config=config,
            manager=manager,
            expected_message=(
                f"生产电源 {power_label} 不支持用于生产供电"
                f"（支持 RIGOL {' / '.join(SUPPORTED_POWER_MODELS)}）："
                f"{UNSUPPORTED_POWER_IDN}"
            ),
            expected_opened=[signal_address, spectrum_address, power_address],
            expected_commands=[
                (signal_address, []),
                (spectrum_address, [("query", "*IDN?")]),
                (power_address, [("query", "*IDN?")]),
            ],
            forbidden_operation_tokens=("BAND", "OUTP"),
        )

    def test_unsupported_spectrum_idn_is_rejected_before_bandwidth_write(self):
        self._assert_unsupported_spectrum_identity_is_rejected()

        original = measurement_factory.require_supported_spectrum_analyzer
        with patch(
            "instrument.measurement_factory.require_supported_spectrum_analyzer",
            new=lambda _identity: None,
        ):
            with self.assertRaises(AssertionError) as observed:
                self._assert_unsupported_spectrum_identity_is_rejected()
        self.assertIs(
            measurement_factory.require_supported_spectrum_analyzer, original
        )
        self.assertIn("connection was assembled", str(observed.exception))

    def test_unsupported_power_idn_is_rejected_before_output_query(self):
        self._assert_unsupported_power_identity_is_rejected()

        original = power_supply_models.is_supported_power_identity
        with patch(
            "instrument.power_supply_models.is_supported_power_identity",
            new=lambda _identity: True,
        ):
            with self.assertRaises(AssertionError) as observed:
                self._assert_unsupported_power_identity_is_rejected()
        self.assertIs(power_supply_models.is_supported_power_identity, original)
        self.assertIn("connection was assembled", str(observed.exception))

    def test_supported_registered_identities_preserve_connection_path(self):
        for power_model, power_idn, expected_label in (
            ("DP832A", SUPPORTED_POWER_DP832A_IDN, "DP8B1519"),
            ("DP821A", SUPPORTED_POWER_DP821A_IDN, "DP8E0358"),
        ):
            with self.subTest(power_model=power_model):
                cases = (
                    _DeviceCase(
                        "power",
                        power_idn,
                        "power_supply",
                        "192.0.2.13",
                        5555,
                        POWER_ADDRESS,
                        ModelSupportStatus.SUPPORTED,
                        ModelSupportReason.NONE,
                    ),
                    _DeviceCase(
                        "signal",
                        SIGNAL_GENERATOR_IDN,
                        "signal_generator",
                        "192.0.2.11",
                        5025,
                        SIGNAL_ADDRESS,
                        ModelSupportStatus.UNDECLARED,
                        ModelSupportReason.RULE_UNDECLARED,
                    ),
                    _DeviceCase(
                        "spectrum",
                        SUPPORTED_SPECTRUM_IDN,
                        "spectrum_analyzer",
                        "192.0.2.12",
                        5025,
                        SPECTRUM_ADDRESS,
                        ModelSupportStatus.SUPPORTED,
                        ModelSupportReason.NONE,
                    ),
                )
                config, results = self._register_apply_config(cases)
                self.assertEqual(results["power"].instrument.label, expected_label)
                signal_result = results["signal"]
                self.assertIs(
                    signal_result.model_support_status,
                    ModelSupportStatus.UNDECLARED,
                )
                self.assertIs(
                    signal_result.model_support_reason,
                    ModelSupportReason.RULE_UNDECLARED,
                )
                signal_address = config["instruments"]["signal_generator"]["address"]
                spectrum_address = config["instruments"]["spectrum_analyzer"]["address"]
                power_label = results["power"].instrument.label
                power_address = config["instruments"]["power_supplies"][power_label][
                    "address"
                ]
                manager = _FakeResourceManager(
                    {
                        signal_address: SIGNAL_GENERATOR_IDN,
                        spectrum_address: SUPPORTED_SPECTRUM_IDN,
                        power_address: power_idn,
                    }
                )
                with patch(
                    "instrument.measurement_factory.pyvisa.ResourceManager",
                    return_value=manager,
                ):
                    port = create_measurement_port(
                        config,
                        mode="hardware",
                        recovery_scanner_factory=_unused_recovery_scanner_factory,
                    )
                self.addCleanup(port.close_all, close_rf=True)
                self.assertEqual(port.session.state.value, "prepared")
                self.assertEqual(
                    manager.opened_addresses,
                    [signal_address, spectrum_address, power_address],
                )
                signal_resource, spectrum_resource, power_resource = manager.resources
                self.assertEqual(signal_resource.commands, [])
                self.assertEqual(
                    spectrum_resource.commands,
                    [("query", "*IDN?"), *BANDWIDTH_OPERATIONS],
                )
                self.assertEqual(
                    power_resource.commands,
                    [
                        ("query", "*IDN?"),
                        ("query", "OUTP? CH1"),
                        ("query", "OUTP? CH2"),
                    ],
                )
                self.assertFalse(
                    any(
                        kind == "write"
                        for resource in (signal_resource, power_resource)
                        for kind, _command in resource.commands
                    ),
                    "连接装配不应写入电源输出或 RF 状态",
                )
                self.assertEqual(port.close_all(close_rf=True), [])
                self.assertTrue(all(resource.closed for resource in manager.resources))
                self.assertTrue(manager.closed)


if __name__ == "__main__":
    unittest.main()
