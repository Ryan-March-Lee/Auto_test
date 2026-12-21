"""S1 型号准入领域契约冻结与连接消费者回归。

表驱动矩阵固定四个状态/原因组合、三类角色与两类输入语义：

- ``supported/none``：Ceyear 4082F（原始 *IDN? 前两段）、RIGOL DP832A/DP821A 且无订单号；
- ``unsupported/known_rule_rejection``：前两段齐全或结构化厂商/型号齐全但不在准入集合；
- ``undeclared/rule_undeclared``：信号源没有型号准入规则，但结构化身份字段充分；
- ``undeclared/identity_insufficient``：缺规则所需字段，不能冒充明确拒绝。

测试中的 ``_legacy_*`` 是 S1 前连接 guard 的等价快照，仅作失败对照，
不是生产旁路。连接消费者继续抛出原有异常类型与精确文本，拒绝前不产生
额外 I/O，并释放已打开的资源。
"""

from __future__ import annotations

import unittest
from unittest.mock import patch

from application.errors import DeviceCapabilityError, ProtocolError
from domain.instruments.model_support import (
    ModelSupport,
    ModelSupportReason,
    ModelSupportStatus,
    power_supply_model_support,
    project_model_support,
    signal_generator_model_support,
    spectrum_analyzer_model_support,
)
from domain.instruments.models import InstrumentIdentity
from instrument.assembly_plan import (
    HardwareAssemblyPlan,
    SignalPlan,
    SpectrumPlan,
    SupplyPlan,
)
from instrument.measurement_factory import create_measurement_port
from instrument.power_control import PowerGroupPlan
from instrument.power_supply_models import (
    DP821A,
    DP832A,
    SUPPORTED_MODELS,
    is_supported_power_identity,
    parse_power_identity,
    power_output_check_channels,
)
from instrument.spectrum_bandwidth import require_supported_spectrum_analyzer


SPECTRUM_IDENTITY = "Ceyear Technologies,4082F,TEST,1.12.04"
POWER_IDENTITY = "RIGOL TECHNOLOGIES,DP832A,DP8B214901519,00.01.16"
POWER_LABEL = "生产电源 DP8B1519"


def _identity(vendor: str, model: str, order_no: str | None = None) -> InstrumentIdentity:
    return InstrumentIdentity(
        vendor=vendor,
        model=model,
        full_code="DP8B214901519",
        raw_idn=f"{vendor},{model},DP8B214901519,1.0",
        order_no=order_no,
    )


def _legacy_spectrum_accepts(raw_idn: str) -> bool:
    fields = [field.strip().casefold() for field in raw_idn.split(",")]
    return (
        len(fields) >= 2
        and fields[0] in {"ceyear", "ceyear technologies"}
        and fields[1] == "4082f"
    )


def _legacy_power_accepts(identity: InstrumentIdentity) -> bool:
    return (
        identity.vendor.casefold() in {"rigol technologies", "rigol"}
        and identity.model in ("DP832A", "DP821A")
        and identity.order_no is None
    )


SPECTRUM_CASES = (
    # 原始 *IDN? 大小写、字段首尾空白与前两段语义。
    ("Ceyear Technologies,4082F,TEST,1.12.04", "supported", "none"),
    ("Ceyear,4082F,TEST,1.12.04", "supported", "none"),
    ("  CEYEAR  ,  4082f  ,TEST,1.12.04", "supported", "none"),
    ("Ceyear,4082F", "supported", "none"),
    ("Ceyear,4082F,,", "supported", "none"),
    ("Ceyear Technologies,4082f,SERIAL", "supported", "none"),
    # 前两段完整但明确拒绝。
    ("Keysight,N9020A,SERIAL,1", "unsupported", "known_rule_rejection"),
    ("Ceyear,4081,SERIAL,1", "unsupported", "known_rule_rejection"),
    ("Ceyear  Technologies,4082F,SERIAL,1", "unsupported", "known_rule_rejection"),
    ("Ceyear,4082 F,SERIAL,1", "unsupported", "known_rule_rejection"),
    # 缺前两段有效字段 -> 身份信息不足，不冒充明确拒绝。
    ("", "undeclared", "identity_insufficient"),
    ("   ", "undeclared", "identity_insufficient"),
    ("Ceyear", "undeclared", "identity_insufficient"),
    ("Ceyear,", "undeclared", "identity_insufficient"),
    (",4082F,SERIAL", "undeclared", "identity_insufficient"),
    (" ,4082F,SERIAL", "undeclared", "identity_insufficient"),
    ("Ceyear, ,SERIAL", "undeclared", "identity_insufficient"),
    ("Keysight,", "undeclared", "identity_insufficient"),
)

POWER_CASES = (
    # 结构化身份：仅有合法厂商、DP832A/DP821A 且 order_no is None 通过。
    (_identity("RIGOL TECHNOLOGIES", "DP832A"), "supported", "none"),
    (_identity("RIGOL TECHNOLOGIES", "DP821A"), "supported", "none"),
    (_identity("rigol", "DP832A"), "supported", "none"),
    (_identity("Rigol Technologies", "DP821A"), "supported", "none"),
    # 厂商/型号/订单号明确不满足准入规则。
    (_identity("KEYSIGHT TECHNOLOGIES", "DP832A"), "unsupported", "known_rule_rejection"),
    (_identity("RIGOL", "DP832AX"), "unsupported", "known_rule_rejection"),
    (_identity("RIGOL", "DP832A", "ORDER-1"), "unsupported", "known_rule_rejection"),
    (_identity("RIGOL", "DP821A", ""), "unsupported", "known_rule_rejection"),
    (_identity("RIGOL", "dp832a"), "unsupported", "known_rule_rejection"),
    (_identity(" RIGOL", "DP832A"), "unsupported", "known_rule_rejection"),
    (_identity("RIGOL", "DP832A "), "unsupported", "known_rule_rejection"),
    # 缺厂商或型号字段 -> 身份信息不足，不是明确拒绝。
    (_identity("", "DP832A"), "undeclared", "identity_insufficient"),
    (_identity("   ", "DP832A"), "undeclared", "identity_insufficient"),
    (_identity("RIGOL", ""), "undeclared", "identity_insufficient"),
    (_identity("RIGOL", "   "), "undeclared", "identity_insufficient"),
    (_identity("", ""), "undeclared", "identity_insufficient"),
)


class ModelSupportContractTests(unittest.TestCase):
    def test_status_and_reason_values_are_frozen(self):
        self.assertEqual(
            {status.value for status in ModelSupportStatus},
            {"supported", "unsupported", "undeclared"},
        )
        self.assertEqual(
            {reason.value for reason in ModelSupportReason},
            {"none", "known_rule_rejection", "rule_undeclared", "identity_insufficient"},
        )

    def test_only_four_status_reason_pairs_are_legal(self):
        legal = {
            (ModelSupportStatus.SUPPORTED, ModelSupportReason.NONE),
            (ModelSupportStatus.UNSUPPORTED, ModelSupportReason.KNOWN_RULE_REJECTION),
            (ModelSupportStatus.UNDECLARED, ModelSupportReason.RULE_UNDECLARED),
            (ModelSupportStatus.UNDECLARED, ModelSupportReason.IDENTITY_INSUFFICIENT),
        }
        for status in ModelSupportStatus:
            for reason in ModelSupportReason:
                with self.subTest(status=status.value, reason=reason.value):
                    if (status, reason) in legal:
                        support = ModelSupport(status, reason)
                        self.assertIs(support.status, status)
                        self.assertIs(support.reason, reason)
                        self.assertEqual(
                            support.is_supported,
                            status is ModelSupportStatus.SUPPORTED,
                        )
                    else:
                        with self.assertRaises(ValueError):
                            ModelSupport(status, reason)

    def test_unified_projection_matrix_freezes_four_pairs_and_three_roles(self):
        cases = (
            (
                "spectrum supported",
                "spectrum_analyzer",
                None,
                "Ceyear,4082F",
                "supported",
                "none",
            ),
            (
                "power supported",
                "power_supply",
                _identity("RIGOL TECHNOLOGIES", "DP832A"),
                None,
                "supported",
                "none",
            ),
            (
                "spectrum rejected",
                "spectrum_analyzer",
                None,
                "Keysight,N9020A,TEST,1",
                "unsupported",
                "known_rule_rejection",
            ),
            (
                "power rejected",
                "power_supply",
                _identity("RIGOL", "DP821A", "ORDER-1"),
                None,
                "unsupported",
                "known_rule_rejection",
            ),
            (
                "signal undeclared",
                "signal_generator",
                _identity("SIGLENT", "SDG2122X"),
                None,
                "undeclared",
                "rule_undeclared",
            ),
            (
                "spectrum insufficient",
                "spectrum_analyzer",
                None,
                "Ceyear,",
                "undeclared",
                "identity_insufficient",
            ),
            (
                "power insufficient",
                "power_supply",
                _identity("RIGOL", ""),
                None,
                "undeclared",
                "identity_insufficient",
            ),
            (
                "signal insufficient",
                "signal_generator",
                None,
                None,
                "undeclared",
                "identity_insufficient",
            ),
        )
        for name, role, identity, raw_idn, status, reason in cases:
            with self.subTest(case=name):
                support = project_model_support(
                    role, identity=identity, raw_idn=raw_idn
                )
                self.assertEqual(support.status.value, status)
                self.assertEqual(support.reason.value, reason)
                self.assertIs(support.status, ModelSupportStatus(status))
                self.assertIs(support.reason, ModelSupportReason(reason))

    def test_projection_reads_only_the_role_specific_input(self):
        supported_power = _identity("RIGOL TECHNOLOGIES", "DP832A")
        self.assertIs(
            project_model_support(
                "power_supply",
                identity=supported_power,
                raw_idn="Keysight,N9020A,TEST,1",
            ).status,
            ModelSupportStatus.SUPPORTED,
        )
        self.assertIs(
            project_model_support(
                "spectrum_analyzer",
                identity=supported_power,
                raw_idn="Keysight,N9020A,TEST,1",
            ).status,
            ModelSupportStatus.UNSUPPORTED,
        )
        self.assertEqual(
            project_model_support(
                "signal_generator",
                identity=_identity("SIGLENT", "SDG2122X"),
                raw_idn="Keysight,N9020A,TEST,1",
            ),
            signal_generator_model_support(_identity("SIGLENT", "SDG2122X")),
        )
        self.assertIs(
            project_model_support("spectrum_analyzer", identity=supported_power).reason,
            ModelSupportReason.IDENTITY_INSUFFICIENT,
        )
        self.assertIs(
            project_model_support(
                "power_supply", raw_idn="Ceyear,4082F,TEST,1"
            ).reason,
            ModelSupportReason.IDENTITY_INSUFFICIENT,
        )

    def test_unknown_role_is_rejected_without_guessing(self):
        for role in ("", "amplifier", "POWER_SUPPLY", None):
            with self.subTest(role=role), self.assertRaises(ValueError):
                project_model_support(role)


class SpectrumModelSupportTests(unittest.TestCase):
    def test_spectrum_matrix_follows_raw_idn_first_two_fields(self):
        for raw_idn, status, reason in SPECTRUM_CASES:
            with self.subTest(raw_idn=raw_idn):
                support = spectrum_analyzer_model_support(raw_idn)
                self.assertEqual(support.status.value, status)
                self.assertEqual(support.reason.value, reason)
                self.assertEqual(support.is_supported, _legacy_spectrum_accepts(raw_idn))

    def test_missing_first_two_fields_are_insufficient_not_known_rejection(self):
        for raw_idn in ("", "Ceyear", "Ceyear,", "Keysight,", ",4082F", " ,4082F,TEST"):
            with self.subTest(raw_idn=raw_idn):
                support = spectrum_analyzer_model_support(raw_idn)
                self.assertIs(support.status, ModelSupportStatus.UNDECLARED)
                self.assertIs(
                    support.reason, ModelSupportReason.IDENTITY_INSUFFICIENT
                )
                self.assertIsNot(
                    support.reason, ModelSupportReason.KNOWN_RULE_REJECTION
                )
        rejected = spectrum_analyzer_model_support("Keysight,N9020A")
        self.assertIs(rejected.status, ModelSupportStatus.UNSUPPORTED)
        self.assertIs(rejected.reason, ModelSupportReason.KNOWN_RULE_REJECTION)

    def test_internal_whitespace_is_not_collapsed(self):
        support = spectrum_analyzer_model_support(
            "Ceyear  Technologies,4082F,SERIAL,1"
        )
        self.assertIs(support.status, ModelSupportStatus.UNSUPPORTED)
        self.assertIs(support.reason, ModelSupportReason.KNOWN_RULE_REJECTION)
        self.assertFalse(support.is_supported)

    def test_none_raw_idn_is_identity_insufficient(self):
        support = spectrum_analyzer_model_support(None)
        self.assertIs(support.status, ModelSupportStatus.UNDECLARED)
        self.assertIs(support.reason, ModelSupportReason.IDENTITY_INSUFFICIENT)

    def test_two_segment_supported_response_is_not_registration_eligibility(self):
        raw_idn = "Ceyear,4082F"
        support = spectrum_analyzer_model_support(raw_idn)
        self.assertIs(support.status, ModelSupportStatus.SUPPORTED)
        self.assertIs(support.reason, ModelSupportReason.NONE)
        self.assertIsNone(require_supported_spectrum_analyzer(raw_idn))
        with self.assertRaises(ValueError):
            InstrumentIdentity.from_idn(raw_idn)


class PowerSupplyModelSupportTests(unittest.TestCase):
    def test_power_matrix_follows_structured_identity_and_order_number(self):
        for identity, status, reason in POWER_CASES:
            with self.subTest(vendor=identity.vendor, model=identity.model, order=identity.order_no):
                support = power_supply_model_support(identity)
                self.assertEqual(support.status.value, status)
                self.assertEqual(support.reason.value, reason)
                self.assertEqual(support.is_supported, _legacy_power_accepts(identity))
                self.assertIs(is_supported_power_identity(identity), support.is_supported)

    def test_from_idn_parses_vendor_model_and_order_number_before_rule(self):
        cases = (
            (
                "RIGOL TECHNOLOGIES,DP832A,DP8B214901519,00.01.16",
                None,
                "DP832A",
                "supported",
                "none",
            ),
            (
                "RIGOL TECHNOLOGIES,DP821A,DP8E214900358,00.01.16",
                None,
                "DP821A",
                "supported",
                "none",
            ),
            (
                "rigol,dp832a,DP8B214901519,1.0",
                None,
                "DP832A",
                "supported",
                "none",
            ),
            (
                "RIGOL TECHNOLOGIES,DP832A,ORD123/DP8B214901519,1.0",
                "ORD123",
                "DP832A",
                "unsupported",
                "known_rule_rejection",
            ),
            (
                "RIGOL TECHNOLOGIES,,DP8B214901519,1.0",
                None,
                "",
                "undeclared",
                "identity_insufficient",
            ),
            (
                "KEYSIGHT TECHNOLOGIES,DP832A,DP8B214901519,1.0",
                None,
                "DP832A",
                "unsupported",
                "known_rule_rejection",
            ),
            (
                "RIGOL TECHNOLOGIES,DP832AX,DP8B214901519,1.0",
                None,
                "DP832AX",
                "unsupported",
                "known_rule_rejection",
            ),
        )
        for raw_idn, order_no, model, status, reason in cases:
            with self.subTest(raw_idn=raw_idn):
                identity = InstrumentIdentity.from_idn(raw_idn)
                self.assertEqual(identity.order_no, order_no)
                self.assertEqual(identity.model, model)
                support = power_supply_model_support(identity)
                self.assertEqual(support.status.value, status)
                self.assertEqual(support.reason.value, reason)
                self.assertIs(is_supported_power_identity(identity), support.is_supported)

    def test_empty_model_is_identity_insufficient_not_known_rejection(self):
        support = power_supply_model_support(_identity("RIGOL", ""))
        self.assertIs(support.status, ModelSupportStatus.UNDECLARED)
        self.assertIs(support.reason, ModelSupportReason.IDENTITY_INSUFFICIENT)
        self.assertIs(
            power_supply_model_support(None).reason,
            ModelSupportReason.IDENTITY_INSUFFICIENT,
        )

    def test_supported_models_api_and_dp821a_specs_are_preserved(self):
        self.assertEqual(SUPPORTED_MODELS, ("DP832A", "DP821A"))
        self.assertEqual((DP832A, DP821A), ("DP832A", "DP821A"))


def _supply_plan(
    *, label: str = "DP8B1519", model: str = "DP832A", channels: tuple[str, ...] = ("CH1",)
) -> SupplyPlan:
    return SupplyPlan(
        supply_id=label,
        address="PS",
        label=label,
        full_code="DP8B214901519",
        identity_text=f"{model}（{label}）",
        declared_channels=channels,
        model=model,
    )


def _hardware_plan(supply: SupplyPlan) -> HardwareAssemblyPlan:
    return HardwareAssemblyPlan(
        signal=SignalPlan("SG", None, None, None, None),
        spectrum=SpectrumPlan("SA"),
        supplies=(supply,),
        dut_power_plan=PowerGroupPlan.from_channels(()),
        driver_power_plan=PowerGroupPlan.from_channels(()),
        channel_labels={},
        emergency_channels=(),
    )


def _unused_recovery_scanner_factory():
    raise AssertionError("非恢复测试不应创建扫描器")


def _hardware_config() -> dict:
    return {
        "instruments": {
            "signal_generator": {"address": "SG", "enabled": True},
            "spectrum_analyzer": {"address": "SA", "enabled": True},
            "power_supplies": {
                "PS1": {
                    "address": "PS",
                    "enabled": True,
                    "channels": {
                        "CH1": {
                            "role": "gate",
                            "voltage": {"value": 2.8},
                            "current": {"value": 0.1},
                        },
                        "CH2": {
                            "role": "drain",
                            "voltage": {"value": 28.0},
                            "current": {"value": 2.0},
                        },
                    },
                }
            },
        },
        "power_supply_assignment": {
            "dut_amplifier": {
                "power_plan": {
                    "power_sequence": [
                        {"supply_id": "PS1", "channel": "CH1"},
                        {"supply_id": "PS1", "channel": "CH2"},
                    ],
                    "inter_channel_delay_s": 0.0,
                }
            }
        },
    }


class ConnectionConsumerContractTests(unittest.TestCase):
    def test_spectrum_guard_accepts_rule_supported_and_keeps_exact_rejection(self):
        for raw_idn, _status, _reason in SPECTRUM_CASES:
            with self.subTest(raw_idn=raw_idn):
                support = spectrum_analyzer_model_support(raw_idn)
                expected_message = (
                    f"固定带宽仅支持 Ceyear 4082F；频谱仪 *IDN? 返回 {raw_idn!r}"
                )
                if support.is_supported:
                    self.assertIsNone(require_supported_spectrum_analyzer(raw_idn))
                else:
                    with self.assertRaises(DeviceCapabilityError) as raised:
                        require_supported_spectrum_analyzer(raw_idn)
                    self.assertEqual(str(raised.exception), expected_message)

    def test_power_guard_keeps_parse_order_and_exact_messages(self):
        supply = _supply_plan()
        plan = _hardware_plan(supply)
        rejected_cases = (
            "KEYSIGHT TECHNOLOGIES,E3631A,0,1.0",
            "RIGOL TECHNOLOGIES,DP832A,ORD123/DP8B214901519,1.0",
            "RIGOL TECHNOLOGIES,,DP8B214901519,1.0",
        )
        for response in rejected_cases:
            with self.subTest(response=response):
                with self.assertRaises(DeviceCapabilityError) as raised:
                    power_output_check_channels(plan, supply, response)
                self.assertEqual(
                    str(raised.exception),
                    f"{POWER_LABEL} 不支持用于生产供电（支持 RIGOL DP832A / DP821A）：{response}",
                )
        with self.assertRaises(ProtocolError) as raised:
            power_output_check_channels(plan, supply, "not-an-idn")
        self.assertEqual(
            str(raised.exception),
            f"{POWER_LABEL} 无法解析 *IDN?：{'not-an-idn'!r}",
        )
        with self.assertRaises(ProtocolError) as raised:
            parse_power_identity("not-an-idn", POWER_LABEL)
        self.assertEqual(
            str(raised.exception),
            f"{POWER_LABEL} 无法解析 *IDN?：{'not-an-idn'!r}",
        )

    def test_supported_power_identities_pass_and_dp821a_channel_guard_stays(self):
        for model, expected_channels in (
            (DP832A, ("CH1",)),
            (DP821A, ("CH1", "CH2")),
        ):
            with self.subTest(model=model):
                supply = _supply_plan(model=model)
                plan = _hardware_plan(supply)
                response = f"RIGOL TECHNOLOGIES,{model},DP8B214901519,1.0"
                self.assertEqual(
                    power_output_check_channels(plan, supply, response),
                    (model, expected_channels),
                )
        supply = _supply_plan(model=DP821A, channels=("CH3",))
        with self.assertRaises(DeviceCapabilityError) as raised:
            power_output_check_channels(
                _hardware_plan(supply),
                supply,
                "RIGOL TECHNOLOGIES,DP821A,DP8E214900358,1.0",
            )
        self.assertEqual(
            str(raised.exception),
            f"{POWER_LABEL} {DP821A} 没有通道 CH3，只支持 CH1 / CH2",
        )


class _FakeResource:
    def __init__(self, address: str, identity: str) -> None:
        self.address = address
        self.identity = identity
        self.timeout = None
        self.closed = False
        self.commands: list[tuple[str, str]] = []

    def query(self, command: str) -> str:
        self.commands.append(("query", command))
        if command == "*IDN?":
            return self.identity
        raise AssertionError(f"不期望的查询: {command}")

    def write(self, command: str) -> None:
        self.commands.append(("write", command))
        raise AssertionError(f"不期望的写入: {command}")

    def close(self) -> None:
        self.closed = True


class _FakeResourceManager:
    def __init__(self, identities: dict[str, str]) -> None:
        self.identities = identities
        self.resources: list[_FakeResource] = []
        self.opened_addresses: list[str] = []
        self.closed = False

    def open_resource(self, address: str) -> _FakeResource:
        self.opened_addresses.append(address)
        resource = _FakeResource(address, self.identities[address])
        self.resources.append(resource)
        return resource

    def close(self) -> None:
        self.closed = True


class FakeVisaConnectionGuardTests(unittest.TestCase):
    def _assert_no_extra_io_and_cleanup(self, manager: _FakeResourceManager) -> None:
        self.assertFalse(
            any(kind == "write" for resource in manager.resources for kind, _ in resource.commands)
        )
        self.assertTrue(all(resource.closed for resource in manager.resources))
        self.assertTrue(manager.closed)

    def test_unsupported_spectrum_is_rejected_before_bandwidth_io_and_cleans_up(self):
        cases = (
            "KEYSIGHT TECHNOLOGIES,N9020A,TEST,1.0",
            "Ceyear,4081,TEST,1.0",
            "Ceyear  Technologies,4082F,TEST,1.0",
            "",
            "Ceyear",
        )
        for raw_idn in cases:
            with self.subTest(raw_idn=raw_idn):
                manager = _FakeResourceManager(
                    {"SG": "SIGLENT,SDG2122X,SG1,1.0", "SA": raw_idn, "PS": POWER_IDENTITY}
                )
                with patch(
                    "instrument.measurement_factory.pyvisa.ResourceManager",
                    return_value=manager,
                ):
                    with self.assertRaises(DeviceCapabilityError) as raised:
                        create_measurement_port(
                            _hardware_config(),
                            mode="hardware",
                            recovery_scanner_factory=_unused_recovery_scanner_factory,
                        )
                self.assertEqual(
                    str(raised.exception),
                    f"固定带宽仅支持 Ceyear 4082F；频谱仪 *IDN? 返回 {raw_idn!r}",
                )
                self.assertEqual(manager.opened_addresses, ["SG", "SA"])
                self.assertEqual(manager.resources[0].commands, [])
                self.assertEqual(manager.resources[1].commands, [("query", "*IDN?")])
                self._assert_no_extra_io_and_cleanup(manager)

    def test_unsupported_or_unparsable_power_is_rejected_before_output_io_and_cleans_up(self):
        cases = (
            (
                "KEYSIGHT TECHNOLOGIES,E3631A,0,1.0",
                DeviceCapabilityError,
                "生产电源 PS1 不支持用于生产供电（支持 RIGOL DP832A / DP821A）："
                "KEYSIGHT TECHNOLOGIES,E3631A,0,1.0",
            ),
            (
                "RIGOL TECHNOLOGIES,DP832A,ORD123/DP8B214901519,1.0",
                DeviceCapabilityError,
                "生产电源 PS1 不支持用于生产供电（支持 RIGOL DP832A / DP821A）："
                "RIGOL TECHNOLOGIES,DP832A,ORD123/DP8B214901519,1.0",
            ),
            (
                "RIGOL TECHNOLOGIES,,DP8B214901519,1.0",
                DeviceCapabilityError,
                "生产电源 PS1 不支持用于生产供电（支持 RIGOL DP832A / DP821A）："
                "RIGOL TECHNOLOGIES,,DP8B214901519,1.0",
            ),
            (
                "not-an-idn",
                ProtocolError,
                "生产电源 PS1 无法解析 *IDN?：'not-an-idn'",
            ),
        )
        for response, error_type, expected_message in cases:
            with self.subTest(response=response):
                manager = _FakeResourceManager(
                    {"SG": "SIGLENT,SDG2122X,SG1,1.0", "SA": SPECTRUM_IDENTITY, "PS": response}
                )
                with patch(
                    "instrument.measurement_factory.pyvisa.ResourceManager",
                    return_value=manager,
                ):
                    with self.assertRaises(error_type) as raised:
                        create_measurement_port(
                            _hardware_config(),
                            mode="hardware",
                            recovery_scanner_factory=_unused_recovery_scanner_factory,
                        )
                self.assertEqual(str(raised.exception), expected_message)
                self.assertEqual(manager.opened_addresses, ["SG", "SA", "PS"])
                self.assertEqual(manager.resources[0].commands, [])
                self.assertEqual(manager.resources[1].commands, [("query", "*IDN?")])
                self.assertEqual(manager.resources[2].commands, [("query", "*IDN?")])
                self._assert_no_extra_io_and_cleanup(manager)


if __name__ == "__main__":
    unittest.main()
