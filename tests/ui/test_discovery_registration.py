"""显式登记 UI 契约：模型角色投影、真实 QML 对话框/卡片文案与确认入口。"""

from __future__ import annotations

from dataclasses import dataclass
import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtCore import QObject, Qt
from PySide6.QtWidgets import QApplication

from application.dto.device_registration import (
    DeviceRegistrationLookup,
    DeviceRegistrationLookupStatus,
    DeviceRegistrationPreview,
    DeviceRegistrationResult,
)
from application.ports.device_discovery import SCAN_MODE_NETWORK, SCAN_MODE_SIMULATED
from domain.instruments.model_support import ModelSupportReason, ModelSupportStatus
from domain.instruments.models import (
    DEVICE_ROLES,
    Instrument,
    InstrumentEndpoint,
    InstrumentIdentity,
    canonical_role,
)
from presentation.qt.discovery_flow import DiscoveryPhase
from presentation.qt.discovery_model import ROLE_LABELS, model_support_text
from presentation.qt.quick.discovery import DeviceListModel
from presentation.qt.quick.discovery_session import DiscoverySession
from presentation.qt.quick.theme import quick_theme
from tests.support.background_task_controls import pump_until
from tests.support.qml_test_host import QmlTestHost
from tests.support.qt_cleanup import destroy_widgets
from tests.support.quick_controls import quick_control


EXISTING_ROLES = (
    "key", "code", "description", "address", "status", "detail", "picture",
    "selectable", "selected",
)
ADDED_ROLES = (
    "registrable", "modelSupportStatus", "modelSupportReason", "modelSupportText",
)


@dataclass(frozen=True)
class _FakeDevice:
    ip: str
    port: int
    idn: str | None
    identity: InstrumentIdentity | None
    registered: bool = False
    known_role: str | None = None
    known_label: str | None = None
    status: str = "unknown"
    error: str | None = None

    @property
    def has_identity(self):
        return self.identity is not None

    @property
    def is_unidentified(self):
        return self.identity is None

    @property
    def is_known(self):
        return self.registered

    @property
    def has_role(self):
        return canonical_role(self.known_role) is not None

    @property
    def role(self):
        return canonical_role(self.known_role)

    @property
    def label(self):
        return self.known_label

    @property
    def supply_id(self):
        return self.known_label if self.role == "power_supply" else None

    @property
    def is_power_supply(self):
        return self.role == "power_supply"

    @property
    def is_unknown_identity(self):
        return self.identity is not None and not self.registered

    @property
    def visa_address(self):
        return f"TCPIP0::{self.ip}::inst0::INSTR"

    @property
    def display_name(self):
        if self.known_label:
            return self.known_label
        if self.identity is not None:
            if not self.registered:
                return f"未知设备 ({self.identity.model})"
            return self.identity.model or self.identity.full_code
        return "未知设备"


class _Wizard(QObject):
    page = "discovery"
    motionEnabled = False

    def __init__(self):
        super().__init__()
        self.block_reason = ""
        self.apply_calls = []
        self.connect_calls = []
        self.welcome_calls = 0

    def write_block_reason(self):
        return self.block_reason

    def apply_discovery(self, devices, *, simulated):
        self.apply_calls.append((list(devices), simulated))
        return ""

    def returnToWelcome(self):
        self.welcome_calls += 1


class _FakeRegistrationService:
    def __init__(self, *, status="unsupported", reason="known_rule_rejection"):
        self.status = status
        self.reason = reason
        self.preview_calls = []
        self.register_calls = []
        self.lookup_calls = []

    def preview(self, *, identity, raw_idn, role):
        self.preview_calls.append((identity, raw_idn, role))
        return DeviceRegistrationPreview(
            ModelSupportStatus(self.status), ModelSupportReason(self.reason)
        )

    def register(self, request):
        self.register_calls.append(request)
        identity = request.identity
        label = "TST0001"
        instrument = Instrument(
            id=1,
            vendor=identity.vendor,
            model=identity.model,
            full_code=identity.full_code,
            device_key=identity.device_key,
            role=request.role,
            endpoints=(InstrumentEndpoint(request.endpoint.ip, is_current=True),),
            label=label,
        )
        return DeviceRegistrationResult(
            instrument,
            ModelSupportStatus(self.status),
            ModelSupportReason(self.reason),
        )

    def lookup(self, request, *, label):
        return DeviceRegistrationLookup(DeviceRegistrationLookupStatus.MISSING)


def _device(
    *,
    idn=None,
    identity=None,
    ip="192.168.1.150",
    port=5025,
    registered=False,
    role=None,
    label=None,
):
    if identity is None and idn is not None:
        identity = InstrumentIdentity.from_idn(idn)
    return _FakeDevice(
        ip=ip,
        port=port,
        idn=idn,
        identity=identity,
        registered=registered,
        known_role=role,
        known_label=label,
    )


def _row_value(model, row, name):
    role_names = {
        bytes(name_bytes).decode("utf-8"): role_id
        for role_id, name_bytes in model.roleNames().items()
    }
    return model.data(model.index(row, 0), role_names[name])


class DiscoveryRegistrationUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make_session(self, devices, *, service=None, simulated=False, wizard=None):
        wizard = wizard or _Wizard()
        session = DiscoverySession(wizard, lambda _mode: None, service)
        self.addCleanup(session.shutdown)
        result = type(
            "Result",
            (),
            {
                "mode": SCAN_MODE_SIMULATED if simulated else SCAN_MODE_NETWORK,
                "devices": tuple(devices),
                "failures": (),
                "notices": (),
            },
        )()
        session._flow.begin_scan()
        session._hold("completed", result)
        if session.phase() is DiscoveryPhase.RESULT_PENDING:
            session.waitCycleFinished()
        return session, wizard

    def mount(self, source, properties):
        host = QmlTestHost()
        self.addCleanup(destroy_widgets, host)
        host.resize(680, 480)
        host.load_component(source, properties)
        host.show()
        for _ in range(10):
            self.app.processEvents()
        self.assertEqual(host.status(), QmlTestHost.Status.Ready, host.errors())
        return host

    def test_model_roles_keep_existing_nine_and_append_registration_projection(self):
        roles = DeviceListModel(None)._roles
        self.assertEqual(roles[:9], EXISTING_ROLES)
        self.assertEqual(roles[9:], ADDED_ROLES)
        names = [
            bytes(value).decode("utf-8")
            for value in DeviceListModel(None).roleNames().values()
        ]
        self.assertEqual(tuple(names), EXISTING_ROLES + ADDED_ROLES)

    def test_delegate_properties_match_every_model_role(self):
        session, _wizard = self.make_session(
            [_device(idn="Ceyear,4082F,SPU0009,1.0")],
            service=_FakeRegistrationService(),
        )
        host = self.mount("DeviceDiscovery.qml", {
            "form": session, "theme": quick_theme(),
        })
        key = session.dealCards[0]["key"]
        delegate = quick_control(host, "discovered_" + key)
        meta = delegate.metaObject()
        for name in EXISTING_ROLES + ADDED_ROLES:
            self.assertGreaterEqual(meta.indexOfProperty(name), 0, name)
        card_data = session.dealCards[0]
        self.assertTrue(set(ADDED_ROLES).issubset(card_data))
        self.assertTrue(card_data["registrable"])
        self.assertEqual(card_data["modelSupportStatus"], "")
        self.assertEqual(card_data["modelSupportReason"], "")
        self.assertEqual(card_data["modelSupportText"], "")

    def test_registered_device_without_role_cannot_open_registration(self):
        service = _FakeRegistrationService()
        device = _device(
            idn="Rohde&Schwarz,SMW200A,105499,1.0",
            registered=True, role=None, label="OLD0009",
        )
        session, _wizard = self.make_session([device], service=service)
        key = session.dealCards[0]["key"]
        self.assertFalse(_row_value(session, 0, "registrable"))
        self.assertFalse(_row_value(session, 0, "selectable"))
        session.openRegister(key)
        self.assertFalse(session.registerDialogOpen)
        self.assertIn("已登记", session.discovery_state()["status"])
        session.chooseRegisterRole("signal_generator")
        session.confirmRegister()
        self.assertEqual(service.preview_calls, [])
        self.assertEqual(service.register_calls, [])
        card_host = self.mount("DiscoveryDeviceCard.qml", {
            "theme": quick_theme(),
            "code": session.dealCards[0]["code"],
            "model": session.dealCards[0]["model"],
            "role": session.dealCards[0]["role"],
            "registrable": _row_value(session, 0, "registrable"),
        })
        button = quick_control(card_host, "registerDeviceButton")
        self.assertFalse(button.property("visible"))
        self.assertFalse(button.property("enabled"))

    def test_role_list_uses_device_roles_and_role_labels(self):
        session, _wizard = self.make_session(
            [_device(idn="Ceyear,4082F,SPU0001,1.0")],
            service=_FakeRegistrationService(),
        )
        self.assertEqual(
            session.registerRoles,
            [{"value": role, "label": ROLE_LABELS[role]} for role in DEVICE_ROLES],
        )
        self.assertEqual([item["value"] for item in session.registerRoles],
                         ["signal_generator", "spectrum_analyzer", "power_supply"])
        self.assertEqual([item["label"] for item in session.registerRoles],
                         ["信号发生器", "频谱分析仪", "电源"])

    def test_model_support_roles_and_real_qml_dialog_and_card_show_exact_text(self):
        cases = (
            ("unsupported", "known_rule_rejection", "当前不支持", "spectrum_analyzer",
             "Ceyear,4082F,SPU0001,1.0"),
            ("undeclared", "rule_undeclared", "未声明", "signal_generator",
             "Rohde&Schwarz,SMW200A,105462,1.0"),
            ("undeclared", "identity_insufficient", "信息不足", "spectrum_analyzer",
             "Ceyear,4082F,SPU0002,1.0"),
            ("supported", "none", "型号规则已支持", "spectrum_analyzer",
             "Ceyear,4082F,SPU0003,1.0"),
        )
        for status, reason, expected_text, role, idn in cases:
            with self.subTest(status=status, reason=reason):
                service = _FakeRegistrationService(status=status, reason=reason)
                device = _device(idn=idn)
                if reason == "identity_insufficient":
                    # 结构化身份仍可解析，但独立原始 IDN 缺少可判定型号的两段。
                    device = _device(identity=InstrumentIdentity.from_idn(idn), idn="Ceyear")
                session, _wizard = self.make_session([device], service=service)
                key = session.dealCards[0]["key"]
                # 未选角色不猜型号支持状态。
                self.assertEqual(_row_value(session, 0, "modelSupportStatus"), "")
                self.assertEqual(_row_value(session, 0, "modelSupportReason"), "")
                self.assertEqual(_row_value(session, 0, "modelSupportText"), "")
                session.openRegister(key)
                session.chooseRegisterRole(role)
                self.assertEqual(_row_value(session, 0, "modelSupportStatus"), status)
                self.assertEqual(_row_value(session, 0, "modelSupportReason"), reason)
                self.assertEqual(_row_value(session, 0, "modelSupportText"), expected_text)
                self.assertEqual(_row_value(session, 0, "registrable"), True)

                dialog_host = self.mount("DiscoveryRegisterDialog.qml", {
                    "form": session, "theme": quick_theme(),
                })
                label = quick_control(dialog_host, "modelSupportLabel")
                self.assertTrue(label.property("visible"))
                self.assertEqual(label.property("text"), expected_text)
                if reason in ("rule_undeclared", "identity_insufficient"):
                    self.assertNotEqual(label.property("text"), "当前不支持")
                self.assertNotIn("可用", label.property("text"))
                self.assertNotIn("已连接", label.property("text"))

                card_host = self.mount("DiscoveryDeviceCard.qml", {
                    "theme": quick_theme(),
                    "code": session.dealCards[0]["code"],
                    "model": session.dealCards[0]["model"],
                    "role": session.dealCards[0]["role"],
                    "address": session.dealCards[0]["address"],
                    "status": session.dealCards[0]["status"],
                    "registrable": session.dealCards[0]["registrable"],
                    "modelSupportStatus": status,
                    "modelSupportReason": reason,
                    "modelSupportText": expected_text,
                })
                card_label = quick_control(card_host, "modelSupportLabel")
                self.assertTrue(card_label.property("visible"))
                self.assertEqual(card_label.property("text"), expected_text)
                if reason in ("rule_undeclared", "identity_insufficient"):
                    self.assertNotEqual(card_label.property("text"), "当前不支持")
                self.assertNotIn("可用", card_label.property("text"))
                self.assertNotIn("已连接", card_label.property("text"))

    def test_unsupported_confirm_registers_once_keeps_hint_and_never_applies(self):
        service = _FakeRegistrationService(
            status="unsupported", reason="known_rule_rejection"
        )
        device = _device(idn="Ceyear,4082F,SPU0004,1.0")
        session, wizard = self.make_session([device], service=service)
        key = session.dealCards[0]["key"]
        session.openRegister(key)
        session.chooseRegisterRole("spectrum_analyzer")
        dialog_host = self.mount("DiscoveryRegisterDialog.qml", {
            "form": session, "theme": quick_theme(),
        })
        label = quick_control(dialog_host, "modelSupportLabel")
        self.assertTrue(label.property("visible"))
        self.assertEqual(label.property("text"), "当前不支持")
        button = quick_control(dialog_host, "registerConfirmButton")
        self.assertTrue(button.property("enabled"))

        session.confirmRegister()
        self.assertTrue(pump_until(lambda: not session.registration_busy, timeout_ms=3000))
        self.app.processEvents()
        self.assertEqual(len(service.register_calls), 1)
        self.assertEqual(session.dealCards[0]["key"], key)
        self.assertEqual(session.dealCards[0]["modelSupportText"], "当前不支持")
        self.assertEqual(_row_value(session, 0, "modelSupportStatus"), "unsupported")
        self.assertEqual(_row_value(session, 0, "modelSupportReason"), "known_rule_rejection")
        self.assertEqual(_row_value(session, 0, "modelSupportText"), "当前不支持")
        self.assertFalse(_row_value(session, 0, "registrable"))
        self.assertFalse(_row_value(session, 0, "selected"))
        # 已登记事实回填，仍不冒充可用/已连接，不自动应用或连接。
        self.assertTrue(session._devices[key].registered)
        self.assertEqual(session._devices[key].role, "spectrum_analyzer")
        self.assertEqual(session._devices[key].label, "TST0001")
        self.assertEqual(wizard.apply_calls, [])
        self.assertEqual(wizard.connect_calls, [])
        self.assertEqual(session.selected_items(), [])

    def test_identity_insufficient_parseable_fixture_confirms_but_unidentified_is_disabled(self):
        service = _FakeRegistrationService(
            status="undeclared", reason="identity_insufficient"
        )
        identity = InstrumentIdentity.from_idn("Ceyear,4082F,SPU0005,1.0")
        parseable = _device(identity=identity, idn="Ceyear")
        session, wizard = self.make_session([parseable], service=service)
        key = session.dealCards[0]["key"]
        session.openRegister(key)
        session.chooseRegisterRole("spectrum_analyzer")
        self.assertEqual(session.registerModelSupportText, "信息不足")
        self.assertTrue(session.registerConfirmEnabled)
        dialog_host = self.mount("DiscoveryRegisterDialog.qml", {
            "form": session, "theme": quick_theme(),
        })
        button = quick_control(dialog_host, "registerConfirmButton")
        self.assertTrue(button.property("enabled"))
        session.confirmRegister()
        self.assertTrue(pump_until(lambda: not session.registration_busy, timeout_ms=3000))
        self.app.processEvents()
        self.assertEqual(len(service.register_calls), 1)
        self.assertTrue(session._devices[key].registered)
        self.assertEqual(wizard.apply_calls, [])

        unidentified = _device(idn=None, identity=None)
        service2 = _FakeRegistrationService()
        session2, _wizard2 = self.make_session([unidentified], service=service2)
        key2 = session2.dealCards[0]["key"]
        self.assertFalse(_row_value(session2, 0, "registrable"))
        self.assertFalse(_row_value(session2, 0, "selectable"))
        session2.openRegister(key2)
        self.assertFalse(session2.registerDialogOpen)
        self.assertFalse(session2.registerConfirmEnabled)
        card_host = self.mount("DiscoveryDeviceCard.qml", {
            "theme": quick_theme(),
            "code": session2.dealCards[0]["code"],
            "modelSupportText": "",
            "registrable": _row_value(session2, 0, "registrable"),
        })
        register_button = quick_control(card_host, "registerDeviceButton")
        self.assertFalse(register_button.property("enabled"))
        self.assertFalse(register_button.property("visible"))

    def test_registrable_projection_and_entry_gates_follow_source_and_phase(self):
        real_device = _device(idn="Rohde&Schwarz,SMW200A,105462,1.0")
        service = _FakeRegistrationService(
            status="undeclared", reason="rule_undeclared"
        )
        session, wizard = self.make_session([real_device], service=service)
        key = session.dealCards[0]["key"]
        self.assertEqual(_row_value(session, 0, "registrable"), True)
        self.assertEqual(_row_value(session, 0, "selectable"), False)
        self.assertTrue(session.discovery_state()["registerAvailable"])
        self.assertTrue(session.discovery_state()["interactive"])

        # 只读/冻结（write_block_reason 非空）禁用入口与确认。
        session.openRegister(key)
        session.chooseRegisterRole("signal_generator")
        self.assertTrue(session.registerConfirmEnabled)
        wizard.block_reason = "当前配置只读"
        self.assertFalse(session.registerConfirmEnabled)
        self.assertFalse(session.discovery_state()["registerAvailable"])
        self.assertFalse(session.discovery_state()["editable"])
        dialog_host = self.mount("DiscoveryRegisterDialog.qml", {
            "form": session, "theme": quick_theme(),
        })
        self.assertFalse(quick_control(dialog_host, "registerConfirmButton").property("enabled"))
        wizard.block_reason = ""
        self.assertTrue(session.registerConfirmEnabled)
        session.closeRegister()

        # 非 INTERACTIVE 禁用：结果仍处于发牌阶段时不能打开登记入口。
        wizard2 = _Wizard()
        wizard2.motionEnabled = True
        session2, _ = self.make_session([real_device], service=service, wizard=wizard2)
        key2 = session2.dealCards[0]["key"]
        self.assertIs(session2.phase(), DiscoveryPhase.DEALING)
        self.assertEqual(_row_value(session2, 0, "registrable"), True)
        self.assertFalse(session2.discovery_state()["interactive"])
        self.assertFalse(session2.discovery_state()["registerAvailable"])
        session2.openRegister(key2)
        self.assertFalse(session2.registerDialogOpen)
        session2.dealFinished()
        self.assertIs(session2.phase(), DiscoveryPhase.INTERACTIVE)
        self.assertTrue(session2.discovery_state()["registerAvailable"])

        # 模拟结果不可登记：资格与当前扫描来源绑定，不随下拉模式变化。
        simulated_device = _device(idn="Rohde&Schwarz,SMW200A,105462,1.0")
        session3, _ = self.make_session([simulated_device], service=service, simulated=True)
        key3 = session3.dealCards[0]["key"]
        self.assertFalse(_row_value(session3, 0, "registrable"))
        session3.chooseMode(1)
        self.assertFalse(_row_value(session3, 0, "registrable"))
        session3.openRegister(key3)
        self.assertFalse(session3.registerDialogOpen)
        self.assertEqual(session3._devices, {key3: simulated_device})


if __name__ == "__main__":
    unittest.main()
