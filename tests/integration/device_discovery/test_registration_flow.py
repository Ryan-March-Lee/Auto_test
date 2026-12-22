"""S4 集成：真实 S1/S3 服务、真实网络扫描器与 QML 接线覆盖登记全流程。"""

from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtCore import QObject
from PySide6.QtWidgets import QApplication

from application.device_registration import DeviceRegistrationService
from application.ports.device_discovery import SCAN_MODE_NETWORK, SCAN_MODE_SIMULATED
from domain.instruments.model_support import ModelSupportReason, ModelSupportStatus
from domain.instruments.models import (
    DeviceStatus,
    InstrumentEndpoint,
    InstrumentIdentity,
)
from infrastructure.discovery.instrument_discovery import (
    DiscoveredDevice,
    InstrumentScanner,
    build_scanner,
)
from infrastructure.filesystem.paths import PathService
from infrastructure.persistence.device_registration import FileDeviceRegistration
from infrastructure.persistence.instrument_registry import InstrumentRegistry
from presentation.qt.discovery_flow import DiscoveryPhase
from presentation.qt.quick.discovery_session import DiscoverySession
from presentation.qt.quick.theme import quick_theme
from tests.support.background_task_controls import pump_until
from tests.support.qml_test_host import QmlTestHost
from tests.support.qt_cleanup import destroy_widgets
from tests.support.quick_controls import quick_control


SUBNET = "192.0.2.0/30"
SPECTRUM_SUPPORTED = "Ceyear Technologies,4082F,SPU0001,1.12.04"
SPECTRUM_UNSUPPORTED = "Other Vendor,4082F,SPU0002,1.12.04"
SIGNAL_UNDECLARED = "Rohde&Schwarz,SMW200A,105462,5.20.043.47"
POWER_SUPPORTED = "RIGOL TECHNOLOGIES,DP832A,DP8B214901519,00.01.16"


class _FakeIdnProbe:
    def __init__(self, responses):
        self.responses = dict(responses)

    def query_idn(self, host, port, timeout_s):
        try:
            return self.responses[(host, port)]
        except KeyError:
            raise TimeoutError(f"{host}:{port} no response") from None


def _network_factory(paths, responses):
    def factory(mode):
        registry = InstrumentRegistry.load(paths.instruments_file)
        if mode == SCAN_MODE_NETWORK:
            return InstrumentScanner(
                registry=registry,
                probe=_FakeIdnProbe(responses),
                ports=(5025, 5555),
                timeout_s=0.02,
                max_workers=8,
                mode=SCAN_MODE_NETWORK,
            )
        return build_scanner(
            registry=registry,
            mode=SCAN_MODE_SIMULATED,
            responses=dict(responses),
            timeout_s=0.02,
            max_workers=8,
        )
    return factory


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


class _ControlledService:
    def __init__(
        self,
        inner,
        *,
        started=None,
        release=None,
        failure=None,
        lookup_error=None,
    ):
        self.inner = inner
        self.started = started
        self.release = release
        self.failure = failure
        self.lookup_error = lookup_error
        self.preview_calls = []
        self.register_calls = []
        self.lookup_calls = []

    def preview(self, *, identity, raw_idn, role):
        self.preview_calls.append((identity, raw_idn, role))
        return self.inner.preview(identity=identity, raw_idn=raw_idn, role=role)

    def register(self, request):
        self.register_calls.append(request)
        if self.started is not None:
            self.started.set()
        if self.release is not None and not self.release.wait(5):
            raise TimeoutError("test worker was not released")
        if self.failure is not None:
            raise self.failure
        return self.inner.register(request)

    def lookup(self, request, *, label):
        self.lookup_calls.append((request, label))
        if self.lookup_error is not None:
            raise self.lookup_error
        return self.inner.lookup(request, label=label)


def _row_value(model, row, name):
    role_names = {
        bytes(name_bytes).decode("utf-8"): role_id
        for role_id, name_bytes in model.roleNames().items()
    }
    return model.data(model.index(row, 0), role_names[name])


def _first_named(item, name):
    items = [item]
    while items:
        current = items.pop()
        if current.objectName() == name:
            return current
        items.extend(current.childItems())
    return None


class RegistrationFlowIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.paths = PathService(Path(temporary.name))
        self.wizard = _Wizard()
        self.wizard.connect_calls = []
        self.service = DeviceRegistrationService(
            FileDeviceRegistration(self.paths)
        )

    def make_session(self, responses, *, service=None, factory=None, mode_index=1):
        factory = factory or _network_factory(self.paths, responses)
        session = DiscoverySession(
            self.wizard, factory, service if service is not None else self.service
        )
        self.addCleanup(session.shutdown)
        session.editSubnet(SUBNET)
        session.chooseMode(mode_index)
        return session

    def finish_scan(self, session):
        self.assertTrue(session.worker.wait(5000))
        self.assertTrue(pump_until(lambda: session.worker is None, timeout_ms=3000))
        if session.phase() is DiscoveryPhase.RESULT_PENDING:
            session.waitCycleFinished()
        if session.phase() is DiscoveryPhase.DEALING:
            session.dealFinished()
        self.app.processEvents()
        self.assertIs(session.phase(), DiscoveryPhase.INTERACTIVE)
        self.assertIsNone(session.worker)

    def run_scan(self, session):
        session.request("scan")
        self.assertIsNotNone(session.worker)
        self.finish_scan(session)

    def mount(self, session, source="DeviceDiscovery.qml", properties=None):
        host = QmlTestHost()
        self.addCleanup(destroy_widgets, host)
        host.resize(1280, 820)
        payload = {"form": session, "theme": quick_theme()}
        if properties:
            payload.update(properties)
        host.load_component(source, payload)
        host.show()
        for _ in range(12):
            self.app.processEvents()
        self.assertEqual(host.status(), QmlTestHost.Status.Ready, host.errors())
        return host

    def test_network_scan_is_read_only_and_registration_persists_and_reloads(self):
        old_identity = InstrumentIdentity.from_idn(
            "Rohde&Schwarz,SMW200A,OLD0001,5.20.043.47"
        )
        registry = InstrumentRegistry.load(self.paths.instruments_file)
        registry.register_new(
            old_identity,
            "signal_generator",
            InstrumentEndpoint("192.0.2.50"),
        )
        before_registry = InstrumentRegistry.load(self.paths.instruments_file)
        old_entry = copy.deepcopy(before_registry.raw["instruments"][0])
        before_bytes = self.paths.instruments_file.read_bytes()
        protected = [
            self.paths.config_file,
            self.paths.configuration_snapshots_dir / "named.json",
            self.paths.root / "runs" / "trial" / "config_snapshot.json",
        ]
        for path in protected:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b'{"sentinel": true}\n')
        protected_before = [path.read_bytes() for path in protected]

        responses = {("192.0.2.1", 5025): SPECTRUM_SUPPORTED}
        session = self.make_session(responses)
        self.run_scan(session)
        self.assertEqual(self.paths.instruments_file.read_bytes(), before_bytes)
        cards = session.dealCards
        target = next(card for card in cards if card["model"] == "4082F")
        self.assertTrue(target["registrable"])
        self.assertFalse(target["selectable"])
        self.assertEqual(target["status"], "未登记 · 不能应用")
        key = target["key"]
        session.select(key, True)
        self.assertEqual(session.selected_items(), [])

        session.openRegister(key)
        session.chooseRegisterRole("spectrum_analyzer")
        self.assertEqual(session.registerModelSupportText, "型号规则已支持")
        session.confirmRegister()
        self.assertTrue(pump_until(lambda: not session.registration_busy, timeout_ms=3000))
        self.app.processEvents()

        reloaded = InstrumentRegistry.load(self.paths.instruments_file)
        target_instrument = reloaded.get_by_device_key(
            InstrumentIdentity.from_idn(SPECTRUM_SUPPORTED).device_key
        )
        self.assertIsNotNone(target_instrument)
        self.assertEqual(target_instrument.role, "spectrum_analyzer")
        self.assertTrue(target_instrument.label)
        self.assertEqual(
            reloaded.raw["instruments"][0], old_entry,
            "非目标条目结构/值必须保持不变",
        )
        self.assertEqual(reloaded.schema_version, 4)
        self.assertEqual(session.dealCards[-1]["key"], key)
        self.assertEqual(session.dealCards[-1]["modelSupportText"], "型号规则已支持")
        self.assertEqual(self.wizard.apply_calls, [])
        self.assertEqual(session.selected_items(), [])
        self.assertEqual([path.read_bytes() for path in protected], protected_before)
        for entry in reloaded.raw["instruments"]:
            self.assertTrue({
                "model_support_status", "model_support_reason", "raw_idn", "scan_source",
            }.isdisjoint(entry))

        # 重载后的下一轮真实扫描按既有角色重新预览。
        second = self.make_session(responses)
        self.run_scan(second)
        target_index = next(
            index for index, card in enumerate(second.dealCards)
            if card["model"] == "4082F"
        )
        self.assertEqual(
            _row_value(second, target_index, "modelSupportText"), "型号规则已支持"
        )
        self.assertIs(_row_value(second, target_index, "registrable"), False)

    def test_current_source_comes_from_applied_result_not_mode_selector(self):
        responses = {("192.0.2.1", 5025): SPECTRUM_SUPPORTED}
        session = self.make_session(responses)
        self.run_scan(session)
        self.assertFalse(session.simulated)
        key = session.dealCards[0]["key"]
        # 真实结果之后切到模拟下拉：当前结果仍是真实来源，直至新扫描替换结果。
        session.chooseMode(0)
        self.assertEqual(session.discovery_state()["mode"], 0)
        self.assertFalse(session.simulated)
        self.assertTrue(_row_value(session, 0, "registrable"))
        session.openRegister(key)
        session.chooseRegisterRole("spectrum_analyzer")
        self.assertTrue(session.registerConfirmEnabled)
        session.confirmRegister()
        self.assertTrue(pump_until(lambda: not session.registration_busy, timeout_ms=3000))
        self.app.processEvents()
        registry = InstrumentRegistry.load(self.paths.instruments_file)
        self.assertIsNotNone(
            registry.get_by_device_key(InstrumentIdentity.from_idn(SPECTRUM_SUPPORTED).device_key)
        )

        # 模拟扫描允许本地登记，但不得写入正式设备表；重扫恢复演示初始状态。
        self.paths.instruments_file.unlink(missing_ok=True)
        simulated_responses = {
            ("192.0.2.2", 5025): "Keysight Technologies,N9020A,UNK0001,A.18.21",
        }
        second = self.make_session(simulated_responses, mode_index=0)
        self.run_scan(second)
        self.assertTrue(second.simulated)
        key2 = second.dealCards[0]["key"]
        self.assertTrue(_row_value(second, 0, "registrable"))
        second.chooseMode(1)
        self.assertEqual(second.discovery_state()["mode"], 1)
        self.assertTrue(second.simulated)
        self.assertTrue(_row_value(second, 0, "registrable"))
        host = self.mount(second)
        register_button = quick_control(host, "registerDeviceButton")
        self.assertTrue(register_button.property("visible"))
        with patch.object(self.service, "register", wraps=self.service.register) as register:
            second.openRegister(key2)
            self.assertTrue(second.registerDialogOpen)
            second.chooseRegisterRole("spectrum_analyzer")
            self.assertTrue(second.registerConfirmEnabled)
            second.confirmRegister()
            self.assertTrue(pump_until(lambda: not second.registration_busy, timeout_ms=3000))
            register.assert_not_called()
        self.assertTrue(second._devices[key2].registered)
        self.assertFalse(second.dealCards[0]["registrable"])
        self.assertFalse(register_button.property("visible"))
        self.assertFalse(self.paths.instruments_file.exists())
        self.assertFalse(second.registerDialogOpen)

        # 每次模拟重扫都重置为未登记演示设备。
        second.chooseMode(0)
        second.request("scan")
        self.finish_scan(second)
        self.assertTrue(second.simulated)
        self.assertTrue(_row_value(second, 0, "registrable"))
        self.assertFalse(second._devices[second.dealCards[0]["key"]].registered)
        self.assertTrue(quick_control(host, "registerDeviceButton").property("visible"))

        # 重新扫描真实网络结果后仍走正式登记入口。
        second.chooseMode(1)
        second.request("scan")
        self.finish_scan(second)
        self.assertFalse(second.simulated)
        self.assertTrue(_row_value(second, 0, "registrable"))

    def test_real_service_visible_model_support_three_states_and_supported(self):
        cases = (
            ("unsupported", "known_rule_rejection", "当前不支持", "spectrum_analyzer",
             {("192.0.2.1", 5025): SPECTRUM_UNSUPPORTED}, None),
            ("undeclared", "rule_undeclared", "未声明", "signal_generator",
             {("192.0.2.1", 5025): SIGNAL_UNDECLARED}, None),
            ("undeclared", "identity_insufficient", "信息不足", "spectrum_analyzer",
             None, ("Ceyear,4082F,SPU0003,1.0", "Ceyear")),
            ("supported", "none", "型号规则已支持", "spectrum_analyzer",
             {("192.0.2.1", 5025): SPECTRUM_SUPPORTED}, None),
        )
        for status, reason, expected_text, role, responses, manual in cases:
            with self.subTest(status=status, reason=reason):
                temporary = tempfile.TemporaryDirectory()
                self.addCleanup(temporary.cleanup)
                paths = PathService(Path(temporary.name))
                service = DeviceRegistrationService(FileDeviceRegistration(paths))
                protected = [
                    paths.config_file,
                    paths.configuration_snapshots_dir / "named.json",
                ]
                for path in protected:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(b'{"sentinel": true}\n')
                protected_before = [path.read_bytes() for path in protected]
                wizard = _Wizard()
                responses = responses or {("192.0.2.1", 5025): SPECTRUM_SUPPORTED}
                factory = _network_factory(paths, responses)
                session = DiscoverySession(wizard, factory, service)
                self.addCleanup(session.shutdown)
                session.editSubnet(SUBNET)
                session.chooseMode(1)
                if manual is not None:
                    idn_text, raw_idn = manual
                    device = DiscoveredDevice(
                        ip="192.0.2.1",
                        port=5025,
                        idn=raw_idn,
                        identity=InstrumentIdentity.from_idn(idn_text),
                        registered=False,
                        status=DeviceStatus.UNKNOWN,
                    )
                    session._flow.begin_scan()
                    session._hold(
                        "completed",
                        type("Result", (), {
                            "mode": SCAN_MODE_NETWORK,
                            "devices": (device,),
                            "failures": (),
                            "notices": (),
                        })(),
                    )
                    if session.phase() is DiscoveryPhase.RESULT_PENDING:
                        session.waitCycleFinished()
                else:
                    session.request("scan")
                    self.finish_scan(session)
                self.assertIs(session.phase(), DiscoveryPhase.INTERACTIVE)
                key = session.dealCards[0]["key"]
                session.openRegister(key)
                session.chooseRegisterRole(role)
                self.assertEqual(_row_value(session, 0, "modelSupportStatus"), status)
                self.assertEqual(_row_value(session, 0, "modelSupportReason"), reason)
                self.assertEqual(_row_value(session, 0, "modelSupportText"), expected_text)
                host = self.mount(session)
                dialog = quick_control(host, "discoveryRegisterDialog")
                label = _first_named(dialog, "modelSupportLabel")
                self.assertIsNotNone(label)
                self.assertTrue(label.property("visible"))
                self.assertEqual(label.property("text"), expected_text)
                if reason in ("rule_undeclared", "identity_insufficient"):
                    self.assertNotEqual(label.property("text"), "当前不支持")
                self.assertNotIn("可用", label.property("text"))
                self.assertNotIn("已连接", label.property("text"))
                button = quick_control(host, "registerConfirmButton")
                self.assertTrue(button.property("enabled"))
                session.confirmRegister()
                self.assertTrue(
                    pump_until(lambda: not session.registration_busy, timeout_ms=3000)
                )
                self.app.processEvents()
                self.assertTrue(session._devices[key].registered)
                card = quick_control(host, "discovered_" + key)
                self.assertIsNone(_first_named(card, "modelSupportLabel"))
                self.assertEqual(wizard.apply_calls, [])
                self.assertEqual(wizard.connect_calls, [])
                self.assertEqual(session.selected_items(), [])
                if status == "unsupported":
                    # 登记后可手动勾选，但不会自动 apply/连接，也不会声称可用。
                    session.select(key, True)
                    self.assertIn(key, session._selected)
                    self.assertEqual(session.dealCards[0]["key"], key)
                    self.assertEqual(session.dealCards[0]["modelSupportText"], "当前不支持")
                    self.assertEqual(len(session.selected_assignments()[0]), 1)
                    self.assertEqual(session.selected_assignments()[1], [])
                    self.assertEqual(wizard.apply_calls, [])
                    self.assertEqual(wizard.connect_calls, [])
                    reloaded = InstrumentRegistry.load(paths.instruments_file)
                    instrument = reloaded.get_by_device_key(
                        session._devices[key].identity.device_key
                    )
                    self.assertIsNotNone(instrument)
                    self.assertEqual(instrument.role, role)
                    self.assertNotIn("model_support_status", reloaded.raw["instruments"][0])

                    # 重载后的下一轮真实扫描仍按既有角色预览为“当前不支持”。
                    reload_wizard = _Wizard()
                    reloaded_session = DiscoverySession(
                        reload_wizard, _network_factory(paths, responses), service
                    )
                    self.addCleanup(reloaded_session.shutdown)
                    reloaded_session.editSubnet(SUBNET)
                    reloaded_session.chooseMode(1)
                    reloaded_session.request("scan")
                    self.finish_scan(reloaded_session)
                    self.assertEqual(len(reloaded_session.dealCards), 1)
                    self.assertEqual(
                        reloaded_session.dealCards[0]["modelSupportText"], "当前不支持"
                    )
                    reloaded_key = reloaded_session.dealCards[0]["key"]
                    self.assertFalse(_row_value(reloaded_session, 0, "registrable"))
                    self.assertTrue(_row_value(reloaded_session, 0, "selectable"))
                    self.assertEqual(reload_wizard.apply_calls, [])
                    self.assertEqual(reload_wizard.connect_calls, [])
                    reload_host = self.mount(reloaded_session)
                    reloaded_card = quick_control(reload_host, "discovered_" + reloaded_key)
                    self.assertIsNone(_first_named(reloaded_card, "modelSupportLabel"))

                    # 手动勾选后既有 apply 链仍可用，不自动连接。
                    session.request("apply")
                    self.assertEqual(len(wizard.apply_calls), 1)
                    self.assertIs(wizard.apply_calls[0][1], False)
                    self.assertEqual(wizard.connect_calls, [])
                else:
                    reloaded = InstrumentRegistry.load(paths.instruments_file)
                    instrument = reloaded.get_by_device_key(
                        session._devices[key].identity.device_key
                    )
                    self.assertIsNotNone(instrument)
                    self.assertEqual(instrument.role, role)
                    self.assertNotIn("model_support_status", reloaded.raw["instruments"][0])
                self.assertEqual([path.read_bytes() for path in protected], protected_before)

    def test_same_key_order_selection_backfill_data_changed_and_manual_apply(self):
        old_identity = InstrumentIdentity.from_idn(
            "Rohde&Schwarz,SMW200A,OLD0002,5.20.043.47"
        )
        old_idn = "Rohde&Schwarz,SMW200A,OLD0002,5.20.043.47"
        InstrumentRegistry.load(self.paths.instruments_file).register_new(
            old_identity,
            "signal_generator",
            InstrumentEndpoint("192.0.2.3"),
        )
        responses = {
            ("192.0.2.1", 5555): POWER_SUPPORTED,
            ("192.0.2.2", 5025): SIGNAL_UNDECLARED,
            ("192.0.2.3", 5025): old_idn,
        }
        session = self.make_session(responses)
        session.editSubnet("192.0.2.0/29")
        self.run_scan(session)
        cards_before = [dict(card) for card in session.dealCards]
        keys_before = [card["key"] for card in session.dealCards]
        dict_order_before = list(session._devices.keys())
        self.assertEqual([card["model"] for card in cards_before],
                         ["SMW200A", "DP832A", "SMW200A"])
        target_key = next(card["key"] for card in cards_before if card["model"] == "DP832A")
        target_index = keys_before.index(target_key)
        # 旧信号源卡片可应用，先手动选中它，验证登记后选择集不被自动改动。
        signal_key = next(
            card["key"] for card in cards_before
            if card["model"] == "SMW200A"
            and "OLD0002" in session._devices[card["key"]].identity.full_code
        )
        session.select(signal_key, True)
        selected_before = list(session._selected)

        changes = []
        resets = []
        inserted = []
        session.dataChanged.connect(lambda *args: changes.append(args))
        session.modelReset.connect(lambda: resets.append(True))
        session.rowsInserted.connect(lambda *args: inserted.append(args))

        session.openRegister(target_key)
        session.chooseRegisterRole("power_supply")
        self.assertEqual(session.registerModelSupportText, "型号规则已支持")
        session.confirmRegister()
        self.assertTrue(pump_until(lambda: not session.registration_busy, timeout_ms=3000))
        self.app.processEvents()

        self.assertEqual([card["key"] for card in session.dealCards], keys_before)
        self.assertEqual(list(session._devices.keys()), dict_order_before)
        self.assertEqual(session.dealCards[target_index]["key"], target_key)
        self.assertEqual(resets, [])
        self.assertEqual(inserted, [])
        self.assertTrue(changes)
        self.assertEqual(list(session._selected), selected_before)
        device = session._devices[target_key]
        self.assertTrue(device.registered)
        self.assertEqual(device.role, "power_supply")
        self.assertTrue(device.label)
        self.assertEqual(device.supply_id, device.label)
        self.assertEqual(session.dealCards[target_index]["modelSupportText"], "型号规则已支持")
        self.assertEqual(self.wizard.apply_calls, [])
        self.assertEqual(self.wizard.connect_calls, [])

        session.select(target_key, True)
        assignments, problems = session.selected_assignments()
        self.assertEqual(problems, [])
        assignment = next(
            item for item in assignments if item["device_key"] == device.identity.device_key
        )
        self.assertEqual(assignment["role"], "power_supply")
        self.assertEqual(assignment["supply_id"], device.label)
        self.assertEqual(assignment["address"], device.visa_address)
        self.assertTrue(device.label)
        session.request("apply")
        self.assertEqual(len(self.wizard.apply_calls), 1)
        self.assertEqual(self.wizard.apply_calls[0][1], False)

    def test_busy_session_gates_block_every_mutating_entry_and_qml_disables(self):
        started, release = threading.Event(), threading.Event()
        controlled = _ControlledService(
            self.service, started=started, release=release
        )
        registry = InstrumentRegistry.load(self.paths.instruments_file)
        old_idn = "Rohde&Schwarz,SMW200A,OLD0003,5.20.043.47"
        registry.register_new(
            InstrumentIdentity.from_idn(old_idn),
            "signal_generator",
            InstrumentEndpoint("192.0.2.3"),
        )
        responses = {
            ("192.0.2.1", 5025): SPECTRUM_SUPPORTED,
            ("192.0.2.2", 5025): SIGNAL_UNDECLARED,
            ("192.0.2.3", 5025): old_idn,
        }
        session = self.make_session(responses, service=controlled)
        session.editSubnet("192.0.2.0/29")
        self.run_scan(session)
        old_key = next(
            card["key"] for card in session.dealCards
            if "OLD0003" in session._devices[card["key"]].identity.full_code
        )
        target_key = next(
            card["key"] for card in session.dealCards if card["model"] == "4082F"
        )
        session.select(old_key, True)
        session.openRegister(target_key)
        session.chooseRegisterRole("spectrum_analyzer")
        preview_count = len(controlled.preview_calls)
        # 先挂载真实 QML，再提交登记：覆盖 idle → busy 的实时绑定转换，
        # 断言前不调用任何 session 刷新或门禁动作。
        host = self.mount(session)
        confirm_button = quick_control(host, "registerConfirmButton")
        cancel_button = quick_control(host, "registerCancelButton")
        role_button = quick_control(host, "registerRole_spectrum_analyzer")
        clear_button = quick_control(host, "discoveryClear")
        apply_button = quick_control(host, "discoveryApply")
        select_all_button = quick_control(host, "discoverySelectAll")
        card_register_button = quick_control(host, "registerDeviceButton")
        busy_label = quick_control(host, "registerBusyLabel")
        self.assertTrue(session.discovery_state()["registerAvailable"])
        self.assertTrue(confirm_button.property("enabled"))
        self.assertTrue(cancel_button.property("enabled"))
        self.assertTrue(role_button.property("enabled"))
        self.assertTrue(clear_button.property("enabled"))
        self.assertTrue(apply_button.property("enabled"))
        self.assertTrue(card_register_button.property("enabled"))
        self.assertFalse(busy_label.property("visible"))

        session.confirmRegister()
        self.assertTrue(started.wait(3))
        self.assertTrue(session.registration_busy)
        state = session.discovery_state()
        self.assertTrue(state["registering"])
        self.assertFalse(state["editable"])
        self.assertFalse(state["ready"])
        self.assertFalse(state["registerAvailable"])
        for _ in range(20):
            self.app.processEvents()

        rows_before = list(session._rows)
        devices_before = dict(session._devices)
        subnet_before = session._subnet
        selected_before = set(session._selected)
        role_before = session.registerSelectedRole
        self.assertFalse(confirm_button.property("enabled"))
        self.assertFalse(cancel_button.property("enabled"))
        self.assertFalse(role_button.property("enabled"))
        self.assertFalse(clear_button.property("enabled"))
        self.assertFalse(apply_button.property("enabled"))
        self.assertFalse(select_all_button.property("enabled"))
        self.assertFalse(card_register_button.property("enabled"))
        self.assertTrue(busy_label.property("visible"))
        self.assertEqual(busy_label.property("text"), "正在登记，请稍候…")
        self.assertFalse(quick_control(host, "discoveryScan").property("enabled"))
        self.assertFalse(quick_control(host, "scanSubnetInput").property("enabled"))
        self.assertFalse(quick_control(host, "scanMode").property("enabled"))

        session.confirmRegister()
        self.assertEqual(len(controlled.register_calls), 1)
        session.chooseRegisterRole("signal_generator")
        self.assertEqual(session.registerSelectedRole, role_before)
        self.assertEqual(len(controlled.preview_calls), preview_count)
        session.closeRegister()
        self.assertTrue(session.registerDialogOpen)
        session.select(old_key, False)
        session.select(target_key, True)
        session.select_all_devices()
        session.request("all")
        self.assertEqual(session._selected, selected_before)
        self.assertEqual(session.request("apply"), None)
        self.assertEqual(self.wizard.apply_calls, [])
        session.clear()
        session.request("clear")
        session.reset(["10.0.0.0/24"])
        self.assertEqual(session._subnet, subnet_before)
        self.assertEqual(session._devices, devices_before)
        self.assertEqual(session._rows, rows_before)
        self.assertIsNone(session.worker)
        self.assertIsNone(session.request("scan"))
        self.assertIsNone(session.worker)
        session.request("welcome")
        self.assertEqual(self.wizard.welcome_calls, 0)
        session.editSubnet("10.0.0.0/24")
        self.assertEqual(session._subnet, subnet_before)
        session.chooseMode(0)
        self.assertEqual(session.discovery_state()["mode"], 1)

        release.set()
        self.assertTrue(pump_until(lambda: not session.registration_busy, timeout_ms=3000))
        self.app.processEvents()
        self.assertTrue(session._devices[target_key].registered)
        self.assertEqual(set(session._selected), selected_before)
        self.assertEqual(len(controlled.register_calls), 1)
        self.assertFalse(session.registerDialogOpen)
        self.assertFalse(session.discovery_state()["registering"])
        self.assertTrue(session.discovery_state()["editable"])
        self.assertTrue(clear_button.property("enabled"))
        self.assertTrue(apply_button.property("enabled"))
        self.assertTrue(select_all_button.property("enabled"))
        self.assertTrue(quick_control(host, "scanSubnetInput").property("enabled"))
        self.assertTrue(quick_control(host, "scanMode").property("enabled"))

    def test_stale_callbacks_rejected_after_session_snapshot_changes(self):
        started, release = threading.Event(), threading.Event()
        controlled = _ControlledService(
            self.service, started=started, release=release
        )
        responses = {("192.0.2.1", 5025): SPECTRUM_SUPPORTED}
        session = self.make_session(responses, service=controlled)
        self.run_scan(session)
        key = session.dealCards[0]["key"]
        session.openRegister(key)
        session.chooseRegisterRole("spectrum_analyzer")
        session.confirmRegister()
        self.assertTrue(started.wait(3))
        self.assertTrue(session.registration_busy)
        # 任务期间进入只读状态：回调即使由 runner 交付，session 全量复核失败，不回填。
        self.wizard.block_reason = "当前执行会话使用冻结配置"
        release.set()
        self.assertTrue(pump_until(lambda: not session.registration_busy, timeout_ms=3000))
        self.app.processEvents()
        self.assertFalse(session._devices[key].registered)
        self.assertEqual(session.dealCards[0]["key"], key)
        self.assertEqual(session.dealCards[0]["modelSupportText"], "型号规则已支持")
        self.assertTrue(_row_value(session, 0, "registrable"))
        self.assertEqual(self.wizard.apply_calls, [])

    def test_shutdown_timeout_retains_refs_retry_confirm_and_releases_on_next_close(self):
        started, release = threading.Event(), threading.Event()
        controlled = _ControlledService(
            self.service, started=started, release=release
        )
        responses = {("192.0.2.1", 5025): SPECTRUM_SUPPORTED}
        session = self.make_session(responses, service=controlled)
        self.run_scan(session)
        key = session.dealCards[0]["key"]
        session.openRegister(key)
        session.chooseRegisterRole("spectrum_analyzer")
        session.confirmRegister()
        self.assertTrue(started.wait(3))
        self.assertTrue(session.registration_busy)
        runner = session._runner
        thread = runner._thread
        snapshot = session.registration_task_snapshot
        callbacks = dict(runner._callbacks)
        self.assertIsNotNone(thread)
        self.assertIsNotNone(snapshot)
        self.assertIs(runner.parent(), session)
        self.assertTrue(callbacks)

        first = session.shutdown()
        self.assertFalse(first)
        self.assertIn("窗口保持打开", str(first))
        self.assertTrue(session.registration_shutdown_retry_required)
        self.assertIs(session._runner, runner)
        self.assertIs(runner.parent(), session)
        self.assertIs(runner._thread, thread)
        self.assertIs(session.registration_task_snapshot, snapshot)
        self.assertEqual(runner._callbacks, callbacks)
        self.assertEqual(len(controlled.lookup_calls), 0)
        self.assertEqual(len(controlled.register_calls), 1)

        release.set()
        self.assertTrue(pump_until(lambda: not thread.isRunning(), timeout_ms=3000))
        # 线程已退出但 shutdown 超时后的 runner busy 引用仍待重试清理。
        self.assertTrue(runner.busy)
        self.assertIs(session.registration_task_snapshot, snapshot)
        self.assertEqual(len(controlled.lookup_calls), 0)

        second = session.shutdown()
        self.assertFalse(second)
        message = str(second)
        self.assertIn("匹配", message)
        self.assertIn("不代表", message)
        self.assertNotIn("已写入", message)
        self.assertEqual(session.registration_shutdown_message, message)
        self.assertTrue(session.registration_shutdown_confirmed)
        self.assertEqual(len(controlled.register_calls), 1)
        self.assertEqual(len(controlled.lookup_calls), 1)
        self.assertTrue(self.paths.instruments_file.exists())
        self.assertIs(session.registration_task_snapshot, snapshot)

        disk_before = self.paths.instruments_file.read_bytes()
        self.assertTrue(session.shutdown())
        self.assertEqual(len(controlled.register_calls), 1)
        self.assertEqual(self.paths.instruments_file.read_bytes(), disk_before)
        self.assertIsNone(session.registration_task_snapshot)
        self.assertFalse(session.registration_shutdown_retry_required)
        self.assertFalse(session.registration_shutdown_confirmed)

    def test_registration_failure_keeps_card_order_selection_and_shows_target_error(self):
        old_idn = "Rohde&Schwarz,SMW200A,OLD0004,5.20.043.47"
        InstrumentRegistry.load(self.paths.instruments_file).register_new(
            InstrumentIdentity.from_idn(old_idn),
            "signal_generator",
            InstrumentEndpoint("192.0.2.3"),
        )
        controlled = _ControlledService(
            self.service, failure=RuntimeError("模拟写盘失败")
        )
        responses = {
            ("192.0.2.1", 5025): SPECTRUM_SUPPORTED,
            ("192.0.2.3", 5025): old_idn,
        }
        session = self.make_session(responses, service=controlled)
        session.editSubnet("192.0.2.0/29")
        self.run_scan(session)
        keys_before = [card["key"] for card in session.dealCards]
        dict_order_before = list(session._devices.keys())
        old_key = next(
            card["key"] for card in session.dealCards
            if "OLD0004" in session._devices[card["key"]].identity.full_code
        )
        target_key = next(
            card["key"] for card in session.dealCards if card["model"] == "4082F"
        )
        target_index = keys_before.index(target_key)
        session.select(old_key, True)
        selected_before = set(session._selected)
        bytes_before = self.paths.instruments_file.read_bytes()
        session.openRegister(target_key)
        session.chooseRegisterRole("spectrum_analyzer")
        session.confirmRegister()
        self.assertTrue(pump_until(lambda: not session.registration_busy, timeout_ms=3000))
        self.app.processEvents()

        self.assertEqual(len(controlled.register_calls), 1)
        self.assertEqual(controlled.lookup_calls, [])
        self.assertFalse(session._devices[target_key].registered)
        self.assertIsNone(session._devices[target_key].role)
        self.assertEqual([card["key"] for card in session.dealCards], keys_before)
        self.assertEqual(list(session._devices.keys()), dict_order_before)
        self.assertEqual(
            session.dealCards[target_index]["modelSupportText"], "型号规则已支持"
        )
        self.assertEqual(session.dealCards[target_index]["selected"], False)
        self.assertEqual(set(session._selected), selected_before)
        self.assertTrue(session.registerDialogOpen)
        self.assertEqual(session.registerSelectedRole, "spectrum_analyzer")
        self.assertIn("登记", session.registerError)
        self.assertIn("模拟写盘失败", session.registerError)
        self.assertEqual(session._selection_error, session.registerError)
        self.assertEqual(self.wizard.apply_calls, [])
        self.assertEqual(self.wizard.connect_calls, [])
        self.assertEqual(self.paths.instruments_file.read_bytes(), bytes_before)
        session.closeRegister()

    def test_shutdown_retry_unconfirmed_cases_never_retry_write(self):
        outcomes = ("missing", "conflict", "read-error")
        for outcome in outcomes:
            with self.subTest(outcome=outcome):
                temporary = tempfile.TemporaryDirectory()
                self.addCleanup(temporary.cleanup)
                paths = PathService(Path(temporary.name))
                base = DeviceRegistrationService(FileDeviceRegistration(paths))
                started, release = threading.Event(), threading.Event()
                controlled = _ControlledService(
                    base, started=started, release=release
                )
                wizard = _Wizard()
                responses = {("192.0.2.1", 5025): SPECTRUM_SUPPORTED}
                session = DiscoverySession(
                    wizard, _network_factory(paths, responses), controlled
                )
                self.addCleanup(session.shutdown)
                session.editSubnet(SUBNET)
                session.chooseMode(1)
                session.request("scan")
                self.finish_scan(session)
                key = session.dealCards[0]["key"]
                session.openRegister(key)
                session.chooseRegisterRole("spectrum_analyzer")
                session.confirmRegister()
                self.assertTrue(started.wait(3))
                snapshot = session.registration_task_snapshot
                first = session.shutdown()
                self.assertFalse(first)
                release.set()
                thread = session._runner._thread
                self.assertTrue(pump_until(lambda: not thread.isRunning(), timeout_ms=3000))
                if outcome == "missing":
                    paths.instruments_file.unlink()
                elif outcome == "conflict":
                    # 写入真实记录后改坏盘面字段，使只读核对返回不符。
                    data = json.loads(paths.instruments_file.read_text(encoding="utf-8"))
                    data["instruments"][0]["role"] = "signal_generator"
                    paths.instruments_file.write_text(
                        json.dumps(data, ensure_ascii=False), encoding="utf-8"
                    )
                elif outcome == "read-error":
                    paths.instruments_file.write_text("{broken", encoding="utf-8")
                before = (
                    paths.instruments_file.read_bytes()
                    if paths.instruments_file.exists() else None
                )
                second = session.shutdown()
                self.assertFalse(second)
                message = str(second)
                self.assertIn("提交结果未确认", message)
                self.assertIn("检查设备表", message)
                self.assertEqual(len(controlled.register_calls), 1)
                self.assertEqual(len(controlled.lookup_calls), 1)
                self.assertEqual(
                    paths.instruments_file.read_bytes()
                    if paths.instruments_file.exists() else None,
                    before,
                )
                self.assertIs(session.registration_task_snapshot, snapshot)
                self.assertTrue(session.shutdown())
                self.assertEqual(len(controlled.register_calls), 1)

    def test_shutdown_interrupted_worker_no_write_reports_unconfirmed(self):
        started, release = threading.Event(), threading.Event()
        controlled = _ControlledService(
            self.service,
            started=started,
            release=release,
            failure=RuntimeError("模拟写入前失败"),
        )
        responses = {("192.0.2.1", 5025): SPECTRUM_SUPPORTED}
        session = self.make_session(responses, service=controlled)
        self.run_scan(session)
        key = session.dealCards[0]["key"]
        session.openRegister(key)
        session.chooseRegisterRole("spectrum_analyzer")
        session.confirmRegister()
        self.assertTrue(started.wait(3))
        self.assertFalse(session.shutdown())
        release.set()
        thread = session._runner._thread
        self.assertTrue(pump_until(lambda: not thread.isRunning(), timeout_ms=3000))
        second = session.shutdown()
        self.assertFalse(second)
        self.assertIn("提交结果未确认", str(second))
        self.assertEqual(len(controlled.register_calls), 1)
        self.assertEqual(len(controlled.lookup_calls), 1)
        self.assertFalse(self.paths.instruments_file.exists())


if __name__ == "__main__":
    unittest.main()
